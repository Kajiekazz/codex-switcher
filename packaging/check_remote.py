"""Offline browser check for the remote entry point and the original dashboard."""
import argparse
import http.client
import io
import os
import subprocess
import tempfile
import threading
from pathlib import Path
from unittest.mock import Mock, patch
from urllib.parse import urlsplit

from capture_docs import ROOT, fixtures

import playwright
from PIL import Image
from playwright.sync_api import expect, sync_playwright
import zxingcpp

from codex_switcher import settings
from codex_switcher.api import create_server


# The only transport in this fixture is loopback. This program never creates
# an OpenTunnel client or reads a real account or connection profile.
OFFLINE = """
import { createInterface } from "node:readline"
import { fakeClient } from "./self-test.mjs"
import { connect, verifyListener } from "./transport.mjs"
const input = createInterface({input:process.stdin})
const init = JSON.parse((await input[Symbol.asyncIterator]().next()).value)
await verifyListener(init)
const session = connect({client:fakeClient(), port:init.port, resumeUrl:init.resumeUrl,
  notify: event => process.stdout.write(JSON.stringify(event) + "\\n")})
input.on("close",()=>session.stop())
await session.done
"""


def fixture_server(folder, data):
    store, quota, goals, desktop, onboarding, login, switch, auto = [Mock() for _ in range(8)]
    store.list.return_value = data["/api/accounts"]["accounts"]
    store.list_auth_snapshots.return_value = data["/api/snapshots"]["snapshots"]
    store.status_counts.return_value = {"ready": 5}
    store.trash_count.return_value = 0
    store.quota_history.return_value = data["/api/quota/history"]["samples"]
    current = data["/api/status"]["auth"]
    store.resolve_auth_profile.return_value = current
    quota.current.return_value = data["/api/quota"]["quota"]
    quota.for_email.side_effect = lambda pid, **_: data["/api/accounts/quotas"]["quotas"][pid]
    goals.list.return_value = data["/api/goals"]
    goals.workspace.detail.side_effect = lambda tid: {**data["/api/tasks/detail"], "thread_id":tid}
    goals.workspace.models.return_value = data["/api/tasks/models"]

    def write_task(action, body):
        if action == "model":
            task = data["/api/tasks/detail"]
            assert body == dict(thread_id=task["thread_id"], confirm=True,
                                expected_model=task["current_model"], effort="medium")
            task.update(current_effort="medium", effort="medium")
            return {"ok": True, "effort": "medium"}
        assert action == "manage" and body["action"] == "mode" and body["confirm"] is True
        item = data["/api/goals"]["resume_queue"]["items"][0]
        assert body["thread_ids"] == [item["thread_id"]]
        item["mode"] = body["mode"]
        return {"ok": True, "thread_ids": body["thread_ids"]}

    goals.workspace.write.side_effect = write_task
    desktop.status.return_value = data["/api/desktop/status"]["desktop"]
    onboarding.status.return_value = data["/api/setup/status"]
    onboarding.startup.status.return_value = {"enabled": False}
    login.queue_info.return_value = login.list.return_value = []
    login.active_map.return_value = {}
    login.concurrency.return_value = 2
    login.driver_name = "fixture"
    switch.enabled.return_value = True
    switch.current.return_value = current
    switch.status.return_value = data["/api/status"]["switching"]
    switch.list_targets.return_value = store.list_auth_snapshots.return_value
    auto.status.return_value = data["/api/auto-switch/status"]["auto_switch"]
    return create_server(store, folder / "absent.json", "127.0.0.1", 0, login_manager=login,
                         switch_manager=switch, desktop_client=desktop, auto_switch=auto,
                         quota_service=quota, goal_resume=goals, onboarding=onboarding)


