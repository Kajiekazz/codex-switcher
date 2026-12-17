const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const html = fs.readFileSync(path.join(__dirname, '../codex_switcher/dashboard.html'), 'utf8');
const deskScript = html.slice(
  html.indexOf('  let goalState = {'),
  html.indexOf('  function renderSwitchToggles('),
);
const paneScript = html.slice(
  html.indexOf('  const desk = {'),
  html.indexOf('  const pages = {'),
);

class NodeEl {
  constructor(tag = 'div', text = '', className = '') {
    this.tagName = tag;
    this._text = text || '';
    this.className = className || '';
    this.children = [];
    this.dataset = {};
    this.style = {};
    this.listeners = {};
    this.attrs = {};
    this.options = [];
    this.value = '';
    this.hidden = false;
    this.disabled = false;
    this.classList = {
      toggle: (cls, force) => {
        const set = new Set((this.className || '').split(/\s+/).filter(Boolean));
        const on = force === undefined ? !set.has(cls) : !!force;
        if (on) set.add(cls); else set.delete(cls);
        this.className = Array.from(set).join(' ');
      },
      add: (...cls) => cls.forEach(c => this.classList.toggle(c, true)),
      remove: (...cls) => cls.forEach(c => this.classList.toggle(c, false)),
    };
  }
  set textContent(value) { this._text = value == null ? '' : String(value); this.children = []; this.options = []; }
  get textContent() { return this._text + this.children.map(c => c.textContent).join(''); }
  appendChild(child) { this.children.push(typeof child === 'string' ? new NodeEl('text', child) : child); return child; }
  append(...kids) { kids.forEach(k => this.appendChild(k)); }
  replaceChildren(...kids) { this.textContent = ''; this.append(...kids); }
  add(opt) { this.options.push(opt); this.children.push(opt); }
  querySelector(sel) {
    if (sel === '[value="review"]') return this.options.find(o => o.value === 'review') || null;
    if (sel === '.task-auto') return this.children.find(c => (c.className || '').includes('task-auto')) || null;
    for (const c of this.children) {
      if (sel.startsWith('.') && (c.className || '').split(/\s+/).includes(sel.slice(1))) return c;
      const found = c.querySelector(sel);
      if (found) return found;
    }
    return null;
  }
  querySelectorAll(sel) {
    const out = [];
    const walk = node => {
      for (const c of node.children) {
        if (sel === '#tdTabs [data-tab]' && node.id === 'tdTabs' && c.dataset.tab) out.push(c);
        walk(c);
      }
    };
    walk(this);
    return out;
  }
  matches(sel) {
    const parts = sel.split(',');
    return parts.some(p => {
      const s = p.trim();
      if (s.startsWith('.')) return (this.className || '').split(/\s+/).includes(s.slice(1));
      return false;
    });
  }
  addEventListener(evt, cb) { this.listeners[evt] = cb; }
  setAttribute(name, val) { this[name] = String(val); this.attrs[name] = String(val); }
  removeAttribute(name) { delete this[name]; delete this.attrs[name]; }
  focus() {}
  remove() {}
}

