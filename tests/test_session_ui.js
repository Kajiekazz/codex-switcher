const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

// Execute the actual session-management functions, with DOM and HTTP doubles.
// No browser, local service, account, or app-server is contacted by these tests.
const html = fs.readFileSync(path.join(__dirname, '../codex_switcher/dashboard.html'), 'utf8');
const sessionScript = html.slice(html.indexOf('  let goalState = {'), html.indexOf('  function renderSwitchToggles('));

class Element {
  constructor(tag = 'div', text = '', className = '') {
    this.tagName = tag;
    this._text = text || '';
    this.className = className || '';
    this.children = [];
    this.dataset = {};
    this.style = {};
    this.listeners = {};
    this.classList = { toggle() {}, add() {}, remove() {} };
    this.value = '';
    this.hidden = true;
  }
  set textContent(value) { this._text = value; this.children = []; }
  get textContent() { return this._text + this.children.map(child => child.textContent).join(''); }
  appendChild(child) { this.children.push(child); return child; }
  addEventListener(event, callback) { this.listeners[event] = callback; }
  setAttribute(name, value) { this[name] = value; }
  focus() {}
  showModal() { this.open = true; }
  close() { this.open = false; }
}

function harness(initial = {}, storage = new Map()) {
  const elements = new Map();
  const calls = [];
  const confirmations = [];
  const timers = [];
  let clock = 1800000000000;
  let accept = true;
  let answer;
  const $ = selector => {
    if (!elements.has(selector)) elements.set(selector, new Element());
    return elements.get(selector);
  };
  const context = vm.createContext({
    Date: class extends Date { static now() { return clock; } },
    $, document: { createElement: tag => new Element(tag) },
    el: (tag, text, className) => new Element(tag, text, className),
    pill: (text, tone) => new Element('span', text, tone),
    empty: (title, detail) => new Element('div', title + detail),
    initials: () => 'T', formatAge: () => '刚刚', formatDuration: n => String(n),
    localStorage: { getItem: () => null, setItem() {} },
    sessionStorage: { getItem: key => storage.get(key) || null, setItem: (key, value) => storage.set(key, value) },
    window: { confirm: text => { confirmations.push(text); return accept; } },
    setTimeout: callback => { timers.push(callback); return timers.length; },
    clearTimeout: id => { timers[id - 1] = null; },
    fetch: async () => ({ json: async () => ({ processes: [] }) }),
    api: async (url, options) => {
      const body = options && JSON.parse(options.body);
      calls.push({ url, body });
      if (answer) return answer(url, body);
      if (url.startsWith('/api/goals') && !options) return {
        session_api_version: 6, enabled: true, goals: [], sessions: { total: 0 }, auto_resume: { enabled: false, thread_ids: [] },
      };
      if (url === '/api/goals/auto-resume') return { thread_ids: body.enabled ? [body.thread_id] : [] };
      if (url === '/api/goals/cancel-queued') return { results: body.thread_ids.map(thread_id => ({ thread_id, state: 'cancelled' })) };
      return { job: { id: 'test-job' } };
    },
  });
  vm.runInContext(sessionScript + `
    globalThis.ui = {
      goalJobThreads, canCreateGoal, goalResultLabel, autoResumeControl, goalLabel,
      renderGoals, renderGoalJob, renderGoalHistory, goalResumeBadge, sessionRow,
      toggleAutoResume, enableAutoResume, registerRunning, cancelGoalResume, interruptContinuation,
      taskRows, taskPresentation, blockedResume, pickerSections, renderPicker, openGoalPicker, closeGoalPicker,
      submitCreateGoals, refreshGoals, runGoalResume, autoResumeSummary, stopGoalPoll,
      queueRow, renderResumeQueue, pauseContinuations, removeContinuations, openLongGoal, closeLongGoal, updateLongGoalControls,
      setState(value) { goalState = value; syncAutoResume(); },
      state() { return goalState; },
      query(value) { goalQuery = value; },
      select(ids) { goalSelected.clear(); ids.forEach(id => goalSelected.add(id)); }
    };`, context);
  $('#goalPicker').open = true;
  context.ui.setState({ backendCompatible: true, enabled: true, goals: [], sessions: { total: 0 }, autoResume: { enabled: false, threadIds: [] }, ...initial });
  return { ui: context.ui, $, calls, confirmations, timers, storage,
    advance(ms) { clock += ms; },
    hidden(value) { context.document.hidden = value; },
    confirm(value) { accept = value; }, respond(fn) { answer = fn; } };
}

const thread = (id, fields = {}) => ({ thread_id: id, title: id, has_goal: true, armable: true, goal_status: 'active', ...fields });

test('remaining work excludes finished and skipped threads but includes the current thread', () => {
  const { ui } = harness();
  const result = ui.goalJobThreads({ state: 'running', thread_ids: ['done', 'current', 'queued', 'skip'],
    current_thread: 'current', results: [{ thread_id: 'done' }], skipped: ['skip'] });
  assert.equal(result.current, 'current');
  assert.deepEqual(Array.from(result.remaining), ['current', 'queued']);
  assert.equal(ui.goalJobThreads({ state: 'partial', thread_ids: ['old'] }).remaining.size, 0);
});

test('rendered rows do not label completed or skipped threads as queued', () => {
  const h = harness();
  const job = { state: 'running', id: 'job', current_thread: 'current',
    thread_ids: ['done', 'current', 'queued', 'skip'], results: [{ thread_id: 'done', ok: true }], skipped: ['skip'] };
  const work = h.ui.goalJobThreads(job);
  h.ui.setState({ enabled: true, job });
  assert.doesNotMatch(h.ui.sessionRow(thread('done'), work.current, work.remaining).textContent, /等待发送/);
  assert.doesNotMatch(h.ui.sessionRow(thread('skip'), work.current, work.remaining).textContent, /等待发送/);
  assert.match(h.ui.sessionRow(thread('queued'), work.current, work.remaining).textContent, /等待发送/);
  assert.match(h.ui.sessionRow(thread('current'), work.current, work.remaining).textContent, /正在发送/);
});

