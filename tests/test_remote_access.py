"""All endpoints, cookies, identities and desktop actions in these tests are local fixtures."""
import http.client
import http.server
import io
import json
import os
import queue
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from codex_switcher import settings
from codex_switcher.api import create_server
from codex_switcher.remote_access import RemoteAccess
from codex_switcher.remote_gate import AccessGate, MAX_DEVICES, WAIT_SECONDS, check_write, remote_json
from codex_switcher.store import AccountStore
from test_api import _FakeDesktop

HOST = "a"*32 + ".fixture.opentunnel.xyz"
INVITE = "b"*43
URL = "https://" + HOST + "/#" + INVITE


class GateTests(unittest.TestCase):
    def setUp(self):
        self.now = 999
        self.gate = AccessGate(clock=lambda: self.now)
        self.gate.activate(URL, self.now + 4800)

    def test_pending_does_not_mean_allowed_and_not_implicitly_renewed(self):
        self.assertIsNone(self.gate.request("wrong", "test"))
        token, code = self.gate.request(INVITE, "test Android")
        self.assertEqual(self.gate.check(token), "pending")
        device, = self.gate.list()
        self.assertEqual((device["name"], device["code"]), ("Android", code))
        self.assertNotIn(token, str(device))
        self.assertFalse(self.gate.decide("other", True))
        self.now += WAIT_SECONDS
        self.assertEqual(self.gate.check(token), "invalid")
        self.assertFalse(self.gate.decide(device["id"], True))

    def test_expiry_and_revocation_are_per_device(self):
        a, _ = self.gate.request(INVITE, "iPhone")
        b, _ = self.gate.request(INVITE, "Windows")
        first, second = self.gate.list()
        self.assertTrue(self.gate.decide(first["id"], True))
        self.assertEqual(self.gate.check(a), "allowed")
        self.assertEqual(self.gate.check(b), "pending")
        self.assertTrue(self.gate.decide(second["id"], False))
        self.assertEqual(self.gate.check(b), "invalid")
        self.assertEqual(self.gate.check(a), "allowed")
        self.now += 4800
        self.assertFalse(self.gate.matches(HOST))
        self.assertEqual(self.gate.check(a), "invalid")
        self.assertIsNone(self.gate.request(INVITE, "Windows"))

    def test_unlimited_gate_retains_approvals_but_not_pending_requests(self):
        self.gate.activate(URL, None)
        allowed, _ = self.gate.request(INVITE, "Windows")
        pending, _ = self.gate.request(INVITE, "iPhone")
        device, _ = self.gate.list()
        self.assertTrue(self.gate.decide(device["id"], True))
        self.now += 365 * 24 * 60 * 60
        self.assertTrue(self.gate.matches(HOST))
        self.assertEqual(self.gate.check(allowed), "allowed")
        self.assertEqual(self.gate.check(pending), "invalid")
        self.assertTrue(self.gate.decide(device["id"], False))
        self.assertEqual(self.gate.check(allowed), "invalid")
        self.gate.close()
        self.assertFalse(self.gate.matches(HOST))
        self.assertIsNone(self.gate.request(INVITE, "iPad"))

    def test_limit_releases_after_timeouts(self):
        for _ in range(MAX_DEVICES):
            self.assertTrue(self.gate.request(INVITE, "iPhone"))
        self.assertIsNone(self.gate.request(INVITE, "iPhone"))
        self.now += WAIT_SECONDS
        self.assertTrue(self.gate.request(INVITE, "iPhone"))

    def test_status_keeps_live_queue_and_guide_without_credential_material(self):
        session = {"id": "s1", "email": "example@example.test", "status": "waiting_for_input"}
        raw = {"sessions": [{**session, "verification_url": "private", "device_code": "private",
                             "challenge": {"value": "private"}, "codex_home": "private"}],
               "queue": [{"position": 1, "email": "fixture@example.test"}]}
        result = remote_json("/api/login/status", raw)
        self.assertEqual(result["sessions"], [session])
        self.assertEqual(result["queue"], raw["queue"])
        self.assertNotIn("private", str(result))
        guide = {"show_guide": True, "completed": False, "step": 1}
        self.assertEqual(remote_json("/api/setup/status", guide), guide)

    def test_local_values_are_never_forwarded(self):
        data = {"login": {"device_code": "private"}, "profiles": [{"password": "private"}],
                "account": {"totp": "private"}, "events": [{"refresh_token": "private"}]}
        self.assertNotIn("private", str(remote_json("/api/accounts", data)))
        self.assertIn("private", str(data))
        self.assertFalse(check_write("/api/settings", {"values": {"usage_url": "private"}}))
        self.assertFalse(check_write("/api/settings", {"clear": ["codex_exe"]}))
        self.assertFalse(check_write("/api/accounts/update", {"password": "private"}))
        self.assertTrue(check_write("/api/accounts/update", {"email": "a@example.test", "note": "test"}))
        self.assertTrue(check_write("/api/accounts/import", {"text": "a@example.test|pw", "identity_type": "personal"}))
        self.assertFalse(check_write("/api/accounts/import", {"text": "a@example.test|pw", "import_local": True}))
        self.assertTrue(check_write("/api/accounts/add", {
            "email": "a@example.test", "password": "pw", "totp": "JBSWY3DPEHPK3PXP",
            "identity_type": "personal", "tags": "t", "note": "n", "priority": 100, "disabled": False,
        }))
        self.assertFalse(check_write("/api/accounts/add", {"email": "a@example.test", "unexpected": True}))
        self.assertTrue(check_write("/api/accounts/login", {"email": "a@example.test", "identity_type": "personal"}))
        self.assertTrue(check_write("/api/accounts/login", {"email": "a@example.test", "system_browser": False}))
        self.assertFalse(check_write("/api/accounts/login", {"email": "a@example.test", "system_browser": True}))
        self.assertTrue(check_write("/api/login/cancel", {"session_id": "s1"}))
        self.assertFalse(check_write("/api/login/cancel", {"session_id": "s1", "extra": 1}))


