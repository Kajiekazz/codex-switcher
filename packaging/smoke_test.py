"""Verify a native bundle with an empty profile and no developer tools on PATH."""
import argparse
import base64
import ctypes
from contextlib import closing
import json
import os
from pathlib import Path
import socket
import sqlite3
import struct
import subprocess
import tempfile
import time
import urllib.request


def pe_architecture(path):
    with Path(path).open("rb") as file:
        assert file.read(2) == b"MZ", path
        file.seek(0x3C)
        offset = struct.unpack("<I", file.read(4))[0]
        file.seek(offset)
        assert file.read(4) == b"PE\0\0", path
        machine = struct.unpack("<H", file.read(2))[0]
    return {0x8664: "x64", 0xAA64: "arm64"}.get(machine, hex(machine))


def recovery_fixture(folder, env):
    """Seed old pauses, then compare a manual replacement with an automatic queue turn."""
    data = folder / "recovery-data"
    data.mkdir()
    state = folder / "recovery-state.sqlite"
    ids = ["00000001-ab01-4000-8000-000000000001", "00000002-ab01-4000-8000-000000000001"]
    with closing(sqlite3.connect(state)) as db:
        db.execute("CREATE TABLE threads (id TEXT PRIMARY KEY, title TEXT, archived INTEGER, rollout_path TEXT)")
        for tid, trigger in zip(ids, ("composer", "queue")):
            path = folder / f"fixture-{trigger}.jsonl"
            events = [
                {"type": "event_msg", "timestamp": "2026-12-16T13:42:49Z", "payload": {
                    "type": "task_started", "turn_id": "replacement", "turn_attribution": {"turn_trigger": trigger}}},
                {"type": "event_msg", "timestamp": "2026-12-16T14:03:05Z", "payload": {
                    "type": "task_complete", "turn_id": "replacement", "error": {"codex_error_info": "usage_limit_reached"}}},
            ]
            path.write_text("".join(json.dumps(e) + "\n" for e in events), encoding="utf-8")
            db.execute("INSERT INTO threads VALUES (?,?,0,?)", (tid, trigger, str(path)))
        db.commit()
    pause = {"managed": True, "at": "2026-12-16T05:26:12Z", "goal_paused": True,
             "turn_id": "old", "after_turn": True, "error": "desktop_ipc_unavailable"}
    (data / "resume-pauses.json").write_text(json.dumps(dict.fromkeys(ids, pause)), encoding="utf-8")
    (data / "resume-modes.json").write_text(json.dumps(dict.fromkeys(ids, "continuous")), encoding="utf-8")
    env.update(CODEX_SWITCHER_DATA=str(data), CODEX_SWITCHER_STATE_DB=str(state),
               CODEX_SWITCHER_AUTO_RESUME_AFTER_SWITCH="1", CODEX_SWITCHER_AUTO_RESUME_THREADS=json.dumps(ids),
               CODEX_SWITCHER_GOAL_RESUME_WAKE="0", CODEX_SWITCHER_GOAL_RESUME_WATCHDOG="0")
    return ids


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("binary", type=Path)
    parser.add_argument("--arch", choices=["x64", "arm64"], required=True)
    parser.add_argument("--headless", action="store_true")
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    binary = args.binary.resolve()
    architecture = pe_architecture(binary)
    assert architecture == args.arch, (architecture, args.arch)
    # Both the Python DLL and Playwright driver must match the advertised build.
    assert pe_architecture(binary.parent / "_internal/python314.dll") == args.arch
    assert pe_architecture(binary.parent / "_internal/playwright/driver/node.exe") == args.arch
    decoder = list((binary.parent / "_internal").rglob("zxingcpp*.pyd"))
    imaging = list((binary.parent / "_internal/PIL").glob("_imaging.*.pyd"))
    assert decoder and imaging, "native QR decoder or image runtime missing"
    for library in decoder + imaging:
        assert pe_architecture(library) == args.arch, library
    result = {"architecture": architecture, "developer_tools_on_path": False}
    with tempfile.TemporaryDirectory(prefix="codex-switcher-smoke-") as directory:
        folder = Path(directory)
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        env = {**os.environ, "CODEX_HOME": str(folder), "CODEX_SWITCHER_DATA": str(folder / "data"),
               "CODEX_SWITCHER_AUTH": str(folder / "absent-auth.json"),
               "CODEX_SWITCHER_STATE_DB": str(folder / "absent-state.sqlite"),
               "CODEX_SWITCHER_GOALS_DB": str(folder / "absent-goals.sqlite"),
               "CODEX_SWITCHER_QUEUE_DB": str(folder / "absent-queue.sqlite"),
               "CODEX_SWITCHER_PORT": str(port), "CODEX_SWITCHER_HOST": "127.0.0.1",
               "CODEX_SWITCHER_ENABLE_AUTO_SWITCH": "0", "CODEX_SWITCHER_ENABLE_AUTO_RESET": "0",
               "CODEX_SWITCHER_ENABLE_LOGIN": "0", "CODEX_SWITCHER_AUTO_LOGIN_ON_IMPORT": "0",
               "CODEX_SWITCHER_AUTO_RESUME_AFTER_SWITCH": "0",
               "PATH": str(Path(os.environ["SystemRoot"]) / "System32")}
        base = "http://127.0.0.1:" + str(port)
        flags = subprocess.CREATE_NO_WINDOW
        if not args.headless:
            flags |= subprocess.CREATE_BREAKAWAY_FROM_JOB
        def get(path):
            with urllib.request.urlopen(base + path, timeout=3) as response:
                return json.load(response)
        def post(path, body):
            request = urllib.request.Request(base + path, data=json.dumps(body).encode(),
                                             headers={"Content-Type": "application/json"})
            with urllib.request.urlopen(request, timeout=10) as response:
                return json.load(response)
        def wait_ready(processes):
            nonlocal base
            deadline = time.monotonic() + 65
            while time.monotonic() < deadline:
                try:
                    # Auto-selection is published atomically after binding.
                    base = json.loads((Path(env["CODEX_SWITCHER_DATA"]) / "app-instance.json").read_text())["url"]
                    if get("/api/health").get("desktop_launcher"):
                        return
                except OSError:
                    pass
                assert any(proc.poll() is None for proc in processes), "all launchers exited before becoming ready"
                time.sleep(.2)
            raise AssertionError("application did not become ready")
        processes = []
        blocker = socket.socket()
        blocker.bind(("127.0.0.1", port))
        blocker.listen()
        try:
            offline = subprocess.run([
                str(binary.parent / "_internal/playwright/driver/node.exe"), "--use-system-ca",
                str(binary.parent / "_internal/remote/bridge.mjs"), "--self-test",
            ], env=env, capture_output=True, text=True, timeout=30, creationflags=flags)
            assert offline.returncode == 0 and "PASS remote offline" in offline.stdout, "remote self-test failed"
            result["remote_offline"] = True
            diagnose = folder / "diagnose.json"
            subprocess.run([str(binary), "--diagnose", str(diagnose)], env=env, timeout=20,
                           check=True, creationflags=flags)
            diagnostic = json.loads(diagnose.read_text())
            assert diagnostic["native_desktop_display"], "native desktop probe unavailable in installed bundle"
            result["native_desktop_display"] = True
            assert diagnostic["native_desktop_actions"], "native desktop lifecycle unavailable in installed bundle"
            result["native_desktop_actions"] = True
            assert diagnostic["frozen"] and diagnostic["dashboard"]
            assert not diagnostic["browser"]["ready"], "browser should not be bundled"
            command = [str(binary), "--background", *(["--no-tray"] if args.headless else [])]
            # Start concurrently, before health is ready, to cover the mutex
            # ownership race as well as ordinary repeated opening.
            for _ in range(3):
                processes.append(subprocess.Popen(command, env=env, creationflags=flags))
            wait_ready(processes)
            owner = json.loads((folder / "data/app-instance.json").read_text())["pid"]
            assert base != "http://127.0.0.1:" + str(port)
            result["occupied_port_auto_selected"] = True
            proc = next(proc for proc in processes if proc.pid == owner)
            for duplicate in processes:
                if duplicate is not proc:
                    assert duplicate.wait(65) == 0, "duplicate launcher failed"
            assert proc.poll() is None
            assert get("/api/health")["service_pid"] == owner
            result["concurrent_launch_reuses_service"] = True
            subprocess.run(command, env=env, timeout=20, check=True, creationflags=flags)
            assert json.loads((folder / "data/app-instance.json").read_text())["pid"] == owner
            result["duplicate_reuses_service"] = True
            assert get("/api/setup/status")["show_guide"]
            result["first_run_guide"] = True
            assert get("/api/health")["session_api_version"] >= 6
            with urllib.request.urlopen(base + "/", timeout=10) as response:
                dashboard = response.read().decode("utf-8")
            assert 'id="loginVerificationCode"' in dashboard
            assert 'id="goalResumeMode"' in dashboard
            assert 'id="goalPicker"' in dashboard and 'id="resumeQueueList"' in dashboard
            assert all(f'id="{item}"' in dashboard for item in (
                "tdSearch", "tdFeed", "tdMode", "tdSend", "tdLatest", "tdControls", "tdBack", "tdHistory"))
            assert 'id="tdModeSeg"' not in dashboard
            result["task_board"] = True
            assert all(f'id="{item}"' in dashboard for item in ("tdBatch", "tdBulkResume", "tdBulkPause", "tdBulkDetach"))
            assert 'value="manage">只加入管理' in dashboard
            assert 'mode.id = "tdRunMode"' in dashboard
            assert "idle" in get("/api/goals")["resume_queue"]["display_counts"]
            result["conversation_manager"] = True
            assert 'id="tdEffort"' in dashboard and 'aria-label="下一轮思考程度"' in dashboard
            assert 'cancel_pending_effort' in dashboard
            result["reasoning_control"] = True
            assert 'id="poolFilters"' in dashboard and 'id="poolSort"' in dashboard
            assert dashboard.index('id="accounts"') < dashboard.index('id="resumeQueue"')
            assert 'id="remoteBtn"' in dashboard and 'id="remoteDialog"' in dashboard
            req = urllib.request.Request(base + "/api/remote/status", headers={"X-Switcher-Remote": "dashboard"})
            with urllib.request.urlopen(req, timeout=5) as response:
                assert json.load(response) == {"ok": True, "phase": "idle"}
            result["remote_default_off"] = True
            assert 'id="updateDialog"' in dashboard
            request = urllib.request.Request(base + "/api/updates/status", headers={"X-Switcher-Update": "dashboard"})
            with urllib.request.urlopen(request, timeout=5) as response:
                update = json.load(response)
            result["installed"] = update["installed"]
            if env.get("GITHUB_RUN_NUMBER"):
                assert update["enabled"] and update["installed"]["arch"] == architecture
            assert not update["busy"] and update["settings"] == {"check": True, "download": False, "idle_install": False}
            assert 'id="remoteMinutes"' in dashboard and '<option value="0" selected>永久' in dashboard
            result["remote_unlimited_option"] = True
            result["account_pool_and_managed_tasks"] = True
            result["verification_input_and_resume_modes"] = True
            post("/api/setup/progress", {"confirm": True, "step": 2, "browser_mode": "local", "local_selected": False})
            assert get("/api/setup/status")["step"] == 2
            post("/api/accounts/add", {"email": "fixture@example.com"})
            fixture = Path(__file__).resolve().parents[1] / "tests/fixtures/totp-setup/binding.png"
            imported = post("/api/accounts/totp/import", {
                "confirm": True, "email": "fixture@example.com",
                "image": base64.b64encode(fixture.read_bytes()).decode("ascii"),
            })
            assert imported["account"]["has_totp"]
            assert "totp" not in imported["account"]
            assert get("/api/setup/status")["accounts"]["ready"] == 0
            result["native_qr_import"] = True
            result["saved_credentials_not_mistaken_for_authorization"] = True
            if not args.headless:
                user = ctypes.WinDLL("user32", use_last_error=True)
                user.FindWindowW.argtypes = [ctypes.c_wchar_p, ctypes.c_wchar_p]
                user.FindWindowW.restype = ctypes.c_void_p
                user.PostMessageW.argtypes = [ctypes.c_void_p, ctypes.c_uint, ctypes.c_size_t, ctypes.c_ssize_t]
                hwnd = None
                for _ in range(50):
                    hwnd = user.FindWindowW("CodexSwitcherTray_" + str(owner), None)
                    if hwnd:
                        break
                    time.sleep(.1)
                assert hwnd, "native tray not created"
                user.PostMessageW(hwnd, 0x0010, 0, 0)
                result["native_tray"] = True
            else:
                subprocess.run([str(binary), "--exit"], env=env, timeout=20, check=True, creationflags=flags)
            proc.wait(15)
            assert proc.returncode == 0
            assert not (folder / "data/app-instance.json").exists()
            result["clean_exit"] = True
            if args.headless:
                manual, queued = recovery_fixture(folder, env)
                for _ in range(2):
                    # Relaunch with the same isolated profile. No account,
                    # startup recovery, auto-switch, or real desktop dispatch.
                    child = subprocess.Popen(command, env=env, creationflags=flags)
                    processes.append(child)
                    wait_ready([child])
                    assert get("/api/health")["service_pid"] == child.pid
                    status = get("/api/goals")
                    board = status["resume_queue"]
                    assert board["switch_preview"][manual] == {"eligible": True, "reason": "usage_limited"}
                    assert board["switch_preview"][queued] == {"eligible": False, "reason": "paused_by_user"}
                    assert board["display_counts"]["waiting"] == 1 and len(board["control_history"]) == 1
                    assert not status["pending_resume"] and not status["last_resume"]
                    subprocess.run([str(binary), "--exit"], env=env, timeout=20, check=True, creationflags=flags)
                    assert child.wait(15) == 0
                result["manual_turn_after_pause"] = True
        finally:
            blocker.close()
            for proc in processes:
                if proc.poll() is None:
                    proc.terminate()
                    proc.wait(10)
            if not result.get("clean_exit"):
                log = folder / "data/logs/app.log"
                if log.exists():
                    print(log.read_text(encoding="utf8")[-8000:])
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps(result, indent=2), encoding="utf8")
    print(json.dumps(result))


if __name__ == "__main__":
    main()
