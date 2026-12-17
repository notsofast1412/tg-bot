const {test} = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
function popup(reply, {tabs, scripting} = {}) {
  const calls = [], saved = [], elements = {};
  for (const id of ['key', 'status', 'cleanupResult', 'lightweight', 'turbo', 'autoCleanup', 'cleanup', 'connect', 'check', 'open', 'diagnose', 'report']) {
    elements[id] = {value: '', textContent: '', hidden: true, focus() {}, select() { this.selected = true; }};
  }
  const context = vm.createContext({URL, document: {getElementById: id => elements[id]},
    chrome: {tabs, scripting, storage: {local: {get: async () => ({}), set: async value => {saved.push(JSON.parse(JSON.stringify(value)));}, remove: async key => {saved.push({removed: key});}}, onChanged: {addListener() {}}},
      runtime: {getManifest: () => ({version: '0.4.13'}), sendMessage: async message => { calls.push(message); return reply; }}}});
  vm.runInContext(fs.readFileSync(path.join(__dirname, '..', 'extractor.js'), 'utf8'), context);
  vm.runInContext(fs.readFileSync(path.join(__dirname, '..', 'popup.js'), 'utf8'), context);
  return {elements, calls, saved};
}
const wbUrl = 'https://www.wildberries.ru/catalog/1465812923/detail.aspx';
test('Chrome diagnostics query the popup-bound active tab and target only that tab', async () => {
  for (const tab of [{id: 81, url: wbUrl}, {id: 81}]) {
    const calls = [];
    const tabs = {query: async query => {
      assert.deepEqual({...query}, {active: true, currentWindow: true});
      return [tab];
    }};
    const scripting = {executeScript: async options => {
      assert.equal(options.target.tabId, 81);
      if (!tab.url && !calls.length) { calls.push('url'); return [{frameId: 0, result: wbUrl}]; }
      if (options.files) { calls.push(options.files[0]); return [{frameId: 0}]; }
      calls.push('report');
      return [{frameId: 0, result: {article: '1465812923', matched: {price: 108500, price_kind: 'wb_wallet'}}}];
    }};
    const e = popup(undefined, {tabs, scripting});
    await e.elements.diagnose.onclick();
    assert.deepEqual(calls, [...(tab.url ? [] : ['url']), 'extractor.js', 'report']);
    const report = JSON.parse(e.elements.report.value);
    assert.equal(report.matched.price, 108500);
    assert.equal(report.extension_version, '0.4.13');
    assert.equal(e.elements.report.selected, true);
    assert.deepEqual(e.calls, []); // Neither the worker nor the desktop app chooses the target.
  }
});
test('diagnostics do not choose a different tab or inject into an unsupported page', async () => {
  for (const result of [[], [{id: 1}, {id: 2}], [{id: -1}], [{id: 3, url: 'https://example.com/'}]]) {
    let injections = 0;
    const e = popup(undefined, {tabs: {query: async () => result},
      scripting: {executeScript: async () => { injections++; }}});
    await e.elements.diagnose.onclick();
    assert.ok(JSON.parse(e.elements.report.value).error);
    assert.equal(injections, 0);
  }
});
test('diagnostics report denied host access and missing frame results', async () => {
  for (const [executeScript, expected] of [
    [async () => { throw Error('denied'); }, /не разрешил/],
    [async () => [{frameId: 0}], /не вернул отчёт/]
  ]) {
    const e = popup(undefined, {tabs: {query: async () => [{id: 1, url: wbUrl}]}, scripting: {executeScript}});
    await e.elements.diagnose.onclick();
    assert.match(JSON.parse(e.elements.report.value).error, expected);
  }
});
test('an undefined diagnostic response shows a recovery instruction', async () => {
  const e = popup(undefined);
  await e.elements.diagnose.onclick();
  assert.notEqual(e.elements.report.value, 'undefined');
  assert.match(e.elements.report.value, /Расширение не вернуло отчёт/);
  assert.match(e.elements.report.value, /Приложение для диагностики не требуется/);
});
test('an undefined connection response is handled without a TypeError', async () => {
  const e = popup(undefined);
  await e.elements.connect.onclick();
  assert.match(e.elements.status.textContent, /Расширение не ответило/);
});
test('the media-saving checkbox defaults on and saves an explicit opt-out', async () => {
  const e = popup({ok: true});
  await Promise.resolve();
  assert.equal(e.elements.lightweight.checked, true);
  e.elements.lightweight.checked = false;
  await e.elements.lightweight.onchange();
  assert.deepEqual(e.saved, [{lightweight: false}]);
  assert.match(e.elements.status.textContent, /новым проверкам/);
});
test('automatic cleanup defaults on and disabling it resets its saved deadline', async () => {
  const e = popup({ok: true});
  await Promise.resolve();
  assert.equal(e.elements.autoCleanup.checked, true);
  e.elements.autoCleanup.checked = false;
  await e.elements.autoCleanup.onchange();
  assert.deepEqual(e.saved, [{autoCleanup: false}, {removed: 'cleanupNextAt'}]);
  assert.match(e.elements.status.textContent, /выключена/);
  assert.equal(e.calls[0].type, 'paintwatch.tick');
});
test('cleanup button requests a paused sweep and displays a rejected request', async () => {
  const e = popup({ok: true});
  await e.elements.cleanup.onclick();
  assert.equal(e.calls[0].type, 'paintwatch.cleanup');
  assert.match(e.elements.status.textContent, /проверки приостанавливаются/);
  const rejected = popup({error: 'Сначала подключите расширение'});
  await rejected.elements.cleanup.onclick();
  assert.match(rejected.elements.status.textContent, /Сначала подключите/);
});

test('Turbo is opt-in, independent of lightweight and can be switched back off', async () => {
  const e = popup({ok: true});
  await Promise.resolve();
  assert.equal(e.elements.turbo.checked, false);
  for (const value of [true, false]) {
    e.elements.turbo.checked = value;
    await e.elements.turbo.onchange();
    assert.deepEqual(e.saved.at(-1), {turbo: value});
    assert.equal(e.elements.lightweight.checked, true);
    assert.equal(e.elements.autoCleanup.checked, true);
  }
});
