"""Isolated Team OAuth routing, callback ownership and workspace validation."""
import json
import threading
import time
import unittest
import tempfile
from pathlib import Path
from unittest import mock

import test_login as fixtures
from codex_switcher.login import (
    LoginError, LoginSession, ProcessOutput, BrowserAuthProcess,
    ManualDriver, PlaywrightDriver, _BROWSER_AUTH_LOCK, start_browser_auth, start_device_auth,
)


class TeamLoginTests(unittest.TestCase):
    setUp = fixtures.LoginTests.setUp
    tearDown = fixtures.LoginTests.tearDown
    manager = fixtures.LoginTests.manager

    def finish(self, manager, info):
        session = manager.get(info["session"]["id"])
        self.assertTrue(session.done_event.wait(12), session.to_public())
        return session

    def browser_start(self, codex_home, **kwargs):
        return start_device_auth([fixtures.sys.executable, str(self.fake_cli)], codex_home,
                                 cancel_event=kwargs.get("cancel_event"))

    def team_fixture(self, plan="team"):
        self.fake_cli.write_text(fixtures.FAKE_CLI.replace('"plus"', json.dumps(plan)), encoding="utf-8")

    def test_business_plan_variants_authorize_and_relogin_through_browser(self):
        manager = self.manager(lambda session: fixtures.FakeDriver())
        for plan in ("self_serve_business_prolite", "self_serve_business_usage_based"):
            with self.subTest(plan=plan), mock.patch("codex_switcher.login.start_browser_auth", side_effect=self.browser_start):
                self.team_fixture(plan)
                first = self.finish(manager, manager.enqueue("a@example.com", identity_type="team"))
                self.assertEqual(first.status, "success", first.message)
                profile = self.store.resolve_auth_profile(first.profile_id)
                self.assertEqual((profile["plan"], profile["identity_type"]), (plan, "team"))
                second = self.finish(manager, manager.enqueue("a@example.com", profile_id=first.profile_id))
                self.assertEqual((second.status, second.login_method, second.identity_type), ("success", "browser", "team"))

    def test_personal_default_keeps_device_flow(self):
        manager = self.manager(lambda session: fixtures.FakeDriver())
        with mock.patch("codex_switcher.login.start_browser_auth") as browser:
            result = self.finish(manager, manager.enqueue("a@example.com"))
        browser.assert_not_called()
        self.assertEqual((result.status, result.identity_type, result.login_method), ("success", "personal", "device"))

    def test_system_browser_choice_is_request_scoped_and_does_not_read_passwords(self):
        manager = self.manager(None)
        manager.driver_name = "playwright"
        for identity in ["personal", "team"]:
            if identity == "team":
                self.team_fixture()
            with self.subTest(identity=identity), \
                    mock.patch.object(self.store, "get_secret", side_effect=AssertionError("no stored credentials")), \
                    mock.patch.object(ManualDriver, "complete_login", side_effect=fixtures.FakeDriver().complete_login) as manual, \
                    mock.patch("codex_switcher.login.start_browser_auth", side_effect=self.browser_start):
                session = self.finish(manager, manager.enqueue("a@example.com", identity_type=identity, system_browser=True))
                self.assertEqual((session.status, session.login_method, session.driver), ("success", "browser", "manual"))
                self.assertEqual(manager.driver_name, "playwright")
                self.assertFalse(_BROWSER_AUTH_LOCK.locked())
                manual.assert_called_once()
                self.assertFalse(manual.call_args.kwargs["password"])
                self.assertFalse(manual.call_args.kwargs["totp"])

    def test_team_uses_browser_and_saves_actual_workspace(self):
        self.team_fixture()
        manager = self.manager(lambda session: fixtures.FakeDriver())
        with mock.patch("codex_switcher.login.start_browser_auth", side_effect=self.browser_start) as browser:
            session = self.finish(manager, manager.enqueue("a@example.com", identity_type="team", workspace_id="acct-fake"))
        self.assertEqual(session.status, "success", session.message)
        self.assertEqual(session.workspace_id, "acct-fake")
        self.assertEqual(session.login_method, "browser")
        self.assertEqual(browser.call_args.kwargs["workspace_id"], "acct-fake")
        self.assertNotIn("verification_url", json.loads(manager.history_path.read_text(encoding="utf-8"))[0])
        self.assertFalse(session.auth_path.exists())
        self.assertFalse(_BROWSER_AUTH_LOCK.locked())
        self.assertEqual(manager.active_map(), {})

    def test_team_rejects_personal_or_wrong_workspace_without_saving(self):
        manager = self.manager(lambda session: fixtures.FakeDriver())
        with mock.patch("codex_switcher.login.start_browser_auth", side_effect=self.browser_start):
            personal = self.finish(manager, manager.enqueue("a@example.com", identity_type="team"))
            self.assertEqual(personal.error, "workspace_mismatch")
            self.assertFalse(self.store.has_auth_snapshot("a@example.com"))
            self.team_fixture()
            wrong = self.finish(manager, manager.enqueue("a@example.com", identity_type="team", workspace_id="another-team"))
            self.assertEqual(wrong.error, "workspace_mismatch")
            self.assertFalse(self.store.has_auth_snapshot("a@example.com"))

    def test_no_password_uses_manual_handoff_instead_of_rejecting(self):
        self.team_fixture()
        self.store.update_account("a@example.com", password="", clear_totp=True)
        manager = self.manager(lambda session: fixtures.FakeDriver())
        manager.driver_name = "playwright"
        with mock.patch("codex_switcher.login.start_browser_auth", side_effect=self.browser_start):
            session = self.finish(manager, manager.enqueue("a@example.com", identity_type="team"))
        self.assertEqual(session.driver, "manual")
        self.assertEqual(session.status, "success", session.message)

    def test_cancel_while_waiting_callback_does_not_release_other_owner(self):
        manager = self.manager(lambda session: fixtures.FakeDriver())
        self.assertTrue(_BROWSER_AUTH_LOCK.acquire(timeout=1))
        try:
            with mock.patch("codex_switcher.login.start_browser_auth") as browser:
                info = manager.enqueue("a@example.com", identity_type="team")
                deadline = time.monotonic() + 4
                session = manager.get(info["session"]["id"])
                while session.phase != "waiting_for_callback_slot" and time.monotonic() < deadline:
                    time.sleep(.02)
                self.assertEqual(session.phase, "waiting_for_callback_slot")
                self.assertTrue(manager.cancel(session.id))
                self.finish(manager, info)
                browser.assert_not_called()
                self.assertTrue(_BROWSER_AUTH_LOCK.locked())
        finally:
            _BROWSER_AUTH_LOCK.release()

    def test_waiting_user_keeps_oauth_serial_and_distinguishes_workspaces(self):
        self.team_fixture()
        entered, release = threading.Event(), threading.Event()
        class Held(fixtures.FakeDriver):
            def complete_login(self, **kwargs):
                session = kwargs["session"]
                if session.workspace_id == "acct-fake":
                    session.waiting_for_input("fixture workspace chooser")
                    entered.set()
                    release.wait(8)
                super().complete_login(**kwargs)
        manager = self.manager(lambda session: Held())
        manager._concurrency = 2
        with mock.patch("codex_switcher.login.start_browser_auth", side_effect=self.browser_start) as browser:
            first = manager.enqueue("a@example.com", identity_type="team", workspace_id="acct-fake")
            try:
                self.assertTrue(entered.wait(5))
                duplicate = manager.enqueue("a@example.com", identity_type="team", workspace_id="acct-fake")
                second = manager.enqueue("a@example.com", identity_type="team", workspace_id="team-two")
                self.assertEqual(first["session"]["id"], duplicate["session"]["id"])
                self.assertNotEqual(first["session"]["id"], second["session"]["id"])
                time.sleep(.3)
                self.assertEqual(browser.call_count, 1)
            finally:
                release.set()
            self.assertEqual(self.finish(manager, first).status, "success")
            self.assertEqual(self.finish(manager, second).error, "workspace_mismatch")
        self.assertEqual(browser.call_count, 2)
        self.assertFalse(_BROWSER_AUTH_LOCK.locked())

    def test_startup_failure_releases_callback_and_remains_visible(self):
        manager = self.manager(lambda session: fixtures.FakeDriver())
        with mock.patch("codex_switcher.login.start_browser_auth", side_effect=LoginError("fixture", "unavailable")):
            session = self.finish(manager, manager.enqueue("a@example.com", identity_type="team"))
        self.assertEqual(session.error, "fixture")
        self.assertFalse(_BROWSER_AUTH_LOCK.locked())
        self.assertEqual(manager.active_map(), {})

    def test_startup_error_detail_is_redacted_and_survives_history_reload(self):
        manager = self.manager(lambda session: fixtures.FakeDriver())
        detail = (
            'account/login/start timed out\n'
            'Authorization: Bearer fixture-bearer\n'
            '{"access_token": "fixture-access", "refresh_token": "fixture-refresh", '
            '"id_token": "fixture-id", "client_secret": "fixture-client", '
            '"code_verifier": "fixture-verifier"}\n'
            'https://auth.openai.com/oauth/authorize?state=fixture-state&code=fixture-code\n'
            'ABCD-1234'
        )
        error = LoginError("browser_auth_timeout", "授权服务响应超时", detail)
        with mock.patch("codex_switcher.login.start_browser_auth", side_effect=error):
            session = self.finish(manager, manager.enqueue("a@example.com", identity_type="team"))
        self.assertEqual(session.status, "failed")
        self.assertFalse(_BROWSER_AUTH_LOCK.locked())
        public = session.to_public()
        attempt = public["attempt_errors"][-1]
        self.assertEqual(attempt["phase"], "starting_browser_auth")
        self.assertEqual(attempt["error"], "browser_auth_timeout")
        self.assertIn("account/login/start timed out", attempt["detail"])
        persisted = json.loads(manager.history_path.read_text(encoding="utf-8"))
        restarted = self.manager(lambda session: fixtures.FakeDriver())
        restored = restarted.get(session.id).to_public()
        self.assertEqual(restored["attempt_errors"], public["attempt_errors"])
        for data in (public, persisted, restored):
            encoded = json.dumps(data)
            for secret in ("fixture-bearer", "fixture-access", "fixture-refresh", "fixture-id",
                           "fixture-client", "fixture-verifier", "fixture-state", "fixture-code", "ABCD-1234"):
                self.assertNotIn(secret, encoded)

    def test_rpc_startup_classifies_bind_failure_separately_from_other_errors(self):
        cases = (
            ("account/login/start: Address already in use (os error 10048)", "callback_port_busy"),
            ("bind 127.0.0.1:1455: socket forbidden by access permissions (os error 10013)", "callback_port_unavailable"),
            ("account/login/start timed out after 30s", "browser_auth_timeout"),
            ("initialize timed out after 30s", "browser_auth_timeout"),
            ("cannot read config.toml: permission denied", "browser_auth_start_failed"),
            ("app-server stdout closed", "browser_auth_start_failed"),
        )
        for detail, expected in cases:
            with self.subTest(detail=detail):
                server = mock.Mock()
                if detail.startswith("initialize"):
                    server.initialize.side_effect = RuntimeError(detail)
                else:
                    server.request.side_effect = RuntimeError(detail)
                with self.assertRaises(LoginError) as error:
                    start_browser_auth(self.tmp_path / "rpc-error", server_factory=lambda **kwargs: server)
                self.assertEqual(error.exception.code, expected)
                self.assertEqual(error.exception.detail, detail)
                server.close.assert_called_once()
                if expected == "browser_auth_start_failed":
                    self.assertNotIn("端口被占用", error.exception.message)

    def test_reauthorize_team_profile_selects_browser_and_remembers_workspace(self):
        self.team_fixture()
        manager = self.manager(lambda session: fixtures.FakeDriver())
        with mock.patch("codex_switcher.login.start_browser_auth", side_effect=self.browser_start):
            first = self.finish(manager, manager.enqueue("a@example.com", identity_type="team"))
            self.assertTrue(first.profile_id)
            second = self.finish(manager, manager.enqueue("a@example.com", profile_id=first.profile_id))
        self.assertEqual((second.status, second.identity_type, second.login_method, second.workspace_id),
                         ("success", "team", "browser", "acct-fake"))
        self.assertEqual(first.profile_id, second.profile_id)

    def test_unsupported_rpc_falls_back_to_native_oauth_without_device_auth(self):
        self.team_fixture()
        manager = self.manager(lambda session: fixtures.FakeDriver())
        self.fake_cli.write_text(self.fake_cli.read_text(encoding="utf-8").replace(
            "https://auth.openai.com/codex/device", "https://auth.openai.com/oauth/authorize?state=private"), encoding="utf-8")
        with mock.patch("codex_switcher.login.start_browser_auth", side_effect=LoginError("browser_auth_unsupported", "unsupported")):
            session = self.finish(manager, manager.enqueue("a@example.com", identity_type="team"))
        self.assertEqual(session.status, "success", session.message)
        self.assertTrue(session.browser_opened_by_cli)
        self.assertEqual(session.driver, "manual")
        self.assertIsNone(session.device_code)
        self.assertNotIn("state=private", (session.codex_home / "cli.log").read_text(encoding="utf-8"))
        with mock.patch("webbrowser.open") as opened:
            ManualDriver().complete_login(email=session.email, password="", totp="", device_url=session.verification_url, device_code="", session=session)
        opened.assert_not_called()

    def test_automation_failure_reuses_authorization_in_manual_browser(self):
        self.team_fixture()
        class Broken:
            def complete_login(self, **kwargs):
                raise RuntimeError("fixture browser unavailable")
        manager = self.manager(lambda session: Broken())
        def manual(**kwargs):
            kwargs["session"].auth_path.parent.joinpath("done.flag").write_text("ok")
        with mock.patch("codex_switcher.login.start_browser_auth", side_effect=self.browser_start) as browser, mock.patch.object(ManualDriver, "complete_login", side_effect=manual) as handoff:
            session = self.finish(manager, manager.enqueue("a@example.com", identity_type="team"))
        self.assertEqual(session.status, "success", session.message)
        self.assertEqual(session.driver, "manual")
        self.assertEqual(browser.call_count, 1)
        self.assertEqual(handoff.call_count, 1)

    def test_oauth_metadata_and_logs_do_not_persist_auth_url_or_code(self):
        manager = self.manager(lambda session: fixtures.FakeDriver())
        session = LoginSession("test", "a@example.com", self.tmp_path / "oauth", login_method="browser", identity_type="team")
        session.verification_url = "https://auth.openai.com/oauth/authorize?state=secret-state&code=secret-code"
        session.output = ProcessOutput(session.codex_home / "cli.log")
        session.output.add(session.verification_url + "\nPBAH-TBU2Y\n")
        manager._sessions[session.id] = session
        manager._persist()
        session.status = "failed"
        for text in (manager.history_path.read_text(encoding="utf-8"), session.output.path.read_text(encoding="utf-8"), json.dumps(session.to_public())):
            self.assertNotIn("secret-state", text)
            self.assertNotIn("secret-code", text)
            self.assertNotIn("PBAH-TBU2Y", text)

    def test_rpc_uses_isolated_file_store_and_official_url(self):
        server = mock.Mock()
        server.request.return_value = {"type": "chatgpt", "loginId": "own-id", "authUrl": "https://auth.openai.com/oauth/authorize?state=private"}
        server.proc.poll.return_value = None
        server.wait_notification.return_value = None
        home = self.tmp_path / "rpc"
        factory = mock.Mock(return_value=server)
        process, code, url, output = start_browser_auth(home, workspace_id="team-1", server_factory=factory)
        self.assertEqual(factory.call_args.kwargs["env"]["CODEX_HOME"], str(home))
        text = (home / "config.toml").read_text(encoding="utf-8")
        self.assertIn('cli_auth_credentials_store = "file"', text)
        self.assertIn('forced_chatgpt_workspace_id = "team-1"', text)
        server.request.assert_called_once_with("account/login/start", {"type": "chatgpt"}, timeout=30)
        self.assertIsNone(code)
        self.assertNotIn("private", output.text())
        process.terminate()
        server.request.assert_called_with("account/login/cancel", {"loginId": "own-id"}, timeout=2)
        server.close.assert_called_once()

    def test_rpc_rejects_untrusted_url_and_closes_own_process(self):
        server = mock.Mock()
        server.request.return_value = {"loginId": "own-id", "authUrl": "https://auth.openai.com.evil.example/authorize"}
        with self.assertRaises(LoginError) as error:
            start_browser_auth(self.tmp_path / "bad-rpc", server_factory=lambda **kwargs: server)
        self.assertEqual(error.exception.code, "invalid_authorization_url")
        server.close.assert_called_once()

    def test_existing_callback_is_not_cancelled_or_replaced(self):
        probe = mock.MagicMock()
        probe.__enter__.return_value.connect_ex.return_value = 0
        with mock.patch("codex_switcher.login.socket.socket", return_value=probe), mock.patch("codex_switcher.appserver.AppServerSession") as server:
            with self.assertRaises(LoginError) as error:
                start_browser_auth(self.tmp_path / "busy", wait_seconds=0)
        self.assertEqual(error.exception.code, "callback_port_busy")
        server.assert_not_called()

    def test_busy_callback_waits_then_starts_once_without_cancelling_other_login(self):
        probe = mock.MagicMock()
        probe.__enter__.return_value.connect_ex.side_effect = [0, 0, 1, 1]
        clock = [0.0]
        updates = []
        server = mock.Mock()
        server.request.return_value = {"loginId": "own-id", "authUrl": "https://auth.openai.com/oauth/authorize?state=fixture"}
        def advance(seconds):
            clock[0] += seconds
        with mock.patch("codex_switcher.login.socket.socket", return_value=probe), mock.patch(
            "codex_switcher.login.time.monotonic", side_effect=lambda: clock[0]), mock.patch(
            "codex_switcher.login.time.sleep", side_effect=advance), mock.patch(
            "codex_switcher.appserver.AppServerSession", return_value=server) as factory:
            def progress(phase, message):
                factory.assert_not_called()
                updates.append((phase, message))
            process, _, _, _ = start_browser_auth(self.tmp_path / "wait-free", wait_seconds=5, progress=progress)
        factory.assert_called_once()
        self.assertEqual([phase for phase, _ in updates], ["waiting_for_callback_slot", "starting_browser_auth"])
        self.assertIn("自动继续", updates[0][1])
        probe.__enter__.return_value.send.assert_not_called()
        probe.__enter__.return_value.sendall.assert_not_called()
        server.request.assert_called_once_with("account/login/start", {"type": "chatgpt"}, timeout=30)
        process.terminate()

    def test_busy_callback_wait_is_cancellable_before_creating_child(self):
        probe = mock.MagicMock()
        probe.__enter__.return_value.connect_ex.return_value = 0
        cancel = threading.Event()
        with mock.patch("codex_switcher.login.socket.socket", return_value=probe), mock.patch(
            "codex_switcher.appserver.AppServerSession") as factory:
            with self.assertRaises(LoginError) as error:
                start_browser_auth(self.tmp_path / "cancel-wait", cancel_event=cancel,
                                   progress=lambda *args: cancel.set())
        self.assertEqual(error.exception.code, "cancelled")
        factory.assert_not_called()
        self.assertFalse((self.tmp_path / "cancel-wait").exists())

    def test_busy_callback_timeout_is_bounded_without_creating_child(self):
        probe = mock.MagicMock()
        probe.__enter__.return_value.connect_ex.return_value = 0
        clock = [0.0]
        def advance(seconds):
            clock[0] += seconds
        with mock.patch("codex_switcher.login.socket.socket", return_value=probe), mock.patch(
            "codex_switcher.login.time.monotonic", side_effect=lambda: clock[0]), mock.patch(
            "codex_switcher.login.time.sleep", side_effect=advance), mock.patch(
            "codex_switcher.appserver.AppServerSession") as factory:
            with self.assertRaises(LoginError) as error:
                start_browser_auth(self.tmp_path / "wait-timeout", wait_seconds=1)
        self.assertEqual(clock[0], 1)
        self.assertEqual(error.exception.code, "callback_port_busy")
        self.assertIn("超时", error.exception.message)
        factory.assert_not_called()

    def test_callback_wait_progress_is_visible_on_the_existing_login_task(self):
        manager = self.manager(lambda session: fixtures.FakeDriver())
        observed = []
        def start(home, **kwargs):
            kwargs["progress"]("waiting_for_callback_slot", "等待其他授权释放登录通道")
            observed.extend(manager.list())
            raise LoginError("callback_port_busy", "fixture timeout")
        with mock.patch("codex_switcher.login.start_browser_auth", side_effect=start):
            session = self.finish(manager, manager.enqueue("a@example.com", identity_type="team"))
        self.assertEqual(len(observed), 1)
        self.assertEqual(observed[0]["id"], session.id)
        self.assertEqual(observed[0]["phase"], "waiting_for_callback_slot")
        self.assertIn("释放", observed[0]["message"])
        self.assertFalse(_BROWSER_AUTH_LOCK.locked())

    def test_login_completion_does_not_wait_for_helper_to_close_stdout(self):
        # A launcher can leave a helper holding its inherited output pipe.
        # Auth is already saved and the login child has exited, but closing
        # stdout from the manager would block on the reading thread's lock.
        holder = (
            "import sys,time; from pathlib import Path; h=Path(sys.argv[1]); "
            "(h/'holder.started').write_text('ready'); deadline=time.monotonic()+12\n"
            "while not (h/'release.holder').exists() and time.monotonic()<deadline: time.sleep(.02)\n"
        )
        spawn = (
            "import subprocess\n"
            f"subprocess.Popen([sys.executable, '-c', {holder!r}, str(home)])\n"
            "while not (home / 'holder.started').exists(): time.sleep(.02)\n"
        )
        self.fake_cli.write_text(fixtures.FAKE_CLI.replace(
            '(home / "auth.json").write_text', spawn + '(home / "auth.json").write_text'), encoding="utf-8")
        manager = self.manager(lambda session: fixtures.FakeDriver())
        info = manager.enqueue("a@example.com")
        session = manager.get(info["session"]["id"])
        try:
            deadline = time.monotonic() + 8
            while session.status != "success" and time.monotonic() < deadline:
                time.sleep(.02)
            self.assertEqual(session.status, "success", session.to_public())
            self.assertTrue(session.done_event.wait(1), "completion blocked on a helper-owned stdout pipe")
            self.assertFalse(session.output.done.is_set(), "fixture must still own the pipe")
            self.assertFalse(session.auth_path.exists())
            self.assertEqual(manager.active_map(), {})
        finally:
            (session.codex_home / "release.holder").write_text("stop")
            if session.output:
                self.assertTrue(session.output.done.wait(5))
            self.assertTrue(session.done_event.wait(5))

    def test_personal_selection_does_not_save_team_authorization(self):
        self.team_fixture()
        manager = self.manager(lambda session: fixtures.FakeDriver())
        session = self.finish(manager, manager.enqueue("a@example.com"))
        self.assertEqual(session.error, "workspace_mismatch")
        self.assertFalse(self.store.has_auth_snapshot("a@example.com"))


