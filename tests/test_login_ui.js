const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const html = fs.readFileSync(path.join(__dirname, '../codex_switcher/dashboard.html'), 'utf8');
const identityScript = html.slice(html.indexOf('  function profileIdentityType('), html.indexOf('  function workspaceLabel('));
const accountScript = html.slice(html.indexOf('  function openAccountModal('), html.indexOf('  function closeAccountModal('));
const loginScript = html.slice(html.indexOf('  let loginModalEmail'), html.indexOf('  function renderQuota('));
const importScript = html.slice(html.indexOf('  async function importAccounts('), html.indexOf('  function syncThemeButton('));
class Element {
  constructor() {
    this._text = ''; this.style = {}; this.children = []; this.listeners = {}; this.value = '';
    const classes = new Set();
    this.classList = { add: x => classes.add(x), remove: x => classes.delete(x), contains: x => classes.has(x) };
  }
  set textContent(value) { this._text = value; this.children = []; }
  get textContent() { return this._text + this.children.map(child => child.textContent).join(''); }
  appendChild(child) { this.children.push(child); return child; }
  setAttribute() {}
  removeAttribute(name) { delete this[name]; }
  addEventListener(name, callback) { this.listeners[name] = callback; }
}
function harness(sessions, lastAccounts = []) {
  const nodes = new Map(), calls = [];
  const $ = id => { if (!nodes.has(id)) nodes.set(id, new Element()); return nodes.get(id); };
  const context = vm.createContext({
    lastAccounts, $, el: (tag, text) => { const e = new Element(); e.textContent = text; return e; },
    refresh: async () => {}, setTimeout() {},
    api: async (url, options) => {
      const body = options && JSON.parse(options.body);
      calls.push({ url, body });
      if (url === '/api/login/status') return { sessions, concurrency: 2 };
      if (url.startsWith('/api/login/session/')) return { session: sessions.find(s => url.endsWith(s.id)) };
      if (url === '/api/accounts/import') return { inserted: sessions.length, updated: 0,
        login_auto: true, login_queued: sessions.map(s => s.email),
        login_tasks: sessions.map(session => ({ email: session.email, state: 'queued', session })) };
      if (url === '/api/accounts/login') return { login: { state: 'queued', session: sessions[0] } };
      if (url === '/api/accounts/totp/setup') return { login: { state: 'queued', session: { ...sessions[0], purpose: 'totp_setup' } } };
      if (url === '/api/settings' || url === '/api/accounts/totp/import' || url === '/api/login/manual') return { ok: true };
      if (url === '/api/login/cancel') { sessions.find(s => s.id === body.session_id).status = 'cancelled'; return { cancelled: true }; }
      if (url === '/api/login/code') {
        const s = sessions.find(s => s.id === body.session_id);
        s.challenge.submitting = true;
        return { ok: true, accepted: true, session: s };
      }
      throw Error(url);
    },
  });
  vm.runInContext(identityScript + accountScript + loginScript + importScript + `\nglobalThis.ui = { openAccountModal, openLoginModal, openImportedLogins, importAccounts,
    startLoginFor, cancelLogin, refreshLoginModal, saveLoginTotp, takeOverLogin, submitLoginCode, closeLoginModal, state: () => ({ loginSessionId, loginModalEmail, loginPurpose }) };`, context);
  return { ui: context.ui, $, calls };
}
const session = (id, status = 'queued') => ({ id, email: id + '@example.com', status, phase: 'queued', message: '', source: 'import' });
const settle = () => new Promise(resolve => setImmediate(resolve));

test('system browser authorization is opt-in and scoped to one launch', async () => {
  const s = session('member');
  const h = harness([s]);
  h.ui.openLoginModal(s.email, { chooseIdentity: true, identity_type: 'personal' });
  assert.equal(h.$('#loginSystemBrowser').hidden, false);
  await h.ui.startLoginFor(s.email, true);
  const first = h.calls.find(c => c.url === '/api/accounts/login');
  assert.deepEqual(first.body, {email: s.email, identity_type: 'personal', system_browser: true});
  assert.equal(h.$('#loginSystemBrowser').hidden, true);
  h.ui.openLoginModal(s.email, { chooseIdentity: true, identity_type: 'team' });
  await h.ui.startLoginFor(s.email);
  const next = h.calls.filter(c => c.url === '/api/accounts/login').at(-1);
  assert.deepEqual(next.body, {email: s.email, identity_type: 'team'});
  assert.ok(!h.calls.some(c => c.url === '/api/settings'));
});

