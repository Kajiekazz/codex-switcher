"""Manage temporary links and restore explicitly enabled permanent shares."""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import threading
import time
from pathlib import Path

from . import config
from .remote_gate import AccessGate, RemoteServer
from .remote_state import PUBLIC_URL, ShareStorageError, ShareStore

DURATIONS = (0, 10, 60, 480, 1440)
RETRY_DELAYS = (5, 15, 30, 60, 120)


def _launch():
    import playwright

    node = Path(playwright.__file__).parent / "driver" / ("node.exe" if os.name == "nt" else "node")
    root = Path(__file__).resolve().parents[1]
    folder = root / "remote" if getattr(sys, "frozen", False) else root / "build" / "remote"
    if not getattr(sys, "frozen", False) and (root / "remote/node_modules/@opentunnel/client").is_dir():
        folder = root / "remote"
    script = folder / "bridge.mjs"
    if not node.is_file() or not script.is_file():
        raise FileNotFoundError()
    env = {k.upper(): v for k, v in os.environ.items() if k.upper() in {
        "APPDATA", "LOCALAPPDATA", "USERPROFILE", "HOME", "SYSTEMROOT", "WINDIR", "TEMP", "TMP",
        "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY",
    }}
    env["SWITCHER_REMOTE_DATA"] = str((config.data_dir() / "remote").resolve())
    env["NODE_USE_ENV_PROXY"] = "1"
    env["NO_PROXY"] = ",".join(filter(None, (env.get("NO_PROXY"), "127.0.0.1,localhost,::1")))
    return subprocess.Popen(
        [str(node), "--use-system-ca", str(script)], cwd=folder, env=env,
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )


def _valid_ready(event):
    qr = event.get("qr")
    url = event.get("url")
    return (isinstance(url, str) and PUBLIC_URL.fullmatch(url)
            and isinstance(qr, list) and 21 <= len(qr) <= 109
            and all(isinstance(row, str) and len(row) == len(qr) and re.fullmatch("[01]+", row) for row in qr))


class _AddressChanged(Exception):
    pass


class _Share:
    def __init__(self, minutes, saved=None):
        self.minutes = minutes
        self.saved = saved
        self.gate = AccessGate()
        self.server = None
        self.proc = None
        self.timer = None
        self.ready = {}