class FakeWorker:
    def __init__(self):
        self.events = queue.Queue()
        self.stdin = io.BytesIO()
        self.stdout = self
        self.stopped = threading.Event()

    def emit(self, kind, **data):
        self.events.put(json.dumps({"type": kind, **data}).encode() + b"\n")

    def ready(self):
        self.emit("ready", url=URL, qr=["1"*37]*37)

    def readline(self, _):
        return self.events.get(timeout=20)

    def close(self):
        pass

    def poll(self):
        return 0 if self.stopped.is_set() else None

    def wait(self, timeout):
        self.stopped.wait(timeout)

    def terminate(self):
        self.stopped.set()
        self.events.put(b"")


def wait_for(predicate):
    end = time.monotonic() + 3
    while time.monotonic() < end:
        if predicate():
            return
        time.sleep(.01)
    raise AssertionError("Timed out waiting for test worker")


class LifecycleTests(unittest.TestCase):
    def setUp(self):
        self.proc = FakeWorker()
        self.launch = Mock(return_value=self.proc)
        self.remote = RemoteAccess(http.server.BaseHTTPRequestHandler, launch=self.launch)
        self.addCleanup(self.remote.close)

    def test_single_start_reconnect_stop_and_close(self):
        self.assertEqual(self.remote.status(), {"phase": "idle"})
        self.launch.assert_not_called()
        self.remote.start(10)
        self.proc.ready()
        wait_for(lambda: self.remote.status()["phase"] == "ready")
        self.remote.start(0)  # A second start must not silently extend a timed share.
        self.assertEqual(self.remote.status()["minutes"], 10)
        self.assertGreater(self.remote.status()["expires"], time.time() * 1000)
        self.assertEqual(self.remote._active.timer.interval, 600)
        self.launch.assert_called_once_with()
        self.assertNotIn("url", self.remote.status())
        self.assertEqual(self.remote.status(details=True)["url"], URL)
        self.proc.emit("reconnecting")
        wait_for(lambda: self.remote.status()["phase"] == "reconnecting")
        self.proc.emit("connected")
        wait_for(lambda: self.remote.status()["phase"] == "ready")
        self.assertEqual(self.remote.status(details=True)["url"], URL)
        self.remote.stop()
        self.assertTrue(self.proc.stopped.is_set())
        self.assertEqual(self.remote.status(details=True), {"phase": "stopped"})
        self.remote.close()
        with self.assertRaises(ValueError):
            self.remote.start(10)

    def test_unlimited_cancels_startup_deadline_and_survives_reconnect(self):
        self.remote.start(0)
        run = self.remote._active
        initial = run.timer
        self.assertEqual(initial.interval, 135)
        self.proc.ready()
        wait_for(lambda: self.remote.status()["phase"] == "ready")
        self.assertTrue(initial.finished.is_set())
        self.assertIsNone(run.timer)
        # A callback already waiting for the lock must also lose to ready.
        initial.function(*initial.args)
        for event, phase in (("reconnecting", "reconnecting"), ("connected", "ready")):
            self.proc.emit(event)
            wait_for(lambda: self.remote.status()["phase"] == phase)
            state = self.remote.status(details=True)
            self.assertEqual(state["minutes"], 0)
            self.assertIsNone(state["expires"])
            self.assertEqual(state["url"], URL)
        self.remote.stop()
        self.assertTrue(self.proc.stopped.is_set())
        self.assertFalse(run.gate.matches(HOST))
        self.assertEqual(self.remote.status(details=True), {"phase": "stopped"})

    def test_reject_invalid_duration_or_url(self):
        for minutes in (None, False, True, -1, 3, "0", "60", 0.0, 1.1):
            with self.assertRaises(ValueError):
                self.remote.start(minutes)
        self.launch.assert_not_called()
        self.remote.start(10)
        self.proc.emit("ready", url="https://other.invalid/#private", qr=["1"*37]*37)
        wait_for(self.proc.stopped.is_set)
        self.assertEqual(self.remote.status(details=True), {"phase": "failed"})

    def test_cancel_while_launching(self):
        started, release = threading.Event(), threading.Event()
        def launch():
            started.set()
            release.wait(2)
            return self.proc
        self.launch.side_effect = launch
        self.remote.start(60)
        self.assertTrue(started.wait(2))
        self.remote.stop()
        release.set()
        wait_for(self.proc.stopped.is_set)
        self.assertEqual(self.remote.status()["phase"], "stopped")

    def test_worker_failure_does_not_expose_its_exception(self):
        for error, phase in [(FileNotFoundError("private"), "missing"), (OSError("private"), "failed")]:
            self.launch.side_effect = error
            self.remote.start(10)
            wait_for(lambda: self.remote.status()["phase"] == phase)
            self.assertEqual(self.remote.status(details=True), {"phase": phase})


class RemoteApiTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.addCleanup(settings.reset_cache)
        path = Path(temp.name)
        env = patch.dict(os.environ, {"CODEX_SWITCHER_DATA": str(path), "CODEX_SWITCHER_AUTH": str(path/"none"),
                                      "CODEX_SWITCHER_ENABLE_AUTO_SWITCH": "0"})
        env.start()
        self.addCleanup(env.stop)
        settings.reset_cache()
        self.store = AccountStore(path / "store.sqlite3")
        self.addCleanup(self.store.close)
        self.goals = Mock()
        self.goals.list.return_value = {"resume_queue": {"items": [{"title": "检查页面", "state": "running"}]}}
        self.goals.pause.return_value = {"ok": True, "paused": ["fixture-id"]}
        self.server = create_server(self.store, path / "none", "127.0.0.1", 0, desktop_client=_FakeDesktop(),
                                    goal_resume=self.goals)
        self.addCleanup(self.server.server_close)
        self.remote = self.server.remote_access
        self.proc = FakeWorker()
        self.launch = Mock(return_value=self.proc)
        self.remote._launch = self.launch
        threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": .04}, daemon=True).start()
        self.addCleanup(self.server.shutdown)
        self.cookie = ""

    def call(self, path, body=None, *, local=False, headers=None, method=None):
        port = self.server.server_port if local else self.port
        host = "127.0.0.1:" + str(port) if local else HOST
        given = {"Host": host, "Content-Type": "application/json",
                 "Origin": ("http://" if local else "https://") + host}
        if local:
            given["X-Switcher-Remote"] = "dashboard"
        elif self.cookie:
            given["Cookie"] = self.cookie
        given.update(headers or {})
        connection = http.client.HTTPConnection("127.0.0.1", port, timeout=4)
        try:
            connection.request(method or ("GET" if body is None else "POST"), path,
                               body=json.dumps(body) if body is not None else None, headers=given)
            response = connection.getresponse()
            content = response.read()
            if "application/json" in response.headers.get("Content-Type", ""):
                content = json.loads(content)
            if not local or path.startswith("/api/remote/"):
                self.assertNotIn("Access-Control-Allow-Origin", response.headers)
            if cookie := response.headers.get("Set-Cookie"):
                for flag in ("Secure", "HttpOnly", "SameSite=Strict"):
                    self.assertIn(flag, cookie)
                self.cookie = cookie.split(";")[0]
            return response.status, content
        finally:
            connection.close()

    def control(self, key, **extra):
        return self.call("/api/remote/" + key, {"confirm": True, **extra}, local=True)

    def open(self, **options):
        self.assertEqual(self.control("start", **options)[0], 200)
        self.proc.ready()
        wait_for(lambda: self.remote.status()["phase"] == "ready")
        init = json.loads(self.proc.stdin.getvalue())
        self.assertEqual(set(init), {"port", "proof"})
        self.port = init["port"]
        self.assertNotEqual(self.port, self.server.server_port)

    def pair(self):
        code, response = self.call("/_switcher/pair", {"invite": INVITE})
        self.assertEqual(code, 200)
        self.assertEqual(response["state"], "pending")
        self.assertEqual(self.call("/_switcher/check", {})[1], response)
        self.assertEqual(self.call("/_switcher/pair", {"invite": INVITE})[1], response)
        self.assertEqual(len(self.remote.status(details=True)["devices"]), 1)
        details = self.call("/api/remote/details", local=True)[1]
        device = details["devices"][0]
        self.assertEqual(response["code"], device["code"])
        self.assertNotIn(self.cookie.split("=")[1], str(details))
        self.assertEqual(self.call("/api/accounts")[0], 401)
        self.assertEqual(self.control("approve", device_id=device["id"])[0], 200)
        self.assertEqual(self.call("/_switcher/check", {})[1]["state"], "allowed")
        return device["id"]

    def test_local_only_controls_and_no_automatic_connection(self):
        self.assertEqual(self.call("/api/remote/status", local=True), (200, {"ok": True, "phase": "idle"}))
        self.assertEqual(self.call("/api/remote/start", local=True, method="OPTIONS")[0], 204)
        for headers in ({"X-Switcher-Remote": ""}, {"Origin": "null"}, {"Origin": "https://other.invalid"},
                        {"Sec-Fetch-Site": "cross-site"}):
            self.assertEqual(self.call("/api/remote/start", {"confirm": True}, local=True, headers=headers)[0], 403)
        for body in ({}, {"confirm": False}, {"confirm": True, "minutes": 3}, {"confirm": True, "port": 8787}):
            self.assertEqual(self.call("/api/remote/start", body, local=True)[0], 400)
        self.launch.assert_not_called()

    def test_unlimited_requires_explicit_zero_and_device_approval(self):
        for value in [None, False, "0", 0.0]:
            self.assertEqual(self.control("start", minutes=value)[0], 400)
        self.open(minutes=0)
        status = self.call("/api/remote/status", local=True)[1]
        self.assertEqual(status["minutes"], 0)
        self.assertIsNone(status["expires"])
        self.assertNotIn("url", status)
        self.assertEqual(self.call("/api/goals")[0], 401)
        self.pair()
        self.assertEqual(self.call("/api/goals")[0], 200)
        self.server.shutdown()
        self.server.server_close()
        self.assertTrue(self.proc.stopped.is_set())
        self.assertNotIn("url", self.remote.status(details=True))

    def test_same_html_and_real_handler_after_approval(self):
        self.open()
        self.assertEqual(self.remote.status()["minutes"], 480)
        self.assertNotIn(b'api/accounts/quotas', self.call("/")[1])
        self.assertEqual(self.call("/api/goals")[0], 401)
        self.assertEqual(self.call("/_switcher/pair", {"invite": "wrong"})[0], 403)
        device = self.pair()
        self.assertEqual(self.call("/"), self.call("/", local=True))
        for route in ["/api/accounts", "/api/goals", "/api/theme"]:
            self.assertEqual(self.call(route), self.call(route, local=True))
        self.assertEqual(self.call("/api/goals/pause", {"thread_ids": ["fixture-id"]})[0], 400)
        self.goals.pause.assert_not_called()
        result = self.call("/api/goals/pause", {"thread_ids": ["fixture-id"], "confirm": True})
        self.assertEqual(result[0], 200)
        self.goals.pause.assert_called_once_with(["fixture-id"])
        self.assertEqual(self.call("/api/theme", {"theme": "light"})[0], 200)
        self.assertEqual(self.call("/api/theme", local=True)[1]["theme"], "light")
        self.control("revoke", device_id=device)
        self.assertEqual(self.call("/api/accounts")[0], 401)
        self.assertEqual(self.call("/api/accounts", local=True)[0], 200)

    def test_local_secrets_and_control_plane_remain_local(self):
        self.open()
        self.pair()
        for path in ["/api/remote/details", "/api/remote/status", "/api/sms/status", "/api/config"]:
            self.assertEqual(self.call(path)[0], 403)
        for path in ["/api/accounts/credentials", "/api/app/exit", "/api/remote/approve",
                     "/api/remote/start", "/api/setup/import", "/api/accounts/totp/import",
                     "/api/accounts/totp/setup", "/api/login/code", "/api/login/manual"]:
            self.assertEqual(self.call(path, {"confirm": True})[0], 403)
        self.assertEqual(self.call("/api/settings", {"values": {"usage_url": "private"}, "confirm": True})[0], 400)
        self.assertEqual(self.call("/api/accounts", headers={"Host":"other.invalid"})[0], 403)
        self.assertEqual(self.call("/api/theme", {"theme": "light"}, headers={"Origin":"null"})[0], 403)
        self.assertEqual(self.call("/_switcher/leave", {})[0], 200)
        self.assertEqual(self.call("/api/goals")[0], 401)

    def test_remote_account_import_add_and_login_control_keep_secrets_local(self):
        self.open()
        for path, body in (
            ("/api/accounts/import", {"text": "alice@example.test|pw-secret-1"}),
            ("/api/accounts/add", {"email": "carol@example.test", "password": "pw"}),
            ("/api/accounts/login", {"email": "alice@example.test"}),
            ("/api/login/cancel", {"session_id": "sess-1"}),
        ):
            self.assertEqual(self.call(path, body)[0], 401)

        self.pair()
        status, imported = self.call("/api/accounts/import", {
            "text": "alice@example.test|pw-secret-1|JBSWY3DPEHPK3PXP\nbob@example.test|pw-secret-2",
            "identity_type": "personal",
        })
        self.assertEqual(status, 200)
        self.assertEqual((imported["inserted"], imported["updated"], imported["errors"]), (2, 0, []))
        for secret in ("pw-secret-1", "pw-secret-2", "JBSWY3DPEHPK3PXP"):
            self.assertNotIn(secret, str(imported))
        alice = self.store.get("alice@example.test")
        self.assertIsNotNone(alice)
        self.assertTrue(alice["has_password"])
        self.assertTrue(alice["has_totp"])
        self.assertIsNotNone(self.store.get("bob@example.test"))

        self.assertEqual(self.call("/api/accounts/import", {"text": "c@example.test|pw", "import_local": True})[0], 400)

        status, added = self.call("/api/accounts/add", {
            "email": "carol@example.test",
            "password": "pw-secret-3",
            "totp": "JBSWY3DPEHPK3PXP",
            "identity_type": "personal",
            "tags": "work",
            "note": "phone",
            "priority": 120,
            "disabled": False,
        })
        self.assertEqual(status, 200)
        self.assertEqual(added["result"], "inserted")
        self.assertEqual(added["account"]["email"], "carol@example.test")
        self.assertTrue(added["account"]["has_password"])
        self.assertTrue(added["account"]["has_totp"])
        for secret in ("pw-secret-3", "JBSWY3DPEHPK3PXP"):
            self.assertNotIn(secret, str(added))

        # Test auto-login on import, /api/accounts/login, and /api/login/cancel with secret stripping.
        mock_login = Mock()
        mock_login.concurrency.return_value = 2
        mock_login.list.return_value = []
        mock_login.queue_info.return_value = []
        mock_login.active_map.return_value = {}
        mock_login.cancel.return_value = True
        mock_login.enqueue.side_effect = lambda email, **kw: {
            "state": "active",
            "email": email,
            "session": {
                "id": "sess-1",
                "email": email,
                "status": "waiting_for_input",
                "device_code": "SECRET-CODE",
                "verification_url": "https://secret.invalid/device",
                "challenge": {"id": "c1", "kind": "totp"},
                "codex_home": "C:\\secret\\home",
                "attempt_errors": [{"phase": "signing_in", "detail": "secret-detail"}],
            },
        }
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        login_store = AccountStore(Path(temp.name) / "store.sqlite3")
        self.addCleanup(login_store.close)
        server = create_server(login_store, Path(temp.name) / "none", "127.0.0.1", 0,
                               login_manager=mock_login, desktop_client=_FakeDesktop(), goal_resume=self.goals)
        self.addCleanup(server.server_close)
        self.proc = FakeWorker()
        server.remote_access._launch = Mock(return_value=self.proc)
        threading.Thread(target=server.serve_forever, kwargs={"poll_interval": .04}, daemon=True).start()
        self.addCleanup(server.shutdown)
        self.server = server
        self.remote = server.remote_access
        self.cookie = ""
        self.open()
        self.pair()

        with patch("codex_switcher.config.auto_login_on_import", return_value=True):
            status, res = self.call("/api/accounts/import", {
                "text": "dave@example.test|pw-secret-4|JBSWY3DPEHPK3PXP",
                "identity_type": "personal",
            })
        self.assertEqual(status, 200)
        self.assertEqual(res["login_queued"], ["dave@example.test"])
        for secret in ("pw-secret-4", "JBSWY3DPEHPK3PXP", "SECRET-CODE", "https://secret.invalid",
                       "secret\\home", "secret-detail"):
            self.assertNotIn(secret, str(res))
        self.assertNotIn("challenge", str(res["login_tasks"]))
        self.assertNotIn("attempt_errors", str(res["login_tasks"]))

        mock_login.enqueue.reset_mock()
        self.assertEqual(self.call("/api/accounts/login", {
            "email": "dave@example.test", "system_browser": True,
        })[0], 400)
        mock_login.enqueue.assert_not_called()

        status, login_res = self.call("/api/accounts/login", {
            "email": "dave@example.test", "identity_type": "personal",
        })
        self.assertEqual(status, 200)
        mock_login.enqueue.assert_called_once()
        for secret in ("SECRET-CODE", "https://secret.invalid", "secret\\home", "secret-detail"):
            self.assertNotIn(secret, str(login_res))
        self.assertNotIn("challenge", str(login_res["login"]))

        status, cancel_res = self.call("/api/login/cancel", {"session_id": "sess-1"})
        self.assertEqual(status, 200)
        self.assertTrue(cancel_res["cancelled"])
        mock_login.cancel.assert_called_once_with("sess-1")

    def test_server_close_terminates_share(self):
        self.open()
        self.pair()
        self.server.shutdown()
        self.server.server_close()
        self.assertTrue(self.proc.stopped.is_set())
        self.assertNotIn("url", self.remote.status(details=True))
        with self.assertRaises(OSError):
            self.call("/api/theme")