function makeHarness(detailResponder) {
  const elements = new Map();
  const calls = [];
  const confirms = [];
  let identity = 'profile-a';
  const events = {};
  const $ = sel => {
    if (!elements.has(sel)) {
      const node = new NodeEl();
      node.id = sel.startsWith('#') ? sel.slice(1) : '';
      elements.set(sel, node);
    }
    return elements.get(sel);
  };

  const modeSel = $('#tdMode');
  const optSteer = new NodeEl('option', '插入本轮');
  optSteer.value = 'steer';
  const optQueue = new NodeEl('option', '下一轮');
  optQueue.value = 'queue';
  modeSel.add(optSteer);
  modeSel.add(optQueue);
  modeSel.value = 'queue';

  const context = vm.createContext({
    Date,
    Math,
    activePage: 'resumeQueue',
    currentIdentity: () => identity,
    setIdentity(value) { identity = value; },
    Option: function (label, value) { const o = new NodeEl('option', label); o.value = value ?? label; return o; },
    crypto: { randomUUID: () => 'req-uuid-1234567890' },
    $,
    document: {
      hidden: false,
      createElement: tag => new NodeEl(tag),
      addEventListener(name, fn) { events[name] = fn; },
      querySelectorAll: () => [],
    },
    el: (tag, text, cls) => new NodeEl(tag, text, cls),
    pill: (text, tone) => new NodeEl('span', text, tone),
    empty: (title, detail) => new NodeEl('div', title + detail),
    initials: () => 'T',
    formatAge: () => '刚刚',
    formatDuration: n => String(n),
    quotaMatchesCurrent: q=>q.current,
    quotaRemaining: win=>win.remaining,
    resetMillis: win=>win.at,
    resetMoment: t=>"重置时间"+t,
    localStorage: { getItem: () => null, setItem() {} },
    sessionStorage: { getItem: () => null, setItem() {} },
    window: { confirm: msg => { confirms.push(msg); return true; } },
    setTimeout: () => 1,
    clearTimeout() {},
    api: async (url, options) => {
      const body = options && options.body ? JSON.parse(options.body) : null;
      calls.push({ url, body });
      if (detailResponder && url.startsWith('/api/tasks/')) return detailResponder(url, body);
      return { ok: true, session_api_version: 6, enabled: true, goals: [], sessions: { total: 0 }, auto_resume: { enabled: false, thread_ids: [] } };
    },
  });

  vm.runInContext(
    deskScript + '\n' + paneScript + `
    globalThis.testApi = {
      desk, initTaskDesk, deskSelect, deskRender, deskRenderQueue, deskRow, deskButtons, deskStatusBadges,
      deskTab, deskLoad, deskWrite, taskGroup, taskPresentation, taskPending,
      deskQuotaTime, setQuota(value) { globalThis.lastCurrentQuota=value; },
      setHidden(value) { document.hidden = value; },
      setIdentity, deskLoadModels,
      muteRefresh() { refreshGoals = async () => true; },
      setGoalState(v) { goalState = v; syncAutoResume(); },
    };`,
    context,
  );
  context.testApi.initTaskDesk();
  return { api: context.testApi, $, calls, confirms, events };
}

test('running chat shows status and queue once, with the switch reason in records', () => {
  const h = makeHarness();
  const item = {
    thread_id: 'chat-1', title: '修复 EXE', group: 'waiting', state: 'queued', label: '已排队',
    continue_once: false, queue_count: 2, result: { pending: true },
  };
  h.api.setGoalState({
    backendCompatible: true, enabled: true,
    execution: { 'chat-1': { state: 'running', turn_id: 'turn-1' } },
    autoResume: { enabled: true, threadIds: ['chat-1'] },
    resumeQueue: {
      items: [item],
      switch_preview: { 'chat-1': { eligible: false, reason: 'already_queued' } },
      switch_history: [],
    },
  });
  const row = h.api.deskRow(item);
  assert.match(row.textContent, /运行中/);
  assert.match(row.textContent, /队列 2/);

  h.api.deskSelect(item);
  assert.match(h.$('#tdHeader').textContent, /运行中/);
  assert.match(h.$('#tdHeader').textContent, /队列 2/);
  assert.match(h.$('#tdEvents').textContent, /切号预览.*队列已有待发/);
  assert.doesNotMatch(h.$('#tdHeader').textContent, /切号策略/);
});