class RemoteAccess:
    def __init__(self, handler, *, launch=_launch, state_path=None):
        self._handler = handler
        self._launch = launch
        self._lock = threading.RLock()
        self._active = None
        self._phase = "idle"
        self._closed = False
        self._store = ShareStore(state_path or config.data_dir() / "remote" / "share.dpapi")
        self._saved = False
        self._retry = None
        self._failures = 0

    def status(self, *, details=False):
        with self._lock:
            run = self._active
            data = {"phase": self._phase}
            if self._saved and not self._closed:
                data.update(persistent=True, minutes=0, expires=None)
            if run:
                devices = run.gate.list()
                data.update(minutes=run.minutes, expires=run.ready.get("expires"),
                            waiting=sum(d["state"] == "pending" for d in devices))
                if details:
                    data.update(run.ready)
                    if run.gate.permanent():
                        denied = self._store.update_denies()
                        for item in devices:
                            if item["state"] == "allowed":
                                item["can_update"] = denied is not None and item["id"] not in denied
                    data["devices"] = devices
            return data

    def restore(self):
        """Called once after the local server is set up. No saved opt-in means no network."""
        with self._lock:
            if self._closed or self._active or self._retry:
                return
            self._begin(0, restore_only=True)

    def start(self, minutes=0):
        if type(minutes) is not int or minutes not in DURATIONS:
            raise ValueError("请选择有效时长。")
        with self._lock:
            if self._closed:
                raise ValueError("服务正在退出。")
            if self._active is None and self._retry is None:
                self._begin(minutes)
            return self.status(details=True)

    def _begin(self, minutes, *, restore_only=False):
        try:
            saved = self._store.load()
        except ShareStorageError:
            self._saved = True
            self._phase = "storage_error"
            return
        self._saved = bool(saved)
        if restore_only and not saved:
            self._phase = "idle"
            return
        if saved and minutes:
            raise ValueError("请先关闭永久访问。")
        run = self._active = _Share(minutes, saved)
        self._phase = "connecting"
        self._schedule(run, 135, "timeout")
        threading.Thread(target=self._run, args=(run,), name="remote-access", daemon=True).start()

    def _retry_later(self):
        delay = RETRY_DELAYS[min(self._failures, len(RETRY_DELAYS) - 1)]
        self._failures += 1
        self._phase = "retrying"

        def reconnect():
            with self._lock:
                if self._closed or self._retry is not timer:
                    return
                self._retry = None
                self._begin(0, restore_only=True)

        timer = self._retry = threading.Timer(delay, reconnect)
        timer.daemon = True
        timer.start()

    def update_permission(self, device_id, allow):
        with self._lock:
            run = self._active
            if not run or not run.gate.permanent() or type(allow) is not bool:
                raise ValueError("请先开启永久远程访问。")
            known = {row["id"] for row in run.gate.list() if row["state"] == "allowed"}
            if device_id not in known:
                raise ValueError("设备授权已失效。")
            denied = self._store.update_denies()
            if denied is None:
                raise ShareStorageError()
            ids = denied & known
            (ids.discard if allow else ids.add)(device_id)
            self._store.save_update_denies(ids)
            return self.status(details=True)

    def authorized_updater(self, device_id):
        with self._lock:
            run = self._active
            if not run or not run.gate.permanent():
                return ""
            denied = self._store.update_denies()
            if denied is None or device_id in denied:
                return ""
            return next((row["name"] for row in run.gate.list() if row["state"] == "allowed"
                         and row["id"] == device_id), "")

    def decide(self, device_id, *, allow):
        with self._lock:
            run = self._active
            if not run or not run.gate.decide(device_id, allow):
                raise ValueError("该请求已失效。")
            if not allow and run.gate.permanent():
                denied = self._store.update_denies()
                if denied and device_id in denied:
                    self._store.save_update_denies(denied - {device_id})
            return self.status(details=True)

    def _schedule(self, run, seconds, reason):
        if run.timer:
            run.timer.cancel()
        if seconds is None:
            # An unlimited share must still cancel the initial connection deadline.
            run.timer = None
            return
        run.timer = threading.Timer(seconds, self._finish, args=(run, reason))
        run.timer.daemon = True
        run.timer.start()

    def _run(self, run):
        proc = None
        try:
            with self._lock:
                if self._active is not run:
                    return
                server = RemoteServer(self._handler, run.gate)
                threading.Thread(target=server.serve_forever, args=(.1,),
                                 name="remote-http", daemon=True).start()
                run.server = server
            proc = self._launch()
            with self._lock:
                if self._active is not run:
                    return
                run.proc = proc
                init = {"port": server.server_port, "proof": run.gate.proof}
                if run.saved:
                    init["resumeUrl"] = run.saved["url"]
            proc.stdin.write((json.dumps(init) + "\n").encode("ascii"))
            proc.stdin.flush()
            while line := proc.stdout.readline(16385):
                if len(line) > 16384:
                    break
                event = json.loads(line)
                if not isinstance(event, dict):
                    break
                kind = event.get("type")
                if kind in {"failed", "timeout", "stopped", "address_changed"}:
                    self._finish(run, kind)
                    return
                with self._lock:
                    if self._active is not run:
                        return
                    if kind == "ready" and not run.ready:
                        if not _valid_ready(event):
                            break
                        seconds = run.minutes * 60 if run.minutes else None
                        expires = time.time() + seconds if seconds is not None else None
                        url = event["url"]
                        if run.saved and run.saved["url"] != url:
                            raise _AddressChanged()
                        if run.minutes == 0:
                            if not run.saved:
                                self._store.save(url, {})
                            self._saved = True
                            run.gate.activate(url, None, approved=(run.saved or {}).get("devices"),
                                              save=lambda devices: self._store.save(url, devices))
                            run.saved = None
                        else:
                            run.gate.activate(url, expires)
                        self._failures = 0
                        run.ready = {"url": url, "qr": event["qr"],
                                     "expires": int(expires * 1000) if expires is not None else None}
                        self._phase = "ready"
                        self._schedule(run, seconds, "expired")
                    elif kind in {"connected", "reconnecting"} and run.ready:
                        self._phase = "ready" if kind == "connected" else "reconnecting"
        except _AddressChanged:
            self._finish(run, "address_changed")
        except ShareStorageError:
            self._finish(run, "storage_error")
        except (FileNotFoundError, ImportError):
            self._finish(run, "missing")
        except (OSError, ValueError, TypeError, subprocess.SubprocessError):
            pass
        finally:
            self._finish(run, "failed")
            if proc:
                if proc.poll() is None:
                    self._terminate(proc)
                for pipe in (proc.stdin, proc.stdout):
                    try:
                        pipe.close()
                    except (ValueError, OSError):
                        pass

    @staticmethod
    def _terminate(proc):
        try:
            proc.terminate()
            proc.wait(timeout=2)
        except subprocess.TimeoutExpired:
            proc.kill()
        except OSError:
            pass

    def _detach(self, run, phase):
        # Close the gate before removing persisted state. A concurrent approval
        # or device logout must finish its write before the link is forgotten.
        run.gate.close()
        self._active = None
        self._phase = phase
        run.ready = {}
        run.saved = None
        if run.timer:
            run.timer.cancel()

    def _cleanup(self, run):
        # Keep the port reserved until this share's worker has gone away.
        if run.proc and run.proc.poll() is None:
            self._terminate(run.proc)
        if run.server:
            run.server.shutdown()
            run.server.server_close()

    def _finish(self, run, phase):
        with self._lock:
            if self._active is not run or (phase == "timeout" and run.ready):
                return
            self._detach(run, phase)
            if self._saved and not self._closed and phase in {"timeout", "failed", "stopped"}:
                self._retry_later()
        self._cleanup(run)

    def _shutdown(self, *, forget):
        with self._lock:
            if not forget:
                self._closed = True
            if self._retry:
                self._retry.cancel()
                self._retry = None
            run = self._active
            if run:
                self._detach(run, "stopped")
            self._phase = "stopped"
            self._failures = 0
            if forget and self._saved:
                try:
                    self._store.clear()
                    self._saved = False
                except ShareStorageError:
                    self._phase = "reset_failed"
        if run:
            self._cleanup(run)
        return self.status()

    def stop(self):
        return self._shutdown(forget=True)

    def close(self):
        self._shutdown(forget=False)
