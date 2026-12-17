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
    goals = api["/api/goals"]
    board = goals["resume_queue"]
    available = {s["thread_id"]: s for s in goals["sessions"]["recent"]}
    c, d = list(available)[2:4]
    members = board["registrations"]
    for tid in (c, d):
        session = available[tid]
        goals["execution"][tid] = session["execution"]
        details[tid] = dict(thread_id=tid, execution=session["execution"], ok=True, actions=[],
                            queue=[], queue_total=0, messages=[], current_model="示例模型")

    def row(tid):
        return next(r for r in [*members, *board["items"]] if r["thread_id"] == tid)

    def management(body):
        ids = body["thread_ids"]
        assert body["confirm"] is True
        if body["action"] == "add":
            fixtures = build_queue(history=[], latest={}, pending={}, job=None, items=available,
                execution=goals["execution"], goals=[], pauses={}, members={tid: {} for tid in ids})
            members.extend(fixtures["registrations"])
        elif body["action"] == "mode":
            for tid in ids:
                row(tid)["mode"] = body["mode"]
        elif body["action"] == "detach":
            for key in ["items", "registrations"]:
                board[key][:] = [r for r in board[key] if r["thread_id"] not in ids]
        elif body["action"] == "follow_turn":
            assert ids == [b] and body["turn_id"] == "replacement" and body["paused_at"] == row(b)["pause"]["at"]
            row(b).update(state="observing", group="running", paused=False, pause=None, origin="codex",
                          actions=["stop_registration", "detach"], recovery={"enabled":True, "effective":True},
                          display=dict(group="running",label="运行中",reason="本轮由 Codex 发起"))
        elif body["action"] == "cancel_retry":
            assert body["failure"] == "overload" and ids == [c]
            row(c).update(state="retry_cancelled", group="idle", actions=["resume", "detach"],
                          display=dict(group="idle", label="空闲", reason="已取消本次模型重试"))
        else:
            raise AssertionError(body)
        return {"ok": True, "thread_ids": ids}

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
        if req.method == 'POST' and path == '/api/tasks/model':
            body = req.post_data_json
            assert req.headers['x-switcher-task'] == 'dashboard'
            assert body == dict(thread_id=a, confirm=True, effort="persistent", expected_model="示例模型")
            details[a].update(current_effort="persistent", effort="persistent")
            return route.fulfill(json=dict(ok=True, effort="persistent"))
        if req.method == 'GET' and path in api:
            return route.fulfill(json=api[path])
        if req.method == 'POST' and path in ('/api/goals/resume', '/api/tasks/message', '/api/tasks/withdraw',
                                              '/api/tasks/manage', '/api/goals/auto-resume', '/api/goals/pause'):
            body = req.post_data_json
            writes.append((path, body))
            if path == '/api/tasks/manage':
                assert req.headers['x-switcher-task'] == 'dashboard'
                return route.fulfill(json=management(body))
            if path == '/api/goals/auto-resume':
                tid = body["thread_id"]
                ids = goals["auto_resume"]["thread_ids"]
                if body["enabled"]:
                    ids.append(tid)
                else:
                    ids.remove(tid)
                row(tid)["recovery"] = {"enabled":body["enabled"]}
                return route.fulfill(json={"ok":True, "thread_ids":ids})
            if path == '/api/goals/pause':
                return route.fulfill(json={"ok":True, "results":[dict(thread_id=tid, after_turn=True)
                                                                for tid in body['thread_ids']]})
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
            const overflow = ['#app','#resumeQueue','#tdPane','#tdHeader','#tdProgress','.td-compose','.td-compose-foot','#tdControls']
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
            expect(loc('#tdEffort')).to_be_enabled()
            expect(loc('#tdModelHint')).to_contain_text('示例模型 · 高')
            loc('#tdEffort').select_option("persistent")
            expect(loc('#tdModelHint')).to_contain_text('示例模型 · 持久')
            expect(loc('#tdText')).to_have_value('保留这条草稿')
            expect(loc('#tdMode')).to_have_value('steer')
            loc('#tdMode').select_option('queue')
            loc('[data-tab=goal]').click()
            loc('#tdObjective').fill('目标草稿')
            assert set(reads) == {a}, reads
            loc('#resumeQueueList .td-select').last.click()
            expect(loc('#tdEffort')).to_have_value('')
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
            # An accepted request without a matching receipt must not tear
            # down the selected conversation while waiting for the next poll.
            expect(loc("#tdHeader")).to_contain_text("等待入队")
            expect(loc("#tdTitle")).to_contain_text("精简并改写 README")
            page.add_init_script("sessionStorage.clear()")
            page.reload(wait_until="domcontentloaded")
            expect(loc("#tdRunMode")).to_have_value("continuous")
            page.on("dialog", lambda dialog: dialog.accept())
            loc("#resumeAdd").click()
            expect(loc("#goalResumeMode")).to_have_value("manage")
            expect(loc("#goalPreviewBtn")).to_be_hidden()
            expect(loc(f'.picker-row[data-thread="{a}"] input')).to_be_disabled()
            for tid in (c, d):
                loc(f'.picker-row[data-thread="{tid}"] input').check()
            expect(loc("#goalResumeBtn")).to_contain_text("加入管理 (2)")
            loc("#goalResumeBtn").click()
            expect(loc("#resumeQueueList .td-select")).to_have_count(4)
            assert len(writes) == 5 and writes[-1][1]["action"] == "add"
            expect(loc("#resumeFilters")).to_contain_text("运行中2")
            expect(loc("#resumeFilters")).to_contain_text("空闲1")
            select = lambda tid: loc(f'#resumeQueueList .td-select[data-thread="{tid}"]')
            select(c).click()
            expect(loc("#tdHeader")).to_contain_text("Codex 发起")
            expect(loc("#tdHeader .task-auto")).to_have_attribute("aria-checked", "false")
            expect(loc("#tdControls [data-action=pause]")).to_have_count(0)
            loc("#tdHeader .task-auto").click()
            expect(loc("#tdHeader .task-auto")).to_have_attribute("aria-checked", "true")
            loc("#tdHeader .task-auto").click()
            expect(loc("#tdHeader .task-auto")).to_have_attribute("aria-checked", "false")
            expect(select(c)).to_be_visible()
            expect(loc("#resumeQueueList .td-select")).to_have_count(4)
            assert [path for path,_ in writes[5:]] == ["/api/goals/auto-resume"] * 2
            loc("#resumeFilters button").filter(has_text="运行中").click()
            expect(loc("#resumeQueueList .td-select")).to_have_count(2)
            loc("#tdText").fill("原会话的草稿")
            goals["execution"][c].update(state="ended")
            row(c).update(actions=["resume","detach"],display=dict(group="idle",label="空闲",reason=""))
            loc("#tdRefresh").click()
            expect(loc("#resumeFilters button[aria-pressed=true]")).to_contain_text("全部")
            expect(select(c)).to_have_attribute("aria-current","true")
            expect(loc("#tdText")).to_have_value("原会话的草稿")
            expect(loc("#tdRunMode")).to_have_value("once")
            loc("#tdRunMode").select_option("continuous")
            expect(loc("#tdRunMode")).to_be_enabled()
            assert writes[-1][1]["action"] == "mode" and writes[-1][1]["mode"] == "continuous"
            expect(select(c)).to_contain_text("持续")
            assert len(writes) == 8
            import time
            row(c).update(state="capacity_retry",group="waiting",retry_failure="overload",
                retry_at=int(time.time())+10, actions=["cancel_retry","model","detach"],
                display=dict(group="waiting",label="模型繁忙",reason="自动重试"))
            loc("#tdRefresh").click()
            expect(loc("#tdRetryClock")).to_contain_text("秒后自动重试")
            first_tick = loc("#tdRetryClock").text_content()
            expect(loc("#tdRetryClock")).not_to_have_text(first_tick)
            loc("#tdControls [data-action=cancel_retry]").click()
            expect(loc("#tdHeader")).to_contain_text("已取消本次模型重试")
            assert writes[-1][1]["action"] == "cancel_retry" and writes[-1][1]["failure"] == "overload"
            loc("#tdBatch").click()
            select(a).click()
            select(b).click()
            expect(loc("#tdBulkPause")).to_have_text("暂停 1")
            expect(loc("#tdBulkResume")).to_have_text("继续 1")
            expect(loc("#tdBulkDetach")).to_have_text("移出管理 2")
            loc("#tdBulkPause").click()
            expect(loc("#tdBulkPause")).to_be_disabled()
            assert writes[-1][0] == "/api/goals/pause" and writes[-1][1]["expected_turns"] == {a: details[a]["execution"]["turn_id"]}
            select(c).click()
            select(d).click()
            expect(loc("#tdBulkResume")).to_have_text("继续 3")
            page.screenshot(path=output/"multiple.png", animations="disabled")
            with page.expect_response("**/api/goals/resume"):
                loc("#tdBulkResume").click()
            assert writes[-1][1]["continuation_modes"] == {b:"continuous", c:"continuous", d:"once"}
            assert writes[-1][1]["preserve_preferences"] is True
            expect(loc("#tdBulk")).to_be_hidden()
            page.reload(wait_until="domcontentloaded")
            expect(loc("#tdHeader")).to_contain_text("修复 EXE")
            loc("#tdControls summary").click()
            expect(loc("#tdControls [data-action=remove]")).to_have_text("停止并移除")
            loc("#tdControls [data-action=detach]").click()
            expect(select(a)).to_have_count(0)
            expect(loc("#tdPane")).to_be_hidden()
            assert writes[-1][0] == "/api/tasks/manage" and writes[-1][1]["action"] == "detach"
            page.set_viewport_size(dict(width=320,height=568))
            loc("#tdBatch").click()
            select(c).click()
            select(d).click()
            expect(loc("#tdPane")).to_be_hidden()
            expect(loc("#tdBulkDetach")).to_have_text("移出管理 2")
            page.screenshot(path=output/"multiple-mobile.png", animations="disabled")
            loc("#tdBulkDetach").click()
            expect(loc("#resumeQueueList .td-select")).to_have_count(1)
            assert set(writes[-1][1]["thread_ids"]) == {c,d}
            assert len(writes) == 13
            # A later active turn with uncertain provenance can be explicitly
            # protected without posting any input or altering a goal.
            goals["execution"][b].update(state="running",turn_id="replacement",usage_limited=False)
            row(b).update(actions=["follow_turn","detach"], recovery={"enabled":True,"effective":False},
                          display=dict(group="running",label="运行中",reason="此前的暂停仍生效"))
            page.reload(wait_until="domcontentloaded")
            select(b).click()
            expect(loc("#tdHeader")).to_contain_text("自动恢复未生效")
            expect(loc("#tdControls > button")).to_have_text("恢复自动续跑")
            loc("#tdControls > button").click()
            expect(loc("#tdHeader")).to_contain_text("自动恢复已开启")
            assert len(writes) == 14 and writes[-1][0] == "/api/tasks/manage"
            assert writes[-1][1]["action"] == "follow_turn"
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
