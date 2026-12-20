import json
import os
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock
from urllib.parse import parse_qs, urlparse

from codex_switcher import config, settings, sms
from codex_switcher.manual_sms import ManualSms
from codex_switcher.update_guard import ActivityGate
from codex_switcher.login import (
    LoginError,
    LoginSession,
    PlaywrightDriver,
    code_page_uses_whatsapp,
    is_http_error_page,
    is_phone_prompt,
    is_phone_suspended,
    is_sms_unavailable,
    mask_phone,
    phone_e164,
)


SMS_ENV_KEYS = (
    "CODEX_SWITCHER_SMS_PROVIDER",
    "SMS_PROVIDER",
    "CODEX_SWITCHER_SMS_SERVICE",
    "SMS_SERVICE",
    "CODEX_SWITCHER_SMS_COUNTRY",
    "SMS_COUNTRY",
    "CODEX_SWITCHER_SMS_MAX_PRICE",
    "SMS_MAX_PRICE",
    "CODEX_SWITCHER_SMS_CODE_WAIT",
    "SMS_CODE_WAIT",
    "CODEX_SWITCHER_SMS_POLL_INTERVAL",
    "SMS_POLL_INTERVAL",
    "CODEX_SWITCHER_SMS_MAX_RETRIES",
    "SMS_MAX_RETRIES",
    "CODEX_SWITCHER_SMS_REQUEST_TIMEOUT",
    "SMS_REQUEST_TIMEOUT",
    "CODEX_SWITCHER_SMS_API_BASE",
    "SMS_API_BASE",
    "CODEX_SWITCHER_SMS_API_KEY",
    "SMS_API_KEY",
    "CODEX_SWITCHER_SMSBOWER_API_BASE",
    "SMSBOWER_API_BASE",
    "CODEX_SWITCHER_SMSBOWER_API_KEY",
    "SMSBOWER_API_KEY",
    "CODEX_SWITCHER_SMSBOWER_USE_V2",
    "SMSBOWER_USE_V2",
    "CODEX_SWITCHER_L_API_BASE",
    "L_API_BASE",
    "CODEX_SWITCHER_L_ADMIN_AUTH_CODE",
    "L_ADMIN_AUTH_CODE",
    "CODEX_SWITCHER_L_PHONE_PREFIX",
    "L_PHONE_PREFIX",
    "CODEX_SWITCHER_H_API_BASE",
    "H_API_BASE",
    "CODEX_SWITCHER_H_ADMIN_AUTH_CODE",
    "H_ADMIN_AUTH_CODE",
    "CODEX_SWITCHER_H_PHONE_PREFIX",
    "H_PHONE_PREFIX",
    "CODEX_SWITCHER_H_PHONE_ACQUIRE_MODE",
    "H_PHONE_ACQUIRE_MODE",
)


class FakeProviderHandler(BaseHTTPRequestHandler):
    state: dict = {}

    def log_message(self, *args):  # noqa: D401 - silence the test server
        return

    def _send(self, text: str, status: int = 200) -> None:
        data = text.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):  # noqa: N802 - http.server API
        parsed = urlparse(self.path)
        query = {k: v[0] for k, v in parse_qs(parsed.query).items()}
        self.state["last_ua"] = self.headers.get("User-Agent") or ""
        self.state.setdefault("calls", []).append(("GET", parsed.path, query))
        action = query.get("action")
        if action == "getNumber":
            self._send(self.state.get("get_number", "ACCESS_NUMBER:777:447700900123"))
        elif action == "getStatus":
            self._send(self.state.get("get_status", "STATUS_OK:123456"))
        elif action == "getBalance":
            self._send(self.state.get("balance", "ACCESS_BALANCE:2.45"))
        elif action == "setStatus":
            self._send("ACCESS_READY")
        else:
            self._send("BAD_ACTION")

    def do_POST(self):  # noqa: N802 - http.server API
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b"{}"
        try:
            body = json.loads(raw or b"{}")
        except ValueError:
            body = {"raw": raw.decode("utf-8", "replace")}
        parsed = urlparse(self.path)
        self.state.setdefault("calls", []).append(
            ("POST", parsed.path, body, self.headers.get("Authorization"))
        )
        if parsed.path.endswith("/take-phone") or parsed.path.endswith(
            "/take-reusable-phone"
        ):
            self._send(json.dumps({"item": {"id": "abc123", "phone": "447700900123"}}))
        elif parsed.path.endswith("/fetch-code"):
            self._send(json.dumps({"code": "654321"}))
        elif parsed.path.endswith("/release"):
            self._send(json.dumps({"ok": True}))
        else:
            self._send(json.dumps({"error": "unknown path"}), 404)


