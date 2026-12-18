const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

// Render the real dashboard functions using synthetic quotas and DOM doubles.
// No network calls or credit redemption can occur in this harness.
const html = fs.readFileSync(path.join(__dirname, '../codex_switcher/dashboard.html'), 'utf8');
const extract = (start, end) => html.slice(html.indexOf(start), html.indexOf(end));
const script = extract('  function accountStatusLabel(', '  function statusTone(') +
  extract('  function renderAuth(', '  function renderPool(') +
  extract('  function poolQuotaFor(', '  function poolQuotaLine(') +
  extract('  function poolQuotaLine(', '  async function refreshPoolQuotas(') +
  extract('  async function useResetCredit(', '  function renderAccounts(') +
  extract('  function renderAccounts(', '  async function saveAccountOrder(') +
  extract('  function moduleNotice(', '  function scheduleViewPoll(') +
  extract('  function renderSwitchOrder(', '  function svgEl(') +
  extract('  let trashRevision =', '  async function refreshSnapshots(') +
  extract('  function renderQuota(', '  // Why the auto-reset gate') +
  extract('  $("#quotaResetBtn").addEventListener(', '  $("#importBtn").addEventListener(');

class Element {
  constructor(tag = 'div', text = '', className = '') {
    this.tagName = tag;
    this._text = text || '';
    this.className = className || '';
    this.children = [];
    this.dataset = {};
    this.style = {};
    this.hidden = false;
    this.disabled = false;
    this.listeners = {};
    this.classList = { add() {}, remove() {} };
  }
  set textContent(value) { this._text = value; this.children = []; }
  get textContent() { return this._text + this.children.map(child => child.textContent).join(''); }
  get options() { return this.children; }
  appendChild(child) { this.children.push(child); return child; }
  insertBefore(child, before) {
    this.children = this.children.filter(item => item !== child);
    const index = this.children.indexOf(before);
    this.children.splice(index < 0 ? this.children.length : index, 0, child);
  }
  querySelectorAll(selector) {
    const all = this.children.flatMap(child => [child, ...child.querySelectorAll('*')]);
    return selector === '*' ? all : all.filter(node => selector === '.quota-line[data-quota-ref]'
      ? node.className.includes('quota-line') && node.dataset.quotaRef : node.className.includes('drop-target'));
  }
  addEventListener(event, callback) { this.listeners[event] = callback; }
  setAttribute(name, value) { this[name] = value; }
  showModal() { this.open = true; }
}

function harness() {
  const elements = new Map();
  const calls = [];
  let clock = 1800000000000;
  let resetResponse = { ok: true, result: { windows_reset: 2 } };
  const $ = selector => {
    if (!elements.has(selector)) elements.set(selector, new Element());
    return elements.get(selector);
  };
  const ctx = vm.createContext({
    Date: class extends Date { static now() { return clock; } },
    $, poolQuotas: {}, currentEmail: 'test@example.com', snapshots: [], draggingEmail: null, switchState: {},
    lastAccounts: [{ email: 'test@example.com', has_auth_snapshot: true }],
    el: (tag, text, cls) => new Element(tag, text, cls),
    pill: (text, tone) => new Element('span', text, tone),
    empty: text => new Element('div', text), initials: () => 'T', statusTone: () => '',
    kv: (box, label, value) => box.appendChild(new Element('div', label + ':' + value)),
    setMeter(selector, value, tone) { $(selector).style.width = value + '%'; $(selector).className = tone; },
    setStat(selector, value, _tone, hint) {
      $(selector).textContent = value;
      if (hint !== undefined) $(selector + 'Hint').textContent = hint;
    }, formatAge: () => '',
    formatDate: () => '', formatDuration: () => '',
    confirm: () => true, window: { confirm: () => true },
    pendingReads: new Map(), readGeneration: 0, trendFetchedAt: 0,
    async refreshStatus() {}, async refreshAccounts() {}, async refreshSnapshots() {},
    Option: function (text, value) { const option = new Element('option', text); option.value = value; return option; },
    api: async (url, options) => {
      calls.push({ url, body: options ? JSON.parse(options.body) : undefined });
      return resetResponse;
    },
    async refreshPoolQuotas() {}, refresh() {}, refreshTrend() {}, async saveAccountOrder() {},
  });
  vm.runInContext(script + '\nglobalThis.ui = {renderAuth, renderSwitch, renderAccounts, renderQuota, quotaRemaining, remainingLabel, resetMillis, resetMoment, quotaMetric, poolGroups, visiblePool, poolView, poolCredits, poolQuotaLine, planLabel, movedToTrash, openTrash, loadTrash, changeTrash, renderSwitchOrder};', ctx);
  return {
    $, ui: ctx.ui, calls,
    advance(ms) { clock += ms; },
    assign(values) { Object.assign(ctx, values); },
    setResetResponse(value) { resetResponse = value; },
    setCurrentEmail(value) { ctx.currentEmail = value; },
    render(quota) {
      ctx.poolQuotas = { 'test@example.com': quota };
      ctx.ui.renderAccounts([{ email: 'test@example.com', has_auth_snapshot: true }]);
      ctx.ui.renderQuota(quota);
    },
    account() { return $('#accountsWrap').children[0]; },
  };
}

