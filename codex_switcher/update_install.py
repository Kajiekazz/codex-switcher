"""Out-of-process installer and recovery. Runs a copy of the previous bundle.

The only entry from the dashboard is a server-selected, verified package.
Handoff paths are derived locally. The helper accepts a job id, never a command.
"""
from __future__ import annotations

import ctypes
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.request

from . import config, dpapi
from .update_release import (UpdateError, identifier, installed, select, verified_manifest,
                             verify_package)

_ENTROPY = b"CodexSwitcher/update-handoff/v1"
EXE = "CodexSwitcher.exe"
FINAL = {"updated", "rolled_back", "failed", "cancelled", "downloaded"}
_PENDING = {"handoff", "installing", "verifying", "rolling_back"}
_TIMEOUT = 75


def atomic(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    raw = value if isinstance(value, bytes) else json.dumps(value, ensure_ascii=False).encode()
    tmp = None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, delete=False, suffix=".tmp") as f:
            tmp = Path(f.name)
            f.write(raw)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    finally:
        if tmp:
            tmp.unlink(missing_ok=True)


def read(path, default=None):
    try:
        with path.open("rb") as f:
            data = json.loads(f.read(256 * 1024))
        return data if isinstance(data, dict) else default
    except (ValueError, OSError, RecursionError):
        return default


def history(root, *, latest=None):
    items = read(root / "history.json", {}).get("items")
    rows = [row for row in items if isinstance(row, dict) and row.get("job")] if isinstance(items, list) else []
    # The helper publishes the final operation before the best-effort history
    # write. A newly started process must see that result even in between.
    if latest and latest.get("job") and latest.get("phase") in FINAL:
        rows = [latest] + [row for row in rows if row["job"] != latest["job"]]
    return rows[:10]


def record(root, job, phase, message):
    result = {**job, "phase": phase, "message": message, "at": int(time.time())}
    atomic(root / "operation.json", result)
    if phase in FINAL:
        try:
            atomic(root / "history.json", {"items": history(root, latest=result)})
        except OSError:
            pass  # A durable successful handoff must not be rolled back for an audit write.
    return result


def update_root():
    return config.data_dir().resolve() / "updates"


def package_path(root, asset):
    return root / "packages" / (asset["sha256"] + ".exe")


def _hash(file):
    with file.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _contents(folder):
    result = {}
    for base, dirs, files in os.walk(folder, onerror=lambda exc: (_ for _ in ()).throw(exc)):
        for name in dirs + files:
            p = Path(base) / name
            if p.is_symlink() or getattr(p, "is_junction", lambda: False)():
                raise UpdateError("程序目录包含链接，无法安全备份。请手动升级。")
        for name in files:
            p = Path(base) / name
            result[str(p.relative_to(folder))] = p.stat().st_size
    return result


def _copy_verified(source, dest):
    hashes = {}
    for name in _contents(source):
        src, dst = source / name, dest / name
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dst)
        hashes[name] = _hash(dst)
        if hashes[name] != _hash(src):
            raise UpdateError("旧版本备份校验失败，已保留运行中的程序。")
    return hashes


def _restore_files(source, dest, hashes):
    if (not hashes or EXE not in hashes or set(hashes) != set(_contents(source))
            or any(_hash(source / name) != digest for name, digest in hashes.items())):
        raise UpdateError("无法确认旧版备份，请在电脑上手动恢复。")
    # Restore only the captured program tree. Never replace or roll back
    # Codex data, logins, remote devices, or other new files in the directory.
    _contents(dest)
    for name, digest in hashes.items():
        dst = dest / name
        dst.parent.mkdir(parents=True, exist_ok=True)
        if dst.is_file() and _hash(dst) == digest:
            continue
        with tempfile.NamedTemporaryFile(dir=dst.parent, suffix=".cs-restore", delete=False) as file:
            tmp = Path(file.name)
        try:
            shutil.copy2(source / name, tmp)
            if _hash(tmp) != digest:
                raise UpdateError("旧版本恢复校验失败。")
            tmp.replace(dst)
        finally:
            tmp.unlink(missing_ok=True)