test('queue tray renders items with source badges, collapse/expand at 4+, bulk clear, and a single send button', async () => {
  const h = makeHarness(async (url, body) => {
    if (url.startsWith('/api/tasks/detail')) return { ok: true, thread_id: 'chat-2', execution: { state: 'running', turn_id: 'turn-2' }, queue: [], queue_total: 0, actions: [] };
    return { ok: true, state: 'cancelled' };
  });
  const item = { thread_id: 'chat-2', title: '测试队列', group: 'running', state: 'running', queue_count: 4 };
  h.api.setGoalState({
    backendCompatible: true, enabled: true,
    execution: { 'chat-2': { state: 'running', turn_id: 'turn-2' } },
    autoResume: { enabled: true, threadIds: ['chat-2'] },
    resumeQueue: { items: [item], switch_preview: {}, switch_history: [] },
  });
  h.api.deskSelect(item);

  const fourItems = [
    { position: 1, queued_id: 'q1', source: 'resume', source_label: '续跑消息', preview: '继续', text: '继续', can_withdraw: true, request_id: null },
    { position: 2, queued_id: 'q2', source: 'workspace', source_label: '我的消息', preview: '修完顺便跑测试', text: '修完顺便跑测试', can_withdraw: true, request_id: 'req-2' },
    { position: 3, queued_id: 'q3', source: 'external', source_label: 'Codex 桌面端', preview: '桌面端消息', text: '桌面端消息', can_withdraw: false, request_id: null },
    { position: 4, queued_id: 'q4', source: 'workspace', source_label: '我的消息', preview: '第四条消息', text: '第四条消息', can_withdraw: true, request_id: 'req-4' },
  ];
  h.api.deskRender({
    thread_id: 'chat-2',
    execution: { state: 'running', turn_id: 'turn-2' },
    messages: [],
    queue: fourItems,
    queue_total: 4,
    owned_queue_count: 3,
    actions: [
      { request_id: 'req-2', queued_id: 'q2', mode: 'queue', state: 'queued', can_cancel: true, at: '2026-12-16T02:18:00Z' },
      { request_id: 'req-old', queued_id: 'q-old', mode: 'steer', state: 'accepted', can_cancel: false, at: '2026-12-16T02:15:00Z' },
    ],
  });

  // 4+ items collapse to first 2 + toggle button; bulk clear shows because ownedCount >= 2.
  assert.equal(h.$('#tdQueueTray').hidden, false);
  assert.match(h.$('#tdHeader').textContent, /测试队列/);
  assert.doesNotMatch(h.$('#tdHeader').textContent, /null/);
  assert.equal(h.$('#tdQueueBadge').textContent, '4');
  assert.equal(h.$('#tdQueueClear').hidden, false);
  assert.equal(h.$('#tdQueueToggle').hidden, false);
  assert.equal(h.$('#tdQueueToggle').textContent, '展开其余 2 条');
  assert.equal(h.$('#tdQueueList').children.length, 2);
  assert.match(h.$('#tdQueueList').textContent, /续跑消息.*继续/);
  assert.match(h.$('#tdQueueList').textContent, /我的消息.*修完顺便跑测试/);

  // Historical non-live receipt moves to #tdReceiptHistory; live workspace queued row is NOT duplicated in #tdReceipts.
  assert.equal(h.$('#tdReceipts').textContent, '');
  assert.equal(h.$('#tdReceiptHistory').hidden, false);
  assert.equal(h.$('#tdReceiptHistoryTitle').textContent, '发送记录 (1)');

  // Expanding reveals all 4 items, including read-only external Codex item.
  h.$('#tdQueueToggle').listeners.click();
  assert.equal(h.$('#tdQueueList').children.length, 4);
  assert.equal(h.$('#tdQueueToggle').textContent, '收起部分');
  assert.match(h.$('#tdQueueList').textContent, /Codex 桌面端.*桌面端消息.*桌面端/);

  // Bulk clear confirms and calls /api/tasks/withdraw with all_owned=true.
  await h.$('#tdQueueClear').listeners.click();
  await new Promise(r => setImmediate(r));
  assert.equal(h.confirms.length, 1);
  assert.ok(h.calls.some(c => c.url === '/api/tasks/withdraw' && c.body.all_owned === true));

  // The delivery selector changes independently from the one send action.
  h.$('#tdMode').listeners.change({target:{value:'steer'}});
  assert.equal(h.$('#tdSend').textContent, '发送');
  h.$('#tdText').value = '临时补充';
  h.$('#tdText').listeners.input({ target: h.$('#tdText') });
  assert.equal(h.$('#tdSend').disabled, false);

  h.api.deskRender({
    thread_id: 'chat-2',
    execution: { state: 'ended', turn_id: 'turn-2' },
    messages: [],
    queue: [],
    queue_total: 0,
    actions: [],
  });
  assert.equal(h.$('#tdReviewBanner').hidden, false);
  assert.equal(h.$('#tdSend').disabled, true);
  h.$('#tdReviewQueue').listeners.click();
  assert.equal(h.$('#tdReviewBanner').hidden, true);
  assert.equal(h.$('#tdSend').textContent, '发送');
  assert.equal(h.$('#tdMode').value, 'queue');
  assert.equal(h.$('#tdMode').options[1].textContent, '直接发送');
  assert.equal(h.$('#tdSend').disabled, false);
});

