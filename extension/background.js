importScripts('extractor.js');
const BASE = 'http://127.0.0.1:18765';
// The Windows Zephium package has a stable key; Chrome and Edge use the unkeyed folder.
const monitorBrowser = chrome.runtime.id === 'ncfenelmdhpeekoobppeemhmlhgaopck' ? 'zephium'
  : /Edg\//.test(globalThis.navigator?.userAgent || '') ? 'msedge' : 'chrome';
const CLEANUP_INTERVAL = 10 * 60 * 1000;
const active = new Map();
const liveTabs = new Map();
let cleaning = false, cleanupEpoch = 0, maintenance;
const finishing = new Set();
let cleanedLegacy = false;
let cleanedRules = false;
let displayedStatus;
let pumping = false, wakeTimer;
const pause = ms => new Promise(resolve => setTimeout(resolve, ms));
async function bounded(promise, ms) {
  let timer;
  try {
    return await Promise.race([promise, new Promise((_, reject) => {
      timer = setTimeout(() => reject(new Error('Время проверки истекло')), Math.max(1, ms));
    })]);
  } finally { clearTimeout(timer); }
}
async function api(path, body, timeout = 8000) {
  const {key} = await chrome.storage.local.get('key');
  if (!key) throw new Error('Вставьте код подключения из PaintWatch');
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), timeout);
  try {
    let response;
    try {
      response = await fetch(BASE + path, {method: body === undefined ? 'GET' : 'POST',
        headers: {'X-PaintWatch-Browser': monitorBrowser, Authorization: `Bearer ${key}`, 'Content-Type': 'application/json'},
        ...(body === undefined ? {} : {body: JSON.stringify(body)}), signal: controller.signal});
    } catch {
      throw new Error(controller.signal.aborted ? 'PaintWatch не ответил вовремя. Проверьте приложение' : 'Нет связи с PaintWatch по 127.0.0.1:18765. Запустите PaintWatch.exe и нажмите «Подключить»');
    }
    let data;
    try { data = await response.json(); }
    catch { throw new Error('Порт 18765 отвечает не как PaintWatch. Проверьте, какое приложение его использует'); }
    if (!data || typeof data !== 'object' || Array.isArray(data)) throw new Error('Приложение вернуло неподтверждённый ответ');
    if (!response.ok) throw new Error(data.error || 'Данные задания не приняты приложением');
    return data;
  } finally { clearTimeout(timer); }
}
async function showStatus(status) {
  if (displayedStatus === status) return;
  await chrome.storage.local.set({status, updated: Date.now()});
  displayedStatus = status;
}
async function blockMedia(tabId) {
  if (!chrome.declarativeNetRequest) throw new Error('Разрешите PaintWatch блокировать фото и видео в настройках расширения или отключите экономный режим');
  const id = tabId % 2147483646 + 1;
  await chrome.declarativeNetRequest.updateSessionRules({removeRuleIds: [id], addRules: [{
    id, priority: 1, action: {type: 'block'},
    condition: {tabIds: [tabId], initiatorDomains: ['ozon.ru', 'wildberries.ru'], resourceTypes: ['image', 'media']}
  }]});
  return id;
}
async function clearMedia(owned) {
  if (!owned.mediaRule) return true;
  try {
    await chrome.declarativeNetRequest.updateSessionRules({removeRuleIds: [owned.mediaRule]});
    return true;
  } catch { return false; }
}
async function ready(tab) {
  try { return await bounded(chrome.tabs.sendMessage(tab, {type: 'paintwatch.ready'}), 300); }
  catch { return null; }
}
async function waitForDocument(tab, job, deadline, previousDocument = '') {
  while (Date.now() < deadline) {
    const state = await ready(tab);
    if (state?.documentId && state.documentId !== previousDocument) {
      try {
        const ref = PaintWatchExtract.ref(state.url);
        if (ref.market === job.market && ref.article === job.article && ref.variant === job.variant) return {tab, documentId: state.documentId};
      } catch { /* Still navigating, or a page not bound to this product. */ }
    }
    await pause(100);
  }
  throw new Error('Карточка не стала доступна за отведённое время');
}
async function collectTab(tab, documentId, job, deadline) {
  while (Date.now() < deadline) {
    try {
      return await bounded(chrome.tabs.sendMessage(tab, {type: 'paintwatch.collect', job: {...job, deadline, documentId}}), deadline - Date.now());
    } catch (error) {
      // A product can redirect after its content script answered ready.
      // Retry only in a new document verified against the same SKU and lease.
      if (Date.now() >= deadline) throw error;
      ({documentId} = await waitForDocument(tab, job, deadline, documentId));
    }
  }
  throw new Error('Время проверки истекло');
}
const finishPrefix = BASE + '/zephium-finish/';
function finishMarker(url, prefix) {
  if (!url?.startsWith(prefix)) return '';
  const marker = url.slice(prefix.length);
  return /^\d{10}-[0-9a-f]{32}$/.test(marker) ? marker : '';
}
function stagingMarker(owned) {
  return finishMarker(owned.stagingUrl, BASE + '/zephium-tab#');
}
function ownsAddress(owned, url) {
  if (!url) return false;
  if (url === owned.stagingUrl || url === chrome.runtime.getURL('close.html') + '#' + stagingMarker(owned)) return true;
  try {
    const actual = PaintWatchExtract.ref(url), expected = PaintWatchExtract.ref(owned.url);
    return actual.market === expected.market && actual.article === expected.article && actual.variant === expected.variant;
  } catch { return false; }
}
async function zephiumTab(id) {
  // Zephium can omit a sleeping page while its sidebar row still exists.
  const tabs = await bounded(chrome.tabs.query({}), 1200);
  return tabs.find(tab => tab.id === id);
}
async function zephiumAddress(tab) {
  if (!tab || tab.pendingUrl || tab.url) return tab?.pendingUrl || tab?.url || '';
  const frames = await bounded(chrome.scripting.executeScript({
    target: {tabId: tab.id}, func: () => location.href
  }), 1200);
  return frames.find(frame => frame.frameId === 0)?.result || '';
}
async function finishZephiumTab(owned) {
  if (!await bounded(clearMedia(owned), 1200).catch(() => false)) cleanedRules = false;
  const marker = stagingMarker(owned);
  if (!marker) return false;
  const target = finishPrefix + marker;
  const tab = await zephiumTab(owned.id);
  const url = await zephiumAddress(tab);
  if (!tab || tab.pendingUrl || url === target || !ownsAddress(owned, url)) return false;
  try {
    // Navigate within the checked document. Do not ask WebView2 to create an extension page.
    await bounded(chrome.scripting.executeScript({target: {tabId: owned.id}, args: [url, target],
      func: (expected, next) => { if (location.href === expected) location.replace(next); }}), 1200);
  } catch {
    const current = await zephiumTab(owned.id);
    if (current && !current.pendingUrl && current.url === url) {
      await bounded(chrome.tabs.update(owned.id, {url: target}), 1200).catch(() => {});
    }
  }
  // The native sidebar supplies the closure receipt, even if tabs.query loses the WebView.
  return false;
}
const closingZephiumTabs = new Map();
function closeZephiumTab(owned) {
  let task = closingZephiumTabs.get(owned.id);
  if (!task) {
    task = finishZephiumTab(owned).catch(() => false).finally(() => closingZephiumTabs.delete(owned.id));
    closingZephiumTabs.set(owned.id, task);
  }
  return task;
}
async function closeOwned(owned, key, force = false) {
  if (monitorBrowser === 'zephium') return closeZephiumTab(owned);
  const rulesCleared = await clearMedia(owned);
  let tab;
  try { tab = await chrome.tabs.get(owned.id); }
  catch { /* Already closed. */ }
  const url = tab?.pendingUrl || tab?.url;
  let same = Boolean(owned.stagingUrl && url === owned.stagingUrl);
  if (tab && !same) {
    try {
      const actual = PaintWatchExtract.ref(url), expected = PaintWatchExtract.ref(owned.url);
      same = actual.market === expected.market && actual.article === expected.article && actual.variant === expected.variant;
    } catch { /* Repurposed by the user. */ }
  }
  if (tab && (same || force)) {
    try { await chrome.tabs.remove(owned.id); }
    catch { return; } // Keep ownership so the next cleanup can retry.
  }
  if (key && rulesCleared) await chrome.storage.session.remove(key);
}
let lastMissingMarkers = '', retryNativeAt = 0;
async function cleanupTabs(retained) {
  const saved = await chrome.storage.session.get(null);
  const live = new Set([...finishing, ...[...liveTabs.values()].map(tab => tab.id)]);
  const orphans = Object.entries(saved).filter(([key, owned]) =>
    /^(?:check_tab_\d+|tab_(?:wb|ozon)_\d+)$/.test(key) && !live.has(owned.id));
  const pendingClose = [];
  await Promise.all(orphans.map(async ([key, owned]) => {
    if (monitorBrowser === 'zephium' && retained && stageExpiry(owned.stagingUrl)) {
      const marker = new URL(owned.stagingUrl).hash.slice(1);
      if (!retained.includes(marker)) {
        // The desktop released this reservation, including after a confirmed manual reset.
        await clearMedia(owned);
        await chrome.storage.session.remove([key, 'close_proof_' + marker]);
        return;
      }
    }
    if (await closeOwned(owned, key) === false) pendingClose.push(owned);
  }));
  if (monitorBrowser === 'zephium') {
    const tabs = await bounded(chrome.tabs.query({}), 1200);
    const markers = new Set(pendingClose.map(stagingMarker).filter(Boolean));
    const activeMarkers = new Set([...liveTabs.values()].map(stagingMarker));
    for (const marker of retained || []) if (!activeMarkers.has(marker)) markers.add(marker);
    for (const tab of tabs) {
      if (live.has(tab.id) || tab.pendingUrl) continue;
      const url = tab.url;
      const finished = finishMarker(url, finishPrefix);
      if (finished) { markers.add(finished); continue; }
      const legacy = finishMarker(url, chrome.runtime.getURL('close.html') + '#');
      const expiry = stageExpiry(url);
      if (legacy || (expiry && expiry < Date.now() && !saved[`check_tab_${tab.id}`])) {
        const marker = legacy || finishMarker(url, BASE + '/zephium-tab#');
        await closeZephiumTab({id: tab.id, stagingUrl: BASE + '/zephium-tab#' + marker});
        markers.add(marker);
      }
    }
    const batch = [...markers].slice(0, 128);
    const signature = batch.slice().sort().join(' ');
    if (batch.length && (signature !== lastMissingMarkers || Date.now() >= retryNativeAt)) {
      const {closed} = await api('/v1/close-tabs', {markers: batch}, 16000);
      if (!Array.isArray(closed)) throw new Error('Обновите приложение PaintWatch до 0.4.19');
      lastMissingMarkers = closed.length ? '' : signature;
      retryNativeAt = Date.now() + 4000;
      const receipts = new Set(closed);
      for (let i = pendingClose.length - 1; i >= 0; i--) {
        const owned = pendingClose[i], marker = stagingMarker(owned);
        if (receipts.has(marker)) {
          await chrome.storage.session.remove([owned.key || `check_tab_${owned.id}`, 'close_proof_' + marker]);
          pendingClose.splice(i, 1);
        }
      }
    }
  }
  if (!cleanedLegacy) {
    for (const owned of Object.values(saved.ownedTabs || {})) if (!live.has(owned.id)) await closeOwned(owned);
    if (saved.owned && monitorBrowser !== 'zephium' && !saved[`check_tab_${saved.owned.id}`] && !live.has(saved.owned.id)) await closeOwned(saved.owned);
    await chrome.storage.session.remove('ownedTabs');
    cleanedLegacy = true;
  }
  if (!cleanedRules && chrome.declarativeNetRequest) {
    try {
      const rules = await bounded(chrome.declarativeNetRequest.getSessionRules(), 1500);
      const liveRules = new Set([...liveTabs.values()].map(tab => tab.id % 2147483646 + 1));
      const stale = rules.filter(rule => !liveRules.has(rule.id)).map(rule => rule.id);
      if (stale.length) await bounded(chrome.declarativeNetRequest.updateSessionRules({removeRuleIds: stale}), 1500);
      cleanedRules = true;
    } catch { /* Retry cleanup after a transient Chrome API failure. */ }
  }
  return pendingClose;
}
// Only use this after Windows has independently confirmed a single keeper row.
// WebView2 can still expose the extension host and an empty WebView in tabs.query().
function zephiumSweepConfirmed(tabs, keeperUrl) {
  const host = chrome.runtime.getURL('zephium-windows-host/host.html');
  const pages = tabs.filter(tab => tab.pendingUrl || (tab.url !== host && tab.url !== 'about:blank'));
  return pages.length === 1 && pages[0].url === keeperUrl && !pages[0].pendingUrl;
}
async function cleanupBrowser(config) {
  if (cleaning) return true;
  if (!config.cleanupRequested) {
    if (config.autoCleanup === false) {
      if (config.cleanupNextAt !== undefined) await chrome.storage.local.remove('cleanupNextAt');
      return false;
    }
    if (!Number.isFinite(config.cleanupNextAt) || config.cleanupNextAt > Date.now() + CLEANUP_INTERVAL) {
      await chrome.storage.local.set({cleanupNextAt: Date.now() + CLEANUP_INTERVAL});
      return false;
    }
    if (Date.now() < config.cleanupNextAt) return false;
  }
  cleaning = true;
  try {
    await showStatus('Очистка вкладок: новые проверки приостановлены, ждём завершения текущих');
    const latest = await chrome.storage.local.get(['autoCleanup', 'cleanupRequested']);
    if (latest.autoCleanup === false && !latest.cleanupRequested) return true;
    // Persisted leases can outlive a restarted extension. Wait without taking new jobs.
    const status = await api('/v1/status');
    if (status.browser_selected === false || active.size || finishing.size || maintenance || status.active > 0) return true;
    cleanupEpoch++;
    if (monitorBrowser === 'zephium') {
      if (!status.zephium_tab_limit) throw new Error('Обновите PaintWatch до 0.4.18');
      const {client} = await chrome.storage.local.get('client');
      const {url, token} = await api('/v1/sweep', {client});
      if (!/^[0-9a-f]{32}$/.test(token) || url !== BASE + '/zephium-keeper/' + token) {
        throw new Error('Приложение не подтвердило служебную вкладку');
      }
      let found = false;
      for (let attempt = 0; attempt < 100 && !found; attempt++) {
        const tabs = await bounded(chrome.tabs.query({}), 1500);
        found = tabs.some(tab => tab.url === url && !tab.pendingUrl);
        if (!found) await pause(150);
      }
      if (!found) throw new Error('Служебная вкладка не появилась в этом профиле Zephium');
      const {closed} = await api('/v1/sweep', {client, token, phase: 'close'}, 120000);
      if (!Number.isSafeInteger(closed) || closed < 0) throw new Error('Закрытие не подтверждено');
      if (status.zephium_sweep_ack) {
        let onlyKeeper = false;
        for (let i = 0; i < 15; i++) {
          const tabs = await bounded(chrome.tabs.query({}), 1500);
          onlyKeeper = zephiumSweepConfirmed(tabs, url);
          if (onlyKeeper) break;
          await pause(200);
        }
        if (!onlyKeeper) throw new Error('В профиле остались вкладки. Оставьте боковую панель проверочного окна открытой');
        await api('/v1/sweep', {client, token, phase: 'confirm'});
      }
      const message = `Очистка Zephium завершена. Закрыто вкладок: ${closed}`;
      await chrome.storage.local.set({cleanupRequested: false, cleanupNextAt: Date.now() + CLEANUP_INTERVAL,
        lastCleanup: Date.now(), lastCleanupClosed: closed, lastCleanupMessage: message});
      await showStatus(message);
      return true;
    }
    const keeperUrl = chrome.runtime.getURL('idle.html');
    let tabs = await bounded(chrome.tabs.query({}), 1500);
    let keeper = tabs.find(tab => tab.url === keeperUrl && !tab.pendingUrl);
    if (!keeper) keeper = await chrome.tabs.create({url: keeperUrl, active: false});
    // Verify a surviving tab before touching the others; never close the last one.
    await bounded(chrome.tabs.get(keeper.id), 1500);
    const others = tabs.filter(tab => tab.id !== keeper.id);
    for (let index = 0; index < others.length; index += 20) {
      await bounded(chrome.tabs.get(keeper.id), 1500);
      await Promise.allSettled(others.slice(index, index + 20).map(tab => bounded(chrome.tabs.remove(tab.id), 1500)));
    }
    tabs = await bounded(chrome.tabs.query({}), 1500);
    if (!tabs.some(tab => tab.id === keeper.id) || tabs.some(tab => tab.id !== keeper.id)) {
      throw new Error('Очистка вкладок не завершилась. Проверки остаются на паузе, попытка повторится');
    }
    if (chrome.declarativeNetRequest) {
      const rules = await bounded(chrome.declarativeNetRequest.getSessionRules(), 1500);
      if (rules.length) await bounded(chrome.declarativeNetRequest.updateSessionRules({removeRuleIds: rules.map(rule => rule.id)}), 1500);
    }
    const saved = await chrome.storage.session.get(null);
    const keys = Object.keys(saved).filter(key => /^(?:check_tab_\d+|tab_(?:wb|ozon)_\d+|ownedTabs|owned)$/.test(key));
    if (keys.length) await chrome.storage.session.remove(keys);
    await chrome.storage.local.set({cleanupRequested: false, cleanupNextAt: Date.now() + CLEANUP_INTERVAL, lastCleanup: Date.now(), lastCleanupClosed: others.length, lastCleanupMessage: `Очистка завершена. Закрыто вкладок: ${others.length}`});
    await showStatus(`Очистка завершена: закрыто вкладок ${others.length}. Проверки продолжатся автоматически, если мониторинг включён`);
    return true;
  } catch (error) {
    if (monitorBrowser === 'zephium') {
      const message = 'Очистка Zephium не подтверждена. ' + error.message;
      await chrome.storage.local.set({cleanupRequested: false, cleanupNextAt: Date.now() + CLEANUP_INTERVAL, lastCleanupMessage: message});
      await showStatus(message);
      return false;
    }
    await showStatus(`Очистка отложена: ${error.message || 'браузер не ответил'}. Новые проверки остаются на паузе`);
    return true;
  } finally { cleaning = false; }
}
function stageExpiry(url) {
  if (!url?.startsWith(BASE + '/zephium-tab#')) return 0;
  const match = /^(\d{10})-[0-9a-f]{32}$/.exec(url.slice((BASE + '/zephium-tab#').length));
  return match ? Number(match[1]) * 1000 : 0;
}
const stageReports = new Map();
async function findDesktopTab(url, deadline) {
  if (!stageExpiry(url)) throw new Error('Приложение не передало адрес вкладки Zephium');
  while (Date.now() < deadline) {
    const tabs = await chrome.tabs.query({});
    const tab = tabs.find(tab => tab.url === url && (!tab.pendingUrl || tab.pendingUrl === url));
    if (tab) return tab;
    const reported = tabs.find(tab => tab.id === stageReports.get(url));
    if (reported && await zephiumAddress(reported) === url) return reported;
    await pause(100);
  }
  throw new Error('Zephium не показал проверочную вкладку. Проверьте профиль и доступ расширения к 127.0.0.1');
}
async function openJob(job, slot, deadline) {
  const epoch = cleanupEpoch;
  const {lightweight} = await chrome.storage.local.get('lightweight');
  if (Date.now() >= deadline || epoch !== cleanupEpoch) throw new Error('Время проверки истекло');
  const desktop = monitorBrowser === 'zephium';
  const stagingUrl = desktop ? job.staging_url : lightweight === false ? null : chrome.runtime.getURL('idle.html') + '#check-' + crypto.randomUUID();
  const tab = desktop ? await findDesktopTab(stagingUrl, deadline) : await chrome.tabs.create({url: stagingUrl || job.url, active: false});
  const owned = {id: tab.id, url: job.url, stagingUrl, key: `check_tab_${tab.id}`};
  if (Date.now() >= deadline || epoch !== cleanupEpoch) {
    await closeOwned(owned, undefined, epoch !== cleanupEpoch);
    throw new Error('Время проверки истекло');
  }
  liveTabs.set(slot, owned);
  const stillLive = async () => {
    if (liveTabs.get(slot) === owned && Date.now() < deadline && epoch === cleanupEpoch) return;
    await closeOwned(owned, owned.key, epoch !== cleanupEpoch);
    throw new Error('Время проверки истекло');
  };
  await chrome.storage.session.set({[owned.key]: owned, owned});
  await stillLive();
  if (stagingUrl) {
    if (lightweight !== false) {
      try { owned.mediaRule = await blockMedia(tab.id); }
      catch (error) {
        if (!desktop) throw error;
        await showStatus('Zephium не применил блокировку медиа. Проверка продолжится с загрузкой изображений');
      }
    }
    await stillLive();
    await chrome.storage.session.set({[owned.key]: owned, owned});
    const current = await chrome.tabs.get(tab.id);
    if ((desktop ? await zephiumAddress(current) : current.pendingUrl || current.url) !== stagingUrl) throw new Error('Проверочная вкладка была изменена');
    await stillLive();
    if (desktop) {
      await chrome.scripting.executeScript({target: {tabId: tab.id}, args: [stagingUrl, job.url], func: (stage, url) => {
        if (location.href === stage) location.replace(url);
      }});
    } else {
      await chrome.tabs.update(tab.id, {url: job.url});
    }
    await stillLive();
  }
  const navigationDeadline = Math.min(deadline, Date.now() + Math.min(12000, job.timeout_ms * 0.6));
  return waitForDocument(tab.id, job, navigationDeadline);
}
async function runSlot(slot, client) {
  let job;
  try {
    ({job} = await api('/v1/next', {protocol: 2, client, slot, desktop_tab: monitorBrowser === 'zephium', native_finish: true}));
    if (!job) return;
    const deadline = Date.now() + job.timeout_ms;
    await showStatus(`Проверяется ${job.market}: ${job.article} · активных слотов: ${active.size}`);
    const {tab, documentId} = await bounded(openJob(job, slot, deadline), deadline - Date.now());
    const result = await bounded(collectTab(tab, documentId, job, deadline), deadline - Date.now());
    if (!result || typeof result !== 'object') throw new Error('Расширение не смогло прочитать страницу');
    await api('/v1/result', {...result, id: job.id, lease: job.lease});
    await showStatus(result.error || (result.kind === 'sold_out' ? `${job.article}: товар закончился` : `Данные ${job.article} переданы. Результат смотрите в PaintWatch`));
    job = null;
    // Refill this slot immediately. A card never waits for the rest of its batch.
    return true;
  } catch (e) {
    if (job) {
      try { await api('/v1/result', {id: job.id, lease: job.lease, url: job.url, error: e.message || 'Не удалось прочитать карточку'}); }
      catch { /* The persisted lease recovers a lost result after expiry. */ }
    }
    await showStatus(e.message || 'Нет связи с PaintWatch. Проверьте, что приложение запущено');
  } finally {
    const owned = liveTabs.get(slot);
    if (owned) {
      liveTabs.delete(slot);
      finishing.add(owned.id);
      closeOwned(owned, owned.key).catch(() => {}).finally(() => finishing.delete(owned.id));
    }
  }
}
function schedule(delay = 1000) {
  clearTimeout(wakeTimer);
  wakeTimer = setTimeout(() => tick(), delay);
}
async function tick() {
  if (pumping) return;
  pumping = true;
  try {
    const config = await chrome.storage.local.get(['enabled', 'client', 'autoCleanup', 'cleanupNextAt', 'cleanupRequested']);
    if (!config.enabled) return;
    const status = await api('/v1/status');
    if (status.browser_selected === false) {
      await showStatus('Подключено. Для мониторинга выбран другой браузер');
      return;
    }
    if (monitorBrowser === 'zephium' && !status.zephium_native_finish) throw new Error('Для Zephium обновите приложение PaintWatch до 0.4.19');
    const client = config.client || crypto.randomUUID();
    if (!config.client) await chrome.storage.local.set({client});
    if (await cleanupBrowser(config)) return;
    // Sidebar cleanup can be slow or temporarily unavailable. It does not own check slots.
    if (!maintenance) {
      maintenance = cleanupTabs(status.zephium_markers)
        .catch(error => showStatus('Закрытие старых вкладок отложено: ' + error.message))
        .finally(() => { maintenance = null; });
    }
    if (status.protocol !== 2 || status.wb_price_kind !== 'wb_wallet' || status.availability_status !== true) throw new Error('Обновите приложение PaintWatch до версии 0.4.5');
    if (!status.monitoring) { await showStatus('Связь есть. Включите мониторинг в PaintWatch'); return; }
    const capacity = Math.min(32, status.parallelism);
    let remaining = Math.min(status.ready ?? capacity, capacity - (status.active ?? 0), capacity - active.size);
    for (let slot = 0; slot < capacity && remaining > 0; slot++) {
      if (active.has(slot)) continue;
      remaining--;
      const task = runSlot(slot, client);
      active.set(slot, task);
      task.then(refill => { active.delete(slot); if (refill && !cleaning) schedule(0); }, () => { active.delete(slot); });
    }
  } catch (e) { await showStatus(e.message || 'Нет связи с PaintWatch'); }
  finally { pumping = false; schedule(); }
}
chrome.alarms.onAlarm.addListener(alarm => { if (alarm.name === 'paintwatch') tick(); });
chrome.runtime.onInstalled.addListener(() => { chrome.alarms.create('paintwatch', {periodInMinutes: 0.5}); tick(); });
chrome.runtime.onStartup.addListener(() => { chrome.alarms.create('paintwatch', {periodInMinutes: 0.5}); tick(); });
chrome.runtime.onMessage.addListener((message, sender, reply) => {
  if (message.type === 'paintwatch.stageReady') {
    const expiry = stageExpiry(sender.url);
    if (monitorBrowser === 'zephium' && sender.id === chrome.runtime.id && sender.frameId === 0 &&
        Number.isInteger(sender.tab?.id) && Date.now() < expiry && expiry < Date.now() + 300000) {
      for (const url of stageReports.keys()) if (stageExpiry(url) <= Date.now()) stageReports.delete(url);
      stageReports.set(sender.url, sender.tab.id);
    }
    reply({ok:true}); return;
  }
  if (message.type === 'paintwatch.connect') {
    chrome.storage.local.set({key: message.key.trim(), enabled: true}).then(async () => {
      chrome.alarms.create('paintwatch', {periodInMinutes: 0.5});
      try { const status = await api('/v1/status'); if (status.protocol !== 2 || status.wb_price_kind !== 'wb_wallet' || status.availability_status !== true) throw new Error('Обновите приложение PaintWatch до версии 0.4.5'); await showStatus('Подключено'); reply({ok: true}); tick(); }
      catch (e) { const error = e.message || 'Запустите PaintWatch и проверьте код подключения'; await showStatus(error); reply({ok: false, error}); }
    });
    return true;
  }
  if (message.type === 'paintwatch.tick') { tick(); reply({ok: true}); }
  if (message.type === 'paintwatch.cleanup') {
    chrome.storage.local.get('enabled').then(async config => {
      if (!config.enabled) { reply({error: 'Сначала подключите расширение к PaintWatch'}); return; }
      const status = await api('/v1/status');
      if (status.browser_selected === false) { reply({error: 'В настройках PaintWatch выбран другой браузер'}); return; }
      await chrome.storage.local.set({cleanupRequested: true, lastCleanupMessage: 'Очистка запрошена'});
      reply({ok: true});
      tick();
    }).catch(error => reply({error: error.message || 'Не удалось запустить очистку вкладок'}));
    return true;
  }
  if (message.type === 'paintwatch.open') {
    chrome.storage.session.get('owned').then(({owned}) => {
      if (cleaning) { reply({error: 'Дождитесь завершения очистки вкладок'}); return; }
      if (owned?.url) chrome.tabs.create({url: owned.url, active: true});
      reply({ok: true});
    }).catch(() => reply({error: 'Не удалось открыть карточку'}));
    return true;
  }
});