test('marking an automatic target does not enable the global switch', async () => {
  const h = harness();
  h.respond((url, body) => body ? { thread_ids: ['target'] } : {
    session_api_version: 6, enabled: true, auto_resume: { enabled: false, thread_ids: ['target'] } });
  await h.ui.toggleAutoResume('target', true);
  assert.equal(h.ui.state().autoResume.enabled, false);
  assert.equal(h.ui.autoResumeControl('target').label, '自动恢复已全局暂停');
  assert.match(h.$('#goalMsg').textContent, /先开启自动恢复总开关/);
  assert.equal(h.calls.some(call => call.url === '/api/settings'), false);
});

test('a saved preference must not claim recovery is active while a previous pause still applies', async () => {
  const h = harness({autoResume:{enabled:true,threadIds:[]}});
  h.respond((url, body) => body ? {thread_ids:['target']} : {
    session_api_version:6, enabled:true, auto_resume:{enabled:true,thread_ids:['target']},
    resume_queue:{items:[{thread_id:'target',state:'paused',group:'recent',paused:true,actions:['follow_turn'],
      recovery:{enabled:true,effective:false}}]}});
  await h.ui.toggleAutoResume('target',true);
  assert.match(h.$('#goalMsg').textContent,/旧暂停.*恢复自动续跑/);
  assert.doesNotMatch(h.$('#goalMsg').textContent,/已开启此会话/);
  assert.deepEqual(h.calls.filter(c=>c.body).map(c=>c.url),['/api/goals/auto-resume']);
});

test('the master switch is an explicit hot-applied pause/resume control', async () => {
  const h = harness();
  await h.ui.enableAutoResume(true);
  assert.deepEqual(h.calls[0], { url: '/api/settings', body: { confirm: true, values: { auto_resume_after_switch: true } } });
  await h.ui.enableAutoResume(false);
  assert.deepEqual(h.calls[2].body, { confirm: true, values: { auto_resume_after_switch: false } });
  assert.equal(h.confirmations.length, 0);
});

test('automatic registration is separate from submission and does not modify goals', async () => {
  const h = harness({ sessions: { recent: [thread('busy', { execution: { state: 'running', turn_id: 'one' } })] } });
  h.respond((url, body) => body ? { thread_ids: ['busy'] } : { session_api_version: 6, enabled: true,
    auto_resume: { enabled: true, thread_ids: ['busy'] },
    resume_queue: { registrations: [{ thread_id: 'busy', registration_only: true, continue_once: true }] } });
  await h.ui.registerRunning('busy', 'one');
  assert.deepEqual(h.calls.filter(call => call.body), [{ url: '/api/goals/register',
    body: { confirm: true, thread_id: 'busy', turn_id: 'one' } }]);
  assert.equal(h.ui.taskRows().length, 1);
  assert.match(h.$('#resumeQueueList').textContent, /仅自动恢复.*取消自动恢复/);
  assert.doesNotMatch(h.$('#resumeQueueList').textContent, /立即停止|删除任务|正在续跑/);
});

test('a later ordinary turn can be registered without taking over the conversation', () => {
  const current = { state: 'running', turn_id: 'later' };
  const item = { thread_id: 'ordinary', registration_only: true, different_turn: true, continue_once: true };
  const h = harness({ execution: { ordinary: current }, autoResume: { enabled: true, threadIds: ['ordinary'] },
    resumeQueue: { registrations: [item] } });
  const row = h.ui.queueRow(item);
  assert.match(row.textContent, /当前回合还未登记.*登记本轮.*取消自动恢复/);
  assert.doesNotMatch(row.textContent, /立即停止|删除任务|正在续跑/);
  assert.match(h.ui.sessionRow(thread('ordinary', { has_goal: false })).textContent, /加入自动恢复/);
  assert.deepEqual(h.calls, []);
});

test('stop selection ignores finished and skipped threads and targets only remaining work', async () => {
  const h = harness({ job: { state: 'running', thread_ids: ['done', 'current', 'queued', 'skip'],
    current_thread: 'current', results: [{ thread_id: 'done' }], skipped: ['skip'] } });
  h.ui.select(['done', 'queued', 'skip']);
  await h.ui.cancelGoalResume();
  assert.deepEqual(h.calls[0].body, { confirm: true, thread_ids: ['queued'] });
  assert.equal(h.calls[0].url, '/api/goals/cancel-queued');
});

test('cancelling a dispatching chat requests queue withdrawal without claiming turn interruption', async () => {
  const h = harness({ job: { state: 'running', thread_ids: ['current', 'queued'], current_thread: 'current' } });
  h.ui.select(['current']);
  await h.ui.cancelGoalResume();
  assert.deepEqual(h.calls[0].body, { confirm: true, thread_ids: ['current'] });
  assert.equal(h.calls[0].url, '/api/goals/cancel-queued');
  assert.doesNotMatch(h.$('#goalMsg').textContent, /已停止/);
});

test('read-only state blocks creation and internal sessions cannot be selected for creation', async () => {
  const h = harness({ enabled: false, sessions: { total: 1, recent: [thread('new', { has_goal: false })] } });
  h.ui.select(['new']);
  h.ui.renderGoals();
  h.ui.openLongGoal('new');
  assert.equal(h.$('#longGoalSave').disabled, true);
  await h.ui.submitCreateGoals();
  assert.equal(h.calls.length, 0);
  assert.equal(h.ui.canCreateGoal({ has_goal: false, internal: true }), false);
  assert.equal(h.ui.canCreateGoal({ has_goal: false, internal: false }), true);
});

test('active goals, partial jobs, cancelled results and previews have distinct labels', () => {
  const h = harness({ job: { dry_run: true } });
  assert.equal(h.ui.goalLabel('active'), '已激活');
  assert.equal(h.ui.goalResultLabel({ ok: false, cancelled: true, error: 'cancelled' }), '已取消');
  assert.equal(h.ui.goalResultLabel({ ok: false, error: 'skipped_by_user' }), '已跳过');
  assert.equal(h.ui.goalResultLabel({ ok: true, delivered: true }), '消息已出队 · 未找到对应回合');
  assert.equal(h.ui.goalResultLabel({ ok: true, pending: true, delivered: false }), '已排队');
  // The row is queued but the conversation is archived: it will never run.
  assert.equal(
    h.ui.goalResultLabel({ ok: true, pending: false, delivered: false, queue_abandoned: true }),
    '未续跑 · 会话已归档'
  );
  h.ui.renderGoalHistory([{ state: 'partial', results: [{ thread_id: 'cancelled', cancelled: true }] }]);
  assert.match(h.$('#goalHistory').textContent, /部分完成/);
  assert.match(h.$('#goalHistory').textContent, /已取消/);
  assert.match(h.ui.sessionRow(thread('preview'), 'preview', new Set(['preview'])).textContent, /正在预览/);
});

