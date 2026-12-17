(() => {
  const documentId = crypto.randomUUID();
  const parser = globalThis.PaintWatchExtract;
  const error = (message, code = 'unavailable', retry_after = 0) => ({error: message, code, retry_after});
  function blocked() {
    const text = document.body?.innerText || '';
    if (/fab_chlg_|подтвердите.{0,30}человек|проверка браузера|доступ ограничен|access denied/iu.test(text.slice(0, 10000))) {
      return error('Площадка требует ручную проверку в обычном браузере', 'access');
    }
    return null;
  }
  async function collect(job) {
    const current = parser.ref(location.href);
    if (current.market !== job.market || current.article !== job.article || current.variant !== job.variant) return error('Открылась другая карточка');
    const navigationStatus = performance.getEntriesByType('navigation')[0]?.responseStatus;
    if (navigationStatus === 429) return error('Страница просит снизить частоту (HTTP 429)', 'rate_limit', 60);
    if ([401, 403, 498].includes(navigationStatus)) return error(`Страница ограничила доступ (HTTP ${navigationStatus})`, 'access');
    if (current.market === 'wb' && navigationStatus >= 400) return error(`Страница вернула HTTP ${navigationStatus}`);
    // Leave a small margin for replying before the background worker's hard deadline.
    const deadline = Math.min(job.deadline ? job.deadline - Math.min(150, (job.timeout_ms || 20000) * 0.05) : Date.now() + 20000, Date.now() + 120000);
    if (job.documentId && job.documentId !== documentId) return error('Документ карточки уже изменился');
    if (!job.turbo) return readCard(current, job, deadline);
    // Use a very short single iteration so CSS completion handlers still fire.
    // No style is installed on a manually opened page or a diagnostic request.
    const style = document.createElement('style');
    style.textContent = '*,*::before,*::after{animation-duration:1ms!important;animation-delay:0s!important;animation-iteration-count:1!important;transition-duration:1ms!important;transition-delay:0s!important;scroll-behavior:auto!important}';
    document.documentElement.appendChild(style);
    try { return await readCard(current, job, deadline); }
    finally { style.remove(); }
  }
  async function readCard(current, job, deadline) {
    let allowArticle = false;
    const read = () => {
      const actual = parser.ref(location.href);
      if (actual.market !== job.market || actual.article !== job.article || actual.variant !== job.variant) return error('Открылась другая карточка');
      const soldOut = parser.soldOut(document, actual);
      if (soldOut) return (actual.market === 'wb' && blocked()) || soldOut;
      const visible = parser.visible(document, actual, soldOut);
      if (visible && (!job.seller || visible.seller) && !(current.market === 'wb' && current.variant)) {
        if (visible.name_source === 'article' && !allowArticle) return null;
        return visible;
      }
      return blocked();
    };
    const immediate = read();
    if (immediate) return immediate;
    const watcher = watch(read, Math.max(0, deadline - Date.now()), job.turbo);
    const controller = new AbortController();
    let graceTimer;
    try {
      const grace = new Promise(resolve => {
        graceTimer = setTimeout(() => resolve(null), Math.max(0, Math.min(1500, (job.timeout_ms || 20000) * 0.1, deadline - Date.now())));
      });
      const early = await Promise.race([watcher.promise, grace]);
      if (early) return early;
      if (current.market === 'wb') {
        allowArticle = true;
        const value = read();
        if (value) return value;
        const final = await watcher.promise;
        if (final) return final;
        const count = parser.wbPriceValues(document).size;
        if (count > 1) return error('На странице разные подтверждённые цены по WB Карте');
        if (count === 1) return error('Продавец или вариант товара WB не подтверждён');
        if (!document.body?.innerText.trim()) return error('Карточка WB не загрузилась');
        return {kind: 'unconfirmed', evidence: 'wb_wallet_price_missing'};
      }
      if (parser.ref(location.href).view === 'sold_out_search') {
        return (await watcher.promise) || error('Ozon перешёл в поиск, но отсутствие исходного товара не подтверждено');
      }
      if (Date.now() >= deadline) return error('Время проверки истекло');
      const fallback = apiPrice(current, job, deadline, controller);
      const first = await Promise.race([watcher.promise, fallback]);
      if (!first) return error('Время проверки истекло');
      if (!first.error || first.code === 'rate_limit' || first.code === 'access') return first;
      // An API rejection says nothing about a card still rendering in this browser.
      // Keep observing until the overall deadline, and return immediately if its price appears.
      return (await watcher.promise) || first;
    } finally {
      clearTimeout(graceTimer);
      watcher.stop();
      controller.abort();
    }
  }
  // Classify changes without reading layout or scanning the entire document.
  // A newly inserted wrapper may contain the whole purchase panel.
  const purchase = [
    '[data-widget*="Price" i]', '[data-widget*="Seller" i]', '[data-testid="buy-box"]',
    '[class*="productLinePriceWallet"]', '[class*="mo-typography_color"]',
    '[class*="soldOutProduct"]', '[class*="buyBlock" i]', '[class*="orderBlock" i]',
    '.product-page__order', '.order-block', 'h1', 'a[href*="/seller/"]'
  ].join(',');
  const importantText = /₽|руб\.?|кошельк|с банками|нет в\s*наличии|товар закончился|проверка браузера|доступ ограничен|подтвердите/iu;
  function relevant(records) {
    if (!records?.length || records.length > 40) return true;
    for (const change of records) {
      const node = change.target;
      if ((node.nodeType === 1 ? node : node.parentElement)?.closest(purchase)) return true;
      if (change.type === 'characterData' && importantText.test(node.data)) return true;
      if (change.type !== 'childList') continue;
      if (change.addedNodes.length > 16) return true;
      for (const child of change.addedNodes) {
        if (child.nodeType === 3 && importantText.test(child.data)) return true;
        if (child.nodeType === 1 && (child.matches(purchase) || child.querySelector(purchase) ||
            (child.childElementCount === 0 && importantText.test(child.textContent)))) return true;
      }
    }
    return false;
  }
  function watch(read, ms, turbo) {
    let timer, observer, finish, checkTimer;
    const until = Date.now() + ms;
    const promise = new Promise(resolve => {
      let done = false, lastCheck = turbo ? Date.now() - 35 : -Infinity, scheduledAt = Infinity;
      finish = value => {
        if (done) return;
        done = true;
        clearTimeout(timer);
        clearTimeout(checkTimer);
        observer?.disconnect();
        resolve(value);
      };
      const check = () => {
        clearTimeout(checkTimer);
        scheduledAt = Infinity;
        lastCheck = Date.now();
        try { const value = read(); if (value) finish(value); }
        catch { finish(error('Не удалось распознать изменившийся блок цены')); }
      };
      observer = new MutationObserver(records => {
        if (done) return;
        const now = Date.now();
        // In Turbo, coalesce unrelated carousel/timer updates more aggressively.
        // Price, stock, seller and challenge changes still get their own fast path.
        const delay = relevant(records) ? (turbo ? 35 : 50) : (turbo ? 1000 : 450);
        const at = Math.min(until, Math.max(now, lastCheck + delay));
        if (at <= now) return check();
        if (at >= scheduledAt) return;
        clearTimeout(checkTimer);
        scheduledAt = at;
        checkTimer = setTimeout(check, at - now);
      });
      observer.observe(document.documentElement, {childList: true, subtree: true, characterData: true, attributes: true});
      // collect() has just read the same DOM synchronously.
      timer = setTimeout(() => { check(); finish(null); }, ms);
    });
    return {promise, stop: () => finish(null)};
  }
  async function apiPrice(current, job, deadline, controller) {
    // One regular same-origin request in the user's ordinary browser session.
    // No cookies or private page state are exported to the desktop application.
    const path = '/api/composer-api.bx/page/json/v2?' + new URLSearchParams({url: `/product/${current.article}/`});
    const timer = setTimeout(() => controller.abort(), Math.max(1, Math.min(5000, deadline - Date.now())));
    try {
      const response = await fetch(path, {credentials: 'same-origin', cache: 'no-store', signal: controller.signal});
      if (response.status === 429) {
        const header = response.headers.get('retry-after') || '';
        const delay = /^\d+$/.test(header) ? Number(header) : Math.ceil((Date.parse(header) - Date.now()) / 1000);
        return error('Площадка просит снизить частоту (HTTP 429)', 'rate_limit', Math.max(1, Number.isFinite(delay) && delay > 0 ? delay : 60));
      }
      if ([401, 403, 498].includes(response.status)) return error(`Резервный API ${current.market.toUpperCase()} ограничил доступ (HTTP ${response.status}). Если карточка и цена видны в Chrome, нужна проверка распознавания цены`, 'unavailable');
      if (!response.ok) return error(`Источник вернул HTTP ${response.status}`);
      if (Number(response.headers.get('age') || 0) > 0) return error('Источник вернул кэшированный ответ');
      const target = new URL(response.url);
      if (target.origin !== location.origin) return error('API перенаправил на другой сайт');
      const text = await response.text();
      if (text.length > 10000000) return error('Ответ слишком большой');
      let raw;
      try { raw = JSON.parse(text); } catch {
        if (/\/__wbaas\/challenges\/antibot\/|fab_chlg_|captcha-container|id=["']captcha["']|<title>\s*(?:access denied|доступ ограничен|robot or human|проверка браузера)/iu.test(text)) {
          return error('Резервный API вернул страницу проверки доступа вместо данных карточки; цена страницы не подтверждена', 'unavailable');
        }
        return error(`Резервный API ${current.market.toUpperCase()} вернул ответ без данных JSON (HTTP ${response.status}); цена не подтверждена`);
      }
      const data = parser.cleanOzon(raw, current.article);
      return data ? {kind: 'json', data} : error('SKU и тип цены в ответе не подтверждены');
    } catch { return error('Не удалось прочитать цену в браузере'); }
    finally { clearTimeout(timer); }
  }
  chrome.runtime.onMessage.addListener((message, sender, reply) => {
    if (message.type === 'paintwatch.diagnose') {
      try { reply(parser.diagnose(document, parser.ref(location.href))); }
      catch { reply({error: 'Откройте карточку WB или Ozon и перезагрузите её'}); }
      return;
    }
    if (message.type === 'paintwatch.ready') { reply({documentId, url: location.href}); return; }
    if (message.type !== 'paintwatch.collect') return;
    collect(message.job).then(result => reply({...result, url: location.href})).catch(() => reply({...error('Структура карточки изменилась'), url: location.href}));
    return true;
  });
  // Only wake the matching tab's waiter. Identity is still checked by ready().
  chrome.runtime.sendMessage?.({type: 'paintwatch.document'}).catch(() => {});
})();
