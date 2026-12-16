"""One row per Switcher-managed chat; transport and execution stay distinct."""
from __future__ import annotations

import sqlite3
from contextlib import closing
from datetime import datetime

from . import config


def _time(value):
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp()
    except (ValueError, TypeError, OverflowError):
        return 0


def thread_labels(ids):
    """Read display metadata for historical chats outside the current list."""
    if not ids:
        return {}
    try:
        with closing(sqlite3.connect(config.state_db_path().resolve().as_uri() + "?mode=ro", uri=True, timeout=1)) as conn:
            conn.row_factory = sqlite3.Row
            columns = {row[1] for row in conn.execute("PRAGMA table_info(threads)")}
            fields = [key for key in ("id", "name", "title", "cwd", "archived") if key in columns]
            if "id" not in fields:
                return {}
            rows = conn.execute("SELECT " + ",".join(fields) + " FROM threads WHERE id IN ("
                                + ",".join("?" for _ in ids) + ")", list(ids)).fetchall()
        return {row["id"]: {**dict(row), "title": dict(row).get("name") or dict(row).get("title") or row["id"][:8]}
                for row in rows}
    except (sqlite3.Error, OSError):
        return {}


def _stop_resolved(pause, goal, current, result, queue_count, dispatching):
    """An IPC failure belongs to one turn. Never infer success from elapsed time."""
    if not pause or not pause.get("error"):
        return False
    turn = pause.get("turn_id")
    if not turn or (current.get("state") == "running" and current.get("turn_id") == turn):
        return False
    if pause.get("reconciled_turn_id") == turn:
        return True
    if dispatching or result.get("pending") or queue_count:
        return False
    # Old pause records used only a single error field. Only recognize failed
    # interrupts, never a failed goal edit, pending deletion or queue operation.
    if not (pause.get("error_stage") == "interrupt" or (
            not pause.get("error_stage") and pause["error"] in {
                "desktop_ipc_unavailable", "desktop_stop_not_confirmed", "desktop_ipc_timeout"})):
        return False
    if not pause.get("goal_paused") or (goal or {}).get("status") not in (None, "paused"):
        return False
    receipt = result.get("execution") or {}
    ended = current.get("state") in {"ended", "interrupted"} and current.get("turn_id") == turn
    confirmed = (receipt.get("turn_id") == turn and receipt.get("state") in {"completed", "failed", "interrupted"}
                 and _time(receipt.get("completed_at")) >= _time(pause.get("at")) > 0)
    return ended or confirmed