function testBoard(h, rows) {
  h.api.muteRefresh();
  h.api.setGoalState({
    backendCompatible: true, enabled: true,
    execution: Object.fromEntries(rows.map(row=>[row.thread_id, row.execution || {state:'ended'}])),
    autoResume: {enabled:true, threadIds:rows.map(row=>row.thread_id)},
    resumeQueue: {items:rows, switch_preview:{}, switch_history:[]},
  });
}
const detail = (id, execution={state:'ended'}) => ({
  thread_id:id, execution, messages:[], actions:[], queue:[], queue_total:0,
});
const flush = () => new Promise(resolve => setImmediate(resolve));

test('quota ETA waits for all exhausted windows and refuses stale or mismatched data', () => {
  const h = makeHarness(), now = Date.now();
  const quota = {ok:true,current:true,primary_window:{remaining:0,at:now+3000},secondary_window:{remaining:0,at:now+6000}};
  h.api.setQuota(quota);
  assert.ok(h.api.deskQuotaTime().includes(String(now+6000)));
  for (const changes of [{current:false},{stale:true},{refresh_error:'unavailable'},
                         {primary_window:{remaining:0,at:null}},{secondary_window:{remaining:0,at:now-1000}}]) {
    h.api.setQuota({...quota, ...changes});
    assert.match(h.api.deskQuotaTime(),/待确认/);
  }
});

test('one canonical state drives the badge, filter and first button, including an old stop error', () => {
  const h = makeHarness();
  const row = {thread_id:'ended', state:'paused',group:'recent', paused:true, continue_once:false,
    pause:{goal_paused:true, error:'desktop_ipc_unavailable'},pause_reconciled:true,
    actions:['resume','remove'],display:{group:'paused',label:'已暂停',reason:''}};
  testBoard(h,[row]);
  h.api.deskSelect(row);
  assert.equal(h.api.taskGroup(row),'paused');
  assert.equal(h.api.taskPresentation(row)[0],'已暂停');
  assert.equal(h.api.deskStatusBadges(row).group,'paused');
  assert.equal(h.$('#tdControls').children[0].textContent,'继续');
  assert.match(h.$('#tdHeader').textContent,/自动恢复未生效.*暂停期间不执行/);
  assert.doesNotMatch(h.$('#tdHeader').textContent,/未完成|通信失败/);
  assert.match(h.$('#tdEvents').textContent,/桌面端通信失败.*原回合已结束/);
  assert.equal(h.$('#tdControls').querySelector('.danger').textContent,'停止并移除');
});

test('the primary action follows each actionable state', () => {
  for (const [group,state,actions,label] of [
    ['running','running',['pause','stop','remove'],'本轮后暂停'],
    ['waiting','queued',['cancel','pause','remove'],'取消排队'],
    ['waiting','waiting_quota',['retry','pause','detach','remove'],'手动重试'],
    ['waiting','capacity_retry',['cancel_retry','model','pause'],'取消重试'],
    ['recent','completed',['again','remove'],'再跑一轮'],
    ['attention','failed',['model','retry','remove'],'更换模型'],
    ['idle','observing',['resume','detach'],'继续'],
  ]) {
    const h = makeHarness(), row = {thread_id:state,group,state,actions,registration_only:state==='observing'};
    testBoard(h,[row]);
    h.api.deskSelect(row);
    assert.equal(h.$('#tdControls').children[0].textContent,label);
  }
});

