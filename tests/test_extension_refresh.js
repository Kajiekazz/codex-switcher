const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const source = fs.readFileSync(path.join(__dirname, '../extension/sidepanel.js'), 'utf8');
// Keep production event bindings and request/render functions, but start each
// refresh explicitly. All HTTP requests and browser APIs are local doubles.
const script = source.slice(0, source.indexOf('\ninitNotifyToggle();'));
const settle = () => new Promise(resolve => setImmediate(resolve));

function harness({ address = 'http://127.0.0.1:8787', stream = false, responsive = false } = {}) {
  const nodes = new Map(), calls = [], timers = new Map(), messages = [], streams = [], tabs = [];
  let addressChanged = null;
  let timerId = 0;
  const node = id => {
    if (!nodes.has(id)) nodes.set(id, {
      children: [], value: '', checked: false, disabled: false, hidden: false,
      style: {}, dataset: {}, listeners: {}, _text: '',
      set textContent(value) { this._text = value; this.children = []; },
      get textContent() { return this._text; },
      appendChild(child) { this.children.push(child); if (this.children.length === 1) this.value = child.value; },
      addEventListener(event, fn) { this.listeners[event] = fn; },
      classList: { toggle() {}, contains() { return false; } },
    });
    return nodes.get(id);
  };
  const document = { hidden: false, querySelector: node, getElementById: id => node('#' + id),
    documentElement: node('html'), addEventListener() {} };
  const context = vm.createContext({
    document, AbortController, console,
    // A verified connection is supplied here; discovery is tested separately.
    CodexLocalService: { fetch: (path, options) => context.fetch(address + path, options),
      connectionFailed() {}, isResponsive: async () => responsive,
      onChange(fn) { addressChanged = fn; }, resolve: async () => address },
    EventSource: stream ? class {
      constructor(url) { this.url = url; this.closed = false; streams.push(this); }
      close() { this.closed = true; }
    } : undefined,
    Option: function(text, value) { this.text = text; this.value = value; },
    setTimeout(fn, ms) { const id = ++timerId; timers.set(id, { fn, ms }); return id; },
    clearTimeout(id) { timers.delete(id); },
    window: { matchMedia: () => ({ matches: false, addEventListener() {} }), addEventListener() {}, confirm: () => true },
    localStorage: { setItem() {} },
    chrome: { runtime: { getManifest: () => ({ version: 'test' }),
      sendMessage(message, callback) { messages.push(message); if (callback) callback(); } },
      tabs: { create(value) { tabs.push(value); } } },
    fetch(url, options) {
      return new Promise((resolve, reject) => {
        const call = { path: url.replace(address, ''), options, resolve, reject, done: false };
        calls.push(call);
        options.signal.addEventListener('abort', () => {
          call.done = true;
          reject(Object.assign(new Error('aborted'), { name: 'AbortError' }));
        });
      });
    },
  });
  vm.runInContext(script + '\nglobalThis.ui = { renderQuota, refresh, refreshStatus, refreshQuota, setQuotaIdentity, acceptQuota, suspendPanel, panelVisibilityChanged, startThemeStream };', context);
  return {
    ui: context.ui, document, calls, timers, messages, streams, tabs, $: node,
    changeAddress(value) { address = value; addressChanged(value); },
    resolve(prefix, payload) {
      const call = calls.find(item => !item.done && item.path.startsWith(prefix));
      assert.ok(call, 'pending request ' + prefix);
      call.done = true;
      call.resolve({ ok: true, text: async () => JSON.stringify(payload) });
      return call;
    },
    poll() {
      const entry = [...timers].find(([, timer]) => timer.ms === 1000);
      assert.ok(entry, 'pending quota poll');
      timers.delete(entry[0]); entry[1].fn();
    },
  };
}

test('theme stream and dashboard button use the discovered service address', async () => {
  const h = harness({ address: 'http://127.0.0.1:29123', stream: true });
  await Promise.all([h.ui.startThemeStream(), h.ui.startThemeStream()]);
  assert.equal(h.streams.length, 1);
  assert.equal(h.streams[0].url, 'http://127.0.0.1:29123/api/theme/events');
  await h.$('#dashboardBtn').listeners.click();
  assert.equal(h.tabs[0].url, 'http://127.0.0.1:29123/');
  h.changeAddress('http://127.0.0.1:8791');
  await settle();
  assert.equal(h.streams[0].closed, true);
  assert.equal(h.streams[1].url, 'http://127.0.0.1:8791/api/theme/events');
  await h.$('#dashboardBtn').listeners.click();
  assert.equal(h.tabs[1].url, 'http://127.0.0.1:8791/');
});

