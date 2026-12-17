"""Access control in front of the normal Switcher HTTP handler."""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import secrets
import socket
import threading
import time
from http.cookies import SimpleCookie, CookieError
from http.server import ThreadingHTTPServer
from pathlib import Path

from .remote_state import MAX_DEVICES, ShareStorageError


COOKIE = "__Host-switcher"
WAIT_SECONDS = 120
DEVICE_COOKIE_SECONDS = 400 * 24 * 60 * 60
# Controller, credential export, manual codes, SMS codes and machine configuration stay local.
# New APIs require review before they are remotely reachable.
GET_ROUTES = frozenset({
    "/", "/api/status", "/api/health", "/api/quota", "/api/quota/history",
    "/api/accounts", "/api/accounts/quotas", "/api/snapshots", "/api/accounts/trash",
    "/api/desktop/status", "/api/goals", "/api/auto-switch/status", "/api/theme",
    "/api/settings", "/api/setup/status", "/api/login/status", "/api/app/startup",
    "/api/extension/status", "/api/tasks/detail", "/api/tasks/models", "/api/tasks/image", "/api/updates/status",
})
POST_ROUTES = frozenset({
    "/api/theme", "/api/switch", "/api/desktop/restart", "/api/settings",
    "/api/switching/toggle", "/api/quota/reset", "/api/profiles/update", "/api/profiles/delete",
    "/api/accounts/update", "/api/accounts/reorder", "/api/accounts/delete",
    "/api/accounts/import", "/api/accounts/add", "/api/accounts/login", "/api/login/cancel",
    "/api/accounts/trash/restore", "/api/accounts/trash/purge",
    "/api/goals/resume", "/api/goals/register", "/api/goals/pause", "/api/goals/interrupt",
    "/api/goals/remove", "/api/goals/cancel-queued", "/api/goals/cancel", "/api/goals/auto-resume",
    "/api/goals/create", "/api/tasks/manage", "/api/tasks/registration", "/api/tasks/message", "/api/tasks/withdraw",
    "/api/tasks/goal", "/api/tasks/nudge", "/api/tasks/model", "/api/tasks/answer",
    "/api/updates/check", "/api/updates/install", "/api/updates/cancel",
})
REMOTE_SETTINGS = frozenset({
    "enable_auto_switch", "auto_switch_interval", "auto_switch_cooldown", "auto_switch_max_per_hour",
    "auto_switch_max_probes", "auto_switch_failure_threshold", "predictive_switch", "predictive_threshold",
    "restart_desktop", "restart_desktop_timeout", "enable_auto_reset", "auto_reset_secondary_threshold",
    "auto_reset_min_wait_hours", "auto_reset_max_per_week", "auto_reset_before_switch",
    "enable_goal_resume", "goal_resume_start_timeout", "goal_resume_wake_desktop",
    "goal_resume_watchdog", "goal_resume_watch_interval", "goal_resume_watch_ttl",
    "auto_resume_after_switch", "quota_cache_ttl", "pool_quota_ttl",
})
LOCAL_ONLY = "此操作需要在电脑本机完成。"


def check_write(path, data):
    if path.startswith("/api/updates/"):
        keys = {"/api/updates/check": {"confirm"}, "/api/updates/install": {"confirm", "target"},
                "/api/updates/cancel": {"confirm", "job"}}
        return path in keys and set(data) == keys[path]
    if path == "/api/settings":
        values, clear = data.get("values", {}), data.get("clear", [])
        return (isinstance(values, dict) and isinstance(clear, list)
                and all(isinstance(key, str) and key in REMOTE_SETTINGS for key in [*values, *clear]))
    if path == "/api/accounts/update":
        return set(data) <= {"email", "identity_type", "tags", "note", "priority", "disabled"}
    if path == "/api/accounts/import":
        return set(data) <= {"text", "identity_type", "profile_id", "workspace_id"}
    if path == "/api/accounts/add":
        return set(data) <= {"email", "password", "totp", "identity_type", "profile_id", "workspace_id",
                             "tags", "note", "priority", "disabled"}
    if path == "/api/accounts/login":
        return (set(data) <= {"email", "identity_type", "profile_id", "workspace_id", "system_browser"}
                and not data.get("system_browser"))
    if path == "/api/login/cancel":
        return set(data) <= {"session_id"}
    return True


# Keep the ordinary response structure, including active and queued login states.
# Authorization material and machine-specific keys never leave the local service.
LOCAL_FIELDS = frozenset({
    "token", "access_token", "refresh_token", "id_token", "password", "totp",
    "device_code", "user_code", "verification_uri", "verification_url",
    "verification_uri_complete", "login_url", "auth_url", "last_code", "sms_code",
    "api_key", "secret_key", "challenge", "code_verifier", "cookie", "cookies",
    "codex_home", "attempt_errors", "quota_url",
})


def _public_values(value):
    if isinstance(value, list):
        return [_public_values(x) for x in value]
    if not isinstance(value, dict):
        return value
    return {k: _public_values(v) for k, v in value.items() if k not in LOCAL_FIELDS}