test('progress reflects changes on the same page and clears a closed authorization link', async () => {
  const s = { ...session('one', 'waiting_for_input'), driver: 'playwright', login_method: 'browser',
    phase: 'manual_verification', browser_step: 'password', verification_url: 'https://auth.openai.com/?state=fixture' };
  const h = harness([s]);
  h.ui.openLoginModal(s.email, {session:s});
  await h.ui.refreshLoginModal();
  assert.match(h.$('#loginModalStatus').textContent, /密码/);
  assert.equal(h.$('#loginModalUrl').textContent, '');
  s.browser_step = 'verification';
  await h.ui.refreshLoginModal();
  assert.match(h.$('#loginModalStatus').textContent, /验证码/);
  h.ui.closeLoginModal();
  assert.equal(h.$('#loginModalOpenAuth').href, undefined);
});

test('identity selection does not attach an older personal login or start before selection', async () => {
  const s = session('one', 'success');
  const h = harness([s]);
  h.ui.openLoginModal(s.email, { chooseIdentity: true, identity_type: 'team' });
  await settle();
  await h.ui.refreshLoginModal();
  assert.equal(h.ui.state().loginSessionId, null);
  assert.equal(h.calls.some(call => call.url === '/api/accounts/login'), false);
  assert.equal(h.$('#loginIdentity').value, 'team');
  await h.ui.startLoginFor(s.email);
  assert.equal(h.calls.find(call => call.url === '/api/accounts/login').body.identity_type, 'team');
});

test('reauthorization keeps the exact Team profile while a new workspace has no target id', async () => {
  const s = session('one');
  const h = harness([s]);
  h.ui.openLoginModal(s.email, { chooseIdentity: true, profile: { profile_id: 'profile_team', plan: 'team' } });
  await h.ui.startLoginFor(s.email);
  assert.equal(h.calls.find(call => call.url === '/api/accounts/login').body.profile_id, 'profile_team');
  h.ui.openLoginModal(s.email, { chooseIdentity: true, identity_type: 'team' });
  await h.ui.startLoginFor(s.email);
  const calls = h.calls.filter(call => call.url === '/api/accounts/login');
  assert.equal(calls[1].body.profile_id, undefined);
});

test('Business reauthorization and editing use server identity with legacy plan fallback', async () => {
  for (const [profile, expected] of [
    [{ plan: 'self_serve_business_prolite' }, 'team'],
    [{ plan: 'self_serve_business_usage_based' }, 'team'],
    [{ plan: 'enterprise_cbp_usage_based' }, 'team'],
    [{ plan: 'future_workspace_plan', identity_type: 'team' }, 'team'],
    [{ plan: 'self_serve_business_prolite', identity_type: 'personal' }, 'personal'],
  ]) {
    const s = session('one');
    const h = harness([s]);
    const target = { ...profile, profile_id: 'profile_selected' };
    h.ui.openAccountModal({ email: s.email, profiles: [target] });
    assert.equal(h.$('#acctIdentity').value, expected);
    h.ui.openLoginModal(s.email, { chooseIdentity: true, profile: target });
    assert.equal(h.$('#loginIdentity').value, expected);
    await h.ui.startLoginFor(s.email);
    const request = h.calls.find(call => call.url === '/api/accounts/login').body;
    assert.equal(request.identity_type, expected);
    assert.equal(request.profile_id, target.profile_id);
  }
});

test('viewing an in-progress new workspace follows its session id despite a saved personal profile', async () => {
  const personal = { ...session('one', 'success'), profile_id: 'profile_personal' };
  const team = { ...session('two', 'waiting_for_input'), email: personal.email, identity_type: 'team', profile_id: null };
  const h = harness([personal, team]);
  h.ui.openLoginModal(personal.email, { sessionId: team.id });
  await settle();
  assert.equal(h.ui.state().loginSessionId, team.id);
  assert.equal(h.$('#loginIdentity').value, 'team');
  assert.equal(h.calls.some(call => call.url === '/api/accounts/login'), false);
});

test('single-account import opens progress and attaches to its existing job', async () => {
  const h = harness([session('one')]);
  await h.ui.importAccounts(); await settle();
  assert.equal(h.$('#loginModal').classList.contains('open'), true);
  assert.equal(h.ui.state().loginSessionId, 'one');
  assert.match(h.$('#importMsg').textContent, /账号已保存/);
  assert.equal(h.calls.filter(call => call.body).length, 1);
});

