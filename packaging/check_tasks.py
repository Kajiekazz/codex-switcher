"""Exercise the shared task board in a disposable browser with synthetic transport.

No service, Codex, tunnel, user profile or real account is involved. Requests
(including writes) are fulfilled by Playwright and never leave the browser.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from playwright.sync_api import expect, sync_playwright

from capture_docs import ROOT, ago, fixtures
from codex_switcher.components import browser_launch_options
from codex_switcher.resume_queue import build_queue


def scenario():
    api = fixtures()
    goals = api['/api/goals']
    first = goals['sessions']['pinned'][0]
    second = goals['sessions']['recent'][1]
    first.update(title='修复 EXE 解包输出 (2)', preview='正在核对窗口布局和键盘操作')
    second.update(title='精简并改写 README', preview='远程访问已支持持久化。')
    a, b = first['thread_id'], second['thread_id']
    stopped = '2026-12-16T13:26:12+08:00'
    ended = '2026-12-16T13:26:54+08:00'
    execution = {a: first['execution'], b: dict(state='ended', turn_id='original', at=ended, usage_limited=True)}
    pauses = {b: dict(at=stopped, goal_paused=True, after_turn=True, managed=True,
                      turn_id='original', error='desktop_ipc_unavailable')}
    receipts = {a: goals['last_resume'][a], b: dict(ok=True, delivered=True, execution=dict(
        state='failed', turn_id='original', completed_at=ended, error_code='usage_limit_exceeded'))}
    history = [dict(id='job-'+tid[:8], thread_ids=[tid], started_at=ago(age), state='done',
                    continue_once=False, results=[dict(receipts[tid], thread_id=tid)])
               for tid, age in [(a, 5), (b, 12)]]
    board = build_queue(history=history, latest={}, pending={}, job=None, items={a: first, b: second},
                        execution=execution, goals=goals['goals'], pauses=pauses, auto_enabled=True,
                        registered={a: 'continuous', b: 'continuous'})
    board['switch_preview'] = {a: dict(eligible=True, reason='running_before_switch'),
                               b: dict(eligible=False, reason='paused_by_user')}
    goals.update(resume_queue=board, last_resume=receipts, pending_resume={}, execution=execution,
                 auto_resume=dict(enabled=True, thread_ids=[a, b]), queue_watch=dict(pending=0))
    recent = [dict(id=str(i), role='assistant', text='历史消息 ' + str(i)) for i in range(32, 64)]
    recent[-2] = dict(id='62', role='user', text='更新 README，保留暗色布局。', at=ago(2))
    recent[-1] = dict(id='63', role='assistant', at=ago(1), text=(
        '**远程访问**已默认永久。\n\n- 保留原有设置\n- 重启后恢复\n\n'
        '[下载预览安装包](C:/Demo Folder/Build (1)/Setup.exe) 和 [项目主页](https://example.org/)\n\n'
        '使用 `demo` 检查输出\n\n```text\nhello <b>world</b>\n```\n'
        '<img src=x onerror="window.bad=1"> [无效](javascript:alert(1))'))
    details = {a: api['/api/tasks/detail'], b: dict(thread_id=b, execution=execution[b], ok=True,
        actions=[dict(request_id='old-insert', state='unknown', mode='steer', current=False,
                      turn_id='original', at=stopped)], queue=[], queue_total=0, messages=recent,
        objective=second['goal_objective'], goal_revision='revision', current_model='示例模型',
        before='page-1', limited=True)}
    return api, details, a, b


def run(output):
    api, details, a, b = scenario()
    errors, reads, writes = [], [], []

    def intercept(route):
        req = route.request
        url = urlsplit(req.url)
        path, query = url.path, parse_qs(url.query)
        if url.hostname != 'tasks.test':
            errors.append(path)
            return route.abort()
        if req.method == 'GET' and path == '/':
            return route.fulfill(content_type='text/html; charset=utf-8',
                                 path=ROOT/'codex_switcher'/'dashboard.html')
        if req.method == 'GET' and path == '/api/theme/events':
            return route.fulfill(content_type='text/event-stream', body='data: {"theme":"dark"}\n\n')
        if req.method == 'GET' and path == '/api/tasks/detail':
            tid = query['thread_id'][0]
            reads.append(tid)
            if 'before' in query:
                assert tid == b and query['before'] == ['page-1']
                return route.fulfill(json=dict(ok=True, thread_id=tid, before=None,
                    messages=[dict(id=str(i), role='user', text='更早记录 ' + str(i)) for i in range(32)]))
            return route.fulfill(json=details[tid])
        if req.method == 'GET' and path in api:
            return route.fulfill(json=api[path])
        if req.method == 'POST' and path in ('/api/goals/resume', '/api/tasks/message', '/api/tasks/withdraw'):
            body = req.post_data_json
            writes.append((path, body))
            if path.endswith('/resume'):
                return route.fulfill(json=dict(ok=True, job=dict(id='fake-dispatch')))
            if path.endswith('/withdraw'):
                details[a].update(queue=[], queue_total=0)
                return route.fulfill(json=dict(ok=True, state='cancelled'))
            if body.get('mode') == 'steer':
                return route.fulfill(status=409, json=dict(ok=False, error='turn_changed', message='回合已变化'))
            return route.fulfill(json=dict(ok=True, state='queued'))
        errors.append((req.method, path))
        route.abort()

    def layout(page):
        bounds = page.evaluate("""() => {
            const el = s=>document.querySelector(s);
            const box = s=>el(s).getBoundingClientRect();
            const overflow = ['#app','#resumeQueue','#tdPane','#tdHeader','#tdProgress','.td-compose','#tdControls']
                .filter(s=>el(s).scrollWidth > el(s).clientWidth + 1);
            return {overflow, chat:box('#tdFeed').height, bottom:box('#tdSend').bottom,
                dock:box('.dock').top, width:innerWidth};
        }""")
        assert not bounds['overflow'] and bounds['chat'] > 60 and bounds['bottom'] < bounds['dock'], bounds

    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True, **browser_launch_options())
        try:
            ctx = browser.new_context(locale='zh-CN', timezone_id='Asia/Shanghai', color_scheme='dark',
                                      viewport=dict(width=1536, height=920), service_workers='block')
            ctx.route('**/*', intercept)
            page = ctx.new_page()
            page.set_default_timeout(5000)
            page.on('pageerror', lambda error: errors.append(str(error)))
            page.add_init_script("""Object.defineProperty(navigator, 'clipboard',
                {value:{writeText:async value=>{window.pathCopy=value;}}});""")
            loc = page.locator
            page.goto('http://tasks.test/#resumeQueue', wait_until='domcontentloaded')
            expect(loc('#tdFeed')).to_contain_text('首页布局已调整')
            expect(loc('#resumeQueueList .td-select')).to_have_count(2)
            expect(loc('#resumeFilters')).to_contain_text('已暂停1')
            expect(loc('#tdPreviewTitle')).to_contain_text('预计恢复 1 个')
            loc('#tdPreview summary').first.click()
            expect(loc('#tdPlan')).to_contain_text('在 Switcher 中暂停')
            page.keyboard.press('Escape')
            expect(loc('#tdMode')).to_have_value('steer')
            loc('#tdText').fill('保留这条草稿')
            loc('#tdMode').select_option('queue')
            loc('[data-tab=goal]').click()
            loc('#tdObjective').fill('目标草稿')
            assert set(reads) == {a}, reads
            loc('#resumeQueueList .td-select').last.click()
            expect(loc('#tdHeader')).to_contain_text('已暂停')
            expect(loc('#tdHeader')).to_contain_text('暂停期间不执行')
            expect(loc('#tdControls > button')).to_have_text('继续')
            expect(loc('#tdReceipts')).to_be_empty()
            expect(loc('#tdFeed article')).to_have_count(32)
            assert not loc('#tdFeed img, #tdFeed script, #tdFeed a:not([href^="https://"])').count()
            assert page.evaluate('window.bad || 0') == 0
            expect(loc('#tdFeed li')).to_have_count(2)
            expect(loc('#tdFeed pre code')).to_contain_text('<b>world</b>')
            expect(loc('#tdFeed a')).to_have_attribute('href', 'https://example.org/')
            loc('#tdFeed .td-copy').click()
            assert page.evaluate('window.pathCopy') == 'C:/Demo Folder/Build (1)/Setup.exe'
            expect(loc('#tdMode option[value=queue]')).to_have_text('单独发送')
            layout(page)
            page.screenshot(path=output/'paused.png', animations='disabled')
            loc('[data-tab=history]').click()
            expect(loc('#tdEvents')).to_contain_text('原回合已结束')
            expect(loc('#tdReceiptHistoryList')).to_contain_text('送达未确认')
            loc('[data-tab=progress]').click()
            loc('#tdFeed').evaluate('e=>e.scrollTop=0')
            loc('.td-earlier').click()
            expect(loc('#tdFeed article')).to_have_count(64)
            page.wait_for_function('document.querySelector("#tdFeed").scrollTop > 200')
            loc('#tdFeed').evaluate('e=>e.scrollTop=123')
            page.evaluate('window.firstRow=document.querySelector(".td-select")')
            details[b]['messages'] = details[b]['messages'][1:] + [dict(id='64',role='assistant', text='新消息')]
            loc('#tdRefresh').click()
            expect(loc('#tdFeed article')).to_have_count(65)
            assert loc('#tdFeed').evaluate('e=>Math.abs(e.scrollTop-123)<3')
            assert page.evaluate('window.firstRow===document.querySelector(".td-select")')
            loc('#resumeQueueList .td-select').first.click()
            expect(loc('#tdGoal')).to_be_visible()
            expect(loc('#tdObjective')).to_have_value('目标草稿')
            loc('[data-tab=progress]').click()
            expect(loc('#tdText')).to_have_value('保留这条草稿')
            expect(loc('#tdMode')).to_have_value('queue')
            loc('#resumeQueueList .td-select').last.click()
            expect(loc('#tdFeed article')).to_have_count(65)
            assert loc('#tdFeed').evaluate('e=>Math.abs(e.scrollTop-123)<3')
            # Simulate the tab being away for more than a page of new replies.
            details[b]['messages'] = [dict(id=str(i),role='assistant',text=f'后来消息 {i}') for i in range(100,132)]
            with page.expect_response('**/api/tasks/detail?*'):
                loc('#tdRefresh').click()
            expect(loc('#tdLatest')).to_have_text('↓ 有新消息')
            expect(loc('#tdFeed article')).to_have_count(65)
            assert loc('#tdFeed').evaluate('e=>Math.abs(e.scrollTop-123)<3')
            loc('#tdLatest').click()
            expect(loc('#tdFeed article')).to_have_count(32)
            expect(loc('#tdFeed article').last).to_have_text('Codex后来消息 131')
            loc('#tdText').fill('独立发送')
            loc('#tdSend').click()
            expect(loc('#tdText')).to_have_value('')
            assert writes[-1][0] == '/api/tasks/message' and writes[-1][1]['observed_turn'] is None
            expect(loc('#tdControls > button')).to_have_text('继续')
            loc('#tdSearch').fill('READme')
            expect(loc('#resumeQueueList .td-select')).to_have_count(1)
            loc('#tdSearch').fill('')
            for width, height in ((1024,640), (780,690), (390,844), (320,568)):
                page.set_viewport_size(dict(width=width,height=height))
                if width <= 760:
                    expect(loc('#tdPane')).to_be_hidden()
                    loc('#resumeQueueList .td-select').last.click()
                    expect(loc('#tdSearch')).to_be_hidden()
                expect(loc('#tdControls > button')).to_have_text('继续')
                layout(page)
                page.screenshot(path=output/f'paused-{width}.png', animations='disabled')
                if width <= 760:
                    loc('#tdBack').click()
                    expect(loc('#tdSearch')).to_be_visible()
                    loc('#resumeQueueList .td-select').first.click()
                    expect(loc('#tdText')).to_have_value('保留这条草稿')
                    loc('#tdBack').click()

            page.set_viewport_size(dict(width=1366, height=800))
            loc('#resumeQueueList .td-select').first.click()
            expect(loc('#tdText')).to_be_editable()
            loc('#tdMode').select_option('steer')
            loc('#tdSend').click()
            expect(loc('#tdReviewBanner')).to_be_visible()
            expect(loc('#tdText')).to_have_value('保留这条草稿')
            expect(loc('#tdSend')).to_be_disabled()
            assert writes[-1][1]['turn_id'] == details[a]['execution']['turn_id']
            loc('#tdReviewQueue').click()
            expect(loc('#tdMode')).to_have_value('queue')
            details[a].update(queue_total=1,queue=[dict(position=1, can_withdraw=True, queued_id='q0',
                request_id='test-queued', text='检查移动端', source='workspace', source_label='我的消息')])
            loc('#tdRefresh').click()
            expect(loc('#tdQueueList')).to_contain_text('检查移动端')
            loc('#tdQueueList button').filter(has_text='撤回').click()
            expect(loc('#tdQueueTray')).to_be_hidden()
            assert writes[-1][1]['request_id'] == 'test-queued'
            loc('#resumeQueueList .td-select').last.click()
            expect(loc('#tdControls > button')).to_have_text('继续')
            with page.expect_response('**/api/goals/resume'):
                loc('#tdControls > button').click()
            assert writes[-1][1]['thread_ids'] == [b] and writes[-1][1]['continue_once'] is False
            assert len(writes) == 4, writes
            assert not errors, errors
            print(json.dumps(dict(offline=True, widths=[1536,1366,1024,780,390,320], errors=errors,
                                  simulated_writes=[path for path,_ in writes]),ensure_ascii=False))
        finally:
            browser.close()


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--output', type=Path, default=ROOT/'work'/'tasks-ui')
    output = parser.parse_args().output
    output.mkdir(parents=True, exist_ok=True)
    run(output)
