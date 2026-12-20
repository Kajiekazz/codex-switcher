"""Exercise the overview against disposable HTTP servers, with no paid SMS requests."""
import argparse
import os
import sys
import threading
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest import mock
from urllib.parse import urlsplit

from playwright.sync_api import expect, sync_playwright

from capture_docs import ROOT, browser_launch_options, fixtures

sys.path.insert(0, str(ROOT / "tests"))
from test_api import ApiTests
from test_sms import FakeProviderHandler, SMS_ENV_KEYS


def run(base, output):
    data = fixtures()
    data["/api/app/startup"] = dict(ok=True, supported=False, enabled=False)
    errors, purchases = [], []
    platform = FakeProviderHandler.state

    def intercept(route):
        req = route.request
        parts = urlsplit(req.url)
        path = parts.path
        if parts.netloc == urlsplit(base).netloc and path in ("/", "/api/settings", "/api/sms/manual"):
            if path == "/api/sms/manual" and req.method == "POST":
                purchases.append(req.post_data_json["action"])
            return route.continue_()
        if req.method == "GET" and path in data:
            return route.fulfill(json=data[path])
        if path == "/api/theme/events":
            return route.fulfill(content_type="text/event-stream", body='data: {"theme":"dark"}\n\n')
        if parts.netloc == "remote.test" and path == "/":
            return route.fulfill(content_type="text/html; charset=utf-8", path=ROOT / "codex_switcher/dashboard.html")
        if path != "/favicon.ico":
            errors.append((req.method, path))
        return route.abort()

    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True, **browser_launch_options())
        ctx = browser.new_context(viewport={"width": 1366, "height": 830}, locale="zh-CN",
                                  color_scheme="dark", service_workers="block")
        ctx.route("**/*", intercept)
        ctx.add_init_script("""Object.defineProperty(navigator, 'clipboard', {
            value: {writeText: async text => { window.lastCopied = text; }}
        });""")
        page = ctx.new_page()
        page.on("pageerror", lambda exc: errors.append(str(exc)))
        page.goto(base + "/#overview", wait_until="domcontentloaded")
        card = page.locator("#manualSms")
        button = page.locator("#manualSmsAction")
        expect(button).to_have_text("配置接码")
        button.click()
        expect(page.locator('#settingsTabs [data-tab="sms"]')).to_have_attribute("aria-pressed", "true")
        page.locator("#setting-sms_provider").select_option("smsbower")
        page.locator("#setting-sms_max_price").fill("0.15")
        page.locator("#settingsSave").click()
        expect(button).to_have_text("获取号码")
        page.locator("#settingsClose").click()
        expect(card).to_contain_text("最高价 0.15")
        page.once("dialog", lambda dialog: dialog.dismiss())
        button.click()
        assert not purchases and not platform.get("calls")
        page.screenshot(path=output / "overview.png")
        page.on("dialog", lambda dialog: dialog.accept())
        button.click()
        expect(card).to_have_attribute("data-state", "waiting")
        expect(card).to_contain_text("+447700900123")
        card.screenshot(path=output / "waiting.png")
        page.reload(wait_until="domcontentloaded")
        expect(button).to_have_text("释放号码")
        assert purchases == ["acquire"]
        platform["get_status"] = "STATUS_OK:012345"
        expect(card).to_have_attribute("data-state", "received", timeout=8000)
        expect(page.locator("#manualSmsCode")).to_have_text("012345")
        for name, expected in (("Phone", "+447700900123"), ("Code", "012345")):
            copy = page.locator("#manualSmsCopy" + name)
            copy.click()
            expect(copy).to_have_text("已复制")
            assert page.evaluate("window.lastCopied") == expected
        for width in (1366, 720, 390, 320):
            page.set_viewport_size({"width": width, "height": 800})
            card.screenshot(path=output / f"received-{width}.png")
            assert card.evaluate("el => el.scrollWidth <= el.clientWidth && el.getBoundingClientRect().right <= innerWidth")
        button.click()
        expect(card).to_have_attribute("data-state", "idle")
        expect(page.locator("#manualSmsCode")).to_be_empty()
        platform["get_status"] = "STATUS_WAIT_CODE"
        button.click()
        expect(button).to_have_text("释放号码")
        button.click()
        expect(card).to_have_attribute("data-state", "released")
        assert purchases == ["acquire", "clear", "acquire", "release"]
        assert [call[2].get("status") for call in platform["calls"] if call[2].get("status")] == ["6", "8"]
        assert sum(call[2].get("action") == "getNumber" for call in platform["calls"]) == 2
        page.goto("https://remote.test/#overview", wait_until="domcontentloaded")
        expect(page.locator("#overview")).to_be_visible()
        expect(card).to_be_hidden()
        browser.close()
        assert not errors, errors
    print("Manual SMS: setup, confirm, refresh, receive, copy, clear, release, layout and local scope OK")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=ROOT / "work/manual-sms-check")
    output = parser.parse_args().output
    output.mkdir(exist_ok=True, parents=True)
    FakeProviderHandler.state = {"get_status": "STATUS_WAIT_CODE"}
    with ThreadingHTTPServer(("127.0.0.1", 0), FakeProviderHandler) as provider:
        threading.Thread(target=provider.serve_forever, daemon=True).start()
        env = dict.fromkeys(SMS_ENV_KEYS, "")
        env.update(CODEX_SWITCHER_SMSBOWER_API_BASE=f"http://127.0.0.1:{provider.server_port}/fake",
                   CODEX_SWITCHER_SMSBOWER_API_KEY="fixture", CODEX_SWITCHER_SMS_POLL_INTERVAL="1")
        with mock.patch.dict(os.environ, env):
            app = ApiTests()
            app.setUp()
            try:
                run(app.base, output)
            finally:
                app.tearDown()
                app.doCleanups()
                provider.shutdown()


if __name__ == "__main__":
    main()