const quota = reset_credits => ({ ok: true, email: 'test@example.com', reset_credits });
const descendants = node => [node, ...node.children.flatMap(descendants)];
const resetAction = h => descendants(h.account()).find(node => node.tagName === 'button' && node.textContent === '用券');

const withClass = (node, cls) => descendants(node).filter(child => child.className.split(' ').includes(cls));
const sampleMs = 1800000000000;
const fetched_at = new Date(sampleMs).toISOString();

test('remaining percentages and progress bars agree in the pool, overview and quota detail', () => {
  const h = harness();
  h.render({ ok: true, allowed: true, fetched_at,
    primary_window: { used_percent: 35, window_seconds: 18000, reset_after_seconds: 3600 },
    secondary_window: { used_percent: 62, window_seconds: 604800, reset_at: new Date(2027, 0, 20, 14, 5).getTime() / 1000 } });
  const [short, long] = withClass(h.account(), 'pool-metric');
  assert.equal(withClass(short, 'metric-value')[0].textContent, '65%');
  assert.equal(withClass(long, 'metric-value')[0].textContent, '38%');
  assert.equal(withClass(long, 'metric-reset')[0].textContent, '1 月 20 日 14:05 重置');
  assert.equal(h.$('#statQuota7dHint').textContent, '1 月 20 日 14:05 重置');
  assert.equal(h.$('#statQuota5h').textContent, '65%');
  assert.equal(h.$('#quota7dLabel').textContent, '剩余 38%');
  const meter = withClass(short, 'remaining-track')[0];
  assert.equal(meter['aria-label'], '5 小时剩余额度');
  assert.equal(meter['aria-valuenow'], '65');
  assert.equal(meter.children[0].style.width, '65%');
  assert.equal(h.$('#quota5hBar').style.width, '65%');
});

test('remaining values distinguish tiny positive amounts, missing windows and invalid readings from zero', () => {
  const { quotaRemaining, remainingLabel, quotaMetric } = harness().ui;
  for (const used_percent of [null, undefined, false, -1, 101, NaN, Infinity, '']) {
    assert.equal(quotaRemaining({ used_percent }), null);
  }
  assert.equal(remainingLabel(quotaRemaining({ used_percent: 99.9999 })), '<1%');
  assert.equal(remainingLabel(quotaRemaining({ used_percent: 0.01 })), '>99%');
  assert.equal(remainingLabel(quotaRemaining({ used_percent: 100 })), '0%');
  const missing = quotaMetric({ ok: true, window_states: { primary_window: 'not_applicable' } }, 'primary_window');
  assert.equal(withClass(missing, 'metric-value')[0].textContent, '不适用');
  assert.equal(withClass(missing, 'metric-reset')[0].textContent, '');
  assert.equal(withClass(missing, 'remaining-track')[0].style.visibility, 'hidden');
  assert.doesNotMatch(missing.textContent, /0%/);
});

test('relative reset times stay anchored to the last reading and a passed deadline waits for new data', () => {
  const h = harness();
  const win = { used_percent: 100, reset_after_seconds: 3600 };
  const sample = { ok: true, allowed: false, fetched_at, primary_window: win };
  const fixed = sampleMs + 3600000;
  assert.equal(h.ui.resetMillis(win, fetched_at), fixed);
  assert.equal(h.ui.resetMillis({ reset_at: fixed }), fixed);
  assert.equal(h.ui.resetMillis({ reset_at: fixed / 1000 }), fixed);
  assert.equal(h.ui.resetMillis(win), null);
  assert.equal(h.ui.resetMoment(h.ui.resetMillis({ reset_at: 0 })), '重置时间未知');
  h.render(sample);
  assert.match(withClass(h.account(), 'metric-reset')[0].textContent, /恢复/);
  assert.equal(withClass(h.account(), 'metric-reset')[0].dataset.recovery, 'true');
  assert.equal(h.account().children[0].dataset.group, 'empty');
  h.advance(3600000);
  h.render(sample);
  assert.equal(h.ui.resetMillis(win, fetched_at), fixed);
  assert.equal(h.account().children[0].dataset.group, 'pending');
  assert.match(h.account().textContent, /已到重置时间，待刷新/);
  assert.doesNotMatch(h.account().textContent, /预计.*恢复/);
  assert.equal(h.$('#statQuota5h').textContent, '0%');
});