class _AuthField:
    def __init__(self, page, kind):
        self.page, self.kind = page, kind
        self.first = self

    def count(self):
        return int(self.kind == self.page.stage)

    def is_visible(self):
        return bool(self.count())

    def is_enabled(self):
        return True

    def wait_for(self, **kwargs):
        pass

    def fill(self, value):
        if not self.is_visible():
            raise AssertionError("attempt to fill an absent field")
        self.page.filled[self.kind] = value


class _MultiOtpBox:
    def __init__(self, page, index):
        self.page, self.index = page, index

    def is_visible(self):
        return self.page.stage == "otp"

    def is_enabled(self):
        return True

    def wait_for(self, **kwargs):
        pass

    def get_attribute(self, attr):
        return "1" if attr == "maxlength" else None

    def fill(self, value):
        if not self.is_visible():
            raise AssertionError("attempt to fill an absent otp box")
        self.page.otp_box_fills.append((self.index, value))
        self.page.filled.setdefault("otp", "")
        self.page.filled["otp"] += value


class _MultiOtpField:
    def __init__(self, page):
        self.page = page
        self.first = _MultiOtpBox(page, 0)

    def count(self):
        return self.page.otp_boxes if self.page.stage == "otp" else 0

    def is_visible(self):
        return bool(self.count())

    def nth(self, index):
        return _MultiOtpBox(self.page, index)