class PhoneHelpersTest(unittest.TestCase):
    def test_detects_phone_prompt_by_url(self):
        self.assertTrue(
            is_phone_prompt(
                "https://auth.openai.com/phone-verification", "任何内容"
            )
        )
        self.assertTrue(
            is_phone_prompt("https://auth.openai.com/add-phone?x=1", "")
        )

    def test_detects_phone_prompt_by_body(self):
        self.assertTrue(
            is_phone_prompt("https://auth.openai.com/x", "Verify your phone number")
        )
        self.assertTrue(is_phone_prompt("https://auth.openai.com/x", "请输入手机号"))
        self.assertFalse(
            is_phone_prompt(
                "https://auth.openai.com/codex/device", "使用你的设备代码"
            )
        )
        self.assertFalse(is_phone_prompt("https://chatgpt.com/", "今天想聊点什么"))

    def test_login_landing_page_is_not_a_phone_prompt(self):
        # The ChatGPT login page offers "使用手机号继续" as a login method; the
        # driver must not treat that as phone verification (it would buy a
        # number before typing the email/password).
        body = "登录或注册 使用 Google 继续 使用 Apple 继续 使用手机号继续 或 电子邮箱地址 继续"
        self.assertFalse(is_phone_prompt("https://chatgpt.com/auth/login", body))
        self.assertFalse(is_phone_prompt("https://auth.openai.com/log-in", body))
        # A real add-phone URL still wins.
        self.assertTrue(is_phone_prompt("https://auth.openai.com/add-phone", body))

    def test_detects_sms_unavailable(self):
        self.assertTrue(
            is_sms_unavailable("我们无法向该电话号码发送短信，因此已切换为 WhatsApp。")
        )
        self.assertTrue(
            is_sms_unavailable("We couldn't send a text message; switched to WhatsApp")
        )
        self.assertFalse(is_sms_unavailable("验证码已发送，请查看短信"))

    def test_detects_whatsapp_code_page(self):
        self.assertTrue(
            code_page_uses_whatsapp(
                "输入我们刚刚通过 WhatsApp 发送到 +44 7447 415211 的验证码。"
            )
        )
        self.assertTrue(
            code_page_uses_whatsapp("Enter the code we sent to your WhatsApp")
        )
        self.assertFalse(
            code_page_uses_whatsapp("输入我们刚刚通过短信发送到 +44 7447 415211 的验证码。")
        )
        self.assertFalse(code_page_uses_whatsapp(""))

    def test_detects_phone_suspended(self):
        self.assertTrue(is_phone_suspended("此电话号码已关联到一个被暂停使用的账户。"))
        self.assertTrue(is_phone_suspended("Auth login details\nerror_code: phone_suspended"))
        self.assertTrue(is_phone_suspended("This phone number is associated with a suspended account."))
        self.assertFalse(is_phone_suspended("请输入手机号"))
        self.assertTrue(
            is_phone_prompt(
                "https://auth.openai.com/error",
                "糟糕，出错了！\n此电话号码已关联到一个被暂停使用的账户\nerror_code: phone_suspended",
            )
        )

    def test_detects_http_error_page(self):
        self.assertTrue(
            is_http_error_page(
                "该网页无法正常运作\nauth.openai.com 目前无法处理此请求。\nHTTP ERROR 500"
            )
        )
        self.assertTrue(
            is_http_error_page("This page isn’t working\nHTTP ERROR 502")
        )
        self.assertFalse(is_http_error_page("验证你的手机号\n继续"))

    def test_phone_e164_and_mask(self):
        self.assertEqual(phone_e164("44 7700-900123"), "+447700900123")
        self.assertEqual(phone_e164(""), "")
        self.assertEqual(mask_phone("447700900123"), "+44****0123")
        self.assertEqual(mask_phone(""), "")


class SmsProviderTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        FakeProviderHandler.state = {}
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), FakeProviderHandler)
        cls.port = cls.server.server_address[1]
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def setUp(self):
        FakeProviderHandler.state = {}
        self.tmp = tempfile.TemporaryDirectory()
        env = {key: "" for key in SMS_ENV_KEYS}
        env["CODEX_SWITCHER_DATA"] = str(Path(self.tmp.name) / "data")
        env.update(
            {
                "CODEX_SWITCHER_SMS_CODE_WAIT": "5",
                "CODEX_SWITCHER_SMS_POLL_INTERVAL": "1",
                "CODEX_SWITCHER_SMS_REQUEST_TIMEOUT": "5",
                "CODEX_SWITCHER_SMS_API_BASE": f"http://127.0.0.1:{self.port}/grizzly",
                "CODEX_SWITCHER_SMS_API_KEY": "test-key",
                "CODEX_SWITCHER_SMSBOWER_API_BASE": f"http://127.0.0.1:{self.port}/bower",
                "CODEX_SWITCHER_SMSBOWER_API_KEY": "bower-key",
                "CODEX_SWITCHER_L_API_BASE": f"http://127.0.0.1:{self.port}",
                "CODEX_SWITCHER_L_ADMIN_AUTH_CODE": "admin-token",
                "CODEX_SWITCHER_H_API_BASE": f"http://127.0.0.1:{self.port}",
                "CODEX_SWITCHER_H_ADMIN_AUTH_CODE": "admin-token",
            }
        )
        self.env = mock.patch.dict(os.environ, env, clear=False)
        self.env.start()
        self.delay = mock.patch.object(sms, "MIN_CANCEL_DELAY", 0)
        self.delay.start()

    def tearDown(self):
        self.delay.stop()
        self.env.stop()
        settings.reset_cache()
        self.tmp.cleanup()

    def test_disabled_without_provider(self):
        self.assertFalse(sms.enabled())
        with self.assertRaises(sms.SmsError) as ctx:
            sms.acquire_number()
        self.assertEqual(ctx.exception.code, "not_configured")

    def test_grizzly_acquire_wait_complete_cancel(self):
        with mock.patch.dict(
            os.environ, {"CODEX_SWITCHER_SMS_PROVIDER": "grizzly"}, clear=False
        ):
            activation_id, phone = sms.acquire_number()
            self.assertEqual(activation_id, "777")
            self.assertEqual(phone, "447700900123")
            self.assertEqual(sms.wait_for_code(activation_id, timeout=3), "123456")
            sms.complete(activation_id)
            statuses = [
                call[2].get("status")
                for call in FakeProviderHandler.state["calls"]
                if call[0] == "GET" and call[2].get("action") == "setStatus"
            ]
            self.assertIn("6", statuses)

            activation_id, _ = sms.acquire_number()
            sms.cancel(activation_id, background=False)
            statuses = [
                call[2].get("status")
                for call in FakeProviderHandler.state["calls"]
                if call[0] == "GET" and call[2].get("action") == "setStatus"
            ]
            self.assertIn("8", statuses)

    def test_browser_user_agent_is_sent(self):
        # Cloudflare in front of GrizzlySMS 403s the urllib default UA.
        with mock.patch.dict(
            os.environ, {"CODEX_SWITCHER_SMS_PROVIDER": "grizzly"}, clear=False
        ):
            sms.acquire_number()
        self.assertIn("Mozilla/5.0", FakeProviderHandler.state["last_ua"])

    def test_grizzly_balance_is_reported(self):
        with mock.patch.dict(
            os.environ, {"CODEX_SWITCHER_SMS_PROVIDER": "grizzly"}, clear=False
        ):
            FakeProviderHandler.state["balance"] = "ACCESS_BALANCE:2.45"
            balance = sms.balance(force=True)
            self.assertTrue(balance["ok"])
            self.assertEqual(balance["balance"], 2.45)
            self.assertEqual(balance["provider"], "grizzly")
            FakeProviderHandler.state["balance"] = "BAD_KEY"
            failed = sms.balance(force=True)
            self.assertFalse(failed["ok"])
            self.assertEqual(failed["error"], "bad_key")
            FakeProviderHandler.state["balance"] = "ACCESS_BALANCE:2.45"

    def test_activations_and_last_code_are_visible(self):
        with mock.patch.dict(
            os.environ, {"CODEX_SWITCHER_SMS_PROVIDER": "grizzly"}, clear=False
        ):
            activation_id, phone = sms.acquire_number()
            items = sms.activations()
            entry = next(
                item for item in items if item["activation_id"] == activation_id
            )
            self.assertEqual(entry["phone"], phone)
            self.assertEqual(entry["provider"], "grizzly")
            self.assertGreaterEqual(entry["age_seconds"], 0)
            self.assertEqual(sms.wait_for_code(activation_id, timeout=3), "123456")
            last = sms.last_code()
            self.assertEqual(last["code"], "123456")
            self.assertEqual(last["activation_id"], activation_id)
            messages = [event["message"] for event in sms.recent_events(50)]
            self.assertTrue(any("验证码" in message for message in messages))

    def test_balance_without_provider(self):
        with mock.patch.dict(os.environ, {"CODEX_SWITCHER_SMS_PROVIDER": ""}, clear=False):
            payload = sms.balance(force=True)
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["error"], "not_configured")

    def test_grizzly_error_mapping(self):
        with mock.patch.dict(
            os.environ, {"CODEX_SWITCHER_SMS_PROVIDER": "grizzly"}, clear=False
        ):
            FakeProviderHandler.state["get_number"] = "NO_BALANCE"
            with self.assertRaises(sms.SmsNoBalance):
                sms.acquire_number()
            FakeProviderHandler.state["get_number"] = "NO_NUMBERS"
            with self.assertRaises(sms.SmsNoNumbers):
                sms.acquire_number()

    def test_grizzly_code_timeout(self):
        with mock.patch.dict(
            os.environ, {"CODEX_SWITCHER_SMS_PROVIDER": "grizzly"}, clear=False
        ):
            FakeProviderHandler.state["get_status"] = "STATUS_WAIT_CODE"
            with self.assertRaises(sms.SmsTimeout):
                sms.wait_for_code("777", timeout=1, poll_interval=1)

    def test_wait_for_code_invokes_on_wait_callback(self):
        seen = []
        with mock.patch.dict(
            os.environ, {"CODEX_SWITCHER_SMS_PROVIDER": "grizzly"}, clear=False
        ):
            FakeProviderHandler.state["get_status"] = "STATUS_WAIT_CODE"
            with self.assertRaises(sms.SmsTimeout):
                sms.wait_for_code(
                    "777",
                    timeout=1,
                    poll_interval=1,
                    on_wait=lambda elapsed, total: seen.append((elapsed, total)),
                )
        self.assertTrue(seen)
        self.assertEqual(seen[0][1], 1)
        self.assertGreaterEqual(seen[0][0], 0.0)

    def test_grizzly_wait_honours_stop_event(self):
        with mock.patch.dict(
            os.environ, {"CODEX_SWITCHER_SMS_PROVIDER": "grizzly"}, clear=False
        ):
            stop = threading.Event()
            stop.set()
            with self.assertRaises(sms.SmsError) as ctx:
                sms.wait_for_code("777", timeout=3, poll_interval=1, stop_event=stop)
            self.assertEqual(ctx.exception.code, "cancelled")

    def test_l_provider_flow(self):
        with mock.patch.dict(
            os.environ, {"CODEX_SWITCHER_SMS_PROVIDER": "l"}, clear=False
        ):
            activation_id, phone = sms.acquire_number()
            self.assertEqual(activation_id, "abc123")
            self.assertEqual(phone, "447700900123")
            self.assertEqual(sms.wait_for_code(activation_id, timeout=3), "654321")
            sms.cancel(activation_id, background=False)

            calls = FakeProviderHandler.state["calls"]
            paths = [call[1] for call in calls if call[0] == "POST"]
            self.assertIn("/api/admin/l/take-phone", paths)
            self.assertIn("/api/admin/l/fetch-code", paths)
            self.assertIn("/api/admin/l/release", paths)
            for call in calls:
                if call[0] == "POST":
                    self.assertEqual(call[3], "Bearer admin-token")

    def test_l_provider_requires_token(self):
        with mock.patch.dict(
            os.environ,
            {
                "CODEX_SWITCHER_SMS_PROVIDER": "l",
                "CODEX_SWITCHER_L_ADMIN_AUTH_CODE": "",
                "L_ADMIN_AUTH_CODE": "",
            },
            clear=False,
        ):
            with self.assertRaises(sms.SmsError) as ctx:
                sms.acquire_number()
            self.assertEqual(ctx.exception.code, "not_configured")

    def test_h_provider_uses_reusable_endpoint_by_default(self):
        with mock.patch.dict(
            os.environ, {"CODEX_SWITCHER_SMS_PROVIDER": "h"}, clear=False
        ):
            activation_id, _ = sms.acquire_number()
            self.assertEqual(activation_id, "abc123")
            paths = [
                call[1]
                for call in FakeProviderHandler.state["calls"]
                if call[0] == "POST"
            ]
            self.assertIn("/api/admin/h/take-reusable-phone", paths)

    def test_smsbower_flow(self):
        with mock.patch.dict(
            os.environ, {"CODEX_SWITCHER_SMS_PROVIDER": "smsbower"}, clear=False
        ):
            activation_id, phone = sms.acquire_number()
            self.assertEqual(activation_id, "777")
            self.assertEqual(phone, "447700900123")
            self.assertEqual(sms.wait_for_code(activation_id, timeout=3), "123456")

    def manual_order(self, name="grizzly"):
        os.environ["CODEX_SWITCHER_SMS_PROVIDER"] = name
        self.gate = ActivityGate()
        manager = ManualSms(self.gate)
        self.addCleanup(manager.close)
        return manager

    def wait_state(self, manager, state, timeout=3):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            result = manager.snapshot()
            if result["state"] == state:
                return result
            time.sleep(0.01)
        self.fail(f"expected {state}, got {manager.snapshot()['state']}")

    def test_manual_order_is_private_and_cleared_without_rebuying(self):
        prior = sms.last_code(), sms.activations(), sms.recent_events()
        for name, expected in [("grizzly", "123456"), ("smsbower", "123456"), ("l", "654321"), ("h", "654321")]:
            with self.subTest(name=name):
                manager = self.manual_order(name)
                FakeProviderHandler.state.clear()
                idle = manager.snapshot()
                self.assertEqual(manager.snapshot(), idle)
                self.assertFalse(FakeProviderHandler.state.get("calls"))
                self.assertTrue(idle["configured"])
                manager.change("acquire", idle["revision"])
                receipt = self.wait_state(manager, "received")
                self.assertEqual(receipt["phone"], "447700900123")
                self.assertEqual(receipt["code"], expected)
                self.assertNotIn("activation_id", receipt)
                self.assertNotIn("key", json.dumps(receipt))
                self.assertNotIn("admin-token", json.dumps(receipt))
                self.assertEqual(manager.snapshot()["code"], expected)
                if name in ("grizzly", "smsbower"):
                    calls = [call[2] for call in FakeProviderHandler.state["calls"]]
                    self.assertEqual([c["action"] for c in calls], ["getNumber", "getStatus", "setStatus"])
                    self.assertEqual(calls[-1]["status"], "6")
                cleared = manager.change("clear", receipt["revision"])
                self.assertEqual((cleared["state"], cleared["phone"], cleared["code"]), ("idle", "", ""))
                with self.assertRaises(sms.SmsError):
                    manager.change("acquire", idle["revision"])
        self.assertEqual((sms.last_code(), sms.recent_events()), (prior[0], prior[2]))
        self.assertEqual([o["activation_id"] for o in sms.activations()], [o["activation_id"] for o in prior[1]])

    def test_manual_release_is_single_and_bound_to_original_provider(self):
        manager = self.manual_order()
        FakeProviderHandler.state["get_status"] = "STATUS_WAIT_CODE"
        revision = manager.snapshot()["revision"]

        def buy(_):
            try:
                return manager.change("acquire", revision)["state"]
            except sms.SmsError as exc:
                return exc.code

        with ThreadPoolExecutor(4) as pool:
            states = list(pool.map(buy, range(4)))
        self.assertEqual(states.count("acquiring"), 1)
        self.assertEqual(states.count("stale_order"), 3)
        waiting = self.wait_state(manager, "waiting")
        self.assertIn("手动取号", self.gate.block())
        os.environ["CODEX_SWITCHER_SMS_PROVIDER"] = "l"
        os.environ["CODEX_SWITCHER_SMS_API_KEY"] = "different-key"
        self.assertEqual(manager.snapshot()["provider"], "grizzly")
        manager.change("release", waiting["revision"])
        with self.assertRaises(sms.SmsError):
            manager.change("release", waiting["revision"])
        done = self.wait_state(manager, "released")
        self.assertEqual(done["phone"], "")
        calls = FakeProviderHandler.state["calls"]
        self.assertEqual(sum(call[2].get("action") == "getNumber" for call in calls), 1)
        self.assertEqual(calls[-1][2], {"api_key": "test-key", "action": "setStatus", "status": "8", "id": "777"})
        self.assertEqual(manager.change("clear", done["revision"])["provider"], "l")

    def test_manual_rejects_old_price_and_missing_key_before_charging(self):
        manager = self.manual_order()
        idle = manager.snapshot()
        os.environ["CODEX_SWITCHER_SMS_MAX_PRICE"] = "1.23"
        with self.assertRaises(sms.SmsError) as stale:
            manager.change("acquire", idle["revision"])
        self.assertEqual(stale.exception.code, "stale_order")
        os.environ["CODEX_SWITCHER_SMS_API_KEY"] = ""
        idle = manager.snapshot()
        self.assertFalse(idle["configured"])
        with self.assertRaises(sms.SmsError):
            manager.change("acquire", idle["revision"])
        self.assertFalse(FakeProviderHandler.state.get("calls"))

    def test_manual_retry_after_read_error_only_polls_the_original_order(self):
        manager = self.manual_order()
        with mock.patch.object(sms.SmsClient, "poll", side_effect=[OSError("secret"), "001234"]) as poll, \
                mock.patch.object(config, "sms_poll_interval", return_value=0.1):
            manager.change("acquire", manager.snapshot()["revision"])
            result = self.wait_state(manager, "received")
            self.assertEqual(result["code"], "001234")
            self.assertEqual(result["message"], "")
            self.assertEqual(poll.call_args_list, [mock.call("777"), mock.call("777")])
            self.assertEqual([c[2]["action"] for c in FakeProviderHandler.state["calls"]], ["getNumber", "setStatus"])

    def test_manual_code_arriving_during_release_is_preserved(self):
        manager = self.manual_order()
        started, resume = threading.Event(), threading.Event()

        def pending(order):
            started.set()
            resume.wait(timeout=2)
            return "000123"

        with mock.patch.object(sms.SmsClient, "poll", side_effect=pending):
            manager.change("acquire", manager.snapshot()["revision"])
            self.assertTrue(started.wait(2))
            manager.change("release", manager.snapshot()["revision"])
            resume.set()
            result = self.wait_state(manager, "received")
            self.assertEqual(result["code"], "000123")
            self.assertEqual([c[2]["status"] for c in FakeProviderHandler.state["calls"] if "status" in c[2]], ["6"])

    def test_manual_timeout_honours_grizzly_delay_and_expires_result(self):
        manager = self.manual_order()
        FakeProviderHandler.state["get_status"] = "STATUS_WAIT_CODE"
        with mock.patch.object(config, "sms_code_wait", return_value=0.05), \
                mock.patch.object(sms, "MIN_CANCEL_DELAY", 0.25), \
                mock.patch("codex_switcher.manual_sms.RESULT_SECONDS", 0.2):
            manager.change("acquire", manager.snapshot()["revision"])
            pending = self.wait_state(manager, "releasing")
            self.assertGreater(pending["remaining"], 0)
            self.assertFalse(any(c[2].get("status") for c in FakeProviderHandler.state["calls"]))
            result = self.wait_state(manager, "released")
            self.assertIn("超时", result["message"])
            self.assertEqual(FakeProviderHandler.state["calls"][-1][2]["status"], "8")
            self.wait_state(manager, "idle")

    def test_manual_unknown_purchase_and_release_errors_are_redacted(self):
        manager = self.manual_order()
        with mock.patch.object(sms.SmsClient, "take", side_effect=TimeoutError("PRIVATE-SECRET")) as buy:
            manager.change("acquire", manager.snapshot()["revision"])
            result = self.wait_state(manager, "failed")
            self.assertIn("核对订单", result["message"])
            self.assertNotIn("PRIVATE", json.dumps(result))
            buy.assert_called_once()
        idle = manager.change("clear", result["revision"])
        FakeProviderHandler.state["get_status"] = "STATUS_WAIT_CODE"
        with mock.patch.object(sms.SmsClient, "release", side_effect=ValueError("PRIVATE-SECRET")):
            manager.change("acquire", idle["revision"])
            manager.change("release", self.wait_state(manager, "waiting")["revision"])
            error = self.wait_state(manager, "failed")
            self.assertIn("未确认", error["message"])
            self.assertNotIn("PRIVATE", json.dumps(error))

    def test_public_config_hides_secrets(self):
        with mock.patch.dict(
            os.environ, {"CODEX_SWITCHER_SMS_PROVIDER": "grizzly"}, clear=False
        ):
            payload = config.public_config()
        self.assertTrue(payload["sms_enabled"])
        self.assertEqual(payload["sms_provider"], "grizzly")
        self.assertNotIn("test-key", json.dumps(payload))


