const el = id => document.getElementById(id);
const money = amount => new Intl.NumberFormat('ru-RU', {
  style:'currency', currency:'RUB', minimumFractionDigits:0, maximumFractionDigits:2
}).format(amount/100);
let target = null;
let pending = null;
let busy = false;

function report(message, ok = false) {
  el('result').textContent = message;
  el('result').className = ok ? 'ok' : '';
}
function refresh() {
  el('saved').textContent = target
    ? 'Артикул ' + target.article + '  ·  ' + money(target.price) +
      (target.manual ? '  ·  вручную' : '  ·  с экрана')
    : '';
  el('manual').hidden = !pending;
  el('remember').disabled = el('amount').disabled = el('saveManual').disabled = busy;
  el('compare').disabled = busy || !target;
}
function parseManual(value) {
  const match = value.trim().match(/^(\d{1,9}|\d{1,3}(?:[ \u00a0\u202f]\d{3}){1,2})(?:[.,](\d{1,2}))?[ \u00a0\u202f]*₽?$/u);
  if (!match) return null;
  const price = Number(match[1].replace(/\s/gu,''))*100 + Number((match[2] || '').padEnd(2,'0'));
  return price > 0 && price <= 1e10 ? price : null;
}
async function run(action) {
  if (busy) return;
  const remember = action !== 'compare';
  const price = action === 'manual' ? parseManual(el('amount').value) : null;
  if (action === 'manual' && (!price || !pending)) {
    report('Введи одну положительную сумму в рублях, без цены за литр или скидки.');
    return;
  }
  if (!remember && !target) return;
  busy = true;
  if (action === 'auto') {
    target = pending = null;
    el('amount').value = '';
  }
  refresh();
  report(action === 'auto' ? 'Ищу цену на странице…' : 'Проверяю…');
  try {
    if (action === 'auto') await chrome.storage.session.remove('target');
    const [tab] = await chrome.tabs.query({active:true,currentWindow:true});
    if (!tab?.url || !/^https:\/\/www\.ozon\.ru\/product\/(?:[^/]+-)?\d+\/?(?:[?#]|$)/.test(tab.url)) {
      report('Открой товар на www.ozon.ru в активной вкладке Chrome.');
      return;
    }
    const [init] = await chrome.scripting.executeScript({target:{tabId:tab.id},files:['extractor.js','compare.js']});
    if (action === 'manual' && (pending.documentId !== init.documentId || tab.id !== pending.tabId)) {
      pending = null;
      report('Страница изменилась. Начни с первой кнопки.');
      return;
    }
    const manual = action === 'manual' ? {article:pending.article,price} : null;
    const [answer] = await chrome.scripting.executeScript({
      target:{tabId:tab.id,documentIds:[init.documentId]},
      func:(snapshot,typed) => globalThis.pwCompare(snapshot,typed),
      args:[remember ? null : target,manual]
    });
    const data = answer?.result;
    if (!data || data.error) {
      pending = null;
      report(data?.error || 'Дождись загрузки товара и открой окно сверки заново.');
      return;
    }
    if (data.needsPrice) {
      pending = {article:data.article,documentId:init.documentId,tabId:tab.id};
      el('reason').textContent = 'Артикул ' + data.article + '. ' + data.reason +
        ' Если видишь цену с Ozon Картой или Ozon Банком, введи её вручную.';
      report('');
      return;
    }
    if (remember) {
      await chrome.storage.session.set({target:data});
      pending = null;
      target = data;
      report('Цена сохранена. Перейди на другую карточку и нажми «Сравнить с ответом Ozon».',true);
      return;
    }
    const equal = data.price === target.price;
    const seller = {same:'Продавец совпал.', different:'Продавцы различаются.', unknown:'Продавец не подтверждён.'};
    report((equal ? 'Цены совпали.' : 'Цены различаются.') +
      (target.manual ? '\nВведено вручную ' : '\nНа экране ') + money(target.price) +
      '\nВ ответе ' + money(data.price) + ' за ' + data.ms + ' мс\n' +
      seller[data.sellerStatus] + (data.available ? '' : ' Наличие не подтверждено.'),
      equal && data.sellerStatus === 'same' && data.available);
  } catch {
    report('Не удалось прочесть карточку. Проверь доступ расширения к вкладке Ozon.');
  } finally {
    busy = false;
    refresh();
    if (pending) el('amount').focus();
  }
}
chrome.storage.session.get('target').then(data => {
  if (data.target && Date.now()-data.target.at <= 300000) target = data.target;
  else if (data.target) report('Прошло больше пяти минут. Запомни свежую цену первого товара.');
  refresh();
});
el('remember').onclick = () => run('auto');
el('manual').onsubmit = event => {event.preventDefault(); run('manual');};
el('compare').onclick = () => run('compare');
