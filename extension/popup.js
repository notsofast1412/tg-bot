const cleanupResult = document.getElementById('cleanupResult');
const key = document.getElementById('key');
const status = document.getElementById('status');
const lightweight = document.getElementById('lightweight');
const autoCleanup = document.getElementById('autoCleanup');
const cleanupMinutes = document.getElementById('cleanupMinutes');
chrome.storage.local.get(['cleanupMinutes', 'key', 'status', 'lightweight', 'autoCleanup', 'lastCleanupMessage']).then(saved => { cleanupMinutes.value = String(saved.cleanupMinutes || 30); cleanupResult.textContent = saved.lastCleanupMessage || ''; key.value = saved.key || ''; status.textContent = saved.status || 'Вставьте код подключения'; lightweight.checked = saved.lightweight !== false; autoCleanup.checked = saved.autoCleanup !== false; });
cleanupMinutes.onchange = async () => {
  try {
    const minutes = Number(cleanupMinutes.value);
    if (![10, 15, 30, 60, 120].includes(minutes)) throw Error();
    await chrome.storage.local.set({cleanupMinutes: minutes});
    await chrome.storage.local.remove('cleanupNextAt');
    status.textContent = 'Период сохранён — ' + minutes + ' мин';
    await chrome.runtime.sendMessage({type: 'paintwatch.tick'});
  } catch { status.textContent = 'Не удалось сохранить период очистки'; }
};
autoCleanup.onchange = async () => {
  try {
    await chrome.storage.local.set({autoCleanup: autoCleanup.checked});
    await chrome.storage.local.remove('cleanupNextAt');
    status.textContent = autoCleanup.checked ? 'Автоочистка включена. Следующий запуск через ' + cleanupMinutes.value + ' мин' : 'Автоочистка выключена';
    await chrome.runtime.sendMessage({type: 'paintwatch.tick'});
  } catch { status.textContent = 'Не удалось сохранить настройку автоочистки'; }
};
lightweight.onchange = async () => {
  try {
    await chrome.storage.local.set({lightweight: lightweight.checked});
    status.textContent = 'Настройка применяется к новым проверкам';
  } catch { status.textContent = 'Не удалось сохранить настройку загрузки фото и видео'; }
};
document.getElementById('connect').onclick = async () => {
  try {
    const result = await chrome.runtime.sendMessage({type: 'paintwatch.connect', key: key.value});
    status.textContent = result?.ok ? 'Подключено. Запустите мониторинг или разовую проверку в приложении' : result?.error || 'Расширение не ответило. Обновите его в chrome://extensions';
  } catch { status.textContent = 'Не удалось подключиться'; }
};
document.getElementById('check').onclick = () => chrome.runtime.sendMessage({type: 'paintwatch.tick'});
document.getElementById('open').onclick = async () => {
  const result = await chrome.runtime.sendMessage({type: 'paintwatch.open'});
  if (result?.error) status.textContent = result.error;
};
document.getElementById('cleanup').onclick = async () => {
  try {
    const result = await chrome.runtime.sendMessage({type: 'paintwatch.cleanup'});
    status.textContent = result?.ok ? 'Очистка запрошена. Новые проверки приостанавливаются' : result?.error || 'Расширение не ответило';
  } catch { status.textContent = 'Не удалось запустить очистку вкладок'; }
};
chrome.storage.onChanged.addListener(changes => { if (changes.lastCleanupMessage) cleanupResult.textContent = changes.lastCleanupMessage.newValue; if (changes.status) status.textContent = changes.status.newValue; });

async function diagnoseActiveTab() {
  const tabs = await chrome.tabs.query({active: true, currentWindow: true});
  if (tabs.length !== 1 || !Number.isInteger(tabs[0].id) || tabs[0].id < 0) {
    return {error: 'Браузер не определил вкладку. Откройте меню PaintWatch заново на странице товара'};
  }
  const [tab] = tabs;
  let url = tab.url;
  if (!url) {
    try {
      const frames = await chrome.scripting.executeScript({target: {tabId: tab.id}, func: () => location.href});
      url = frames.find(frame => frame.frameId === 0)?.result;
    } catch { return {error: 'Браузер не предоставил адрес вкладки. Проверьте доступ PaintWatch к сайту'}; }
  }
  try { PaintWatchExtract.ref(url); }
  catch { return {error: 'Откройте карточку WB или Ozon в активной вкладке браузера'}; }
  try {
    // Read using the current packaged extractor, even in a tab opened before extension update.
    await chrome.scripting.executeScript({target: {tabId: tab.id}, files: ['extractor.js']});
    const frames = await chrome.scripting.executeScript({target: {tabId: tab.id}, func: () => {
      try {
        const parser = globalThis.PaintWatchExtract;
        return parser.diagnose(document, parser.ref(location.href));
      } catch { return {error: 'Не удалось прочитать блок цены. Дождитесь загрузки карточки и повторите'}; }
    }});
    const data = frames.find(frame => frame.frameId === 0)?.result;
    if (!data || typeof data !== 'object' || Array.isArray(data)) return {error: 'Браузер не вернул отчёт. Проверьте доступ расширения к этой площадке'};
    return {...data, extension_version: chrome.runtime.getManifest().version};
  } catch {
    return {error: 'Браузер не разрешил чтение карточки. Проверьте доступ PaintWatch к сайту в настройках расширения'};
  }
}
document.getElementById('diagnose').onclick = async () => {
  const report = document.getElementById('report');
  report.hidden = false;
  try {
    report.value = 'Читаем блок цены…';
    const data = await diagnoseActiveTab();
    report.value = JSON.stringify(data, null, 2);
    report.focus(); report.select();
  } catch { report.value = 'Расширение не вернуло отчёт. Откройте меню PaintWatch заново на странице товара и повторите. Приложение для диагностики не требуется'; }
};