const auth = (id = 'a') => ({ logged_in: true, profile_id: 'profile_' + id,
  email: 'same@example.com', account_id: 'workspace-' + id, plan: 'plus' });
const quota = (id = 'a', extra = {}) => ({ quota: { ok: true, profile_id: 'profile_' + id,
  email: 'same@example.com', account_id: 'workspace-' + id, fetched_at: '2026-11-07T13:00:00Z',
  primary_window: { used_percent: 20 }, ...extra } });

test('sidepanel separates inventory from applicability and respects a weekly-only quota', () => {
  const h = harness();
  const primary_window = { used_percent: 33.4, window_seconds: 604800 };
  for (const [credits, label] of [
    [{ known: true, available_count: 3, applicable_available_count: 1 }, /重置券 3 张（当前适用 1 张）/],
    [{ known: true, available_count: 0 }, /重置券 0 张/],
    [{ known: false, available_count: 0 }, /券数未知/],
  ]) {
    h.ui.renderQuota(quota('a', {allowed: false, limit_reached: false, reset_credits: credits, primary_window,
      secondary_window: null, window_states: {secondary_window: 'not_applicable'}}));
    assert.match(h.$('#quotaHint').textContent, label);
    assert.match(h.$('#quotaHint').textContent, /已用尽/);
    assert.match(h.$('#quota5h').textContent, /剩 67%/);
    assert.equal(h.$('#primaryName').textContent, '7 天');
    assert.equal(h.$('#quota7d').textContent, '不适用');
  }
});

test('sidepanel only highlights the last blocking reset and treats past estimates as unconfirmed', () => {
  const h = harness();
  const fetched_at = new Date().toISOString();
  const primary_window = {used_percent: 100, reset_after_seconds: 3600};
  const secondary_window = {used_percent: 100, reset_at: Date.now() + 7200000};
  h.ui.renderQuota(quota('a', {fetched_at, primary_window, secondary_window}));
  assert.match(h.$('#quota5h').textContent, /重置/);
  assert.match(h.$('#quota7d').textContent, /恢复/);
  h.ui.renderQuota(quota('a', {fetched_at: new Date(Date.now() - 7200000).toISOString(), primary_window, secondary_window}));
  assert.match(h.$('#quota5h').textContent, /待刷新/);
  assert.doesNotMatch(h.$('#quota7d').textContent, /恢复/);
  assert.match(h.$('#quotaHint').textContent, /等待刷新/);
});

test('sidepanel starts independent reads and paints identity and targets before a slow quota', async () => {
  const h = harness();
  const pending = h.ui.refresh();
  assert.deepEqual(h.calls.map(c => c.path), ['/api/theme', '/api/status', '/api/snapshots', '/api/quota?background=1']);
  h.resolve('/api/snapshots', { switching: { enabled: true }, current: auth(), snapshots: [auth('b')] });
  await settle();
  assert.equal(h.$('#switchTarget').children[0].value, 'profile_b');
  h.resolve('/api/status', { auth: auth(), accounts: { total: 2 }, switching: { enabled: true } });
  await settle();
  assert.match(h.$('#account').textContent, /same@example.com/);
  assert.match(h.$('#quotaHint').textContent, /正在读取额度/);
  h.resolve('/api/quota', quota());
  h.resolve('/api/theme', { theme: 'light' });
  await pending;
  assert.match(h.$('#quota5h').textContent, /剩 80%/);
});

test('a missing status body and changing the target both invalidate the previous confirmation', async () => {
  const h = harness({responsive: true});
  h.$('#switchConfirm').checked = true;
  h.$('#switchTarget').listeners.change();
  assert.equal(h.$('#switchConfirm').checked, false);
  h.$('#switchConfirm').checked = true;
  const pending = h.ui.refreshStatus();
  h.resolve('/api/status', {});
  await pending;
  assert.equal(h.$('#switchConfirm').checked, false);
  assert.match(h.$('#conn').textContent, /服务在线.*暂未刷新/);
});

test('slow status retains the displayed identity but clears confirmation when Switcher is reachable', async () => {
  const h = harness({responsive: true});
  h.$('#account').textContent = 'Fixture member';
  h.$('#switchConfirm').checked = true;
  const pending = h.ui.refreshStatus();
  h.calls.find(c => c.path === '/api/status').reject(new Error('fixture timeout'));
  await pending;
  assert.equal(h.$('#account').textContent, 'Fixture member');
  assert.equal(h.$('#switchConfirm').checked, false);
  assert.match(h.$('#conn').textContent, /服务在线.*暂未刷新/);
});

