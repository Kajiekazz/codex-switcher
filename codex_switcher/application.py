"""Installed application: one background service, native tray, default browser."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import secrets
import sys
import threading
import time
import traceback
import urllib.request
from urllib.parse import urlsplit
import webbrowser

from . import config
from .startup import StartupRegistration

STARTUP_WAIT_SECONDS = 60


def instance_name():
    return "Local\\CodexSwitcher-" + hashlib.sha256(str(config.data_dir().resolve()).lower().encode()).hexdigest()[:20]


def _wait_for_service(runtime, log_path, timeout=STARTUP_WAIT_SECONDS):
    deadline = time.monotonic() + timeout
    while not runtime.ready.wait(.1):
        if runtime.stopped.is_set():
            raise RuntimeError("后台服务启动失败，请查看 " + str(log_path))
        if time.monotonic() >= deadline:
            raise RuntimeError(f"后台服务初始化超时（{timeout} 秒），请查看 " + str(log_path))


def dashboard_url():
    host = config.host()
    if host in ("", "0.0.0.0", "::"):
        host = "127.0.0.1"
    return f"http://{'[' + host + ']' if ':' in host else host}:{config.port()}"


def instance_info():
    try:
        info = json.loads((config.data_dir() / "app-instance.json").read_text(encoding="utf8"))
        parsed = urlsplit(info["url"])
        if (parsed.scheme != "http" or parsed.hostname not in ("127.0.0.1", "localhost", "::1")
                or not parsed.port or parsed.username or parsed.password or parsed.query or parsed.fragment
                or parsed.path not in ("", "/")):
            return None
        return info
    except (OSError, ValueError, KeyError, TypeError):
        return None


class ApplicationRuntime:
    def __init__(self, *, startup_launch=False, upgrade_id=None, headless=False):
        from .update_guard import ActivityGate
        self.update_guard = ActivityGate(closed=bool(upgrade_id))
        self.upgrade_id = upgrade_id
        self.headless = headless
        self.ui_ready = headless
        self.ready = threading.Event()
        self.stopped = threading.Event()
        self.server = None
        self.url = dashboard_url()
        self.token = secrets.token_urlsafe(32)
        self.startup = StartupRegistration()
        self.startup_launch = startup_launch
        self.startup_recovery = None
        self.path = config.data_dir() / "app-instance.json"

    def attach(self, server):
        self.server = server
        address = getattr(server, "server_address", None)
        if isinstance(address, tuple) and len(address) >= 2:
            host = urlsplit(self.url).hostname
            self.url = f"http://{'[' + host + ']' if ':' in host else host}:{address[1]}"
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps({"pid": os.getpid(), "token": self.token, "url": self.url}), encoding="utf8")
        os.replace(tmp, self.path)
        self.ready.set()

    def stop(self):
        if self.stopped.is_set():
            return
        self.stopped.set()
        if self.server:
            threading.Thread(target=self.server.shutdown, name="service-shutdown", daemon=True).start()

    def start_background_tasks(self, server):
        if not self.startup_launch:
            server.auto_switch.start()
            if self.upgrade_id:
                from . import update_install
                pending = update_install.read(update_install.update_root() / "previous"
                                              / self.upgrade_id / "quota-wait.json", {})
                if pending.get("ids"):
                    from .startup_recovery import StartupRecovery
                    worker = StartupRecovery(server.desktop_client, server.goal_resume,
                                             server.quota_service, server.auto_switch, self.stopped)
                    self.startup_recovery = worker
                    worker.update_guard = self.update_guard
                    threading.Thread(target=worker.resume_wait, args=(set(pending["ids"]),),
                                     name="update-quota-wait", daemon=True).start()
            return
        from .startup_recovery import StartupRecovery
        self.startup_recovery = StartupRecovery(
            server.desktop_client, server.goal_resume, server.quota_service,
            server.auto_switch, self.stopped,
        )
        self.startup_recovery.update_guard = self.update_guard
        threading.Thread(target=self.startup_recovery.run, name="startup-recovery", daemon=True).start()

    def close(self):
        self.stopped.set()
        try:
            if json.loads(self.path.read_text(encoding="utf8")).get("token") == self.token:
                self.path.unlink()
        except (OSError, ValueError):
            pass


def request_exit() -> bool:
    try:
        info = instance_info()
        if not info:
            return False
        request = urllib.request.Request(info["url"].rstrip("/") + "/api/app/exit", method="POST",
                                         data=b'{"confirm":true}',
                                         headers={"Content-Type": "application/json", "X-Cs-Instance": info["token"]})
        with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(request, timeout=5) as response:
            return json.load(response).get("ok") is True
    except (OSError, ValueError, KeyError):
        return False


def main(argv=None):
    entered = time.monotonic()
    parser = argparse.ArgumentParser()
    parser.add_argument("--background", action="store_true")
    parser.add_argument("--startup", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--exit", action="store_true")
    # Headless lifecycle validation; normal installs always show a tray icon.
    parser.add_argument("--no-tray", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--diagnose", metavar="FILE", help=argparse.SUPPRESS)
    parser.add_argument("--apply-update", help=argparse.SUPPRESS)
    parser.add_argument("--recover-update", help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    if args.apply_update or args.recover_update:
        from .update_install import run_helper
        if not getattr(sys, "frozen", False):
            return 2
        return run_helper(args.apply_update or args.recover_update, recovering=bool(args.recover_update))
    os.environ.setdefault("CODEX_SWITCHER_ENABLE_LOGIN", "1")
    os.environ.setdefault("CODEX_SWITCHER_LOGIN_DRIVER", "playwright")
    if getattr(sys, "frozen", False):
        from .components import browser_root
        os.environ["PLAYWRIGHT_BROWSERS_PATH"] = str(browser_root())
    if args.exit:
        request_exit()
        return 0
    if args.diagnose:
        from .components import browser_components
        from .api import DASHBOARD_HTML
        from .desktop import DesktopClient
        desktop = DesktopClient()
        display = desktop.display_snapshot()
        live_status = desktop.status()
        native_actions = bool(live_status.get("ok") and desktop._native() is not None)
        desktop.dispose()
        Path(args.diagnose).write_text(json.dumps({"frozen": bool(getattr(sys, "frozen", False)),
                                                   "dashboard": "setupModal" in DASHBOARD_HTML,
                                                   "native_desktop_display": bool(display.get("ok") and desktop._display_probe_source == "native"),
                                                   "native_desktop_actions": native_actions,
                                                   "browser": browser_components().status(),
                                                   "startup": StartupRegistration().status()}), encoding="utf8")
        return 0
    from .windows_ui import SingleInstance, TrayIcon, message_box, relaunch_outside_job
    try:
        # The headless validation process stays owned by its test runner.
        if not args.no_tray and relaunch_outside_job(sys.argv[1:] if argv is None else argv):
            return 0
    except OSError as exc:
        message_box("无法独立启动 Switcher，请从桌面图标打开。\n" + str(exc))
        return 1
    upgrade_id = os.environ.pop("CS_UPDATE_VERIFY", None) if getattr(sys, "frozen", False) else None
    if getattr(sys, "frozen", False):
        from .update_install import recover_or_wait
        try:
            if recover_or_wait(upgrade_id):
                return 0
        except Exception:
            if not upgrade_id and not args.no_tray:
                message_box("更新未能恢复，请重新运行官方安装包。")
            return 1
    instance = SingleInstance(instance_name())
    runtime = None
    log = None
    try:
        from .api import _existing_instance, run
        if not instance.acquired:
            deadline = time.monotonic() + STARTUP_WAIT_SECONDS
            while time.monotonic() < deadline:
                info = instance_info()
                address = urlsplit(info["url"]) if info else None
                existing = _existing_instance(address.hostname if address else config.host(),
                                              address.port if address else config.port())
                if existing and (not info or existing.get("service_pid") == info.get("pid")):
                    if not args.background:
                        webbrowser.open(info["url"] if info else dashboard_url())
                    return 0
                if instance.try_acquire():
                    break
                time.sleep(.15)
            if not instance.acquired:
                raise RuntimeError("另一个后台程序仍在初始化，尚未就绪，请稍后重试")
        # A previous launch may have selected another port. Reuse its recorded
        # address before probing the configured preference.
        info = instance_info()
        address = urlsplit(info["url"]) if info else None
        preferred = dashboard_url()
        recorded = info["url"].rstrip("/") if address else None
        existing = _existing_instance(address.hostname, address.port) if address and recorded != preferred else None
        existing_url = recorded if existing else preferred
        if not existing:
            existing = _existing_instance(config.host(), config.port())
        if existing:
            if not args.background:
                webbrowser.open(existing_url)
            # Never create a second account-switching service over a source run.
            return 0
        logs = config.data_dir() / "logs"
        logs.mkdir(parents=True, exist_ok=True)
        path = logs / "app.log"
        if path.exists() and path.stat().st_size > 5 * 1024 * 1024:
            os.replace(path, path.with_suffix(".previous.log"))
        log = path.open("a", encoding="utf8", buffering=1)
        sys.stdout = sys.stderr = log
        print(f"[service] {time.strftime('%Y-%m-%d %H:%M:%S')} starting pid={os.getpid()} startup={args.startup}")
        runtime = ApplicationRuntime(startup_launch=args.startup, upgrade_id=upgrade_id, headless=args.no_tray)
        if not args.no_tray and not upgrade_id:
            runtime.startup.upgrade_command()

        def serve():
            try:
                run(app_runtime=runtime)
            except BaseException:
                traceback.print_exc()
            finally:
                print(f"[service] {time.strftime('%Y-%m-%d %H:%M:%S')} worker stopped "
                      f"pid={os.getpid()} stop_requested={runtime.stopped.is_set()}")
                runtime.close()

        service = threading.Thread(target=serve, name="switcher-service", daemon=True)
        service.start()
        try:
            _wait_for_service(runtime, path)
            print(f"[service] ready pid={os.getpid()} elapsed_ms={round((time.monotonic() - entered) * 1000)}")
            if not args.background:
                webbrowser.open(runtime.url)
            if args.no_tray:
                runtime.stopped.wait()
            else:
                icon = Path(__file__).with_name("app.ico")
                tray = TrayIcon(lambda: webbrowser.open(runtime.url), runtime.startup,
                                runtime.stop, runtime.stopped, icon if icon.exists() else None)
                tray.check_update = lambda: webbrowser.open(runtime.url + "#updates")
                tray.on_ready = lambda: setattr(runtime, "ui_ready", True)
                tray.run()
        finally:
            runtime.stop()
            service.join(timeout=10)
            print(f"[service] {time.strftime('%Y-%m-%d %H:%M:%S')} launcher exiting pid={os.getpid()}")
        return 0
    except Exception as exc:
        if log:
            traceback.print_exc()
        if not upgrade_id:
            message_box(str(exc))
        return 1
    finally:
        if runtime:
            runtime.close()
        instance.close()