class _AuthPage:
    def __init__(self, stage, verification_label=None, verification_role="button",
                 *, verification_href=None, on_wait=None, email_code_body="检查你的收件箱\n输入验证码",
                 email_code_url="https://auth.openai.com/email-verification",
                 password_body="欢迎回来\n输入密码\n继续", otp_body="欢迎回来\n查看你的身份验证器应用\n继续",
                 on_submit=None, otp_boxes=0):
        self.stage = stage
        self.filled = {}
        self.submitted = []
        self.chosen = []
        self.verification_label = verification_label
        self.verification_role = verification_role
        self.verification_href = verification_href
        self.option_visible = True
        self.option_enabled = True
        self.option_aria_disabled = "false"
        self.click_errors = []
        self.password_option_clicks = 0
        self.email_code_body = email_code_body
        self.email_code_url = email_code_url
        self.password_body = password_body
        self.otp_body = otp_body
        self.on_submit = on_submit
        self.otp_boxes = otp_boxes
        self.otp_box_fills = []
        self.on_wait = on_wait
        self.wait_calls = 0
        self.closed = False
        self.url = "https://auth.openai.com/log-in"

    @property
    def url(self):
        if self.stage == "workspace":
            return "https://auth.openai.com/sign-in-with-chatgpt/codex/consent"
        if self.stage == "email_code":
            return self.email_code_url
        return self._url

    @url.setter
    def url(self, value):
        self._url = value

    def is_closed(self):
        return self.closed

    def _choose_password_option(self, **_):
        if self.click_errors:
            raise self.click_errors.pop(0)
        self.password_option_clicks += 1
        self.stage = "password"

    def locator(self, selector):
        if 'type="email"' in selector or 'name="username"' in selector:
            return _AuthField(self, "email")
        if 'type="password"' in selector:
            return _AuthField(self, "password")
        if '/log-in/password' in selector:
            page = self
            option = mock.Mock()
            option.first = option
            option.is_visible.side_effect = lambda: bool(
                page.stage == "email_code" and page.option_visible and page.verification_href
                and page.verification_href.startswith(("/log-in/password", "https://auth.openai.com/log-in/password"))
            )
            option.is_enabled.side_effect = lambda: page.option_enabled
            option.get_attribute.side_effect = lambda attr: page.option_aria_disabled if attr == "aria-disabled" else None
            option.click.side_effect = page._choose_password_option
            return option
        if self.otp_boxes:
            return _MultiOtpField(self)
        return _AuthField(self, "otp")

    def get_by_role(self, role, *, name):
        option = mock.Mock()
        option.first = option
        option.is_visible.return_value = bool(
            self.stage == "email_code" and self.option_visible and role == self.verification_role
            and self.verification_label and name.fullmatch(self.verification_label)
        )
        option.is_enabled.return_value = self.option_enabled
        option.get_attribute.side_effect = lambda attr: self.option_aria_disabled if attr == "aria-disabled" else None
        option.click.side_effect = self._choose_password_option
        return option

    def evaluate(self, script, arg=None):
        if "const buttons" in script:
            if self.stage != "chooser":
                return False
            self.chosen.append(arg)
            self.stage = "workspace"
            return True
        return {"email": "欢迎回来\n电子邮件地址\n继续", "password": self.password_body,
                "otp": self.otp_body, "chooser": "欢迎回来\n选择账户\na@example.com",
                "email_code": self.email_code_body, "workspace": "选择工作区"}[self.stage]

    def wait_for_timeout(self, ms):
        self.wait_calls += 1
        if self.on_wait is not None:
            self.on_wait(self)

    def submit(self):
        self.submitted.append(dict(self.filled))
        self.filled.clear()
        if self.on_submit is not None:
            return self.on_submit(self)
        has_verification = bool(self.verification_label or self.verification_href or self.on_wait)
        self.stage = "email_code" if self.stage == "email" and has_verification else "workspace"
        return True


class OAuthPageRoutingTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.driver = PlaywrightDriver(Path(self.temp.name))
        self.session = LoginSession("page", "a@example.com", Path(self.temp.name),
                                    identity_type="team", login_method="browser", driver="playwright")

    def drive_form(self, stage, *, label=None, role="button", password="fixture-password", handoff=None, page=None, click_continue=None):
        page = page or _AuthPage(stage, label, role)
        handoff = handoff or mock.Mock(side_effect=AssertionError("unexpected OTP handoff"))
        click_fn = click_continue or (lambda p: p.submit())
        with mock.patch.object(self.driver, "_goto"), mock.patch.object(self.driver, "_ensure_visible"), \
                mock.patch.object(self.driver, "_get_chatgpt_email", return_value=None), \
                mock.patch.object(self.driver, "_retry_error_page", return_value=False), \
                mock.patch.object(self.driver, "_handle_phone_verification", return_value=False), \
                mock.patch.object(self.driver, "_click_any_text", return_value=False) as chooser, \
                mock.patch.object(self.driver, "_wait_manual_signin", handoff), \
                mock.patch.object(self.driver, "_click_continue", side_effect=click_fn), \
                mock.patch("codex_switcher.login.totp_remaining", return_value=30), \
                mock.patch("codex_switcher.login.totp_code", return_value="123456"):
            self.driver._ensure_target_account(page, self.session.email, password, "fixture-totp",
                                               self.session, start_url="https://auth.openai.com/oauth/authorize?state=fixture")
        return page, chooser

    def test_welcome_back_email_form_is_filled_and_submitted(self):
        page, chooser = self.drive_form("email")
        self.assertEqual(page.submitted, [{"email": "a@example.com"}])
        chooser.assert_not_called()

    def test_email_verification_switches_to_password_before_asking_for_a_code(self):
        for label, role in (
            ("使用密码登录", "button"),
            ("Use password instead", "link"),
            ("使用密码继续", "link"),
            ("Continue with password", "link"),
        ):
            with self.subTest(label=label, role=role):
                page, _ = self.drive_form("email", label=label, role=role)
                self.assertEqual(page.password_option_clicks, 1)
                self.assertEqual(page.submitted, [{"email": self.session.email}, {"password": "fixture-password"}])

    def test_email_verification_waits_for_delayed_render_before_clicking_password_link(self):
        polls = {"count": 0}
        def reveal_link(page):
            if page.stage == "email_code":
                polls["count"] += 1
                if polls["count"] == 3:
                    page.email_code_url = "https://auth.openai.com/email-verification?auth_page=refreshed"
                    page.email_code_body = "检查你的收件箱\n使用密码继续"
                    page.option_visible = True
        page = _AuthPage("email", "使用密码继续", "link", on_wait=reveal_link,
                         email_code_body="", email_code_url="https://auth.openai.com/email-verification?auth_page=initial")
        page.option_visible = False
        self.drive_form("email", page=page)
        self.assertGreaterEqual(polls["count"], 3)
        self.assertEqual(page.password_option_clicks, 1)
        self.assertEqual(page.submitted, [{"email": self.session.email}, {"password": "fixture-password"}])

    def test_email_verification_waits_for_disabled_password_link_to_become_enabled(self):
        for attr_mode in ("aria_disabled", "is_enabled"):
            with self.subTest(attr_mode=attr_mode):
                polls = {"count": 0}
                def enable_link(page):
                    if page.stage == "email_code":
                        polls["count"] += 1
                        if polls["count"] == 3:
                            page.option_aria_disabled = "false"
                            page.option_enabled = True
                page = _AuthPage("email", "使用密码继续", "link", on_wait=enable_link)
                if attr_mode == "aria_disabled":
                    page.option_aria_disabled = "true"
                else:
                    page.option_enabled = False
                self.drive_form("email", page=page)
                self.assertGreaterEqual(polls["count"], 3)
                self.assertEqual(page.password_option_clicks, 1)
                self.assertEqual(page.submitted, [{"email": self.session.email}, {"password": "fixture-password"}])

    def test_email_verification_retries_after_transient_click_detachment(self):
        page = _AuthPage("email", "使用密码继续", "link")
        page.click_errors = [RuntimeError("Element is not attached to the DOM")]
        self.drive_form("email", page=page)
        self.assertEqual(page.password_option_clicks, 1)
        self.assertEqual(page.submitted, [{"email": self.session.email}, {"password": "fixture-password"}])

    def test_email_verification_uses_password_href_fallback_and_ignores_untrusted_or_reset_links(self):
        page = _AuthPage("email", "パスワードで続行", "link", verification_href="/log-in/password?auth_page=tok")
        self.drive_form("email", page=page)
        self.assertEqual(page.password_option_clicks, 1)
        self.assertEqual(page.submitted, [{"email": self.session.email}, {"password": "fixture-password"}])

        external_page = _AuthPage("email_code", "使用密码继续", "link",
                                  verification_href="/log-in/password?auth_page=tok",
                                  email_code_url="https://example.com/email-verification")
        self.assertEqual(self.driver._try_choose_password_login(external_page), "not_found")
        self.assertEqual(external_page.password_option_clicks, 0)

        for bad_url, bad_href, label in (
            ("https://chatgpt.com/email-verification", "/log-in/password?auth_page=tok", "使用密码继续"),
            ("https://auth.openai.com/email-verification", "/reset-password?auth_page=tok", "忘记了密码？"),
        ):
            with self.subTest(bad_url=bad_url, bad_href=bad_href):
                bad_page = _AuthPage("email_code", label, "link",
                                     verification_href=bad_href, email_code_url=bad_url)
                handoff = mock.Mock()
                self.drive_form("email_code", page=bad_page, handoff=handoff)
                self.assertEqual(bad_page.password_option_clicks, 0)
                handoff.assert_called_once()

    def test_email_verification_wait_respects_cancel_and_manual_takeover(self):
        for mode in ("cancel", "manual"):
            with self.subTest(mode=mode):
                session = LoginSession("page", "a@example.com", Path(self.temp.name),
                                       identity_type="team", login_method="browser", driver="playwright")
                def trigger(page):
                    if mode == "cancel":
                        session.cancel_event.set()
                    else:
                        session.manual_event.set()
                page = _AuthPage("email_code", "使用密码继续", "link", on_wait=trigger)
                page.option_visible = False
                handoff = mock.Mock()
                self.session = session
                if mode == "cancel":
                    with self.assertRaises(LoginError) as raised:
                        self.drive_form("email_code", page=page, handoff=handoff)
                    self.assertEqual(raised.exception.code, "cancelled")
                    handoff.assert_not_called()
                else:
                    self.drive_form("email_code", page=page, handoff=handoff)
                    handoff.assert_called_once()
                    self.assertIn("手动", handoff.call_args.args[-1])
                self.assertEqual(page.password_option_clicks, 0)

    def test_email_verification_handoff_survives_missing_password_or_login_option(self):
        for label, password in (("使用密码登录", ""), ("忘记密码", "fixture-password")):
            with self.subTest(label=label, has_password=bool(password)):
                handoff = mock.Mock()
                page, _ = self.drive_form("email", label=label, password=password, handoff=handoff)
                self.assertEqual(page.password_option_clicks, 0)
                self.assertEqual(page.submitted, [{"email": self.session.email}])
                handoff.assert_called_once()

    def test_welcome_back_password_and_otp_forms_precede_account_chooser(self):
        for stage, value in (("password", "fixture-password"), ("otp", "123456")):
            with self.subTest(stage=stage):
                page, chooser = self.drive_form(stage)
                self.assertEqual(page.submitted, [{stage: value}])
                chooser.assert_not_called()

    def test_delayed_password_to_totp_and_delayed_totp_complete_without_manual_handoff(self):
        waits = {"password": 0, "otp": 0}
        def on_submit(page):
            if page.stage == "email":
                page.stage = "password"
            return True
        def on_wait(page):
            if page.stage == "password" and page.submitted and "password" in page.submitted[-1]:
                waits["password"] += 1
                if waits["password"] == 4:
                    page.stage = "otp"
            elif page.stage == "otp" and page.submitted and "otp" in page.submitted[-1]:
                waits["otp"] += 1
                if waits["otp"] == 4:
                    page.stage = "workspace"
        page = _AuthPage("email", on_submit=on_submit, on_wait=on_wait)
        self.drive_form("email", page=page)
        self.assertGreaterEqual(waits["password"], 4)
        self.assertGreaterEqual(waits["otp"], 4)
        self.assertEqual(page.submitted, [
            {"email": self.session.email},
            {"password": "fixture-password"},
            {"otp": "123456"},
        ])

    def test_wrong_password_error_hands_off_without_retrying_password(self):
        def on_submit(page):
            page.password_body = "输入密码\n电子邮件或密码不正确"
            return True
        page = _AuthPage("password", on_submit=on_submit)
        handoff = mock.Mock()
        self.drive_form("password", page=page, handoff=handoff)
        self.assertEqual(page.submitted, [{"password": "fixture-password"}])
        handoff.assert_called_once()
        self.assertIn("密码已提交", handoff.call_args.args[-1])
        self.assertLessEqual(page.wait_calls, 2)

    def test_multibox_totp_fills_each_digit_individually(self):
        page = _AuthPage("otp", otp_boxes=6)
        self.drive_form("otp", page=page)
        self.assertEqual(page.otp_box_fills, [
            (0, "1"), (1, "2"), (2, "3"), (3, "4"), (4, "5"), (5, "6"),
        ])
        self.assertEqual(page.submitted, [{"otp": "123456"}])

    def test_delayed_totp_auto_submit_without_continue_button_waits_for_completion(self):
        waits = {"otp": 0}
        def on_wait(page):
            if page.stage == "otp" and page.filled.get("otp") == "123456":
                waits["otp"] += 1
                if waits["otp"] == 4:
                    page.stage = "workspace"
        page = _AuthPage("otp", on_wait=on_wait)
        self.drive_form("otp", page=page, click_continue=lambda p: False)
        self.assertGreaterEqual(waits["otp"], 4)
        self.assertEqual(page.submitted, [])
        self.assertEqual(page.stage, "workspace")

    def test_real_account_chooser_still_selects_target_email(self):
        page, chooser = self.drive_form("chooser")
        self.assertEqual(page.chosen, ["a@example.com"])
        self.assertEqual(page.submitted, [])
        chooser.assert_called_once()

    def complete_with_failure(self, handoff):
        self.driver._page = _AuthPage("email")
        with mock.patch.object(self.driver, "_start"), mock.patch.object(self.driver, "_ensure_visible"), \
                mock.patch.object(self.driver, "_ensure_target_account", side_effect=LoginError("email_disabled", "邮箱输入框仍不可用")), \
                mock.patch.object(self.driver, "_wait_manual_signin", side_effect=handoff) as signin, \
                mock.patch.object(self.driver, "_approve_browser_authorization") as authorize, \
                mock.patch.object(self.driver, "_close"):
            try:
                self.driver.complete_login(email=self.session.email, password="pw", totp="", device_url="https://auth.openai.com/oauth/authorize", device_code="", session=self.session)
            except LoginError as exc:
                self.assertEqual(exc.code, "cancelled")
        return signin, authorize

    def test_team_failure_waits_for_signin_with_real_reason(self):
        signin, authorize = self.complete_with_failure(lambda *args: (_ for _ in ()).throw(LoginError("cancelled", "fixture stop waiting")))
        self.assertEqual(signin.call_args.args[-1], "邮箱输入框仍不可用")
        authorize.assert_not_called()

    def test_team_manual_signin_continues_to_workspace_after_page_changes(self):
        def handoff(page, *args):
            page.stage = "workspace"
        signin, authorize = self.complete_with_failure(handoff)
        self.assertEqual(signin.call_args.args[-1], "邮箱输入框仍不可用")
        authorize.assert_called_once_with(self.driver._page, self.session)

    def test_existing_chatgpt_cookie_does_not_complete_pending_oauth_signin(self):
        page = _AuthPage("email")
        with mock.patch.object(self.driver, "_ensure_visible"), \
                mock.patch.object(self.driver, "_manual_check", side_effect=[None, LoginError("cancelled", "fixture stop")]) as check, \
                mock.patch.object(self.driver, "_get_chatgpt_email", return_value=self.session.email), \
                mock.patch.object(self.driver, "_code_form", return_value=None):
            with self.assertRaises(LoginError) as error:
                self.driver._wait_manual_signin(page, self.session.email, self.session, "请完成邮箱登录")
        self.assertEqual(error.exception.code, "cancelled")
        self.assertEqual(check.call_count, 2)

    def test_normal_workspace_chooser_enters_browser_authorization(self):
        self.driver._page = _AuthPage("workspace")
        with mock.patch.object(self.driver, "_start"), mock.patch.object(self.driver, "_ensure_visible"), \
                mock.patch.object(self.driver, "_ensure_target_account"), \
                mock.patch.object(self.driver, "_wait_manual_signin") as signin, \
                mock.patch.object(self.driver, "_approve_browser_authorization") as authorize, \
                mock.patch.object(self.driver, "_close"):
            self.driver.complete_login(email=self.session.email, password="pw", totp="", device_url="https://auth.openai.com/oauth/authorize", device_code="", session=self.session)
        signin.assert_not_called()
        authorize.assert_called_once_with(self.driver._page, self.session)


class BrowserWorkspaceApprovalTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.session = LoginSession("consent", "a@example.com", Path(self.temp.name),
                                    identity_type="team", login_method="browser", driver="playwright")
        self.driver = PlaywrightDriver(Path(self.temp.name))
        self.page = mock.Mock()
        self.page.url = "https://auth.openai.com/sign-in-with-chatgpt/codex/consent"
        self.page.is_closed.return_value = False
        self.button = mock.Mock()
        self.button.is_visible.return_value = True
        self.button.is_enabled.return_value = True
        self.page.get_by_role.return_value.all.return_value = [self.button]
        self.options = [self.option(0, "personal", "J\n个人账户", checked=True),
                        self.option(1, "team-one", "My Workspace")]
        read_patch = mock.patch.object(self.driver, "_workspace_options", side_effect=lambda page: self.options)
        self.read_options = read_patch.start()
        self.addCleanup(read_patch.stop)
        handoff_patch = mock.patch.object(self.driver, "_wait_manual_authorization")
        self.handoff = handoff_patch.start()
        self.addCleanup(handoff_patch.stop)
        self.page.locator.return_value.nth.return_value.check.side_effect = self.select_team
        self.page.locator.return_value.nth.return_value.click.side_effect = self.select_team
        self.button.click.side_effect = self.callback

    @staticmethod
    def option(index, value, label, *, checked=False, enabled=True, input_visible=True):
        return {"index": index, "value": value, "label": label, "checked": checked, "enabled": enabled,
                "visible": True, "input_visible": input_visible, "label_index": index}

    def select_team(self, **kwargs):
        for option in self.options:
            option["checked"] = option["value"] == (self.session.workspace_id or "team-one")

    def callback(self, **kwargs):
        self.session.auth_path.write_text("fixture official callback", encoding="utf-8")

    def drive(self):
        self.driver._approve_browser_authorization(self.page, self.session)

    def test_personal_default_is_replaced_by_only_team_then_confirmed(self):
        self.drive()
        self.assertEqual([item["value"] for item in self.options if item["checked"]], ["team-one"])
        self.button.click.assert_called_once()
        self.handoff.assert_not_called()

    def test_known_workspace_selects_exact_id_among_multiple_teams(self):
        self.options.append(self.option(2, "team-two", "Second Workspace"))
        self.session.workspace_id = "team-two"
        self.drive()
        self.assertEqual([item["value"] for item in self.options if item["checked"]], ["team-two"])
        self.button.click.assert_called_once()
        self.handoff.assert_not_called()

    def test_multiple_or_unknown_workspaces_are_not_guessed(self):
        for options in ([self.option(0, "team-one", "My Workspace")],
                        self.options + [self.option(2, "team-two", "Second Workspace")],
                        [self.option(0, "personal", "Unrecognized identity"), self.options[1]],
                        [self.options[0], self.option(1, "team-one", "My Workspace", enabled=False)]):
            with self.subTest(options=options):
                self.options = options
                self.drive()
                self.button.click.assert_not_called()
        self.assertEqual(self.handoff.call_count, 4)

    def test_personal_or_missing_requested_workspace_is_not_submitted(self):
        for workspace_id in ("personal", "missing"):
            self.session.workspace_id = workspace_id
            self.drive()
        self.button.click.assert_not_called()
        self.assertEqual(self.handoff.call_count, 2)

    def test_hidden_native_radio_uses_its_visible_label(self):
        self.options[1]["input_visible"] = False
        self.drive()
        self.page.locator.assert_any_call("label")
        self.page.locator.return_value.nth.return_value.click.assert_called_once_with(timeout=1500)
        self.button.click.assert_called_once()

    def test_loading_form_and_disabled_confirmation_wait_for_hydration(self):
        self.read_options.side_effect = [[], self.options, self.options, self.options, self.options]
        self.button.is_enabled.side_effect = [False, True]
        self.drive()
        self.button.click.assert_called_once()
        self.assertGreaterEqual(self.page.wait_for_timeout.call_count, 2)
        self.handoff.assert_not_called()

    def test_changed_selection_is_not_confirmed(self):
        self.page.locator.return_value.nth.return_value.check.side_effect = lambda **kwargs: None
        self.page.locator.return_value.nth.return_value.click.side_effect = lambda **kwargs: None
        self.drive()
        self.button.click.assert_not_called()
        self.handoff.assert_called_once()

    def test_clicked_form_waits_for_callback_without_resubmitting(self):
        self.button.click.side_effect = TimeoutError("click may already have submitted")
        self.drive()
        self.assertFalse(self.session.auth_path.exists())
        self.button.click.assert_called_once()
        self.handoff.assert_called_once()
        self.assertLessEqual(self.page.wait_for_timeout.call_count, 40)

    def test_callback_after_click_timeout_is_success(self):
        def callback_then_timeout(**kwargs):
            self.callback()
            raise TimeoutError("navigation detached button")
        self.button.click.side_effect = callback_then_timeout
        self.drive()
        self.button.click.assert_called_once()
        self.handoff.assert_not_called()

    def test_only_exact_official_https_consent_is_automated(self):
        for url in ("https://auth.openai.com.evil.example/sign-in-with-chatgpt/codex/consent",
                    "http://auth.openai.com/sign-in-with-chatgpt/codex/consent",
                    "https://auth.openai.com/unrelated/consent",
                    "https://sso.example/workspace"):
            self.page.url = url
            self.drive()
        self.read_options.assert_not_called()
        self.button.click.assert_not_called()
        self.assertEqual(self.handoff.call_count, 4)

    def test_explicit_manual_and_cancel_are_respected(self):
        self.session.manual_event.set()
        self.drive()
        self.read_options.assert_not_called()
        self.button.click.assert_not_called()
        self.handoff.assert_called_once()
        self.session.cancel_event.set()
        with self.assertRaises(LoginError) as error:
            self.drive()
        self.assertEqual(error.exception.code, "cancelled")

    def test_sso_wait_returns_to_automatic_consent_when_redirected(self):
        self.page.url = "https://sso.example/login"
        self.page.wait_for_timeout.side_effect = lambda ms: setattr(
            self.page, "url", "https://auth.openai.com/sign-in-with-chatgpt/codex/consent")
        with mock.patch.object(self.driver, "_ensure_visible"):
            PlaywrightDriver._wait_manual_authorization(self.driver, self.page, self.session,
                "请完成组织 SSO 登录", resume_browser_authorization=True)
        self.assertFalse(self.session.auth_path.exists())
        self.assertFalse(self.session.needs_input)
        self.drive()
        self.button.click.assert_called_once()

    def test_sso_return_does_not_override_explicit_manual_handoff(self):
        self.session.manual_event.set()
        self.page.wait_for_timeout.side_effect = lambda ms: self.session.cancel_event.set()
        with mock.patch.object(self.driver, "_ensure_visible"), self.assertRaises(LoginError) as error:
            PlaywrightDriver._wait_manual_authorization(self.driver, self.page, self.session,
                "请完成组织 SSO 登录", resume_browser_authorization=True)
        self.assertEqual(error.exception.code, "cancelled")
        self.assertTrue(self.session.needs_input)


if __name__ == "__main__":
    unittest.main()