test('queue disappearance does not claim that a turn started', () => {
  const h = harness();
  const queued = h.ui.goalResumeBadge({ ok: true, pending: true, delivered: false, finished_at: '2026-11-02T09:26:59Z', watch: { attempts: 2 } });
  assert.match(queued.textContent, /已排队 · 等桌面端取走/);
  assert.match(queued.textContent, /重试 2 次/);
  assert.doesNotMatch(queued.textContent, /已续跑/);
  assert.equal(queued.className, 'warn');

  // Repeated wakes that never reach the app are a different problem than
  // "the app is just busy": say so after a few retries.
  const silent = h.ui.goalResumeBadge({ ok: true, pending: true, delivered: false, finished_at: '2026-11-02T09:26:59Z', watch: { attempts: 4 } });
  assert.match(silent.textContent, /已排队 · 桌面端未响应唤醒/);
  assert.match(silent.title, /PrimaryRuntime/);
  assert.doesNotMatch(silent.textContent, /已续跑/);

  const taken = h.ui.goalResumeBadge({ ok: true, pending: false, delivered: true, finished_at: '2026-11-02T09:26:59Z' });
  assert.match(taken.textContent, /消息已出队 · 未找到对应回合/);
  assert.doesNotMatch(taken.textContent, /已续跑/);
  assert.match(taken.title, /不算执行成功/);
  assert.equal(taken.className, 'warn');

  const expired = h.ui.goalResumeBadge({ ok: true, pending: false, delivered: false, queue_expired: true });
  assert.match(expired.textContent, /桌面端未取走/);
  assert.equal(expired.className, 'bad');

  // Archived conversation: the row can never be taken, so don't imply waiting.
  const archived = h.ui.goalResumeBadge({ ok: true, pending: false, delivered: false, queue_abandoned: true });
  assert.match(archived.textContent, /未续跑 · 会话已归档/);
  assert.doesNotMatch(archived.textContent, /已排队|已续跑/);
  assert.match(archived.title, /取消归档/);
});

test('filter totals correspond to visible tasks, never to unrelated queue messages', () => {
  const h = harness({ queueWatch: { pending: 2 }, resumeQueue: { items: [{ thread_id: 'one', group: 'waiting', state: 'queued' }] } });
  h.ui.renderGoals();
  assert.match(h.$('#resumeFilters').textContent, /全部1.*等待中1/);
  assert.doesNotMatch(h.$('#resumeFilters').textContent, /等待中2/);
});

test('a filtered list does not offer to delete unseen automatic marks', () => {  const h = harness({ autoResume: { enabled: true, threadIds: ['not-in-current-page'] } });
  h.ui.renderGoals();
  assert.doesNotMatch(h.$('#goalHint').textContent, /失效|清理/);
});

test('truncated lists show loaded counts and the search boundary', () => {
  const h = harness({ sessions: { total: 800, shown: 500, truncated: true } });
  h.ui.renderGoals();
  assert.match(h.$('#goalCount').textContent, /500\/800/);
  assert.match(h.$('#goalHint').textContent, /搜索仅覆盖已加载会话/);
});

test('late status responses cannot overwrite a newer rendered state', async () => {
  const h = harness();
  const resolve = [];
  h.respond(() => new Promise(done => resolve.push(done)));
  const older = h.ui.refreshGoals();
  const newer = h.ui.refreshGoals();
  resolve[1]({ enabled: true, sessions: { total: 2 }, auto_resume: {} });
  await newer;
  resolve[0]({ enabled: false, sessions: { total: 1 }, auto_resume: {} });
  await older;
  assert.equal(h.ui.state().enabled, true);
  assert.equal(h.ui.state().sessions.total, 2);
});

test('active goal polling owns its cadence while manual refresh still runs immediately', async () => {
  const h = harness();
  h.respond(() => ({ enabled: true, session_api_version: 6, sessions: { total: 0 }, execution_watch: { active: 1 } }));
  await h.ui.refreshGoals();
  assert.equal(h.calls[0].url, '/api/goals?force=1');
  assert.equal(h.timers.length, 1);
  await h.ui.refreshGoals({ force: false });
  assert.equal(h.calls.length, 1, 'dashboard cadence must not duplicate the active timer');
  await h.timers.shift()();
  assert.equal(h.calls[1].url, '/api/goals');
  assert.equal(h.timers.length, 1);
  await h.ui.refreshGoals();
  assert.equal(h.calls[2].url, '/api/goals?force=1');
  assert.equal(h.timers.length, 1, 'manual refresh must not create another active timer');
});

test('automatic goal reads share an in-progress request without delaying manual refresh', async () => {
  const h = harness(), resolve = [];
  h.respond(() => new Promise(done => resolve.push(done)));
  const automatic = h.ui.refreshGoals({ force: false });
  const duplicate = h.ui.refreshGoals({ force: false });
  assert.equal(h.calls.length, 1);
  const manual = h.ui.refreshGoals();
  assert.equal(h.calls.length, 2);
  resolve[1]({ session_api_version: 6, sessions: { total: 2 } }); await manual;
  resolve[0]({ session_api_version: 6, sessions: { total: 1 } }); await Promise.all([automatic, duplicate]);
  assert.equal(h.ui.state().sessions.total, 2);
});

test('an old backend blocks new mutations until the service is updated', async () => {
  const h = harness();
  h.respond(() => ({
    enabled: true, running: true,
    goals: [thread('current')], sessions: { total: 1, recent: [thread('current')] },
    job: { id: 'old-job', state: 'running', thread_ids: ['current'], current_thread: 'current' },
  }));
  await h.ui.refreshGoals();
  h.ui.select(['current']);
  h.ui.renderGoals();
  assert.match(h.$('#goalFix').textContent, /服务仍在运行旧代码/);
  assert.equal(h.$('#goalResumeBtn').disabled, true);
  assert.equal(h.$('#goalPreviewBtn').disabled, true);
  h.ui.openLongGoal('current');
  assert.equal(h.$('#longGoalContinue').disabled, true);
  assert.equal(h.$('#resumeAdd').disabled, true);
  const before = h.calls.length;
  await h.ui.runGoalResume(false);
  await h.ui.registerRunning('current', 'turn');
  await h.ui.submitCreateGoals();
  await h.ui.enableAutoResume();
  await h.ui.toggleAutoResume('current', true);
  assert.equal(h.calls.length, before);
  assert.equal(h.confirmations.length, 0);
});