test('remaining and credit sorting handle mixed plans, zero and missing values without reordering accounts', () => {
  const h = harness();
  const accounts = ['low','unknown','weekly','zero','disabled','best'].map((name, i) =>
    ({ email: name + '@example.com', has_auth_snapshot: true, disabled: name === 'disabled', priority: 10 - i }));
  const sample = (primary, secondary, credits) => ({
    ok: true, allowed: true, fetched_at,
    primary_window: primary === null ? null : {used_percent: primary},
    secondary_window: {used_percent: secondary},
    reset_credits: {known: credits !== null, available_count: credits, applicable_available_count: 0},
  });
  h.assign({lastAccounts:accounts, poolQuotas:{
    'low@example.com':sample(1,80,4), 'weekly@example.com':sample(null,48,1),
    'zero@example.com':sample(100,20,0), 'disabled@example.com':sample(0,0,null),
    'best@example.com':sample(39,12,1),
  }});
  const original = JSON.stringify(accounts);
  const groups = h.ui.poolGroups(accounts);
  const order = key => {
    h.ui.poolView.order = key;
    return Array.from(h.ui.visiblePool(groups), g => g.account.email.split('@')[0]);
  };
  assert.deepEqual(order('remaining'), ['best','weekly','low','zero','unknown','disabled']);
  assert.deepEqual(order('credits'), ['low','weekly','best','zero','unknown','disabled']);
  assert.deepEqual(order('manual'), ['low','unknown','weekly','zero','disabled','best']);
  assert.equal(JSON.stringify(accounts), original);
});

test('earliest recovery sorts separate workspaces by the last limiting window without mutating priorities', () => {
  const h = harness();
  const accounts = [
    { email: 'case@example.com', name: 'One', priority: 100, has_auth_snapshot: true, profiles: [
      { profile_id: 'late', workspace_name: 'Desk', plan: 'plus' },
      { profile_id: 'early', workspace_name: 'Studio', plan: 'team' }] },
    { email: 'other@example.com', name: 'Two', priority: 75, has_auth_snapshot: true },
    { email: 'unknown@example.com', name: 'Unknown', has_auth_snapshot: true },
  ];
  const window = reset_after_seconds => ({ used_percent: 100, reset_after_seconds });
  const empty = { ok: true, allowed: false, fetched_at };
  h.assign({ lastAccounts: accounts, poolQuotas: {
    late: { ...empty, primary_window: window(500), secondary_window: window(7200) },
    early: { ...empty, primary_window: window(1000) },
    'other@example.com': { ...empty, secondary_window: window(3600) },
    'unknown@example.com': { ...empty, primary_window: window(200), secondary_window: window(null) },
  } });
  const before = JSON.stringify(accounts);
  const rendered = () => {
    h.ui.renderAccounts(accounts);
    return descendants(h.$('#accountsWrap')).filter(node => node.dataset.profileRef).map(node => node.dataset.profileRef);
  };
  const groups = h.ui.poolGroups(accounts);
  assert.equal(groups[0].views[0].recovery, sampleMs + 7200000);
  assert.equal(groups[2].views[0].recovery, Infinity);
  assert.equal(h.ui.visiblePool(groups).length, 3);
  assert.deepEqual(rendered(), ['late', 'early', 'other@example.com', 'unknown@example.com']);
  assert.equal(h.account().draggable, true);
  h.ui.poolView.order = 'recovery';
  assert.deepEqual(rendered(), ['early', 'other@example.com', 'late', 'unknown@example.com']);
  assert.equal(h.account().draggable, false);
  assert.equal(h.$('#poolCount').textContent, '3 个账号 · 4 个工作区');
  h.ui.poolView.order = 'manual';
  for (const query of ['STUDIO', 'Team']) {
    h.ui.poolView.query = query;
    assert.deepEqual(rendered(), ['early']);
    assert.equal(h.account().draggable, false);
  }
  assert.equal(JSON.stringify(accounts), before);
  assert.equal(h.calls.length, 0);
});

test('available filter excludes stale, disabled, rejected and unconfirmed workspaces', () => {
  const h = harness();
  const accounts = ['ok', 'stale', 'disabled', 'rejected', 'unknown'].map(key =>
    ({ email: key + '@example.com', has_auth_snapshot: true, disabled: key === 'disabled' }));
  const available = { ok: true, allowed: true, primary_window: { used_percent: 40 } };
  h.assign({ lastAccounts: accounts, poolQuotas: {
    'ok@example.com': available,
    'stale@example.com': { ...available, stale: true },
    'disabled@example.com': available,
    'rejected@example.com': { ...available, refresh_error: { status_code: 401 } },
    'unknown@example.com': { ok: true },
  } });
  h.ui.renderAccounts(accounts);
  const filter = label => h.$('#poolFilters').children.find(button => button.textContent.startsWith(label));
  assert.equal(filter('待更新').textContent, '待更新2');
  filter('有额度').listeners.click();
  assert.equal(h.$('#accountsWrap').children.length, 1);
  assert.equal(h.account().dataset.email, 'ok@example.com');
  filter('需处理').listeners.click();
  assert.equal(h.account().dataset.email, 'rejected@example.com');
  assert.match(withClass(h.account(), 'profile-note')[0].textContent, /刷新失败，显示上次数据/);
  assert.equal(withClass(h.account(), 'metric-value')[0].textContent, '60%');
  assert.equal(h.calls.length, 0);
});