test('two waiting imports retain their own email and verification steps across refresh', async () => {
  const a = { ...session('first', 'waiting_for_input'), needs_input: true, phase: 'manual_verification',
    browser_step: 'email', message: '请在浏览器确认登录邮箱。' };
  const b = { ...session('second', 'waiting_for_input'), needs_input: true, phase: 'manual_verification',
    browser_step: 'email_verification' };
  const unrelated = { ...session('other', 'success'), email: a.email };
  const h = harness([unrelated, b, a]);
  h.ui.openImportedLogins([a, b].map(s => ({ email: s.email, session: s })));
  await settle();
  const list = h.$('#loginBatchList');
  assert.match(list.children[0].textContent, /待输入或确认邮箱/);
  assert.match(list.children[1].textContent, /待邮箱验证/);
  assert.match(h.$('#loginModalTitle').textContent, /0\/2 已完成.*2 待操作/);
  assert.match(h.$('#loginModalMsg').textContent, /邮箱输入页/);
  assert.doesNotMatch(h.$('#loginModalMsg').textContent, /使用密码登录/);
  list.children[1].listeners.click();
  await settle();
  assert.match(h.$('#loginModalMsg').textContent, /使用密码登录/);
  assert.equal(h.ui.state().loginSessionId, b.id);
  assert.equal(h.calls.some(call => call.body), false);
  h.ui.closeLoginModal();
  assert.equal(list.children.length, 0);
});

test('a saved password highlights the manual choice even with an email code in progress', async () => {
  const first = { ...session('first', 'waiting_for_input'), driver: 'playwright', needs_input: true,
    challenge: { kind: 'email', length: 6, id: 'a' } };
  const second = { ...first, id: 'second', email: 'second@example.com', challenge: { ...first.challenge, id: 'b' } };
  const h = harness([first, second], [{ email: first.email.toUpperCase(), has_password: true },
    { email: second.email, has_password: false }]);
  h.ui.openImportedLogins([first, second].map(s => ({ email: s.email, session: s })));
  await settle();
  assert.match(h.$('#loginModalMsg').textContent, /优先.*使用密码登录/);
  h.$('#loginVerificationCode').value = 'fixture';
  await h.ui.refreshLoginModal();
  assert.match(h.$('#loginModalManual').textContent, /选择密码登录/);
  assert.equal(h.$('#loginModalManual').className, 'btn primary');
  assert.equal(h.$('#loginVerificationCode').value, 'fixture');
  assert.equal(h.$('#loginVerificationSubmit').disabled, false);
  h.$('#loginBatchList').children[1].listeners.click();
  await settle();
  assert.doesNotMatch(h.$('#loginModalMsg').textContent, /优先/);
  assert.equal(h.$('#loginModalManual').className, 'btn ghost');
  assert.equal(h.$('#loginVerificationCode').value, '');
  first.challenge = { kind: 'totp', length: 6, id: 'c' };
  h.ui.openLoginModal(first.email, { session: first });
  await settle();
  assert.doesNotMatch(h.$('#loginModalMsg').textContent, /使用密码登录/);
  assert.equal(h.$('#loginVerificationSubmit').className, 'btn primary');
  assert.equal(h.calls.some(c => c.body), false);
});

test('legacy waiting sessions keep a precise manual label but never override the active step', async () => {
  const a = { ...session('first', 'waiting_for_input'), phase: 'manual_verification',
    message: '请输入邮箱验证码。请在当前浏览器完成验证。' };
  const h = harness([a]);
  h.ui.openLoginModal(a.email, {session: a});
  await settle();
  assert.match(h.$('#loginModalMsg').textContent, /邮箱验证/);
  a.browser_step = 'email';
  await h.ui.refreshLoginModal();
  assert.match(h.$('#loginModalMsg').textContent, /邮箱输入页/);
  a.status = 'success';
  await h.ui.refreshLoginModal();
  assert.doesNotMatch(h.$('#loginModalMsg').textContent, /邮箱输入页|待验证/);
});

test('batch import shows every account and viewing a row never starts a login', async () => {
  const h = harness([session('one'), session('two')]);
  await h.ui.importAccounts(); await settle();
  assert.equal(h.$('#loginBatchList').hidden, false);
  assert.equal(h.$('#loginBatchList').children.length, 2);
  h.$('#loginBatchList').children[1].listeners.click(); await settle();
  assert.equal(h.ui.state().loginModalEmail, 'two@example.com');
  assert.equal(h.calls.filter(call => call.url === '/api/accounts/login').length, 0);
});

test('viewing a failed login only reads it; retry is a separate explicit action', async () => {
  const failed = { ...session('one', 'failed'), phase: 'generating_device_code', message: 'fixture failure' };
  const h = harness([failed]);
  h.ui.openLoginModal(failed.email); await settle();
  assert.match(h.$('#loginModalMsg').textContent, /账号已保存，本次登录失败/);
  assert.equal(h.calls.some(call => call.body), false);
  await h.ui.startLoginFor(failed.email);
  assert.equal(h.calls.filter(call => call.url === '/api/accounts/login').length, 1);
});