def _classify(result, goal, current, pause, dispatching):
    receipt = result.get("execution") or {}
    state = receipt.get("state")
    matched = bool(receipt.get("turn_id"))
    after_start = _time(current.get("at")) >= _time(receipt.get("started_at")) > 0
    # Only goal-triggered successors belong to this continuation. A later
    # manual turn in the same chat is not a Switcher execution receipt.
    successor = (not result.get("continue_once") and matched and after_start and current.get("trigger") in {"goal", "goal_continuation"}
                 and goal and current.get("turn_id") != receipt.get("turn_id"))
    different_turn = bool(current.get("turn_id") and matched and current["turn_id"] != receipt["turn_id"])
    own_running = (state == "running" and not different_turn) or (successor and current.get("state") == "running")
    if pause:
        # A graceful pause lets this exact turn finish. A confirmed interrupt
        # can precede the rollout update, but never covers a later turn.
        if pause.get("stopped_turn_id") and pause["stopped_turn_id"] == current.get("turn_id") and not pause.get("error"):
            return "recent", "paused", "已停止，任务已保留"
        if current.get("state") == "running" and current.get("turn_id"):
            paused_turn = pause.get("stopped_turn_id") or pause.get("turn_id")
            if ((paused_turn and paused_turn != current["turn_id"]) or
                    (not paused_turn and not own_running and not pause.get("needs_manual_stop"))):
                return "recent", "paused", "已暂停，Codex 另有回合在运行"
        if current.get("state") == "running" and pause.get("after_turn"):
            if pause.get("error"):
                return "attention", "pause_failed", "暂停未完成"
            return "running", "finishing", "本轮结束后暂停"
        if current.get("state") == "running":
            return "running", "running", "暂停未完成 · 当前回合仍在运行" if pause.get("error") else "后续续跑已暂停 · 当前回合待停止"
        if dispatching:
            return "waiting", "cancelling", "正在取消投递"
        if result.get("pending") and not result.get("owned_queue"):
            return "attention", "external_queue", "后续恢复已暂停 · 仍有外部排队消息"
        stopped = (current.get("state") in {"ended", "interrupted"} and
                   (_time(current.get("at")) >= _time(pause.get("at"))
                    or bool(pause.get("turn_id") and current.get("turn_id") == pause["turn_id"])))
        if pause.get("after_turn") and not stopped and not pause.get("error"):
            return "attention", "stop_unconfirmed", "已暂停后续续跑，本轮状态待确认"
        uncertain = state in {"confirming", "started", "unconfirmed"} and not result.get("cancelled")
        if (pause.get("needs_manual_stop") or uncertain) and not stopped:
            return "attention", "stop_unconfirmed", "后续续跑已暂停 · 停止待确认"
        if pause.get("error"):
            return "attention", "pause_failed", "暂停未完成"
        return "recent", "paused", "已暂停"
    if result.get("cancelled") or result.get("skipped_by_user"):
        return "recent", "cancelled", "已取消本次续跑"
    if result.get("queue_abandoned") or current.get("archived") or (goal or {}).get("archived"):
        return "attention", "archived", "会话已归档"
    if result.get("queue_expired"):
        return "attention", "unconfirmed", "桌面端未取走消息"
    if dispatching:
        return "waiting", "sending", "等待投递" if not result.get("queued_id") else "正在投递"
    if result.get("pending"):
        return "waiting", "queued", "已排队"
    if own_running:
        return "running", "running", "正在续跑"
    if state in {"running", "started", "unconfirmed", "confirming"} and current.get("state") == "running":
        return "waiting", "running_unattributed", "会话运行中 · 本次续跑待确认"
    if result.get("continue_once") and state == "completed":
        return "recent", "completed", "单次续跑已结束"
    goal_status = (goal or {}).get("status")
    if matched and goal_status in {"paused", "complete", "budget_limited", "blocked", "usage_limited"}:
        if state in {"completed", "interrupted"} or successor:
            if goal_status == "complete":
                return "recent", "completed", "长期目标已完成"
            if goal_status == "paused":
                return "recent", "paused", "长期目标已暂停"
            return "attention", "blocked", "额度受限" if goal_status == "usage_limited" else "长期目标受限"
    later_manual = after_start and current.get("turn_id") != receipt.get("turn_id") and not successor
    if matched and goal_status == "active" and not later_manual and (state == "completed" or successor):
        if current.get("state") == "unknown" and current.get("reason") == "writer_not_confirmed":
            return "attention", "started", "运行状态待确认"
        return "waiting", "waiting_goal", "等待目标继续"
    if state == "completed":
        return "recent", "completed", "本次续跑已结束"
    if state == "interrupted":
        return "recent", "interrupted", "本次续跑已中断"
    if state == "failed":
        if receipt.get("error_code") == "server_overloaded":
            return "attention", "failed", "模型容量已满"
        if receipt.get("error_code") == "model_access_denied":
            return "attention", "failed", "模型无权限，请更换账号或模型"
        return "attention", "failed", "本次续跑失败"
    if state in {"started", "unconfirmed"}:
        return "attention", state, "运行状态待确认" if state == "started" else "未确认启动"
    if state == "confirming":
        return "waiting", "confirming", "启动确认中"
    if not result.get("ok"):
        if current.get("state") == "running":
            return "attention", "running_unattributed", "会话运行中 · 上次投递失败"
        if result.get("error") in {"model_access_denied", "model_not_listed", "model_access_unknown"}:
            return "attention", "failed", result.get("message") or "模型权限待确认"
        return "attention", "failed", "投递失败"
    # No receipt means no claim of successful execution, even for legacy jobs.
    return "attention", "unconfirmed", "未确认启动"


