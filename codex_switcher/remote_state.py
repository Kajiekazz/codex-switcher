"""Private, user-scoped state for an explicitly enabled permanent remote link."""
from __future__ import annotations

import json
import os
import re
import tempfile
from pathlib import Path

from . import dpapi

PUBLIC_URL = re.compile(r"https://[0-9a-f]{32}\.[a-z0-9-]{1,63}\.opentunnel\.xyz/#[A-Za-z0-9_-]{43}")
MAX_DEVICES = 8
_ENTROPY = b"CodexSwitcher/remote-share/v1"


class ShareStorageError(Exception):
    """Do not include private paths, links or platform diagnostics in responses."""


def _validate(state):
    if (not isinstance(state, dict) or state.get("version") != 1
            or not isinstance(state.get("url"), str) or not PUBLIC_URL.fullmatch(state["url"])):
        raise ShareStorageError()
    devices = state.get("devices")
    if not isinstance(devices, dict) or len(devices) > MAX_DEVICES:
        raise ShareStorageError()
    ids = set()
    for key, item in devices.items():
        if (not re.fullmatch("[0-9a-f]{64}", key)
                or not isinstance(item, dict) or set(item) != {"id", "name", "created", "last", "state"}
                or item["state"] != "allowed"
                or not isinstance(item["id"], str) or not re.fullmatch("[0-9a-f]{24}", item["id"])
                or item["id"] in ids or not isinstance(item["name"], str) or len(item["name"]) > 64
                or any(type(item[k]) is not int or item[k] < 0 for k in ("created", "last"))):
            raise ShareStorageError()
        ids.add(item["id"])
    return state


class ShareStore:
    def __init__(self, path: Path):
        self.path = path

    def load(self):
        try:
            with self.path.open("rb") as file:
                blob = file.read(65537)
            if not blob or len(blob) > 65536:
                raise ShareStorageError()
            return _validate(json.loads(dpapi.unprotect(blob, entropy=_ENTROPY)))
        except FileNotFoundError:
            return None
        except (ValueError, OSError, RuntimeError, RecursionError) as exc:
            raise ShareStorageError() from exc

    def save(self, url, devices):
        # Keep only approved verifier hashes and display metadata. No bearer
        # cookies, pending requests, approval codes, listener ports or proofs.
        state = _validate({"version": 1, "url": url, "devices": devices})
        tmp = None
        try:
            blob = dpapi.protect(json.dumps(state).encode("utf-8"), entropy=_ENTROPY)
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(dir=self.path.parent, suffix=".tmp", delete=False) as file:
                tmp = Path(file.name)
                file.write(blob)
                file.flush()
                os.fsync(file.fileno())
            os.replace(tmp, self.path)
        except (ValueError, OSError, RuntimeError) as exc:
            raise ShareStorageError() from exc
        finally:
            if tmp is not None:
                try:
                    tmp.unlink(missing_ok=True)
                except OSError:
                    pass

    def update_denies(self):
        # Sidecar keeps the stable v1 link readable by old builds on rollback.
        # Permanent devices allow signed updates by default unless explicitly revoked.
        path = self.path.with_name("update-denies.dpapi")
        try:
            with path.open("rb") as f:
                blob = f.read(8193)
        except FileNotFoundError:
            return set()
        except OSError:
            return None
        if not blob or len(blob) > 8192:
            return None
        try:
            raw = dpapi.unprotect(blob, entropy=b"CodexSwitcher/update-denies/v1")
            ids = json.loads(raw)
        except (ValueError, RuntimeError, OSError, RecursionError):
            return None
        if (isinstance(ids, list) and len(ids) <= MAX_DEVICES
                and all(isinstance(value, str) and re.fullmatch("[0-9a-f]{24}", value) for value in ids)):
            return set(ids)
        return None

    def save_update_denies(self, ids):
        from .update_install import atomic
        try:
            path = self.path.with_name("update-denies.dpapi")
            if ids:
                atomic(path, dpapi.protect(json.dumps(sorted(ids)).encode(),
                                           entropy=b"CodexSwitcher/update-denies/v1"))
            else:
                path.unlink(missing_ok=True)
        except (OSError, ValueError, RuntimeError) as exc:
            raise ShareStorageError() from exc

    def clear(self):
        try:
            self.path.unlink(missing_ok=True)
            self.save_update_denies(set())
            self.path.with_name("update-grants.dpapi").unlink(missing_ok=True)
        except OSError as exc:
            raise ShareStorageError() from exc