test('an ordinary background refresh keeps usable and exhausted rows in their existing filters', () => {
  const h = harness();
  for (const [filter, used] of [['available', 28], ['empty', 100]]) {
    h.ui.poolView.filter = filter;
    const value = { ok: true, allowed: used < 100, fetched_at,
      primary_window: { used_percent: used, reset_after_seconds: 1800 } };
    h.render(value);
    const identity = () => withClass(h.account(), 'pool-identity')[0].textContent;
    const initial = identity();
    h.render({ ...value, stale: true, pending: true });
    assert.equal(identity(), initial);
    assert.equal(h.account().children[0].dataset.group, filter);
    assert.match(withClass(h.account(), 'quota-line')[0].textContent, /正在刷新/);
  }
});

test('advanced account controls stay collapsed until requested and remain open across refreshes', () => {
  const h = harness();
  h.render({ ok: true, allowed: true });
  const details = () => withClass(h.account(), 'pool-more')[0];
  const toggle = () => descendants(h.account()).find(n => n['aria-expanded']);
  assert.equal(details().hidden, true);
  assert.equal(toggle()['aria-expanded'], 'false');
  toggle().listeners.click();
  assert.equal(details().hidden, false);
  h.render({ ok: true, allowed: true, primary_window: { used_percent: 50 } });
  assert.equal(details().hidden, false);
  assert.equal(toggle().title, '收起');
  assert.equal(toggle()['aria-expanded'], 'true');
  toggle().listeners.click();
  assert.equal(details().hidden, true);
  assert.equal(h.calls.length, 0);
});

test('same-email workspaces show independent current identity and redeem only the selected profile', async () => {
  const h = harness();
  const personal = { email: 'test@example.com', profile_id: 'profile_personal', plan: 'plus', priority: 100 };
  const team = { email: 'test@example.com', profile_id: 'profile_team', workspace_name: 'Example Team', plan: 'team', priority: 100 };
  h.assign({ currentProfileId: personal.profile_id, poolQuotas: {
    profile_personal: quota({ known: true, available_count: 0 }),
    profile_team: quota({ known: true, available_count: 2 }),
  } });
  h.ui.renderAccounts([{ email: personal.email, has_auth_snapshot: true, profiles: [personal, team] }]);
  const sections = descendants(h.account()).filter(n => n.className === 'workspace-entry');
  assert.equal(sections.length, 2);
  assert.equal(descendants(sections[0]).find(n => n.tagName === 'button' && n.textContent === '用券').disabled, true);
  assert.match(sections[0].textContent, /当前工作区/);
  assert.doesNotMatch(sections[1].textContent, /当前工作区/);
  const button = descendants(sections[1]).find(n => n.tagName === 'button' && n.textContent === '用券');
  assert.equal(button.disabled, false);
  await button.listeners.click();
  assert.equal(h.calls.find(c => c.url === '/api/quota/reset').body.profile_id, team.profile_id);
});

test('removed identities disappear from the selector and the automatic order, including stale clients', () => {
  const h = harness();
  const orphan = { email: 'gone@example.com', profile_id: 'profile_gone', in_pool: false };
  const member = { email: 'present@example.com', profile_id: 'profile_present', in_pool: true };
  h.$('#switchTarget').value = orphan.profile_id;
  h.$('#switchConfirm').checked = true;
  h.ui.renderSwitch({ snapshots: [orphan, member] });
  assert.deepEqual(h.$('#switchTarget').options.map(o => o.value), ['', 'profile_present']);
  assert.equal(h.$('#switchConfirm').checked, false);
  assert.doesNotMatch(h.$('#snapshotsWrap').textContent, /gone/);
  h.ui.renderSwitchOrder([orphan, member, {email: 'empty@example.com', has_auth_snapshot: false}]);
  assert.doesNotMatch(h.$('#switchOrderHint').textContent, /gone|empty/);
  assert.match(h.$('#switchOrderHint').textContent, /present/);
});

test('a workspace move keeps its sibling and undo restores exactly the deleted version', async () => {
  const h = harness();
  const email = 'member@example.com';
  const first = {email, profile_id: 'profile_one', workspace_name: 'Fixture One'};
  const second = {email, profile_id: 'profile_two', workspace_name: 'Fixture Two'};
  const account = {email, profiles: [first, second], has_auth_snapshot: true};
  const poolQuotas = {profile_one: quota(null), profile_two: quota(null)};
  h.assign({snapshots: [first, second], lastAccounts: [account], poolQuotas});
  await h.ui.movedToTrash({deleted: {trash_id: 'fixture-entry'}}, account, first);
  assert.deepEqual(h.$('#switchTarget').options.map(o => o.value), ['', 'profile_two']);
  assert.deepEqual(Object.keys(poolQuotas), ['profile_two']);
  const undo = h.$('#poolNotice').children.find(n => n.textContent === '撤销');
  await undo.listeners.click();
  assert.deepEqual(h.calls, [{url: '/api/accounts/trash/restore', body: {trash_id: 'fixture-entry', confirm: true}}]);
  assert.match(h.$('#poolNotice').textContent, /已恢复/);
});