test('switch outcomes distinguish submitted, skipped and failed auto resume', () => {
  const h = harness();
  assert.match(h.ui.autoResumeSummary({ ok: true, job: { id: 'job', thread_ids: ['a'] } }), /任务已提交：job · 1 个目标/);
  assert.match(h.ui.autoResumeSummary({ ok: true, skipped: 'no_marked_goal' }), /没有标记自动续跑/);
  assert.match(h.ui.autoResumeSummary({ ok: true, skipped: 'auto_resume_disabled' }), /总开关已关闭/);
  assert.match(h.ui.autoResumeSummary({ ok: true, skipped: 'goal_resume_disabled' }), /功能未启用/);
  assert.match(h.ui.autoResumeSummary({ ok: false, error: 'callback failed' }), /自动续跑失败：callback failed/);
  assert.match(h.ui.autoResumeSummary(null), /服务未返回结果/);
  h.ui.setState({ enabled: true, running: true,
    job: { id: 'job', state: 'running', thread_ids: ['a'], current_thread: 'a' },
    autoResume: { enabled: true, last: { ok: false, skipped: 'job_running' } },
  });
  h.ui.renderGoals();
  assert.match(h.$('#goalAutoStatus').textContent, /旧任务尚未释放/);
});

test('an ordinary chat requests goal preparation through the resume endpoint without a separate create call', async () => {
  const h = harness({ sessions: { total: 1, recent: [thread('ordinary', { has_goal: false, armable: false })] } });
  await h.ui.runGoalResume(false, ['ordinary']);
  assert.deepEqual(h.calls[0], { url: '/api/goals/resume', body: { thread_ids: ['ordinary'], dry_run: false, confirm: true, continue_once: true } });
  assert.equal(h.calls.some(call => call.url === '/api/goals/create'), false);
  assert.equal(h.confirmations.length, 0);
});

test('the queue keeps goal preparation warnings separate from continuation failures', () => {
  const h = harness();
  const row = h.ui.queueRow({ thread_id: 'fallback', title: 'fallback', label: '已排队', group: 'waiting',
    result: { ok: true, goal_creation_error: 'goal store unavailable' } });
  assert.match(row.textContent, /已排队/);
  assert.match(row.textContent, /补建长期目标失败，本次使用普通消息续跑：goal store unavailable/);
  assert.doesNotMatch(row.textContent, /投递失败/);
});

test('retrying a paused goal preserves the selected single-turn mode', async () => {
  const h = harness({ sessions: { total: 1, recent: [thread('paused', { goal_status: 'paused' })] } });
  const row = h.ui.queueRow({ thread_id: 'paused', label: '需处理', group: 'attention', goal_status: 'paused',
    can_retry: true, continue_once: true });
  const actions = row.children.find(child => child.className === 'row-actions');
  const resume = actions.children.find(child => child.textContent === '重试');
  await resume.listeners.click();
  assert.equal(h.calls[0].body.continue_once, true);
});

test('a goal active flag does not show a running turn or a stop action', () => {
  const h = harness();
  const row = h.ui.sessionRow(thread('idle'), null, new Set(), 'recent');
  assert.doesNotMatch(row.textContent, /会话运行中|前往 Codex 停止/);
  const running = h.ui.sessionRow(thread('running', { execution: { state: 'running' } }), null, new Set(), 'recent');
  assert.match(running.textContent, /会话运行中.*加入自动恢复/);
  assert.doesNotMatch(running.textContent, /立即停止|前往 Codex 停止/);
});

test('resuming a long-running goal is a separate explicit operation', async () => {
  const h = harness({ sessions: { total: 1, recent: [thread('goal', { goal_status: 'paused' })] } });
  await h.ui.runGoalResume(false, ['goal'], false);
  assert.equal(h.calls[0].body.continue_once, false);
  assert.equal(h.confirmations.length, 0);
});

test('the picker uses a single mode choice for selected sessions', async () => {
  assert.match(html, /<option value="once">只跑一轮<\/option><option value="continuous">持续到完成<\/option>/);
  for (const [mode, once] of [['once', true], ['continuous', false]]) {
    const h = harness({ sessions: { total: 1, recent: [thread('choice')] } });
    const row = h.ui.sessionRow(thread('choice'), null, new Set(), 'recent');
    const box = row.children[0].children[0];
    box.checked = true;
    box.listeners.change();
    h.$('#goalResumeMode').value = mode;
    await h.ui.runGoalResume(false);
    assert.equal(h.calls[0].body.continue_once, once);
    assert.equal(h.$('#goalPicker').open, false);
  }
});

test('clicking continuation during an active turn stays informational and sends nothing', async () => {
  const initial = { sessions: { total: 1, recent: [thread('busy', { has_goal: false, execution: { state: 'running' } })] } };
  const h = harness(initial);
  await h.ui.runGoalResume(false, ['busy'], false);
  assert.equal(h.calls.some(call => call.url === '/api/goals/resume'), false);
  assert.match(h.$('#goalMsg').textContent, /会话正在运行，未重复投递/);
  assert.doesNotMatch(h.$('#goalMsg').className, /bad|warn/);
  assert.match(h.$('#resumeRequestFeedback').textContent, /busy.*未新增排队.*也未修改长期目标/);
  assert.equal(h.$('#resumeRequestFeedback').hidden, false);
  assert.match(h.ui.sessionRow(initial.sessions.recent[0], null, new Set()).textContent, /加入自动恢复/);
  assert.equal(h.ui.taskRows().length, 0);
  assert.equal(h.ui.state().resumeQueue, undefined);
  const reloaded = harness(initial, h.storage);
  reloaded.ui.renderGoals();
  assert.match(reloaded.$('#resumeRequestFeedback').textContent, /未新增排队/);
  assert.equal(reloaded.calls.length, 0);
});

