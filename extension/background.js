importScripts('extractor.js');
const BASE = 'http://127.0.0.1:18765';
const CLEANUP_INTERVAL = 30 * 60 * 1000;
const active = new Map();
const liveTabs = new Map();
const keeperRequests = new Map();
const closingTabs = new Map();
const retryTabs = new Map();
const recentChecks = [];
let nextSlot = 0;
const START_BATCH = 4, START_INTERVAL = 250;
let nextStartAt = 0;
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
function mediaRuleId(tabId) { return tabId % 2147483646 + 1; }
async function blockMedia(tabId) {
  if (!chrome.declarativeNetRequest) throw new Error('Разрешите PaintWatch блокировать фото и видео в настройках расширения или отключите экономный режим');
  const id = mediaRuleId(tabId);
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
  let poll = 100;
  while (Date.now() < deadline) {
    const state = await ready(tab);
    // Challenge pages outside the product path have no PaintWatch content script.
    const info = state?.url ? null : await bounded(chrome.tabs.get(tab), Math.min(CHROME_TIMEOUT, deadline - Date.now()));
    if (info?.discarded) throw new Error('Chrome выгрузил вкладку во время загрузки');
    const url = state?.url || info?.pendingUrl || info?.url;
    if (challengeRedirect(url, job.url)) {
      throw Object.assign(new Error('Площадка требует ручную проверку в обычном браузере'), {code: 'access'});
    }
    if (state?.documentId && state.documentId !== previousDocument) {
      try {
        const ref = PaintWatchExtract.ref(state.url);
        if (ref.market === job.market && ref.article === job.article && ref.variant === job.variant) return {tab, documentId: state.documentId};
      } catch { /* Still navigating, or a page not bound to this product. */ }
    }
    // The content script signals document_end. Back off only the fallback probes.
    if (Date.now() < deadline) await waitForSignal(tab, Math.min(poll, deadline - Date.now()));
    poll = Math.min(800, poll * 2);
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
// Never infer ownership from a hidden URL alone. With host-only permissions
// Chrome also hides URLs on unrelated sites. Protect tabs the user has visited.
chrome.tabs.onActivated?.addListener(({tabId}) => {
  for (const owned of liveTabs.values()) if (owned.id === tabId) owned.visited = true;
  const pending = retryTabs.get(tabId);
  if (pending) pending.visited = true;
});
function checkTab(tab, owned) {
  const url = tab.pendingUrl || tab.url;
  if (url === chrome.runtime.getURL('idle.html')) return false;
  if (owned.stagingUrl && url === owned.stagingUrl) return true;
  if (challengeRedirect(url, owned.url)) return true;
  if (!url || url === 'about:blank' || url.startsWith('chrome-error://')) {
    return !owned.visited && !tab.active && !tab.pinned && tab.windowId === owned.windowId &&
      (retryTabs.get(tab.id) === owned || [...liveTabs.values()].includes(owned));
  }
  try {
    const actual = PaintWatchExtract.ref(url), expected = PaintWatchExtract.ref(owned.url);
    return actual.market === expected.market && actual.article === expected.article && actual.variant === expected.variant;
  } catch { return false; }
}
async function releaseTab(owned, lateCreation) {
  let tab;
  try { tab = await bounded(chrome.tabs.get(owned.id), CHROME_TIMEOUT); }
  catch {
    // A rejected get also happens on transient Chrome errors. Confirm absence
    // before deleting the only record that would let us retry this tab.
    const all = await bounded(chrome.tabs.query({}), CHROME_TIMEOUT);
    tab = all.find(item => item.id === owned.id);
  }
  if (!tab) return;
  const matches = t => checkTab(t, owned) || (lateCreation && !t.url && !t.pendingUrl && !t.active && !t.pinned);
  if (!matches(tab)) return;
  const keeper = await ensureKeeper(tab.windowId);
  if (keeper.id === owned.id) return;
  // Chrome may have been busy creating the keeper. Recheck the target if
  // the user interacted with the tab in the meantime.
  if (owned.visited) {
    const current = await bounded(chrome.tabs.get(owned.id), CHROME_TIMEOUT);
    if (current.windowId !== tab.windowId || !matches(current)) return;
  }
  await bounded(chrome.tabs.remove(owned.id), CHROME_TIMEOUT);
  if (owned.failed) {
    // On a wedged renderer Chrome can acknowledge removal before the tab disappears.
    const tabs = await bounded(chrome.tabs.query({windowId: tab.windowId}), CHROME_TIMEOUT);
    if (tabs.some(t => t.id === owned.id)) throw new Error('Вкладка ещё не закрылась');
  }
}
function closeOwned(owned, key, lateCreation = false) {
  if (closingTabs.has(owned.id)) return closingTabs.get(owned.id);
  const closing = (async () => {
    const [closed, cleared] = await Promise.all([
      releaseTab(owned, lateCreation).then(() => true, () => false),
      bounded(clearMedia(owned), CHROME_TIMEOUT).catch(() => false)
    ]);
    if (!closed) {
      if (key) owned.key = key;
      retryTabs.set(owned.id, owned);
      return;
    }
    retryTabs.delete(owned.id);
    if (key && cleared) await bounded(chrome.storage.session.remove(key), CHROME_TIMEOUT).catch(() => {});
  })().finally(() => closingTabs.delete(owned.id));
  closingTabs.set(owned.id, closing);
  return closing;
}
async function cleanupTabs(retrying = new Set()) {
  const saved = await bounded(chrome.storage.session.get(null), CHROME_TIMEOUT);
  const live = new Set([...liveTabs.values()].map(tab => tab.id));
  const orphans = Object.entries(saved).filter(([key, owned]) =>
    /^(?:check_tab_\d+|tab_(?:wb|ozon)_\d+)$/.test(key) && !live.has(owned.id) && !retrying.has(owned.id));
  await Promise.all(orphans.map(([key, owned]) => closeOwned(owned, key)));
  if (!cleanedLegacy) {
    for (const owned of Object.values(saved.ownedTabs || {})) if (!live.has(owned.id)) await closeOwned(owned);
    if (saved.owned && !saved[`check_tab_${saved.owned.id}`] && !live.has(saved.owned.id)) await closeOwned(saved.owned);
    await bounded(chrome.storage.session.remove('ownedTabs'), CHROME_TIMEOUT);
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
async function onlyWorkingTabs() {
  if (!liveTabs.size || retryTabs.size) return false;
  const tabs = await bounded(chrome.tabs.query({}), 1500);
  const keepers = tabs.filter(tab => (tab.pendingUrl || tab.url) === chrome.runtime.getURL('idle.html'));
  if (keepers.length !== 1 || tabs.length !== liveTabs.size + 1) return false;
  const byId = new Map(tabs.map(tab => [tab.id, tab]));
  return [...liveTabs.values()].every(owned => {
    const tab = byId.get(owned.id);
    return tab && tab.windowId === keepers[0].windowId && !tab.pinned && !tab.discarded &&
      (tab.pendingUrl || tab.url) && checkTab(tab, owned);
  });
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
    // The normal per-job close path already disposes of every live tab.
    // A scheduled sweep with nothing else to close need not drain the queue.
    if (!config.cleanupRequested && await onlyWorkingTabs()) {
      await bounded(chrome.storage.local.set({cleanupNextAt: Date.now() + CLEANUP_INTERVAL,
        lastCleanup: Date.now(), lastCleanupClosed: 0, lastCleanupMessage: 'Лишних вкладок нет. Проверки продолжаются'}), CHROME_TIMEOUT);
      sweepFailures = 0;
      return false;
    }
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
    retryTabs.clear();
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
  const {lightweight} = await bounded(chrome.storage.local.get('lightweight'), CHROME_TIMEOUT);
  if (Date.now() >= deadline || epoch !== cleanupEpoch) throw new Error('Время проверки истекло');
  const stagingUrl = lightweight === false ? null : chrome.runtime.getURL('idle.html') + '#check-' + crypto.randomUUID();
  const tab = await chrome.tabs.create({windowId, url: stagingUrl || job.url, active: false});
  const owned = {id: tab.id, windowId, started: Date.now(), url: job.url, stagingUrl, key: `check_tab_${tab.id}`};
  if (Date.now() >= deadline || epoch !== cleanupEpoch) {
    await closeOwned(owned, undefined, true);
    throw new Error('Время проверки истекло');
  }
  liveTabs.set(slot, owned);
  const stillLive = async () => {
    if (liveTabs.get(slot) === owned && Date.now() < deadline && epoch === cleanupEpoch) return;
    await closeOwned(owned, owned.key, epoch !== cleanupEpoch);
    throw new Error('Время проверки истекло');
  };
  if (stagingUrl) owned.mediaRule = mediaRuleId(tab.id);
  await bounded(chrome.storage.session.set({[owned.key]: owned, owned}), CHROME_TIMEOUT);
  await stillLive();
  if (stagingUrl) {
    await blockMedia(tab.id);
    await stillLive();
    const current = await chrome.tabs.get(tab.id);
    if ((current.pendingUrl || current.url) !== stagingUrl) throw new Error('Проверочная вкладка была изменена');
    await stillLive();
    await chrome.tabs.update(tab.id, {url: job.url});
    await stillLive();
  }
  const navigationDeadline = Math.min(deadline, Date.now() + Math.min(12000, job.timeout_ms * 0.6));
  const doc = await waitForDocument(tab.id, job, navigationDeadline);
  owned.loaded = true;
  return doc;
}
function rememberCheck(market, problem) {
  recentChecks.push({at: Date.now(), market, problem});
  if (recentChecks.length > 500) recentChecks.shift();
}
async function runSlot(slot, client, windowId) {
  let job, result, closing, stage = 'загрузка страницы';
  try {
    ({job} = await api('/v1/next', {protocol: 2, client, slot}));
    if (!job) return;
    const deadline = Date.now() + job.timeout_ms;
    showProgress(`Проверяется ${job.market}: ${job.article} · активных слотов: ${active.size}`);
    try {
      const {tab, documentId} = await bounded(openJob(job, slot, deadline, windowId), deadline - Date.now());
      stage = 'чтение цены';
      result = await bounded(collectTab(tab, documentId, job, deadline), deadline - Date.now());
      if (!result || typeof result !== 'object') throw new Error('Расширение не смогло прочитать страницу');
    } catch (error) {
      const reason = error.message || 'Не удалось прочитать карточку';
      result = {url: job.url, code: error.code === 'access' ? 'access' : 'unavailable',
        error: reason === 'Время проверки истекло' ? reason + ' (' + stage + ')' : reason};
    } finally {
      // A slow local HTTP response must never keep a hung renderer alive.
      const owned = liveTabs.get(slot);
      if (owned) {
        owned.failed = Boolean(result?.error);
        closing = closeOwned(owned, owned.key).finally(() => liveTabs.delete(slot));
      }
    }
    // One POST per lease. A missing acknowledgement may follow a committed
    // price, so a transport failure must not create a second failure result.
    await api('/v1/result', {...result, id: job.id, lease: job.lease});
    const problem = result.kind === 'unconfirmed' ? 'цена не подтверждена' :
      !result.error ? '' : result.code === 'access' ? 'проверка доступа' :
      result.code === 'rate_limit' ? 'ограничение частоты' :
      /Время проверки|за отведённое время/.test(result.error) ? 'тайм-аут, ' + stage :
      /Резервный API/.test(result.error) ? 'отказ резервного API' :
      /HTTP 5|HTTP 408/.test(result.error) ? 'ошибка HTTP страницы' :
      stage === 'чтение цены' ? 'не удалось подтвердить цену' : 'сбой загрузки';
    rememberCheck(job.market, problem);
    if (result.error) await showStatus(job.market + ' · ' + result.error).catch(() => {});
    else if (result.kind === 'sold_out') await showStatus(job.article + ': товар закончился').catch(() => {});
    else if (result.kind === 'unconfirmed') await showStatus(job.article + ': цена с WB Кошельком не подтверждена').catch(() => {});
    else showProgress('Данные ' + job.article + ' переданы. Результат смотрите в PaintWatch');
    return !result.error;
  } catch (e) {
    if (job && result) rememberCheck(job.market, 'нет подтверждения от PaintWatch');
    await showStatus(e.message || 'Нет связи с PaintWatch. Проверьте, что приложение запущено');
  } finally {
    await closing;
  }
}
function schedule(delay = 1000) {
  clearTimeout(wakeTimer);
  wakeTimer = setTimeout(() => tick(), delay);
}
async function tick() {
  if (pumping) return;
  pumping = true;
  let delay = 1000;
  try {
    // An unavailable Chrome tab must not block the other slots or keep
    // opening more tabs in its place. Retry even when the desktop is offline.
    const retrying = new Set(retryTabs.keys());
    for (const owned of retryTabs.values()) closeOwned(owned, owned.key);
    const config = await bounded(chrome.storage.local.get(['enabled', 'client', 'autoCleanup', 'cleanupIntervalMs', 'cleanupNextAt', 'cleanupRequested']), CHROME_TIMEOUT);
    if (!config.enabled) return;
    const status = await api('/v1/status');
    const client = config.client || crypto.randomUUID();
    if (!config.client) await bounded(chrome.storage.local.set({client}), CHROME_TIMEOUT);
    if (await cleanupBrowser(config)) return;
    await cleanupTabs(retrying);
    if (status.protocol !== 2 || status.wb_price_kind !== 'wb_wallet' || status.availability_status !== true) throw new Error('Обновите приложение PaintWatch до версии 0.4.5');
    if (!status.monitoring) { await showStatus('Связь есть. Включите мониторинг в PaintWatch'); return; }
    const capacity = Math.min(32, status.parallelism);
    let remaining = Math.min(status.ready ?? capacity, capacity - (status.active ?? 0), capacity - active.size - retryTabs.size);
    if (remaining <= 0) return;
    if (nextStartAt > Date.now()) { delay = nextStartAt - Date.now(); return; }
    const window = await bounded(chrome.windows.getLastFocused({windowTypes: ['normal']}), CHROME_TIMEOUT);
    await ensureKeeper(window.id);
    // Spread a cold start over short waves. Free slots still refill individually.
    const start = nextSlot % capacity;
    let started = 0;
    for (let offset = 0; offset < capacity && remaining > 0 && started < START_BATCH; offset++) {
      const slot = (start + offset) % capacity;
      if (active.has(slot)) continue;
      remaining--;
      started++;
      nextSlot = (slot + 1) % capacity;
      const task = runSlot(slot, client, window.id);
      active.set(slot, task);
      task.then(refill => { active.delete(slot); if (refill && !cleaning) schedule(0); }, () => { active.delete(slot); });
    }
    if (remaining > 0 && started === START_BATCH) {
      delay = START_INTERVAL;
      nextStartAt = Date.now() + delay;
    }
  } catch (e) { await showStatus(e.message || 'Нет связи с PaintWatch').catch(() => {}); }
  finally { pumping = false; schedule(delay); }
}
// On-demand only. Keep the rolling window in memory without URLs, leases
// or product identifiers. These are extension outcomes, not database totals.
async function healthReport() {
  const lines = ['Расширение PaintWatch ' + chrome.runtime.getManifest().version];
  const status = await api('/v1/status', undefined, 2000).catch(() => null);
  const now = Date.now();
  const config = await bounded(chrome.storage.local.get(['enabled', 'autoCleanup', 'cleanupNextAt', 'cleanupRequested']), CHROME_TIMEOUT).catch(() => ({}));
  if (!config.enabled || !status) lines.push('Нет подключения к PaintWatch');
  else {
    const sweep = cleaning || config.cleanupRequested || (config.autoCleanup !== false && config.cleanupNextAt <= now);
    lines.push(sweep ? 'Пауза на очистку вкладок' : !status.monitoring ? 'Мониторинг остановлен' :
      status.ready === 0 && status.active < status.parallelism ? 'Нет доступных заданий' : 'Мониторинг включён');
    lines.push('Заданий в работе — ' + status.active + '/' + status.parallelism,
      'Готовы к выдаче — ' + (status.eligible ?? status.ready));
  }
  const live = [...liveTabs.values()];
  lines.push('Проверочных вкладок — ' + live.length, 'Повторное закрытие — ' + retryTabs.size);
  if (live.length) {
    const oldest = live.reduce((a, b) => a.started < b.started ? a : b);
    const phase = closingTabs.has(oldest.id) ? 'закрытие' : oldest.loaded ? 'чтение цены' : 'загрузка';
    lines.push('Самая долгая проверка — ' + Math.max(0, Math.floor((now - oldest.started) / 1000)) + ' с · ' + phase);
  }
  lines.push('', 'Последние 5 минут · до 500 ответов с запуска расширения');
  for (const [id, name] of [['wb', 'WB'], ['ozon', 'Ozon']]) {
    const checks = recentChecks.filter(c => c.market === id && c.at >= now - 300000);
    const errors = new Map();
    for (const {problem} of checks) if (problem) errors.set(problem, (errors.get(problem) || 0) + 1);
    lines.push(name + (status?.paused_markets?.includes(id) ? ' · площадка на паузе' : '') +
      ' · проверок ' + checks.length + ', проблем ' + checks.filter(c => c.problem).length);
    for (const [label, count] of errors) lines.push('  ' + label + ' — ' + count);
  }
  return lines.join('\n');
}
chrome.alarms.onAlarm.addListener(alarm => { if (alarm.name === 'paintwatch') tick(); });
chrome.runtime.onInstalled.addListener(() => { chrome.alarms.create('paintwatch', {periodInMinutes: 0.5}); tick(); });
chrome.runtime.onStartup.addListener(() => { chrome.alarms.create('paintwatch', {periodInMinutes: 0.5}); tick(); });
chrome.runtime.onMessage.addListener((message, sender, reply) => {
  if (message.type === 'paintwatch.health') {
    healthReport().then(reply).catch(() => reply('Не удалось получить состояние расширения'));
    return true;
  }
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