def _env():
    return {**os.environ, "PYINSTALLER_RESET_ENVIRONMENT": "1"}


def _spawn(args, **kwargs):
    return subprocess.Popen([str(a) for a in args], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL, creationflags=subprocess.CREATE_NO_WINDOW,
                            close_fds=True, cwd=str(Path(args[0]).parent), **kwargs)


def _bundle(root, job_id):
    if not isinstance(job_id, str) or not re.fullmatch("[0-9a-f]{24}", job_id):
        raise UpdateError("更新任务已失效。")
    path = root / "previous" / job_id
    if path.resolve() != path:
        raise UpdateError("备份目录不可用。")
    return path


def _read_ticket(root, job_id):
    folder = _bundle(root, job_id)
    ticket = json.loads(dpapi.unprotect((folder / "handoff.dpapi").read_bytes(), entropy=_ENTROPY))
    if ticket["job"]["job"] != job_id or Path(ticket["root"]) != root:
        raise UpdateError("无效的更新交接记录。")
    return ticket


def _install_dir(ticket):
    return Path(ticket["application"])


_UNINSTALL_KEY = r"Software\Microsoft\Windows\CurrentVersion\Uninstall\{5FF02B42-F086-411C-91AA-211FD77A948D}_is1"
_VERSION_VALUES = ("DisplayName", "DisplayVersion", "InstallDate", "EstimatedSize", "Inno Setup: Setup Version")


def _registration(folder, restore=None):
    """Keep Windows' Apps list in sync on rollback. Never touch another install."""
    if os.name != "nt":
        return {}
    import winreg
    try:
        access = winreg.KEY_READ | (winreg.KEY_SET_VALUE if restore else 0)
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, _UNINSTALL_KEY, 0, access) as key:
            if Path(winreg.QueryValueEx(key, "InstallLocation")[0]).resolve() != folder:
                return {}
            values = {}
            for name in _VERSION_VALUES:
                if restore:
                    if name in restore:
                        value, kind = restore[name]
                        winreg.SetValueEx(key, name, 0, kind, value)
                else:
                    try:
                        value, kind = winreg.QueryValueEx(key, name)
                        if kind in (winreg.REG_DWORD, winreg.REG_SZ):
                            values[name] = (value, kind)
                    except FileNotFoundError:
                        pass
            return values
    except OSError:
        return {}


def prepare(root, job, asset, ticket_raw, *, headless=False):
    source = Path(sys.executable).resolve().parent
    if (not getattr(sys, "frozen", False) or Path(sys.executable).name != EXE
            or not (source / "_internal").is_dir() or root.is_relative_to(source)
            or source.is_relative_to(root) or config.data_dir().resolve().is_relative_to(source)):
        raise UpdateError("当前安装目录不支持就地更新，请下载完整安装包。")
    old = installed()
    if select(verified_manifest(ticket_raw), old) != asset:
        raise UpdateError("更新目标已变化，请重新检查。")
    verify_package(package_path(root, asset), asset)
    backup = _bundle(root, job["job"])
    folder = backup / "app"
    sizes = _contents(source)
    if (shutil.disk_usage(root).free < sum(sizes.values()) + 64 * 1024**2 or
            shutil.disk_usage(source).free < sum(sizes.values()) * 2 + 128 * 1024**2):
        raise UpdateError("磁盘空间不足，无法保留旧版和安装新版本。")
    folder.mkdir(parents=True, exist_ok=False)
    hashes = _copy_verified(source, folder)
    ticket = dict(application=str(source), root=str(root), hashes=hashes, job=job, old=old,
                  registration=_registration(source), owner=os.getpid(), headless=headless,
                  manifest=ticket_raw.decode("utf8"))
    atomic(backup / "handoff.dpapi", dpapi.protect(json.dumps(ticket).encode(), entropy=_ENTROPY))
    return backup