test('backend active-turn races show the same non-queued result without inventing a task', async () => {
  const h = harness({ sessions: { recent: [thread('race')] } });
  h.respond((url, body) => body ? { job: { noop: true, state: 'already_running', skipped_running: ['race'] } } :
    { session_api_version: 6, enabled: true, sessions: { recent: [thread('race', { execution: { state: 'running' } })] } });
  await h.ui.runGoalResume(false, ['race'], false);
  assert.equal(h.calls.filter(call => call.body).length, 1);
  assert.match(h.$('#resumeRequestFeedback').textContent, /未新增排队.*会话正在运行/);
  assert.doesNotMatch(h.$('#resumeRequestFeedback').textContent, /服务已受理|正在续跑/);
  assert.equal(h.ui.taskRows().length, 0);
});

test('a slow submission stays visible and cannot be submitted twice before acceptance', async () => {
  const h = harness({ sessions: { recent: [thread('slow')] } });
  h.ui.select(['slow']);
  let accept;
  h.respond((url, body) => body ? new Promise(resolve => { accept = resolve; }) :
    { session_api_version: 6, enabled: true, sessions: { recent: [thread('slow')] },
      // The previous attempt is not evidence that this new request completed.
      last_resume: { slow: { job_id: 'old', ok: true, execution: { state: 'completed' } } } });
  const submission = h.ui.runGoalResume(false, ['slow'], true);
  assert.match(h.$('#resumeRequestFeedback').textContent, /正在提交，等待服务确认受理/);
  assert.equal(h.$('#goalResumeBtn').disabled, true);
  await h.ui.runGoalResume(false, ['slow'], true);
  assert.equal(h.calls.filter(call => call.body).length, 1);
  accept({ job: { id: 'new' } });
  await submission;
  assert.match(h.$('#resumeRequestFeedback').textContent, /服务已受理，等待确认入队/);
  assert.doesNotMatch(h.$('#resumeRequestFeedback').textContent, /已结束/);
  assert.ok(h.timers.length > 0);
});

test('the click receipt follows its own queue entry through start and completion', async () => {
  const h = harness({ sessions: { recent: [thread('target')] } });
  let phase = 'queued';
  const labels = { queued: '已排队', running: '正在续跑', completed: '单次续跑已结束' };
  h.respond((url, body) => body ? { job: { id: 'own' } } : {
    session_api_version: 6, enabled: true, sessions: { recent: [thread('target')] },
    resume_queue: { items: [{ thread_id: 'target', title: 'target', state: phase,
      group: phase === 'completed' ? 'recent' : phase === 'running' ? 'running' : 'waiting',
      label: labels[phase], result: { job_id: 'own' } }] },
  });
  await h.ui.runGoalResume(false, ['target'], true);
  assert.match(h.$('#resumeRequestFeedback').textContent, /已排队/);
  phase = 'running'; await h.ui.refreshGoals();
  assert.match(h.$('#resumeRequestFeedback').textContent, /正在续跑/);
  phase = 'completed'; await h.ui.refreshGoals();
  assert.match(h.$('#resumeRequestFeedback').textContent, /单次续跑已结束/);
  assert.equal(h.$('#resumeQueueRecent').open, true);
  assert.match(h.$('#resumeQueueRecentList').textContent, /target/);
});

test('an interrupted response remains unconfirmed across reload and is never shown as queued', async () => {
  const initial = { sessions: { recent: [thread('lost')] } };
  const h = harness(initial);
  h.respond(() => { throw new Error('connection lost'); });
  await h.ui.runGoalResume(false, ['lost'], false);
  assert.match(h.$('#resumeRequestFeedback').textContent, /提交结果未确认.*避免重复提交/);
  assert.doesNotMatch(h.$('#resumeRequestFeedback').textContent, /已排队|服务已受理/);
  assert.match(h.$('#goalMsg').className, /warn/);
  const reloaded = harness(initial, h.storage);
  reloaded.ui.renderGoals();
  assert.match(reloaded.$('#resumeRequestFeedback').textContent, /提交结果未确认/);
  assert.equal(reloaded.calls.length, 0);
});

test('reloading while a request was submitting does not leave a permanent submitting state', () => {
  const storage = new Map([['codexResumeRequests', JSON.stringify([
    { thread_id: 'reload', title: 'reload', state: 'submitting', label: '正在提交' },
  ])]]);
  const h = harness({}, storage);
  h.ui.renderGoals();
  assert.match(h.$('#resumeRequestFeedback').textContent, /提交结果未确认/);
  assert.doesNotMatch(h.$('#resumeRequestFeedback').textContent, /正在提交/);
});

test('explicit server rejection is displayed beside the operation and in the queue feedback', async () => {
  const h = harness({ sessions: { recent: [thread('rejected')] } });
  h.respond(() => { const error = new Error('已有续跑任务在执行'); error.data = { error: 'job_running' }; throw error; });
  await h.ui.runGoalResume(false, ['rejected'], true);
  assert.match(h.$('#resumeRequestFeedback').textContent, /提交失败：已有续跑任务在执行/);
  assert.match(h.$('#goalMsg').className, /bad/);
});

test('batch submission skips active turns while allowing idle chats', async () => {
  const h = harness({ sessions: { total: 2, recent: [thread('busy', { execution: { state: 'running' } }), thread('idle')] } });
  await h.ui.runGoalResume(false, ['busy', 'idle'], true);
  assert.deepEqual(h.calls[0].body.thread_ids, ['idle']);
  assert.match(h.$('#goalMsg').textContent, /已跳过 1 个正在运行/);
});

test('bulk mode selection controls all explicitly selected sessions', async () => {
  for (const [mode, once] of [['continuous', false], ['once', true]]) {
    const h = harness({ sessions: { total: 2, recent: [thread('one'), thread('two')] } });
    h.$('#goalResumeMode').value = mode;
    await h.ui.runGoalResume(false, ['one', 'two']);
    assert.equal(h.calls[0].body.continue_once, once);
    assert.equal(h.confirmations.length, 1);
  }
});

test('withdrawal binds to the specific queue row or submission job', async () => {
  const h = harness({job:{state:'running',id:'new-job',thread_ids:['sending']},
    pendingResume:{waiting:{owned_queue:true, pending:true, queued_id:'msg-A'}}});
  await h.ui.cancelGoalResume(['waiting','sending']);
  assert.deepEqual(h.calls[0].body.expected_requests,{waiting:{queued_id:'msg-A'},sending:{job_id:'new-job'}});
});