test('failed authorization shows the latest diagnostic as plain text without restarting login', async () => {
  const failed = { ...session('one', 'failed'), phase: 'starting_browser_auth', message: '授权服务响应超时',
    attempt_errors: [{ detail: 'older error' }, { detail: 'RPC timeout <fixture> ?<redacted>' }] };
  const h = harness([failed]);
  h.ui.openLoginModal(failed.email, { session: failed }); await settle();
  assert.match(h.$('#loginModalMsg').textContent, /错误详情：RPC timeout <fixture> \?<redacted>/);
  assert.equal(h.$('#loginModalMsg').textContent.includes('older error'), false);
  assert.equal(h.$('#loginModalMsg').children.length, 0);
  assert.equal(h.calls.some(call => call.body), false);
});

test('email verification suggests the official user choice without starting a second login', async () => {
  const s = {...session('one','waiting_for_input'), driver: 'playwright', phase: 'manual_verification',
    needs_input: true, challenge: { id: 'fixture', kind: 'email', length: 6 }};
  const h = harness([s]);
  h.ui.openLoginModal(s.email, {session:s});
  await settle();
  assert.match(h.$('#loginModalStatus').textContent, /邮箱验证/);
  assert.match(h.$('#loginModalMsg').textContent, /使用密码登录/);
  h.$('#loginVerificationCode').value = 'temporary';
  s.browser_step = 'password';
  s.challenge = null;
  await h.ui.refreshLoginModal();
  assert.equal(h.$('#loginVerificationCode').value, '');
  assert.doesNotMatch(h.$('#loginModalMsg').textContent, /使用密码登录/);
  assert.equal(h.calls.some(call => call.body), false);
});

test('earlier SMS timeout and final device connection error stay visible together after a reload', async () => {
  const s = {...session('one','failed'), phase:'manual_verification', error:'device_network_error',
    message:'设备授权请求发送失败', attempt_errors:[{phase:'waiting_for_sms', error:'sms_timeout'}]};
  const h = harness([s]);
  h.ui.openLoginModal(s.email, {session:s});
  await settle();
  assert.match(h.$('#loginModalStatus').textContent, /设备授权网络异常/);
  const message = h.$('#loginModalMsg').textContent;
  assert.match(message, /短信超时/);
  assert.match(message, /订单状态/);
  assert.doesNotMatch(message, /请在浏览器继续/);
  assert.equal(h.$('#loginSystemBrowser').hidden,false);
  assert.equal(h.calls.some(call => call.body), false);
});

test('the displayed phase leaves SMS immediately and hides handoff during callback', async () => {
  const s = {...session('one','waiting_for_browser'), driver:'playwright', phase:'waiting_for_sms'};
  const h = harness([s]);
  h.ui.openLoginModal(s.email,{session:s});
  await settle();
  assert.match(h.$('#loginModalStatus').textContent,/等待短信验证/);
  for (const [phase,label] of [['checking_sms',/正在核对短信/], ['awaiting_auth_page',/等待授权页响应/],
    ['waiting_for_callback',/等待 Codex 授权结果/], ['saving_credentials',/校验并保存/]]) {
    s.phase = phase;
    await h.ui.refreshLoginModal();
    assert.match(h.$('#loginModalStatus').textContent,label);
    assert.doesNotMatch(h.$('#loginModalStatus').textContent,/等待短信验证|登录成功/);
  }
  assert.equal(h.$('#loginModalManual').style.display,'none');
  assert.equal(h.calls.some(call => call.body), false);
});

test('an email page without an inline challenge still explains the manual password option', async () => {
  const s = {...session('one','waiting_for_input'),phase:'manual_verification',browser_step:'email_verification'};
  const h = harness([s]);
  h.ui.openLoginModal(s.email,{session:s});
  await settle();
  assert.match(h.$('#loginModalMsg').textContent,/使用密码登录/);
  assert.equal(h.$('#loginVerification').hidden,true);
  assert.equal(h.calls.some(c => c.body),false);
});

test('a queued import can be cancelled using its stable task id', async () => {
  const h = harness([session('one')]);
  h.ui.openImportedLogins([{ email: 'one@example.com', session: session('one') }]); await settle();
  assert.equal(h.$('#loginModalCancel').style.display, '');
  await h.ui.cancelLogin();
  assert.deepEqual(h.calls.find(call => call.url === '/api/login/cancel').body, { session_id: 'one' });
  assert.match(h.$('#loginModalMsg').textContent, /登录已取消/);
});

