"""Account switching engine.

Every switch is deliberately boring and reversible:

1. The target auth.json snapshot is decrypted from the DPAPI store.
2. Refresh the outgoing authorization only if its exact profile is still
   in the pool. The encrypted rollback backup is independent of membership.
3. The live auth.json is backed up to an encrypted, timestamped file.
4. The target bytes are written with a same-directory temp file + os.replace.
5. The new file is re-read and verified by SHA-256 + member/workspace identity.
6. On any verification failure the backup is restored automatically.

Manual switching is always available. The engine never
returns tokens or passwords; only display claims and hashes.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import tempfile
import threading
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

from . import config, dpapi
from .auth_state import read_auth_state, read_auth_state_bytes
from .store import AccountStore
from .identity import profile_ref, same_identity


class SwitchError(Exception):
    def __init__(self, code: str, message: str, detail: str | None = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.detail = detail


@dataclass
class SwitchResult:
    previous_email: str | None
    previous_plan: str | None
    previous_sha256: str | None
    target_email: str
    target_plan: str | None
    target_account_id: str | None
    target_expires_at: int | None
    target_expired: bool
    target_sha256: str
    backup_path: str | None
    switched_at: str
    desktop_restart: dict | None = None
    auto_resume: dict | None = None
    resume_context: dict | None = None
    previous_profile_id: str | None = None
    target_profile_id: str | None = None
    previous_workspace_id: str | None = None
    target_workspace_name: str | None = None

    def to_public(self) -> dict:
        return {
            "previous_email": self.previous_email,
            "previous_profile_id": self.previous_profile_id,
            "previous_workspace_id": self.previous_workspace_id,
            "target_profile_id": self.target_profile_id,
            "target_workspace_id": self.target_account_id,
            "target_workspace_name": self.target_workspace_name,
            "previous_plan": self.previous_plan,
            "previous_sha256": self.previous_sha256,
            "target_email": self.target_email,
            "target_plan": self.target_plan,
            "target_account_id": self.target_account_id,
            "target_expires_at": self.target_expires_at,
            "target_expired": self.target_expired,
            "target_sha256": self.target_sha256,
            "backup_path": self.backup_path,
            "switched_at": self.switched_at,
            "desktop_restart": self.desktop_restart,
            "auto_resume": self.auto_resume,
            "warning": (
                "目标快照里的 token 已过期。切换后 Codex 需要先用 refresh token "
                "刷新；如果刷新失败，请切回原账号或重新登录。"
                if self.target_expired
                else None
            ),
        }


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _write_atomic(path: Path, data: bytes) -> None:
    """Write bytes atomically on the same volume (Windows-safe)."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=path.name + ".", suffix=".tmp", dir=str(path.parent)
    )
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except Exception:
        try:
            tmp.unlink()
        except Exception:
            pass
        raise


def backup_dir() -> Path:
    return config.backups_dir()


def create_backup(
    auth_path: Path, target_dir: Path | None = None
) -> tuple[Path | None, str | None]:
    """Encrypt the live auth.json into a timestamped backup file.

    Returns (backup_path, sha256). backup_path is None when auth.json does not
    exist yet (first login); the rollback then removes the newly created file.
    """
    auth_path = Path(auth_path)
    if not auth_path.exists():
        return None, None
    data = auth_path.read_bytes()
    digest = _sha256(data)
    state = read_auth_state_bytes(data)
    target_dir = Path(target_dir or backup_dir())
    target_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
    path = target_dir / f"auth-{stamp}-{digest[:12]}.bak.json"
    envelope = {
        "version": 1,
        "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "sha256": digest,
        "email": state.get("email"),
        "plan": state.get("plan"),
        "account_id": state.get("account_id"),
        "ciphertext": base64.b64encode(dpapi.protect(data)).decode("ascii"),
    }
    path.write_text(
        json.dumps(envelope, ensure_ascii=False, separators=(",", ":")),
        encoding="utf-8",
    )
    return path, digest


def read_backup(path: Path) -> bytes:
    """Decrypt and integrity-check a backup created by create_backup()."""
    payload = json.loads(Path(path).read_text(encoding="utf-8"))
    if payload.get("version") != 1:
        raise SwitchError("backup_invalid", "不支持的备份格式")
    ciphertext = base64.b64decode(payload["ciphertext"])
    data = dpapi.unprotect(ciphertext)
    expected = payload.get("sha256")
    if expected and _sha256(data) != expected:
        raise SwitchError("backup_corrupt", "备份校验失败，内容可能已损坏")
    return data