def remote_json(path, data):
    if path == "/api/settings" and "items" in data:
        data = {**data, "items": [item for item in data["items"] if item.get("key") in REMOTE_SETTINGS]}
    if data.get("error") == "internal_error":
        return {"ok": False, "error": "internal_error", "message": "操作失败，请在电脑上查看服务日志。"}
    return _public_values(data)


def _fingerprint(token):
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _cookie(headers):
    jar = SimpleCookie()
    try:
        jar.load(headers.get("Cookie", ""))
    except CookieError:
        return ""
    return jar[COOKIE].value if COOKIE in jar else ""


def _device_name(agent):
    for label, word in (("iPhone", "iPhone"), ("iPad", "iPad"), ("Android", "Android"),
                        ("Windows", "Windows"), ("Mac", "Macintosh"), ("Linux", "Linux")):
        if word in agent:
            return label
    return "浏览器"


class AccessGate:
    """A link requests access. Only an explicit local approval grants it."""

    def __init__(self, *, clock=time.time):
        self._lock = threading.RLock()
        self._clock = clock
        self._devices = {}
        self._save = None
        self._host = ""
        self._invite = ""
        self._expires = 0
        self.proof = secrets.token_hex(32)

    def activate(self, url, expires, *, approved=None, save=None):
        host, invite = url.removeprefix("https://").split("/#")
        with self._lock:
            self._devices = {key: dict(item) for key, item in (approved or {}).items()}
            self._save = save
            self._host = host
            self._invite = _fingerprint(invite)
            self._expires = expires

    def close(self):
        with self._lock:
            self._host = self._invite = ""
            self._devices.clear()
            self._save = None

    def permanent(self):
        with self._lock:
            return bool(self._host and self._expires is None and self._save is not None)

    def _commit_devices(self, devices):
        # Called under the gate lock. Persist before acknowledging grants or
        # revocations so a failed write is visible and can be retried.
        if self._save:
            self._save({k: v for k, v in devices.items() if v["state"] == "allowed"})
        self._devices = devices

    def _prune(self):
        now = self._clock()
        if self._expires is not None and now >= self._expires:
            self.close()
        for key, item in list(self._devices.items()):
            if item["state"] == "pending" and now - item["created"] >= WAIT_SECONDS:
                del self._devices[key]

    def matches(self, host):
        with self._lock:
            self._prune()
            return bool(host and host == self._host)

    def list(self):
        with self._lock:
            self._prune()
            return [dict(item) for item in self._devices.values()]

    def request(self, invite, agent):
        with self._lock:
            self._prune()
            if (not self._host or not isinstance(invite, str) or len(invite) != 43 or
                    not hmac.compare_digest(_fingerprint(invite), self._invite)):
                return None
            if len(self._devices) >= MAX_DEVICES:
                return None
            token = secrets.token_urlsafe(32)
            codes = {d["code"] for d in self._devices.values() if d["state"] == "pending"}
            code = f"{secrets.randbelow(1000000):06d}"
            while code in codes:
                code = f"{secrets.randbelow(1000000):06d}"
            now = int(self._clock())
            self._devices[_fingerprint(token)] = {
                "id": secrets.token_hex(12), "name": _device_name(agent), "code": code,
                "state": "pending", "created": now, "last": now,
            }
            return token, code

    def check(self, token):
        with self._lock:
            self._prune()
            item = self._devices.get(_fingerprint(token))
            if not item:
                return "invalid"
            if item["state"] == "allowed":
                item["last"] = int(self._clock())
            return item["state"]

    def device_id(self, token):
        with self._lock:
            self._prune()
            row = self._devices.get(_fingerprint(token))
            return row["id"] if row and row["state"] == "allowed" else ""

    def pending_code(self, token):
        with self._lock:
            self._prune()
            item = self._devices.get(_fingerprint(token))
            return item["code"] if item and item["state"] == "pending" else ""

    def decide(self, device_id, allow):
        with self._lock:
            self._prune()
            for key, item in self._devices.items():
                if item["id"] != device_id:
                    continue
                devices = self._devices.copy()
                if allow:
                    if item["state"] != "pending":
                        return False
                    devices[key] = {**item, "state": "allowed", "last": int(self._clock())}
                    devices[key].pop("code", None)
                else:
                    del devices[key]
                self._commit_devices(devices)
                return True
            return False

    def leave(self, token):
        with self._lock:
            key = _fingerprint(token)
            if key in self._devices:
                devices = self._devices.copy()
                del devices[key]
                self._commit_devices(devices)


