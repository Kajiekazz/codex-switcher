"""Launch OpenTunnel only for the lifetime of an explicitly enabled share."""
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

DURATIONS = (10, 60, 480, 1440, 0)  # 0 keeps this share open until stopped.
PUBLIC_URL = re.compile(r"https://[0-9a-f]{32}\.[a-z0-9-]{1,63}\.opentunnel\.xyz/#[A-Za-z0-9_-]{43}")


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


class _Share:
    def __init__(self, minutes):
        self.minutes = minutes
        self.gate = AccessGate()
        self.server = None
        self.proc = None
        self.timer = None
        self.ready = {}


class RemoteAccess:
    def __init__(self, handler, *, launch=_launch):
        self._handler = handler
        self._launch = launch
        self._lock = threading.RLock()
        self._active = None
        self._phase = "idle"
        self._closed = False

    def status(self, *, details=False):
        with self._lock:
            run = self._active
            data = {"phase": self._phase}
            if run:
                devices = run.gate.list()
                data.update(minutes=run.minutes, expires=run.ready.get("expires"),
                            waiting=sum(d["state"] == "pending" for d in devices))
                if details:
                    data.update(run.ready)
                    data["devices"] = devices
            return data

    def start(self, minutes):
        if type(minutes) is not int or minutes not in DURATIONS:
            raise ValueError("请选择有效时长。")
        with self._lock:
            if self._closed:
                raise ValueError("服务正在退出。")
            if self._active is None:
                run = self._active = _Share(minutes)
                self._phase = "connecting"
                self._schedule(run, 135, "timeout")
                threading.Thread(target=self._run, args=(run,), name="remote-access", daemon=True).start()
            return self.status(details=True)

    def decide(self, device_id, *, allow):
        with self._lock:
            run = self._active
            if not run or not run.gate.decide(device_id, allow):
                raise ValueError("该请求已失效。")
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
            proc.stdin.write((json.dumps(init) + "\n").encode("ascii"))
            proc.stdin.flush()
            while line := proc.stdout.readline(16385):
                if len(line) > 16384:
                    break
                event = json.loads(line)
                if not isinstance(event, dict):
                    break
                kind = event.get("type")
                if kind in {"failed", "timeout", "stopped"}:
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
                        run.gate.activate(event["url"], expires)
                        run.ready = {"url": event["url"], "qr": event["qr"],
                                     "expires": int(expires * 1000) if expires is not None else None}
                        self._phase = "ready"
                        self._schedule(run, seconds, "expired")
                    elif kind in {"connected", "reconnecting"} and run.ready:
                        self._phase = "ready" if kind == "connected" else "reconnecting"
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

    def _finish(self, run, phase):
        with self._lock:
            if self._active is not run or (phase == "timeout" and run.ready):
                return
            run.gate.close()
            self._active = None
            self._phase = phase
            run.ready = {}
            if run.timer:
                run.timer.cancel()
        # Keep the port reserved until this share's worker has gone away.
        if run.proc and run.proc.poll() is None:
            self._terminate(run.proc)
        if run.server:
            run.server.shutdown()
            run.server.server_close()

    def stop(self):
        with self._lock:
            run = self._active
        if run:
            self._finish(run, "stopped")
        return self.status()

    def close(self):
        with self._lock:
            self._closed = True
        self.stop()
