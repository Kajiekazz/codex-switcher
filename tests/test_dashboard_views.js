const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const html = fs.readFileSync(path.join(__dirname, '../codex_switcher/dashboard.html'), 'utf8');
const panel = fs.readFileSync(path.join(__dirname, '../extension/theme-init.js'), 'utf8');
function extract(start, end) {
  const a = html.indexOf('  function ' + start + '(');
  const b = html.indexOf('  function ' + end + '(', a);
  assert.ok(a > 0 && b > a, start);
  return html.slice(a, b);
}

function paint(script, { saved, cached, query = '', prefersDark = false } = {}) {
  const root = { dataset: { theme: saved }, classList: { toggle(key, value) {
    assert.equal(key, 'dark');
    root.dark = value;
  } } };
  vm.runInNewContext(script, {
    document: { documentElement: root }, window: { matchMedia: () => ({matches: prefersDark}) },
    localStorage: { getItem() { if (cached === undefined) throw Error('blocked'); return cached; } },
    location: {search: query}, URLSearchParams,
  });
  return [root.dataset.theme, root.dark];
}

test('dashboard and side panel default to dark before paint, even without local storage', () => {
  const bootstrap = html.match(/<script>([\s\S]*?)<\/script>/)[1];
  for (const script of [bootstrap, panel]) {
    assert.deepEqual(paint(script), ['dark', true]);
    assert.deepEqual(paint(script, {cached:'unknown'}), ['dark', true]);
    assert.deepEqual(paint(script, {cached:'light', prefersDark:true}), ['light', false]);
    assert.deepEqual(paint(script, {cached:'auto'}), ['auto', false]);
    assert.deepEqual(paint(script, {cached:'auto', prefersDark:true}), ['auto', true]);
  }
  assert.deepEqual(paint(bootstrap, {saved:'light', cached:'dark'}), ['light', false]);
  assert.deepEqual(paint(bootstrap, {saved:'dark', query:'?theme=light'}), ['light', false]);
  assert.deepEqual(paint(bootstrap, {saved:'light', query:'?theme=invalid'}), ['light', false]);
});

const status = vm.runInNewContext(extract('extensionStatus', 'renderExtension') + '\nextensionStatus');
const {version} = require('../extension/manifest.json');
const ext = {present:true, version};
const chrome = {browser:'Chrome', profile:'Default', version, enabled:true};
const edge = {...chrome, browser:'Edge'};
test('extension inventory is scoped to the chosen browser and distinguishes profile states', () => {
  const data = {extension:ext, installed:true, matches:[
    chrome, {...edge, enabled:false}, {...chrome, profile:'Work', id_mismatch:true},
    {...chrome, version:'0.7.5', profile:'Other'}]};
  assert.equal(status(data, 'Edge').label, '已停用');
  assert.equal(status(data, 'Chrome Beta').label, '未检测到');
  const result = status(data, 'Chrome');
  assert.equal(result.label, '已启用');
  assert.deepEqual(Array.from(result.matches, m => m.status), ['已启用', '其他目录', '版本不同']);
  assert.equal(Object.hasOwn(chrome, 'status'), false);
});

test('a disabled, outdated, missing or other-directory copy is never described as ready', () => {
  for (const [record, label] of [
    [{enabled:false, id_mismatch:true}, '已停用'], [{version:'0.7.0'}, '版本不同'],
    [{id_mismatch:true}, '其他目录'], [{enabled:undefined}, '已安装'],
  ]) {
    const result = status({extension:ext, matches:[{...chrome, ...record}]}, 'Chrome');
    assert.equal(result.label, label);
    assert.notEqual(result.tone, 'ok');
  }
  assert.equal(status({extension:{present:false}, matches:[chrome]}, 'Chrome').label, '目录异常');
  assert.equal(status({ok:false, extension:ext, matches:[chrome]}, 'Chrome').label, '目录异常');
});

test('activity feed merges records in time order without inventing success or dates', () => {
  const rows = vm.runInNewContext(extract('activityRows','paintActivity') + '\nactivityRows', {
    autoResultLabel: value => value, shortId: id => id.slice(0,8), goalResultLabel: x => x.ok ? '完成' : '失败',
    GOAL_STATE_LABEL: {failed:'失败'},
  });
  const events = [{ts:'2026-01-01T01:00Z',event:'quota_recovered',email:'demo@example.com'},
    {ts:'invalid',event:'switched'}, {ts:'2026-01-01T03:00Z',event:'switched',
      previous_email:'one@example.com',target_email:'two@example.com'}];
  const tasks = { resumeQueue: { items: [{thread_id:'item',title:'示例任务'}] },
    history: [{finished_at:'2026-01-01T02:00Z',state:'failed',results:[{thread_id:'item',ok:false,error:'timeout'}]}] };
  const result = rows({recent_events:events},tasks);
  assert.deepEqual(Array.from(result, row => row.group), ['switch','resume','quota']);
  assert.match(result[0].title,/one@example.com → two@example.com/);
  assert.match(result[1].title,/失败/);
  assert.match(result[1].details[0],/示例任务.*timeout/);
  assert.equal(rows({},{}).length,0);
});