test('queue cancellation remains available after the dispatch job has finished', async () => {
  const h = harness({ running: false, lastResume: { pending: { owned_queue: true, pending: true } } });
  h.ui.renderGoals();
  assert.doesNotMatch(html, /取消全部排队/);
  await h.ui.cancelGoalResume();
  assert.equal(h.calls.length, 0);
  await h.ui.cancelGoalResume(['pending']);
  assert.deepEqual(h.calls[0], { url: '/api/goals/cancel-queued', body: { confirm: true, thread_ids: ['pending'] } });
});

test('a matched queue turn replaces transport status with running and then its terminal result', () => {
  const h = harness();
  const result = { ok: true, delivered: true, execution: {
    state: 'running', turn_id: 'this-turn', started_at: '2026-11-02T12:57:40Z', correlation: 'queue_turn_message',
  } };
  const running = h.ui.goalResumeBadge(result);
  assert.match(running.textContent, /正在续跑/);
  assert.doesNotMatch(running.textContent, /出队|待确认/);
  assert.match(running.title, /this-turn/);
  assert.match(running.title, /实际开始/);
  assert.equal(h.ui.goalResultLabel({ ...result, execution: { ...result.execution, state: 'completed' } }), '本次续跑已结束');
  assert.equal(h.ui.goalResultLabel({ ...result, execution: { ...result.execution, state: 'failed' } }), '本次续跑失败');
  assert.equal(h.ui.goalResultLabel({ ...result, execution: { ...result.execution, state: 'interrupted' } }), '本次续跑已中断');
});

test('missing execution evidence becomes a warning with a concrete action', () => {
  const h = harness();
  const badge = h.ui.goalResumeBadge({ ok: true, delivered: true, execution: { state: 'unconfirmed' } });
  assert.match(badge.textContent, /未找到本次续跑回合/);
  assert.equal(badge.className, 'warn');
  assert.match(badge.title, /90 秒/);
  assert.match(badge.title, /查看会话/);
  assert.match(badge.title, /不表示会话出错/);
  assert.doesNotMatch(badge.textContent, /成功|正在续跑/);
});

test('receipt monitoring keeps polling after the queue and dispatch job are both done', async () => {
  const h = harness();
  h.respond(() => ({ session_api_version: 6, enabled: true, goals: [],
    sessions: { total: 0 }, execution_watch: { active: 1 }, queue_watch: { pending: 0 } }));
  await h.ui.refreshGoals();
  assert.equal(h.ui.state().executionWatch.active, 1);
  assert.equal(h.timers.length, 1);
});

test('graceful pause waits for the turn to finish without requesting manual intervention', async () => {
  const h = harness({ execution: {chat: {state:'running', turn_id:'turn-before-click'}},
    resumeQueue: { items: [{ thread_id: 'chat', title: 'target', group: 'running',
    state: 'running', label: '正在续跑', can_pause: true }], counts: { running: 1 } } });
  h.respond((url, body) => url === '/api/goals/pause'
    ? { results: [{ thread_id: 'chat', goal_paused: true, after_turn: true, needs_manual_stop: true }] }
    : { session_api_version: 6, enabled: true, resume_queue: { items: [], counts: {} } });
  await h.ui.pauseContinuations(['chat', 'chat']);
  assert.deepEqual(h.calls[0], { url: '/api/goals/pause', body: { confirm: true, thread_ids: ['chat'], expected_turns: {chat:'turn-before-click'} } });
  assert.match(h.$('#resumeQueueMsg').textContent, /本轮结束后暂停/);
  assert.doesNotMatch(h.$('#resumeQueueMsg').textContent, /已停止/);
  assert.equal(h.confirmations.length, 0);
});

test('the queue uses the same automatic recovery state as the session row', () => {
  const h = harness({ autoResume: { enabled: true, threadIds: ['chat'] } });
  const row = h.ui.queueRow({ thread_id: 'chat', title: 'target', group: 'running', label: '正在续跑',
    needs_manual_stop: true, attempts: [] });
  assert.equal(row.children.find(node => node.role === 'switch')['aria-checked'], 'true');
  assert.doesNotMatch(row.textContent, /前往 Codex 停止/);
  assert.equal(h.ui.autoResumeControl('chat').label, '自动恢复已开启');
});

test('the unified goal entry reuses the existing objective and never calls create', async () => {
  const h = harness({ goals: [{ thread_id: 'goal', status: 'paused', objective: 'keep this objective' }],
    sessions: { total: 1, recent: [thread('goal', { goal_status: 'paused' })] } });
  h.ui.openLongGoal('goal');
  assert.equal(h.$('#longGoalObjective').value, 'keep this objective');
  assert.equal(h.$('#longGoalObjective').readOnly, true);
  assert.equal(h.$('#longGoalSave').hidden, true);
  await h.ui.submitCreateGoals(true);
  assert.equal(h.calls[0].url, '/api/goals/resume');
  assert.equal(h.calls[0].body.continue_once, false);
  assert.equal(h.calls.some(call => call.url === '/api/goals/create'), false);
});

test('creating a goal through the unified entry saves paused before an explicit start', async () => {
  const h = harness({ sessions: { total: 1, recent: [thread('ordinary', { has_goal: false })] } });
  let created = false;
  h.respond((url, body) => {
    if (url === '/api/goals/create') { created = true; return { created: [{ thread_id: 'ordinary' }] }; }
    if (url === '/api/goals/resume') return { job: { id: 'test-job' } };
    return { session_api_version: 6, enabled: true,
      goals: created ? [{ thread_id: 'ordinary', status: 'paused', objective: 'concrete outcome' }] : [],
      sessions: { total: 1, recent: [thread('ordinary', { has_goal: false })] } };
  });
  h.ui.openLongGoal('ordinary');
  await h.ui.submitCreateGoals(true);
  assert.equal(h.calls.length, 0); // Missing objective is a visible validation error.
  h.$('#longGoalObjective').value = 'concrete outcome';
  await h.ui.submitCreateGoals(true);
  assert.deepEqual(h.calls[0].body, { thread_ids: ['ordinary'], objective: 'concrete outcome', status: 'paused', confirm: true });
  assert.equal(h.calls.filter(call => call.url === '/api/goals/resume').length, 1);
});

