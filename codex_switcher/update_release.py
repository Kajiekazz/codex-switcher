"""Trust boundary for the Windows update channel. No network or private keys here."""
from __future__ import annotations

import base64
import ctypes
import hashlib
import json
import os
from pathlib import Path
import re
import struct
import sys

from . import __version__

REPO = "Kajiekazz/codex-switcher"
SITE = f"https://github.com/{REPO}"
API = f"https://api.github.com/repos/{REPO}"
MANIFEST = "switcher-update.json"
MAX_MANIFEST = 96 * 1024
MAX_PACKAGE = 512 * 1024 * 1024
PREFIX = b"CodexSwitcher signed release v1\x00"
# Public P-256 coordinates, never obtained from release metadata. Introduce
# additional keys in a release signed by the previous key before rotating.
PUBLIC_KEYS = {
    "publisher-1": "xKbn1lnZdk9O1Ps0Lb75z/JYHeeOsgK9v90TeDijtt7flC57j/X9tvh2NIMBLEHjWzwHloihaAmndEXYDePINA==",
}


class UpdateError(Exception):
    """Only fixed user-facing messages may cross the local / remote boundary."""


def _decode(value, size=None):
    if not isinstance(value, str):
        raise ValueError("invalid encoding")
    raw = base64.b64decode(value, validate=True)
    if size is not None and len(raw) != size:
        raise ValueError("wrong length")
    return raw


def _verify_p256(key, signature, message):
    if os.name != "nt":
        # Only used in release CI. Windows uses the system provider on both
        # architectures and never needs an extra Python package or runtime.
        from cryptography.hazmat.primitives import hashes
        from cryptography.hazmat.primitives.asymmetric import ec, utils
        from cryptography.exceptions import InvalidSignature
        public = ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), b"\x04" + key)
        der = utils.encode_dss_signature(int.from_bytes(signature[:32], "big"),
                                         int.from_bytes(signature[32:], "big"))
        try:
            public.verify(der, message, ec.ECDSA(hashes.SHA256()))
            return True
        except InvalidSignature:
            return False
    from ctypes import wintypes as w
    cng = ctypes.WinDLL("bcrypt.dll")
    ptr, buf, count = ctypes.c_void_p, ctypes.c_char_p, w.ULONG
    handle = ctypes.POINTER(ptr)
    cng.BCryptOpenAlgorithmProvider.argtypes = [handle, w.LPCWSTR, w.LPCWSTR, count]
    cng.BCryptImportKeyPair.argtypes = [ptr, ptr, w.LPCWSTR, handle, buf, count, count]
    cng.BCryptVerifySignature.argtypes = [ptr, ptr, buf, count, buf, count, count]
    cng.BCryptDestroyKey.argtypes = [ptr]
    cng.BCryptCloseAlgorithmProvider.argtypes = [ptr, count]
    alg, pub = ptr(), ptr()
    blob = struct.pack("<4sI", b"ECS1", 32) + key
    digest = hashlib.sha256(message).digest()
    try:
        if cng.BCryptOpenAlgorithmProvider(ctypes.byref(alg), "ECDSA_P256", None, 0):
            return False
        if cng.BCryptImportKeyPair(alg, None, "ECCPUBLICBLOB", ctypes.byref(pub), blob, len(blob), 0):
            return False
        return cng.BCryptVerifySignature(pub, None, digest, len(digest), signature, len(signature), 0) == 0
    finally:
        if pub.value:
            cng.BCryptDestroyKey(pub)
        if alg.value:
            cng.BCryptCloseAlgorithmProvider(alg, 0)


def _version(value):
    if not isinstance(value, str) or not re.fullmatch(r"(?:0|[1-9]\d{0,5})(?:\.(?:0|[1-9]\d{0,5})){2}", value, re.ASCII):
        raise ValueError("version")
    return tuple(map(int, value.split(".")))


def order(info):
    version = _version(info["version"])
    for field in ("build", "attempt"):
        if type(info[field]) is not int or not (0 <= info[field] <= 2**31-1):
            raise ValueError(field)
    return (*version, info["build"], info["attempt"])


def identifier(info):
    return f'{info["version"]}+{info["build"]}.{info["attempt"]}'


def installed():
    # Never accept an architecture, download path or update key from the UI.
    if getattr(sys, "frozen", False) and sys.platform == "win32":
        try:
            data = json.loads(Path(__file__).with_name("build-info.json").read_text(encoding="utf8"))
            if (data["version"] == __version__ and data["arch"] in ("x64", "arm64")
                    and order(data)[3] and data["attempt"]
                    and re.fullmatch("[a-f0-9]{40}", data["commit"])):
                return data
        except (KeyError, TypeError, OSError, ValueError):
            pass
    return dict(version=__version__, build=0, attempt=0, commit="", arch="")


def asset_name(version, arch):
    return f"CodexSwitcher-{version}-windows-{arch}-Setup.exe"


def validate(data):
    if not isinstance(data, dict) or data["schema"] != 1 or data["repo"] != REPO:
        raise ValueError("product")
    if not order(data)[3] or not data["attempt"] or not re.fullmatch("[a-f0-9]{40}", data["commit"]):
        raise ValueError("build")
    if _version(data["minimum"]) > _version(data["version"]):
        raise ValueError("minimum")
    if not isinstance(data["notes"], str) or len(data["notes"]) > 10000:
        raise ValueError("notes")
    if not isinstance(data["assets"], dict) or set(data["assets"]) != {"x64", "arm64"}:
        raise ValueError("architectures")
    for arch, asset in data["assets"].items():
        if (asset["name"] != asset_name(data["version"], arch)
                or not re.fullmatch("[a-f0-9]{64}", asset["sha256"])
                or type(asset["size"]) is not int or not 0 < asset["size"] <= MAX_PACKAGE):
            raise ValueError("asset")


def verified_manifest(raw: bytes, *, keys=None):
    try:
        if len(raw) > MAX_MANIFEST:
            raise ValueError("size")
        envelope = json.loads(raw)
        key = _decode((PUBLIC_KEYS if keys is None else keys)[envelope["key_id"]], 64)
        payload = _decode(envelope["payload"])
        sig = _decode(envelope["signature"], 64)
        if not _verify_p256(key, sig, PREFIX + payload):
            raise ValueError("publisher")
        data = json.loads(payload)
        validate(data)
        return data
    except (KeyError, TypeError, AttributeError, ValueError, OSError, RecursionError) as exc:
        raise UpdateError("更新清单不完整或签名无效，已停止更新。") from exc


def select(data, current):
    if order(data) <= order(current):
        return None
    arch = current["arch"]
    return dict(version=data["version"], build=data["build"], attempt=data["attempt"],
                id=identifier(data), commit=data["commit"], arch=arch, notes=data["notes"],
                manual=_version(data["minimum"]) > _version(current["version"]),
                revision=data["version"] == current["version"], **data["assets"][arch])


def verify_package(path, asset):
    try:
        if path.stat().st_size == asset["size"] and not path.is_symlink():
            with path.open("rb") as f:
                if f.read(2) == b"MZ":
                    f.seek(0)
                    if hashlib.file_digest(f, "sha256").hexdigest() == asset["sha256"]:
                        return
    except OSError:
        pass
    raise UpdateError("安装包的大小或 SHA-256 与发布清单不一致，已停止安装。")