test('trash distinguishes legacy records and cancelling permanent deletion sends no write', async () => {
  const h = harness();
  h.setResetResponse({items: [{kind: 'legacy', email: 'old@example.com', profile_count: 1, trash_id: 'old'}]});
  h.assign({window: {confirm: () => false}});
  await h.ui.openTrash();
  assert.match(h.$('#trashList').textContent, /历史授权/);
  assert.match(h.$('#trashList').textContent, /不含密码/);
  const purge = descendants(h.$('#trashList')).find(n => n.textContent === '彻底删除');
  await purge.listeners.click();
  assert.equal(h.calls.length, 1);
  assert.equal(h.calls[0].url, '/api/accounts/trash');
});

test('an older trash read cannot repaint the list after a newer read', async () => {
  const h = harness();
  const resolve = [];
  h.assign({api: () => new Promise(done => resolve.push(done))});
  const opening = h.ui.openTrash();
  const updated = h.ui.loadTrash();
  resolve[1]({items: []});
  await updated;
  resolve[0]({items: [{email: 'stale@example.com', kind: 'account'}]});
  await opening;
  assert.match(h.$('#trashList').textContent, /垃圾箱是空的/);
  assert.doesNotMatch(h.$('#trashList').textContent, /stale/);
});

test('Business workspace labels honor the server identity and support older services', () => {
  for (const profile of [
    { plan: 'self_serve_business_prolite' },
    { plan: 'future_workspace_plan', identity_type: 'team' },
  ]) {
    const h = harness();
    h.ui.renderAccounts([{ email: 'test@example.com', has_auth_snapshot: true, profiles: [
      { email: 'test@example.com', profile_id: 'profile_selected', ...profile },
    ] }]);
    assert.match(h.account().textContent, /Team 工作区/);
    assert.doesNotMatch(h.account().textContent, /个人空间/);
  }
});

for (const [raw, label] of [
  ['self_serve_business_prolite', 'Business（ProLite）'],
  ['self_serve_business_usage_based', 'Business（按量）'],
  ['pro', 'Pro (More)'], ['prolite', 'Pro'], ['promax', 'Pro (Max)'],
  ['future_workspace_plan', 'future_workspace_plan'],
]) {
  test(`plan ${raw} has a consistent display label without changing its underlying identity`, () => {
    const h = harness();
    const profile = { email: 'test@example.com', profile_id: 'profile_selected', plan: raw };
    const data = { ...quota({ known: true, available_count: 1 }), ...profile, primary_window: { used_percent: 35 } };
    h.ui.renderAuth({ ...profile, logged_in: true });
    h.render(data);
    h.ui.renderSwitch({ snapshots: [profile] });
    for (const selector of ['#authBox', '#statCurrentHint', '#accountsWrap', '#quotaBox', '#snapshotsWrap', '#switchTarget']) {
      assert.ok(h.$(selector).textContent.includes(label), `${selector} should show ${label}`);
      if (raw !== label) assert.equal(h.$(selector).textContent.includes(raw), false, `${selector} leaked the raw plan`);
    }
    assert.equal(profile.plan, raw);
    assert.equal(data.plan, raw);
    assert.equal(h.ui.planLabel(raw), label);
  });
}

test('plan labels tolerate absent and mixed-case values while preserving unknown plans', () => {
  const h = harness();
  for (const value of [undefined, null, '', false, 42]) assert.equal(h.ui.planLabel(value), '—');
  assert.equal(h.ui.planLabel(' SELF_SERVE_BUSINESS_PROLITE '), 'Business（ProLite）');
  assert.equal(h.ui.planLabel('future_business_beta'), 'future_business_beta');
});

test('current quota card binds redemption to the rendered workspace', async () => {
  const h = harness();
  h.ui.renderQuota({ ...quota({ known: true, available_count: 2 }), profile_id: 'profile_team' });
  await h.$('#quotaResetBtn').listeners.click();
  assert.equal(h.calls.find(c => c.url === '/api/quota/reset').body.profile_id, 'profile_team');
});

test('owned credits remain visible when none currently apply in both views', () => {
  const h = harness();
  h.render(quota({ known: true, available_count: 1, applicable_available_count: 0 }));
  assert.equal(h.ui.poolCredits('TEST@example.com'), 1);
  assert.match(h.account().textContent, /剩余 1 张券/);
  const chip = descendants(h.account()).find(node => node.textContent === '剩余 1 张券');
  assert.match(chip.title, /剩余 1 张重置券 · 当前适用 0 张/);
  assert.match(h.$('#quotaBox').textContent, /剩余 1 张 · 当前适用 0 张/);
  assert.equal(resetAction(h).disabled, false);
  assert.equal(h.$('#quotaResetBtn').hidden, false);
  assert.equal(h.$('#quotaResetBtn').disabled, false);
});

test('Pro explicitly missing a primary limit is not shown as five-hour quota', () => {
  const h = harness();
  h.render({ ok: true, plan: 'pro', allowed: true, primary_window: null,
    secondary_window: { used_percent: 80, window_seconds: 604800 },
    window_states: { primary_window: 'not_applicable' } });
  assert.equal(h.$('#quotaPrimaryName').textContent, '主窗口');
  assert.equal(h.$('#quota5hLabel').textContent, '不适用');
  assert.equal(h.$('#quotaSecondaryName').textContent, '7 天窗口');
  assert.equal(h.$('#quota7dLabel').textContent, '剩余 20%');
  assert.equal(h.$('#quota7dBar').style.width, '20%');
});

