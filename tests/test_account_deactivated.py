"""Tests for OpenAI account_deactivated detection across login, store, quota, and auto-switch."""

from __future__ import annotations

import base64
import io
import json
import os
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock
from urllib.error import HTTPError

from codex_switcher import quota
from codex_switcher.auto_switch import AutoSwitchMonitor
from codex_switcher.login import (
    LoginError,
    LoginManager,
    LoginSession,
    PlaywrightDriver,
    _is_totp_step,
    is_account_deactivated,
    is_phone_suspended,
)
from codex_switcher.login_diagnostics import device_failure
from codex_switcher.store import AccountStore
from test_login import FAKE_CLI


def _auth_bytes(email: str = "banned@example.com", workspace: str = "acct-1", plan: str = "plus") -> bytes:
    claims = {
        "email": email,
        "exp": 4102444800,
        "https://api.openai.com/auth": {
            "chatgpt_user_id": "user-1",
            "chatgpt_account_id": workspace,
            "chatgpt_plan_type": plan,
        },
    }
    payload = base64.urlsafe_b64encode(json.dumps(claims).encode("utf-8")).decode("ascii").rstrip("=")
    jwt = f"x.{payload}.y"
    return json.dumps(
        {
            "auth_mode": "chatgpt",
            "tokens": {
                "access_token": "fixture-access-token",
                "id_token": jwt,
                "account_id": workspace,
            },
        }
    ).encode("utf-8")


class _FakeLocator:
    def __init__(self, visible: bool = False, enabled: bool = False):
        self._visible = visible
        self._enabled = enabled
        self.first = self

    def count(self) -> int:
        return 1 if self._visible else 0

    def is_visible(self) -> bool:
        return self._visible

    def is_enabled(self) -> bool:
        return self._enabled

    def nth(self, _index: int):
        return self


class _DeactivatedPage:
    def __init__(self, url: str, body: str):
        self.url = url
        self._body = body
        self.clicked_texts: list[str] = []
        self.waits: list[int] = []
        self.closed = False

    def is_closed(self) -> bool:
        return self.closed

    def goto(self, _url: str, **_kwargs):
        pass

    def wait_for_load_state(self, *_args, **_kwargs):
        pass

    def wait_for_timeout(self, ms: int):
        self.waits.append(ms)

    def bring_to_front(self):
        pass

    def evaluate(self, script: str, arg=None):
        if "visibilityState" in script:
            return True
        if "document.body" in script:
            return self._body
        if "querySelectorAll('button" in script and isinstance(arg, str):
            self.clicked_texts.append(arg)
            return {"ok": True}
        return "other"

    def locator(self, _selector: str):
        return _FakeLocator(visible=False, enabled=False)


class DeactivatedMarkerTests(unittest.TestCase):
    SCREENSHOT_BODY = (
        "身份验证错误\n"
        "你没有账户，因为该账户已被删除或停用。如果你认为这是错误，请通过我们的帮助中心 help.openai.com 联系我们。\n"
        "重试\n"
        "诊断信息\n"
        "Auth login details\n"
        "request_id: 422dfc32-5f15-4fd4-9c30-a7b5113330cd\n"
        "error_code: account_deactivated\n"
        "复制诊断信息"
    )

    def test_detects_chinese_english_and_error_codes(self):
        self.assertTrue(is_account_deactivated(self.SCREENSHOT_BODY))
        self.assertTrue(is_account_deactivated("你没有账户，因为该账户已被删除或停\n用。"))
        self.assertTrue(
            is_account_deactivated(
                "Authentication error\nYou do not have an account because it has\nbeen deleted or deactivated."
            )
        )
        self.assertTrue(is_account_deactivated("error_code: account_deactivated"))
        self.assertTrue(is_account_deactivated("error_code: account_deleted"))
        self.assertTrue(is_account_deactivated("error_code: user_deactivated"))

    def test_does_not_confuse_phone_suspended_or_generic_pages(self):
        phone_suspended_body = (
            "糟糕，出错了！\n"
            "此电话号码已关联到一个被暂停使用的账户。如果这一情况有误，请通过我们的帮助中心联系我们。\n"
            "error_code: phone_suspended"
        )
        self.assertTrue(is_phone_suspended(phone_suspended_body))
        self.assertFalse(is_account_deactivated(phone_suspended_body))
        self.assertFalse(is_account_deactivated("身份验证错误\n请重试"))
        self.assertFalse(is_account_deactivated("查看你的身份验证器应用\n输入 6 位代码"))

    def test_mfa_challenge_url_with_deactivated_body_is_not_totp_step(self):
        url = "https://auth.openai.com/mfa-challenge/6b1a9c18322c8191af77eb1576b4572d"
        self.assertFalse(_is_totp_step(url, self.SCREENSHOT_BODY, self.SCREENSHOT_BODY.replace("\n", "")))
        self.assertTrue(_is_totp_step(url, "查看你的身份验证器应用", "查看你的身份验证器应用"))

    def test_cli_device_failure_detects_account_deactivated(self):
        self.assertEqual(device_failure("error_code: account_deactivated"), "account_deactivated")
        self.assertEqual(device_failure("Error logging in: user_deactivated"), "account_deactivated")


class PlaywrightDeactivatedFlowTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.driver = PlaywrightDriver(self.root / "profile")
        self.session = LoginSession("abcdef123456", "banned@example.com", self.root / "session")
        self.session.codex_home.mkdir(parents=True, exist_ok=True)
        self.page = _DeactivatedPage(
            "https://auth.openai.com/mfa-challenge/6b1a9c18322c8191af77eb1576b4572d",
            DeactivatedMarkerTests.SCREENSHOT_BODY,
        )

    def test_retry_error_page_never_clicks_retry_on_deactivated_page(self):
        self.assertFalse(self.driver._retry_error_page(self.page))
        self.assertEqual(self.page.clicked_texts, [])

    def test_ensure_target_account_fails_fast_without_manual_wait(self):
        with mock.patch.object(self.driver, "_get_chatgpt_email", return_value=None), \
                mock.patch.object(self.driver, "_wait_manual_signin") as manual_wait:
            with self.assertRaises(LoginError) as ctx:
                self.driver._ensure_target_account(self.page, "banned@example.com", "pw", "JBSWY3DPEHPK3PXP", self.session)
        self.assertEqual(ctx.exception.code, "account_deactivated")
        manual_wait.assert_not_called()

    def test_signin_or_manual_and_complete_login_never_fallback_to_manual(self):
        with mock.patch.object(self.driver, "_get_chatgpt_email", return_value=None), \
                mock.patch.object(self.driver, "_wait_manual_signin") as manual_wait:
            with self.assertRaises(LoginError) as ctx:
                self.driver._signin_or_manual(self.page, "banned@example.com", "pw", "", self.session)
        self.assertEqual(ctx.exception.code, "account_deactivated")
        manual_wait.assert_not_called()

        self.session.login_method = "browser"
        with mock.patch.object(self.driver, "_start"), mock.patch.object(self.driver, "_close"), \
                mock.patch.object(self.driver, "_page", self.page), \
                mock.patch.object(self.driver, "_get_chatgpt_email", return_value=None), \
                mock.patch.object(self.driver, "_wait_manual_signin") as browser_manual:
            with self.assertRaises(LoginError) as ctx:
                self.driver.complete_login(
                    email="banned@example.com",
                    password="pw",
                    totp="",
                    device_url="https://auth.openai.com/oauth/authorize",
                    device_code="",
                    session=self.session,
                )
        self.assertEqual(ctx.exception.code, "account_deactivated")
        browser_manual.assert_not_called()

    def test_wait_after_submit_and_manual_check_and_device_approve_fail_fast(self):
        with self.assertRaises(LoginError) as submit_ctx:
            self.driver._wait_after_submit(
                self.page,
                self.session,
                step="verification",
                field_locator=_FakeLocator(visible=False, enabled=False),
            )
        self.assertEqual(submit_ctx.exception.code, "account_deactivated")

        with self.assertRaises(LoginError) as manual_ctx:
            self.driver._wait_manual_signin(self.page, "banned@example.com", self.session, "请手动验证")
        self.assertEqual(manual_ctx.exception.code, "account_deactivated")

        with self.assertRaises(LoginError) as auth_ctx:
            self.driver._wait_manual_authorization(self.page, self.session, "请手动授权")
        self.assertEqual(auth_ctx.exception.code, "account_deactivated")

        with self.assertRaises(LoginError) as device_ctx:
            self.driver._approve_device_code(
                self.page,
                "banned@example.com",
                "https://auth.openai.com/codex/device",
                "ABCD-EFGH1",
                self.session,
            )
        self.assertEqual(device_ctx.exception.code, "account_deactivated")


class LoginManagerAndStoreDeactivatedTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.store = AccountStore(self.root / "accounts.sqlite3")
        self.addCleanup(self.store.close)
        self.store.upsert({"email": "banned@example.com", "password": "pw", "totp": ""})
        self.fake_cli = self.root / "fake_cli.py"
        self.fake_cli.write_text(FAKE_CLI, encoding="utf-8")
        self.old_enable = os.environ.get("CODEX_SWITCHER_ENABLE_LOGIN")
        os.environ["CODEX_SWITCHER_ENABLE_LOGIN"] = "1"
        self.addCleanup(self._restore_env)

    def _restore_env(self):
        if self.old_enable is None:
            os.environ.pop("CODEX_SWITCHER_ENABLE_LOGIN", None)
        else:
            os.environ["CODEX_SWITCHER_ENABLE_LOGIN"] = self.old_enable

    def test_login_manager_marks_account_deactivated_and_disables_it(self):
        calls = []

        class BannedDriver:
            name = "playwright"

            def complete_login(self, **_kwargs):
                calls.append(1)
                raise LoginError("account_deactivated", "该账号已被 OpenAI 封禁或停用（account_deactivated），无法继续登录。")

        manager = LoginManager(
            self.store,
            codex_cmd=[sys.executable, str(self.fake_cli)],
            driver_name="playwright",
            sessions_dir=self.root / "sessions",
            profile_root=self.root / "profiles",
            driver_factory=lambda _session: BannedDriver(),
        )
        session = manager.start("banned@example.com")
        self.assertTrue(session.done_event.wait(10))
        self.assertEqual(len(calls), 1)
        self.assertEqual(session.status, "failed")
        self.assertEqual(session.error, "account_deactivated")

        account = self.store.get("banned@example.com")
        self.assertIsNotNone(account)
        self.assertEqual(account["status"], "deactivated")
        self.assertTrue(account["disabled"])

        # A later successful login restores status to ready and clears auto-disable.
        self.store.save_auth_snapshot("banned@example.com", _auth_bytes("banned@example.com"))
        restored = self.store.get("banned@example.com")
        self.assertEqual(restored["status"], "ready")
        self.assertFalse(restored["disabled"])

    def test_manual_disable_is_preserved_on_relogin_unlike_deactivated_disable(self):
        self.store.update_account("banned@example.com", disabled=True)
        self.store.save_auth_snapshot("banned@example.com", _auth_bytes("banned@example.com"))
        account = self.store.get("banned@example.com")
        self.assertEqual(account["status"], "ready")
        self.assertTrue(account["disabled"])

    def test_totp_setup_marks_account_deactivated(self):
        class BannedTotpDriver:
            def configure_totp(self, **_kwargs):
                raise LoginError("account_deactivated", "该账号已被 OpenAI 封禁或停用（account_deactivated）")

        manager = LoginManager(
            self.store,
            codex_cmd=[sys.executable, str(self.fake_cli)],
            driver_name="playwright",
            sessions_dir=self.root / "sessions",
            profile_root=self.root / "profiles",
            driver_factory=lambda _session: BannedTotpDriver(),
        )
        session = manager.start("banned@example.com", purpose="totp_setup")
        self.assertTrue(session.done_event.wait(10))
        self.assertEqual(session.status, "failed")
        self.assertEqual(session.error, "account_deactivated")
        account = self.store.get("banned@example.com")
        self.assertEqual(account["status"], "deactivated")
        self.assertTrue(account["disabled"])


class QuotaAndAutoSwitchDeactivatedTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.store = AccountStore(self.root / "accounts.sqlite3")
        self.addCleanup(self.store.close)
        self.auth_path = self.root / "auth.json"

    def test_fetch_quota_distinguishes_account_deactivated_from_generic_401(self):
        raw = _auth_bytes("banned@example.com")
        banned_err = HTTPError(
            "https://chatgpt.com/backend-api/wham/usage",
            401,
            "Unauthorized",
            {},
            io.BytesIO(json.dumps({"detail": {"code": "account_deactivated", "message": "Account deactivated"}}).encode("utf-8")),
        )
        with mock.patch("codex_switcher.quota.urllib.request.urlopen", side_effect=banned_err):
            result = quota.fetch_quota(raw)
        self.assertFalse(result["ok"])
        self.assertEqual(result["error"], "account_deactivated")
        self.assertEqual(result["status_code"], 401)

        generic_err = HTTPError(
            "https://chatgpt.com/backend-api/wham/usage",
            401,
            "Unauthorized",
            {},
            io.BytesIO(json.dumps({"detail": "Could not validate credentials"}).encode("utf-8")),
        )
        with mock.patch("codex_switcher.quota.urllib.request.urlopen", side_effect=generic_err):
            generic_result = quota.fetch_quota(raw)
        self.assertEqual(generic_result["error"], "auth_error")

    def test_quota_service_marks_single_account_deactivated_and_clears_stale_good(self):
        raw = _auth_bytes("banned@example.com")
        self.store.upsert({"email": "banned@example.com"})
        self.store.save_auth_snapshot("banned@example.com", raw)
        self.auth_path.write_bytes(raw)

        responses = iter([
            {"ok": True, "allowed": True, "primary_window": {"used_percent": 15, "window_seconds": 18000}},
            {"ok": False, "error": "account_deactivated", "message": "该账号已被 OpenAI 封禁或停用（account_deactivated）。", "status_code": 401},
        ])
        service = quota.QuotaService(self.store, self.auth_path, ttl_seconds=0, fetch_func=lambda _raw: next(responses))
        self.addCleanup(service.close)

        first = service.for_email("banned@example.com", force=True)
        self.assertTrue(first["ok"])
        second = service.for_email("banned@example.com", force=True)
        self.assertFalse(second["ok"])
        self.assertEqual(second["error"], "account_deactivated")

        # Background display must not serve stale good quota for a banned account.
        displayed = service.for_email("banned@example.com", background=True)
        self.assertFalse(displayed["ok"])
        self.assertEqual(displayed["error"], "account_deactivated")

        account = self.store.get("banned@example.com")
        self.assertEqual(account["status"], "deactivated")
        self.assertTrue(account["disabled"])
        snaps = self.store.list_auth_snapshots(email="banned@example.com")
        self.assertEqual(snaps[0]["status"], "deactivated")
        self.assertTrue(snaps[0]["disabled"])

    def test_quota_service_isolates_deactivated_team_workspace_from_personal_sibling(self):
        personal = _auth_bytes("multi@example.com", workspace="acct-personal", plan="plus")
        team = _auth_bytes("multi@example.com", workspace="acct-team", plan="team")
        self.store.upsert({"email": "multi@example.com"})
        personal_id = self.store.save_auth_snapshot("multi@example.com", personal)
        team_id = self.store.save_auth_snapshot("multi@example.com", team)
        self.auth_path.write_bytes(personal)

        def fetch(raw: bytes):
            if b"acct-team" in raw:
                return {"ok": False, "error": "account_deactivated", "message": "deactivated", "status_code": 403}
            return {"ok": True, "allowed": True, "primary_window": {"used_percent": 10, "window_seconds": 18000}}

        service = quota.QuotaService(self.store, self.auth_path, ttl_seconds=0, fetch_func=fetch)
        self.addCleanup(service.close)
        result = service.for_email(team_id, force=True)
        self.assertEqual(result["error"], "account_deactivated")

        account = self.store.get("multi@example.com")
        self.assertEqual(account["status"], "ready")
        self.assertFalse(account["disabled"])
        self.assertFalse(self.store.resolve_auth_profile(personal_id)["disabled"])
        self.assertTrue(self.store.resolve_auth_profile(team_id)["disabled"])

    def test_auto_switch_skips_deactivated_candidates(self):
        current_raw = _auth_bytes("current@example.com", workspace="acct-cur")
        banned_raw = _auth_bytes("banned@example.com", workspace="acct-ban")
        good_raw = _auth_bytes("good@example.com", workspace="acct-good")
        for email, raw in (
            ("current@example.com", current_raw),
            ("banned@example.com", banned_raw),
            ("good@example.com", good_raw),
        ):
            self.store.upsert({"email": email})
            self.store.save_auth_snapshot(email, raw)
        self.store.mark_deactivated("banned@example.com")

        probed = []

        class StubQuota:
            def for_email(self, ref, **_kwargs):
                probed.append(ref)
                return {"ok": True, "allowed": True, "primary_window": {"used_percent": 20, "window_seconds": 18000}}

        switch_mgr = mock.Mock()
        switch_mgr.current.return_value = {"email": "current@example.com", "plan": "plus"}
        monitor = AutoSwitchMonitor(self.store, switch_mgr, StubQuota(), enabled=lambda: True)
        chosen = monitor._choose_candidate("current@example.com", time.time())
        self.assertIsNotNone(chosen)
        self.assertEqual(chosen["email"], "good@example.com")
        self.assertEqual(len(probed), 1)
        self.assertNotIn("banned@example.com", " ".join(probed))


if __name__ == "__main__":
    unittest.main()