def launch_helper(root, job, backup, cancel):
    # Wait for an explicit handshake before asking the original tray to exit.
    proc = _spawn([backup / "app" / EXE, "--apply-update", job["job"]], env=_env())
    for _ in range(250):
        if cancel.wait(.1) or proc.poll() is not None:
            break
        if (backup / "ready").exists():
            return proc
    atomic(backup / "abort", {})
    raise UpdateError("无法启动更新助手，Switcher 将继续运行。")


def _parent_handle(pid):
    from ctypes import wintypes as w
    k = ctypes.WinDLL("kernel32", use_last_error=True)
    k.OpenProcess.argtypes = [w.DWORD, w.BOOL, w.DWORD]
    k.OpenProcess.restype = w.HANDLE
    k.WaitForSingleObject.argtypes = [w.HANDLE, w.DWORD]
    k.CloseHandle.argtypes = [w.HANDLE]
    handle = k.OpenProcess(0x00100000, False, pid)
    if not handle:
        raise UpdateError("无法确认原 Switcher 实例。")
    return k, handle


def _wait_exit(backup, ticket):
    k, parent = _parent_handle(ticket["owner"])
    try:
        atomic(backup / "ready", {})
        for _ in range(400):
            if (backup / "abort").exists():
                return False
            if k.WaitForSingleObject(parent, 100) == 0:
                return (backup / "go").exists()
        return False
    finally:
        k.CloseHandle(parent)


def setup_command(exe, target):
    return [exe, "/VERYSILENT", "/SUPPRESSMSGBOXES", "/NORESTART", "/RESTARTEXITCODE=3010",
            "/NOCLOSEAPPLICATIONS", "/NORESTARTAPPLICATIONS", "/SP-", "/CSUPDATE=1",
            "/DIR=" + str(target)]


def _restart(root, ticket, expected, phase):
    from .application import instance_info
    job = ticket["job"]
    args = [_install_dir(ticket) / EXE, "--background"]
    if ticket["headless"]:
        args.append("--no-tray")
    child = _spawn(args, env={**_env(), "CS_UPDATE_VERIFY": job["job"]})
    client = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    end = time.monotonic() + _TIMEOUT
    while time.monotonic() < end and child.poll() is None:
        time.sleep(.3)
        try:
            info = instance_info()
            if not info or info.get("pid") != child.pid:
                continue
            with client.open(info["url"].rstrip("/") + "/api/health?quick=1", timeout=2) as f:
                ping = json.load(f)
            if (ping.get("service_pid") == child.pid and ping.get("version") == expected["version"]
                    and ping.get("update_ready") and ping.get("build_id") == identifier(expected)
                    and ping.get("commit") == expected["commit"]):
                with client.open(info["url"], timeout=3) as page:
                    if b'id="updateDialog"' not in page.read(3 * 1024 * 1024):
                        break
                if child.poll() is not None:
                    break
                record(root, job, phase, "已安装并启动新版本。" if phase == "updated"
                       else "新版未能正常启动，已恢复旧版。")
                return True
            if ping.get("update_ready"):
                break
        except (OSError, ValueError):
            continue
    # This handle belongs to the candidate we started and it has not been
    # allowed to start background work yet. Never search or kill by name.
    if child.poll() is None:
        child.terminate()
        child.wait(timeout=10)
    return False


def _run_install(root, backup, ticket, *, recovering=False):
    job, source = ticket["job"], _install_dir(ticket)
    outcome = read(root / "operation.json", {})
    if outcome.get("job") != job["job"] or outcome.get("phase") not in _PENDING:
        return
    try:
        target = select(verified_manifest(ticket["manifest"].encode()), ticket["old"])
        if not target or target["id"] != job["target"] or ticket["old"] != installed():
            raise UpdateError("此次升级的构建已变更。")
        if not recovering:
            package = package_path(root, target)
            verify_package(package, target)
            record(root, job, "installing", "正在安装更新。")
            # PyInstaller sets a DLL search path. Do not leak it into Inno.
            ctypes.windll.kernel32.SetDllDirectoryW(None)
            cmd = setup_command(package, source)
            installer = _spawn(cmd, env=_env())
            if installer.wait() != 0:
                raise UpdateError("安装程序未能完成更新。")
        if not recovering or outcome.get("phase") != "rolling_back":
            record(root, job, "verifying", "正在确认新版本能否正常启动。")
            if _restart(root, ticket, target, "updated"):
                return
    except (OSError, ValueError, UpdateError, subprocess.SubprocessError):
        pass
    record(root, job, "rolling_back", "正在恢复上一个版本。")
    # The marker is separate from the journal so that an interrupted repair
    # cannot repeatedly overwrite a working installation.
    marker = backup / "rollback-once"
    try:
        marker.touch(exist_ok=False)
        _restore_files(backup / "app", source, ticket["hashes"])
        if ticket.get("registration"):
            _registration(source, ticket["registration"])
        if _restart(root, ticket, ticket["old"], "rolled_back"):
            return
    except (OSError, ValueError, UpdateError, subprocess.SubprocessError):
        pass
    record(root, job, "failed", "请在电脑上重新安装 Switcher。上一版备份已保留。")


