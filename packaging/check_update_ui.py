"""Exercise update controls and reconnects using fully intercepted local and phone pages."""
import argparse
from pathlib import Path
import time
from urllib.parse import urlsplit

from playwright.sync_api import expect, sync_playwright

from capture_docs import ROOT, fixtures
from codex_switcher.components import browser_launch_options


def run(browser, output, phone):
    available = fixtures()
    status = available["/api/updates/status"]
    installed = status["installed"]
    installed.update(version="0.7.12", build=148, attempt=1)
    target = dict(**{**installed, "build":149, "commit":"b"*40}, id="0.7.12+149.1",
                  notes="### 更新内容\n- 改进多会话恢复\n- 支持图片和问题卡片",
                  revision=True, manual=False, size=64500123)
    status.update(enabled=True, target=target, notify=True, phase="available",
                  can_install=not phone, checked=int(time.time()))
    if phone:
        status["settings"] = None
    actions, errors = [], []
    installing = False
    outcome = "rolled_back" if phone else "updated"
    host = "phone.test" if phone else "computer.test"

    def intercept(route):
        nonlocal installing
        req = route.request
        url = urlsplit(req.url)
        path = url.path
        if url.hostname != host:
            errors.append(url.hostname)
            return route.abort()
        if path.startswith("/api/updates/"):
            assert req.headers["x-switcher-update"] == "dashboard"
            action = path.rsplit("/",1)[1]
            if req.method == "POST":
                body = req.post_data_json
                assert body["confirm"] is True
                if action == "activity":
                    assert not phone
                    return route.fulfill(json={"ok":True})
                actions.append(action)
                if action == "install":
                    assert status["can_install"] and body == {"confirm":True,"target":target["id"]}
                    installing = True
                    job = dict(job="fixture-1", phase="installing", target=target["id"],
                               started=int(time.time()), by="手机" if phone else "电脑本机",
                               **{"from":"0.7.12+148.1"})
                    status.update(busy=True, phase="installing", job=job, message="正在安装…")
                    # Server accepted the request but its HTTP response is lost.
                    return route.abort("connectionreset")
                if action == "settings":
                    assert not phone and body["values"] == {"idle_install":True}
                    status["settings"].update(idle_install=True, check=True, download=True)
                elif action in ("skip","remind"):
                    assert not phone and body["target"] == target["id"]
                    status["notify"] = action == "remind"
                elif action == "check":
                    status.update(can_install=True)
                else:
                    raise AssertionError(action)
            else:
                assert action == "status"
                if installing:
                    if not status.get("reconnect"):
                        status["reconnect"] = True
                        return route.abort("failed")
                    if not status.get("verifying"):
                        status.update(verifying=True, phase="verifying", message="正在核对更新…")
                        return route.fulfill(json=status)
                    installing = False
                    job = status["job"]
                    job.update(phase=outcome, at=int(time.time()), message="已恢复上一版" if phone else "更新已完成")
                    status.update(busy=False, phase=outcome, message=job["message"], history=[job], notify=False)
                    if not phone:
                        installed.update(build=149)
                        status["target"] = None
            return route.fulfill(json=status)
        if req.method == "GET":
            if path == "/":
                return route.fulfill(content_type="text/html; charset=utf-8", path=ROOT/"codex_switcher/dashboard.html")
            if path == "/api/theme/events":
                return route.fulfill(content_type="text/event-stream", body='data: {"theme":"dark"}\n\n')
            if path in available:
                return route.fulfill(json=available[path])
        errors.append((req.method,path))
        return route.abort()

    context = browser.new_context(locale="zh-CN", timezone_id="Asia/Shanghai", color_scheme="dark",
                                  viewport=dict(width=390, height=844) if phone else dict(width=1440,height=920),
                                  service_workers="block")
    context.route("**/*", intercept)
    page = context.new_page()
    page.on("pageerror", lambda e: errors.append(str(e)))
    page.on("dialog", lambda dialog: dialog.accept())
    page.set_default_timeout(7500)
    loc = page.locator
    page.goto(f"https://{host}/#resumeQueue", wait_until="domcontentloaded")
    if not phone:
        expect(loc("#tdText")).to_be_enabled()
        loc("#tdText").fill("保留本标签页的草稿")
    expect(loc("#updateBadge")).to_have_text("有修订")
    loc("#updateBadge").click()
    expect(loc("#updateTarget")).to_contain_text("149.1")
    expect(loc("#updateKind")).to_have_text("修订更新")
    expect(loc("#updateNotes li")).to_have_count(2)
    if phone:
        for button in ("#updateInstall","#updateDownload","#updateSkip","#updateLater","#updatePreferences"):
            expect(loc(button)).to_be_hidden()
        expect(loc("#updateHint")).to_contain_text("仅可检查")
        loc("#updateCheck").click()
        expect(loc("#updateInstall")).to_have_text("更新电脑上的 Switcher")
    else:
        loc("#updateSkip").click()
        expect(loc("#updateSkip")).to_have_text("恢复提醒")
        loc("#updateSkip").click()
        expect(loc("#updateSkip")).to_have_text("跳过本次")
        loc("#updatePreferences summary").click()
        loc("#updateAutoInstall").click()
        expect(loc("#updateAutoDownload")).to_be_checked()
    expect(loc("#updateInstall")).to_be_visible()
    for w in ([390,320] if phone else [1440]):
        page.set_viewport_size(dict(width=w,height=844 if phone else 920))
        assert loc("#updateDialog").evaluate("n=>n.scrollWidth<=n.clientWidth+1")
        page.screenshot(path=output/f"update-{w}.png",animations="disabled")
    loc("#updateInstall").evaluate("b=>{b.click();b.click()}")
    expect(loc("#updateNotice")).to_contain_text("重新连接")
    assert page.evaluate("JSON.parse(sessionStorage.getItem('cs.update.job')).target") == target["id"]
    if phone:
        page.reload(wait_until="domcontentloaded")
        expect(loc("#updateDialog")).to_be_visible()
    expect(loc("#updateNotice")).to_contain_text("正在核对更新",timeout=10000)
    expect(loc("#updateReload")).to_be_visible(timeout=10000)
    expect(loc("#updateNotice")).to_contain_text("已恢复上一版" if phone else "更新已完成")
    loc("#updateHistory summary").click()
    expect(loc("#updateEvents .update-event")).to_have_count(1)
    assert page.evaluate("sessionStorage.getItem('cs.update.job')") is None
    assert actions.count("install")==1, actions
    if not phone:
        loc("#updateReload").click()
        expect(loc("#tdText")).to_have_value("保留本标签页的草稿")
        expect(loc("#updateBadge")).to_be_hidden()
    assert not errors, errors
    context.close()
    print("OK", "phone" if phone else "desktop", actions, outcome)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", type=Path, default=ROOT/"work/update-ui")
    output = parser.parse_args().output
    output.mkdir(parents=True, exist_ok=True)
    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True, **browser_launch_options())
        try:
            for phone in (False, True):
                run(browser, output, phone)
        finally:
            browser.close()