test('missing verification is an active manual wait, not a failed login', async () => {
  const s = { ...session('one', 'waiting_for_input'), phase: 'manual_verification', needs_input: true, driver: 'playwright' };
  const h = harness([s]);
  h.ui.openLoginModal(s.email, { session: s }); await settle();
  assert.match(h.$('#loginModalStatus').textContent, /等待手动验证/);
  assert.equal(h.$('#loginModalCancel').style.display, '');
  assert.equal(h.$('#loginModalRetry').style.display, 'none');
});

test('TOTP configuration does not attach an older ordinary login or start without a click', async () => {
  const h = harness([session('one', 'success')]);
  h.ui.openLoginModal('one@example.com', { purpose: 'totp_setup' }); await settle();
  assert.equal(h.ui.state().loginSessionId, null);
  assert.equal(h.$('#loginTotpFields').hidden, false);
  assert.equal(h.$('#loginModalRetry').textContent, '一键开启并保存');
  assert.equal(h.calls.some(call => call.body), false);
  await h.ui.startLoginFor('one@example.com');
  assert.deepEqual(h.calls.find(call => call.url === '/api/accounts/totp/setup').body, { email: 'one@example.com', confirm: true });
  assert.equal(h.calls.some(call => call.url === '/api/accounts/login'), false);
});

test('manual key fallback saves through the dedicated endpoint and clears the field', async () => {
  const h = harness([]);
  h.ui.openLoginModal('one@example.com', { purpose: 'totp_setup' }); await settle();
  h.$('#loginTotpSecret').value = 'JBSWY3DPEHPK3PXP';
  await h.ui.saveLoginTotp();
  assert.deepEqual(h.calls.find(call => call.url === '/api/accounts/totp/import').body,
    { confirm: true, email: 'one@example.com', totp: 'JBSWY3DPEHPK3PXP' });
  assert.equal(h.$('#loginTotpSecret').value, '');
  assert.match(h.$('#loginModalMsg').textContent, /加密保存/);
});

test('email code is submitted for the exact task and step, then remains verifying', async () => {
  const s = { ...session('one', 'waiting_for_input'), driver: 'playwright', needs_input: true,
    challenge: { id: 'step-1', kind: 'email', length: 6, submitting: false } };
  const h = harness([s]);
  h.ui.openLoginModal(s.email, { session: s }); await settle();
  assert.equal(h.$('#loginVerification').hidden, false);
  assert.match(h.$('#loginVerificationLabel').textContent, /邮箱验证码/);
  h.$('#loginVerificationCode').value = '123456';
  await h.ui.submitLoginCode();
  assert.deepEqual(h.calls.find(c => c.url === '/api/login/code').body,
    { confirm: true, session_id: 'one', challenge_id: 'step-1', email: s.email, code: '123456' });
  assert.equal(h.$('#loginVerificationCode').value, '');
  assert.equal(h.$('#loginVerificationSubmit').disabled, true);
  assert.match(h.$('#loginVerificationMsg').textContent, /正在验证/);
  assert.equal(h.calls.some(c => c.url === '/api/accounts/totp/import'), false);
});

test('invalid codes stay local; changing accounts clears input; closing does not cancel', async () => {
  const s = { ...session('one', 'waiting_for_input'), challenge: { id: 'auth-1', kind: 'authenticator', length: 6 } };
  const h = harness([s, session('two')]);
  h.ui.openLoginModal(s.email, { session: s }); await settle();
  h.$('#loginVerificationCode').value = '123';
  await h.ui.submitLoginCode();
  assert.equal(h.calls.some(c => c.url === '/api/login/code'), false);
  h.ui.openLoginModal('two@example.com', { session: session('two') }); await settle();
  assert.equal(h.$('#loginVerificationCode').value, '');
  assert.equal(h.$('#loginVerification').hidden, true);
  h.ui.closeLoginModal();
  assert.equal(h.calls.some(c => c.url === '/api/login/cancel'), false);
});

test('account_deactivated login failure displays banned status and pool note', async () => {
  const banned = {
    ...session('banned', 'failed'),
    phase: 'signing_in',
    error: 'account_deactivated',
    message: '该账号已被 OpenAI 封禁或停用（account_deactivated），无法继续登录。',
  };
  const h = harness([banned]);
  h.ui.openLoginModal(banned.email, { session: banned }); await settle();
  assert.match(h.$('#loginModalStatus').textContent, /账号已被封禁\/停用/);
  assert.match(h.$('#loginModalMsg').textContent, /已封禁/);
  assert.match(h.$('#loginModalMsg').textContent, /停用自动切号/);
});
