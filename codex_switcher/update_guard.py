"""Keep Switcher transactions and update handoff mutually exclusive."""
from __future__ import annotations

from collections import Counter
from contextlib import contextmanager
import ctypes
import os
import threading
import time


class ActivityGate:
    def __init__(self, *, closed=False):
        self._lock = threading.Lock()
        self._closed = closed
        self._active = Counter()
        self._seen = time.monotonic()
        self._dirty = {}

    @contextmanager
    def using(self, name, *, user=False):
        with self._lock:
            admitted = not self._closed
            if admitted:
                self._active[name] += 1
                if user:
                    self._seen = time.monotonic()
        try:
            yield admitted
        finally:
            if admitted:
                with self._lock:
                    self._active[name] -= 1
                    if not self._active[name]:
                        del self._active[name]

    def heartbeat(self, tab, dirty, draft=False):
        with self._lock:
            self._seen = time.monotonic()
            if dirty or draft:
                self._dirty[tab] = (self._seen + 90, dirty)
            else:
                self._dirty.pop(tab, None)
            self._dirty = dict(list((k, v) for k, v in self._dirty.items() if v[0] > self._seen)[-64:])

    def block(self, *, automatic=False):
        with self._lock:
            if self._closed:
                return "正在交接更新"
            if self._active:
                return next(iter(self._active))
            now = time.monotonic()
            if any(expires > now and (automatic or dirty) for expires, dirty in self._dirty.values()):
                return "管理页有未保存的输入"
            if automatic and (now - self._seen < 120 or not _windows_idle()):
                return "等待电脑空闲两分钟"
            self._closed = True
            return ""

    def open(self):
        with self._lock:
            self._closed = False


def _windows_idle():
    if os.name != "nt":
        return False
    from ctypes import wintypes as w
    class LastInput(ctypes.Structure):
        _fields_ = [("size", w.UINT), ("time", w.DWORD)]
    value = LastInput(ctypes.sizeof(LastInput), 0)
    if not ctypes.windll.user32.GetLastInputInfo(ctypes.byref(value)):
        return False
    elapsed = (ctypes.windll.kernel32.GetTickCount() - value.time) & 0xffffffff
    return elapsed >= 120_000


@contextmanager
def background(owner, name):
    guard = getattr(owner, "update_guard", None)
    if isinstance(guard, ActivityGate):
        with guard.using(name) as allowed:
            yield allowed
    else:
        yield True


def busy_reason(server, runtime):
    # Always check *after* excluding new POSTs and background writers. A
    # launcher may have returned HTTP 200 before its async worker is done.
    if runtime and getattr(runtime, "stopped", None) and runtime.stopped.is_set():
        return "程序正在退出"
    login = server.login_manager
    if login.active_map() or login.queue_info() or any(
            s.get("status") not in ("success", "failed", "cancelled") for s in login.list()):
        return "账号正在登录或等待验证"
    if server.goal_resume.running():
        return "正在投递会话消息"
    if getattr(server.auto_switch, "_desktop_recovery", None):
        return "正在完成桌面端切换"
    from .components import browser_components
    if browser_components().busy():
        return "正在下载登录组件"
    return ""
