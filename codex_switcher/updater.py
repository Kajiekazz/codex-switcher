"""One update coordinator for the tray, desktop browser and paired phones."""
from __future__ import annotations

import re
import secrets
import threading
import time

from . import update_install as install
from .update_download import Cancelled, PackageDownload, check_release
from .update_guard import ActivityGate, busy_reason
from .update_release import (MAX_MANIFEST, UpdateError, identifier, installed, order, select,
                             verified_manifest, verify_package)

DEFAULTS = {"check": True, "download": False, "idle_install": False}
CHECK_INTERVAL = 12 * 3600
BUSY = {"checking", "probing", "downloading", "preparing", "waiting", "handoff", "installing",
        "verifying", "rolling_back"}
JOB_PHASES = BUSY - {"checking"}


class RequestError(UpdateError):
    def __init__(self, message, status=400):
        super().__init__(message)
        self.status = status


class UpdateManager:
    def __init__(self, runtime, *, root=None, current=None, guard=None, check=check_release,
                 downloader=None, clock=time.time):
        self.runtime = runtime
        self.root = root or install.update_root()
        self.current = installed() if current is None else current
        self.enabled = bool(runtime and self.current.get("arch") and self.current.get("build"))
        self.guard = guard or ActivityGate()
        self._check = check
        self._downloader = downloader or PackageDownload()
        self._time = clock
        self._lock = threading.RLock()
        self._cancel = threading.Event()
        self._closed = threading.Event()
        self._worker = None
        self._timer = None
        self._last_manual = 0
        self._prefs = {**DEFAULTS}
        self._phase = "idle" if self.enabled else "manual"
        self._message = "" if self.enabled else "当前为源码或本地构建，请到 GitHub 获取安装版。"
        self._asset = self._raw = self._job = None
        self._downloaded = False
        self._progress = {}
        self._history = []
        self._failures = 0
        self._server = None
        self._last_access = None
        self._ready = not isinstance(getattr(runtime, "upgrade_id", None), str)

    def start(self, server):
        self._server = server
        if not self.enabled:
            return
        with self._lock:
            self._restore()
            self._ready = True
            self._schedule(max(60, self._prefs.get("checked", 0) + CHECK_INTERVAL - self._time()))

    def _restore(self):
        settings = install.read(self.root / "preferences.json", {})
        for key in DEFAULTS:
            if isinstance(settings.get(key), bool):
                self._prefs[key] = settings[key]
        for key in ("remind_at", "checked"):
            if type(settings.get(key)) is int:
                self._prefs[key] = min(settings[key], int(self._time()) + 86400)
        for key in ("skipped", "remind", "downloaded", "halted"):
            if isinstance(settings.get(key), str):
                self._prefs[key] = settings[key]
        cache = self.root / "release.json"
        try:
            if cache.stat().st_size <= MAX_MANIFEST:
                raw = cache.read_bytes()
                data = verified_manifest(raw)
                self._asset, self._raw = select(data, self.current), raw
                if self._asset:
                    self._downloaded = (self._prefs.get("downloaded") == self._asset["id"] and
                                        install.package_path(self.root, self._asset).is_file())
                    self._phase = "downloaded" if self._downloaded else "available"
                else:
                    self._phase = "latest"
        except (OSError, UpdateError):
            pass
        op = install.read(self.root / "operation.json", {})
        if op.get("job") and op.get("phase") in {"probing", "downloading", "preparing", "waiting"}:
            # No helper has taken ownership. A restart must not replay a phone
            # request or run an installer without checking its current grant.
            try:
                op = install.record(self.root, op, "failed", "上次更新在安装前中断，可手动重试。")
            except OSError:
                op = {**op, "phase": "failed", "message": "上次更新已中断，无法写入更新记录。"}
        if op.get("job") and op.get("phase") in install.FINAL:
            self._job = op
            if op.get("phase") in ("rolled_back", "failed"):
                self._prefs["halted"] = op.get("target")
            if op.get("phase") in ("rolled_back", "failed", "updated"):
                self._phase = op["phase"]
                self._message = op.get("message", "")
        self._history = install.history(self.root, latest=op)

    def _save(self):
        install.atomic(self.root / "preferences.json", self._prefs)

    def _schedule(self, delay):
        if self._timer:
            self._timer.cancel()
            self._timer = None
        if self._closed.is_set() or not self._prefs["check"] or not self.enabled:
            return
        self._timer = threading.Timer(delay, self._scheduled_check)
        self._timer.daemon = True
        self._timer.name = "update-check-timer"
        self._timer.start()

    def _scheduled_check(self):
        with self._lock:
            if self._closed.is_set() or not self._prefs["check"]:
                return
            if self._phase in BUSY:
                self._schedule(300)
                return
            self._begin_check(automatic=True)

    def close(self):
        self._closed.set()
        with self._lock:
            if self._timer:
                self._timer.cancel()
            if self._phase not in {"handoff", "installing", "verifying"}:
                self._cancel.set()

    def _spawn(self, target, *args):
        self._worker = threading.Thread(target=target, args=args, name="switcher-update", daemon=True)
        self._worker.start()

    def _actor(self, actor):
        if actor is None:
            return "电脑本机"
        if self._server:
            return self._server.remote_access.authorized_updater(actor)
        return ""

    def _notify(self):
        if not self._asset:
            return False
        key = self._asset["id"]
        return self._prefs.get("skipped") != key and not (
            self._prefs.get("remind") == key and self._prefs.get("remind_at", 0) > self._time())

    @staticmethod
    def _public_job(job):
        return {k: job[k] for k in ("job", "phase", "message", "started", "at", "from", "target", "by")
                if k in job} if job else None

    def status(self, actor=None):
        with self._lock:
            permitted = self.enabled and self._ready and bool(self._actor(actor))
            job = self._public_job(self._job)
            if job and self._phase in JOB_PHASES:
                job.update(phase=self._phase, message=self._message)
            return dict(ok=True, installed=self.current, enabled=self.enabled, can_install=permitted,
                        phase=self._phase, message=self._message, checked=self._prefs.get("checked"),
                        target=self._asset, notify=self._notify(), downloaded=self._downloaded,
                        progress=dict(self._progress), busy=self._phase in BUSY,
                        job=job, history=[self._public_job(x) for x in self._history],
                        can_cancel=bool(permitted and self._phase in JOB_PHASES - {"handoff", "installing",
                                        "verifying", "rolling_back"} and
                                        (actor is None or actor == self._last_access)),
                        settings={k: self._prefs[k] for k in DEFAULTS} if actor is None else None)

    def command(self, action, data, actor=None):
        with self._lock:
            if not self._ready:
                raise RequestError("正在核对安装结果，请稍后重试。", 409)
            if not self.enabled or self._closed.is_set():
                raise RequestError("请使用正式安装版进行更新。", 409)
            if action == "activity" and actor is None:
                tab = data.get("tab", "")
                if not isinstance(tab, str) or not re.fullmatch(r"[a-zA-Z0-9-]{8,48}", tab):
                    raise RequestError("页面标识无效。")
                self.guard.heartbeat(tab, data.get("dirty") is True, data.get("draft") is True)
                return {"ok": True}
            if data.get("confirm") is not True:
                raise RequestError("请先确认本次操作。")
            if action == "check" and set(data) == {"confirm"}:
                if self._phase not in BUSY and self._time() - self._last_manual >= 8:
                    self._last_manual = self._time()
                    self._begin_check(automatic=False)
                return self.status(actor)
            if actor is not None and (action not in {"install", "cancel"} or not self._actor(actor)):
                raise RequestError("请在电脑上为这台永久配对的设备授予更新权限。", 403)
            if action == "settings":
                values = data.get("values")
                if (set(data) != {"confirm", "values"} or not isinstance(values, dict)
                        or not values or not set(values) <= set(DEFAULTS)
                        or not all(type(v) is bool for v in values.values())):
                    raise RequestError("更新偏好无效。")
                self._prefs.update(values)
                if values.get("idle_install"):
                    self._prefs.update(download=True, check=True)
                elif values.get("download"):
                    self._prefs["check"] = True
                elif not self._prefs["check"] or not self._prefs["download"]:
                    self._prefs.update(download=self._prefs["check"] and self._prefs["download"], idle_install=False)
                self._save()
                self._schedule(max(60, self._prefs.get("checked", 0)+CHECK_INTERVAL-self._time()))
            elif action == "cancel":
                if (not self.status(actor)["can_cancel"] or not self._job
                        or data.get("job") != self._job["job"] or set(data) != {"confirm", "job"}):
                    raise RequestError("任务已变化，当前无法取消。", 409)
                self._cancel.set()
            elif action in {"install", "download", "skip", "later", "remind"}:
                if not self._asset or self._asset["id"] != data.get("target") or set(data) != {"confirm", "target"}:
                    raise RequestError("更新目标已变化，请重新检查后确认。", 409)
                if self._phase in BUSY:
                    if action in {"download", "install"} and self._phase in JOB_PHASES:
                        return self.status(actor)
                    raise RequestError("已有更新任务正在进行。", 409)
                if action in {"skip", "later", "remind"}:
                    self._prefs.update(skipped=self._asset["id"] if action == "skip" else "",
                                       remind=self._asset["id"] if action == "later" else "",
                                       remind_at=int(self._time())+86400)
                    self._save()
                else:
                    self._begin_transfer(actor, action=="install", False)
            else:
                raise RequestError("未知的更新操作。")
            return self.status(actor)

    def _begin_check(self, automatic):
        self._phase, self._message = "checking", "正在检查新版本…"
        self._spawn(self._do_check, automatic)

    def _do_check(self, automatic):
        try:
            data, raw = self._check()
            asset = select(data, self.current)
            with self._lock:
                if self._closed.is_set():
                    return
                if self._asset and (order(data) < order(self._asset) or
                        (order(data) == order(self._asset) and asset["sha256"] != self._asset["sha256"])):
                    raise UpdateError("发布文件正在同步，请稍后重试。")
                install.atomic(self.root / "release.json", raw)
                self._asset, self._raw = asset, raw
                self._prefs["checked"] = int(self._time())
                self._save()
                self._failures = 0
                self._schedule(CHECK_INTERVAL)
                self._downloaded = bool(asset and self._prefs.get("downloaded") == asset["id"]
                                        and install.package_path(self.root, asset).is_file())
                self._phase = ("downloaded" if self._downloaded else "available") if asset else "latest"
                self._message = "" if asset else "已是最新版本。"
                if (automatic and self._prefs["check"] and self._prefs["download"] and self._notify()
                        and not asset["manual"] and self._prefs.get("halted") != asset["id"]):
                    self._begin_transfer(None, self._prefs["idle_install"], True)
        except Exception as exc:
            with self._lock:
                self._phase = "check_failed"
                self._message = str(exc) if isinstance(exc, UpdateError) else "暂时无法检查更新，请稍后重试。"
                self._failures += 1
                self._schedule(min(900 * (2 ** min(6, self._failures-1)), CHECK_INTERVAL))

    def _begin_transfer(self, actor, apply, automatic):
        if self._asset["manual"]:
            raise RequestError("此版本需要手动安装，请在电脑上打开发布页。", 409)
        by = "自动更新" if automatic else self._actor(actor)
        if not by:
            raise RequestError("这台设备已没有更新权限。", 403)
        job = dict(job=secrets.token_hex(12), started=int(self._time()), by=by,
                   target=self._asset["id"], **{"from": identifier(self.current)})
        self._job = install.record(self.root, job, "probing", "正在检查下载线路…")
        self._last_access = actor
        self._phase = "probing"
        self._message = "正在检查下载线路…"
        self._progress = {}
        self._cancel = threading.Event()
        self._spawn(self._transfer, self._job, self._asset, self._raw, actor, apply, automatic)

    def _progress_event(self, done, speed, source):
        with self._lock:
            self._phase = "downloading"
            self._message = "正在下载更新…"
            self._progress = {"bytes": done, "speed": speed, "source": source}

    def _assert_owner(self, actor, automatic=False):
        if self._cancel.is_set() or self._closed.is_set():
            raise Cancelled("更新已取消。")
        if actor is not None and not self._actor(actor):
            raise Cancelled("设备授权已撤销，已取消本次更新。")
        if automatic and not (self._prefs["check"] and self._prefs["idle_install"]):
            raise Cancelled("空闲安装已关闭。")

    def _wait_for_idle(self, actor, automatic):
        while True:
            self._assert_owner(actor, automatic)
            reason = self.guard.block(automatic=automatic)
            if not reason:
                try:
                    reason = busy_reason(self._server, self.runtime)
                    if not reason:
                        return
                except BaseException:
                    self.guard.open()
                    raise
                self.guard.open()
            with self._lock:
                self._phase = "waiting"
                self._message = reason + "，结束后自动安装。"
            self._cancel.wait(2)

    def _transfer(self, job, asset, raw, actor, apply, automatic):
        phase, message = "failed", "无法完成更新，请在电脑上检查磁盘或重新下载。"
        blocked = False
        backup = None
        proc = None
        try:
            self._assert_owner(actor)
            last = next((item for item in self._history if item.get("phase") in {"updated", "rolled_back"}), {})
            install.prune(self.root, last.get("job"), asset["sha256"])
            target = install.package_path(self.root, asset)
            self._downloader.download(asset, target, self._cancel, self._progress_event)
            verify_package(target, asset)
            with self._lock:
                self._assert_owner(actor)
                self._downloaded = True
                self._prefs["downloaded"] = asset["id"]
                self._save()
                if not apply:
                    self._phase, self._message = "downloaded", "安装包已验证，可以安装。"
                    self._job = install.record(self.root, job, self._phase, self._message)
                    self._history = [self._job] + self._history[:9]
                    return
                self._phase, self._message = "preparing", "正在备份旧版本…"
            backup = install.prepare(self.root, job, asset, raw, headless=self.runtime.headless)
            # Confirmation is asynchronous. Let the initiating request return
            # its durable id before the service begins the handoff.
            self._cancel.wait(.7)
            self._wait_for_idle(actor, automatic)
            blocked = True
            self._assert_owner(actor, automatic)
            proc = install.launch_helper(self.root, job, backup, self._cancel)
            with self._lock:
                self._assert_owner(actor, automatic)
                recovery = getattr(self.runtime, "startup_recovery", None)
                if recovery is not None:
                    state = recovery.status()
                    if state.get("state") == "waiting_quota":
                        install.atomic(backup / "quota-wait.json", {"ids": state.get("thread_ids", [])})
                self._phase, self._message = "handoff", "正在更新 Switcher，连接会自动恢复。"
                install.record(self.root, job, self._phase, self._message)
                if proc.poll() is not None:
                    raise UpdateError("更新助手未就绪。")
                install.atomic(backup / "go", {})
                self._closed.set()
            self.runtime.stop()
            return
        except Cancelled as exc:
            phase, message = "cancelled", str(exc)
        except UpdateError as exc:
            message = str(exc)
        except Exception as exc:
            print("[update] transfer failed", type(exc).__name__, flush=True)
        if blocked:
            self.guard.open()
        with self._lock:
            self._phase, self._message = phase, message
            self._prefs["halted"] = asset["id"]
            try:
                if backup:
                    install.atomic(backup / "abort", {})
                self._job = install.record(self.root, job, phase, message)
                self._history = [self._job] + self._history[:9]
                self._save()
            except OSError:
                pass