def _management(row, current, registered, members, modes, auto_enabled, capacity, eligible):
    """Decorate a receipt or observed chat without claiming ownership of a desktop turn."""
    tid = row["thread_id"]
    member = members.get(tid, {})
    row["mode"] = modes.get(tid) or registered.get(tid) or ("once" if row["continue_once"] else "continuous")
    row["managed"] = tid in members or tid in registered or row["group"] != "recent" or row["paused"]
    row["auto_enabled"] = tid in registered
    row["origin"] = ("codex" if row.get("registration_only") or (
        current.get("state") == "running" and row["state"] not in {"running", "finishing", "pause_failed"})
                     else "switcher")
    failure = current.get("turn_id") or current.get("at")
    retry = capacity.get(tid) or {}
    # Interpret only the matching retry. A replacement turn can arrive between
    # the execution snapshot and the recovery monitor's next tick.
    if (not row["paused"] and not row.get("archived") and not current.get("archived")
            and current.get("state") in {"interrupted", "ended"}
            and row["group"] not in {"running", "waiting"}
            and row["state"] not in {"archived", "cancelled"}
            and row.get("goal_status") not in {"complete", "budget_limited"}
            and not (row.get("result") or {}).get("pending")):
        if (current.get("capacity_limited") and not current.get("usage_limited") and failure
                and member.get("skip_failure") == failure):
            row.update(group="idle", state="retry_cancelled", label="空闲", can_resume=True,
                       can_retry=False, can_pause=False, error=None)
        elif auto_enabled and tid in registered:
            if (current.get("usage_limited") and row.get("goal_status") != "blocked"
                    and (eligible is None or eligible.get(tid) == "usage_limited")):
                row.update(group="waiting", state="waiting_quota", label="等待额度恢复")
            elif (current.get("capacity_limited") and not current.get("usage_limited")
                  and retry.get("state") == "waiting_retry"
                  and not retry.get("job_id") and failure and retry.get("failure", failure) == failure):
                row.update(group="waiting", state="capacity_retry", label="模型繁忙",
                           retry_at=retry.get("after"), retry_failure=failure)
            if row["group"] == "waiting":
                row.update(can_pause=not row.get("registration_only"), can_retry=False, can_resume=False)