def run_helper(job_id, *, recovering=False):
    from .windows_ui import SingleInstance
    root = update_root()
    backup = _bundle(root, job_id)
    if Path(sys.executable).resolve() != backup / "app" / EXE:
        return 2
    single = SingleInstance("Local\\CodexSwitcherUpdate-" + job_id)
    if not single.acquired:
        single.close()
        return 3
    try:
        ticket = _read_ticket(root, job_id)
        if ticket["hashes"][EXE] != _hash(Path(sys.executable)):
            return 4
        if not recovering and not _wait_exit(backup, ticket):
            return 5
        _run_install(root, backup, ticket, recovering=recovering)
        return 0
    finally:
        single.close()


def recover_or_wait(verify):
    """Called only by the installed launcher, before starting any services."""
    from .windows_ui import SingleInstance
    root = update_root()
    state = read(root / "operation.json", {})
    if state.get("phase") not in _PENDING:
        return False
    job_id = state["job"]
    backup = _bundle(root, job_id)
    ticket = _read_ticket(root, job_id)
    if Path(sys.executable).resolve() != _install_dir(ticket) / EXE:
        raise UpdateError("更新目录已改变，请重新安装 Switcher。")
    instance = SingleInstance("Local\\CodexSwitcherUpdate-" + job_id)
    try:
        if not instance.acquired:
            return verify != job_id
        if verify:
            raise UpdateError("更新助手已退出。")
        helper = backup / "app" / EXE
        if ticket["hashes"][EXE] != _hash(helper):
            raise UpdateError("更新中断，旧版文件校验失败，请手动安装。")
        # The new helper needs the same single-instance name. Release it
        # before launch; competing launchers are serialized inside run_helper.
        instance.close()
        instance = None
        _spawn([helper, "--recover-update", job_id], env=_env())
        return True
    finally:
        if instance is not None:
            instance.close()


def wait_for_result(job_id, stopped):
    end = time.monotonic() + _TIMEOUT + 20
    path = update_root() / "operation.json"
    while not stopped.wait(.2) and time.monotonic() < end:
        item = read(path, {})
        if item.get("job") != job_id:
            return False
        if item.get("phase") in FINAL:
            return item["phase"] in {"updated", "rolled_back"}
    return False


def prune(root, keep, keep_package=None):
    """Remove only this updater's own stale cache entries, never the app or data."""
    if not root.exists() or root.resolve() != root:
        return
    previous = root / "previous"
    packages = root / "packages"
    if previous.is_dir() and previous.resolve() == previous:
        for path in previous.iterdir():
            if (path.name != keep and re.fullmatch("[0-9a-f]{24}", path.name)
                    and path.resolve() == path and path.is_dir() and path.parent == previous
                    and (path / "handoff.dpapi").is_file()):
                shutil.rmtree(path, ignore_errors=True)
    if packages.is_dir() and packages.resolve() == packages:
        for p in packages.iterdir():
            if (re.fullmatch(r"[a-f0-9]{64}\.(?:exe|part|resume)", p.name) and
                    p.stem != keep_package and p.resolve() == p and p.is_file()):
                try:
                    p.unlink()
                except OSError:
                    pass
