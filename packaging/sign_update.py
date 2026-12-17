"""Assemble the final signed update index, only after both Windows builds passed."""
import argparse
import base64
import hashlib
import json
import os
from pathlib import Path
import re
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from codex_switcher import __version__
from codex_switcher.update_release import (
    MANIFEST, PREFIX, REPO, asset_name, validate, verified_manifest, verify_package,
)


def release_notes(changelog, version):
    match = re.search(r"^## " + re.escape(version) + r"[ \t].*?\n(.*?)(?=^## |\Z)",
                      changelog, re.MULTILINE | re.DOTALL)
    if not match:
        raise ValueError("Add release notes before signing")
    return match[1].strip()


def assemble(folder, job, notes):
    data = dict(schema=1, repo=REPO, version=__version__, build=int(job["GITHUB_RUN_NUMBER"]),
                attempt=int(job["GITHUB_RUN_ATTEMPT"]), commit=job["GITHUB_SHA"],
                minimum="0.7.12", notes=notes, assets={})
    for arch in ("x64", "arm64"):
        filename = asset_name(__version__, arch)
        path = folder / filename
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        if (folder / (filename + ".sha256")).read_text(encoding="ascii").strip() != digest + "  " + filename:
            raise ValueError("Installer checksum mismatch")
        smoke = json.loads((folder / f"smoke-{arch}.json").read_text(encoding="utf8"))
        for key in ("version", "build", "attempt", "commit"):
            if smoke["installed"][key] != data[key]:
                raise ValueError("Stale artifact from a different build or attempt")
        required = ("clean_exit", "update_install_test", "rollback_test", "revision_test", "cross_version_test")
        if (smoke["installed"]["arch"] != arch or smoke["architecture"] != arch
                or smoke.get("installer_sha256") != digest or smoke.get("isolated_install_test")
                or any(smoke.get(field) is not True for field in required)):
            raise ValueError("Missing end-to-end installer check")
        data["assets"][arch] = dict(name=filename, sha256=digest, size=path.stat().st_size)
        verify_package(path, data["assets"][arch])
    validate(data)
    return data


def sign(data, secret, *, key_id="publisher-1", keys=None):
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec, utils
    private = serialization.load_der_private_key(base64.b64decode(secret, validate=True), None)
    if not isinstance(private, ec.EllipticCurvePrivateKey) or not isinstance(private.curve, ec.SECP256R1):
        raise ValueError("Expected a P-256 signing key")
    raw = json.dumps(data, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()
    der = private.sign(PREFIX + raw, ec.ECDSA(hashes.SHA256()))
    r, s = utils.decode_dss_signature(der)
    sig = r.to_bytes(32, "big") + s.to_bytes(32, "big")
    envelope = json.dumps(dict(key_id=key_id, payload=base64.b64encode(raw).decode(),
                               signature=base64.b64encode(sig).decode())).encode()
    if verified_manifest(envelope, keys=keys) != data:
        raise ValueError("Signing key mismatch")
    return envelope


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("folder", type=Path)
    args = parser.parse_args()
    if os.environ["GITHUB_REPOSITORY"] != REPO:
        raise SystemExit("Unexpected repository")
    tag = f"v{__version__}"
    if os.environ["GITHUB_REF"] not in {f"refs/tags/{tag}", "refs/heads/main"}:
        raise SystemExit("Invalid ref")
    notes = release_notes((ROOT / "CHANGELOG.md").read_text(encoding="utf8"), __version__)
    data = assemble(args.folder, os.environ, notes)
    (args.folder / MANIFEST).write_bytes(sign(data, os.environ.pop("SWITCHER_RELEASE_SIGNING_KEY")))
    (args.folder / "notes.md").write_text(notes, encoding="utf8")
    print("Verified signed update index", tag, "build", data["build"], data["attempt"])
