"""No network, real installations or desktop sessions."""
import base64
import hashlib
import io
import json
from pathlib import Path
import subprocess
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from codex_switcher import update_install as install, update_release as release
from codex_switcher.update_download import Cancelled, PackageDownload, check_release, _url
from codex_switcher.update_guard import ActivityGate, busy_reason
from codex_switcher.updater import UpdateManager, RequestError

PAYLOAD = b"MZ" + b"fixture" * 1000
PREVIOUS = dict(version="0.7.12", build=101, attempt=1, arch="x64", commit="1" * 40)


def manifest(**kw):
    data = dict(schema=1, repo=release.REPO, version="0.7.12", build=102, attempt=1,
                commit="2" * 40, minimum="0.7.12", notes="更新说明")
    data.update(kw)
    data["assets"] = {a: dict(name=release.asset_name(data["version"], a), size=len(PAYLOAD),
                              sha256=hashlib.sha256(PAYLOAD).hexdigest()) for a in ("arm64", "x64")}
    return data


class Response(io.BytesIO):
    def __init__(self, data, status=200, **headers):
        super().__init__(data)
        self.status, self.headers = status, headers


class ReleaseTests(unittest.TestCase):
    def test_numeric_version_revision_and_architecture(self):
        for build, attempt, expected in [(99, 40, False), (101, 1, False), (101, 2, True), (102, 1, True)]:
            target = release.select(manifest(build=build, attempt=attempt), PREVIOUS)
            self.assertEqual(bool(target), expected)
            if target:
                self.assertTrue(target["revision"])
        new = manifest(build=1, version="0.7.13")
        self.assertFalse(release.select(new, PREVIOUS)["revision"])
        self.assertIsNone(release.select(new, {**PREVIOUS, "version":"0.7.14"}))
        self.assertTrue(release.select({**new, "minimum":"0.7.13"}, PREVIOUS)["manual"])
        self.assertTrue(release.select(new, {**PREVIOUS, "arch":"arm64"})["name"].endswith("arm64-Setup.exe"))

    def test_invalid_metadata_and_redirects(self):
        for change in (dict(schema=2), dict(repo="unknown"), dict(build=True), dict(attempt=0),
                       dict(commit="main"), dict(version="0.7.12-rc"), dict(minimum="1.0.0"), dict(notes="x"*10001)):
            with self.subTest(change=list(change)), self.assertRaises(ValueError):
                release.validate(manifest(**change))
        for change in (dict(sha256="z"*64), dict(size=0), dict(size=True), dict(size=release.MAX_PACKAGE+1),
                       dict(name="../installer.exe")):
            data = manifest()
            data["assets"]["arm64"].update(change)
            with self.assertRaises(ValueError):
                release.validate(data)
        data["assets"].pop("arm64")
        with self.assertRaises(ValueError):
            release.validate(data)
        for url in ("file:///tmp/Setup.exe", "http://github.com/foo", "https://github.com.example.org/x",
                    "https://foo@github.com/x", "https://github.com:8080/foo", "https://api.github.com/path#foo"):
            with self.assertRaises(release.UpdateError):
                _url(url)

    def test_real_system_signature_verification_and_api_fallback(self):
        raw = json.dumps(manifest(), sort_keys=True).encode()
        signed = subprocess.run(["node", "-e", """
          const c=require("node:crypto"), {publicKey, privateKey}=c.generateKeyPairSync("ec",{namedCurve:"prime256v1"});
          const {x,y}=publicKey.export({format:"jwk"});
          const pub=Buffer.concat([Buffer.from(x,"base64url"),Buffer.from(y,"base64url")]);
          const sig=c.sign("sha256",require("node:fs").readFileSync(0),{key:privateKey,dsaEncoding:"ieee-p1363"});
          console.log(pub.toString("base64")+" "+sig.toString("base64"));
        """], input=release.PREFIX+raw, check=True, stdout=subprocess.PIPE, timeout=20).stdout.split()
        keys = {"test": signed[0].decode()}
        env = dict(key_id="test", signature=signed[1].decode(), payload=base64.b64encode(raw).decode())
        def pack(**kw):
            return json.dumps({**env, **kw}).encode()
        self.assertEqual(release.verified_manifest(pack(), keys=keys), manifest())
        for item in (pack(payload=base64.b64encode(raw+b" ").decode()), pack(signature=keys["test"]),
                     pack(key_id="changed"), pack(signature="*"), b"[]", b" "*(release.MAX_MANIFEST+1)):
            with self.assertRaises(release.UpdateError):
                release.verified_manifest(item, keys=keys)
        with self.assertRaises(release.UpdateError):
            release.verified_manifest(pack())
        fake = Mock(side_effect=[OSError(), Response(json.dumps(dict(draft=False, prerelease=False, assets=[
            {"name":release.MANIFEST, "state":"uploaded", "id":123, "url":"https://example.invalid/"}])).encode()),
            Response(pack())])
        self.assertEqual(check_release(opener=fake, keys=keys)[0], manifest())
        self.assertEqual(fake.call_args.args[0], release.API+"/releases/assets/123")

    def test_api_failure_does_not_claim_latest(self):
        with self.assertRaisesRegex(release.UpdateError, "发布页"):
            check_release(opener=Mock(side_effect=[OSError(), Response(b'{"assets":[]}')]))
        with self.assertRaisesRegex(release.UpdateError, "暂时无法"):
            check_release(opener=Mock(side_effect=OSError()))

    def test_resumed_download_rechecks_etag_size_and_hash(self):
        for valid in (True, False):
            with self.subTest(valid=valid), tempfile.TemporaryDirectory() as tmp:
                dest = Path(tmp) / "package.exe"
                target = release.select(manifest(), PREVIOUS)
                partial = Response(PAYLOAD[1000:], 206, ETag='"A"' if valid else '"B"', **{
                    "Content-Range": f"bytes 1000-{len(PAYLOAD)-1}/{len(PAYLOAD)}"})
                d = PackageDownload(Mock(side_effect=[Response(PAYLOAD[:1000], ETag='"A"'), partial,
                    Response(b"MZ"+b"x"*(len(PAYLOAD)-2)), Response(PAYLOAD)]))
                d._routes = lambda *_: [(1, str(n), "url") for n in range(4)]
                progress = Mock()
                d.download(target, dest, threading.Event(), progress)
                sent = d.open.call_args_list
                self.assertEqual(sent[1].args[1]["Range"], "bytes=1000-")
                self.assertEqual(sent[1].args[1]["If-Range"], '"A"')
                if not valid:
                    self.assertNotIn("Range", sent[2].args[1])
                self.assertEqual(dest.read_bytes(), PAYLOAD)
                self.assertFalse(dest.with_suffix(".resume").exists())
                d.download(target, dest, threading.Event(), progress)
                self.assertEqual(len(sent), 2 if valid else 4)
                self.assertEqual(progress.call_args.args[-1], "已下载")
                dest.write_bytes(b"broken")
                cancel = threading.Event()
                cancel.set()
                with self.assertRaises(Cancelled):
                    d.download(target, dest, cancel, Mock())
                self.assertFalse(dest.exists())


class ManagerTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()
        self.server = Mock()
        self.server.remote_access.authorized_updater.return_value = "iPhone"
        self.runtime = SimpleNamespace(stop=Mock(), headless=True, stopped=threading.Event())
        self.clock = 100000
        self.manager = UpdateManager(self.runtime, root=self.root, current=PREVIOUS, clock=lambda:self.clock,
                                     check=lambda:(manifest(), b"test"), downloader=Mock())
        self.manager._schedule = Mock()
        self.manager._server = self.server
        self.addCleanup(self.manager.close)
        self.manager._do_check(False)
        self.target = self.manager.status()["target"]
        self.body = dict(target=self.target["id"], confirm=True)
        self.path = install.package_path(self.root, self.target)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_bytes(PAYLOAD)

    def test_source_checkout_is_info_only(self):
        manager = UpdateManager(None, root=self.root)
        self.assertFalse(manager.status()["enabled"])
        with self.assertRaises(RequestError):
            manager.command("install", self.body)

    def test_notify_skip_later_and_new_revision(self):
        m = self.manager
        self.assertTrue(m.status()["notify"])
        self.assertFalse(m.command("later", self.body)["notify"])
        self.clock += 86401
        self.assertTrue(m.status()["notify"])
        self.assertFalse(m.command("skip", self.body)["notify"])
        self.assertTrue(m.command("remind", self.body)["notify"])
        m.command("skip", self.body)
        m._check = lambda: (manifest(attempt=2), b"new")
        m._do_check(True)
        self.assertTrue(m.status()["notify"])
        with self.assertRaises(RequestError):
            m.command("install", self.body)
        self.runtime.stop.assert_not_called()

    def test_failed_check_preserves_last_good_and_backs_off(self):
        m = self.manager
        m._check = Mock(side_effect=OSError("private details"))
        self.clock += 1
        for i in range(2):
            m._do_check(True)
            self.assertEqual(m.status()["phase"], "check_failed")
            self.assertEqual(m.status()["checked"], 100000)
            self.assertEqual(m.status()["target"], self.target)
            self.assertNotIn("private", m.status()["message"])
            m._schedule.assert_called_with(900 * 2**i)
        m._downloader.download.assert_not_called()

    def test_automatic_preferences_only_local(self):
        m = self.manager
        data = dict(confirm=True, values={"idle_install":True})
        self.assertTrue(all(m.command("settings", data)["settings"].values()))
        self.assertFalse(any(m.command("settings", dict(confirm=True, values={"check":False}))["settings"].values()))
        for action, body in (("settings", data), ("skip", self.body), ("download", self.body),
                             ("install", {**self.body, "url":"custom"})):
            with self.assertRaises(RequestError):
                m.command(action, body, "phone")
        self.assertIsNone(m.status("phone")["settings"])

    def test_two_callers_one_id_cancel_by_owner_and_no_replay(self):
        m = self.manager
        m._spawn = Mock()
        first = m.command("install", self.body, "phone")
        second = m.command("install", self.body)
        self.assertEqual(first["job"], second["job"])
        self.assertEqual(install.read(self.root/"operation.json")["job"], first["job"]["job"])
        m._spawn.assert_called_once()
        body = {"confirm": True, "job": first["job"]["job"]}
        with self.assertRaises(RequestError):
            m.command("cancel", body, "another")
        m.command("cancel", body, "phone")
        m._transfer(*m._spawn.call_args.args[1:])
        self.assertEqual(m.status()["phase"], "cancelled")
        self.runtime.stop.assert_not_called()

    def test_revoke_before_handoff_opens_gate_and_never_exits(self):
        m = self.manager
        m._spawn = Mock()
        m.command("install", self.body, "phone")
        def revoke(*args):
            self.server.remote_access.authorized_updater.return_value = ""
            return Mock()
        with patch.object(install, "prepare", return_value=self.root/"backup"), \
                patch("codex_switcher.updater.busy_reason", return_value=""), \
                patch.object(install, "launch_helper", side_effect=revoke):
            m._transfer(*m._spawn.call_args.args[1:])
        self.assertEqual(m.status()["phase"], "cancelled")
        self.assertTrue((self.root/"backup/abort").exists())
        self.assertFalse((self.root/"backup/go").exists())
        with m.guard.using("login") as allowed:
            self.assertTrue(allowed)
        self.runtime.stop.assert_not_called()

    def test_interrupted_preparation_records_failure(self):
        m = self.manager
        m._spawn = Mock()
        job = m.command("install", self.body)["job"]
        m._restore()
        self.assertEqual(m.status()["phase"], "failed")
        self.assertEqual(m.status()["history"][0]["job"], job["job"])
        self.runtime.stop.assert_not_called()

    def test_restore_between_final_operation_and_history_write(self):
        # The new process can observe operation.json before the helper has
        # published history.json, including when the latter write fails.
        previous = [dict(job=str(i), phase="updated") for i in range(10)]
        install.atomic(self.root / "history.json", {"items": previous})
        job = dict(job="new", target=self.target["id"])
        write = install.atomic
        snapshots = []

        def observe(path, value):
            write(path, value)
            if path.name == "operation.json":
                self.manager._restore()
                snapshots.append(self.manager.status())

        for phase in ("updated", "rolled_back"):
            with self.subTest(phase=phase), patch.object(install, "atomic", side_effect=observe):
                install.record(self.root, job, phase, "done")
                self.manager._restore()
                after = self.manager.status()
                self.assertEqual(snapshots[-1]["history"], after["history"])
                self.assertEqual(after["history"][0], after["job"])
                self.assertEqual(after["history"][0]["phase"], phase)
                self.assertEqual([item["job"] for item in after["history"]],
                                 ["new"] + [str(i) for i in range(9)])

    def test_download_only_is_reusable_without_handoff(self):
        m = self.manager
        m.command("download", self.body)
        m._worker.join(5)
        self.assertEqual(m.status()["phase"], "downloaded")
        self.assertTrue(m.status()["downloaded"])
        self.runtime.stop.assert_not_called()

    def test_activity_gate_and_async_workers(self):
        g = ActivityGate()
        with g.using("正在切号"):
            self.assertEqual(g.block(), "正在切号")
        g.heartbeat("editor", True)
        self.assertTrue(g.block())
        g.heartbeat("editor", False, draft=True)
        self.assertTrue(g.block(automatic=True))
        self.assertFalse(g.block())
        with g.using("second") as accepted:
            self.assertFalse(accepted)
        g.open()
        self.server.login_manager.active_map.return_value = {}
        self.server.login_manager.queue_info.return_value = []
        self.server.login_manager.list.return_value = [{"status":"waiting"}]
        self.assertIn("登录", busy_reason(self.server,self.runtime))
        self.server.login_manager.list.return_value = []
        self.server.goal_resume.running.return_value = True
        self.assertIn("消息", busy_reason(self.server,self.runtime))

    def test_corrupted_backup_is_never_applied(self):
        old, backup = self.root/"old", self.root/"snapshot"
        old.mkdir()
        exe = old/install.EXE
        exe.write_bytes(b"before")
        hashes = install._copy_verified(old, backup)
        exe.write_bytes(b"after")
        (backup/install.EXE).write_bytes(b"corrupt")
        with self.assertRaises(release.UpdateError):
            install._restore_files(backup, old, hashes)
        self.assertEqual(exe.read_bytes(), b"after")