def _present(row, current):
    """Keep execution, transport, and registration separate when choosing controls."""
    state = row.get("state")
    group, label = row.get("group"), row.get("label")
    live = current.get("state") == "running"
    archived = row.get("archived") or current.get("archived") or state == "archived"
    pause = row.get("pause") or {}
    actions = []
    reason = ""
    # Live turns may be unrelated to the job that produced the last receipt.
    # Keep a pause preference while reporting what is actually running.
    paused_turn = pause.get("stopped_turn_id") or pause.get("turn_id")
    if row.get("registration_only"):
        if archived:
            group, label, reason = "attention", "已归档", "请先在 Codex 中取消归档"
        elif live and not (paused_turn and pause.get("stopped_turn_id") == current.get("turn_id")):
            group, label = "running", "运行中"
            reason = "自动恢复已暂停，本轮仍在运行" if row["paused"] else "本轮由 Codex 发起"
            row["can_interrupt"] = bool(current.get("turn_id"))
            if row["can_interrupt"]:
                actions.append("stop_registration")
        elif row["paused"]:
            group, label, reason = "paused", "已暂停", "暂停期间不会自动恢复"
            actions.append("resume")
        elif state in {"waiting_quota", "capacity_retry"}:
            actions.extend(["retry"] if state == "waiting_quota" else ["cancel_retry", "model"])
            reason = "有可用额度时自动重试" if state == "waiting_quota" else "可更换下一轮模型"
        elif state == "retry_cancelled":
            reason = "已取消本次模型重试"
            actions.append("resume")
        elif row.get("queue_count"):
            group, label, reason = "waiting", "等待执行", "已有消息排队，请勿重复发送"
        elif row["goal_status"] in {"blocked", "budget_limited"}:
            group, label = "attention", "目标受阻" if row["goal_status"] == "blocked" else "预算已用尽"
            reason = "请先在 Codex 中处理目标限制"
            actions.append("check")
        else:
            group, label = "idle", "空闲"
            if current.get("usage_limited"):
                reason = "上轮额度耗尽，当前没有自动重试"
            elif current.get("capacity_limited"):
                reason = "上轮模型繁忙，当前没有自动重试"
            if row["goal_status"] == "complete":
                label = "目标已完成"
            actions.append("again" if row["goal_status"] == "complete" else "resume")
        if not archived and row["paused"]:
            actions.append("enable_registration")
    else:
        if state == "paused":
            group, label = "paused", "已暂停"
            if live and pause.get("stopped_turn_id") != current.get("turn_id"):
                reason = "Codex 正在运行另一个回合，已暂停的任务不会接管它"
                row["can_pause"] = False
                group, label = "running", "运行中"
        elif state == "finishing":
            reason = "当前回合会继续，之后不再自动续跑"
        elif state == "pause_failed":
            reason = ("目标已暂停，当前回合尚未确认停止" if pause.get("goal_paused") and live
                      else "暂停操作未确认，请检查记录")
        elif live and not archived:
            group, label = "running", "运行中"
            if state != "running":
                reason = ("本轮结束后将发送排队消息" if row["can_cancel"] else
                          "当前回合正在运行，历史投递见记录")
            if row["paused"]:
                reason = "后续续跑已暂停，当前回合仍在运行"
        elif state == "retry_cancelled":
            reason = "已取消本次模型重试"
        elif state == "waiting_quota":
            reason = "有可用额度时将自动重试"
        elif state == "capacity_retry":
            label, reason = "模型繁忙", "每 10 秒重试，可切换下一轮模型"
        elif state == "failed":
            code = row["error"]
            if code in {"model_access_denied", "model_not_listed", "model_access_unknown"}:
                actions.append("model")
            reason = row["result"].get("message") or label
            label = "续跑失败"
        elif state == "blocked":
            reason = {"budget_limited": "目标预算已用尽，请在 Codex 中调整",
                      "blocked": "目标受阻，请查看对话并处理未完成的步骤",
                      "usage_limited": "额度未恢复，暂时无法继续"}.get(row["goal_status"], label)
        elif state == "archived":
            reason = "请先在 Codex 中取消归档，或将此任务移出列表"
        elif state == "external_queue":
            reason = "桌面端还有排队消息，请在 Codex 中核对"
        elif state == "completed":
            label = "目标已完成" if row["goal_status"] == "complete" else "本轮已结束"
        elif state in {"started", "unconfirmed", "stop_unconfirmed"}:
            reason = "请先查看对话，避免重复发送"
        # A new manual turn must never inherit earlier task controls.
        if live and state not in {"running", "finishing", "pause_failed"}:
            row.update(can_interrupt=False, can_remove=False, can_pause=False, can_resume=False, can_retry=False)
        if live and row["continue_once"] and state == "running" and not pause.get("error"):
            row["can_pause"] = False
        if group == "recent" and row.get("managed") and state in {"completed", "cancelled"}:
            group = "idle"
        if row["can_cancel"]:
            actions.append("cancel")
        if state in {"waiting_quota", "capacity_retry"} and not live:
            actions.extend(["retry"] if state == "waiting_quota" else ["cancel_retry", "model"])
        if row["can_resume"] and not archived:
            ended = row["goal_status"] == "complete" or (state == "completed" and group == "recent")
            actions.append("again" if ended else "resume")
        if row["can_retry"]:
            actions.append("retry")
        if row["can_pause"] and not archived:
            if state == "pause_failed" and pause.get("goal_paused") and row["can_interrupt"]:
                actions.append("stop")
            else:
                actions.append("retry_pause" if pause.get("error") else "pause")
        if row["can_interrupt"] and "stop" not in actions:
            actions.append("stop")
        if group == "attention" or state == "running_unattributed":
            actions.append("check")
        if row["can_remove"] and not archived and (live or row["can_cancel"] or row.get("queue_count")
                or row.get("goal_status") == "active" or group in {"waiting", "attention"}):
            actions.append("remove")
    if "resume" in actions and row["mode"] == "continuous" and group == "idle":
        actions.append("again")
    actions.append("detach")
    row["display"] = {"group": group, "label": label, "reason": reason}
    row["actions"] = actions