test('Free custom windows and unknown usage do not become full quota', () => {
  const h = harness();
  h.render({ ok: true, plan: 'free', primary_window: { window_seconds: 10800, used_percent: null } });
  assert.equal(h.$('#quotaPrimaryName').textContent, '3 小时窗口');
  assert.equal(h.$('#quota5hLabel').textContent, '未知');
  assert.match(h.$('#quotaBox').textContent, /未知，等待接口确认/);
  h.render({ ok: true, allowed: false, limit_reached: false });
  assert.match(h.$('#quotaBox').textContent, /已用尽/);
});

test('applicable credits enable both manual reset controls', () => {
  const h = harness();
  h.render(quota({ known: true, available_count: 2, applicable_available_count: 1 }));
  assert.match(h.account().textContent, /剩余 2 张券/);
  assert.match(h.$('#quotaBox').textContent, /剩余 2 张 · 当前适用 1 张/);
  assert.equal(resetAction(h).disabled, false);
  assert.equal(h.$('#quotaResetBtn').disabled, false);
});

test('zero owned credits are visible and block both manual controls', async () => {
  const h = harness();
  h.render(quota({ known: true, available_count: 0, applicable_available_count: 0 }));
  assert.match(h.account().textContent, /剩余 0 张券/);
  assert.equal(resetAction(h).disabled, true);
  assert.match(resetAction(h).title, /没有可用的重置券/);
  assert.equal(h.$('#quotaResetBtn').hidden, false);
  assert.equal(h.$('#quotaResetBtn').disabled, true);
  assert.match(h.$('#quotaBox').textContent, /剩余 0 张 · 当前适用 0 张/);
  await resetAction(h).listeners.click();
  await h.$('#quotaResetBtn').listeners.click();
  assert.equal(h.calls.length, 0);
});

test('missing applicability stays unknown and does not erase known inventory', () => {
  const h = harness();
  h.render(quota({ known: true, available_count: 2 }));
  assert.match(h.account().textContent, /剩余 2 张券/);
  assert.match(h.$('#quotaBox').textContent, /剩余 2 张 · 当前适用数量未知/);
});

test('unknown information is never displayed as zero owned credits', () => {
  const h = harness();
  h.render(quota({ known: false, available_count: 0, applicable_available_count: 0 }));
  assert.equal(h.ui.poolCredits('test@example.com'), null);
  assert.match(h.account().textContent, /券数未知/);
  assert.doesNotMatch(h.account().textContent, /剩余 0 张券/);
  assert.equal(resetAction(h).disabled, false);
  assert.match(h.$('#quotaBox').textContent, /重置券:未知/);
  assert.equal(h.$('#quotaResetBtn').hidden, false);
  assert.equal(h.$('#quotaResetBtn').disabled, false);
});

test('a failed quota probe keeps manual reset available for the current account', () => {
  const h = harness();
  h.render(quota({ known: true, available_count: 1, applicable_available_count: 1 }));
  assert.equal(h.$('#quotaResetBtn').hidden, false);
  h.setCurrentEmail('other@example.com');
  h.ui.renderQuota({ ok: false, error: 'request_failed' });
  assert.equal(h.$('#quotaResetBtn').hidden, false);
  assert.equal(h.$('#quotaResetBtn').disabled, false);
  assert.equal(h.$('#quotaResetBtn').dataset.email, 'other@example.com');
});

test('both manual controls submit even with zero applicable credits', async () => {
  const h = harness();
  h.render(quota({ known: true, available_count: 1, applicable_available_count: 0 }));
  await resetAction(h).listeners.click();
  await h.$('#quotaResetBtn').listeners.click();
  assert.equal(h.calls.length, 2);
  for (const call of h.calls) {
    assert.equal(call.url, '/api/quota/reset');
    assert.equal(call.body.email, 'test@example.com');
    assert.equal(call.body.confirm, true);
  }
  assert.equal(h.$('#quotaResetBtn').disabled, false);
});

test('upstream rejection is displayed without leaving manual reset disabled', async () => {
  const h = harness();
  h.render(quota({ known: true, available_count: 1, applicable_available_count: 0 }));
  h.setResetResponse({ ok: false, result: { error: 'nothing_to_reset', message: '当前无需重置' } });
  await h.$('#quotaResetBtn').listeners.click();
  assert.match(h.$('#quotaMsg').textContent, /当前无需重置/);
  assert.equal(h.$('#quotaResetBtn').disabled, false);
});

for (const source of ['account pool', 'current account']) {
  test(`using the last credit from ${source} updates both views and keeps both controls disabled`, async () => {
    const h = harness();
    h.render(quota({ known: true, available_count: 1, applicable_available_count: 1 }));
    h.setResetResponse({ ok: true, result: { windows_reset: 2 },
      quota: quota({ known: true, available_count: 0, applicable_available_count: 0 }) });
    const button = source === 'account pool' ? resetAction(h) : h.$('#quotaResetBtn');
    await button.listeners.click();
    assert.equal(h.calls.length, 1);
    assert.match(h.account().textContent, /剩余 0 张券/);
    assert.equal(resetAction(h).disabled, true);
    assert.equal(h.$('#quotaResetBtn').disabled, true);
    await resetAction(h).listeners.click();
    await h.$('#quotaResetBtn').listeners.click();
    assert.equal(h.calls.length, 1);
  });
}

