"""The local listener and the desktop it manages have separate lifecycles."""
from concurrent.futures import ThreadPoolExecutor
import threading
import unittest
from unittest.mock import patch

import test_api as fixtures


class ServiceResponsivenessTests(unittest.TestCase):
    setUp = fixtures.ApiTests.setUp
    tearDown = fixtures.ApiTests.tearDown
    request = fixtures.ApiTests.request

    def test_quick_probe_does_not_wait_for_business_state(self):
        with patch.object(self.server.auto_switch, "status", side_effect=AssertionError("slow monitor")), \
                patch.object(self.server.goal_resume, "running", side_effect=AssertionError("busy goal")), \
                patch.object(self.store, "status_counts", side_effect=AssertionError("busy database")):
            status, _, data = self.request("GET", "/api/health?quick=1")
        self.assertEqual(status, 200)
        self.assertEqual(data["service"], "codex-switcher")
        self.assertFalse(data["desktop_restarting"])
        self.assertGreaterEqual(self.server.request_queue_size, 24)

    def test_parallel_restart_is_rejected_while_dashboard_reads_remain_available(self):
        entered, release = threading.Event(), threading.Event()

        def restart(force):
            entered.set()
            release.wait(8)
            return {"ok": True}

        def request_restart():
            return self.request("POST", "/api/desktop/restart", {"confirm": True})

        with patch.object(self.desktop, "restart", side_effect=restart) as call, ThreadPoolExecutor(1) as worker:
            pending = worker.submit(request_restart)
            try:
                self.assertTrue(entered.wait(3))
                self.assertTrue(self.request("GET", "/api/health?quick=1")[2]["desktop_restarting"])
                self.assertTrue(self.request("GET", "/api/status")[2]["ok"])
                self.assertEqual(request_restart()[0], 409)
            finally:
                release.set()
            self.assertEqual(pending.result()[0], 200)
            call.assert_called_once()
        self.assertFalse(self.request("GET", "/api/health?quick=1")[2]["desktop_restarting"])

    def test_authorization_choice_is_local_and_explicit(self):
        payload = {"email": "fixture@example.com", "system_browser": True}
        with patch.object(self.server.login_manager, "enqueue", return_value={"state": "queued"}) as enqueue:
            self.assertEqual(self.request("POST", "/api/accounts/login", payload,
                                          headers={"Origin": "https://example.com"})[0], 403)
            self.assertEqual(self.request("POST", "/api/accounts/login", {**payload, "system_browser": "false"})[0], 400)
            enqueue.assert_not_called()
            self.assertEqual(self.request("POST", "/api/accounts/login", payload)[0], 200)
            enqueue.assert_called_once_with(payload["email"], system_browser=True)
