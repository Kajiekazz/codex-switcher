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
  set textContent(value) { this._text = value == null ? '' : String(value); this.children = []; }
  get textContent() { return this._text + this.children.map(c => c.textContent).join(''); }
  appendChild(child) { this.children.push(child); return child; }
  append(...kids) { kids.forEach(k => this.appendChild(k)); }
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
        if (sel === '[data-mode]' && c.dataset.mode) out.push(c);
        else if (sel === '#tdModeSeg [data-mode]' && node.id === 'tdModeSeg' && c.dataset.mode) out.push(c);
        else if (sel === '#tdTabs [data-tab]' && node.id === 'tdTabs' && c.dataset.tab) out.push(c);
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
  const $ = sel => {
    if (!elements.has(sel)) {
      const node = new NodeEl();
      node.id = sel.startsWith('#') ? sel.slice(1) : '';
      elements.set(sel, node);
    }
    return elements.get(sel);
  };

  // Pre-seed segmented buttons & mode options inside #tdModeSeg and #tdMode.
  const seg = $('#tdModeSeg');
  seg.id = 'tdModeSeg';
  const btnSteer = new NodeEl('button', '插入本轮', 'td-seg-btn');
  btnSteer.dataset.mode = 'steer';
  const btnQueue = new NodeEl('button', '加入队列', 'td-seg-btn');
  btnQueue.dataset.mode = 'queue';
  seg.append(btnSteer, btnQueue);

  const modeSel = $('#tdMode');
  const optSteer = new NodeEl('option', '插入本轮');
  optSteer.value = 'steer';
  const optQueue = new NodeEl('option', '加入队列');
  optQueue.value = 'queue';
  modeSel.add(optSteer);
  modeSel.add(optQueue);
  modeSel.value = 'queue';

  const context = vm.createContext({
    Date,
    Math,
    activePage: 'resumeQueue',
    Option: function (label, value) { const o = new NodeEl('option', label); o.value = value ?? label; return o; },
    crypto: { randomUUID: () => 'req-uuid-1234567890' },
    $,
    document: {
      hidden: false,
      createElement: tag => new NodeEl(tag),
      addEventListener() {},
      querySelectorAll: sel => {
        if (sel === '#tdModeSeg [data-mode]') return [btnSteer, btnQueue];
        return [];
      },
    },
    el: (tag, text, cls) => new NodeEl(tag, text, cls),
    pill: (text, tone) => new NodeEl('span', text, tone),
    empty: (title, detail) => new NodeEl('div', title + detail),
    initials: () => 'T',
    formatAge: () => '刚刚',
    formatDuration: n => String(n),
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
      setGoalState(v) { goalState = v; syncAutoResume(); },
    };`,
    context,
  );
  context.testApi.initTaskDesk();
  return { api: context.testApi, $, calls, confirms, btnSteer, btnQueue };
}

test('running chat with queued items displays dual running + queue badges and prefixed switch reason', () => {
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
  assert.match(h.$('#tdHeader').textContent, /切号策略：队列已有待发/);
});

test('queue tray renders items with source badges, collapse/expand at 4+, bulk clear, and segmented composer', async () => {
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

  // Segmented mode toggle updates #tdSend label; mid-draft turn end reveals #tdReviewBanner.
  h.btnSteer.listeners.click();
  assert.equal(h.$('#tdSend').textContent, '插入本轮');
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
  assert.equal(h.$('#tdSend').textContent, '加入队列');
  assert.equal(h.$('#tdSend').disabled, false);
});