def restore_backup(backup_path: Path, auth_path: Path) -> dict:
    """Restore a backup into the live auth file, then verify it."""
    data = read_backup(backup_path)
    _write_atomic(auth_path, data)
    state = read_auth_state(auth_path)
    if state.get("file_sha256") != _sha256(data):
        raise SwitchError("restore_verify_failed", "恢复后 auth.json 校验失败")
    return state


class SwitchManager:
    def __init__(
        self,
        store: AccountStore,
        auth_path: Path,
        target_backup_dir: Path | None = None,
        enabled=None,
        desktop_client=None,
        on_switched=None,
        before_switch=None,
    ):
        self.store = store
        self.auth_path = Path(auth_path)
        self.backup_dir = Path(target_backup_dir or config.backups_dir())
        self._enabled = enabled or config.switching_enabled
        self.desktop_client = desktop_client
        self.on_switched = on_switched
        self.before_switch = before_switch
        self._lock = threading.Lock()

    def enabled(self) -> bool:
        return bool(self._enabled())

    def status(self) -> dict:
        enabled = self.enabled()
        return {
            "implemented": config.SWITCHING_IMPLEMENTED,
            "enabled": enabled,
            "block_reason": None if enabled else config.SWITCH_BLOCK_REASON,
            "message": None if enabled else config.SWITCH_BLOCK_MESSAGE,
            "backup_dir": str(self.backup_dir),
        }

    def current(self) -> dict:
        return read_auth_state(self.auth_path)

    @contextmanager
    def exclusive_change(self):
        """Serialize destructive pool changes and manual restarts with switching."""
        if not self._lock.acquire(blocking=False):
            raise SwitchError("switch_in_progress", "正在切号或重启桌面端，请等待完成后再操作。")
        try:
            yield
        finally:
            self._lock.release()

    def list_targets(self) -> list[dict]:
        current = self.current()
        snapshots = [s for s in self.store.list_auth_snapshots() if s.get("in_pool", True)]
        for snapshot in snapshots:
            snapshot["is_current"] = bool(current.get("logged_in") and same_identity(current, snapshot))
        return snapshots

    def _snapshot_current(self) -> dict | None:
        if not self.auth_path.exists():
            return None
        data = self.auth_path.read_bytes()
        state = read_auth_state_bytes(data)
        if not state.get("logged_in") or not state.get("email"):
            return None
        self.store.save_auth_snapshot(
            state["email"],
            data,
            {key: state.get(key) for key in (
                "email", "name", "plan", "account_id", "user_id", "workspace_name", "expires_at",
            )},
            existing_only=True,
        )
        return state

    def _rollback(self, backup_path: Path | None, previous_sha: str | None) -> bool:
        try:
            if backup_path is not None and Path(backup_path).exists():
                restore_backup(Path(backup_path), self.auth_path)
                if previous_sha is None:
                    return True
                restored = read_auth_state(self.auth_path)
                return restored.get("file_sha256") == previous_sha
            # There was no live auth before the switch; remove the new file.
            try:
                self.auth_path.unlink()
            except FileNotFoundError:
                pass
            return True
        except Exception:
            return False

    def switch_to(
        self,
        target_email: str,
        confirm: bool = False,
        restart_desktop: bool | None = None,
    ) -> SwitchResult:
        if not self.enabled():
            raise SwitchError(
                "switching_disabled",
                config.SWITCH_BLOCK_MESSAGE,
                config.SWITCH_BLOCK_REASON,
            )
        if not confirm:
            raise SwitchError(
                "confirmation_required",
                "切换账号会替换 ~/.codex/auth.json，必须显式确认。",
            )
        target_email = (target_email or "").strip()
        if not target_email:
            raise SwitchError("email_required", "email 不能为空")

        with self._lock:
            current = self.current()
            current_email = current.get("email") if current.get("logged_in") else None
            target_ref = target_email
            try:
                resolver = getattr(self.store, "resolve_auth_profile", None)
                profile = resolver(target_ref) if callable(resolver) else None
                profile = profile if isinstance(profile, dict) else None
                if profile is not None and not profile.get("in_pool", True):
                    raise SwitchError("snapshot_not_found", "该账号不在账号池中，请先从垃圾箱恢复或重新添加。")
                target_bytes = self.store.get_auth_snapshot(target_ref)
            except ValueError as exc:
                raise SwitchError(getattr(exc, "code", "workspace_required"), str(exc)) from exc
            if target_bytes is None and current_email and current_email.casefold() == target_ref.casefold():
                raise SwitchError("already_active", f"{current_email} 已经是当前账号，无需切换。")
            target_email = (profile or {}).get("email") or target_ref
            if target_bytes is None:
                raise SwitchError(
                    "snapshot_not_found",
                    f"账号池里没有 {target_email} 的可切换 auth 快照。",
                )
            target_state = read_auth_state_bytes(target_bytes)
            if not target_state.get("logged_in") or target_state.get("identity_error"):
                raise SwitchError(
                    "target_snapshot_invalid",
                    "目标快照不是有效的 auth.json。",
                    target_state.get("error") or target_state.get("reason"),
                )
            snapshot_email = target_state.get("email")
            if not snapshot_email:
                raise SwitchError(
                    "target_snapshot_invalid",
                    "目标快照缺少邮箱信息，不能按账号切换。",
                )
            if snapshot_email.lower() != target_email.lower():
                raise SwitchError(
                    "snapshot_email_mismatch",
                    f"目标快照属于 {snapshot_email}，不是 {target_email}。",
                )

            if profile is not None and not same_identity(profile, target_state):
                raise SwitchError("snapshot_identity_mismatch", "目标快照与所选工作区身份不一致，已中止切换。")
            if profile is None and target_ref.startswith("profile_") and profile_ref(target_state) != target_ref:
                raise SwitchError("snapshot_identity_mismatch", "目标快照与所选工作区身份不一致，已中止切换。")
            if current.get("logged_in") and same_identity(current, target_state):
                raise SwitchError("already_active", f"{target_email} 的此工作区已经是当前身份，无需切换。")

            # Capture turn evidence before a desktop restart loses it.
            resume_context = None
            if self.before_switch is not None:
                try:
                    resume_context = self.before_switch()
                except Exception:
                    resume_context = {"eligible": {}, "error": "snapshot_failed"}

            # Never re-create a removed account or workspace from the outgoing login.
            if current_email:
                try:
                    self._snapshot_current()
                except Exception as exc:
                    raise SwitchError(
                        "current_snapshot_failed",
                        "保存当前账号快照失败，已中止切换，live auth 未改动。",
                        str(exc),
                    ) from exc

            try:
                backup_path, previous_sha = create_backup(
                    self.auth_path, self.backup_dir
                )
            except Exception as exc:
                raise SwitchError(
                    "backup_failed",
                    "创建 auth.json 备份失败，已中止切换，live auth 未改动。",
                    str(exc),
                ) from exc

            try:
                _write_atomic(self.auth_path, target_bytes)
            except Exception as exc:
                rolled_back = self._rollback(backup_path, previous_sha)
                raise SwitchError(
                    "write_failed",
                    "写入 auth.json 失败。"
                    + ("已自动回滚。" if rolled_back else "回滚失败，请用备份手动恢复。"),
                    f"{exc}; backup={backup_path}",
                ) from exc

            verified = read_auth_state(self.auth_path)
            expected_sha = _sha256(target_bytes)
            verified_email = verified.get("email")
            if (
                not verified.get("logged_in")
                or verified.get("file_sha256") != expected_sha
                or not verified_email
                or verified_email.lower() != target_email.lower()
                or not same_identity(verified, target_state)
            ):
                rolled_back = self._rollback(backup_path, previous_sha)
                raise SwitchError(
                    "verify_failed",
                    "切换后校验失败。"
                    + ("已自动回滚。" if rolled_back else "回滚失败，请用备份手动恢复。"),
                    f"backup={backup_path}; expected_sha={expected_sha}; "
                    f"actual_sha={verified.get('file_sha256')}; "
                    f"email={verified_email}",
                )

            if current_email:
                self.store.set_status(current_email, "inactive")
            self.store.set_status(target_email, "active")

            desktop_restart = self._maybe_restart_desktop(restart_desktop)
            if not same_identity(target_state, self.current()):
                # Do not overwrite a concurrent browser/CLI login or resume
                # under a workspace restored by the exiting desktop process.
                raise SwitchError("activation_identity_changed", "桌面端启动期间当前工作区发生变化，已停止自动续跑。")

            result = SwitchResult(
                previous_email=current_email,
                previous_plan=current.get("plan"),
                previous_sha256=previous_sha,
                target_email=target_email,
                target_plan=target_state.get("plan"),
                target_account_id=target_state.get("account_id"),
                target_expires_at=target_state.get("expires_at"),
                target_expired=bool(target_state.get("expired")),
                target_sha256=expected_sha,
                backup_path=str(backup_path) if backup_path else None,
                switched_at=datetime.now(timezone.utc).isoformat(
                    timespec="seconds"
                ),
                desktop_restart=desktop_restart,
                resume_context=resume_context,
                previous_profile_id=current.get("profile_id"),
                target_profile_id=(profile or {}).get("profile_id") or target_state.get("profile_id"),
                previous_workspace_id=current.get("account_id"),
                target_workspace_name=(profile or {}).get("workspace_name") or target_state.get("workspace_name"),
            )
            # Post-switch hook (auto resume of pre-selected goals). It must never
            # turn a successful switch into a failure.
            if self.on_switched is not None:
                try:
                    outcome = self.on_switched(result)
                    if isinstance(outcome, dict):
                        result.auto_resume = dict(outcome)
                except Exception as exc:
                    result.auto_resume = {
                        "ok": False,
                        "error": "auto_resume_callback_failed",
                        "message": str(exc).strip()[:300] or type(exc).__name__,
                    }
            return result

    def _pending_matches(self, current: dict, pending: dict) -> bool:
        if not current.get("logged_in") or current.get("identity_error"):
            return False
        expected = pending.get("target_profile_id")
        # Both old profile aliases and email-only recovery records must resolve
        # to a single canonical identity before waiting for activation.
        ref = str(expected or pending.get("target_email") or "")
        resolver = getattr(self.store, "resolve_auth_profile", None)
        try:
            profile = resolver(ref) if callable(resolver) else None
        except ValueError:
            return False
        if isinstance(profile, dict):
            matches = same_identity(current, profile)
        elif expected:
            matches = profile_ref(current) == expected
        else:
            matches = bool(ref and str(current.get("email") or "").casefold() == ref.casefold())
        if matches and current.get("profile_id"):
            pending["target_profile_id"] = (profile or {}).get("profile_id") if isinstance(profile, dict) else current["profile_id"]
        return matches

    def recover_desktop_restart(self, pending: dict) -> dict:
        """Retry activation for the same switch, never switch or kill again."""
        if not self._lock.acquire(blocking=False):
            return {"ok": False, "skipped": "switch_running"}
        try:
            current = self.current()
            if not self._pending_matches(current, pending):
                return {"ok": False, "skipped": "account_changed"}
            if self.desktop_client is None:
                return {"ok": False, "skipped": "desktop_unavailable"}
            desktop = self.desktop_client.complete_restart(pending.get("previous_pids") or [], wait=False)
            outcome = {"ok": bool(desktop.get("ok")), "desktop_restart": desktop}
            # Browser/CLI login can replace auth without taking this lock while
            # activation waits. Revalidate before dispatching the saved chats.
            current = self.current()
            if not self._pending_matches(current, pending):
                return {"ok": False, "skipped": "account_changed"}
            if desktop.get("ok") and self.on_switched is not None:
                try:
                    outcome["auto_resume"] = self.on_switched(SimpleNamespace(
                        target_email=current.get("email") or pending["target_email"],
                        target_profile_id=current.get("profile_id"), target_account_id=current.get("account_id"),
                        desktop_restart=desktop,
                        resume_context=pending.get("resume_context"), deferred_restart=True,
                    ))
                except Exception as exc:
                    outcome["auto_resume"] = {"ok": False, "error": "auto_resume_callback_failed", "message": str(exc)[:300]}
                if isinstance(outcome.get("auto_resume"), dict) and outcome["auto_resume"].get("skipped") == "job_running":
                    outcome["ok"] = False  # Retry the hook after the new job finishes.
            return outcome
        finally:
            self._lock.release()

    def _maybe_restart_desktop(self, requested: bool | None) -> dict | None:
        """Restart the desktop app after a switch; never raise into the caller."""
        if self.desktop_client is None:
            return None
        if requested is False:
            return {
                "ok": True,
                "skipped": True,
                "reason": "not_requested",
                "message": "本次切换未要求重启桌面端。",
            }
        try:
            return self.desktop_client.restart(force=bool(requested))
        except Exception as exc:  # noqa: BLE001 - switch already succeeded
            return {
                "ok": False,
                "skipped": False,
                "reason": "restart_error",
                "error": str(exc)[:300],
                "message": "auth.json 已切换，但重启桌面端失败，请手动重启 ChatGPT。",
            }
