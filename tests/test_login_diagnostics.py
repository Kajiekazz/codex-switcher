"""Non-interactive failures. No browser, service, phone, or account needed."""
import json
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import Mock, patch

from codex_switcher import sms
from codex_switcher.login import (
    LoginError, LoginManager, LoginSession, ProcessOutput, PlaywrightDriver, wait_for_auth,
)
from codex_switcher.login_diagnostics import device_failure, old_device_failure


class LoginDiagnostics(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.sid = "abcdef123456"
        self.folder = self.root / "sessions" / self.sid
        self.folder.mkdir(parents=True)
        self.session = LoginSession(self.sid, "fixture@example.com", self.folder)
        self.out = ProcessOutput(self.folder / "cli.log")
        self.session.output = self.out
        self.proc = self.session.process = Mock()
        self.proc.poll.return_value = 1
        self.driver = PlaywrightDriver(self.root / "profile")
        self.page = Mock()
        self.page.is_closed.return_value = False

    def manager(self):
        return LoginManager(Mock(), sessions_dir=self.folder.parent, history_path=self.root / "history.json")

    def disconnected(self):
        self.out.add("A device code is private and will expire.\n")
        self.out.add("Error logging in: error sending request for url (https://example.org/?private=test)\n")
        self.out.done.set()

    def test_transient_and_terminal_errors_have_distinct_labels(self):
        for line, expected in (
            ("Error: status code 429", "device_rate_limited"),
            ("Error: HTTP 403", "device_request_rejected"),
            ("error logging in: access_denied", "device_approval_declined"),
            ("error logging in: device code has expired", "device_request_expired"),
            ("ERROR: Failed to send request", "device_network_error"),
            ("error logging in: request timed out", "device_network_error"),
            ("Use this code before it expires. Cancel any time.", None),
            ("error logging in: https://example.org?message=expired_token", None),
            ("error logging in: unknown", None),
        ):
            with self.subTest(expected=expected, line=line):
                self.assertEqual(device_failure(line), expected)

    def test_a_cli_exit_ends_manual_wait_without_a_second_browser_or_submission(self):
        self.disconnected()
        with patch.object(self.driver, "_ensure_visible"), self.assertRaises(LoginError) as raised:
            self.driver._wait_manual_signin(self.page, self.session.email, self.session, "please verify")
        self.assertEqual(raised.exception.code, "device_network_error")
        self.assertNotIn("https", raised.exception.message)
        self.page.wait_for_timeout.assert_not_called()
        self.page.locator.assert_not_called()

    def test_cancellation_takes_priority_and_an_existing_result_is_not_a_failure(self):
        self.disconnected()
        self.session.cancel_event.set()
        with self.assertRaises(LoginError) as raised:
            self.driver._manual_check(self.page, self.session, time.monotonic()+3)
        self.assertEqual(raised.exception.code, "cancelled")
        self.session.cancel_event.clear()
        self.session.auth_path.write_text("{}", encoding="utf8")
        self.driver._manual_check(self.page, self.session, time.monotonic()+3)
        self.assertEqual(wait_for_auth(self.proc, self.session.auth_path, self.out), b"{}")

    def test_output_category_is_consistent_when_waiting_for_save_and_manual_approval(self):
        self.disconnected()
        with self.assertRaises(LoginError) as raised:
            wait_for_auth(self.proc, self.session.auth_path, self.out)
        self.assertEqual(raised.exception.code, "device_network_error")
        with patch.object(self.driver, "_ensure_visible"), self.assertRaises(LoginError) as manual:
            self.driver._wait_manual_authorization(self.page, self.session, "finish manually")
        self.assertEqual(manual.exception.code, raised.exception.code)
        self.session.status = "failed"
        self.assertNotIn("log_tail", self.session.to_public())
        self.assertNotIn("private", json.dumps(self.session.to_public()))

    def test_sms_timeout_is_preserved_before_terminal_network_error(self):
        self.disconnected()
        with patch.object(self.driver, "_start"), patch.object(self.driver, "_close"), \
                patch.object(self.driver, "_ensure_visible"), patch.object(self.driver, "_signin_or_manual"), \
                patch.object(self.driver, "_page", self.page), \
                patch.object(self.driver, "_approve_device_code", side_effect=LoginError("sms_timeout", "fixture-sensitive")), \
                self.assertRaises(LoginError) as error:
            self.driver.complete_login(session=self.session, email=self.session.email, password="", totp="", device_url="", device_code="")
        self.assertEqual(error.exception.code, "device_network_error")
        self.assertEqual(self.session.attempt_errors, [{"phase": "waiting_for_sms", "error": "sms_timeout"}])
        self.assertNotIn("fixture-sensitive", json.dumps(self.session.to_public()))

    def test_history_is_classified_without_using_its_path_or_reopening_a_login(self):
        self.disconnected()
        entry = dict(self.session.to_public(), codex_home="never-use-this-location", status="failed", error="cli_failed")
        (self.root / "history.json").write_text(json.dumps([entry]), encoding="utf8")
        with patch("subprocess.Popen") as start:
            manager = self.manager()
            public = manager.get(self.sid).to_public()
            self.assertEqual(public["error"], "device_network_error")
            self.assertNotIn("https://example.org", json.dumps(public))
            self.assertNotIn("private", json.dumps(public))
            self.assertIsNone(old_device_failure(self.folder.parent, "../"+self.sid))
            start.assert_not_called()

    def test_browser_status_advances_before_window_cleanup_and_never_implies_success(self):
        self.session.status = "waiting_for_browser"
        self.session.progress("opening_browser")
        self.session.device_code = "TEST-FORM"
        self.session.browser_step = "verification"
        observed = []
        def after_browser(*args):
            observed.append(self.session.to_public())
        with patch.object(self.driver, "_start"), patch.object(self.driver, "_close"), \
                patch.object(self.driver, "_ensure_visible"), patch.object(self.driver, "_signin_or_manual"), \
                patch.object(self.driver, "_page", self.page), \
                patch.object(self.driver, "_approve_device_code"), \
                patch.object(self.driver, "_settle_after_approval", side_effect=after_browser):
            self.driver.complete_login(session=self.session, email=self.session.email, password="", totp="", device_url="", device_code="")
        result, = observed
        self.assertEqual(result["phase"], "waiting_for_callback")
        self.assertEqual(result["browser_step"], "")
        self.assertIsNone(result["device_code"])
        self.assertIsNone(result["verification_url"])
        self.assertNotEqual(result["status"], "success")

    def test_manual_email_page_hint_is_read_only_and_changes_with_the_form(self):
        self.page.url = "https://auth.openai.com/email-verification/?private=fixture"
        self.page.evaluate.side_effect = ["other", "verification", "password"]
        self.assertEqual(self.session.observe_page(self.page), "email_verification")
        self.assertEqual(self.session.observe_page(self.page), "email_verification")
        self.assertEqual(self.session.observe_page(self.page), "password")
        self.page.locator.assert_not_called()
        self.page.click.assert_not_called()
        self.assertNotIn("private", (self.folder / "driver.log").read_text(encoding="utf-8"))

    def test_old_progress_cannot_reappear_after_a_terminal_result(self):
        self.session.status = "failed"
        self.session.message = "terminal"
        self.session.progress("waiting_for_sms", "stale")
        self.assertEqual(self.session.message, "terminal")

    def test_unconfirmed_release_is_a_warning_without_order_or_provider_details(self):
        with patch.object(sms, "provider", return_value="grizzly"), \
                patch.object(sms, "set_status", side_effect=sms.SmsError("fixture", "BAD_ACTION private-fixture")), \
                patch.object(sms, "_forget"), patch.object(sms, "_log") as log:
            sms._cancel_now("private-order")
        self.assertIn("未确认", log.call_args.args[0])
        self.assertIn("BAD_ACTION", log.call_args.args[0])
        self.assertNotIn("private", log.call_args.args[0])
        self.assertEqual(log.call_args.kwargs["level"], "error")
