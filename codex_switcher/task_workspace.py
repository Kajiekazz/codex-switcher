"""Per-chat controls for the managed task panel, independent of dispatch jobs."""
from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import threading
import time
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone

from . import config, dpapi, task_images
from .appserver import AppServerError
from .desktop_ipc import DesktopIpcError, DesktopNotSent
from .goals import held_thread_ids
from .model_access import thread_settings
from .queue_watch import queue_row_present, thread_archived, thread_queue_items
from .resume_execution import rollout_cursor
from .shared_input import SharedInput, Unavailable, Unconfirmed
from .task_progress import ProgressReader, StaleCursor, display_text, pending_questions, reply_text, _answers


def _now():
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def digest(text):
    return hashlib.sha256(text.strip().encode("utf-8")).hexdigest()


def _seal(text):
    return base64.b64encode(dpapi.protect(text.encode("utf-8"))).decode("ascii")


def _unseal(value):
    if not value:
        return ""
    try:
        return dpapi.unprotect(base64.b64decode(value, validate=True)).decode("utf-8")
    except (TypeError, ValueError, OSError) as exc:
        raise TaskError("preference_unreadable", "无法读取此会话保存的文本，请重新设置。") from exc


class TaskError(RuntimeError):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


def _text(value, limit, *, allow_empty=False):
    if (not isinstance(value, str) or (not value.strip() and not allow_empty)
            or len(value) > limit or "\0" in value or re.search(r"[\ud800-\udfff]", value)):
        raise TaskError("invalid_text", f"请输入有效文本，最多 {limit} 个字符。")
    return value.strip()


def _model_options(row):
    def valid(value):
        return isinstance(value, str) and re.fullmatch(r"[a-zA-Z0-9_.-]{1,64}", value)

    efforts = []
    for option in row.get("supportedReasoningEfforts") or []:
        value = option.get("reasoningEffort") if isinstance(option, dict) else option
        if valid(value) and value not in efforts:
            efforts.append(value)
    default = row.get("defaultReasoningEffort")
    return {"efforts": efforts, "default_effort": default if default in efforts else None}


def _revision(goal):
    return digest((goal or {}).get("objective") or "")