def build_queue(*, history, latest, pending, job, goals, items, execution, pauses,
                registered=None, watching=None, capacity=None, auto_enabled=False,
                queue_counts=None, members=None, modes=None, eligible=None):
    # Registration is an opt-in, never a fabricated dispatch or receipt.
    registered = registered or {}
    members, modes, capacity = members or {}, modes or {}, capacity or {}
    watching = watching or {}
    attempts = {}
    for entry in history:  # newest first
        if entry.get("dry_run"):
            continue
        results = {row.get("thread_id"): row for row in entry.get("results", [])}
        for tid in dict.fromkeys(entry.get("thread_ids", []) + list(results)):
            if not tid or tid in watching:
                continue
            result = results.get(tid) or {}
            if result.get("already_running"):
                continue
            attempts.setdefault(tid, []).append({
                **result, "job_id": entry.get("id"), "requested_at": entry.get("started_at"),
                "finished_at": entry.get("finished_at"), "dispatch_state": entry.get("state"),
                "error": result.get("error") or (entry.get("error") if not result else None),
                "continue_once": result.get("continue_once", (entry.get("continuation_modes") or {}).get(
                    tid, "once" if entry.get("continue_once", True) else "continuous") == "once"),
                "started_via": result.get("started_via") or entry.get("started_via"),
            })
    outstanding = set()
    if job and not job.get("dry_run") and job.get("state") == "running":
        finished = {row.get("thread_id") for row in job.get("results", [])}
        outstanding = set(job.get("thread_ids", [])) - finished - set(job.get("skipped", []))
        for tid in outstanding:
            records = attempts.setdefault(tid, [])
            if not records or records[0].get("job_id") != job.get("id"):
                mode = (job.get("continuation_modes") or {}).get(tid)
                records.insert(0, {"requested_at": job.get("started_at"), "job_id": job.get("id"),
                                   "started_via": job.get("started_via"), "dispatch_state": "running",
                                   "continue_once": mode == "once" if mode else job.get("continue_once", True)})
    for tid, pause in pauses.items():
        # A paused task must outlive the bounded request log.
        if pause.get("managed") and not pause.get("removed_job_id") and tid not in watching:
            attempts.setdefault(tid, [])
    labels = thread_labels([tid for tid in dict.fromkeys([*attempts, *registered, *members]) if tid not in items])
    goal_index = {row["thread_id"]: row for row in goals}
    rows = []
    for tid, records in attempts.items():
        pause = pauses.get(tid)
        if pause and pause.get("removed_job_id"):
            continue
        previous = latest.get(tid) or {}
        head = records[0] if records else {"continue_once": pause.get("continue_once", True), "requested_at": pause.get("at")}
        result = {**head, **(previous if previous.get("job_id") == head.get("job_id") else {})}
        if tid in pending:
            # A newer failed request must not conceal an older owned message.
            result.update(pending[tid])
        info, goal = items.get(tid) or labels.get(tid) or {}, goal_index.get(tid)
        current, pause = execution.get(tid) or {}, pauses.get(tid)
        queue_count = int((queue_counts or {}).get(tid, 0))
        resolved = _stop_resolved(pause, goal, current, result, queue_count, tid in outstanding)
        if resolved:
            group, state, label = "recent", "paused", "已暂停"
        else:
            group, state, label = _classify(result, goal, current, pause, tid in outstanding)
        if tid in outstanding and not pause and job.get("initialization_retry_at"):
            group, state, label = "waiting", "reconnecting", "连接 Codex 失败 · 等待重试"
        receipt = result.get("execution") or {}
        startup = str(result.get("started_via") or "").startswith("startup")
        capacity_job = result.get("started_via") == "capacity_recovery"
        automatic = startup or capacity_job or str(result.get("started_via") or "").startswith(("switch", "quota_recovery:"))
        recovered_quota = str(result.get("started_via") or "").startswith("quota_recovery:")
        rows.append({
            "thread_id": tid, "title": info.get("title") or (goal or {}).get("thread_name")
            or (goal or {}).get("thread_title") or tid[:8],
            "cwd": info.get("cwd") or (goal or {}).get("cwd"), "project_name": info.get("project_name"),
            "group": group, "state": state, "label": label,
            "source": "automatic" if automatic else "manual", "continue_once": result.get("continue_once", True),
            "source_label": "模型繁忙重试" if capacity_job else "开机自动恢复" if startup else "额度恢复续跑" if recovered_quota else "切号自动恢复" if automatic else "手动续跑",
            "requested_at": result.get("queued_at") or result.get("requested_at"),
            "started_at": receipt.get("started_at"), "finished_at": receipt.get("completed_at"),
            "activity_at": current.get("at") or receipt.get("completed_at") or receipt.get("started_at")
            or result.get("requested_at"),
            "goal_status": (goal or {}).get("status"), "objective": (goal or {}).get("objective"),
            "paused": bool(pause), "pause": pause, "pause_reconciled": resolved,
            "needs_manual_stop": bool(pause and state in {"running", "stop_unconfirmed"}),
            "can_interrupt": bool(current.get("state") == "running" and current.get("turn_id")
                                  and state in {"running", "finishing", "pause_failed"}),
            "retry_at": None,
            "can_cancel": bool(not pause and ((result.get("owned_queue") and result.get("pending")) or tid in outstanding)),
            "can_pause": bool((not pause and (group in {"waiting", "running"} or (goal or {}).get("status") == "active")) or ((pause or {}).get("error") and not resolved)),
            "can_retry": bool(group == "attention" and not result.get("pending") and current.get("state") != "running"
                              and not current.get("archived") and state == "failed" and not pause),
            "can_resume": bool(group == "recent" and current.get("state") != "running" and not current.get("archived")),
            "can_remove": current.get("state") != "running" or state in {"running", "finishing", "pause_failed"},
            "queue_count": queue_count,
            "error": None if resolved else (pause or {}).get("error") or result.get("error") or receipt.get("error_code"),
            "attempts": records[:10], "result": result,
        })
    for row in rows:
        _management(row, execution.get(row["thread_id"]) or {}, registered, members, modes, auto_enabled, capacity, eligible)
    rows.sort(key=lambda row: _time(row.get("requested_at")), reverse=True)
    counts = {key: sum(row["group"] == key for row in rows) for key in ("waiting", "running", "attention", "recent")}
    # Keep legacy receipt fields for older clients. The display category is
    # exclusive, even when another live turn overlaps a historical request.
    for row in rows:
        _present(row, execution.get(row["thread_id"]) or {})
    active = [row for row in rows if row["display"]["group"] != "recent"]
    recent = [row for row in rows if row["display"]["group"] == "recent"][:20]
    listed = {row["thread_id"] for row in active + recent}
    registrations = []
    for tid in dict.fromkeys([*registered, *members]):
        mode = modes.get(tid) or registered.get(tid) or "once"
        if tid in listed or (pauses.get(tid) or {}).get("removed_job_id"):
            continue
        goal = goal_index.get(tid) or {}
        info = items.get(tid) or labels.get(tid) or {}
        current = execution.get(tid) or {}
        registrations.append({
            "thread_id": tid, "title": info.get("title") or goal.get("thread_name") or goal.get("thread_title") or tid[:8],
            "cwd": info.get("cwd") or goal.get("cwd"), "project_name": info.get("project_name"),
            "goal_status": goal.get("status"), "objective": goal.get("objective"),
            "continue_once": mode == "once", "registration_only": True,
            "group": "idle", "state": "observing", "label": "空闲", "pause": pauses.get(tid),
            "different_turn": bool(mode == "once" and tid in watching and current.get("turn_id")
                                   and current["turn_id"] != watching[tid]),
            "archived": bool(current.get("archived") or info.get("archived") or goal.get("archived")),
            "paused": bool(pauses.get(tid)), "queue_count": int((queue_counts or {}).get(tid, 0)),
            "activity_at": current.get("at"),
        })
    for row in registrations:
        current = execution.get(row["thread_id"]) or {}
        _management(row, current, registered, members, modes, auto_enabled, capacity, eligible)
        _present(row, current)
    display_counts = {key: 0 for key in ("running", "waiting", "attention", "paused", "idle", "recent")}
    for row in active + recent + registrations:
        display_counts[row["display"]["group"]] += 1
    return {"items": active + recent, "registrations": registrations, "counts": counts,
            "display_counts": display_counts, "active": counts["waiting"] + counts["running"], "parallel": True}