test('refreshing replenished credits enables both controls again', () => {
  const h = harness();
  h.render(quota({ known: true, available_count: 0, applicable_available_count: 0 }));
  assert.equal(resetAction(h).disabled, true);
  h.render(quota({ known: true, available_count: 2, applicable_available_count: 0 }));
  assert.match(h.account().textContent, /剩余 2 张券/);
  assert.equal(resetAction(h).disabled, false);
  assert.equal(h.$('#quotaResetBtn').disabled, false);
});

test('cold pending quotas show loading instead of an unavailable or empty allowance', () => {
  const h = harness();
  h.render({ ok: false, pending: true, error: 'quota_pending', message: '正在刷新额度' });
  assert.match(h.account().textContent, /正在刷新/);
  assert.doesNotMatch(h.account().textContent, /额度：不可用/);
  assert.match(h.$('#quotaBox').textContent, /正在刷新/);
  assert.doesNotMatch(h.$('#quotaBox').textContent, /状态:不可用/);
  assert.equal(h.$('#quota5hLabel').textContent, '—');
});

test('pending refresh keeps usage, coupon inventory and original sampling age visible', () => {
  const h = harness();
  h.assign({ formatAge: () => '2 分钟前', formatDate: value => value });
  h.render({ ...quota({ known: true, available_count: 2 }), pending: true,
    primary_window: { used_percent: 35 }, fetched_at: '2026-01-01T00:00:00Z' });
  assert.match(h.account().textContent, /剩余 65%.*2 分钟前.*正在刷新/);
  assert.match(h.account().textContent, /剩余 2 张券/);
  assert.match(h.$('#quotaBox').textContent, /2026-01-01T00:00:00Z · 2 分钟前/);
  assert.match(h.$('#quotaBox').textContent, /正在后台更新，显示上次数据/);
});

test('refresh failure is distinguished from unavailable quota while preserving known values', () => {
  const h = harness();
  h.render({ ...quota({ known: true, available_count: 0 }), stale: true,
    primary_window: { used_percent: 60 }, refresh_error: { message: 'network down' } });
  assert.match(h.account().textContent, /剩余 40%.*刷新失败，保留上次数据/);
  assert.match(h.$('#quotaBox').textContent, /刷新失败，显示上次数据/);
  assert.equal(h.$('#quota5hLabel').textContent, '剩余 40%');
  assert.equal(h.$('#quotaResetBtn').disabled, true);
});

test('rejected single-workspace authorization stays visible with a targeted relogin action', async () => {
  const h = harness();
  const profile = { email: 'test@example.com', profile_id: 'profile_personal', plan: 'plus' };
  const logins = [];
  h.assign({ poolQuotas: { profile_personal: { ...quota({ known: true, available_count: 2 }),
    primary_window: { used_percent: 35 }, fetched_at: '2026-01-01T00:00:00Z', retry_after_seconds: 300,
    refresh_error: { error: 'auth_error', status_code: 401 } } },
    openLoginModal: (email, options) => logins.push({ email, options }) });
  h.ui.renderAccounts([{ email: profile.email, has_auth_snapshot: true, profiles: [profile] }]);
  assert.match(h.account().textContent, /剩余 65%.*授权被拒绝（HTTP 401）.*请重新登录或检查工作区权限.*300 秒后自动重试/);
  assert.match(h.account().textContent, /授权待更新/);
  assert.doesNotMatch(h.account().textContent, /可切换/);
  const login = descendants(h.account()).find(n => n.tagName === 'button' && n.textContent === '重新登录');
  assert.match(login.className, /primary/);
  await login.listeners.click();
  assert.equal(logins[0].email, profile.email);
  assert.equal(logins[0].options.profile.profile_id, profile.profile_id);
});

test('one rejected workspace does not mark the other same-email workspace as invalid', async () => {
  const h = harness();
  const personal = { email: 'test@example.com', profile_id: 'profile_personal', plan: 'plus' };
  const team = { email: 'test@example.com', profile_id: 'profile_team', plan: 'team' };
  const logins = [];
  h.assign({ poolQuotas: {
    profile_personal: quota({ known: true, available_count: 2 }),
    profile_team: { ok: false, pending: true, error: 'auth_error', status_code: 403 },
  }, openLoginModal: (email, options) => logins.push({ email, options }) });
  h.ui.renderAccounts([{ email: personal.email, has_auth_snapshot: true, profiles: [personal, team] }]);
  const sections = descendants(h.account()).filter(n => n.className === 'workspace-entry');
  assert.doesNotMatch(sections[0].textContent, /授权待更新|授权被拒绝|封禁|账号已删除/);
  assert.match(sections[1].textContent, /授权待更新.*授权被拒绝（HTTP 403）.*正在重试/);
  assert.doesNotMatch(sections[1].textContent, /封禁|账号已删除/);
  const login = descendants(sections[1]).find(n => n.tagName === 'button' && n.textContent === '重新登录');
  assert.match(login.className, /primary/);
  await login.listeners.click();
  assert.equal(logins[0].options.profile.profile_id, team.profile_id);
});