test('the task board stays independent of the picker and deduplicates pinned chats', () => {
  const pinned = thread('pinned'), next = thread('next');
  const h = harness({ sessions: { total: 2, pinned: [pinned], projects: [{ id: 'p', items: [pinned, next] }], recent: [next] } });
  h.$('#goalPicker').open = false;
  h.ui.renderGoals();
  assert.equal(h.$('#goalList').children.length, 0);
  assert.match(h.$('#resumeQueueList').textContent, /还没有管理的会话/);
  assert.deepEqual(Array.from(h.ui.pickerSections(), section => Array.from(section.items, item => item.thread_id)), [['pinned'], ['next']]);
  h.ui.select(['pinned']);
  h.ui.closeGoalPicker();
  h.ui.renderPicker();
  assert.equal(h.$('#goalResumeBtn').disabled, true);
  assert.doesNotMatch(html, /id="goalStopBtn"|id="resumeQueuePauseAll"|codexGoalSelection/);
});

test('a stop keeps the task and sends the expected turn id only after confirmation', async () => {
  const h = harness();
  const row = {thread_id: 'chat', title: 'managed'};
  h.confirm(false);
  await h.ui.interruptContinuation(row, 'turn-a');
  assert.equal(h.calls.length, 0);
  h.confirm(true);
  h.respond((url, body) => body ? {results: [{thread_id: 'chat', stopped: true, state: 'paused'}]} :
    {session_api_version: 6, enabled: true, resume_queue: {items: [{...row, group: 'recent', state: 'paused', can_resume: true}]}});
  await h.ui.interruptContinuation(row, 'turn-a');
  assert.deepEqual(h.calls.filter(call => call.body), [{url: '/api/goals/interrupt', body: {
    confirm: true, thread_ids: ['chat'], expected_turns: {chat: 'turn-a'} }}]);
  assert.match(h.$('#resumeQueueMsg').textContent, /已停止.*保留/);
  assert.match(h.$('#resumeQueueList').textContent, /已暂停.*继续/);
});

test('an unconfirmed submission needs a new read and explicit confirmation before retry', async () => {
  const row = { thread_id: 'unknown', title: 'unknown', group: 'attention', state: 'unconfirmed',
    result: {job_id: 'first', pending: false}, continue_once: true };
  const h = harness({resumeQueue: {items: [row]}, sessions: {recent: [thread('unknown')]}});
  const descendants = node => [node, ...node.children.flatMap(descendants)];
  const button = () => descendants(h.ui.queueRow(row)).find(node => node.textContent === '核对后重试');
  const snapshot = {session_api_version:6, enabled:true, resume_queue:{items:[row]}, sessions:{recent:[thread('unknown')]}};
  h.respond((url, body) => body ? {job:{id:'second'}} : snapshot);
  await h.ui.runGoalResume(false, ['unknown'], true);
  assert.equal(h.calls.length, 0);
  h.confirm(false);
  await button().listeners.click();
  assert.equal(h.calls.filter(call => call.body).length, 0);
  assert.equal(h.confirmations.length, 1);
  h.confirm(true);
  await button().listeners.click();
  assert.equal(h.calls.filter(call => call.body).length, 1);
  assert.equal(h.calls.find(call => call.body).body.continue_once, true);
  snapshot.execution = {unknown: {state:'running', turn_id:'later'}};
  await button().listeners.click();
  assert.equal(h.calls.filter(call => call.body).length, 1);
});

test('queued one-shot and continuous tasks have distinct primary controls', () => {
  const h = harness();
  const queued = {thread_id:'one', group:'waiting', state:'queued', can_pause:true, can_cancel:true};
  const actions = row => h.ui.queueRow(row).children.find(node => node.className === 'row-actions').textContent;
  assert.match(actions({...queued,continue_once:true}), /撤回排队/);
  assert.doesNotMatch(actions({...queued,continue_once:true}), /暂停/);
  assert.match(actions({...queued,continue_once:false}), /暂停/);
  assert.doesNotMatch(actions({...queued,continue_once:false}), /撤回排队/);
});

test('a pending owned message blocks another continuation request', async () => {
  const h = harness({ pendingResume: { ordinary: { pending: true, owned_queue: true } },
    sessions: { total: 1, recent: [thread('ordinary', { has_goal: false })] } });
  await h.ui.runGoalResume(false, ['ordinary']);
  assert.equal(h.calls.length, 0);
  assert.match(h.$('#goalMsg').textContent, /已有续跑请求在排队/);
});

test('the managed queue continues polling across goal turns after the first receipt is terminal', async () => {
  const h = harness();
  h.respond(() => ({ session_api_version: 6, enabled: true, resume_queue: { items: [], counts: {}, active: 1 },
    execution_watch: { active: 0 } }));
  await h.ui.refreshGoals();
  assert.equal(h.timers.length, 1);
});

test('only the unified goal entry exists in the page, and the master switch is in settings', () => {
  assert.doesNotMatch(html, /id="goalAutoMaster"|id="goalGoalResumeBtn"|id="goalCreateBtn"/);
  assert.match(html, /id="longGoalModal"/);
  assert.match(html, /id="resumeQueue"/);
});

test('paused continuations and their continue action remain visible outside collapsed history', () => {
  const h = harness({ resumeQueue: { items: [{ thread_id: 'paused', title: 'paused target',
    group: 'recent', state: 'paused', label: '已暂停', can_resume: true, can_remove: true }], counts: { recent: 1 } } });
  h.ui.renderResumeQueue();
  assert.match(h.$('#resumeQueueList').textContent, /已暂停/);
  assert.match(h.$('#resumeQueueList').textContent, /继续/);
  assert.match(h.$('#resumeQueueList').textContent, /删除/);
  assert.doesNotMatch(h.$('#resumeQueueRecentList').textContent, /paused target/);
});

test('delete requests targeted force-stop and leaves a failed stop visible', async () => {
  const h = harness();
  h.respond((url) => url === '/api/goals/remove'
    ? { results: [{ thread_id: 'chat', removed: false, error: 'desktop_stop_not_confirmed' }] }
    : { session_api_version: 6, enabled: true });
  await h.ui.removeContinuations(['chat']);
  assert.deepEqual(h.calls[0], { url: '/api/goals/remove', body: { confirm: true, thread_ids: ['chat'] } });
  assert.match(h.$('#resumeQueueMsg').textContent, /未删除.*desktop_stop_not_confirmed/);
});