class _FakePhonePage:
    def __init__(
        self,
        *,
        stage="phone",
        on_code_submit=None,
        on_phone_submit=None,
        on_reload=None,
        on_goto=None,
    ):
        self.stage = stage
        self.url = "https://auth.openai.com/phone-verification"
        self.on_code_submit = on_code_submit
        self.on_phone_submit = on_phone_submit
        self.on_reload = on_reload
        self.on_goto = on_goto
        self.filled_phones = []
        self.filled_codes = []
        self.goto_urls = []
        self.reload_calls = 0
        self.go_back_calls = 0
        self.closed = False

    def is_closed(self):
        return self.closed

    def wait_for_timeout(self, ms):
        pass

    def reload(self, **kwargs):
        self.reload_calls += 1
        if self.on_reload:
            self.on_reload(self)

    def go_back(self, **kwargs):
        self.go_back_calls += 1

    def evaluate(self, script, arg=None):
        if "const buttons" in script and self.stage == "chooser":
            self.stage = "phone"
            self.url = "https://auth.openai.com/phone-verification"
            return True
        return False


class PhoneSuspendedRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.driver = PlaywrightDriver(self.root / "profile")
        self.session = LoginSession("sms-rec", "a@example.com", self.root / "session")

    def _run_with_fake_page(self, page, *, max_retries=3, acquire_side_effect=None):
        acquire_list = acquire_side_effect or [("act1", "447700900001"), ("act2", "447700900002")]

        def fake_body(p):
            if p.stage == "phone":
                return "验证你的手机号\n继续"
            if p.stage == "code":
                return "输入短信验证码\n继续"
            if p.stage == "suspended":
                return (
                    "糟糕，出错了！\n"
                    "此电话号码已关联到一个被暂停使用的账户。\n"
                    "error_code: phone_suspended"
                )
            if p.stage == "chooser":
                return "选择账户\na@example.com"
            return "使用你的设备代码"

        def fake_goto(p, url, sess=None):
            p.goto_urls.append(url)
            p.url = url
            p.stage = "chooser"

        def fake_fill_phone(p, digits):
            p.filled_phones.append(digits)
            return True

        def fake_fill_code(p, code):
            p.filled_codes.append(code)
            return True

        def fake_click_continue(p):
            if p.stage == "phone":
                if p.on_phone_submit:
                    p.on_phone_submit(p)
                else:
                    p.stage = "code"
                return True
            if p.stage == "code":
                if p.on_code_submit:
                    p.on_code_submit(p)
                else:
                    p.stage = "done"
                    p.url = "https://auth.openai.com/deviceauth/callback"
                return True
            return False

        with mock.patch("codex_switcher.login.sms_client.enabled", return_value=True), \
                mock.patch("codex_switcher.login.config.sms_max_retries", return_value=max_retries), \
                mock.patch("codex_switcher.login.sms_client.acquire_number", side_effect=acquire_list) as acquire, \
                mock.patch("codex_switcher.login.sms_client.wait_for_code", return_value="123456"), \
                mock.patch("codex_switcher.login.sms_client.complete") as complete, \
                mock.patch("codex_switcher.login.sms_client.cancel") as cancel, \
                mock.patch.object(self.driver, "_ensure_visible"), \
                mock.patch.object(self.driver, "_goto", side_effect=fake_goto), \
                mock.patch.object(self.driver, "_body_text", side_effect=fake_body), \
                mock.patch.object(self.driver, "_select_sms_channel"), \
                mock.patch.object(self.driver, "_phone_input_visible", side_effect=lambda p: p.stage == "phone"), \
                mock.patch.object(self.driver, "_wait_phone_input", side_effect=lambda p, timeout=10: p.stage == "phone"), \
                mock.patch.object(self.driver, "_has_visible_phone_code_input", side_effect=lambda p: p.stage == "code"), \
                mock.patch.object(self.driver, "_wait_phone_code_page", side_effect=lambda p, timeout=30, previous_error="": p.stage == "code"), \
                mock.patch.object(self.driver, "_fill_phone", side_effect=fake_fill_phone), \
                mock.patch.object(self.driver, "_fill_phone_code", side_effect=fake_fill_code), \
                mock.patch.object(self.driver, "_click_continue", side_effect=fake_click_continue):
            res = self.driver._handle_phone_verification(
                page,
                self.session,
                email=self.session.email,
                restart_url="https://auth.openai.com/codex/device",
            )
            return res, acquire, complete, cancel

    def test_phone_suspended_after_code_recovers_and_retries_new_number(self):
        attempts = {"code": 0}
        def on_code(p):
            attempts["code"] += 1
            if attempts["code"] == 1:
                p.stage = "suspended"
            else:
                p.stage = "done"
                p.url = "https://auth.openai.com/deviceauth/callback"

        page = _FakePhonePage(stage="phone", on_code_submit=on_code)
        res, acquire, complete, cancel = self._run_with_fake_page(page)
        self.assertTrue(res)
        self.assertEqual(acquire.call_count, 2)
        self.assertEqual(page.filled_phones, ["447700900001", "447700900002"])
        self.assertEqual(page.goto_urls, ["https://auth.openai.com/codex/device"])
        complete.assert_has_calls([mock.call("act1"), mock.call("act2")])
        cancel.assert_not_called()

    def test_phone_suspended_before_code_cancels_number_recovers_and_retries(self):
        attempts = {"phone": 0}
        def on_phone(p):
            attempts["phone"] += 1
            p.stage = "suspended" if attempts["phone"] == 1 else "code"

        page = _FakePhonePage(stage="phone", on_phone_submit=on_phone)
        res, acquire, complete, cancel = self._run_with_fake_page(page)
        self.assertTrue(res)
        self.assertEqual(acquire.call_count, 2)
        self.assertEqual(page.goto_urls, ["https://auth.openai.com/codex/device"])
        cancel.assert_called_once_with("act1")
        complete.assert_called_once_with("act2")

    def test_phone_suspended_on_entry_recovers_before_acquiring_number(self):
        page = _FakePhonePage(stage="suspended")
        res, acquire, complete, cancel = self._run_with_fake_page(
            page, acquire_side_effect=[("act1", "447700900001")]
        )
        self.assertTrue(res)
        self.assertEqual(acquire.call_count, 1)
        self.assertEqual(page.goto_urls, ["https://auth.openai.com/codex/device"])
        complete.assert_called_once_with("act1")
        cancel.assert_not_called()

    def test_phone_suspended_exhausts_retries_cleanly(self):
        def always_suspended(p):
            p.stage = "suspended"

        page = _FakePhonePage(stage="phone", on_code_submit=always_suspended)
        with self.assertRaises(LoginError) as raised:
            self._run_with_fake_page(
                page,
                max_retries=2,
                acquire_side_effect=[("act1", "447700900001"), ("act2", "447700900002")],
            )
        self.assertEqual(raised.exception.code, "sms_failed")
        self.assertIn("phone_suspended", raised.exception.message)


class SmsTimeoutRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.driver = PlaywrightDriver(self.root / "profile")
        self.session = LoginSession("sms-to", "a@example.com", self.root / "session")

    def _run_with_fake_page(
        self,
        page,
        *,
        max_retries=10,
        acquire_side_effect=None,
        wait_side_effect=None,
        click_resend=None,
        cancel_side_effect=None,
    ):
        acquire_list = acquire_side_effect or [
            ("act1", "447700900001"),
            ("act2", "447700900002"),
            ("act3", "447700900003"),
            ("act4", "447700900004"),
        ]

        def fake_body(p):
            if p.stage == "phone":
                return "验证你的手机号\n继续"
            if p.stage == "code":
                return "查看你的手机\n输入短信验证码\n继续\n重新发送短信"
            if p.stage == "http500":
                return "该网页无法正常运作\nauth.openai.com 目前无法处理此请求。\nHTTP ERROR 500"
            if p.stage == "chooser":
                return "选择账户\na@example.com"
            return "使用你的设备代码"

        def fake_goto(p, url, sess=None):
            p.goto_urls.append(url)
            p.url = url
            if p.on_goto:
                p.on_goto(p, url)
            else:
                p.stage = "chooser"

        def fake_fill_phone(p, digits):
            p.filled_phones.append(digits)
            return True

        def fake_fill_code(p, code):
            p.filled_codes.append(code)
            return True

        def fake_click_continue(p):
            if p.stage == "phone":
                p.stage = "code"
                return True
            if p.stage == "code":
                p.stage = "done"
                p.url = "https://auth.openai.com/deviceauth/callback"
                return True
            return False

        resend_mock = (
            mock.patch.object(self.driver, "_click_resend_sms", side_effect=click_resend)
            if click_resend is not None
            else mock.patch.object(self.driver, "_click_resend_sms", return_value=True)
        )
        with mock.patch("codex_switcher.login.sms_client.enabled", return_value=True), \
                mock.patch("codex_switcher.login.config.sms_max_retries", return_value=max_retries), \
                mock.patch("codex_switcher.login.sms_client.acquire_number", side_effect=acquire_list) as acquire, \
                mock.patch("codex_switcher.login.sms_client.wait_for_code", side_effect=wait_side_effect) as wait_code, \
                mock.patch("codex_switcher.login.sms_client.complete") as complete, \
                mock.patch("codex_switcher.login.sms_client.cancel", side_effect=cancel_side_effect) as cancel, \
                resend_mock as resend, \
                mock.patch.object(self.driver, "_ensure_visible"), \
                mock.patch.object(self.driver, "_goto", side_effect=fake_goto), \
                mock.patch.object(self.driver, "_body_text", side_effect=fake_body), \
                mock.patch.object(self.driver, "_select_sms_channel"), \
                mock.patch.object(self.driver, "_phone_input_visible", side_effect=lambda p: p.stage == "phone"), \
                mock.patch.object(self.driver, "_wait_phone_input", side_effect=lambda p, timeout=10: p.stage == "phone"), \
                mock.patch.object(self.driver, "_has_visible_phone_code_input", side_effect=lambda p: p.stage == "code"), \
                mock.patch.object(self.driver, "_wait_phone_code_page", side_effect=lambda p, timeout=30, previous_error="": p.stage == "code"), \
                mock.patch.object(self.driver, "_fill_phone", side_effect=fake_fill_phone), \
                mock.patch.object(self.driver, "_fill_phone_code", side_effect=fake_fill_code), \
                mock.patch.object(self.driver, "_click_continue", side_effect=fake_click_continue):
            res = self.driver._handle_phone_verification(
                page,
                self.session,
                email=self.session.email,
                restart_url="https://auth.openai.com/codex/device",
            )
            return res, acquire, wait_code, complete, cancel, resend

    def test_sms_timeout_cancels_recovers_and_retries_with_new_number(self):
        page = _FakePhonePage(stage="phone")
        res, acquire, _, complete, cancel, _ = self._run_with_fake_page(
            page,
            wait_side_effect=[sms.SmsTimeout("timeout"), "654321"],
        )
        self.assertTrue(res)
        self.assertEqual(acquire.call_count, 2)
        self.assertEqual(page.filled_phones, ["447700900001", "447700900002"])
        self.assertEqual(page.filled_codes, ["654321"])
        self.assertEqual(page.goto_urls, ["https://auth.openai.com/codex/device"])
        cancel.assert_called_once_with("act1")
        complete.assert_called_once_with("act2")

    def test_sms_timeout_stops_after_timeout_limit_and_raises_sms_timeout(self):
        page = _FakePhonePage(stage="phone")
        cancelled = []
        with self.assertRaises(LoginError) as raised:
            self._run_with_fake_page(
                page,
                max_retries=10,
                cancel_side_effect=cancelled.append,
                wait_side_effect=[
                    sms.SmsTimeout("timeout 1"),
                    sms.SmsTimeout("timeout 2"),
                    sms.SmsTimeout("timeout 3"),
                    "999999",
                ],
            )
        self.assertEqual(raised.exception.code, "sms_timeout")
        self.assertEqual(
            len(page.filled_phones),
            PlaywrightDriver.SMS_TIMEOUT_MAX_RETRIES,
        )
        self.assertEqual(cancelled, ["act1", "act2", "act3"])

    def test_sms_resend_clicked_once_mid_wait(self):
        page = _FakePhonePage(stage="phone")

        def wait_with_callbacks(activation_id, stop_event=None, on_wait=None):
            on_wait(46.0, 120)
            on_wait(55.0, 120)
            return "654321"

        res, _, _, complete, cancel, resend = self._run_with_fake_page(
            page,
            wait_side_effect=wait_with_callbacks,
        )
        self.assertTrue(res)
        resend.assert_called_once_with(page)
        complete.assert_called_once_with("act1")
        cancel.assert_not_called()

    def test_sms_timeout_on_entry_recovers_and_retries(self):
        page = _FakePhonePage(stage="code")
        self.session.sms_activation_id = "act0"
        self.session.sms_number = "447700900000"
        res, acquire, _, complete, cancel, _ = self._run_with_fake_page(
            page,
            wait_side_effect=[sms.SmsTimeout("timeout 0"), "654321"],
        )
        self.assertTrue(res)
        cancel.assert_called_once_with("act0")
        self.assertEqual(acquire.call_count, 1)
        self.assertEqual(page.goto_urls, ["https://auth.openai.com/codex/device"])
        complete.assert_called_once_with("act1")

    def test_http_500_on_phone_entry_reloads_and_recovers(self):
        page = _FakePhonePage(stage="http500")
        res, acquire, _, complete, cancel, _ = self._run_with_fake_page(
            page,
            acquire_side_effect=[("act1", "447700900001")],
            wait_side_effect=["654321"],
        )
        self.assertTrue(res)
        self.assertEqual(acquire.call_count, 1)
        self.assertEqual(page.goto_urls, ["https://auth.openai.com/codex/device"])
        complete.assert_called_once_with("act1")
        cancel.assert_not_called()

    def test_http_500_during_recovery_reloads_and_recovers(self):
        def on_goto(p, url):
            p.stage = "http500"
            p.url = "https://auth.openai.com/phone-verification"

        def on_reload(p):
            p.stage = "phone"
            p.url = "https://auth.openai.com/phone-verification"

        page = _FakePhonePage(stage="phone", on_goto=on_goto, on_reload=on_reload)
        res, acquire, _, complete, cancel, _ = self._run_with_fake_page(
            page,
            wait_side_effect=[sms.SmsTimeout("timeout"), "654321"],
        )
        self.assertTrue(res)
        self.assertEqual(page.reload_calls, 1)
        self.assertEqual(page.go_back_calls, 0)
        self.assertEqual(acquire.call_count, 2)
        cancel.assert_called_once_with("act1")
        complete.assert_called_once_with("act2")

    def test_wait_phone_code_page_aborts_on_http_500_and_waits_past_stale_error(self):
        page = _FakePhonePage(stage="http500")
        with mock.patch.object(
            self.driver,
            "_body_text",
            return_value="该网页无法正常运作\nauth.openai.com 目前无法处理此请求。\nHTTP ERROR 500",
        ), mock.patch.object(self.driver, "_has_visible_phone_code_input", return_value=False):
            self.assertFalse(self.driver._wait_phone_code_page(page, timeout=5))

        calls = {"n": 0}

        def has_code(_page):
            calls["n"] += 1
            return calls["n"] >= 2

        with mock.patch.object(self.driver, "_has_visible_phone_code_input", side_effect=has_code), \
                mock.patch.object(self.driver, "_body_text", return_value="请稍候"), \
                mock.patch.object(self.driver, "_code_page_via_whatsapp", return_value=False), \
                mock.patch.object(self.driver, "_phone_error_text", return_value="该号码无法使用"):
            self.assertTrue(
                self.driver._wait_phone_code_page(
                    page, timeout=5, previous_error="该号码无法使用"
                )
            )


if __name__ == "__main__":
    unittest.main()