test('temporary quota errors show the reason and retry delay in the account row', () => {
  const h = harness();
  h.render({ ...quota({ known: true, available_count: 1 }), primary_window: { used_percent: 35 },
    retry_after_seconds: 30, refresh_error: { error: 'request_failed', message: '连接超时' } });
  assert.match(h.account().textContent, /剩余 65%.*网络请求失败：连接超时.*30 秒后自动重试/);
  assert.doesNotMatch(h.account().textContent, /授权待更新/);
  const actions = withClass(h.account(), 'row-actions')[0];
  assert.match(actions.textContent, /重试/);
  assert.doesNotMatch(actions.textContent, /重新登录/);
});

test('unchanged account polling retains card nodes and updates relative times once per minute', () => {
  const h = harness(), sample = quota({ known: true, available_count: 2 });
  h.render(sample);
  const original = h.account();
  for (let tick = 0; tick < 20; tick++) h.render({ ...JSON.parse(JSON.stringify(sample)), cache_age_seconds: tick * 2.125 });
  assert.equal(h.account(), original);
  h.advance(60000); h.render(sample);
  assert.notEqual(h.account(), original);
});

test('quota and account identity changes invalidate retained cards immediately', () => {
  const h = harness();
  h.render(quota({ known: true, available_count: 2 }));
  const original = h.account();
  h.render(quota({ known: true, available_count: 0 }));
  assert.notEqual(h.account(), original);
  assert.equal(resetAction(h).disabled, true);
  const changed = h.account();
  h.setCurrentEmail('other@example.com');
  h.render(quota({ known: true, available_count: 0 }));
  assert.notEqual(h.account(), changed);
  assert.equal(descendants(h.account()).find(node => node.textContent === '切换').disabled, false);
});

test('a failed drag save can restore an otherwise unchanged server order', () => {
  const h = harness();
  const accounts = [{ email: 'first@example.com' }, { email: 'second@example.com' }];
  h.ui.renderAccounts(accounts);
  const wrap = h.$('#accountsWrap');
  const [first, second] = wrap.children;
  first.listeners.dragstart({});
  second.listeners.drop({ preventDefault() {} });
  assert.deepEqual(wrap.children.map(row => row.dataset.email), ['second@example.com', 'first@example.com']);
  h.ui.renderAccounts(accounts);
  assert.deepEqual(wrap.children.map(row => row.dataset.email), ['first@example.com', 'second@example.com']);
});

test('retry countdown changes update quota text without rebuilding account controls', () => {
  const h = harness();
  const sample = { ...quota({ known: true, available_count: 1 }), retry_after_seconds: 30,
    refresh_error: { error: 'request_failed', message: '连接超时' } };
  h.render(sample);
  const original = h.account(), action = resetAction(h);
  h.render({ ...sample, retry_after_seconds: 25, cache_age_seconds: 12.45 });
  assert.equal(h.account(), original);
  assert.equal(resetAction(h), action);
  assert.match(h.account().textContent, /25 秒后自动重试/);
  assert.doesNotMatch(h.account().textContent, /30 秒后自动重试/);
});

test('deactivated account shows banned state, filter, and disables switching and credits', () => {
  const h = harness();
  const profile = { email: 'banned@example.com', profile_id: 'profile_banned', plan: 'plus', status: 'deactivated', disabled: true };
  h.assign({
    poolQuotas: {
      profile_banned: { ok: false, error: 'account_deactivated', status_code: 401, retry_after_seconds: 1800 },
    },
  });
  h.ui.renderAccounts([{ email: profile.email, status: 'deactivated', disabled: true, has_auth_snapshot: true, profiles: [profile] }]);
  const card = h.account();
  assert.match(card.textContent, /已封禁/);
  assert.match(card.textContent, /账号已被 OpenAI 封禁或停用/);
  assert.doesNotMatch(card.textContent, /授权待更新|授权被拒绝|1800 秒后自动重试/);
  assert.match(h.$('#poolFilters').textContent, /已封禁1/);
  const buttons = descendants(card).filter(n => n.tagName === 'button');
  const switchBtn = buttons.find(n => n.textContent === '切换');
  const resetBtn = buttons.find(n => n.textContent === '用券');
  assert.equal(switchBtn, undefined);
  assert.equal(resetBtn.disabled, true);
  assert.equal(withClass(card, 'row-actions')[0].textContent.includes('重新登录'), false);

  h.ui.renderQuota({ ok: false, error: 'account_deactivated', message: '该账号已被 OpenAI 封禁或停用（account_deactivated）。' });
  assert.match(h.$('#quotaBox').textContent, /账号已封禁\/停用/);
  assert.equal(h.$('#quotaResetBtn').disabled, true);
});
