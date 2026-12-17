"""Read-only model preflight. A catalog is not proof of account entitlement."""
import hashlib
import json
import os
from pathlib import Path
import tempfile
import threading
import time
import sqlite3
from contextlib import closing
from urllib import request as urllib_request

from . import config
from .appserver import AppServerSession
from .auth_state import decode_jwt_payload, read_auth_state, read_auth_state_bytes
from .identity import is_team_plan, profile_ref, same_identity


def access_error(value):
    text = str(value or "").lower()
    return any(marker in text for marker in (
        "model_not_found", "model_not_available", "model_access_denied", "unsupported_model",
        "do not have access to model", "does not have access to model", "don't have access to",
        "not supported with your current plan", "not supported when using codex with a chatgpt",
        "模型无权限", "无权使用", "模型不可用",
    ))


def thread_settings(thread_ids):
    """Read both values from one snapshot. Older Codex schemas only store model."""
    if not thread_ids or not config.state_db_path().exists():
        return {}
    try:
        with closing(sqlite3.connect(config.state_db_path().resolve().as_uri() + "?mode=ro", uri=True, timeout=1)) as db:
            suffix = " FROM threads WHERE id IN (" + ",".join("?" for _ in thread_ids) + ")"
            try:
                rows = db.execute("SELECT id,model,reasoning_effort" + suffix, thread_ids)
            except sqlite3.OperationalError as exc:
                if "no such column: reasoning_effort" not in str(exc):
                    raise
                rows = db.execute("SELECT id,model,NULL" + suffix, thread_ids)
            return {tid: {"model": model, "effort": effort if isinstance(effort, str) else None}
                    for tid, model, effort in rows if isinstance(model, str) and model}
    except sqlite3.Error:
        return {}


def thread_models(thread_ids):
    return {tid: settings["model"] for tid, settings in thread_settings(thread_ids).items()}


def _catalog_environment(folder):
    env = dict(os.environ, CODEX_HOME=folder)
    for key in ("OPENAI_API_KEY", "OPENAI_BASE_URL", "CODEX_API_KEY"):
        env.pop(key, None)
    # The app-server reads proxy variables. A NO_PROXY-only environment can
    # hide the Windows proxy from urllib's usual getproxies() lookup.
    proxies = urllib_request.getproxies_environment()
    if not any(proxies.get(name) for name in ("https", "all")):
        system_proxies = getattr(urllib_request, "getproxies_registry", lambda: {})()
        if system_proxies.get("https"):
            env["HTTPS_PROXY"] = system_proxies["https"]
    return env


def _matches_remote_catalog(root, models):
    # model/list can succeed with bundled models after a failed network fetch.
    # Only the remote fetch writes this cache in a newly created CODEX_HOME.
    try:
        snapshot = json.loads((root / "models_cache.json").read_text(encoding="utf-8"))
        remote = {row["slug"] for row in snapshot["models"]}
        return bool(snapshot["fetched_at"] and remote and remote == models.keys())
    except (OSError, ValueError, TypeError, KeyError):
        return False


def read_catalog(auth_bytes):
    # Never change the live auth file or borrow another account's cached catalog.
    with tempfile.TemporaryDirectory(prefix="switcher-models-") as folder:
        root = Path(folder)
        (root / "auth.json").write_bytes(auth_bytes)
        with AppServerSession(cwd=root, env=_catalog_environment(folder)) as session:
            session.initialize(timeout=12)
            models, cursor = {}, None
            for _ in range(8):
                reply = session.request("model/list", {"includeHidden": True, "limit": 100, "cursor": cursor}, timeout=12)
                if not isinstance(reply, dict) or not isinstance(reply.get("data"), list):
                    raise ValueError("invalid_catalog")
                for row in reply["data"]:
                    if not isinstance(row, dict):
                        continue
                    name = row.get("model") or row.get("id")
                    if isinstance(name, str):
                        models[name] = {"allowed": row.get("allowed") if type(row.get("allowed")) is bool else None}
                cursor = reply.get("nextCursor")
                if not cursor:
                    return models if _matches_remote_catalog(root, models) else None
            raise ValueError("incomplete_catalog")


def permission_signature(raw):
    """Stable across token rotation, separate for every member/workspace/role."""
    state = read_auth_state_bytes(raw)
    if state.get("identity_error"):
        raise ValueError("identity_conflict")
    tokens = (json.loads(raw).get("tokens") or {})
    claims = []
    for key in ("id_token", "access_token"):
        auth = decode_jwt_payload(tokens.get(key)).get("https://api.openai.com/auth") or {}
        claims.append({name: auth.get(name) for name in (
            "role", "roles", "chatgpt_account_role", "chatgpt_plan_type", "permissions",
        ) if name in auth})
    fingerprint = hashlib.sha256(json.dumps({"plan": state.get("plan"), "claims": claims},
                                           sort_keys=True, separators=(",", ":")).encode()).hexdigest()[:20]
    return profile_ref(state) + ":models:" + fingerprint


