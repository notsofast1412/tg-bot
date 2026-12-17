importScripts('extractor.js');
const BASE = 'http://127.0.0.1:18765';
const CLEANUP_INTERVAL = 30 * 60 * 1000;
const active = new Map();
const liveTabs = new Map();
const keeperRequests = new Map();
let cleaning = false, cleanupEpoch = 0;
let cleanedLegacy = false;
let cleanedRules = false;
let displayedStatus, progressTimer, nextProgressAt = 0;
let pumping = false, wakeTimer;
const waitingDocuments = new Map();
function waitForSignal(tab, ms) {
  return new Promise(resolve => {
    function wake() {
      clearTimeout(timer);
      waitingDocuments.delete(tab);
      resolve();
    }
    const timer = setTimeout(wake, ms);
    waitingDocuments.set(tab, wake);
  });
}
const CHROME_TIMEOUT = 3000;
let sweepFailures = 0;
async function bounded(promise, ms) {
  let timer;
  try {
    return await Promise.race([promise, new Promise((_, reject) => {
      timer = setTimeout(() => reject(new Error('Время проверки истекло')), Math.max(1, ms));
    })]);
  } finally { clearTimeout(timer); }
}
async function api(path, body, timeout = 8000) {
  const {key} = await bounded(chrome.storage.local.get('key'), CHROME_TIMEOUT);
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
  clearTimeout(progressTimer);
  if (displayedStatus === status) return;
  await bounded(chrome.storage.local.set({status, updated: Date.now()}), CHROME_TIMEOUT);
  displayedStatus = status;
}
// A burst of tab openings should not force a disk write per tab.
function showProgress(text) {
  if (Date.now() < nextProgressAt) {
    clearTimeout(progressTimer);
    progressTimer = setTimeout(() => showProgress(text), nextProgressAt - Date.now());
    return;
  }
  nextProgressAt = Date.now() + 500;
  showStatus(text).catch(() => {});
}
// Keep resource rules scoped to a newly created check tab. Both rules fit in
// one atomic Chrome update. Restore ownership from older extension sessions too.
function resourceRules(tabId, media, turbo) {
  const base = tabId % 1073741823 + 1;
  const rule = (id, extra) => ({
    id, priority: 1, action: {type: 'block'},
    condition: {tabIds: [tabId], initiatorDomains: ['ozon.ru', 'wildberries.ru'], ...extra}
  });
  const rules = [];
  if (media) rules.push(rule(base, {resourceTypes: ['image', 'media']}));
  if (turbo) rules.push(rule(base + 1073741823, {
    resourceTypes: ['font', 'ping'], domainType: 'thirdParty'
  }));
  return rules;
}
function ownedRuleIds(owned) {
  return owned.ruleIds || (owned.mediaRule ? [owned.mediaRule] : []);
}
async function clearMedia(owned) {
  const removeRuleIds = ownedRuleIds(owned);
  if (!removeRuleIds.length) return true;
  try {
    await chrome.declarativeNetRequest.updateSessionRules({removeRuleIds});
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
    await waitForSignal(tab, Math.min(100, Math.max(0, deadline - Date.now())));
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
    const tabs = await bounded(chrome.tabs.query({windowId}), CHROME_TIMEOUT);
    const existing = tabs.find(tab => (tab.pendingUrl || tab.url) === url);
    return existing || await bounded(chrome.tabs.create({windowId, url, active: false}), CHROME_TIMEOUT);
  })().finally(() => keeperRequests.delete(windowId));
  keeperRequests.set(windowId, request);
  return request;
}
async function closeOwned(owned, key, force = false) {
  const rulesCleared = await bounded(clearMedia(owned), CHROME_TIMEOUT).catch(() => false);
  let tab;
  try { tab = await bounded(chrome.tabs.get(owned.id).catch(() => null), CHROME_TIMEOUT); }
  catch { return; } // Keep ownership for another pass if Chrome stopped responding.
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
      if (keeper.id !== owned.id) await bounded(chrome.tabs.remove(owned.id), CHROME_TIMEOUT);
    }
    catch { return; } // Keep ownership so the next cleanup can retry.
  }
  if (key && rulesCleared) await bounded(chrome.storage.session.remove(key), CHROME_TIMEOUT);
}
async function cleanupTabs() {
  const saved = await bounded(chrome.storage.session.get(null), CHROME_TIMEOUT);
  const live = new Set([...liveTabs.values()].map(tab => tab.id));
  const orphans = Object.entries(saved).filter(([key, owned]) =>
    /^(?:check_tab_\d+|tab_(?:wb|ozon)_\d+)$/.test(key) && !live.has(owned.id));
  await Promise.all(orphans.map(([key, owned]) => closeOwned(owned, key)));
  if (!cleanedLegacy) {
    for (const owned of Object.values(saved.ownedTabs || {})) if (!live.has(owned.id)) await closeOwned(owned);
    if (saved.owned && !saved[`check_tab_${saved.owned.id}`] && !live.has(saved.owned.id)) await closeOwned(saved.owned);
    await bounded(chrome.storage.session.remove('ownedTabs'), CHROME_TIMEOUT);
    cleanedLegacy = true;
  }
  if (!cleanedRules && chrome.declarativeNetRequest) {
    try {
      const liveRules = new Set([...liveTabs.values()].flatMap(ownedRuleIds));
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
      if (config.cleanupNextAt !== undefined) await bounded(chrome.storage.local.remove('cleanupNextAt'), CHROME_TIMEOUT);
      return false;
    }
    if (config.cleanupIntervalMs !== CLEANUP_INTERVAL || !Number.isFinite(config.cleanupNextAt)) {
      await bounded(chrome.storage.local.set({cleanupIntervalMs: CLEANUP_INTERVAL, cleanupNextAt: Date.now() + CLEANUP_INTERVAL}), CHROME_TIMEOUT);
      return false;
    }
    if (Date.now() < config.cleanupNextAt) { sweepFailures = 0; return false; }
  }
  cleaning = true;
  try {
    await showStatus('Очистка вкладок: новые проверки приостановлены, ждём завершения текущих');
    const latest = await bounded(chrome.storage.local.get(['autoCleanup', 'cleanupRequested']), CHROME_TIMEOUT);
    if (latest.autoCleanup === false && !latest.cleanupRequested) return true;
    // Persisted leases can outlive a restarted extension. Wait without taking new jobs.
    const status = await api('/v1/status');
    if (active.size || status.active > 0) return true;
    cleanupEpoch++;
    const window = await bounded(chrome.windows.getLastFocused({windowTypes: ['normal']}), CHROME_TIMEOUT);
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
    const saved = await bounded(chrome.storage.session.get(null), CHROME_TIMEOUT);
    const keys = Object.keys(saved).filter(key => /^(?:check_tab_\d+|tab_(?:wb|ozon)_\d+|ownedTabs|owned)$/.test(key));
    if (keys.length) await bounded(chrome.storage.session.remove(keys), CHROME_TIMEOUT);
    await bounded(chrome.storage.local.set({cleanupIntervalMs: CLEANUP_INTERVAL, cleanupRequested: false, cleanupNextAt: Date.now() + CLEANUP_INTERVAL, lastCleanup: Date.now(), lastCleanupClosed: others.length, lastCleanupMessage: `Очистка завершена. Закрыто вкладок: ${others.length}`}), CHROME_TIMEOUT);
    sweepFailures = 0;
    await showStatus(`Очистка завершена: закрыто вкладок ${others.length}. Проверки продолжатся автоматически, если мониторинг включён`);
    return true;
  } catch (error) {
    if (++sweepFailures >= 3) {
      // Never trap the scheduler in a permanent sweep loop on an unclosable tab.
      // tick() will still require an anchor before it starts any new checks.
      const note = 'Очистка перенесена на 30 минут. Не удалось закрыть все вкладки';
      await bounded(chrome.storage.local.set({cleanupRequested: false, cleanupIntervalMs: CLEANUP_INTERVAL,
        cleanupNextAt: Date.now() + CLEANUP_INTERVAL, lastCleanupMessage: note}), CHROME_TIMEOUT);
      sweepFailures = 0;
      await showStatus(note);
      return true;
    }
    await showStatus(`Очистка отложена: ${error.message || 'браузер не ответил'}. Новые проверки остаются на паузе`);
    return true;
  } finally { cleaning = false; }
}
async function openJob(job, slot, deadline, windowId) {
  const epoch = cleanupEpoch;
  const {lightweight, turbo} = await bounded(chrome.storage.local.get(['lightweight', 'turbo']), CHROME_TIMEOUT);
  job.turbo = turbo === true;
  if (Date.now() >= deadline || epoch !== cleanupEpoch) throw new Error('Время проверки истекло');
  const stagingUrl = lightweight === false && !job.turbo ? null : chrome.runtime.getURL('idle.html') + '#check-' + crypto.randomUUID();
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
  const rules = resourceRules(tab.id, lightweight !== false, job.turbo);
  owned.ruleIds = rules.map(rule => rule.id);
  await bounded(chrome.storage.session.set({[owned.key]: owned, owned}), CHROME_TIMEOUT);
  await stillLive();
  if (stagingUrl) {
    if (!chrome.declarativeNetRequest) throw new Error('Разрешите блокировку ресурсов для PaintWatch или отключите экономию и Турбо');
    await chrome.declarativeNetRequest.updateSessionRules({removeRuleIds: owned.ruleIds, addRules: rules});
    await stillLive();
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
    showProgress(`Проверяется ${job.market}: ${job.article} · активных слотов: ${active.size}`);
    const {tab, documentId} = await bounded(openJob(job, slot, deadline, windowId), deadline - Date.now());
    const result = await bounded(collectTab(tab, documentId, job, deadline), deadline - Date.now());
    if (!result || typeof result !== 'object') throw new Error('Расширение не смогло прочитать страницу');
    await api('/v1/result', {...result, id: job.id, lease: job.lease});
    const article = job.article;
    job = null; // A UI failure must never re-submit a completed lease.
    if (result.error) await showStatus(result.error);
    else if (result.kind === 'sold_out') await showStatus(article + ': товар закончился');
    else if (result.kind === 'unconfirmed') await showStatus(article + ': цена с WB Кошельком не подтверждена');
    else showProgress('Данные ' + article + ' переданы. Результат смотрите в PaintWatch');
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
      try { await closeOwned(owned, owned.key); }
      finally { liveTabs.delete(slot); }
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
    const config = await bounded(chrome.storage.local.get(['enabled', 'client', 'autoCleanup', 'cleanupIntervalMs', 'cleanupNextAt', 'cleanupRequested']), CHROME_TIMEOUT);
    if (!config.enabled) return;
    const status = await api('/v1/status');
    const client = config.client || crypto.randomUUID();
    if (!config.client) await bounded(chrome.storage.local.set({client}), CHROME_TIMEOUT);
    if (await cleanupBrowser(config)) return;
    await cleanupTabs();
    if (status.protocol !== 2 || status.wb_price_kind !== 'wb_wallet' || status.availability_status !== true) throw new Error('Обновите приложение PaintWatch до версии 0.4.5');
    if (!status.monitoring) { await showStatus('Связь есть. Включите мониторинг в PaintWatch'); return; }
    const capacity = Math.min(32, status.parallelism);
    let remaining = Math.min(status.ready ?? capacity, capacity - (status.active ?? 0), capacity - active.size);
    if (remaining <= 0) return;
    const window = await bounded(chrome.windows.getLastFocused({windowTypes: ['normal']}), CHROME_TIMEOUT);
    await ensureKeeper(window.id);
    for (let slot = 0; slot < capacity && remaining > 0; slot++) {
      if (active.has(slot)) continue;
      remaining--;
      const task = runSlot(slot, client, window.id);
      active.set(slot, task);
      task.then(refill => { active.delete(slot); if (refill && !cleaning) schedule(0); }, () => { active.delete(slot); });
    }
  } catch (e) { await showStatus(e.message || 'Нет связи с PaintWatch').catch(() => {}); }
  finally { pumping = false; schedule(); }
}
chrome.alarms.onAlarm.addListener(alarm => { if (alarm.name === 'paintwatch') tick(); });
chrome.runtime.onInstalled.addListener(() => { chrome.alarms.create('paintwatch', {periodInMinutes: 0.5}); tick(); });
chrome.runtime.onStartup.addListener(() => { chrome.alarms.create('paintwatch', {periodInMinutes: 0.5}); tick(); });
chrome.runtime.onMessage.addListener((message, sender, reply) => {
  if (message.type === 'paintwatch.document') {
    if (sender.frameId === 0) waitingDocuments.get(sender.tab?.id)?.();
    return;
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
      await api('/v1/status');
      await bounded(chrome.storage.local.set({cleanupRequested: true, lastCleanupMessage: 'Очистка запрошена'}), CHROME_TIMEOUT);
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