test('a pending write never blocks switching chats or consumes another draft', async () => {
  let finish;
  const h = makeHarness((url,body)=>{
    if (url==='/api/tasks/message') return new Promise(resolve=>{finish=resolve;});
    return detail(url.split('=').at(-1));
  });
  const rows = ['one','two'].map(thread_id=>({thread_id, state:'paused',paused:true,actions:['resume','remove']}));
  testBoard(h,rows);
  h.api.deskSelect(rows[0]);
  await flush();
  const type = text => {
    h.$('#tdText').value=text;
    h.$('#tdText').listeners.input({target:h.$('#tdText')});
  };
  type('first');
  const submit = h.$('#tdSend').listeners.click();
  assert.equal(h.$('#tdSend').disabled,true);
  assert.equal(h.$('#tdControls').children[0].disabled,true);
  h.api.deskSelect(rows[1]);
  await flush();
  type('second');
  assert.equal(h.$('#tdSend').disabled,false);
  assert.equal(h.$('#tdControls').children[0].disabled,false);
  h.api.deskTab('goal');
  finish({state:'queued'});
  await submit;
  assert.equal(h.api.desk.id, 'two');
  assert.equal(h.$('#tdText').value,'second');
  assert.equal(h.api.desk.drafts.get('one').text,'');
  h.api.deskSelect(rows[0]);
  await flush();
  h.api.deskSelect(rows[1]);
  await flush();
  assert.equal(h.api.desk.tab,'goal');
  assert.equal(h.$('#tdText').value,'second');
});

test('queue drafts are preserved on turn replacement, including a change at submission', async () => {
  let turn='a';
  const h = makeHarness(url=>{
    if (url === '/api/tasks/message') {
      throw Object.assign(new Error('变更'), {data:{error:'turn_changed'}});
    }
    return detail('same',{state:'running',turn_id:turn});
  });
  const row = {thread_id:'same',state:'running',execution:{state:'running',turn_id:'a'},actions:['pause','stop']};
  testBoard(h,[row]);
  h.api.deskSelect(row);
  await flush();
  h.$('#tdMode').listeners.change({target:{value:'queue'}});
  h.$('#tdText').value = 'next';
  h.$('#tdText').listeners.input({target:h.$('#tdText')});
  turn='b';
  await h.api.deskLoad(true);
  assert.equal(h.$('#tdSend').disabled,true);
  assert.equal(h.$('#tdReviewBanner').hidden,false);
  h.$('#tdReviewQueue').listeners.click();
  await h.$('#tdSend').listeners.click();
  await flush();
  const requests=h.calls.filter(c=>c.url==='/api/tasks/message');
  assert.equal(requests.length,1);
  assert.equal(requests[0].body.observed_turn,'b');
  assert.equal(h.$('#tdSend').disabled,true);
  assert.equal(h.$('#tdText').value,'next');
});

test('only the selected chat polls and a response from before hiding cannot overwrite it',async()=>{
  let finish;
  const h=makeHarness(url=>{
    if (url.includes('thread_id=first')) return new Promise(resolve=>{finish=resolve;});
    return detail('second');
  });
  const rows=['first','second'].map(thread_id=>({thread_id,state:'paused',actions:['resume']}));
  testBoard(h,rows);
  h.api.deskSelect(rows[0]);
  h.api.setHidden(true);
  h.events.visibilitychange();
  h.api.deskSelect(rows[1]);
  await h.api.deskLoad(true);
  assert.equal(h.calls.length,1);
  h.api.setHidden(false);
  await h.events.visibilitychange();
  finish(detail('first'));
  await flush();
  assert.equal(h.api.desk.data.thread_id,'second');
  assert.deepEqual(h.calls.filter(c=>c.url.includes('/detail')).map(c=>c.url),
    ['/api/tasks/detail?thread_id=first','/api/tasks/detail?thread_id=second']);
});

