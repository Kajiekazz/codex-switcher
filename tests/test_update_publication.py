"""Dry-run publication using synthetic assets and an in-memory release API."""
import hashlib
import importlib.util
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from codex_switcher import __version__, update_release as release


def packaging_module(name):
    path = Path(__file__).resolve().parents[1] / "packaging" / (name + ".py")
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


signing = packaging_module("sign_update")
publish = packaging_module("publish_release")


class PublicationTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.env = dict(GITHUB_REPOSITORY=release.REPO, GITHUB_SHA="1" * 40, GITHUB_RUN_ID="487",
                        GITHUB_REF="refs/tags/v"+__version__, GITHUB_RUN_NUMBER="135", GITHUB_RUN_ATTEMPT="2")
        for arch in ("x64", "arm64"):
            name = release.asset_name(__version__, arch)
            content = b"MZ" + arch.encode()
            checksum = hashlib.sha256(content).hexdigest()
            (self.root / name).write_bytes(content)
            (self.root / (name+".sha256")).write_text(checksum + "  " + name + "\n")
            info = dict(arch=arch, version=__version__, commit=self.env["GITHUB_SHA"], build=135, attempt=2)
            smoke = dict(installed=info, architecture=arch, clean_exit=True, installer_sha256=checksum,
                         update_install_test=True, rollback_test=True, revision_test=True, cross_version_test=True)
            (self.root / ("smoke-"+arch+".json")).write_text(json.dumps(smoke))
        (self.root / release.MANIFEST).write_bytes(b"dummy signed index")

    def test_sign_only_same_commit_attempt_and_exact_installed_file(self):
        data = signing.assemble(self.root, self.env, "demo")
        self.assertEqual(set(data["assets"]), {"x64", "arm64"})
        arm = self.root / "smoke-arm64.json"
        body = json.loads(arm.read_bytes())
        for change in ({"installed":dict(body["installed"], attempt=1)}, {"installer_sha256":"0"*64},
                       {"clean_exit":False}, {"isolated_install_test":True}, {"rollback_test":False},
                       {"revision_test":False}, {"cross_version_test":False}, {"update_install_test":False}):
            with self.subTest(change=change):
                arm.write_text(json.dumps({**body, **change}))
                with self.assertRaises(ValueError):
                    signing.assemble(self.root, self.env, "demo")

    def test_publish_only_after_four_successful_uploads(self):
        data = signing.assemble(self.root, self.env, "demo")
        rows, promoted, verified = {}, [], set()
        calls = []

        def api(method, path, *, data=None, file=None):
            calls.append((method, path))
            if path.startswith("commits/"):
                return {"sha": self.env["GITHUB_SHA"]}
            if path == "releases/latest":
                return {"tag_name":"v0.7.11"}
            if path.startswith("releases?"):
                return []
            if path == "releases":
                self.assertTrue(data["draft"])
                return {"id": 12, "assets":[]}
            if method == "POST":
                if file.name == release.MANIFEST:
                    self.assertEqual(len(verified), 4)
                key = len(rows)
                rows[key] = dict(id=key, name=file.name+".temp", state="uploaded", size=file.stat().st_size,
                                 digest="sha256:"+hashlib.sha256(file.read_bytes()).hexdigest())
                return rows[key]
            if path == "releases/12":
                if method == "PATCH":
                    self.assertEqual(len(promoted), 5)
                    self.assertEqual(promoted[-1], release.MANIFEST)
                    self.assertFalse(data["draft"])
                    self.assertIn(self.env["GITHUB_SHA"], data["body"])
                    return dict(data, tag_name="v"+__version__, html_url="fixture")
                return {"assets":list(rows.values())}
            key = int(path.rsplit("/",1)[1])
            if method == "PATCH":
                promoted.append(data["name"])
                rows[key]["name"] = data["name"]
            else:
                verified.add(key)
            return rows[key]

        with patch.object(publish, "verified_manifest", return_value=data), patch.object(publish, "api", api):
            publish.publish(self.root, self.env)
            self.assertEqual(calls[-1], ("PATCH","releases/12"))
            with self.assertRaises(ValueError):
                publish.publish(self.root, dict(self.env, GITHUB_REF="refs/heads/main"))

    def test_bad_digest_prevents_index_upload_and_leaves_previous_files(self):
        paths = [self.root / release.asset_name(__version__, "arm64"), self.root / release.MANIFEST]
        calls = []

        def api(method, path, **kw):
            calls.append((method, path))
            return dict(id=24, state="uploaded", size=paths[0].stat().st_size, digest="sha256:wrong")

        with patch.object(publish, "api", api), self.assertRaises(ValueError):
            publish.upload({"id": 10, "assets":[{"name":paths[0].name, "id":11}]}, paths, "demo")
        self.assertEqual([m for m, _ in calls], ["POST","GET","DELETE"])
        self.assertEqual(calls[-1][1], "releases/assets/24")

    def test_failed_promotion_restores_previous_public_names(self):
        names = [release.asset_name(__version__, "arm64"), release.MANIFEST]
        rows = {i:dict(id=i,name=name) for i,name in enumerate(names)}

        def api(method, path, *, file=None, data=None):
            if method == "POST":
                key = len(rows)
                rows[key] = dict(id=key, name="staged", state="uploaded", size=file.stat().st_size,
                                 digest="sha256:"+hashlib.sha256(file.read_bytes()).hexdigest())
                return rows[key]
            key = int(path.rsplit("/",1)[1])
            if method == "DELETE":
                return rows.pop(key)
            if method == "PATCH":
                if key == 3:
                    raise OSError("simulated promotion failure")
                rows[key].update(data)
            return rows[key]

        with patch.object(publish, "api", api), self.assertRaises(OSError):
            publish.upload({"id": 10, "assets":list(rows.values())}, [self.root/n for n in names], "demo")
        self.assertEqual([r["name"] for r in rows.values()], names)