test('sidepanel displays workspace plan names without confusing Business and personal Pro', async () => {
  for (const [raw, label] of [
    ['self_serve_business_prolite', 'Business（ProLite）'],
    ['self_serve_business_usage_based', 'Business（按量）'],
    ['pro', 'Pro (More)'],
    ['prolite', 'Pro'],
    ['future_plan', 'future_plan'],
  ]) {
    const h = harness();
    const pending = h.ui.refreshStatus();
    h.resolve('/api/status', { auth: { ...auth(), plan: raw }, switching: { enabled: true } });
    await pending;
    assert.ok(h.$('#account').textContent.includes(' · ' + label + ' · '));
    if (raw.startsWith('self_serve_')) assert.ok(!h.$('#account').textContent.includes(raw));
  }
});

test('cached quotas keep their real sample time and short-poll without repeated force or badge work', async () => {
  const h = harness();
  h.ui.setQuotaIdentity(auth());
  h.resolve('/api/quota', quota());
  await settle();
  const freshText = h.$('#quotaHint').textContent;
  h.ui.acceptQuota({ quota: { ok: false, profile_id: 'profile_a', fetched_at: null,
    error: 'quota_pending', pending: true, refreshing: true } });
  assert.match(h.$('#quota5h').textContent, /剩 80%/);
  assert.ok(h.$('#quotaHint').textContent.startsWith(freshText));
  const forced = h.ui.refreshQuota(true);
  assert.equal(h.calls.at(-1).path, '/api/quota?background=1&force=1');
  h.resolve('/api/quota', quota('a', { pending: true, refreshing: true, stale: true }));
  await forced;
  assert.ok(h.$('#quotaHint').textContent.startsWith(freshText));
  assert.match(h.$('#quotaHint').textContent, /正在更新/);
  assert.equal(h.messages.length, 1);
  h.poll();
  assert.equal(h.calls.at(-1).path, '/api/quota?background=1');
  h.resolve('/api/quota', quota('a', { pending: false, refreshing: false,
    refresh_error: { error: 'timeout' }, stale: true }));
  await settle();
  assert.ok(h.$('#quotaHint').textContent.startsWith(freshText));
  assert.match(h.$('#quotaHint').textContent, /更新失败，保留上次结果/);
  assert.equal([...h.timers.values()].some(timer => timer.ms === 1000), false);
});

test('a cold pending quota stays loading until the background sample arrives', async () => {
  const h = harness();
  h.ui.setQuotaIdentity(auth());
  h.resolve('/api/quota', { quota: { ok: false, error: 'quota_pending', profile_id: 'profile_a',
    fetched_at: null, pending: true, refreshing: false } });
  await settle();
  assert.match(h.$('#quotaHint').textContent, /正在读取额度/);
  assert.doesNotMatch(h.$('#quotaHint').textContent, /不可用|更新于/);
  h.poll();
  h.resolve('/api/quota', quota());
  await settle();
  assert.match(h.$('#quota5h').textContent, /剩 80%/);
  assert.equal([...h.timers.values()].some(timer => timer.ms === 1000), false);
});

test('an old same-email workspace response cannot replace the newly selected workspace quota', async () => {
  const h = harness();
  h.ui.setQuotaIdentity(auth());
  h.ui.setQuotaIdentity(auth('b'));
  h.resolve('/api/quota', quota('a', { primary_window: { used_percent: 99 } }));
  await settle();
  assert.doesNotMatch(h.$('#quota5h').textContent, /剩 1%/);
  h.resolve('/api/quota', quota('b', { primary_window: { used_percent: 40 } }));
  await settle();
  assert.match(h.$('#quota5h').textContent, /剩 60%/);
  h.ui.acceptQuota(quota('b', { fetched_at: '2026-11-07T12:59:00Z', primary_window: { used_percent: 99 } }));
  assert.match(h.$('#quota5h').textContent, /剩 60%/);
});

test('hidden sidepanels abort owned reads, stop quota polls and make no background refresh requests', async () => {
  const h = harness();
  h.ui.setQuotaIdentity(auth());
  h.resolve('/api/quota', quota('a', { pending: true, refreshing: true }));
  await settle();
  h.poll();
  const last = h.calls.at(-1);
  h.document.hidden = true;
  h.ui.panelVisibilityChanged();
  assert.equal(last.options.signal.aborted, true);
  await settle();
  const count = h.calls.length;
  await h.ui.refresh();
  await h.ui.refreshQuota();
  assert.equal(h.calls.length, count);
  assert.equal(h.timers.size, 0);
  h.document.hidden = false;
  h.ui.panelVisibilityChanged();
  assert.equal(h.calls.length, count + 4);
});
