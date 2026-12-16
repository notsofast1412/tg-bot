/* Pure parsing helpers shared by the content script and fixture tests. */
(() => {
  function ref(url) {
    const u = new URL(url);
    let m;
    if (u.protocol !== 'https:' || u.username || u.password || u.port) throw new Error('Неподдерживаемый адрес');
    if (u.hostname === 'www.ozon.ru' && (m = u.pathname.match(/^\/product\/(?:[^/]+-)?(\d+)\/?$/))) {
      return {market: 'ozon', article: m[1], variant: ''};
    }
    if (u.hostname === 'www.ozon.ru' && u.pathname === '/search/') {
      const ids = u.searchParams.getAll('product_id');
      if (ids.length === 1 && /^\d+$/.test(ids[0])) return {market: 'ozon', article: ids[0], variant: '', view: 'sold_out_search'};
    }
    if (u.hostname === 'www.wildberries.ru' && (m = u.pathname.match(/^\/catalog\/(\d+)\/detail\.aspx\/?$/))) {
      const variant = u.searchParams.get('size') || '';
      if (!/^\d*$/.test(variant)) throw new Error('Неизвестный вариант товара');
      return {market: 'wb', article: m[1], variant};
    }
    throw new Error('Нужна карточка товара Ozon или Wildberries');
  }
  function money(text) {
    const value = String(text).replace(/\s/gu, '').replace(',', '.');
    if (!/^\d+(?:\.\d{1,2})?$/.test(value)) return null;
    const [whole, fraction = ''] = value.split('.');
    const cents = Number(whole) * 100 + Number(fraction.padEnd(2, '0'));
    return Number.isSafeInteger(cents) && cents > 0 && cents <= 1e10 ? cents : null;
  }
  function amounts(text) {
    return [...String(text).matchAll(/(?<![\d.,-])(\d[\d\s]*(?:[.,]\d{1,2})?)(?![\d.,])\s*(?:₽|руб\.?)/gu)]
      .map(m => money(m[1])).filter(p => p !== null);
  }
  function json(raw) {
    try { return typeof raw === 'string' ? JSON.parse(raw) : raw; } catch { return null; }
  }
  function cleanOzon(data, article) {
    const widgets = data && data.widgetStates;
    if (!widgets || typeof widgets !== 'object') return null;
    const out = {};
    let identity = false;
    for (const [key, raw] of Object.entries(widgets)) {
      const value = json(raw);
      if (!value || typeof value !== 'object') continue;
      if (key.startsWith('webStickyProducts-') && String(value.sku ?? value.id) === article && typeof value.name === 'string') {
        out[key] = {sku: article, name: value.name.slice(0, 300), seller: {link: String(value.seller?.link || '').slice(0, 500)}};
        identity = true;
      } else if (key.startsWith('webPrice-')) {
        out[key] = {cardPrice: value.cardPrice, currency: value.currency || 'RUB', isAvailable: value.isAvailable};
      }
    }
    return identity && Object.keys(out).some(k => k.startsWith('webPrice-')) ? {widgetStates: out} : null;
  }
  function cleanWb(data, article) {
    const products = data?.products || data?.data?.products;
    if (!Array.isArray(products)) return null;
    const matched = products.filter(p => String(p.id ?? p.nmId) === article);
    if (matched.length !== 1) return null;
    const p = matched[0];
    return {products: [{id: p.id ?? p.nmId, name: p.name, supplierId: p.supplierId,
      sizes: (p.sizes || []).slice(0, 100).map(s => ({optionId: s.optionId,
        price: {product: s.price?.product, currency: s.price?.currency || 'RUB'},
        ...(Array.isArray(s.stocks) ? {stocks: s.stocks.slice(0, 100).map(s => ({qty: s.qty}))} : {})}))}]};
  }
  function rendered(node) {
    if (!node?.getClientRects().length) return false;
    const style = node.ownerDocument.defaultView.getComputedStyle(node);
    return style.visibility !== 'hidden' && style.visibility !== 'collapse';
  }
  function struck(node, root) {
    for (; node && root.contains(node); node = node.parentElement) {
      if (node.matches('del,s,strike') || node.ownerDocument.defaultView.getComputedStyle(node).textDecorationLine.includes('line-through')) return true;
    }
    return false;
  }
  const WB_CARD = '.mo-typography_colors_danger, .mo-typography_color_danger, .mo-typography_colors_accent';
  function cardAmount(text) {
    const normalized = String(text).replace(/[\u200B-\u200D\uFEFF]/g, '').trim();
    const match = normalized.match(/^(\d[\d\s]*(?:[.,]\d{1,2})?)\s*(?:₽|руб\.?)$/u);
    return match ? money(match[1]) : null;
  }
  function walletNodes(doc) {
    return [...doc.querySelectorAll(WB_CARD)];
  }
  // Variant previews and recommendation cards can quote a different SKU on the same page.
  const WB_SECONDARY = 'a[href*="/catalog/"], [role="tooltip"], [role="dialog"], [class*="tooltip" i], [class*="popover" i], .product-card, [class*="productCard--"], [class*="variantPreview" i], [class*="recommend" i], [class*="carousel" i], [class*="review" i]';
  function wbPriceValues(doc) {
    const found = new Set();
    for (const node of walletNodes(doc)) {
      const price = cardAmount(node.innerText || '');
      if (price !== null && !node.closest(WB_SECONDARY) && rendered(node) && !struck(node, doc.documentElement)) found.add(price);
    }
    return found;
  }
  function wbWalletPrice(doc) {
    const found = wbPriceValues(doc);
    return found.size === 1 ? [...found][0] : null;
  }
  function labelledPrice(root, label) {
    if (!root) return null;
    const found = new Set();
    for (const leaf of [root, ...root.querySelectorAll('*')]) {
      // Payment labels can contain nested spans/icons. Read their rendered text,
      // not just childless nodes, and never use display:none prices.
      const labelText = ((leaf.innerText || '') + ' ' + (leaf.getAttribute('aria-label') || '')).replace(/[\u200B-\u200D\uFEFF]/g, '');
      if (!label.test(labelText)) continue;
      if (!rendered(leaf) || struck(leaf, root)) continue;
      let node = leaf;
      for (let depth = 0; node && depth < 5 && root.contains(node); depth++, node = node.parentElement) {
        if (struck(node, root)) break;
        const prices = [...new Set(amounts(node.innerText || ''))];
        if (prices.length > 1) break;
        if (prices.length === 1) {
          if (!otherOffer.test(offerLabel(node)) && !hasStruckAmount(node, root)) found.add(prices[0]);
          break;
        }
      }
    }
    return found.size === 1 ? [...found][0] : null;
  }
  // Ozon can render the bank label in separate spans or only as accessible text.
  function offerLabel(node) {
    return [node.innerText, node.getAttribute('aria-label')].filter(Boolean)
      .join(' ').replace(/[\u200B-\u200D\uFEFF]/g, '').trim();
  }
  const partnerLabel = /(?:^|[\s₽])с\s+банками(?=$|\s)/iu;
  const otherOffer = /другими\s+банками|без\s+(?:карты|скидки)|не\s+с\s+банками|(?:за\s*(?:1\s*)?|\/\s*)(?:л|кг|шт|мл|г)(?=с\s+банками|[^\p{L}]|$)|рассрочк|в\s+месяц/iu;
  const bankName = /(?:^|[^\p{L}\d])(?:ozon|озон)[\s_.-]*(?:банк|bank)(?!\p{L})/iu;
  function hasStruckAmount(row, root) {
    return [...row.querySelectorAll('*')].some(node =>
      rendered(node) && amounts(node.innerText || '').length && struck(node, root));
  }
  function showsOzonBank(row) {
    // Adjacent inline spans can concatenate the offer caption and the bank name.
    const text = (row.innerText || '').replace(/с\s+банками(?=(?:ozon|озон))/giu, '$& ');
    if (bankName.test(text)) return true;
    return [row, ...row.querySelectorAll('[aria-label],[title],img,svg,use')].some(node => {
      if (!rendered(node)) return false;
      const labels = ['aria-label', 'title', 'alt'].map(attr => node.getAttribute(attr) || '');
      if (node.localName === 'svg') labels.push(node.querySelector('title')?.textContent || '', node.querySelector('desc')?.textContent || '');
      if (node.localName === 'img' && node.currentSrc && !node.currentSrc.startsWith('data:')) {
        labels.push(node.currentSrc.split('?')[0].split(/[/#]/).pop());
      }
      // Only the icon file name or sprite symbol can identify the bank. The CDN host cannot.
      if (node.localName === 'img' || node.localName === 'use') {
        const resource = node.getAttribute('src') || node.getAttribute('href') || node.getAttribute('xlink:href') || '';
        if (resource && !resource.startsWith('data:')) labels.push(resource.split('?')[0].split(/[/#]/).pop());
      }
      return labels.some(label => bankName.test(label));
    });
  }
  function ozonPartnerOffers(root) {
    const offers = [];
    // Start at the smallest visible label and stop before another price or payment option.
    const labels = [root, ...root.querySelectorAll('*')].filter(node =>
      partnerLabel.test(offerLabel(node)) && rendered(node));
    const ancestors = new Set(labels.map(node => node.parentElement));
    for (const label of labels.filter(node => !ancestors.has(node))) {
      if (otherOffer.test(offerLabel(label))) continue;
      let candidate = null;
      for (let row = label; row && root.contains(row); row = row.parentElement) {
        const text = row.innerText || '';
        if (otherOffer.test(offerLabel(row)) || struck(row, root)) break;
        const prices = [...new Set(amounts(text))];
        if (prices.length > 1) break;
        if (!prices.length) continue;
        if (hasStruckAmount(row, root)) break;
        candidate = {price: prices[0], ozonBank: showsOzonBank(row)};
        if (candidate.ozonBank) break;
      }
      if (candidate) offers.push(candidate);
    }
    return offers;
  }
  function wbName(doc, current) {
    const clean = value => {
      const text = String(value || '').replace(/\s+/gu, ' ').trim();
      if (!text || /^(?:wildberries|вайлдберриз)\s*[-–—|]/iu.test(text) || !/\p{L}/u.test(text) || /^(?:wildberries|вайлдберриз|отзывы|рейтинг|характеристики|оценки|описание|проверка браузера|интернет-магазин.*wildberries)$/iu.test(text)) return '';
      if (/^(?:[★⭐]\s*)?\d(?:[.,]\d)?\s*(?:из\s*5|зв[её]зд[а-я]*|оцен[а-я]*|отзыв[а-я]*)$/iu.test(text)) return '';
      return text.slice(0, 300);
    };
    // Prefer a product-specific visible title. WB also uses headings for review scores.
    for (const selector of ['.product-page__title, [class*="productTitle--"], [data-testid="product-title"]', 'h1']) {
      for (const node of doc.querySelectorAll(selector)) {
        const name = clean(node.innerText);
        if (name && rendered(node) && !node.closest('a, aside, nav, [role="dialog"]')) return {name, name_source: 'heading'};
      }
    }
    if (!/^\d+$/.test(current.article)) return null;
    const sameArticle = url => {
      try {
        const target = ref(new URL(url, doc.baseURI).href);
        return target.market === 'wb' && target.article === current.article;
      }
      catch { return false; }
    };
    for (const script of doc.querySelectorAll('script[type="application/ld+json"]')) {
      let data;
      try { data = JSON.parse(script.textContent); } catch { continue; }
      for (const root of [].concat(data || [])) {
        for (const item of [root, ...([].concat(root?.['@graph'] || []))]) {
          if (![].concat(item?.['@type'] || []).includes('Product')) continue;
          const same = item.sku != null ? String(item.sku) === current.article : item.url && sameArticle(item.url);
          const name = same && typeof item.name === 'string' && clean(item.name);
          if (name) return {name, name_source: 'product_schema'};
        }
      }
    }
    const pageUrls = [doc.querySelector('link[rel="canonical"]')?.href, doc.querySelector('meta[property="og:url"]')?.content].filter(Boolean);
    const ogTitle = doc.querySelector('meta[property="og:title"]')?.content;
    for (const value of [ogTitle, doc.title]) {
      if (!value || pageUrls.some(url => !sameArticle(url))) continue;
      const sku = new RegExp(`(?:^|\\D)${current.article}(?!\\d)`);
      const productPageTitle = sameArticle(doc.URL) && (value === ogTitle || /(?:[|–—-]\s*|на\s+)wildberries\s*$/iu.test(value));
      if (!pageUrls.length && !sku.test(value) && !productPageTitle) continue;
      const name = clean(value.replace(/\s+купить\s.*$/iu, '').replace(/\s*(?:[|–—-]\s*|\sна\s+)wildberries.*$/iu, '')
        .replace(new RegExp(`\\s+(?:арт\\.?\\s*)?${current.article}\\s*$`, 'iu'), ''));
      if (name) return {name, name_source: 'metadata'};
    }
    return null;
  }
  function wbSeller(doc) {
    const sellers = new Set();
    for (const node of doc.querySelectorAll('a[href*="/seller/"]')) {
      try {
        const link = new URL(node.href);
        const id = link.pathname.match(/^\/seller\/(\d+)\/?$/)?.[1];
        if (id && link.protocol === 'https:' && ['www.wildberries.ru', 'wildberries.ru'].includes(link.hostname)) sellers.add(id);
      } catch { /* Not a public seller link. */ }
    }
    return sellers.size === 1 ? [...sellers][0] : '';
  }
  const wbStockSecondary = WB_SECONDARY + ', [class*="size-selector" i], [class*="sizeSelector" i], [role="option"], [role="listbox"], [class*="otherSeller" i]';
  const wbText = value => (value || '').replace(/[\u200B-\u200D\uFEFF]/g, '').replace(/\s+/gu, ' ').trim();

  // WB can draw the two labels using plain nested elements with no buy-box or button semantics.
  function wbStockPair(doc, current, details) {
    const body = doc.body;
    if (!body) return false;
    const text = wbText(body.innerText);
    const hasSku = /^\d+$/.test(current.article) &&
      new RegExp('(?:^|[^а-яё])артикул\\s*[:№]?\\s*' + current.article + '(?!\\d)', 'iu').test(text);
    const hasStock = /нет в наличии/iu.test(text);
    const hasFavorite = /в избранное|в избранном/iu.test(text);
    if (details) Object.assign(details, {articleShown: hasSku, stockTextShown: hasStock, favoriteTextShown: hasFavorite, paired: false});
    if (!hasSku || !hasStock || !hasFavorite) return false;

    const walker = doc.createTreeWalker(body, 4);
    const stocks = new Set(), favorites = new Set();
    let chunk;
    while ((chunk = walker.nextNode())) {
      if (!/наличии|избранно/iu.test(chunk.nodeValue)) continue;
      for (let node = chunk.parentElement; node && node !== body; node = node.parentElement) {
        if (node.matches('head,script,style,template,noscript')) break;
        if ((node.textContent || '').trim().length > 100) break;
        const value = wbText(node.innerText);
        const isStock = /^нет в наличии$/iu.test(value);
        if (!isStock && !/^в избранно[ем]$/iu.test(value)) continue;
        if (node.closest(wbStockSecondary + ',[hidden],[inert],[aria-hidden="true"],nav') || !rendered(node)) break;
        (isStock ? stocks : favorites).add(node);
        break;
      }
    }
    for (const stock of stocks) {
      for (let group = stock.parentElement; group; group = group.parentElement) {
        if (group.matches('html,body,main,[role="main"]') ||
            group.closest('[itemprop="description"], [class*="description" i]') ||
            group.querySelector('h1,a[href*="/catalog/"]') || wbText(group.innerText).length > 220) break;
        for (const favorite of favorites) {
          if (!group.contains(favorite) || !(stock.compareDocumentPosition(favorite) & 4)) continue;
          const statusRect = stock.getBoundingClientRect(), actionRect = favorite.getBoundingClientRect();
          const gap = actionRect.top - statusRect.bottom;
          if (gap < -2 || gap > Math.max(80, 3 * statusRect.height)) continue;
          if (details) details.paired = true;
          return true;
        }
      }
    }
    return false;
  }
  function wbSoldOutPanel(doc, current) {
    const actions = 'button, [role="button"], a';
    const unavailable = /^(?:нет в наличии|(?:этого )?товара (?:временно )?нет в наличии|(?:этот )?товар закончился|товар временно отсутствует)$/iu;
    const stockAction = /^(?:в избранное|в избранном|добавить в избранное|сообщить о поступлении|уведомить о поступлении)$/iu;
    const purchaseText = /^(?:в корзину|добавить в корзину|купить(?: сейчас| в один клик)?)$/iu;
    const buyBox = '.product-page__order, .order-block, [class*="orderBlock" i], [class*="buyBlock" i], [data-testid="buy-box"]';
    const secondary = wbStockSecondary;
    const normalize = wbText;
    const matchesText = (node, pattern) => {
      const aria = node.getAttribute('aria-label');
      return (pattern.test(normalize(node.textContent)) || pattern.test(normalize(aria))) &&
        (pattern.test(normalize(node.innerText)) || pattern.test(normalize(aria))) &&
        !node.closest('[hidden], [aria-hidden="true"]') && rendered(node);
    };
    const label = node => node && !node.closest(secondary + ',a') && !node.querySelector(actions) &&
      (!node.closest('button,[role="button"]') || node.matches('button:disabled,[role="button"][aria-disabled="true"]')) &&
      matchesText(node, unavailable);
    const labels = 'h1,h2,h3,h4,[role="heading"],p,span,b,strong,div,button,[role="button"]';
    const controls = [...doc.querySelectorAll(actions)];
    const canBuy = () => controls.some(node => matchesText(node, purchaseText) && !node.closest(secondary) &&
      !node.matches(':disabled,[aria-disabled="true"]'));
    // WB gives the main unavailable heading a CSS-module class. Its suffix changes between builds.
    for (const heading of doc.querySelectorAll('h2[class*="soldOutProduct--"]')) {
      if ([...heading.classList].some(token => token.startsWith('soldOutProduct--')) &&
          label(heading) && !heading.closest('[inert],nav,[itemprop="description"],[class*="description" i]') &&
          !canBuy() && !wbPriceValues(doc).size) return true;
    }
    // The main order panel can lose its favorite CTA or render the stock label inside a disabled button.
    for (const panel of doc.querySelectorAll(buyBox)) {
      if (!panel.closest(secondary) && [...panel.querySelectorAll(labels)].some(label)) return !canBuy();
    }
    for (const favorite of controls) {
      if (!matchesText(favorite, stockAction) || favorite.closest(secondary)) continue;
      for (let child = favorite; child.parentElement; child = child.parentElement) {
        const panel = child.parentElement;
        if (panel.matches('body, main, [role="main"], html') || panel.querySelector('a[href*="/catalog/"]') ||
            [...panel.querySelectorAll('h1')].some(node => !matchesText(node, unavailable))) break;
        if (label(child.previousElementSibling)) return !canBuy();
        if ((panel.matches('aside') || panel.querySelector('a[href*="/seller/"]')) &&
            [...panel.querySelectorAll(labels)].some(label)) return !canBuy();
      }
    }
    return wbStockPair(doc, current) && !canBuy() && wbPriceValues(doc).size === 0;
  }
  function soldOut(doc, current) {
    const controls = 'a, [role="link"], button, [role="button"]';
    const isLabel = node => node && rendered(node) && !node.closest(controls) && !node.querySelector(controls) &&
      /^(?:товар закончился|этот товар закончился|нет в наличии)$/iu.test((node.innerText || '').replace(/[\u200B-\u200D\uFEFF]/g, '').replace(/\s+/gu, ' ').trim());
    if (current.view === 'sold_out_search' && current.market === 'ozon') {
      // Only the verified product_id redirect may use this label outside h1.
      // Search cards and their prices are never used as the monitored product.
      const walker = doc.createTreeWalker(doc.body || doc.documentElement, 4);
      let text;
      while ((text = walker.nextNode())) {
        if (!/товар|наличии/iu.test(text.textContent || '')) continue;
        let node = text.parentElement;
        for (let depth = 0; node && depth < 3; depth++, node = node.parentElement) {
          if (isLabel(node)) return {kind: 'sold_out', availability: 'out_of_stock', evidence: 'ozon_sold_out_search'};
        }
      }
    } else if (isLabel(doc.querySelector('h1'))) {
      return {kind: 'sold_out', availability: 'out_of_stock', evidence: 'product_sold_out_heading'};
    } else if (current.market === 'wb' && wbSoldOutPanel(doc, current)) {
      return {kind: 'sold_out', availability: 'out_of_stock', evidence: 'wb_sold_out_purchase_panel'};
    }
    return null;
  }
  function ozonScreen(doc) {
    const sellers = new Set();
    for (const anchor of doc.querySelectorAll('[data-widget="webCurrentSeller"] a[href*="/seller/"]')) {
      const id = anchor.href.match(/\/seller\/(?:[^/]*-)?(\d+)\/?/)?.[1];
      if (id) sellers.add(id);
    }
    const seller = sellers.size === 1 ? [...sellers][0] : '';
    const title = doc.querySelector('h1')?.innerText?.trim();
    if (!title) return {seller, reason:'Не найден заголовок товара.'};
    const roots = [...doc.querySelectorAll('[data-widget="webPrice"]')].filter(node =>
      !node.closest('[hidden],[inert],[aria-hidden="true"]') && rendered(node));
    if (!roots.length) return {seller, reason:'Не найден видимый блок цены.'};
    if (roots.length > 1) return {seller, reason:'Вижу несколько блоков цены.'};
    const root = roots[0];
    let price;
    const partners = [root, ...root.querySelectorAll('[aria-label]')].some(node =>
      rendered(node) && /с\s+банками/iu.test(offerLabel(node)));
    if (partners) {
      const offers = ozonPartnerOffers(root);
      const confirmed = new Set(offers.filter(offer => offer.ozonBank).map(offer => offer.price));
      if (!confirmed.size) return {seller,reason:offers.length ?
        'У цены «С банками» не удалось подтвердить Ozon Банк.' :
        'Не удалось выделить одну цену в строке «С банками».'};
      if (confirmed.size !== 1) return {seller,reason:'У Ozon Банка несколько разных цен.'};
      price = [...confirmed][0];
    } else {
      price = labelledPrice(root, /(?:с\s*)?(?:ozon|озон)\s*карт(?:ой|а|е)/iu);
    }
    if (price === null) return {seller,reason:'Не удалось связать цену с подписью Ozon Карты.'};
    return {kind:'visible',name:title,price,currency:'RUB',price_kind:'ozon_card',seller};
  }
  function visible(doc, current, unavailable = soldOut(doc, current)) {
    if (current.view === 'sold_out_search' || unavailable) return null;
    if (current.market === 'ozon') {
      const snapshot = ozonScreen(doc);
      return snapshot.kind === 'visible' ? snapshot : null;
    } else {
      const price = wbWalletPrice(doc);
      if (price === null) return null;
      const title = wbName(doc, current) || (/^\d+$/.test(current.article || '') && {name: current.article, name_source: 'article'});
      if (title) return {kind: 'visible', ...title, price, currency: 'RUB', price_kind: 'wb_wallet', seller: wbSeller(doc)};
    }
    return null;
  }
  function diagnose(doc, current) {
    const matched = soldOut(doc, current) || visible(doc, current, null);
    const wbSource = matched?.name_source || (current.market === 'wb' && wbName(doc, current)?.name_source);
    const titleSource = current.market === 'wb' ? (wbSource === 'article' ? null : wbSource) : (doc.querySelector('h1')?.innerText?.trim() ? 'heading' : null);
    const titleFound = Boolean(titleSource);
    const cardPrices = current.market === 'wb' ? [...wbPriceValues(doc)]
      : matched?.price_kind === 'ozon_card' ? [matched.price] : [];
    const reason = matched ? null : current.market === 'wb'
      ? cardPrices.length > 1 ? 'На странице разные подтверждённые цены по WB Карте' : 'Цена по WB Карте не подтверждена'
      : !titleFound ? 'Не найден заголовок карточки Ozon' : 'Цена по Ozon Карте не подтверждена';
    const reasonCode = matched ? null : current.market === 'wb'
      ? cardPrices.length > 1 ? 'ambiguous_card_price' : 'card_price_missing'
      : !titleFound ? 'title_missing' : 'card_price_missing';
    const selector = current.market === 'wb' ? WB_CARD : '[data-widget="webPrice"]';
    const stock = {};
    if (current.market === 'wb') wbStockPair(doc, current, stock);
    return {...(current.market === 'wb' ? {wbStock: stock} : {}), report_version: 1, market: current.market, article: current.article, variant: current.variant,
      price_kind: current.market === 'wb' ? 'wb_wallet' : 'ozon_card',
      walletNodes: current.market === 'wb' ? walletNodes(doc).slice(0, 20).map(node => ({
        tag: node.tagName, className: String(node.className).slice(0, 300), prices: amounts(node.innerText || ''),
        visible: rendered(node), struck: struck(node, doc.documentElement), parsedPrice: cardAmount(node.innerText || '')
      })) : [],
      titleFound, nameSource: matched?.name_source || titleSource || null, cardPrices, reasonCode, reason, matched,
      // No HTML, links, cookies, customer names or delivery addresses leave the page.
      roots: [...doc.querySelectorAll(selector)].slice(0, 5).map(root => ({
        className: String(root.className).slice(0, 200),
        ...(current.market === 'ozon' && /с\s+банками/iu.test(root.innerText || '') ? {partnerOffers: ozonPartnerOffers(root)} : {}),
        prices: amounts(root.innerText || '').slice(0, 20),
        hasNonWalletLabel: /без\s*(?:(?:wb|вб)\s*)?кошелька/iu.test(root.innerText || ''),
        nodes: [...root.querySelectorAll('*')].filter(node => amounts(node.innerText || '').length === 1).slice(0, 40).map(node => ({
          tag: node.tagName, className: String(node.className).slice(0, 200),
          prices: amounts(node.innerText || ''), visible: rendered(node), struck: struck(node, root)
        }))
      }))};
  }
  const api = {ref, money, amounts, cardAmount, cleanOzon, cleanWb, visible, ozonScreen, soldOut, diagnose, wbPriceValues};
  globalThis.PaintWatchExtract = api;
  if (typeof module !== 'undefined') module.exports = api;
})();
