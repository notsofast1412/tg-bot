// Runs only after an explicit click, in the extension's isolated world on the active Ozon tab.
globalThis.pwCompare = async function(target, manual) {
  const parser = globalThis.PaintWatchExtract;
  const ref = parser.ref(location.href);
  if (ref.market !== 'ozon' || ref.view) return {error:'Открой карточку на www.ozon.ru'};
  const sameProduct = () => {
    try {
      const other = parser.ref(location.href);
      return other.market === 'ozon' && !other.view && ref.article === other.article;
    } catch { return false; }
  };
  function unavailable() {
    if (!sameProduct()) return 'Карточка изменилась. Открой её заново.';
    const status = performance.getEntriesByType('navigation')[0]?.responseStatus;
    if (status >= 400 || /подтвердите.{0,30}человек|проверка браузера|доступ ограничен|access denied|fab_chlg_/iu.test((document.body?.innerText || '').slice(0,10000))) {
      return 'Доступ ограничен. Останови тест и проверь доступ на сайте.';
    }
    return null;
  }
  const problem = unavailable();
  if (problem) return {error:problem};
  if (!target) {
    const savingManual = manual != null;
    // The user, not a guessed payment label or the lowest number, supplies the reference price.
    if (savingManual && (manual.article !== ref.article || !Number.isSafeInteger(manual.price) ||
        manual.price <= 0 || manual.price > 1e10)) return {error:'Проверь артикул и сумму.'};
    const until = Date.now() + 1500;
    let snapshot;
    do {
      if (parser.soldOut(document, ref)) return {error:'Товар закончился. Для проверки выбери товар в наличии.'};
      snapshot = parser.ozonScreen(document);
      if (snapshot.price || savingManual || Date.now() >= until) break;
      await new Promise(resolve => setTimeout(resolve, 250));
    } while (sameProduct());
    const changed = unavailable();
    if (changed) return {error:changed};
    if (!snapshot.price && !savingManual) {
      return {article:ref.article,reason:snapshot.reason,needsPrice:true};
    }
    if (savingManual && snapshot.price && snapshot.price !== manual.price) {
      return {error:'На странице появилась другая цена по карте. Сверь её и начни заново.'};
    }
    return {
      article:ref.article, price:savingManual ? manual.price : snapshot.price,
      seller:snapshot.seller, at:Date.now(), manual:savingManual, reason:snapshot.reason || ''
    };
  }
  if (!/^\d+$/.test(target.article)) return {error:'Запомни цену заново.'};
  if (ref.article === target.article) return {error:'Для проверки перейди на другой товар Ozon. Сохранять его цену не нужно.'};
  if (Date.now() - target.at > 300000) return {error:'Прошло больше пяти минут. Запомни свежую цену первой карточки.'};
  const url = new URL('/api/composer-api.bx/page/json/v2', location.origin);
  url.searchParams.set('url','/product/'+target.article+'/');
  const started = performance.now();
  let data;
  try {
    const r = await fetch(url, {credentials:'same-origin',cache:'no-store',redirect:'error',signal:AbortSignal.timeout(7000)});
    if (!r.ok) return {error:'Ответ Ozon — HTTP '+r.status+'. Останови тест. Проверь доступ в обычной вкладке.'};
    if (Number(r.headers.get('age')) > 0) return {error:'Ozon вернул кэшированный ответ. Сравнение пропущено.'};
    const text = await r.text();
    if (text.length > 10000000) return {error:'Слишком большой ответ. Сравнение пропущено.'};
    data = JSON.parse(text);
  } catch { return {error:'Не получен ответ с данными. Возможны ограничение доступа, перенаправление или тайм-аут.'}; }
  if (!sameProduct()) return {error:'Открытый товар изменился во время запроса.'};
  const ms = Math.round(performance.now()-started);
  const widgets = data?.widgetStates;
  if (!widgets || typeof widgets !== 'object') return {error:'В ответе нет данных карточки.'};
  const keys = Object.keys(widgets);
  if (keys.filter(k=>k.startsWith('webStickyProducts-')).length !== 1 || keys.filter(k=>k.startsWith('webPrice-')).length !== 1)
    return {error:'Нет однозначной пары товара и блока цены. Потребуется обычная карточка.'};
  const clean = parser.cleanOzon(data, target.article);
  if (!clean) return {error:'Артикул или блок цены не подтверждён.'};
  const entry = prefix=>Object.entries(clean.widgetStates).find(([k])=>k.startsWith(prefix))?.[1];
  const item = entry('webStickyProducts-'), offer = entry('webPrice-');
  if (item?.sku !== target.article || !item.name?.trim() || !offer) return {error:'Нет точного совпадения товара.'};
  if (offer.isAvailable === false) return {error:'В ответе товар закончился. Сверь наличие на странице.'};
  const raw = offer.cardPrice;
  if (typeof raw !== 'string' || !['RUB','₽'].includes(offer.currency) || !/^\s*\d[\d\s]*(?:[.,]\d{1,2})?\s*(?:₽|руб\.?|RUB)\s*$/u.test(raw))
    return {error:'Цена по Ozon Карте не подтверждена. Обычная цена пропущена.'};
  const price = parser.money(raw.replace(/₽|руб\.?|RUB/u,''));
  if (!price) return {error:'Не удалось прочесть цену по карте.'};
  const seller = item.seller?.link?.match(/\/seller\/(?:[^/]*-)?(\d+)\/?/)?.[1] || '';
  const sellerStatus = !target.seller || !seller ? 'unknown' : target.seller === seller ? 'same' : 'different';
  return {price,ms,sellerStatus,available:offer.isAvailable === true};
};