def run(folder, output, channel, data):
    calls, errors, blocked = [], [], []
    settings.reset_cache()
    server = fixture_server(folder, data)
    remote = server.remote_access
    node = Path(playwright.__file__).parent / "driver" / ("node.exe" if os.name == "nt" else "node")

    def launch():
        calls.append(1)
        return subprocess.Popen([str(node), "--input-type=module", "-e", OFFLINE],
                                cwd=ROOT / "remote", stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))

    remote._launch = launch
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = "http://127.0.0.1:" + str(server.server_port)
    origin = ""

    def intercept(route):
        request = route.request
        parsed = urlsplit(request.url)
        address = parsed.scheme + "://" + parsed.netloc
        if address == base:
            return route.continue_()
        if address != origin or not parsed.hostname.endswith(".offline.opentunnel.xyz"):
            blocked.append(parsed.hostname)
            return route.abort()
        # The test browser receives a secure origin without any DNS or outbound requests.
        target = remote._active.server.server_port
        headers = {k: v for k, v in request.all_headers().items()
                   if k in ("origin", "content-type", "cookie", "user-agent", "sec-fetch-site", "x-switcher-task", "x-switcher-update")}
        headers["Host"] = parsed.netloc
        conn = http.client.HTTPConnection("127.0.0.1", target, timeout=8)
        try:
            path = parsed.path + ("?" + parsed.query if parsed.query else "")
            conn.request(request.method, path, body=request.post_data_buffer, headers=headers)
            response = conn.getresponse()
            if response.status >= 400 and response.status != 401:
                errors.append((response.status, parsed.path))
            reply_headers = {k: v for k, v in response.getheaders() if k.lower() not in ("content-length","date","server")}
            route.fulfill(status=response.status, headers=reply_headers, body=response.read())
        finally:
            conn.close()

    def new_context(pw):
        ctx = pw.chromium.launch_persistent_context(
            user_data_dir=folder / "offline-browser", channel=channel, headless=True,
            args=["--disable-background-networking", "--no-proxy-server"],
            viewport={"width": 1330, "height": 840}, locale="zh-CN",
            timezone_id="Asia/Shanghai", service_workers="block",
        )
        ctx.route("**/*", intercept)
        return ctx

    def restart():
        nonlocal server, remote, thread, base
        server.shutdown()
        server.server_close()
        thread.join(2)
        server = fixture_server(folder, data)
        remote = server.remote_access
        remote._launch = launch
        remote.restore()
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        base = "http://127.0.0.1:" + str(server.server_port)

    def check(pw):
        nonlocal origin
        ctx = new_context(pw)
        page = ctx.new_page()
        page.on("pageerror", lambda e: errors.append(str(e)))
        page.goto(base)
        page.locator("#remoteBtn").click()
        expect(page.locator("#remoteState")).to_have_text("尚未开启")
        assert not calls
        assert page.locator("#remoteMinutes").input_value() == "0"
        expect(page.locator("#remoteDurationHint")).to_contain_text("更新后自动恢复")
        page.locator("#remoteStart").click()
        expect(page.locator("#remoteState")).to_have_text("远程访问已开启", timeout=15000)
        assert calls == [1]
        expect(page.locator("#remoteExpires")).to_have_text("永久")
        assert remote.status()["minutes"] == 0 and remote.status()["expires"] is None
        page.evaluate("""Object.defineProperty(navigator.clipboard,"writeText",
                        {value: async text=>{window.copied=text}})""")
        page.locator("#remoteCopy").click()
        expect(page.locator("#remoteResult")).to_have_text("已复制完整链接")
        url = page.locator("#remoteUrl").text_content()
        assert url == page.evaluate("window.copied") == page.locator("#remoteUrl").get_attribute("href")
        qr = Image.open(io.BytesIO(page.locator("#remoteQr").screenshot()))
        decoded = zxingcpp.read_barcode(qr)
        assert decoded and decoded.text == url
        assert urlsplit(url).hostname.endswith(".offline.opentunnel.xyz")
        origin = "https://" + urlsplit(url).netloc
        other = ctx.new_page()
        other.on("pageerror", lambda e: errors.append(str(e)))
        other.set_viewport_size({"width": 390, "height": 844})
        other.goto(url)
        expect(other.locator("#title")).to_have_text("请在电脑上允许访问")
        expect(page.locator(".remote-device b")).to_have_text(other.locator("#code").inner_text(), timeout=8000)
        assert len(other.locator("#code").inner_text()) == 6
        assert other.url == origin+"/"
        original_code = other.locator("#code").inner_text()
        other.reload()
        expect(other.locator("#code")).to_have_text(original_code)
        assert len(remote.status(details=True)["devices"]) == 1
        page.locator("#remoteDialog").screenshot(path=output/"remote-pair.png", animations="disabled")
        page.locator(".remote-device").get_by_role("button", name="允许").click()
        expect(other.locator("#accountsWrap .account-row")).to_have_count(5, timeout=13000)
        expect(other.locator("#accountsWrap")).to_contain_text("产品设计团队")
        assert (page.locator("#accountsWrap .metric-value").all_text_contents()
                == other.locator("#accountsWrap .metric-value").all_text_contents())
        assert page.locator(".dock [href]").count() == other.locator(".dock [href]").count()
        other.screenshot(path=output/"shared-accounts.png", animations="disabled")
        page.locator("#remoteClose").click()
        expect(page.locator("#remoteUrl")).to_have_text("")
        page.close()
        assert remote.status()["phase"] == "ready"
        other.locator('.dock [href="#resumeQueue"]').click()
        expect(other.locator("#resumeQueueList .td-select")).to_have_count(3)
        expect(other.locator("#tdPane")).to_be_hidden()
        other.locator("#resumeQueueList .td-select").first.click()
        expect(other.locator("#tdFeed")).to_contain_text("首页布局已调整")
        expect(other.locator("#tdFeed strong").filter(has_text="桌面布局已通过检查")).to_be_visible()
        expect(other.locator("#tdControls [data-action=pause]")).to_have_text("本轮后暂停")
        expect(other.locator("#tdSend")).to_have_text("发送")
        expect(other.locator("#tdEffort")).to_be_enabled()
        with other.expect_response(lambda r:r.url.endswith("/api/tasks/model") and r.request.method=="POST") as setting:
            other.locator("#tdEffort").select_option("medium")
        assert setting.value.ok
        expect(other.locator("#tdModelHint")).to_contain_text("示例模型 · 中")
        other.screenshot(path=output/"shared-resume.png", animations="disabled")
        expect(other.locator("#tdRunMode")).to_have_value("continuous")
        with other.expect_response(lambda r:r.url.endswith("/api/tasks/manage") and r.request.method=="POST") as saved:
            other.locator("#tdRunMode").select_option("once")
        assert saved.value.ok, saved.value.status
        expect(other.locator("#tdRunMode")).to_be_enabled()
        expect(other.locator("#tdRunMode")).to_have_value("once")
        # This selection applies to the next continuation, not the live turn.
        expect(other.locator("#tdControls [data-action=pause]")).to_have_text("本轮后暂停")
        expect(other.locator("#tdHeader")).to_contain_text("自动恢复已开启")
        other.locator("#tdBack").click()
        expect(other.locator("#resumeQueueList .td-select").first).to_contain_text("单次")
        expect(other.locator("#tdSearch")).to_be_visible()
        with other.expect_response(lambda r:r.url.endswith("/api/theme") and r.request.method=="POST") as changed:
            other.locator("#themeBtn").click()
        assert changed.value.ok
        expect(other.locator("html")).to_have_attribute("data-theme", "light")
        other.reload()
        expect(other.locator("#resumeQueueList .td-select")).to_have_count(3)
        for width in [320,390,780,1366]:
            other.set_viewport_size({"width":width,"height":844})
            for view in ["accounts", "resumeQueue", "overview"]:
                other.locator('.dock [href="#'+view+'"]').click()
                expect(other.locator("#"+view)).to_be_visible()
                assert other.locator("#app").evaluate("e => e.scrollWidth <= e.clientWidth")
        # Simulate a clean application update and a completely closed browser.
        ctx.close()
        restart()
        ctx = new_context(pw)
        page = ctx.new_page()
        page.goto(base)
        expect(page.locator("html")).to_have_attribute("data-theme", "light")
        page.locator("#remoteBtn").click()
        expect(page.locator("#remoteUrl")).to_have_text(url)
        expect(page.locator("#remoteExpires")).to_have_text("永久")
        assert calls == [1, 1]
        other = ctx.new_page()
        other.goto(origin + "/")
        expect(other.locator("#accountsWrap .account-row")).to_have_count(5, timeout=13000)
        assert remote.status()["waiting"] == 0
        page.locator(".remote-device").get_by_role("button", name="撤销").click()
        expect(page.locator(".remote-device")).to_have_count(0)
        # A polling 401 can already have redirected the open tab. Open the
        # bookmarked address afresh in the same browser to check revocation.
        other.close()
        other = ctx.new_page()
        other.goto(origin + "/")
        expect(other.locator("#title")).to_have_text("无法连接")
        other.close()
        page.once("dialog", lambda prompt: prompt.dismiss())
        page.locator("#remoteStop").click()
        expect(page.locator("#remoteUrl")).to_have_text(url)
        page.once("dialog", lambda prompt: prompt.accept())
        page.locator("#remoteStop").click()
        expect(page.locator("#remoteState")).to_have_text("已断开")
        expect(page.locator("#remoteUrl")).to_have_text("")
        assert "url" not in remote.status(details=True)
        assert calls == [1, 1]
        # A fresh timed share must regain its deadline, with a new invitation.
        page.locator("#remoteMinutes").select_option("10")
        page.locator("#remoteStart").click()
        expect(page.locator("#remoteState")).to_have_text("远程访问已开启", timeout=15000)
        expect(page.locator("#remoteExpires")).to_contain_text("到期")
        assert remote.status()["minutes"] == 10 and remote.status()["expires"] > 0
        assert page.locator("#remoteUrl").text_content() not in ("", url)
        assert calls == [1, 1, 1]
        page.locator("#remoteStop").click()
        expect(page.locator("#remoteState")).to_have_text("已断开")
        ctx.close()

    try:
        with sync_playwright() as pw:
            check(pw)
    finally:
        server.shutdown()
        server.server_close()
        settings.reset_cache()
        thread.join(2)
    assert not errors, errors
    assert not blocked, blocked
    print("PASS permanent and timed access, QR, copy, pairing, shared dashboard, service and browser restart, revoke and stop (loopback only)")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=ROOT/"work"/"remote-ui")
    parser.add_argument("--channel", default="chrome")
    args = parser.parse_args()
    args.output.mkdir(parents=True, exist_ok=True)
    data = fixtures()
    with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {
        "CODEX_SWITCHER_DATA": tmp, "CODEX_SWITCHER_AUTH": str(Path(tmp)/"absent.json"),
        "CODEX_SWITCHER_ENABLE_AUTO_SWITCH": "0", "CODEX_SWITCHER_AUTO_RESUME_AFTER_SWITCH": "0",
    }), patch("codex_switcher.api.read_auth_state", return_value=data["/api/status"]["auth"]), \
            patch("codex_switcher.api.config.find_codex_exe", return_value="fixture"), \
            patch("codex_switcher.api.extension_install.status", return_value=data["/api/extension/status"]):
        run(Path(tmp), args.output, args.channel, data)