class ModelAccessGuard:
    def __init__(self, store, auth_path, *, catalog=read_catalog, path=None, clock=time.time):
        self.store, self.auth_path, self.catalog, self.clock = store, Path(auth_path), catalog, clock
        self.path = Path(path or config.data_dir() / "model-access.json")
        self.lock = threading.RLock()
        self.cache = {}
        try:
            self.observations = json.loads(self.path.read_text(encoding="utf-8"))
            if not isinstance(self.observations, dict):
                self.observations = {}
        except (OSError, ValueError):
            self.observations = {}

    def _auth(self, email):
        resolver = getattr(self.store, "resolve_auth_profile", None)
        profile = resolver(email) if callable(resolver) else None
        profile = profile if isinstance(profile, dict) else None
        try:
            raw = self.auth_path.read_bytes()
            state = read_auth_state_bytes(raw)
            matches = same_identity(state, profile) if profile else (
                profile_ref(state) == email or (
                    not str(email).startswith("profile_") and
                    str(state.get("email") or "").casefold() == email.casefold()
                )
            )
            if matches and not state.get("identity_error"):
                return raw
        except (OSError, ValueError, AttributeError):
            pass
        raw = self.store.get_auth_snapshot(email)
        if raw and profile and not same_identity(read_auth_state_bytes(raw), profile):
            raise ValueError("snapshot_identity_mismatch")
        return raw

    def check(self, email, models, *, automatic=False, source_plan=None, probe=True):
        models = sorted(set(value for value in models if isinstance(value, str) and value))
        if not models:
            return {"ok": True, "state": "no_model_requirement"}
        try:
            raw = self._auth(email)
            if not raw:
                raise ValueError("no_auth")
            target_plan = read_auth_state_bytes(raw).get("plan")
            signature = permission_signature(raw)
            with self.lock:
                observed = self.observations.get(signature, {})
                for model in models:
                    evidence = observed.get(model) or {}
                    if self.clock() - float(evidence.get("at") or 0) < 1800 and evidence.get("allowed") is False:
                        return {"ok": False, "state": "model_access_denied", "model": model,
                                "message": "该账号此前被服务端拒绝使用此模型，请更换账号或在 Codex 中选择可用模型"}
                if all((observed.get(model) or {}).get("allowed") is True and
                       self.clock() - float(observed[model].get("at") or 0) < 1800 for model in models):
                    return {"ok": True, "state": "confirmed_by_execution"}
                cached = self.cache.get(signature)
            cache_fresh = cached is not None and self.clock() - cached[0] <= (20 if cached[1] is None else 300)
            if not cache_fresh and probe:
                try:
                    catalog = self.catalog(raw)
                except Exception:
                    catalog = None
                with self.lock:
                    self.cache[signature] = (self.clock(), catalog)
            elif cache_fresh:
                catalog = cached[1]
            else:
                catalog = None
            if catalog is not None:
                for model in models:
                    if model not in catalog:
                        return {"ok": False, "state": "model_not_listed", "model": model,
                                "message": f"该账号的官方模型目录未列出 {model}，已暂缓续跑"}
                    if catalog[model].get("allowed") is False:
                        return {"ok": False, "state": "model_access_denied", "model": model,
                                "message": f"该账号的官方目录明确标记 {model} 不可用，已暂缓续跑"}
            # Catalog presence alone doesn't establish entitlement. Team
            # members and workspaces never inherit it from a matching plan.
            if catalog is not None and all(catalog[model].get("allowed") is True for model in models):
                return {"ok": True, "state": "confirmed_by_catalog"}
            workspace_plan = is_team_plan(target_plan)
            if automatic and (workspace_plan or not source_plan or not target_plan or source_plan.casefold() != target_plan.casefold()):
                return {"ok": False, "state": "model_access_unknown", "models": models,
                        "message": "目标身份的模型权限尚未确认，暂缓自动切号；可手动切换后通过 Switcher 续跑验证一次"}
            return {"ok": True, "state": "catalog_only" if catalog is not None else "model_access_unknown",
                    "message": "模型权限仍以实际执行结果为准"}
        except Exception:
            return {"ok": not automatic, "state": "model_access_unknown", "message": "暂时无法核对模型权限"}

    def observe(self, email, model, allowed):
        if not email or not model:
            return
        try:
            raw = self._auth(email)
            if not raw:
                return
            self.observe_signature(permission_signature(raw), model, allowed)
        except (OSError, ValueError, AttributeError):
            pass

    def observe_signature(self, signature, model, allowed):
        try:
            with self.lock:
                self.observations.setdefault(signature, {})[model] = {"allowed": bool(allowed), "at": self.clock()}
                if len(self.observations) > 100:
                    self.observations.pop(next(iter(self.observations)))
                self.path.parent.mkdir(parents=True, exist_ok=True)
                tmp = self.path.with_suffix(".tmp")
                tmp.write_text(json.dumps(self.observations), encoding="utf-8")
                os.replace(tmp, self.path)
        except (OSError, ValueError, AttributeError):
            pass

    def current_check(self, models, *, automatic=False):
        try:
            raw = self.auth_path.read_bytes()
            state = read_auth_state_bytes(raw)
        except OSError:
            return {"ok": False, "state": "model_access_unknown", "account_signature": None}
        result = self.check(profile_ref(state), models, automatic=automatic, source_plan=state.get("plan"), probe=False)
        try:
            result["account_signature"] = permission_signature(raw)
        except (ValueError, TypeError):
            result["account_signature"] = None
        if not same_identity(state, read_auth_state(self.auth_path)):
            result.update(ok=False, state="account_changed", message="当前工作区已变化，请重新续跑")
        result["profile_id"] = state.get("profile_id")
        return result
