"""Exercise the released updater boundary using a disposable previous client.

Only the *old* fixture knows a one-use test public key. Neither the new
installer nor the shipped verification code accepts that key. No account
or desktop session is needed. Locally use --compiler to build an isolated,
unregistered Inno fixture. CI exercises the actual release installer.
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request

from smoke_test import recovery_fixture, pe_architecture
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from codex_switcher import __version__
from codex_switcher.update_install import EXE, atomic
from codex_switcher.update_release import (PREFIX, PUBLIC_KEYS, REPO, UpdateError, asset_name,
                                           identifier, verified_manifest)


def fixtures(installer, target, old_version):
    raw = installer.read_bytes()
    digest = hashlib.sha256(raw).hexdigest()
    manifest = dict(schema=1, repo=REPO, version=target["version"], build=target["build"],
                    attempt=target["attempt"], commit=target["commit"], minimum=old_version,
                    notes="offline install test", assets={
                        arch: dict(name=asset_name(__version__, arch), sha256=digest, size=len(raw))
                        for arch in ("x64", "arm64")})
    bodies = [json.dumps(m, sort_keys=True).encode() for m in (manifest, {**manifest, "commit": "f"*40})]
    # Node is available on both build architectures. Its ephemeral private
    # key never leaves this child, even in temporary files or environment.
    result = subprocess.run(["node", "-e", """
      const c = require('node:crypto');
      const {privateKey,publicKey} = c.generateKeyPairSync('ec',{namedCurve:'prime256v1'});
      const {x,y} = publicKey.export({format:'jwk'});
      const key = Buffer.concat([x,y].map(v=>Buffer.from(v,'base64url'))).toString('base64');
      const signatures = JSON.parse(require('node:fs').readFileSync(0)).map(body=>
        c.sign('sha256',Buffer.from(body,'base64'),{key:privateKey,dsaEncoding:'ieee-p1363'}).toString('base64'));
      console.log(JSON.stringify({key,signatures}));
    """], input=json.dumps([base64.b64encode(PREFIX + b).decode() for b in bodies]).encode(),
        stdout=subprocess.PIPE, timeout=15, check=True)
    key = json.loads(result.stdout)
    envelopes = []
    for body, signature in zip(bodies, key["signatures"], strict=True):
        item = json.dumps(dict(payload=base64.b64encode(body).decode(), key_id="publisher-1",
                               signature=signature)).encode()
        verified_manifest(item, keys={"publisher-1": key["key"]})
        try:
            verified_manifest(item)
        except UpdateError:
            pass
        else:
            raise AssertionError("test signing key trusted by production")
        envelopes.append(item)
    return digest, key["key"], envelopes


def build_old(base, public):
    project = base / "fixture"
    for name in ("switcher.pyw", "LICENSE", "packaging/CodexSwitcher.spec",
                 "build/app.ico", "build/build-info.json", "build/version-info.txt"):
        (project/name).parent.mkdir(exist_ok=True, parents=True)
        shutil.copy2(ROOT/name, project/name)
    for name in ("codex_switcher", "extension", "build/remote"):
        shutil.copytree(ROOT/name, project/name, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
    release = project / "codex_switcher/update_release.py"
    src = release.read_text(encoding="utf8")
    assert src.count(PUBLIC_KEYS["publisher-1"]) == 1
    release.write_text(src.replace(PUBLIC_KEYS["publisher-1"], public), encoding="utf8")
    # A single throwaway bundle can represent an earlier version or build.
    (project / "codex_switcher/__init__.py").write_text(
        "import json, pathlib\n__version__ = json.loads(pathlib.Path(__file__).with_name("
        "'build-info.json').read_text(encoding='utf8'))['version']\n", encoding="utf8")
    env = dict(os.environ)
    env.pop("PYTHONPATH", None)
    subprocess.run([sys.executable, "-m", "PyInstaller", "--noconfirm", "--log-level", "WARN",
                    "--workpath", "old-work", "--distpath", "old-dist", "packaging/CodexSwitcher.spec"],
                   cwd=project, env=env, check=True, timeout=350)
    return project / "old-dist/CodexSwitcher"


def wait_for(fn, desc, timeout=90):
    until = time.monotonic() + timeout
    while time.monotonic() < until:
        try:
            if found := fn():
                return found
        except (OSError, ValueError, KeyError):
            pass
        time.sleep(.2)
    raise AssertionError(f"Timed out waiting for {desc}")


def exercise(base, old, installer, target, previous, digest, raw, rollback):
    base.mkdir()
    app = base / "Switcher fixture"
    shutil.copytree(old, app)
    atomic(app / "_internal/codex_switcher/build-info.json", previous)
    env = {**os.environ, "CODEX_HOME": str(base), "CODEX_SWITCHER_AUTH": str(base/"none.json"),
           "CODEX_SWITCHER_GOALS_DB": str(base/"blank-goals.sqlite"), "CODEX_SWITCHER_QUEUE_DB": str(base/"blank-queue.sqlite"),
           "CODEX_SWITCHER_HOST": "127.0.0.1", "CODEX_SWITCHER_ENABLE_AUTO_SWITCH": "0",
           "CODEX_SWITCHER_ENABLE_LOGIN": "0", "CODEX_SWITCHER_AUTO_LOGIN_ON_IMPORT": "0",
           "CODEX_SWITCHER_ENABLE_AUTO_RESET": "0", "CODEX_SWITCHER_GOAL_RESUME_WATCHDOG": "0",
           "PATH": str(Path(os.environ["SystemRoot"]) / "System32")}
    with socket.socket() as blocker:
        blocker.bind(("127.0.0.1", 0))
        blocker.listen()
        env["CODEX_SWITCHER_PORT"] = str(blocker.getsockname()[1])
        manual, paused = recovery_fixture(base, env)
        data = Path(env["CODEX_SWITCHER_DATA"])
        root = data / "updates"
        atomic(root / "preferences.json", {"check": False, "downloaded": identifier(target)})
        atomic(root / "release.json", raw)
        (root/"packages").mkdir()
        shutil.copy2(installer, root/"packages"/(digest+".exe"))
        instance = data / "app-instance.json"
        progress = root / "operation.json"
        client = urllib.request.build_opener(urllib.request.ProxyHandler({}))

        def call(path, body=None):
            url = json.loads(instance.read_bytes())["url"]
            headers = {"X-Switcher-Update": "dashboard", "Origin": url, "Content-Type": "application/json"}
            request = urllib.request.Request(url + "/api/" + path, data=None if body is None else json.dumps(body).encode(),
                                             headers=headers)
            with client.open(request, timeout=6) as f:
                return json.load(f)

        def stop():
            if instance.exists():
                subprocess.run([str(app / EXE), "--exit"], env=env, timeout=20, creationflags=subprocess.CREATE_NO_WINDOW)
                wait_for(lambda: not instance.exists(), "fixture shutdown", 15)
                time.sleep(.5)

        proc = subprocess.Popen([str(app / EXE), "--background", "--no-tray"], env=env,
                                creationflags=subprocess.CREATE_NO_WINDOW)
        try:
            before = wait_for(lambda: call("updates/status"), "fixture startup")
            assert before["installed"] == previous and before["downloaded"], before
            assert before["target"]["revision"] == (previous["version"] == target["version"])
            assert int(json.loads(instance.read_bytes())["url"].split(":")[-1]) != blocker.getsockname()[1]
            call("setup/progress", {"confirm": True, "step": 2, "browser_mode": "local", "local_selected": False})
            assert not call("accounts/add", {"email": "fixture@example.com"}).get("login")
            call("goals")
            request = {"confirm": True, "target": identifier(target)}
            owner = call("updates/install", request)
            job = owner["job"]["job"]
            assert json.loads(progress.read_bytes())["job"] == job
            assert call("updates/install", request)["job"]["job"] == job
            last = None
            until = time.monotonic() + 75
            while proc.poll() is None and time.monotonic() < until:
                try:
                    state = call("updates/status")
                    if last != state["phase"]:
                        last = state["phase"]
                        print(base.name, last, state["message"], flush=True)
                    assert last not in ("failed", "cancelled")
                except (OSError, ValueError, KeyError):
                    pass
                time.sleep(.6)
            assert proc.wait(5) == 0
            def result():
                phase = json.loads(progress.read_bytes())["phase"]
                return phase if phase in {"updated", "rolled_back", "failed", "cancelled"} else None
            phase = wait_for(result, "helper and bundle verification", 165)
            assert phase == ("rolled_back" if rollback else "updated"), phase
            def verified():
                answer = call("updates/status")
                return answer if (answer.get("job") or {}).get("job") == job else None
            after = wait_for(verified, "new instance handoff")
            assert after["installed"] == (previous if rollback else target)
            assert after["phase"] == phase and not after["busy"]
            assert [row["job"] for row in after["history"]] == [job]
            assert after["settings"]["check"] is False
            assert call("setup/status")["step"] == 2
            assert any(a["email"] == "fixture@example.com" for a in call("accounts")["accounts"])
            goals = call("goals")
            assert not goals["pending_resume"] and not goals["last_resume"]
            assert goals["resume_queue"]["switch_preview"][paused]["reason"] == "paused_by_user"
            assert goals["resume_queue"]["switch_preview"][manual]["eligible"]
            assert not (base / "none.json").exists()
            assert not (base / "blank-queue.sqlite").exists()
            print(base.name, identifier(previous), "->", identifier(target), phase, flush=True)
        except BaseException:
            if progress.exists():
                print(json.loads(progress.read_bytes()).get("phase"))
            log = data/"logs/app.log"
            if log.exists():
                print(log.read_text(encoding="utf8")[-2600:])
            raise
        finally:
            stop()
            if proc.poll() is None:
                proc.terminate()
                proc.wait(10)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--arch", choices=["x64","arm64"], required=True)
    parser.add_argument("--folder", type=Path, default=Path("dist"))
    parser.add_argument("--compiler", type=Path)
    parser.add_argument("--smoke", type=Path)
    args = parser.parse_args()
    folder = args.folder.resolve()
    smoke = args.smoke or folder/f"smoke-{args.arch}.json"
    result = json.loads(smoke.read_bytes())
    target = result["installed"]
    assert target["arch"] == args.arch and target["version"] == __version__
    assert target["build"] > 1 and result["clean_exit"]
    previous_version = "0.7.11" if __version__ == "0.7.12" else "0.7.12"
    with tempfile.TemporaryDirectory(prefix="cs-update-") as folder_name:
        base = Path(folder_name)
        if args.compiler:
            assert not os.getenv("GITHUB_ACTIONS")
            installer = base / asset_name(__version__, args.arch)
            subprocess.run([str(args.compiler.resolve()), "/Q", "/DUpdateFixture", "/DAppVersion="+__version__,
                            "/DTargetArch="+args.arch, "/DAppSource="+str(folder/"CodexSwitcher"),
                            "/O"+str(base), str(ROOT/"packaging/installer.iss")], check=True)
        elif os.getenv("GITHUB_ACTIONS") == "true" and os.getenv("RUNNER_ENVIRONMENT") == "github-hosted":
            installer = folder / asset_name(__version__, args.arch)
        else:
            raise SystemExit("Use --compiler locally for an unregistered, shortcut-free test installer.")
        assert pe_architecture(folder / "CodexSwitcher"/EXE) == args.arch
        digest, key, envelopes = fixtures(installer, target, previous_version)
        old = build_old(base, key)
        assert pe_architecture(old/EXE) == args.arch
        for name, version, rollback in [("cross-version",previous_version,False), ("revision",__version__,False),
                                        ("rollback",previous_version,True)]:
            previous = {**target, "version":version, "build":target["build"]-1, "attempt":1,"commit":"0"*40}
            exercise(base/name, old, installer, target, previous, digest, envelopes[int(rollback)], rollback)
            time.sleep(.6)
        result.update(update_install_test=not args.compiler, isolated_install_test=bool(args.compiler),
                      rollback_test=True, revision_test=True, cross_version_test=True, installer_sha256=digest)
        atomic(smoke, result)


if __name__ == "__main__":
    main()
