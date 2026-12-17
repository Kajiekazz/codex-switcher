"""Render documentation images from the current UI and synthetic data.

Run from the repository: python packaging/capture_docs.py
Requires Playwright and an installed browser (the existing login component or
Chrome). All requests are intercepted; no local service or real account is used.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import sys
from urllib.parse import urlparse

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from playwright.sync_api import expect, sync_playwright
from codex_switcher import __version__
from codex_switcher.components import browser_launch_options

# A fixed clock keeps dates, relative ages and chart labels reproducible.
NOW = datetime(2026, 12, 16, 8, tzinfo=timezone.utc)
EPOCH = int(NOW.timestamp())


def ago(minutes=0):
    return (NOW - timedelta(minutes=minutes)).isoformat()


def fixtures():
    profiles = []
    for key, email, name, workspace, plan, current, priority in (
        ('personal', 'lin@example.com', '林晨', '个人空间', 'plus', True, 100),
        ('team', 'lin@example.com', '林晨', '产品设计团队', 'team', False, 90),
        ('pro', 'zhou@example.com', '周文', '个人空间', 'pro', False, 80),
        ('dev', 'qi@example.com', '齐一', '个人空间', 'plus', False, 70),
        ('docs', 'jiang@example.com', '江月', '个人空间', 'plus', False, 60),
        ('free', 'chen@example.com', '陈果', '个人空间', 'free', False, 50),
    ):
        profiles.append(dict(profile_id='profile_demo_' + key, email=email, email_masked=email,
            name=name, workspace_id='workspace_demo_' + key, account_id='workspace_demo_' + key,
            user_id='user_demo_' + email.split('@')[0], workspace_name=workspace,
            identity_type='team' if plan == 'team' else 'personal', plan=plan,
            is_current=current, expired=False, saved_at=ago(40), expires_at=EPOCH + 7 * 86400,
            priority=priority, disabled=False, in_pool=True))
    accounts = [dict(email=email, email_masked=email, name=name, status=status, priority=priority,
                     has_password=True, has_totp=totp, totp_format='base32' if totp else None,
                     has_auth_snapshot=True, disabled=False,
                     profiles=[p for p in profiles if p['email'] == email])
                for email, name, status, priority, totp in (
                    ('lin@example.com', '林晨', 'active', 100, True),
                    ('zhou@example.com', '周文', 'ready', 80, False),
                    ('qi@example.com', '齐一', 'ready', 70, True),
                    ('jiang@example.com', '江月', 'ready', 60, True),
                    ('chen@example.com', '陈果', 'ready', 50, False))]
    for account in accounts:
        account['profile_count'] = len(account['profiles'])
    auth = dict(profiles[0], logged_in=True)
    switching = dict(implemented=True, enabled=True, message='', running=False)
    auto = dict(enabled=True, running=True, last_result='quota_ok', last_check_at=ago(),
                switches_last_hour=0, max_switches_per_hour=3, predictive_enabled=False,
                interval_seconds=90, cooldown_seconds=900, failure_threshold=3,
                auto_reset=dict(enabled=False, gate='disabled', secondary_threshold=98,
                                min_wait_hours=72, max_per_week=1, used_last_7d=0),
                recent_events=[
                    dict(ts=ago(48), event='quota_recovered', email='qi@example.com'),
                    dict(ts=ago(30), event='quota_limit_detected', affected_chats=1),
                    dict(ts=ago(29), event='switched', previous_email='zhou@example.com', target_email='lin@example.com'),
                    dict(ts=ago(4), event='desktop_recovered', message='桌面端已启动'),
                ])

    def quota(profile, five, seven, credits):
        return dict(ok=True, source='live', email=profile['email'], profile_id=profile['profile_id'],
                    workspace_id=profile['workspace_id'], account_id=profile['account_id'],
                    user_id=profile['user_id'], plan=profile['plan'], allowed=max(five, seven) < 100,
                    limit_reached=max(five, seven) == 100, pending=False, stale=False, fetched_at=ago(),
                    primary_window=dict(used_percent=five, reset_at=EPOCH + 4 * 3600, window_seconds=18000),
                    secondary_window=dict(used_percent=seven, reset_at=EPOCH + 5 * 86400, window_seconds=604800),
                    reset_credits=dict(known=True, available_count=credits, applicable_available_count=0))
    quotas = {profile['profile_id']: quota(profile, five, seven, credits)
              for profile, five, seven, credits in zip(profiles, (35, 12, 100, 48, 100, 26),
                                                       (62, 24, 82, 20, 100, 0), (2, 0, 1, 3, 0, 0), strict=True)}
    quotas['profile_demo_personal']['reset_credits']['applicable_available_count'] = 1
    quotas['profile_demo_docs']['secondary_window']['reset_at'] = EPOCH + 17 * 3600
    quotas['profile_demo_free'].update(primary_window=None, secondary_window=None, allowed=None,
                                       ok=False, error='request_failed', message='连接超时', fetched_at=None)
    quotas['profile_demo_team']['primary_window']['reset_at'] = EPOCH + 1800
    quotas['profile_demo_team']['secondary_window']['reset_at'] = EPOCH + 86400 + 900
    quotas['profile_demo_pro']['primary_window']['reset_at'] = EPOCH + 7200
    quotas['profile_demo_pro']['secondary_window']['reset_at'] = EPOCH + 2 * 86400 - 3600
    threads = [dict(thread_id='10000001-1111-4111-8111-111111111111', title='完善网站并通过验收',
                    cwd='C:/Projects/demo-website', project_name='demo-website', has_goal=True,
                    goal_status='active', goal_objective='完成网站功能、修复问题并通过验收测试',
                    continuable=True, pinned=True, updated_at=ago(1),
                    execution=dict(state='running', turn_id='demo-turn-01', trigger='queue', at=ago(3))),
               dict(thread_id='10000002-1111-4111-8111-111111111111', title='补充导入流程测试',
                    cwd='C:/Projects/demo-app', project_name='demo-app', has_goal=True,
                    goal_status='paused', goal_objective='补充账号导入流程的回归测试',
                    continuable=True, updated_at=ago(2)),
               dict(thread_id='10000003-1111-4111-8111-111111111111', title='整理发布说明',
                    cwd='C:/Projects/demo-app', project_name='demo-app', has_goal=True,
                    goal_status='paused', goal_objective='整理变更并核对文档',
                    continuable=True, updated_at=ago(5))]
    receipts = {
        threads[0]['thread_id']: dict(ok=True, owned_queue=True, delivered=True, requested_at=ago(4),
            queued_at=ago(4), queued_id='demo-queue-01', execution=dict(state='running',
            turn_id='demo-turn-01', started_at=ago(3))),
        threads[1]['thread_id']: dict(ok=True, owned_queue=True, pending=True, requested_at=ago(2),
            queued_at=ago(2), queued_id='demo-queue-02', execution=dict(state='queued')),
        threads[2]['thread_id']: dict(ok=True, owned_queue=True, delivered=True, requested_at=ago(10),
            queued_at=ago(10), queued_id='demo-queue-03', execution=dict(state='completed',
            turn_id='demo-turn-03', started_at=ago(9), completed_at=ago(5))),
    }
    rows = []
    for thread, group, state, label, source, once in zip(threads,
        ('running', 'waiting', 'recent'), ('running', 'queued', 'paused'),
        ('正在续跑', '已排队', '已暂停'), ('automatic', 'manual', 'manual'), (False, True, False)):
        receipt = receipts[thread['thread_id']]
        rows.append(dict(thread_id=thread['thread_id'], title=thread['title'], cwd=thread['cwd'],
            project_name=thread['project_name'], group=group, state=state, label=label, source=source,
            display=dict(group='paused' if state == 'paused' else group,
                         label='运行中' if state == 'running' else label, reason=''),
            actions={'running': ['pause', 'stop', 'detach', 'remove'], 'queued': ['cancel', 'pause', 'detach', 'remove'],
                     'paused': ['resume', 'detach']}[state], mode='once' if once else 'continuous',
            origin='switcher', managed=True,
            continue_once=once, requested_at=receipt['requested_at'],
            started_at=receipt['execution'].get('started_at'), objective=thread['goal_objective'],
            goal_status=thread['goal_status'], can_cancel=state == 'queued', can_pause=group != 'recent',
            can_interrupt=state == 'running', paused=state == 'paused',
            can_resume=group == 'recent', can_remove=True, result=receipt, attempts=[dict(receipt,
                started_via='switch:lin@example.com' if source == 'automatic' else 'manual')]))
    ordinary = [dict(thread_id='10000004-1111-4111-8111-111111111111', title='核对首页在移动端的布局',
                     project_name='demo-website', updated_at=ago(1), continuable=True,
                     execution=dict(state='running', turn_id='demo-turn-04', at=ago(1))),
                dict(thread_id='10000005-1111-4111-8111-111111111111', title='整理设计规范',
                     project_name='demo-website', updated_at=ago(30), continuable=True, execution=dict(state='ended')),
                dict(thread_id='10000006-1111-4111-8111-111111111111', title='检查文档中的链接',
                     project_name='demo-app', updated_at=ago(53), continuable=True, execution=dict(state='ended'))]
    goals = dict(ok=True, session_api_version=6, enabled=True, running=False, job=None, history=[],
        goals=[dict(thread_id=t['thread_id'], objective=t['goal_objective'], status=t['goal_status'], armable=True)
               for t in threads],
        sessions=dict(total=6, shown=6, truncated=False, counts=dict(goals=3),
                      pinned=[threads[0]], recent=threads[1:] + ordinary, projects=[]),
        auto_resume=dict(enabled=True, thread_ids=[threads[0]['thread_id']]),
        last_resume=receipts, pending_resume={threads[1]['thread_id']: receipts[threads[1]['thread_id']]},
        execution={t['thread_id']: t['execution'] for t in [threads[0], *ordinary]},
        resume_queue=dict(items=rows, counts=dict(running=1, waiting=1, attention=0, recent=1), active=2, parallel=True,
            switch_preview={threads[0]['thread_id']: dict(eligible=True, reason='running_before_switch')},
            switch_history=[dict(thread_id=threads[0]['thread_id'], decision='dispatched', at=ago(4))]),
        queue_watch=dict(pending=1), execution_watch=dict(active=1))
    return {
        '/api/health': dict(ok=True, service='codex-switcher', session_api_version=6),
        '/api/theme': dict(ok=True, theme='dark'),
        '/api/remote/status': dict(ok=True, phase='idle'),
        '/api/updates/status': dict(ok=True, enabled=False, can_install=False, phase='latest', busy=False,
            installed=dict(version=__version__, build=148, attempt=1, commit='a' * 40, arch='x64'),
            notify=False, settings=dict(check=True, download=False, idle_install=False), history=[]),
        '/api/status': dict(ok=True, version=__version__, auth=auth, switching=switching,
                            accounts=dict(total=len(accounts), by_status=dict(active=1, ready=len(accounts) - 1)), auto_switch=auto),
        '/api/accounts': dict(ok=True, accounts=accounts, login_concurrency=2),
        '/api/quota': dict(ok=True, quota=quotas[profiles[0]['profile_id']], pending=False),
        '/api/accounts/quotas': dict(ok=True, quotas=quotas, pending=[], skipped=[]),
        '/api/snapshots': dict(ok=True, current=auth, switching=switching, snapshots=profiles),
        '/api/auto-switch/status': dict(ok=True, auto_switch=auto),
        '/api/quota/history': dict(ok=True, samples=[dict(epoch=EPOCH - (20 - i) * 300,
            primary_used=round(8 + i * 1.35, 1), secondary_used=round(51 + i * .55, 1)) for i in range(21)],
            prediction=dict(primary=dict(available=True, rate_per_hour=16),
                            soonest_window='primary', soonest_eta_seconds=4 * 3600)),
        '/api/goals': goals,
        '/api/tasks/detail': dict(ok=True, thread_id=threads[0]['thread_id'], actions=[],
            execution=threads[0]['execution'], objective=threads[0]['goal_objective'], goal_revision='demo',
            current_model='示例模型', current_effort='high',
            messages=[dict(id='msg-1', role='user', text='请核对首页和移动端的布局，完成后跑一次测试。', at=ago(7)),
                      dict(id='msg-2', role='assistant', phase='commentary', at=ago(4),
                           text='首页布局已调整，正在检查窄屏下的导航和列表。'),
                      dict(id='msg-3', role='assistant', phase='final_answer', at=ago(2),
                           text='**桌面布局已通过检查**，还有两个小屏问题需要处理。\n\n'
                                '- 长标题会挤压右侧的状态标签。\n- 返回任务列表时需要保留滚动位置。'),
                      dict(id='msg-4', role='user', text='也看一下手机横屏，保留现在的暗色风格。', at=ago(1)),
                      dict(id='msg-5', role='assistant', phase='commentary', at=ago(),
                           text='正在补充横屏测试，覆盖会话切换和草稿保留。')]),
        '/api/tasks/models': dict(ok=True, models=[
            dict(id='示例模型', label='示例模型', efforts=['low','medium','high','persistent'], default_effort='medium')]),
        '/api/login/status': dict(ok=True, login_enabled=True, sessions=[], queue=[], history=[]),
        '/api/setup/status': dict(ok=True, show_guide=False, accounts=dict(total=len(accounts), ready=len(accounts)),
                                 local_account=dict(available=False)),
        '/api/sms/status': dict(ok=True, enabled=False, activations=[], events=[]),
        '/api/desktop/status': dict(ok=True, desktop=dict(running=True, enabled=True, available=True, pids=[1234]),
                                   pending=False, fetched_at=ago()),
        '/api/settings': dict(ok=True, items=[dict(key='restart_desktop', value=True)]),
        '/api/extension/status': dict(ok=True, installed=True,
            matches=[dict(browser='Chrome', profile='Default', enabled=True, version=__version__),
                     dict(browser='Edge', profile='Profile 1', enabled=False, version=__version__)],
            extension=dict(present=True, version=__version__, path=r'C:\Projects\codex-switcher\extension')),
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, default=ROOT / 'docs')
    args = parser.parse_args()
    output = args.output.resolve()
    output.mkdir(parents=True, exist_ok=True)
    data = fixtures()
    mutations, unexpected, errors = [], [], []
    manifest = json.loads((ROOT / 'extension/manifest.json').read_text(encoding='utf-8'))

    def intercept(route):
        request = route.request
        parsed = urlparse(request.url)
        if request.method != 'GET':
            mutations.append(request.url)
            route.abort()
        elif parsed.path in data:
            route.fulfill(status=200, content_type='application/json', body=json.dumps(data[parsed.path]))
        elif parsed.path == '/api/theme/events':
            route.fulfill(status=200, content_type='text/event-stream', body='data: {"theme":"dark"}\n\n')
        elif parsed.path in ('/', '/extension/sidepanel.html', '/extension/theme-init.js', '/extension/local-service.js', '/extension/sidepanel.js'):
            file = ROOT / ('codex_switcher/dashboard.html' if parsed.path == '/' else parsed.path.lstrip('/'))
            route.fulfill(status=200, content_type='application/javascript' if parsed.path.endswith('.js') else 'text/html',
                          body=file.read_text(encoding='utf-8'))
        else:
            unexpected.append(request.url)
            route.abort()

    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True, **browser_launch_options())
        try:
            context = browser.new_context(viewport=dict(width=1366, height=820), device_scale_factor=1.25,
                locale='zh-CN', timezone_id='Asia/Shanghai', color_scheme='dark', service_workers='block')
            context.route('**/*', intercept)
            context.add_init_script('''(() => {
                const NativeDate = Date, fixed = ''' + str(EPOCH * 1000) + ''';
                window.Date = class extends NativeDate {
                    constructor(...args) { super(...(args.length ? args : [fixed])); }
                    static now() { return fixed; }
                };
                window.chrome = {
                    runtime: {getManifest: () => ({version: ''' + json.dumps(manifest['version']) + '''}),
                              sendMessage: (_message, callback) => callback && callback({ok:true})},
                    storage: {local: {get: async defaults => defaults, set: async () => {}}},
                };
            })();''')
            page = context.new_page()
            page.on('pageerror', lambda error: errors.append(str(error)))
            page.goto('http://docs-preview.test/', wait_until='domcontentloaded')
            expect(page.locator('#version')).to_have_text('v' + __version__)
            expect(page.locator('html')).to_have_attribute('data-theme', 'dark')
            expect(page.locator('#statAccounts')).to_have_text('5')
            expect(page.locator('#accountsWrap .account-row')).to_have_count(5)
            expect(page.locator('#accountsWrap .workspace-entry')).to_have_count(2)
            expect(page.locator('#accountsWrap')).to_contain_text('产品设计团队')
            expect(page.locator('#accountsWrap .metric-value')).to_have_text(
                ['65%', '38%', '88%', '76%', '0%', '18%', '52%', '80%', '0%', '0%', '—', '—'])
            expect(page.locator('#accountsWrap .metric-reset').first).to_have_text('今天 20:00 重置')
            expect(page.locator('#accountsWrap [data-recovery]')).to_have_text(['今天 18:00 恢复', '明天 09:00 恢复'])
            expect(page.locator('#accountsWrap .workspace-entry').nth(1).locator('.pool-credit button')).to_be_disabled()
            expect(page.locator('#taskPreview .task-preview')).to_have_count(3)
            expect(page.locator('#toggleAutoSwitch')).to_be_checked()
            expect(page.locator('#accounts')).to_be_visible()
            expect(page.locator('#resumeQueue')).to_be_hidden()
            page.mouse.move(5, 5)
            page.screenshot(path=str(output / 'dashboard.png'), animations='disabled')

            def visit(view, height):
                page.set_viewport_size(dict(width=1366, height=height))
                page.locator(f'.dock [href="#{view}"]').click()
                page.mouse.move(5, 5)
                expect(page.locator('#' + view)).to_be_visible()
                expect(page.locator('#accounts')).to_be_hidden()

            visit('resumeQueue', 934)
            expect(page.locator('#resumeQueueList .td-select')).to_have_count(3)
            expect(page.locator('#tdFeed')).to_contain_text('首页布局已调整')
            expect(page.locator('#resumeQueue')).to_contain_text('持续到完成')
            expect(page.locator('#tdMode')).to_have_value('steer')
            expect(page.locator('#tdEffort')).to_be_enabled()
            expect(page.locator('#tdModelHint')).to_contain_text('示例模型 · 高')
            page.screenshot(path=str(output / 'resume-queue.png'), animations='disabled')

            # Open the same page in a phone viewport. No tunnel or real pairing is needed.
            mobile = context.new_page()
            mobile.on('pageerror', lambda error: errors.append(str(error)))
            mobile.set_viewport_size(dict(width=412, height=915))
            mobile.goto('http://docs-preview.test/#accounts', wait_until='domcontentloaded')
            expect(mobile.locator('#accountsWrap .account-row')).to_have_count(5)
            expect(mobile.locator('#taskPreview .task-preview')).to_have_count(3)
            mobile.screenshot(path=str(output / 'mobile-accounts.png'), animations='disabled')
            mobile.locator('.dock [href="#resumeQueue"]').click()
            expect(mobile.locator('#tdPane')).to_be_hidden()
            mobile.locator('#resumeQueueList .td-select').first.click()
            expect(mobile.locator('#tdFeed')).to_contain_text('首页布局已调整')
            expect(mobile.locator('#tdEffort')).to_be_enabled()
            expect(mobile.locator('#tdModelHint')).to_contain_text('示例模型 · 高')
            mobile.mouse.move(5, 5)
            mobile.screenshot(path=str(output / 'mobile-conversation.png'), animations='disabled')
            mobile.close()

            visit('overview', 860)
            page.locator('#trendChart path.line-5h').wait_for(state='attached')
            expect(page.locator('#statAvailable')).to_have_text('2 个')
            expect(page.locator('#statRecovery')).to_have_text('今天 18:00')
            expect(page.locator('#workspaceHealth .health')).to_have_count(6)
            expect(page.locator('#recentActivity .feed')).to_have_count(4)
            page.screenshot(path=str(output / 'overview.png'), animations='disabled')

            # Availability includes the current profile, switchable excludes it.
            page.locator('[data-highlight="switchable"]').click()
            expect(page.locator('#accountsWrap [data-profile-ref]')).to_have_count(2)
            expect(page.locator('#accountsWrap .profile-flag.current')).to_have_count(0)
            page.locator('#poolFilters button').filter(has_text='有额度').click()
            expect(page.locator('#accountsWrap [data-profile-ref]')).to_have_count(3)
            page.locator('#poolFilters button').filter(has_text='全部').click()
            visit('overview', 860)
            # Navigation must expand the selected row even if cached data has not changed.
            page.locator('#workspaceHealth .health').nth(1).click()
            team = page.locator('[data-profile-ref="profile_demo_team"]')
            expect(team.locator('.pool-more')).to_be_visible()
            team.locator('.row-actions > .target').first.click()
            expect(page.locator('#switchRestart')).to_be_enabled()
            expect(page.locator('#switchImpact')).to_contain_text('会尝试恢复')
            page.locator('#switchConfirm').check()
            expect(page.locator('#switchBtn')).to_be_enabled()
            page.locator('#switchRestart').click()
            expect(page.locator('#switchConfirm')).not_to_be_checked()
            expect(page.locator('#switchBtn')).to_be_disabled()
            page.keyboard.press('Escape')
            page.locator('#taskPreview .task-preview').first.click()
            expect(page.locator('#tdControls [data-action="pause"]')).to_have_text('本轮后暂停')
            page.locator('#tdControls summary').click()
            expect(page.locator('#tdControls [data-action="stop"]')).to_be_visible()
            page.keyboard.press('Escape')

            visit('extension', 660)
            page.locator('#extBrowser').select_option('Chrome')
            expect(page.locator('#extState')).to_have_text('已启用')
            page.screenshot(path=str(output / 'extension-setup.png'), animations='disabled')
            page.locator('#extBrowser').select_option('Edge')
            expect(page.locator('#extState')).to_have_text('已停用')
            expect(page.locator('#extPageUrl')).to_have_value('edge://extensions')
            for width in (320, 390, 780, 781, 1016):
                page.set_viewport_size(dict(width=width, height=844))
                for view in ('extension', 'accounts', 'resumeQueue', 'overview', 'history'):
                    page.locator(f'.dock [href="#{view}"]').click()
                    expect(page.locator('#' + view)).to_be_visible()
                    assert page.locator('#app').evaluate('e => e.scrollWidth <= e.clientWidth'), (width, view)
            page.close()

            panel = context.new_page()
            panel.set_viewport_size(dict(width=420, height=600))
            panel.on('pageerror', lambda error: errors.append(str(error)))
            panel.goto('http://docs-preview.test/extension/sidepanel.html', wait_until='domcontentloaded')
            expect(panel.locator('#ver')).to_have_text('v' + manifest['version'])
            expect(panel.locator('#account')).to_contain_text('林晨')
            expect(panel.locator('#quotaHint')).to_contain_text('重置券 2 张')
            expect(panel.locator('#dot')).to_have_class('dot online')
            # Opening a local disclosure is read-only and shows workspace targets.
            panel.locator('#switchToggle').click()
            expect(panel.locator('#switchBox')).to_be_visible()
            expect(panel.locator('#switchTarget')).to_contain_text('产品设计团队')
            expect(panel.locator('#switchBadge')).to_have_text('其他授权 5 个')
            expect(panel.locator('#primaryName')).to_have_text('5 小时')
            expect(panel.locator('#secondaryName')).to_have_text('7 天')
            expect(panel.locator('#quotaHint')).to_contain_text('当前适用 1 张')
            panel.screenshot(path=str(output / 'sidepanel.png'), animations='disabled')
            context.close()
        finally:
            browser.close()
    assert not mutations, mutations
    assert not unexpected, unexpected
    assert not errors, errors
    print(json.dumps(dict(version=__version__, example_data_only=True, mutations=mutations,
        unexpected_requests=unexpected, browser_errors=errors,
        images=[str(output / name) for name in ('dashboard.png', 'overview.png', 'resume-queue.png',
            'mobile-accounts.png', 'mobile-conversation.png', 'extension-setup.png', 'sidepanel.png')]),
        ensure_ascii=False))


if __name__ == '__main__':
    main()