class _RemoteHandler:
    remote_request = True
    timeout = 20

    def log_message(self, *_):
        pass

    def end_headers(self):
        # Refresh the browser lifetime on an approved dashboard visit, not on
        # every polling request. Cleared or revoked cookies cannot be renewed.
        if getattr(self, "_remember", None):
            self.send_header("Set-Cookie", f"{COOKIE}={self._remember}; Path=/; Secure; HttpOnly; "
                             f"SameSite=Strict; Max-Age={DEVICE_COOKIE_SECONDS}")
            self._remember = None
        self.send_header("Cache-Control", "no-store")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Security-Policy", "default-src 'none'; style-src 'unsafe-inline'; "
                         "script-src 'unsafe-inline'; img-src data:; connect-src 'self'; "
                         "form-action 'none'; base-uri 'none'; frame-ancestors 'none'")
        super().end_headers()

    def _reply(self, status, payload, cookie=None):
        html = isinstance(payload, bytes)
        body = payload if html else json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", ("text/html" if html else "application/json") + "; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        if cookie is not None:
            self.send_header("Set-Cookie", f"{COOKIE}={cookie}; Path=/; Secure; HttpOnly; SameSite=Strict"
                             + ("" if cookie else "; Max-Age=0"))
        self.end_headers()
        self.wfile.write(body)

    def _deny(self, status=403, message=LOCAL_ONLY):
        self._reply(status, {"ok": False, "error": "remote_denied", "message": message})

    def _authorize(self, write=False):
        self._remember = None
        gate = self.server.gate
        path = self.path.split("?", 1)[0]
        host = self.headers.get("Host", "")
        if not write and path == "/_switcher/ready" and host == f"127.0.0.1:{self.server.server_port}":
            challenge = self.headers.get("X-Switcher-Challenge", "")
            if not re.fullmatch("[0-9a-f]{48}", challenge):
                return self._deny()
            proof = hmac.new(gate.proof.encode(), challenge.encode(), "sha256").hexdigest()
            self.send_response(204)
            self.send_header("X-Switcher-Proof", proof)
            self.end_headers()
            return False
        if (not gate.matches(host) or len(self.headers.get_all("Host", [])) != 1 or
                self.headers.get("Transfer-Encoding") is not None):
            return self._deny()
        origin = self.headers.get("Origin")
        if (write or origin) and origin != "https://" + host:
            return self._deny()
        if write:
            if self.headers.get_content_type() != "application/json":
                return self._deny(415)
            if len(self.headers.get_all("Content-Length", [])) != 1:
                return self._deny(400)
        token = _cookie(self.headers)
        pairing = write and path in {"/_switcher/pair", "/_switcher/check", "/_switcher/leave"}
        if pairing:
            # On Windows, closing a connection with unread POST bytes can
            # discard the response. Read even a polling request's empty {}.
            # Reject truncated frames before renewing or revoking a device.
            try:
                size = int(self.headers["Content-Length"])
                if not 0 < size <= 512:
                    return self._deny(400)
                raw = self.rfile.read(size)
                if len(raw) != size or not isinstance(data := json.loads(raw), dict):
                    return self._deny(400)
            except ValueError:
                return self._deny(400)
        state = gate.check(token)
        if pairing:
            if path == "/_switcher/leave":
                try:
                    gate.leave(token)
                except ShareStorageError:
                    return self._deny(503, "未能保存退出状态，请重试或在电脑上撤销此设备。")
                return self._reply(200, {"state": "invalid"}, "")
            if state == "pending":
                return self._reply(200, {"state": state, "code": gate.pending_code(token)})
            if path == "/_switcher/check" or state == "allowed":
                if state == "allowed" and gate.permanent():
                    self._remember = token
                return self._reply(200, {"state": state})
            try:
                result = gate.request(data.get("invite"), self.headers.get("User-Agent", ""))
            except ValueError:
                return self._deny(400)
            if result is None:
                return self._deny(403, "链接无效、已过期或设备数量已达上限。")
            cookie, code = result
            return self._reply(200, {"state": "pending", "code": code}, cookie)
        if state != "allowed":
            if not write and path == "/":
                return self._reply(200, Path(__file__).with_name("remote_pair.html").read_bytes())
            return self._deny(401, "远程访问未授权或已断开。")
        if not write and path == "/" and gate.permanent():
            self._remember = token
        if not write and re.fullmatch(r"/api/login/session/[a-zA-Z0-9_-]{1,80}", path):
            return True
        if path.startswith("/api/updates/"):
            self.update_actor = gate.device_id(token)
            if not self.update_actor:
                return self._deny(401)
        if path not in (POST_ROUTES if write else GET_ROUTES):
            return self._deny()
        return True

    def do_GET(self):
        if self._authorize():
            super().do_GET()

    def do_POST(self):
        if self._authorize(write=True):
            super().do_POST()

    def do_OPTIONS(self):
        self._deny()


class RemoteServer(ThreadingHTTPServer):
    allow_reuse_address = False
    allow_reuse_port = False
    daemon_threads = True
    request_queue_size = 32

    def __init__(self, handler, gate):
        self.gate = gate
        self._slots = threading.BoundedSemaphore(32)
        super().__init__(("127.0.0.1", 0), type("RemoteHandler", (_RemoteHandler, handler), {}))

    def server_bind(self):
        if os.name == "nt":
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()

    def process_request(self, request, client_address):
        if not self._slots.acquire(blocking=False):
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except Exception:
            self._slots.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._slots.release()
