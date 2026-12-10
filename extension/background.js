importScripts('extractor.js');
const BASE = 'http://127.0.0.1:18765';
const CLEANUP_INTERVAL = 30 * 60 * 1000;
const active = new Map();
const liveTabs = new Map();
const keeperRequests = new Map();
let cleaning = false, cleanupEpoch = 0;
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
        headers: {'X-PaintWatch-Browser': 'chrome', Authorization: `Bearer ${key}`, 'Content-Type': 'application/json'},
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
function challengeRedirect(url, productUrl) {
  try {
    const page = new URL(url);
    return page.origin === new URL(productUrl).origin &&
      /^\/(?:__wbaas\/challenges\/antibot|captcha)(?:\/|$)/i.test(page.pathname);
  } catch { return false; }
}
async function waitForDocument(tab, job, deadline, previousDocument = '') {
  while (Date.now() < deadline) {
    const state = await ready(tab);
    // Challenge pages outside the product path have no PaintWatch content script.
    const url = state?.url || (await chrome.tabs.get(tab)).url;
    if (challengeRedirect(url, job.url)) {
      throw Object.assign(new Error('Площадка требует ручную проверку в обычном браузере'), {code: 'access'});
    }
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
// A check tab (idle.html#check-...) is temporary. Only the plain idle page
// can anchor its window. Concurrent completions must share keeper creation.
function ensureKeeper(windowId) {
  if (!Number.isInteger(windowId) || windowId < 0) throw new Error('Нет открытого окна Chrome');
  if (keeperRequests.has(windowId)) return keeperRequests.get(windowId);
  const url = chrome.runtime.getURL('idle.html');
  const request = (async () => {
    const tabs = await chrome.tabs.query({windowId});
    const existing = tabs.find(tab => (tab.pendingUrl || tab.url) === url);
    return existing || await chrome.tabs.create({windowId, url, active: false});
  })().finally(() => keeperRequests.delete(windowId));
  keeperRequests.set(windowId, request);
  return request;
}
async function closeOwned(owned, key, force = false) {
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
  if (tab && (same || force || challengeRedirect(url, owned.url))) {
    try {
      const keeper = await ensureKeeper(tab.windowId);
      if (keeper.id !== owned.id) await chrome.tabs.remove(owned.id);
    }
    catch { return; } // Keep ownership so the next cleanup can retry.
  }
  if (key && rulesCleared) await chrome.storage.session.remove(key);
}
async function cleanupTabs() {
  const saved = await chrome.storage.session.get(null);
  const live = new Set([...liveTabs.values()].map(tab => tab.id));
  const orphans = Object.entries(saved).filter(([key, owned]) =>
    /^(?:check_tab_\d+|tab_(?:wb|ozon)_\d+)$/.test(key) && !live.has(owned.id));
  await Promise.all(orphans.map(([key, owned]) => closeOwned(owned, key)));
  if (!cleanedLegacy) {
    for (const owned of Object.values(saved.ownedTabs || {})) if (!live.has(owned.id)) await closeOwned(owned);
    if (saved.owned && !saved[`check_tab_${saved.owned.id}`] && !live.has(saved.owned.id)) await closeOwned(saved.owned);
    await chrome.storage.session.remove('ownedTabs');
    cleanedLegacy = true;
  }
  if (!cleanedRules && chrome.declarativeNetRequest) {
    try {
      const liveRules = new Set([...liveTabs.values()].map(tab => tab.mediaRule));
      const rules = await bounded(chrome.declarativeNetRequest.getSessionRules(), 1500);
      const stale = rules.filter(rule => !liveRules.has(rule.id)).map(rule => rule.id);
      if (stale.length) await bounded(chrome.declarativeNetRequest.updateSessionRules({removeRuleIds: stale}), 1500);
      cleanedRules = true;
    } catch { /* Retry cleanup after a transient Chrome API failure. */ }
  }
}
async function cleanupBrowser(config) {
  if (cleaning) return true;
  if (!config.cleanupRequested) {
    if (config.autoCleanup === false) {
      if (config.cleanupNextAt !== undefined) await chrome.storage.local.remove('cleanupNextAt');
      return false;
    }
    if (config.cleanupIntervalMs !== CLEANUP_INTERVAL || !Number.isFinite(config.cleanupNextAt)) {
      await chrome.storage.local.set({cleanupIntervalMs: CLEANUP_INTERVAL, cleanupNextAt: Date.now() + CLEANUP_INTERVAL});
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
    if (active.size || status.active > 0) return true;
    cleanupEpoch++;
    const window = await chrome.windows.getLastFocused({windowTypes: ['normal']});
    const keeper = await ensureKeeper(window.id);
    let tabs = await bounded(chrome.tabs.query({}), 1500);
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
    await chrome.storage.local.set({cleanupIntervalMs: CLEANUP_INTERVAL, cleanupRequested: false, cleanupNextAt: Date.now() + CLEANUP_INTERVAL, lastCleanup: Date.now(), lastCleanupClosed: others.length, lastCleanupMessage: `Очистка завершена. Закрыто вкладок: ${others.length}`});
    await showStatus(`Очистка завершена: закрыто вкладок ${others.length}. Проверки продолжатся автоматически, если мониторинг включён`);
    return true;
  } catch (error) {
    await showStatus(`Очистка отложена: ${error.message || 'браузер не ответил'}. Новые проверки остаются на паузе`);
    return true;
  } finally { cleaning = false; }
}
async function openJob(job, slot, deadline, windowId) {
  const epoch = cleanupEpoch;
  const {lightweight} = await chrome.storage.local.get('lightweight');
  if (Date.now() >= deadline || epoch !== cleanupEpoch) throw new Error('Время проверки истекло');
  const stagingUrl = lightweight === false ? null : chrome.runtime.getURL('idle.html') + '#check-' + crypto.randomUUID();
  const tab = await chrome.tabs.create({windowId, url: stagingUrl || job.url, active: false});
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
    owned.mediaRule = await blockMedia(tab.id);
    await stillLive();
    await chrome.storage.session.set({[owned.key]: owned, owned});
    const current = await chrome.tabs.get(tab.id);
    if ((current.pendingUrl || current.url) !== stagingUrl) throw new Error('Проверочная вкладка была изменена');
    await stillLive();
    await chrome.tabs.update(tab.id, {url: job.url});
    await stillLive();
  }
  const navigationDeadline = Math.min(deadline, Date.now() + Math.min(12000, job.timeout_ms * 0.6));
  return waitForDocument(tab.id, job, navigationDeadline);
}
async function runSlot(slot, client, windowId) {
  let job;
  try {
    ({job} = await api('/v1/next', {protocol: 2, client, slot}));
    if (!job) return;
    const deadline = Date.now() + job.timeout_ms;
    await showStatus(`Проверяется ${job.market}: ${job.article} · активных слотов: ${active.size}`);
    const {tab, documentId} = await bounded(openJob(job, slot, deadline, windowId), deadline - Date.now());
    const result = await bounded(collectTab(tab, documentId, job, deadline), deadline - Date.now());
    if (!result || typeof result !== 'object') throw new Error('Расширение не смогло прочитать страницу');
    await api('/v1/result', {...result, id: job.id, lease: job.lease});
    await showStatus(result.error || (result.kind === 'sold_out' ? `${job.article}: товар закончился` : `Данные ${job.article} переданы. Результат смотрите в PaintWatch`));
    job = null;
    // Refill this slot immediately. A card never waits for the rest of its batch.
    return true;
  } catch (e) {
    if (job) {
      try { await api('/v1/result', {id: job.id, lease: job.lease, url: job.url, code: e.code === 'access' ? 'access' : 'unavailable', error: e.message || 'Не удалось прочитать карточку'}); }
      catch { /* The persisted lease recovers a lost result after expiry. */ }
    }
    await showStatus(e.message || 'Нет связи с PaintWatch. Проверьте, что приложение запущено');
  } finally {
    const owned = liveTabs.get(slot);
    if (owned) {
      await closeOwned(owned, owned.key);
      liveTabs.delete(slot);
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
    const config = await chrome.storage.local.get(['enabled', 'client', 'autoCleanup', 'cleanupIntervalMs', 'cleanupNextAt', 'cleanupRequested']);
    if (!config.enabled) return;
    const status = await api('/v1/status');
    const client = config.client || crypto.randomUUID();
    if (!config.client) await chrome.storage.local.set({client});
    if (await cleanupBrowser(config)) return;
    await cleanupTabs();
    if (status.protocol !== 2 || status.wb_price_kind !== 'wb_wallet' || status.availability_status !== true) throw new Error('Обновите приложение PaintWatch до версии 0.4.5');
    if (!status.monitoring) { await showStatus('Связь есть. Включите мониторинг в PaintWatch'); return; }
    const capacity = Math.min(32, status.parallelism);
    let remaining = Math.min(status.ready ?? capacity, capacity - (status.active ?? 0), capacity - active.size);
    if (remaining <= 0) return;
    const window = await chrome.windows.getLastFocused({windowTypes: ['normal']});
    await ensureKeeper(window.id);
    for (let slot = 0; slot < capacity && remaining > 0; slot++) {
      if (active.has(slot)) continue;
      remaining--;
      const task = runSlot(slot, client, window.id);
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
      await api('/v1/status');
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