test('model-specific effort submits independent changes and preserves a draft',async()=>{
  let level = 'medium', pending = null;
  const h=makeHarness((url,body)=>{
    if (url.startsWith('/api/tasks/models')) return {models:[
      {id:'alpha',label:'Alpha',efforts:['medium','persistent','future-2'],default_effort:'medium'},
      {id:'beta',label:'Beta',efforts:['low']}]};
    if (url==='/api/tasks/model') {
      if (body.cancel_pending_effort) { pending=null; return {ok:true,state:'cancelled'}; }
      pending=body.effort;
      return {ok:true,state:'deferred',pending_effort:pending};
    }
    const id=url.split('=').at(-1);
    return {...detail(id),current_model:id==='one'?'alpha':'beta',current_effort:level,
      pending_effort:pending,pending_effort_model:pending?'alpha':null};
  });
  const rows=['one','two'].map(thread_id=>({thread_id,state:'paused',actions:['resume']}));
  testBoard(h,rows);
  h.api.deskSelect(rows[0]);
  await flush();
  const effort=h.$('#tdEffort');
  assert.equal(effort.disabled,false);
  assert.deepEqual(effort.options.map(o=>o.value),['','medium','persistent','future-2']);
  assert.match(h.$('#tdModelHint').textContent,/alpha · 中/);
  h.$('#tdText').value='草稿';
  h.$('#tdText').listeners.input({target:h.$('#tdText')});
  effort.listeners.change({target:{value:'persistent'}});
  await flush();
  const writes=()=>h.calls.filter(r=>r.body);
  assert.deepEqual(writes()[0].body,{confirm:true,thread_id:'one',effort:'persistent',expected_model:'alpha'});
  assert.match(h.$('#tdModelHint').textContent,/待应用 持久/);
  assert.equal(effort.value,'persistent');
  assert.ok(effort.options.some(o=>o.value==='@cancel'));
  effort.listeners.change({target:{value:'@cancel'}});
  await flush();
  assert.deepEqual(writes()[1].body,{confirm:true,thread_id:'one',cancel_pending_effort:'persistent',expected_model:'alpha'});
  assert.equal(effort.value,'');
  assert.equal(h.$('#tdText').value,'草稿');
  h.api.deskSelect(rows[1]);
  await flush();
  assert.deepEqual(effort.options.map(o=>o.value),['','low']);
  assert.equal(h.calls.filter(c=>c.url.startsWith('/api/tasks/models')).length,1);
  assert.equal(writes().length,2);
});

test('a late catalog from the previous account cannot replace current efforts',async()=>{
  let finish;
  const h=makeHarness(url=>{
    if (url==='/api/tasks/models') return new Promise(resolve=>{finish=resolve;});
    if (url.includes('/api/tasks/models?force=1')) return {models:[{id:'alpha',label:'Updated',efforts:['high']}]};
    return {...detail('one'),current_model:'alpha'};
  });
  const row={thread_id:'one',state:'paused',actions:['resume']};
  testBoard(h,[row]);
  h.api.deskSelect(row);
  await flush();
  assert.equal(h.$('#tdEffort').disabled,true);
  h.api.setIdentity('profile-b');
  finish({models:[{id:'alpha',label:'Old',efforts:['low']}]});
  await flush();
  assert.deepEqual(h.$('#tdEffort').options.map(o=>o.value),['','high']);
  await h.api.deskLoadModels();
  assert.equal(h.calls.filter(c=>c.url.startsWith('/api/tasks/models')).length,2);
  h.api.setHidden(true);
  await h.api.deskLoadModels(true);
  assert.equal(h.calls.filter(c=>c.url.startsWith('/api/tasks/models')).length,2);
});