test('unchanged session refreshes preserve existing nodes and target text being edited', () => {
  const h = harness({ sessions: { total: 1, recent: [thread('chat', { has_goal: false })] } });
  const descendants = node => [node, ...node.children.flatMap(descendants)];
  h.ui.renderGoals();
  const section = h.$('#goalList').children[0];
  assert.ok(descendants(section).some(node => node.textContent === '设置目标'));
  h.ui.openLongGoal('chat');
  h.$('#longGoalObjective').value = 'unfinished user input';
  for (let tick = 0; tick < 20; tick++) {
    h.ui.state().sessions.recent[0].age_seconds = tick * 2;
    h.ui.state().sessions.recent[0].recency_seconds = tick * 2;
    h.ui.setState(JSON.parse(JSON.stringify(h.ui.state())));
    h.ui.renderGoals();
  }
  assert.equal(h.$('#goalList').children[0], section);
  assert.equal(h.$('#longGoalObjective').value, 'unfinished user input');
  h.advance(60000); h.ui.renderGoals();
  assert.notEqual(h.$('#goalList').children[0], section);
  assert.ok(descendants(h.$('#goalList')).some(node => node.textContent === '设置目标'));
  assert.equal(h.$('#longGoalObjective').value, 'unfinished user input');
});

test('a checked row which began running is removed from the next submission', () => {
  const h = harness({ sessions: { total: 1, recent: [thread('chat')] } });
  const descendants = node => [node, ...node.children.flatMap(descendants)];
  h.ui.renderGoals();
  const section = h.$('#goalList').children[0];
  h.ui.select(['chat']); h.ui.renderGoals();
  assert.notEqual(h.$('#goalList').children[0], section);
  assert.equal(descendants(h.$('#goalList')).find(node => node.className === 'goal-check').checked, true);
  h.ui.setState({ ...h.ui.state(), execution: { chat: { state: 'running' } } });
  h.ui.renderGoals();
  assert.match(h.$('#goalList').textContent, /会话运行中/);
  const box = descendants(h.$('#goalList')).find(node => node.className === 'goal-check');
  assert.equal(box.checked, false);
  assert.equal(box.disabled, true);
  assert.equal(h.$('#goalResumeBtn').disabled, true);
});

test('session search and show-more actions still rebuild a previously unchanged list', () => {
  const h = harness({ sessions: { total: 8, recent: Array.from({ length: 8 }, (_, i) => thread('chat-' + i)) } });
  h.ui.renderGoals();
  const section = h.$('#goalList').children[0];
  const more = section.children.find(node => node.className.includes('session-more'));
  more.listeners.click();
  assert.notEqual(h.$('#goalList').children[0], section);
  assert.match(h.$('#goalList').textContent, /chat-7/);
  h.ui.query('chat-7'); h.ui.renderGoals();
  assert.match(h.$('#goalList').textContent, /搜索结果.*chat-7/);
  assert.doesNotMatch(h.$('#goalList').textContent, /chat-0/);
});

test('suspending active goal polling releases its timer and foreground reads can resume immediately', async () => {
  const h = harness();
  h.respond(() => ({ enabled: true, session_api_version: 6, execution_watch: { active: 1 } }));
  await h.ui.refreshGoals();
  assert.equal(h.timers.filter(Boolean).length, 1);
  h.ui.stopGoalPoll();
  assert.equal(h.timers.filter(Boolean).length, 0);
  await h.ui.refreshGoals({ force: false });
  assert.equal(h.calls.length, 2);
  assert.equal(h.timers.filter(Boolean).length, 1);
});

test('unchanged continuation queue retains its expanded records and updates changed controls', () => {
  const row = { thread_id: 'chat', title: 'target', group: 'recent', state: 'paused', label: '已暂停', can_resume: true, attempts: [] };
  const h = harness({ resumeQueue: { items: [row], counts: { recent: 1 } } });
  const descendants = node => [node, ...node.children.flatMap(descendants)];
  h.ui.renderResumeQueue();
  const original = h.$('#resumeQueueList').children[0];
  const detail = descendants(original).find(node => node.className === 'resume-queue-detail');
  descendants(original).find(node => node.textContent === '详情').listeners.click();
  h.ui.renderResumeQueue();
  assert.equal(h.$('#resumeQueueList').children[0], original);
  assert.equal(detail.hidden, false);
  h.ui.setState({ ...h.ui.state(), running: true }); h.ui.renderResumeQueue();
  const updated = h.$('#resumeQueueList').children[0];
  assert.notEqual(updated, original);
  assert.equal(descendants(updated).find(node => node.className === 'resume-queue-detail').hidden, false);
  assert.equal(descendants(updated).find(node => node.tagName === 'button' && node.textContent === '继续').disabled, true);
});

test('goal responses completed after hiding skip rendering until the foreground read', async () => {
  const h = harness();
  let finish;
  h.respond(() => new Promise(resolve => { finish = resolve; }));
  const pending = h.ui.refreshGoals();
  h.hidden(true);
  finish({ enabled: true, session_api_version: 6, sessions: { total: 1, recent: [thread('chat')] }, execution_watch: { active: 1 } });
  await pending;
  assert.equal(h.$('#goalList').children.length, 0);
  assert.equal(h.timers.length, 0);
});

test('goal age fields do not invalidate session cards while objective and status changes do', () => {
  const goal = { thread_id: 'chat', status: 'active', objective: 'original objective', age_seconds: 10 };
  const h = harness({ goals: [goal], sessions: { total: 1, recent: [thread('chat')] } });
  h.ui.renderGoals();
  const section = h.$('#goalList').children[0];
  goal.age_seconds = 25;
  h.ui.state().sessions.recent[0].age_seconds = 25;
  h.ui.state().sessions.recent[0].recency_seconds = 25;
  h.ui.renderGoals();
  assert.equal(h.$('#goalList').children[0], section);
  goal.status = 'paused'; goal.objective = 'changed objective';
  h.ui.renderGoals();
  assert.notEqual(h.$('#goalList').children[0], section);
});