class TaskWorkspace:
    def __init__(self, service):
        self.service = service
        self.path = service._history_path.with_name("task-workspace.json")
        self.lock = threading.RLock()
        self.catalog_lock = threading.Lock()
        self.catalog = None
        self.catalog_generation = 0
        self.progress = ProgressReader()
        self.shared_input = SharedInput()
        self.preferences = {}
        self.actions = []
        self.broken = False
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            prefs = data.get("preferences", {})
            self.preferences = {k: v for k, v in prefs.items() if isinstance(v, dict)}
            self.actions = [v for v in data.get("actions", []) if isinstance(v, dict) and v.get("request_id")]
            for action in self.actions:
                if action.get("state") == "sending":
                    action["state"] = "unknown"
        except FileNotFoundError:
            pass
        except (OSError, ValueError, TypeError, AttributeError):
            self.broken = True

    def _save(self):
        if self.broken:
            raise TaskError("workspace_unreadable", "任务配置无法读取，已保留原文件。")
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps({"preferences": self.preferences, "actions": self.actions}),
                           encoding="utf-8")
            os.replace(tmp, self.path)
        except OSError as exc:
            raise TaskError("workspace_save_failed", "无法保存任务配置，请检查本机可用空间。") from exc

    def _update(self, tid, **values):
        with self.lock:
            old = self.preferences.get(tid, {})
            self.preferences[tid] = {k: v for k, v in {**old, **values}.items() if v is not None}
            try:
                self._save()
            except TaskError:
                self.preferences[tid] = old
                raise

    def preference(self, tid):
        with self.lock:
            return dict(self.preferences.get(tid, {}))

    def resume_text(self, tid, default):
        return _unseal(self.preference(tid).get("nudge")) or default

    def _current(self, tid):
        return self.service._execution_provider([tid]).get(tid) or {}

    def _require(self, tid, *, write=False):
        if not isinstance(tid, str) or not tid or len(tid) > 128:
            raise TaskError("thread_required", "请选择一个会话。")
        if tid not in self.service._visible_ids():
            raise TaskError("not_managed", "会话已移出任务，请刷新列表。")
        if write:
            if not self.service.enabled():
                raise TaskError("goal_resume_disabled", "请先在设置中开启会话续跑。")
            if self.broken:
                raise TaskError("workspace_unreadable", "无法读取已保存的任务设置，操作已暂停。")
            if self._current(tid).get("archived") or thread_archived(config.state_db_path(), tid):
                raise TaskError("archived", "会话已归档，请先在 Codex 中恢复。")

    @contextmanager
    def _session(self):
        session = self.service._session_factory()
        try:
            session.initialize(timeout=15)
            yield session
        finally:
            session.close()

    def _resume_queued_ids(self, tid: str) -> set[str]:
        qids: set[str] = set()
        pending_fn = getattr(self.service, "_pending_by_thread", None)
        if callable(pending_fn):
            entry = (pending_fn() or {}).get(tid) or {}
            if entry.get("owned_queue", True) is not False and entry.get("queued_id"):
                qids.add(str(entry["queued_id"]))
        watch = getattr(self.service, "_queue_watch", None)
        if watch is not None and hasattr(watch, "snapshot"):
            for item in (watch.snapshot() or {}).get("entries") or []:
                if (
                    item.get("thread_id") == tid
                    and item.get("pending")
                    and item.get("queued_id")
                ):
                    qids.add(str(item["queued_id"]))
        return qids

    def _live_queue(self, tid: str, actions: list[dict]) -> list[dict]:
        ws_by_qid: dict[str, dict] = {}
        ws_by_cid: dict[str, dict] = {}
        for row in actions:
            if row.get("mode") != "queue" or row.get("state") != "queued":
                continue
            if row.get("queued_id"):
                ws_by_qid.setdefault(str(row["queued_id"]), row)
            if row.get("client_message_id"):
                ws_by_cid.setdefault(str(row["client_message_id"]), row)
        raw_items = thread_queue_items(config.queue_db_path(), tid, limit=25)
        resume_qids = self._resume_queued_ids(tid)
        items: list[dict] = []
        for index, item in enumerate(raw_items):
            qid = str(item.get("queued_id") or "")
            cid = str(item.get("client_message_id") or "")
            matched_ws = ws_by_qid.get(qid) or (ws_by_cid.get(cid) if cid else None)
            if matched_ws is not None:
                source, source_label = "workspace", "我的消息"
                can_withdraw = True
                request_id = matched_ws.get("request_id")
            elif qid in resume_qids:
                source, source_label = "resume", "续跑消息"
                can_withdraw = True
                request_id = None
            else:
                source, source_label = "external", "Codex 桌面端"
                can_withdraw = False
                request_id = None
            value = item.get("text") or ""
            replies = _answers(value)
            safe_full = ("回答问题 · " + " / ".join(a["answer"] for a in replies)
                         if replies else display_text(value[:4000]))
            count = item.get("image_count") or 0
            if count:
                safe_full = f"〔{count} 张图片〕" + safe_full
            one_line = re.sub(r"\s+", " ", safe_full).strip()
            preview = one_line[:160] + ("…" if len(one_line) > 160 else "")
            text = safe_full[:2000]
            items.append(
                {
                    "position": index + 1,
                    "queued_id": qid,
                    "created_at": item.get("created_at"),
                    "source": source,
                    "source_label": source_label,
                    "preview": preview,
                    "text": text,
                    "truncated": len(safe_full) > 2000,
                    "can_withdraw": can_withdraw,
                    "request_id": request_id,
                }
            )
        return items

    def image(self, tid, token, *, large=False):
        self._require(tid)
        try:
            value = self.progress.image(tid, token, large=large)
        except (ValueError, TypeError, OSError, KeyError, RecursionError, SyntaxError, OverflowError) as exc:
            raise TaskError("image_unavailable", "这张图片没有可用的会话副本，请在 Codex 中查看。") from exc
        return {"ok": True, "image": value}

    def detail(self, tid, *, before=None):
        self._require(tid)
        if before is not None:
            try:
                page = self.progress.read(tid, before)
            except StaleCursor as exc:
                raise TaskError("history_changed", "会话记录已变化，请刷新后重新加载。") from exc
            return {"ok": True, "thread_id": tid, **page}
        preference = self.preference(tid)
        current = self._current(tid)
        live = current.get("state") == "running"
        goal = next((g for g in self.service._goals_provider() if g.get("thread_id") == tid), {})
        with self.lock:
            actions = [dict(row) for row in reversed(self.actions) if row.get("thread_id") == tid]
        live_queue = self._live_queue(tid, actions)
        messages = []
        for row in actions:
            state = self._action_state(row)
            if len(messages) >= 8 and state != "queued":
                continue
            turn = row.get("turn_id")
            if row.get("queued_id"):
                receipt = self.service._receipt_tracker.for_queue(row["queued_id"]) or {}
                turn = receipt.get("turn_id") or turn
            # A queue receipt may eventually name a different *destination*
            # turn. Until then, show uncertainty only on the observed turn.
            observed = turn or row.get("observed_turn")
            same_turn = live and bool(observed) and observed == current.get("turn_id")
            idle_send = (row.get("mode") == "queue" and "observed_turn" in row and not observed
                         and not live and row.get("observed_idle") == current.get("turn_id"))
            current_action = (state in {"sending", "unknown", "confirming", "unconfirmed"}
                              and (same_turn or idle_send))
            messages.append({"request_id": row["request_id"], "queued_id": row.get("queued_id"),
                             "at": row.get("at"), "mode": row.get("mode"), "turn_id": turn,
                             "observed_turn": row.get("observed_turn"),
                             "current": current_action, "state": state, "can_cancel": state == "queued"})
        settings = thread_settings([tid]).get(tid, {})
        pending = preference.get("pending_effort") or {}
        page = self.progress.read(tid)
        questions = pending_questions(page, current)
        can_steer = None
        plan = next((b for b in reversed(questions) if b.get("reply_via") == "desktop"), None)
        for block in questions:
            if block.get("reply_via") != "desktop" and current["state"] == "running":
                block["can_queue"] = True
                if can_steer is None:
                    probe = getattr(self.service._desktop_control, "can_steer", None)
                    can_steer = probe is None or probe() is not False
                block["can_steer"] = can_steer
            key = self._answer_key(tid, block)
            sent = next((a for a in actions if a.get("request_id") == key), None)
            if sent and sent.get("state") == "not_sent":
                block["not_sent"] = True
            elif sent and sent.get("state") not in {"cancelled", "changed"}:
                block["submitted"] = self._action_state(sent)
            if block is plan and current.get("waiting_for_input") and not block.get("submitted"):
                token = self.shared_input.preview(tid, block)
                if token:
                    block["answer_token"] = token
        return {"ok": True, "thread_id": tid, **page, "execution": current,
                "pending_questions": questions,
                "model": preference.get("model"), "current_model": settings.get("model"),
                "current_effort": settings.get("effort"), "effort": preference.get("effort"),
                "pending_effort": pending.get("value"), "pending_effort_model": pending.get("model"),
                "objective": display_text(goal.get("objective")), "goal_revision": _revision(goal),
                "goal_status": goal.get("status"), "pending_goal": _unseal(preference.get("pending_goal")),
                "nudge": _unseal(preference.get("nudge")), "actions": messages,
                "queue": live_queue, "queue_total": len(live_queue),
                "owned_queue_count": sum(1 for item in live_queue if item.get("can_withdraw"))}

    def models(self, *, force=False):
        with self.catalog_lock:
            with self.lock:
                generation = self.catalog_generation
                if not force and self.catalog and self.catalog[0] > time.monotonic():
                    return self.catalog[1]
            with self._session() as session:
                cursor, models = None, {}
                for _ in range(6):
                    result = session.request("model/list", {"cursor": cursor, "limit": 100,
                                             "includeHidden": False}, timeout=12)
                    for row in (result or {}).get("data") or []:
                        if not isinstance(row, dict) or row.get("hidden"):
                            continue
                        model = row.get("model") or row.get("id")
                        if isinstance(model, str) and re.fullmatch(r"[\w.:/-]{1,180}", model):
                            models[model] = {"id": model, "label": str(row.get("displayName") or model)[:160],
                                             "default": row.get("isDefault") is True, **_model_options(row)}
                    cursor = (result or {}).get("nextCursor")
                    if not cursor:
                        break
            if not models:
                raise TaskError("models_unavailable", "Codex 暂未返回可选模型，可以稍后刷新。")
            reply = {"ok": True, "models": list(models.values())}
            with self.lock:
                if generation != self.catalog_generation:
                    raise TaskError("model_changed", "账号已变化，请刷新模型列表。")
                self.catalog = (time.monotonic() + 90, reply)
                return reply

    def invalidate_models(self):
        # Account switching must not wait on a model/list subprocess.
        with self.lock:
            self.catalog_generation += 1
            self.catalog = None

    def _change_settings(self, tid, prepare):
        """Write through the owner, or briefly load a confirmed idle, unowned chat."""
        control = self.service._desktop_control
        try:
            current = control.read_model_settings(tid)
        except DesktopIpcError:
            current = None
        if current:
            changes = prepare(current)
            if changes:
                control.update_settings(tid, **changes)
                self._verify_settings(current, changes, control.read_model_settings(tid))
            return current

        # Never open a second writer, activate a goal, or consume queued input.
        observed = self._current(tid)
        def idle(*, loaded=False):
            state = self._current(tid)
            return (state.get("state") in ("ended", "interrupted") and not state.get("archived")
                    and state.get("turn_id") == observed.get("turn_id")
                    and (loaded or tid not in held_thread_ids()))
        if observed.get("state") not in ("ended", "interrupted") or not idle():
            raise TaskError("model_owner_unavailable", "暂时无法连接这个会话，请在 Codex 中打开会话后重试。")
        with self._session() as session:
            queued = session.request("thread/queue/list", {"threadId": tid, "limit": 1}, timeout=10)
            goal = session.request("thread/goal/get", {"threadId": tid}, timeout=10)
            if (not isinstance(queued, dict) or queued.get("data") != [] or not isinstance(goal, dict)
                    or (goal.get("goal") or {}).get("status") == "active" or not idle()):
                raise TaskError("model_owner_unavailable", "会话仍在使用或有排队消息，暂时无法修改设置。")
            response = session.request("thread/resume", {"threadId": tid, "excludeTurns": True}, timeout=15)
            thread = (response or {}).get("thread") or {}
            if not response or not response.get("model") or thread.get("id") != tid or not idle(loaded=True):
                raise TaskError("model_unconfirmed", "会话状态已变化，请刷新后核对。")
            current = {"model": response["model"],
                       "effort": response.get("reasoningEffort") or thread.get("reasoningEffort")}
            changes = prepare(current)
            if changes:
                session.request("thread/settings/update", {"threadId": tid, **changes}, timeout=12)
                result = session.request("thread/read", {"threadId": tid, "includeTurns": False}, timeout=8)
                after = (result or {}).get("thread") or {}
                if after.get("id") != tid:
                    raise TaskError("model_unconfirmed", "无法核对会话设置，请在 Codex 中确认。")
                self._verify_settings(current, changes, {"model": after.get("model"),
                                                         "effort": after.get("reasoningEffort")})
            return current

    @staticmethod
    def _verify_settings(current, changes, after):
        expected = {"model": current["model"], **changes}
        if any(after.get(key) != value for key, value in expected.items()):
            raise TaskError("model_unconfirmed", "Codex 未确认模型或思考程度，请刷新后核对。")

    def _catalog(self):
        return {m["id"]: m for m in self.models()["models"]}

    def set_model(self, tid, model):
        if not isinstance(model, str) or len(model) > 180:
            raise TaskError("invalid_model", "请选择模型或跟随 Codex。")
        old = self.preference(tid)
        target = model or old.get("previous_model")
        if not target:
            return {"ok": True, "model": None}
        catalog = self._catalog()
        if model and model not in catalog:
            raise TaskError("invalid_model", "模型列表已变化，请刷新后重新选择。")
        options = catalog.get(target, {})
        reset = False

        def prepare(current):
            nonlocal reset
            if (not model and current["model"] != old.get("model")) or current["model"] == target:
                return {}  # A later manual selection in Codex takes precedence.
            changes = {"model": target}
            if (current.get("effort") and options.get("efforts")
                    and current["effort"] not in options["efforts"]):
                if not options.get("default_effort"):
                    raise TaskError("invalid_effort", "新模型不支持当前思考程度，请先选择兼容档位。")
                changes["effort"] = options["default_effort"]
                reset = True
            return changes

        try:
            current = self._change_settings(tid, prepare)
        except (DesktopIpcError, AppServerError) as exc:
            raise TaskError("model_unconfirmed", "无法确认会话模型，请在 Codex 中核对后重试。") from exc
        manual = bool(old.get("model") and old["model"] != current["model"])
        original = current["model"] if manual else old.get("previous_model") or current["model"]
        values = {}
        if current["model"] != target or manual:
            values.update(pending_effort=None, previous_effort=None)
            if reset or old.get("effort") != current.get("effort") or manual:
                values["effort"] = None
        self._update(tid, model=model or None, previous_model=original if model else None, **values)
        return {"ok": True, "model": model or None, "effort_reset": reset}

    def set_effort(self, tid, effort, expected_model, *, applying=None):
        if not isinstance(effort, str) or len(effort) > 64:
            raise TaskError("invalid_effort", "请选择思考程度或跟随 Codex。")
        old = self.preference(tid)
        if not effort and not old.get("effort"):
            if old.get("pending_effort"):
                self._update(tid, pending_effort=None)
            return {"ok": True, "effort": None}
        if not isinstance(expected_model, str) or not expected_model:
            raise TaskError("model_changed", "请刷新后确认当前会话的模型。")
        option = self._catalog().get(expected_model, {})
        choices = option.get("efforts", [])
        if effort and effort not in choices:
            raise TaskError("invalid_effort", "该模型不支持此思考程度，请刷新后重新选择。")

        def prepare(current):
            if current["model"] != expected_model:
                raise TaskError("model_changed", "会话模型已变化，请重新选择思考程度。")
            previous = current.get("effort")
            if applying and previous not in (applying.get("original"), effort):
                raise TaskError("effort_changed", "已保留在 Codex 中新选的思考程度。")
            if not effort and previous != old.get("effort"):
                return {}  # Preserve a newer choice made in Codex.
            original = old.get("previous_effort")
            target = effort or (original if original in choices else option.get("default_effort"))
            if not target:
                raise TaskError("invalid_effort", "无法确认默认思考程度，请刷新模型列表后重试。")
            return {"effort": target} if previous != target else {}

        try:
            current = self._change_settings(tid, prepare)
        except TaskError as exc:
            if applying or exc.code != "model_owner_unavailable" or not effort:
                raise
            observed = thread_settings([tid]).get(tid, {})
            if observed.get("model") != expected_model:
                raise TaskError("model_changed", "会话模型已变化，请刷新后重新选择。") from exc
            self._update(tid, pending_effort={"model": expected_model, "value": effort,
                                              "original": observed.get("effort")})
            return {"ok": True, "state": "deferred", "pending_effort": effort}
        except (DesktopIpcError, AppServerError) as exc:
            raise TaskError("model_unconfirmed", "Codex 未确认思考程度，请刷新后核对。") from exc
        previous = (old.get("previous_effort") if old.get("effort") and
                    current.get("effort") == old["effort"] else current.get("effort"))
        self._update(tid, effort=effort or None, pending_effort=None,
                     previous_effort=previous if effort else None)
        return {"ok": True, "effort": effort or None}

    def cancel_pending_effort(self, tid, data):
        pending = self.preference(tid).get("pending_effort")
        if (not pending or pending.get("value") != data.get("cancel_pending_effort") or
                pending.get("model") != data.get("expected_model")):
            raise TaskError("effort_changed", "待应用的思考程度已变化，请刷新后重试。")
        self._update(tid, pending_effort=None)
        return {"ok": True, "state": "cancelled"}

    def apply_pending_effort(self, tid):
        """Try on the next Switcher delivery. Never block recovery on an unavailable owner."""
        if not self.preference(tid).get("pending_effort"):
            return
        with self.service._control_lock:
            pending = self.preference(tid).get("pending_effort")
            if not pending:
                return
            try:
                self.set_effort(tid, pending["value"], pending["model"], applying=pending)
            except TaskError as exc:
                if exc.code in {"effort_changed", "model_changed", "invalid_effort"}:
                    self._update(tid, pending_effort=None)
            except (AppServerError, OSError):
                pass  # No write confirmed. Keep the pending state visible for the user.

    @staticmethod
    def _write_goal(session, tid, goal, text, *, status_override=None):
        # User-edited goals retain their status. A new goal starts paused so
        # saving the editor cannot start a turn by itself.
        status = (goal or {}).get("status") or "paused"
        if status in ("usageLimited", "usage_limited") and status_override in ("active", "paused"):
            status = status_override
        if status not in ("active", "paused"):
            raise TaskError("goal_status_changed", "目标当前无法编辑，请先在 Codex 中确认目标状态。")
        params = {"threadId": tid, "origin": "user", "objective": text, "status": status}
        response = session.request("thread/goal/set", params, timeout=15)
        updated = (response or {}).get("goal") or {}
        if updated.get("objective") != text or updated.get("status") != status:
            raise TaskError("goal_unconfirmed", "Codex 未确认目标变更，请刷新后核对。")
        return updated

    def edit_goal(self, tid, data):
        if data.get("discard") is True:
            self._update(tid, pending_goal=None, goal_revision=None)
            return {"ok": True, "state": "discarded"}
        text = _text(data.get("objective"), 400)
        with self._session() as session:
            goal = (session.request("thread/goal/get", {"threadId": tid}, timeout=12) or {}).get("goal")
            if _revision(goal) != data.get("goal_revision"):
                raise TaskError("goal_changed", "目标已经在别处更新，请刷新后核对。")
            if (goal or {}).get("objective") == text:
                self._update(tid, pending_goal=None, goal_revision=None)
                return {"ok": True, "state": "saved"}
            if goal and goal.get("status") in ("usageLimited", "usage_limited"):
                self._update(tid, pending_goal=_seal(text), goal_revision=_revision(goal))
                return {"ok": True, "state": "deferred"}
            if goal and goal.get("status") not in ("paused", "active"):
                raise TaskError("goal_status_changed", "请先在 Codex 中确认目标状态。")
            if self._current(tid).get("state") == "running" or tid in held_thread_ids():
                self._update(tid, pending_goal=_seal(text), goal_revision=_revision(goal))
                return {"ok": True, "state": "deferred"}
            self._write_goal(session, tid, goal, text)
            self._update(tid, pending_goal=None, goal_revision=None)
            return {"ok": True, "state": "saved"}

    def apply_goal(self, session, tid, goal):
        pref = self.preference(tid)
        if not pref.get("pending_goal"):
            return goal
        text = _unseal(pref["pending_goal"])
        if (goal or {}).get("objective") != text:
            if _revision(goal) != pref.get("goal_revision"):
                raise TaskError("goal_changed", "目标已在 Codex 中变更，未覆盖。请核对待应用的目标。")
            if self._current(tid).get("state") == "running" or tid in held_thread_ids():
                raise TaskError("goal_still_busy", "会话仍被桌面端占用，目标保留到下次续跑。")
            goal = self._write_goal(session, tid, goal, text, status_override="paused")
        self._update(tid, pending_goal=None, goal_revision=None)
        return goal

    def registration_control(self, tid, action, turn_id):
        service = self.service
        if tid in service._managed_ids() or tid not in service._visible_ids():
            raise TaskError("registration_changed", "任务状态已变，请刷新后再操作。")
        if action == "unregister":
            return service.manage({"action": "detach", "thread_ids": [tid]})
        if action not in ("pause", "unpause", "stop"):
            raise TaskError("invalid_action", "无效的任务操作。")
        state = self._current(tid)
        if action == "stop" and (not turn_id or state.get("state") != "running" or state.get("turn_id") != turn_id):
            raise TaskError("turn_changed", "回合已变化，未发送停止请求。")
        with service._lock:
            if action == "unpause":
                if not service._pauses.get(tid, {}).get("registration"):
                    raise TaskError("registration_changed", "暂停状态已变，请刷新后再操作。")
                service._pauses.pop(tid)
            else:
                service._pauses[tid] = {"registration": True, "at": _now(),
                    "turn_id": state.get("turn_id"), "after_turn": state.get("state") == "running"}
            service._save_pauses()
        if action == "stop":
            try:
                result = service._desktop_control.interrupt(tid, turn_id)
                if not result.get("stopped") or result.get("turn_id") != turn_id:
                    raise DesktopIpcError("unconfirmed")
                with service._lock:
                    service._pauses[tid].update(stopped_turn_id=turn_id, after_turn=False)
                    service._save_pauses()
            except DesktopIpcError as exc:
                raise TaskError("stop_unconfirmed", "已暂停自动恢复，未确认本轮停止。请在 Codex 中核对。") from exc
        return {"ok": True, "state": action}

    def pending_inputs(self, tid):
        """Explicit input must take precedence over a generated recovery nudge."""
        with self.lock:
            rows = [dict(row) for row in self.actions
                    if row.get("thread_id") == tid and row.get("state") == "queued"]
        return [row for row in rows if self._action_state(row) == "queued"]

    def _action_state(self, row):
        if row.get("state") != "queued":
            return row.get("state")
        queued_id = row.get("queued_id")
        receipt = self.service._receipt_tracker.for_queue(queued_id) or {}
        if receipt.get("state") and receipt["state"] != "queued":
            return receipt["state"]
        present = queue_row_present(config.queue_db_path(), queued_id)
        return "confirming" if present is False else "queued"

    def _finish(self, row, **updates):
        with self.lock:
            row.update(**updates)
            self._save()

    @staticmethod
    def _answer_key(tid, block):
        return "qa-" + digest(json.dumps([tid, block["turn_id"], [q["id"] for q in block["questions"]]]))

    def answer(self, tid, data):
        turn, message = data.get("turn_id"), data.get("message_id")
        state = self._current(tid)
        if not turn or turn != state.get("turn_id") or state.get("state") != data.get("turn_state"):
            raise TaskError("turn_changed", "回合已变化，回答未发送。请核对最新问题。")
        def locate():
            current = self._current(tid)
            if current.get("turn_id") != turn or current.get("state") != state.get("state"):
                return None
            pending = pending_questions(self.progress.read(tid), current)
            block = next((b for b in pending if b["id"] == message), None)
            if block and block.get("reply_via") == "desktop":
                if block is not next(b for b in reversed(pending) if b.get("reply_via") == "desktop"):
                    return None
                if state.get("waiting_for_input") and not current.get("waiting_for_input"):
                    return None
            return block
        block = locate()
        if not block:
            raise TaskError("question_changed", "问题已回答或已失效，请查看最新对话。")
        plan = block.get("reply_via") == "desktop"
        token = data.get("answer_token")
        if plan and (data.get("mode") != "plan" or not state.get("waiting_for_input")
                     or not isinstance(token, str) or not re.fullmatch(r"[a-f0-9]{64}", token)):
            raise TaskError("desktop_answer_required", "请在 Codex 原会话回答这组计划问题。")
        answers = data.get("answers")
        if not isinstance(answers, dict) or set(answers) != {q["id"] for q in block["questions"]}:
            raise TaskError("question_changed", "请核对每一项问题并填写回答。")
        values = [{"questionItemId": q["id"], "question": q["title"],
                   "answer": _text(answers[q["id"]], 4000)} for q in block["questions"]]
        key = self._answer_key(tid, block)
        if plan:
            return self._plan_answer(tid, key, block, token, [q["answer"] for q in values], locate)
        active = state["state"] == "running"
        # Queueing can start a paid turn. Only an explicit choice or an
        # acknowledged ended turn permits it. Never fall back on IPC errors.
        mode = data.get("mode", "steer" if active else "queue")
        if mode not in ("steer", "queue") or (not active and mode != "queue"):
            raise TaskError("invalid_mode", "请重新选择回答方式。")
        return self.message(tid, {"mode": mode, "turn_id": turn if mode == "steer" else None,
                                  "observed_turn": turn if active else None,
                                  "request_id": key, "text": reply_text(values)}, check_question=lambda: locate() == block)

    def _plan_answer(self, tid, key, block, token, values, locate):
        # Only an RPC response on the owning service can resolve a plan
        # prompt. Neither a steer nor a queued user message is a fallback.
        fingerprint = digest(json.dumps(values))
        duplicate = self._duplicate(tid, key, "plan", fingerprint, question=True)
        if duplicate:
            return duplicate
        row = {"request_id": key, "thread_id": tid, "turn_id": block["turn_id"],
               "state": "sending", "mode": "plan", "at": _now(), "message_digest": fingerprint}
        self._reserve(row)
        try:
            self.shared_input.submit(tid, block, token, values, lambda: locate() == block)
        except Unavailable as exc:
            self._finish(row, state="not_sent")
            raise TaskError("answer_not_sent", "未能核对原题，回答未发出。请刷新或回 Codex 确认。") from exc
        except Unconfirmed as exc:
            self._finish(row, state="unknown")
            raise TaskError("delivery_unknown", "尚未确认原会话收到回答，未自动重发。请先核对对话。") from exc
        self._finish(row, state="accepted")
        return {"ok": True, "state": "accepted"}

    def _duplicate(self, tid, key, mode, fingerprint, *, question):
        with self.lock:
            existing = next((a for a in self.actions if a["request_id"] == key), None)
            if existing and question and existing["state"] in {"changed", "cancelled", "not_sent"}:
                self.actions.remove(existing)
                return None
            if existing:
                if (existing.get("thread_id") != tid or existing.get("mode") != mode
                        or existing.get("message_digest") != fingerprint):
                    raise TaskError("request_conflict", "消息标识已使用，请重新确认内容。")
                if existing["state"] == "changed":
                    raise TaskError("turn_changed", "原回合已变化，请核对后重新发送。")
                if existing["state"] in ("sending", "unknown"):
                    raise TaskError("delivery_unknown", "上次发送尚未确认，已阻止重复提交。请先核对对话。")
                return {"ok": True, "state": existing["state"], "duplicate": True}

    def _reserve(self, row):
        with self.lock:
            # Preserve the ability to withdraw outstanding messages across a restart.
            if len(self.actions) >= 200:
                keep = [a for a in self.actions[:-100] if self._action_state(a) == "queued"]
                self.actions = keep + self.actions[-100:]
                if len(self.actions) >= 200:
                    raise TaskError("queue_full", "待执行消息过多，请先处理队列。")
            self.actions.append(row)
            try:
                self._save()
            except TaskError:
                self.actions.remove(row)
                raise

    def message(self, tid, data, *, check_question=None):
        try:
            images = task_images.inputs(data.get("images", []))
        except Exception as exc:
            raise TaskError("invalid_image", "请选择可读取的静态图片，最多 4 张，合计不超过 4 MB。") from exc
        text = _text(data.get("text", ""), 16000, allow_empty=bool(images))
        fingerprint = digest(text) if not images else digest(json.dumps([text, images], separators=(",", ":")))
        mode, expected = data.get("mode"), data.get("turn_id")
        key = data.get("request_id")
        if not isinstance(key, str) or not re.fullmatch(r"[a-zA-Z0-9_-]{16,80}", key):
            raise TaskError("request_required", "缺少消息标识，请刷新页面。")
        if mode not in ("steer", "queue"):
            raise TaskError("invalid_mode", "请选择插入当前回合或排到下一轮。")

        def same_turn():
            current = self._current(tid)
            return bool(expected and current.get("state") == "running" and current.get("turn_id") == expected
                        and not current.get("archived") and (not check_question or check_question()))

        duplicate = self._duplicate(tid, key, mode, fingerprint, question=bool(check_question))
        if duplicate:
            return duplicate
        if mode == "steer" and not same_turn():
            raise TaskError("turn_changed", "原回合已结束或变化，消息未发送。可以排到下一轮。")
        def queue_snapshot():
            current = self._current(tid)
            observed = current.get("turn_id") if current.get("state") == "running" else None
            if check_question and not check_question():
                raise TaskError("turn_changed", "问题已变化，请查看最新对话。")
            if "observed_turn" in data and (observed != data["observed_turn"]
                                            or (current.get("state") == "running" and not observed)):
                raise TaskError("turn_changed", "回合已变化，未排队。请核对发送方式。")
            return {"observed_turn": observed, "observed_idle": None if observed else current.get("turn_id")}

        row = {"request_id": key, "client_message_id": str(uuid.uuid4()), "thread_id": tid,
               "mode": mode, "state": "sending", "at": _now(), "message_digest": fingerprint,
               "turn_id": expected if mode == "steer" else None}
        if mode == "queue":
            observed = queue_snapshot()
            if not observed["observed_turn"]:
                self.apply_pending_effort(tid)
            row.update(observed)
        self._reserve(row)
        try:
            if mode == "steer":
                accepted = self.service._desktop_control.steer(
                    tid, expected, text, row["client_message_id"], check_turn=same_turn,
                    **({"images": images} if images else {}))
                if not isinstance(accepted, dict) or accepted.get("turn_id") != expected:
                    raise DesktopIpcError("desktop_steer_not_confirmed")
                self._finish(row, state="accepted")
                return {"ok": True, "state": "accepted"}
            with self._session() as session:
                cursor = rollout_cursor(tid)
                if "observed_turn" in data and queue_snapshot() != {
                        key: row[key] for key in ("observed_turn", "observed_idle")}:
                    raise TaskError("turn_changed", "会话已进入其他回合，未排队。请核对发送方式。")
                queued = self.service._queue_resume(session, tid, row["client_message_id"], message=text,
                                                    **({"images": images} if images else {}))
                if (not queued.get("id") or queued.get("clientUserMessageId") not in (None, row["client_message_id"])):
                    raise AppServerError("unconfirmed")
                self._finish(row, state="queued", queued_id=queued["id"])
            self.service._receipt_tracker.track(tid, {**row, "pending": True}, requested_at=row["at"], cursor=cursor)
            if self._current(tid).get("state") != "running":
                wake = self.service._wake_for_watch(tid)
                if self.service._queue_watch:
                    self.service._queue_watch.track(tid, row["queued_id"], wake=wake, observed=True)
            return {"ok": True, "state": "queued"}
        except TaskError as exc:
            if exc.code == "turn_changed":
                self._finish(row, state="changed")
            raise
        except (DesktopIpcError, AppServerError, OSError) as exc:
            if check_question and mode == "steer" and isinstance(exc, DesktopNotSent):
                self._finish(row, state="not_sent")
                raise TaskError("answer_not_sent", "未连接到原会话，回答没有发出。可重试或选择下一轮。") from exc
            # A failure to refresh the tracker after a successful queue/add
            # must not erase the id required to withdraw that message.
            if row.get("queued_id"):
                return {"ok": True, "state": "queued", "tracking_unavailable": True}
            self._finish(row, state="changed" if str(exc) == "turn_changed" else "unknown")
            if str(exc) == "turn_changed":
                raise TaskError("turn_changed", "原回合已变化，消息未发送。请核对后重新选择。") from exc
            raise TaskError("delivery_unknown", "未确认消息送达，未自动重发。请先查看 Codex 对话或队列。") from exc

    def withdraw_task_inputs(self, tid):
        """Deletion includes user messages sent by this Switcher, never external rows."""
        for action in self.pending_inputs(tid):
            self.cancel_message(tid, action["request_id"])

    def cancel_message(self, tid, key):
        with self.lock:
            row = next((r for r in self.actions if r["request_id"] == key and r["thread_id"] == tid), None)
            if not row or self._action_state(row) != "queued" or not row.get("queued_id"):
                raise TaskError("not_queued", "未找到可撤回的排队消息。")
        with self._session() as session:
            deleted = self.service._delete_queued(session, tid, row["queued_id"])
        if not deleted:
            raise TaskError("already_removed", "消息已不在队列，请核对本轮进展。")
        self._finish(row, state="cancelled")
        return {"ok": True, "state": "cancelled"}

    def cancel_resume_message(self, tid: str, queued_id: str) -> dict:
        qid = str(queued_id or "").strip()
        if not qid or qid not in self._resume_queued_ids(tid):
            raise TaskError("not_queued", "未找到可撤回的续跑排队消息。")
        pending_fn = getattr(self.service, "_pending_by_thread", None)
        pending_row = (pending_fn() or {}).get(tid) or {} if callable(pending_fn) else {}
        if str(pending_row.get("queued_id") or "") == qid:
            outcome = self.service.cancel_queued([tid], expected_requests={tid: {"queued_id": qid}})
            first = (outcome.get("results") or [{}])[0]
            if first.get("state") != "cancelled":
                raise TaskError("already_removed", "消息已不在队列，请核对本轮进展。")
            return {"ok": True, "state": "cancelled"}
        with self._session() as session:
            deleted = self.service._delete_queued(session, tid, qid)
        if not deleted:
            raise TaskError("already_removed", "消息已不在队列，请核对本轮进展。")
        update_history = getattr(self.service, "_update_history_result", None)
        if callable(update_history):
            update_history(tid, qid, {
                "cancelled": True, "error": "cancelled", "pending": False, "delivered": False,
            })
        return {"ok": True, "state": "cancelled"}

    def clear_owned_queue(self, tid: str) -> dict:
        with self.lock:
            actions = [dict(row) for row in reversed(self.actions) if row.get("thread_id") == tid]
        owned = [item for item in self._live_queue(tid, actions) if item.get("can_withdraw")]
        if not owned:
            raise TaskError("not_queued", "当前没有可撤回的 Switcher 排队消息。")
        removed = 0
        failed = 0
        for item in owned:
            try:
                if item.get("source") == "workspace" and item.get("request_id"):
                    self.cancel_message(tid, item["request_id"])
                else:
                    self.cancel_resume_message(tid, item["queued_id"])
                removed += 1
            except TaskError:
                failed += 1
        if removed == 0:
            raise TaskError("already_removed", "排队消息已不在队列，请刷新核对。")
        return {"ok": True, "state": "cancelled", "removed": removed, "failed": failed}

    def write(self, action, data):
        if data.get("confirm") is not True:
            raise TaskError("confirmation_required", "请确认本次操作。")
        tid = data.get("thread_id")
        with self.service._control_lock:
            if action == "manage":
                return self.service.manage(data)
            self._require(tid, write=True)
            if action == "registration":
                return self.registration_control(tid, data.get("action"), data.get("turn_id"))
            if action in {"message", "answer"}:
                if ((action == "answer" or data.get("mode") == "queue") and self.service.running()
                        and tid in (self.service._job or {}).get("thread_ids", [])):
                    raise TaskError("job_running", "续跑正在投递，请稍后再追加排队消息。")
                return self.answer(tid, data) if action == "answer" else self.message(tid, data)
            if action == "withdraw":
                if data.get("all_owned") is True:
                    return self.clear_owned_queue(tid)
                if data.get("source") == "resume" and data.get("queued_id"):
                    return self.cancel_resume_message(tid, str(data["queued_id"]))
                return self.cancel_message(tid, data.get("request_id"))
            if action == "nudge":
                value = _text(data.get("text"), 2000, allow_empty=True)
                self._update(tid, nudge=_seal(value) if value else None)
                return {"ok": True}
            if (self.service.running() and tid in (self.service._job or {}).get("thread_ids", [])):
                raise TaskError("job_running", "该会话正在投递，请稍后修改。")
            if action == "model":
                if "cancel_pending_effort" in data:
                    if "model" in data or "effort" in data:
                        raise TaskError("invalid_effort", "撤销待应用设置时不能同时更改模型或思考程度。")
                    return self.cancel_pending_effort(tid, data)
                if "effort" in data:
                    if "model" in data:
                        raise TaskError("invalid_model", "请先切换模型，再选择思考程度。")
                    return self.set_effort(tid, data["effort"], data.get("expected_model"))
                return self.set_model(tid, data.get("model"))
            if action == "goal":
                return self.edit_goal(tid, data)
        raise TaskError("invalid_action", "不支持的任务操作。")
