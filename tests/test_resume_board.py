"""Managed queue lifecycle and durable pause intent, with no live app access."""
import json
import os
import sqlite3
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from codex_switcher import settings
from codex_switcher.appserver import AppServerError
from codex_switcher.goal_resume import GoalResumeError, GoalResumeService, auto_resume_ids, set_auto_resume
from codex_switcher.resume_queue import build_queue
from codex_switcher.task_workspace import TaskError, digest
from codex_switcher.shared_input import Unavailable, Unconfirmed
from test_goal_resume import FakeSession, NullDesktop, _FakeClock

STAMP = "2026-11-02T10:00:00Z"
START = "2026-11-02T10:00:01Z"
END = "2026-11-02T10:01:00Z"


class BoardTests(unittest.TestCase):
    def test_failed_desktop_stop_reconciles_only_after_the_same_turn_really_ends(self):
        pause = dict(at=START, after_turn=True, error="desktop_ipc_unavailable",
                     goal_paused=True, turn_id="old")
        result = {"ok": True, "continue_once": False, "execution": {
            "state": "failed", "error_code": "usage_limit_exceeded", "turn_id": "old",
            "started_at": STAMP, "completed_at": END}}
        current = dict(state="ended", turn_id="old", at=END, usage_limited=True)
        row = self.board(result, goal={"status": "paused"}, current=current, pause=pause)["items"][0]
        self.assertEqual(row["state"], "paused")
        self.assertEqual(row["display"]["group"], "paused")
        self.assertTrue(row["can_resume"])
        self.assertFalse(row["can_pause"])
        self.assertIsNone(row["error"])
        self.assertEqual(row["pause"]["error"], "desktop_ipc_unavailable")
        self.assertTrue(row["pause_reconciled"])
        self.assertIn("resume", row["actions"])
        for change in ({"goal_paused": False}, {"error": "queue_cancel_failed"}, {"turn_id": "other"}):
            row = self.board(result, goal={"status": "paused"}, current=current, pause={**pause, **change})["items"][0]
            self.assertFalse(row["can_resume"], change)
        for extra in (dict(pending=True, owned_queue=True), dict(pending=True, owned_queue=False)):
            row = self.board({**result, **extra}, current=current, pause=pause)["items"][0]
            self.assertFalse(row["can_resume"])
        row = self.board(result, goal={"status": "active"}, current=current, pause=pause)["items"][0]
        self.assertFalse(row["can_resume"])

    def test_live_replacement_and_pending_nudge_have_consistent_display_counts(self):
        for old in ("failed", "completed", "running"):
            board = self.board({"ok": True, "execution": {"state": old, "turn_id": "past"}},
                               current={"state": "running", "turn_id": "new", "trigger": "user"})
            row = board["items"][0]
            self.assertEqual(row["display"]["group"], "running")
            self.assertEqual(board["display_counts"]["running"], 1)
            self.assertFalse(row["can_interrupt"])
            self.assertFalse(row["can_remove"])
            self.assertNotIn("resume", row["actions"])
        board = self.board({"ok": True, "pending": True, "owned_queue": True},
                           current={"state": "running", "turn_id": "other"})
        self.assertEqual(board["items"][0]["display"]["group"], "running")
        self.assertEqual(board["items"][0]["group"], "waiting")
        self.assertIn("cancel", board["items"][0]["actions"])

    def test_queued_and_live_do_not_hide_a_pending_pause_or_revive_old_failures(self):
        pause = dict(at=START, after_turn=True, goal_paused=True, turn_id="old")
        for turn, group, label in [("old", "running", "本轮结束后暂停"), ("new", "running", "运行中")]:
            row = self.board({"ok": True}, pause=pause,
                current={"state": "running", "turn_id": turn, "trigger": "user"})["items"][0]
            self.assertEqual((row["display"]["group"], row["display"]["label"]), (group, label))
            self.assertFalse(row["can_resume"])

    def test_startup_recovery_has_its_own_source_label(self):
        row = self.board({"ok": True, "pending": True, "started_via": "startup"})["items"][0]
        self.assertEqual(row["source"], "automatic")
        self.assertEqual(row["source_label"], "开机自动恢复")

    def board(self, result, *, goal=None, current=None, pause=None, other_history=None):
        history = [{"id": "request", "thread_ids": ["chat"], "state": "done", "started_at": STAMP,
                    "continue_once": False, "results": [{"thread_id": "chat", **result}]}]
        history.extend(other_history or [])
        with mock.patch("codex_switcher.resume_queue.thread_labels", return_value={}):
            return build_queue(history=history, latest={"chat": result}, pending={}, job=None,
                               goals=[{"thread_id": "chat", **goal}] if goal else [],
                               items={"chat": {"title": "same title"}}, execution={"chat": current or {}},
                               pauses={"chat": pause} if pause else {})

    def test_later_manual_turn_does_not_expose_stop_or_remove_for_stale_running_receipt(self):
        result = {"ok": True, "execution": {"state": "running", "turn_id": "prior", "started_at": START}}
        current = {"state": "running", "turn_id": "manual", "trigger": "user", "at": END}
        row = self.board(result, current=current)["items"][0]
        self.assertEqual(row["state"], "running_unattributed")
        self.assertFalse(row["can_interrupt"])
        self.assertFalse(row["can_remove"])

    def test_a_later_manual_turn_cannot_be_stopped_from_an_already_paused_task(self):
        current = {"state": "running", "turn_id": "later", "trigger": "user", "at": END}
        result = {"ok": True, "execution": {"state": "completed", "turn_id": "prior", "started_at": START}}
        for pause in ({"at": START, "stopped_turn_id": "prior"}, {"at": START, "after_turn": False}):
            row = self.board(result, current=current, pause=pause)["items"][0]
            self.assertEqual(row["state"], "paused")
            self.assertFalse(row["can_interrupt"])
            self.assertFalse(row["can_remove"])

    def test_registration_is_excluded_from_active_counts_and_history_never_evicts_pauses(self):
        rows = [dict(id=str(i), thread_ids=[str(i)], started_at=STAMP, results=[
            dict(thread_id=str(i), ok=True, continue_once=True, execution={"state": "completed"})]) for i in range(30)]
        board = build_queue(history=rows, latest={}, pending={}, job=None, goals=[],
            items={str(i): {"title": str(i)} for i in range(31)}, execution={},
            pauses={"28": {"managed": True}}, registered={"30": "once", "1": "continuous"})
        self.assertEqual([row["thread_id"] for row in board["registrations"]], ["30"])
        # The enrolled chat stays visible in addition to the bounded recent history.
        self.assertEqual(len(board["items"]), 22)
        self.assertEqual(board["display_counts"]["idle"], 2)
        self.assertEqual(board["active"], 0)
        self.assertEqual(next(r for r in board["items"] if r["thread_id"] == "28")["state"], "paused")

    def test_removal_is_confirming_or_attention_and_never_running(self):
        for receipt, group in (({}, "attention"), ({"state": "confirming"}, "waiting"),
                               ({"state": "unconfirmed"}, "attention")):
            row = self.board({"ok": True, "delivered": True, "execution": receipt})["items"][0]
            self.assertEqual(row["group"], group)
            self.assertNotEqual(row["state"], "running")

    def test_later_goal_turn_stays_in_the_same_managed_row_until_goal_finishes(self):
        result = {"ok": True, "execution": {"state": "completed", "turn_id": "first", "started_at": START, "completed_at": END}}
        current = {"state": "running", "turn_id": "next", "trigger": "goal", "at": END}
        row = self.board(result, goal={"status": "active"}, current=current)["items"][0]
        self.assertEqual(row["state"], "running")
        row = self.board(result, goal={"status": "active"}, current={**current, "state": "ended"})["items"][0]
        self.assertEqual(row["state"], "waiting_goal")
        row = self.board(result, goal={"status": "complete"}, current={**current, "state": "ended"})["items"][0]
        self.assertEqual(row["label"], "长期目标已完成")
        self.assertEqual(row["group"], "recent")

    def test_single_turn_completion_is_not_counted_as_goal_continuation(self):
        result = {"ok": True, "continue_once": True, "execution": {"state": "completed", "turn_id": "first", "started_at": START, "completed_at": END}}
        current = {"state": "running", "turn_id": "other", "trigger": "goal", "at": END}
        row = self.board(result, goal={"status": "paused"}, current=current)["items"][0]
        self.assertEqual(row["group"], "recent")
        self.assertEqual(row["label"], "单次续跑已结束")

    def test_a_new_manual_turn_is_not_relabelled_as_a_goal_continuation(self):
        result = {"ok": True, "execution": {"state": "completed", "turn_id": "first", "started_at": START}}
        current = {"state": "running", "turn_id": "manual", "trigger": "user", "at": END}
        row = self.board(result, goal={"status": "active"}, current=current)["items"][0]
        self.assertEqual(row["state"], "completed")

    def test_an_unmatched_request_does_not_label_a_running_chat_as_failed(self):
        result = {"ok": True, "execution": {"state": "unconfirmed"}}
        current = {"state": "running", "turn_id": "manual", "trigger": "user", "at": END}
        row = self.board(result, goal={"status": "active"}, current=current)["items"][0]
        self.assertEqual(row["group"], "waiting")
        self.assertEqual(row["label"], "会话运行中 · 本次续跑待确认")

    def test_a_queued_request_is_waiting_even_when_an_older_turn_is_running(self):
        row = self.board({"ok": True, "pending": True, "owned_queue": True},
                         current={"state": "running", "turn_id": "old"})["items"][0]
        self.assertEqual(row["state"], "queued")
        self.assertTrue(row["can_cancel"])

    def test_pause_does_not_claim_the_current_turn_was_stopped(self):
        result = {"ok": True, "execution": {"state": "running", "turn_id": "turn", "started_at": START}}
        paused = {"at": START, "needs_manual_stop": True}
        row = self.board(result, current={"state": "running"}, pause=paused)["items"][0]
        self.assertEqual(row["group"], "running")
        self.assertTrue(row["needs_manual_stop"])
        self.assertFalse(row["can_pause"])
        self.assertIn("待停止", row["label"])
        row = self.board(result, current={"state": "unknown"}, pause=paused)["items"][0]
        self.assertEqual(row["state"], "stop_unconfirmed")
        row = self.board(result, current={"state": "interrupted", "at": END}, pause=paused)["items"][0]
        self.assertEqual(row["state"], "paused")
        self.assertFalse(row["needs_manual_stop"])

    def test_history_is_collapsed_by_chat_and_external_chats_are_excluded(self):
        previous = [{"id": "old", "thread_ids": ["chat"], "started_at": STAMP, "results": []},
                    {"id": "preview", "dry_run": True, "thread_ids": ["preview"], "results": []}]
        board = self.board({"ok": True, "pending": True}, other_history=previous)
        self.assertEqual(len(board["items"]), 1)
        self.assertEqual(len(board["items"][0]["attempts"]), 2)
        self.assertTrue(board["parallel"])

    def test_same_title_chats_stay_distinct_and_unknown_old_dispatches_stay_unconfirmed(self):
        with mock.patch("codex_switcher.resume_queue.thread_labels", return_value={}):
            board = build_queue(history=[{"id": "job", "thread_ids": ["one", "two"], "results": []}],
                                latest={}, pending={}, job=None, goals=[], pauses={}, execution={},
                                items={tid: {"title": "same title"} for tid in ("one", "two")})
        self.assertEqual({row["thread_id"] for row in board["items"]}, {"one", "two"})
        self.assertTrue(all(row["state"] == "failed" for row in board["items"]))

    def test_a_new_failed_request_does_not_borrow_an_older_running_receipt(self):
        with mock.patch("codex_switcher.resume_queue.thread_labels", return_value={}):
            board = build_queue(history=[{"id": "new", "thread_ids": ["chat"], "started_at": END, "results": [], "state": "interrupted"}],
                latest={"chat": {"job_id": "old", "ok": True, "execution": {"state": "running", "turn_id": "old"}}},
                pending={}, job=None, goals=[], items={}, execution={}, pauses={})
        self.assertEqual(board["items"][0]["state"], "failed")
        self.assertNotEqual(board["items"][0]["group"], "running")

    def test_failed_initialization_exposes_its_error_even_without_a_thread_result(self):
        with mock.patch("codex_switcher.resume_queue.thread_labels", return_value={}):
            row = build_queue(history=[{"id": "new", "thread_ids": ["chat"], "results": [],
                "state": "failed", "error": "initialize timed out after 30s"}],
                latest={}, pending={}, job=None, goals=[], items={}, execution={}, pauses={})["items"][0]
        self.assertEqual(row["error"], "initialize timed out after 30s")
        self.assertEqual(row["state"], "failed")

    def test_live_chat_and_failed_submission_are_displayed_separately(self):
        row = self.board({"ok": False, "error": "initialize timed out after 30s"},
                         current={"state": "running", "turn_id": "independent-turn"})["items"][0]
        self.assertEqual(row["state"], "running_unattributed")
        self.assertEqual(row["label"], "会话运行中 · 上次投递失败")
        self.assertNotEqual(row["group"], "running")
        self.assertFalse(row["can_retry"])

    def test_current_dispatch_does_not_inherit_a_previous_cancellation_or_mode(self):
        job = {"id": "new", "state": "running", "started_at": END, "thread_ids": ["chat"], "results": [],
               "continue_once": True, "continuation_modes": {"chat": "continuous"}}
        old = dict(job_id="old", thread_id="chat", cancelled=True, error="cancelled", continue_once=True)
        history = [{"id": "old", "started_at": START, "thread_ids": ["chat"], "results": [old]}]
        board = build_queue(history=history, latest={"chat": old}, pending={}, job=job, goals=[],
                            items={"chat": {}}, execution={}, pauses={})
        row = board["items"][0]
        self.assertEqual(row["display"]["group"], "waiting")
        self.assertEqual(row["actions"][0], "cancel")
        self.assertFalse(row["continue_once"])
        self.assertIsNone(row["error"])
        self.assertEqual(row["attempts"][1]["error"], "cancelled")

    def test_finished_one_time_request_keeps_continuous_resume_available(self):
        result = dict(thread_id="chat", ok=True, continue_once=True,
                      execution={"state": "completed", "turn_id": "one"})
        board = build_queue(history=[dict(id="job", thread_ids=["chat"], results=[result])],
                            latest={}, pending={}, job=None, goals=[], items={}, pauses={},
                            execution={"chat": {"state": "ended", "turn_id": "one"}},
                            modes={"chat": "continuous"}, members={"chat": {}})
        row = board["items"][0]
        self.assertEqual(row["display"]["group"], "idle")
        self.assertTrue(row["continue_once"])
        self.assertEqual(row["mode"], "continuous")
        self.assertEqual(row["actions"], ["resume", "again", "detach"])

    def test_multiple_dispatches_look_up_each_chats_own_retry(self):
        ids = ["first", "second", "third"]
        board = build_queue(history=[{"id": "job", "thread_ids": ids, "results": [
            {"thread_id": tid, "started_via": "capacity_recovery", "execution": {"state": "failed", "turn_id": tid}}
            for tid in ids]}], latest={}, pending={}, job=None, goals=[], items={}, pauses={},
            execution={tid: {"state": "ended", "turn_id": tid, "capacity_limited": True} for tid in ids},
            auto_enabled=True, registered=dict.fromkeys(ids, "once"),
            capacity={tid: {"state": "waiting_retry", "after": index, "failure": tid} for index, tid in enumerate(ids)})
        self.assertEqual({r["thread_id"]: r["retry_at"] for r in board["items"]}, dict(zip(ids, range(3))))
        self.assertEqual(board["display_counts"]["waiting"], 3)

    def test_quota_and_capacity_recovery_have_distinct_actions(self):
        for signal, expected, action in (("usage_limited", "waiting_quota", "retry"),
                                         ("capacity_limited", "capacity_retry", "cancel_retry")):
            result = {"thread_id": "chat", "execution": {"state": "failed", "turn_id": "one"}}
            board = build_queue(history=[{"id": "last", "thread_ids": ["chat"], "results": [result]}],
                latest={}, pending={}, job=None, goals=[], items={"chat": {}}, pauses={},
                execution={"chat": {"state": "ended", "turn_id": "one", signal: True}},
                auto_enabled=True, registered={"chat": "once"}, capacity={"chat": {"state": "waiting_retry"}})
            row = board["items"][0]
            self.assertEqual((row["display"]["group"], row["state"]), ("waiting", expected))
            self.assertEqual(row["actions"][0], action)
            self.assertIn("pause", row["actions"])
            self.assertIn("model" if action == "cancel_retry" else "retry", row["actions"])

    def test_connection_retry_is_visible_before_any_queue_result_exists(self):
        job = {"id": "reconnecting", "state": "running", "thread_ids": ["chat"],
               "results": [], "initialization_retry_at": END}
        with mock.patch("codex_switcher.resume_queue.thread_labels", return_value={}):
            row = build_queue(history=[], latest={}, pending={}, job=job, goals=[], items={},
                              execution={}, pauses={})["items"][0]
        self.assertEqual(row["state"], "reconnecting")
        self.assertEqual(row["label"], "连接 Codex 失败 · 等待重试")
        self.assertTrue(row["can_cancel"])

    def test_a_goal_successor_without_a_writer_stays_unconfirmed(self):
        result = {"ok": True, "execution": {"state": "completed", "turn_id": "first", "started_at": START}}
        row = self.board(result, goal={"status": "active"}, current={"state": "unknown", "reason": "writer_not_confirmed",
                         "turn_id": "next", "trigger": "goal", "at": END})["items"][0]
        self.assertEqual(row["group"], "attention")

    def test_pause_does_not_turn_an_unknown_delivery_into_a_stopped_claim(self):
        row = self.board({"ok": True, "delivered": True, "execution": {"state": "confirming"}},
                         current={"state": "unknown"}, pause={"at": START})["items"][0]
        self.assertEqual(row["state"], "stop_unconfirmed")
        self.assertTrue(row["needs_manual_stop"])

    def test_pause_leaves_user_owned_messages_visible_and_not_cancellable(self):
        row = self.board({"ok": True, "pending": True, "owned_queue": False}, pause={"at": START})["items"][0]
        self.assertEqual(row["state"], "external_queue")
        self.assertFalse(row["can_cancel"])


class PauseTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        patch = mock.patch.dict(os.environ, {"CODEX_SWITCHER_DATA": str(self.root),
            "CODEX_SWITCHER_STATE_DB": str(self.root / "state.sqlite"),
            "CODEX_SWITCHER_QUEUE_DB": str(self.root / "queue.sqlite"),
            "CODEX_SWITCHER_AUTO_RESUME_THREADS": "[]", "CODEX_SWITCHER_AUTO_RESUME_AFTER_SWITCH": "1"})
        patch.start()
        self.addCleanup(patch.stop)
        settings.reset_cache()
        self.addCleanup(settings.reset_cache)
        patch = mock.patch("codex_switcher.config.goal_resume_watchdog_enabled", return_value=False)
        patch.start()
        self.addCleanup(patch.stop)
        self.goals, self.states, self.queue, self.calls = {"chat": "active"}, {}, [], []
        self.block, self.release = threading.Event(), threading.Event()
        self.block_add = False

    def service(self, fail_pause=False):
        owner = self
        class Session(FakeSession):
            def request(self, method, params=None, timeout=30):
                owner.calls.append((method, params))
                tid = (params or {}).get("threadId")
                if method == "thread/goal/get":
                    status = owner.goals.get(tid)
                    return {"goal": {"status": status} if status else None}
                if method == "thread/goal/set":
                    if fail_pause and params["status"] == "paused":
                        raise AppServerError("fixture goal pause failed")
                    owner.goals[tid] = params["status"]
                    return {"goal": {"status": params["status"], **({"objective": params["objective"]} if "objective" in params else {})}}
                if method == "thread/queue/add":
                    if owner.block_add:
                        owner.block.set()
                        owner.release.wait(3)
                    row = {"id": params["clientUserMessageId"], "thread": tid}
                    owner.queue.append(row)
                    return {"queuedSubmission": row}
                if method == "thread/queue/list":
                    return {"data": [row for row in owner.queue if row["thread"] == tid]}
                if method == "thread/queue/delete":
                    row = next((row for row in owner.queue if row["id"] == params["queuedSubmissionId"]), None)
                    if row:
                        owner.queue.remove(row)
                    return {"deleted": bool(row)}
                return super().request(method, params, timeout)
        clock = _FakeClock()
        service = GoalResumeService(session_factory=Session,
            goals_provider=lambda: [{"thread_id": tid, "status": status} for tid, status in self.goals.items()],
            execution_provider=lambda ids: {tid: self.states.get(tid, {}) for tid in ids},
            sessions_provider=lambda **_: {"total": 1, "recent": [{"thread_id": "chat", "title": "test"}]},
            history_path=self.root / "history.jsonl", desktop_client=NullDesktop(), sleep=clock.sleep, clock=clock)
        self.addCleanup(service._receipt_tracker.stop)
        return service

    def wait(self, service):
        deadline = time.monotonic() + 4
        while service.running() and time.monotonic() < deadline:
            time.sleep(.01)
        self.assertFalse(service.running())

    def stale_stop(self, service, tid="chat"):
        service._pauses[tid] = dict(managed=True, turn_id="old", at="2026-12-16T05:26:12Z",
                                   goal_paused=True, after_turn=True, error="desktop_ipc_unavailable")
        service._save_pauses()
        service._modes[tid] = "continuous"
        service._save_modes()
        set_auto_resume(tid, True)

    def test_manual_turn_after_old_stop_is_restored_even_if_first_seen_at_quota_limit(self):
        service = self.service()
        self.stale_stop(service)
        self.goals.clear()
        self.states["chat"] = dict(state="ended", turn_id="new", trigger="composer",
            turn_started_at="2026-12-16T12:57:17Z", at="2026-12-16T13:26:35Z", usage_limited=True)
        plan = service.capture_before_switch()
        self.assertEqual(plan["eligible"], {"chat": "usage_limited"})
        self.assertFalse(service.is_paused("chat"))
        self.assertEqual(self.calls, [])
        self.assertEqual(self.queue, [])
        restarted = self.service()
        board = restarted.list()["resume_queue"]
        self.assertTrue(board["switch_preview"]["chat"]["eligible"])
        self.assertEqual(board["control_history"][0]["error"], "desktop_ipc_unavailable")
        self.assertEqual(board["registrations"][0]["state"], "waiting_quota")
        outcome = restarted.on_account_switched(SimpleNamespace(resume_context=plan, desktop_restart={"ok": True}))
        self.wait(restarted)
        self.assertEqual(outcome["thread_ids"], ["chat"])
        self.assertEqual(len(self.queue), 1)
        self.assertEqual(self.goals["chat"], "active")

    def test_new_manual_turn_only_recovers_its_round_when_the_old_goal_is_paused(self):
        service = self.service()
        self.stale_stop(service)
        self.goals["chat"] = "paused"
        self.states["chat"] = dict(state="running", turn_id="new", trigger="plan_implementation",
                                   at="2026-12-16T12:57:17Z")
        listing = service.list()["resume_queue"]
        self.assertTrue(listing["switch_preview"]["chat"]["eligible"])
        self.assertEqual(listing["registrations"][0]["recovery"]["mode"], "once")
        self.assertEqual(self.calls, [])
        plan = service.capture_before_switch()
        self.assertEqual(plan["continuation_modes"], {"chat":"once"})
        self.states["chat"].update(state="interrupted")
        service.on_account_switched(SimpleNamespace(resume_context=plan, desktop_restart={"ok": True}))
        self.wait(service)
        self.assertEqual(self.goals["chat"], "paused")
        self.assertEqual(len(self.queue), 1)
        self.assertEqual(service.continuation_mode("chat"), "continuous")

    def test_later_quota_failure_after_a_successful_recovery_preserves_the_paused_goal(self):
        service = self.service()
        self.stale_stop(service)
        self.goals["chat"] = "paused"
        self.states["chat"] = dict(state="ended", turn_id="manual", trigger="composer", usage_limited=True,
            turn_started_at="2026-12-16T12:57:17Z", at="2026-12-16T13:26:35Z")
        first = service.capture_before_switch()
        self.assertEqual(first["continuation_modes"], {"chat": "once"})
        service.on_account_switched(SimpleNamespace(resume_context=first, desktop_restart={"ok": True}))
        self.wait(service)
        self.assertEqual(len(self.queue), 1)
        self.queue.clear()
        # The previously restored turn finished. A new desktop turn later ran
        # out of quota while the original long-running goal remained paused.
        service._receipt_tracker.stop()
        service._history[-1]["results"][0].update(pending=False, delivered=True,
            execution={"state": "completed", "turn_id": "recovered"})
        service._write_history(service._history)
        self.states["chat"] = dict(state="ended", turn_id="later", trigger="composer", usage_limited=True,
            turn_started_at="2026-12-16T13:42:49Z", at="2026-12-16T14:03:05Z")
        restarted = self.service()
        second = restarted.capture_before_switch()
        self.assertEqual(second["eligible"], {"chat": "usage_limited"})
        self.assertEqual(second["continuation_modes"], {"chat": "once"})
        restarted.on_account_switched(SimpleNamespace(resume_context=second, desktop_restart={"ok": True}))
        self.wait(restarted)
        self.assertEqual(len(self.queue), 1)
        self.assertEqual(self.goals["chat"], "paused")
        self.assertFalse(any(method == "thread/goal/set" for method, _ in self.calls))
        self.assertEqual(restarted.continuation_mode("chat"), "continuous")

    def test_automatic_follow_never_resumes_paused_queue_unknown_or_older_turns(self):
        service = self.service()
        self.stale_stop(service)
        for change in [dict(turn_id="old"), dict(trigger="queue"), dict(trigger="goal"), dict(trigger=None),
                       dict(turn_started_at=None), dict(turn_started_at="2026-12-16T04:00:00Z"), dict(archived=True)]:
            self.states["chat"] = dict(state="ended", turn_id="new", trigger="composer", usage_limited=True,
                                       at="2026-12-16T13:26:35Z", turn_started_at="2026-12-16T12:57:17Z")
            self.states["chat"].update(change)
            self.assertFalse(service.capture_before_switch()["eligible"], change)
            self.assertTrue(service.is_paused("chat"))
        self.states["chat"].update(archived=False)
        service.set_auto_resume_thread("chat", False)
        self.assertFalse(service.capture_before_switch()["eligible"])
        self.assertTrue(service.is_paused("chat"))
        service.manage(dict(action="detach", thread_ids=["chat"]))
        self.assertFalse(service.capture_before_switch()["eligible"])
        self.assertEqual(self.calls, [])

    def test_idle_pause_needs_a_dated_manual_turn_and_both_recovery_switches(self):
        service = self.service()
        self.stale_stop(service)
        self.goals.clear()
        service._pauses["chat"] = dict(managed=True, at="2026-12-16T05:26:12Z")
        service._save_pauses()
        self.states["chat"] = dict(state="ended", turn_id="different", trigger="composer",
                                   at="2026-12-16T13:26:35Z", usage_limited=True)
        self.assertFalse(service.capture_before_switch()["eligible"])
        self.states["chat"]["turn_started_at"] = "2026-12-16T12:57:17Z"
        with mock.patch.dict(os.environ, {"CODEX_SWITCHER_AUTO_RESUME_AFTER_SWITCH": "0"}):
            self.assertFalse(service.auto_resume_status()["enabled"])
            self.assertFalse(service.capture_before_switch()["eligible"])
            self.assertTrue(service.is_paused("chat"))
        self.assertEqual(service.capture_before_switch()["eligible"], {"chat": "usage_limited"})
        self.assertFalse(self.service().is_paused("chat"))
        self.assertEqual((self.queue, self.calls), ([], []))

    def test_normal_completion_after_old_stop_does_not_replay_the_desktop_turn(self):
        service = self.service()
        self.stale_stop(service)
        self.goals.clear()
        self.states["chat"] = dict(state="ended", turn_id="new", trigger="composer",
            turn_started_at="2026-12-16T12:57:17Z", at="2026-12-16T13:26:35Z")
        plan = service.capture_before_switch()
        self.assertFalse(service.is_paused("chat"))
        self.assertFalse(plan["eligible"])
        self.assertEqual(plan["skipped"][0]["reason"], "idle_or_unconfirmed")
        self.assertEqual((self.queue, self.calls), ([], []))

    def test_ambiguous_manual_turn_must_be_explicitly_bound_before_recovery(self):
        service = self.service()
        self.stale_stop(service)
        self.states["chat"] = dict(state="running", turn_id="new", trigger="queue", at="2026-12-16T12:57:17Z")
        board = service.list()["resume_queue"]
        row = board["items"][0]
        self.assertEqual(row["actions"][0], "follow_turn")
        self.assertFalse(row["recovery"]["effective"])
        request = dict(action="follow_turn", confirm=True, turn_id="new", paused_at=row["pause"]["at"],
                       thread_ids=["chat"])
        for change in [dict(turn_id="old"), dict(paused_at="outdated"), dict(thread_ids=["chat","unknown"])]:
            with self.assertRaises(GoalResumeError):
                service.workspace.write("manage", dict(request, **change))
        self.assertTrue(service.is_paused("chat"))
        service.workspace.write("manage", request)
        self.assertFalse(service.is_paused("chat"))
        self.assertEqual(self.service().capture_before_switch()["eligible"], {"chat":"running_before_switch"})
        self.assertFalse(self.calls)
        self.assertFalse(self.queue)

    def test_membership_is_persistent_and_separate_from_mode_recovery_and_desktop(self):
        service = self.service()
        self.states["chat"] = {"state": "running", "turn_id": "desktop"}
        service.workspace.write("manage", dict(action="add", thread_ids=["chat"], confirm=True))
        saved = self.service()
        board = saved.list()["resume_queue"]
        self.assertEqual(board["display_counts"]["running"], 1)
        self.assertFalse(board["switch_preview"])
        row = board["registrations"][0]
        self.assertEqual((row["origin"], row["mode"]), ("codex", "continuous"))
        self.assertNotIn("pause", row["actions"])
        self.assertIn("stop_registration", row["actions"])
        self.assertFalse(saved.workspace.detail("chat")["actions"])
        saved.workspace.write("manage", dict(action="mode", thread_ids=["chat"], mode="once", confirm=True))
        self.assertEqual(self.service().continuation_mode("chat"), "once")
        saved.set_auto_resume_thread("chat", True)
        self.assertEqual(saved.capture_before_switch()["continuation_modes"], {"chat": "once"})
        saved.set_auto_resume_thread("chat", False)
        self.states["chat"]["state"] = "ended"
        idle = self.service().list()["resume_queue"]
        self.assertEqual(idle["display_counts"]["idle"], 1)
        self.assertIn("resume", idle["registrations"][0]["actions"])
        self.assertFalse(idle["switch_preview"])
        self.assertEqual(self.goals, {"chat": "active"})
        self.assertEqual(self.calls, [])

    def test_recovery_preference_and_next_mode_are_distinct_even_for_an_observed_turn(self):
        service = self.service()
        self.states["chat"] = dict(state="running", turn_id="one")
        service.manage(dict(action="add", thread_ids=["chat"]))
        service.manage(dict(action="mode", thread_ids=["chat"], mode="once"))
        self.assertEqual(service.register_running("chat", "one")["mode"], "once")
        self.assertEqual(service.continuation_mode("chat"), "once")
        self.goals["chat"] = "paused"
        self.states["chat"].update(state="ended", usage_limited=True)
        service.manage(dict(action="mode", thread_ids=["chat"], mode="continuous"))
        board = service.list()["resume_queue"]
        self.assertEqual(board["switch_preview"]["chat"]["reason"], "paused")
        self.assertEqual(board["registrations"][0]["display"]["group"], "idle")
        self.assertNotIn("retry", board["registrations"][0]["actions"])
        self.assertIn("chat", service._registered_ids())
        service.set_auto_resume_thread("chat", False)
        self.assertTrue(service._start_recovery(["chat"], dry_run=False, confirm=True, started_via="switch")["noop"])
        self.assertFalse(self.calls)

    def test_membership_validates_the_whole_selection_first(self):
        service = self.service()
        for action, ids in [("add", ["chat", "absent"]), ("add", [" "]), ("mode", ["unknown"]),
                            ("detach", ["unknown"]), ("add", [str(i) for i in range(51)])]:
            with self.assertRaises(GoalResumeError):
                service.workspace.write("manage", dict(action=action, thread_ids=ids, confirm=True))
        with self.assertRaises(TaskError):
            service.workspace.write("manage", dict(action="add", thread_ids=["chat"]))
        self.assertFalse(self.service()._visible_ids())
        self.assertEqual(self.calls, [])

    def test_detach_leaves_goal_queue_and_turn_untouched_and_readding_cannot_claim_history(self):
        service = self.service()
        service.start(["chat"], dry_run=False, confirm=True)
        self.wait(service)
        self.assertTrue(self.queue)
        service._desktop_control = mock.Mock()
        self.states["chat"] = {"state": "running", "turn_id": "manual", "trigger": "user"}
        before = list(self.calls), list(self.queue), dict(self.goals)
        service.workspace.write("manage", dict(action="detach", thread_ids=["chat"], confirm=True))
        self.assertEqual((self.calls, self.queue, self.goals), before)
        service._desktop_control.interrupt.assert_not_called()
        restarted = self.service()
        self.assertNotIn("chat", restarted._registered_ids())
        self.assertFalse(restarted._visible_ids())
        with self.assertRaises(GoalResumeError):
            restarted.pause(["chat"], expected_turns={"chat": "manual"})
        self.assertFalse(restarted.list()["resume_queue"]["items"])
        with self.assertRaises(TaskError):
            restarted.workspace.detail("chat")
        self.assertTrue(restarted.start(["chat"], dry_run=False, confirm=True, started_via="switch")["noop"])
        restarted.workspace.write("manage", dict(action="add", thread_ids=["chat"], confirm=True))
        again = self.service()
        self.assertFalse(again._managed_ids())
        self.assertFalse(again._registered_ids())
        self.assertFalse(again.list()["resume_queue"]["items"])
        self.assertEqual(again.list()["resume_queue"]["registrations"][0]["origin"], "codex")
        self.assertEqual((self.calls, self.queue, self.goals), before)

    def test_mixed_continuation_and_one_time_override_preserve_preferences(self):
        service = self.service()
        service._sessions_provider = lambda: {"recent": [{"thread_id": tid} for tid in ("chat", "other")]}
        service.manage(dict(action="add", thread_ids=["chat", "other"]))
        self.assertEqual(service.continuation_mode("other"), "once")
        job = service.start(["chat", "other"], dry_run=False, confirm=True, preserve_preferences=True,
                            continuation_modes={"chat": "continuous", "other": "once"})
        self.wait(service)
        self.assertEqual(service.status()["job"]["id"], job["id"])
        self.assertEqual(service.status()["job"]["continuation_modes"], {"chat": "continuous", "other": "once"})
        self.assertFalse(service._registered_ids())
        self.assertEqual(len(self.queue), 2)
        service.cancel_queued(["chat"])
        service.start(["chat"], dry_run=False, confirm=True, continue_once=True, preserve_preferences=True)
        self.wait(service)
        self.assertEqual(self.service().continuation_mode("chat"), "continuous")
        current = next(r for r in service.list()["resume_queue"]["items"] if r["thread_id"] == "chat")
        self.assertEqual(current["mode"], "continuous")
        self.assertTrue(current["continue_once"])
        self.assertFalse(current["recovery"]["enabled"])

    def test_cancel_retry_is_specific_to_one_failure_and_persists(self):
        service = self.enrolled()
        state = self.states["ordinary"]
        state.update(state="ended", capacity_limited=True)
        entry = {"state": "waiting_retry", "after": 1234567890, "failure": "original"}
        service.capacity_recovery.status = lambda: {"entries": {"ordinary": entry}}
        row = service.list()["resume_queue"]["registrations"][0]
        self.assertEqual((row["state"], row["retry_at"]), ("capacity_retry", 1234567890))
        params = dict(action="cancel_retry", thread_ids=["ordinary"], failure="original", confirm=True)
        with self.assertRaises(GoalResumeError):
            service.workspace.write("manage", dict(params, failure="stale"))
        service.workspace.write("manage", params)
        self.assertEqual(service.list()["resume_queue"]["registrations"][0]["state"], "retry_cancelled")
        restarted = self.service()
        self.assertNotIn("ordinary", restarted.capacity_recovery_snapshot()["targets"])
        self.assertIn("ordinary", restarted._registered_ids())
        self.assertFalse(restarted.is_paused("ordinary"))
        self.assertEqual(self.calls, [])
        state.update(turn_id="replacement", at="2099-01-01T00:00:00Z")
        self.assertIn("ordinary", restarted.capacity_recovery_snapshot()["targets"])

    def test_registration_tracks_the_current_mode_without_writing_a_goal_or_message(self):
        service = self.service()
        for tid, expected in (("chat", "continuous"), ("ordinary", "once"), ("paused", "once")):
            self.states[tid] = {"state": "running", "turn_id": tid + "-turn"}
            if tid == "paused":
                self.goals[tid] = "paused"
            result = service.register_running(tid, tid + "-turn")
            self.assertEqual(result["mode"], expected)
        self.assertEqual(service.history(), [])
        self.assertEqual(self.calls, [])
        restarted = self.service()
        queue = restarted.list()["resume_queue"]
        self.assertEqual(queue["active"], 0)
        self.assertFalse(queue["items"])
        self.assertEqual({row["thread_id"]: row["continue_once"] for row in queue["registrations"]},
                         {"ordinary": True, "paused": True, "chat": False})
        context = restarted.capture_before_switch()
        self.assertEqual(context["continuation_modes"], {"chat": "continuous", "ordinary": "once", "paused": "once"})
        self.assertEqual(self.calls, [])

    def test_registration_rejects_a_different_or_ended_turn(self):
        service = self.service()
        for state in ("running", "ended", "unknown"):
            self.states["chat"] = {"state": state, "turn_id": "new"}
            with self.assertRaisesRegex(GoalResumeError, "变化"):
                service.register_running("chat", "old")
        self.assertFalse(service.auto_resume_status()["thread_ids"])
        self.assertFalse(self.calls)

    def test_registration_only_removal_does_not_pause_or_interrupt_the_desktop(self):
        service = self.service()
        service._desktop_control = mock.Mock()
        self.states["chat"] = {"state": "running", "turn_id": "one"}
        service.register_running("chat", "one")
        with self.assertRaises(GoalResumeError):
            service.remove(["chat"])
        with self.assertRaises(GoalResumeError):
            service.interrupt(["chat"], expected_turns={"chat": "one"})
        with self.assertRaises(GoalResumeError):
            service.pause(["chat"])
        service.set_auto_resume_thread("chat", False)
        kept = service.list()["resume_queue"]["registrations"][0]
        self.assertFalse(kept["recovery"]["enabled"])
        self.assertEqual(kept["display"]["group"], "running")
        self.assertFalse(service.is_paused("chat"))
        service.workspace.write("manage", dict(action="detach", thread_ids=["chat"], confirm=True))
        self.assertFalse(self.service().list()["resume_queue"]["registrations"])
        self.assertEqual(self.goals["chat"], "active")
        service._desktop_control.interrupt.assert_not_called()
        self.assertEqual(self.calls, [])

    def test_watch_only_ordinary_chat_recovers_only_its_unfinished_turn_on_startup(self):
        service = self.service()
        self.states["ordinary"] = {"state": "running", "turn_id": "one"}
        service.register_running("ordinary", "one")
        restarted = self.service()
        for state, turn, reason, expected in (
                ("running", "one", "", []), ("ended", "one", "", []),
                ("interrupted", "newer", "", []), ("unknown", "one", "", []),
                ("unknown", "one", "writer_not_confirmed", ["ordinary"]),
                ("interrupted", "one", "", ["ordinary"])):
            self.states["ordinary"] = {"state": state, "turn_id": turn, "reason": reason}
            self.assertEqual(restarted.startup_recovery_ids(), expected)
        restarted.on_startup()
        self.wait(restarted)
        board = restarted.list()["resume_queue"]
        self.assertEqual(len(board["items"]), 1)
        self.assertFalse(board["registrations"])
        self.assertTrue(board["items"][0]["continue_once"])
        self.assertEqual(self.goals["ordinary"], "paused")
        self.assertEqual(len(self.queue), 1)

    def test_switch_quota_and_capacity_do_not_take_over_a_new_manual_turn(self):
        service = self.service()
        self.states["ordinary"] = {"state": "running", "turn_id": "old"}
        service.register_running("ordinary", "old")
        previous = service.capture_before_switch()
        self.assertEqual(previous["eligible"], {"ordinary": "running_before_switch"})
        self.states["ordinary"] = {"state": "running", "turn_id": "manual", "trigger": "user"}
        self.assertFalse(service.capture_before_switch()["eligible"])
        item = service.list()["resume_queue"]["registrations"][0]
        self.assertTrue(item["different_turn"])
        self.states["ordinary"].update(state="interrupted", usage_limited=True)
        self.assertFalse(service.quota_recovery_signal())
        self.assertFalse(service.startup_recovery_ids())
        self.states["ordinary"].update(capacity_limited=True, usage_limited=False)
        self.assertFalse(service.capacity_recovery_snapshot()["targets"])
        switched = SimpleNamespace(resume_context=previous, desktop_restart={"ok": True})
        self.assertEqual(service._resume_after_switch(switched)["skipped"], "no_armable_goal")
        self.assertEqual(self.calls, [])
        self.states["ordinary"] = {"state": "running", "turn_id": "manual"}
        service.register_running("ordinary", "manual")
        self.assertFalse(service.list()["resume_queue"]["registrations"][0]["different_turn"])
        self.assertEqual(service.capture_before_switch()["eligible"], {"ordinary": "running_before_switch"})
        self.assertEqual(service._resume_after_switch(switched)["skipped"], "no_armable_goal")
        self.assertEqual(self.calls, [])

    def test_two_enrollments_only_recover_the_newer_quota_failure_and_report_both_decisions(self):
        service = self.service()
        for tid in ("done", "limited"):
            self.states[tid] = {"state": "running", "turn_id": "enrolled"}
            service.register_running(tid, "enrolled")
            service._watching[tid]["at"] = "2026-12-15T15:40:28Z"
        self.states["done"] = {"state": "ended", "turn_id": "enrolled", "at": "2026-12-15T15:54:52Z"}
        self.states["limited"] = {"state": "ended", "turn_id": "new", "at": "2026-12-15T15:55:02Z",
                                  "usage_limited": True}
        plan = service.capture_before_switch()
        self.assertEqual(plan["eligible"], {"limited": "usage_limited"})
        self.assertEqual(service.startup_recovery_ids(), ["limited"])
        preview = service.list()["resume_queue"]["switch_preview"]
        self.assertEqual(preview["done"]["reason"], "single_turn_finished")
        self.assertTrue(preview["limited"]["eligible"])
        service.on_account_switched(SimpleNamespace(resume_context=plan, desktop_restart={"ok": True}))
        self.wait(service)
        self.assertEqual([row["thread"] for row in self.queue], ["limited"])
        self.assertEqual(self.goals["limited"], "paused")
        records = self.service().list()["resume_queue"]["switch_history"]
        self.assertEqual({r["thread_id"]: r["decision"] for r in records},
                         {"done": "single_turn_finished", "limited": "dispatched"})

    def test_following_new_turn_never_replays_old_snapshot_after_a_manual_restart(self):
        service = self.service()
        self.states["a"] = {"state": "running", "turn_id": "first"}
        service.register_running("a", "first")
        service._watching["a"]["at"] = "2026-12-15T15:40:28Z"
        self.states["a"].update(turn_id="second", at="2026-12-15T15:55:02Z")
        plan = service.capture_before_switch()
        self.assertEqual(plan["eligible"], {"a": "running_before_switch"})
        self.states["a"].update(turn_id="third", at="2026-12-15T15:57:20Z")
        result = service.on_account_switched(SimpleNamespace(resume_context=plan, desktop_restart={"ok": True}))
        self.assertEqual(result["skipped_goals"][0]["reason"], "registration_turn_changed")
        self.assertFalse(self.calls)

    def enrolled(self):
        service = self.service()
        self.states["ordinary"] = {"state": "running", "turn_id": "original"}
        service.register_running("ordinary", "original")
        service._desktop_control = mock.Mock()
        service._desktop_control.interrupt.return_value = {"stopped": True, "turn_id": "original"}
        service._desktop_control.steer.return_value = {"turn_id": "original"}
        return service

    def test_registration_controls_never_dispatch_or_stop_a_replacement(self):
        service = self.enrolled()
        data = dict(thread_id="ordinary", confirm=True)
        service.workspace.write("registration", dict(data, action="pause"))
        self.assertTrue(service.is_paused("ordinary"))
        self.assertFalse(service.capture_before_switch()["eligible"])
        service.workspace.write("registration", dict(data, action="unpause"))
        self.assertFalse(service.is_paused("ordinary"))
        with self.assertRaises(TaskError):
            service.workspace.write("registration", dict(data, action="stop", turn_id="stale"))
        service._desktop_control.interrupt.assert_not_called()
        service.workspace.write("registration", dict(data, action="stop", turn_id="original"))
        service._desktop_control.interrupt.assert_called_once_with("ordinary", "original")
        self.assertTrue(service.is_paused("ordinary"))
        service.set_auto_resume_thread("ordinary", False)
        self.assertTrue(service.is_paused("ordinary"))
        self.assertTrue(self.service().is_paused("ordinary"))
        self.assertFalse(self.calls)

    def question_fixture(self):
        service = self.enrolled()
        key = '["request_user_input_async","call_1",0]'
        page = {"messages":[dict(id="100", turn_id="original",
                                  questions=[{"id":key,"title":"Choose", "options":["One", "Two"]}])]}
        service.workspace.progress.read = mock.Mock(return_value=page)
        data = dict(thread_id="ordinary", confirm=True, message_id="100", turn_id="original",
                    turn_state="running", answers={key:"One"})
        return service, page, data

    def test_qa_exactly_once_with_original_questions_and_confirmation(self):
        service, page, data = self.question_fixture()
        for change in ({"message_id":"99"}, {"turn_id":"later"}, {"turn_state":"ended"}, {"confirm":False},
                       {"answers":{}}, {"answers":{"foreign":"value"}}, {"answers":dict.fromkeys(data["answers"], " ")}):
            with self.assertRaises(TaskError):
                service.workspace.write("answer", dict(data, **change))
        self.assertTrue(service.workspace.detail("ordinary")["pending_questions"])
        result = service.workspace.write("answer", dict(data, question="foreign"))
        self.assertEqual(result["state"], "accepted")
        self.assertEqual(service.workspace.detail("ordinary")["pending_questions"][0]["submitted"], "accepted")
        self.assertTrue(service.workspace.write("answer", data)["duplicate"])
        control = service._desktop_control.steer
        control.assert_called_once()
        text = control.call_args.args[2]
        self.assertIn('"question":"Choose"', text)
        self.assertIn('"answer":"One"', text)
        self.assertNotIn("foreign", text)
        self.assertNotIn("Choose", service.workspace.path.read_text())
        page["messages"].append({"id":"102","answers":[{"id":next(iter(data["answers"]))}]})
        self.assertFalse(control.call_args.kwargs["check_turn"]())
        with self.assertRaises(TaskError):
            service.workspace.write("answer", data)
        self.assertFalse(service.workspace.detail("ordinary")["pending_questions"])
        self.assertFalse(self.queue)

    def test_plan_question_cannot_be_submitted_as_a_steer_or_queued_message(self):
        service, page, data = self.question_fixture()
        page["messages"][0]["reply_via"] = "desktop"
        block, = service.workspace.detail("ordinary")["pending_questions"]
        self.assertEqual(block["reply_via"], "desktop")
        self.assertNotIn("can_queue", block)
        self.assertNotIn("can_steer", block)
        service._desktop_control.can_steer.assert_not_called()
        with self.assertRaises(TaskError) as refused:
            service.workspace.write("answer", dict(data, mode="queue"))
        self.assertEqual(refused.exception.code, "desktop_answer_required")
        with self.assertRaises(TaskError) as raised:
            service.workspace.write("answer", dict(data, reply_via="chat"))
        self.assertEqual(raised.exception.code, "desktop_answer_required")
        self.states["ordinary"]["state"] = "ended"
        self.assertFalse(service.workspace.detail("ordinary")["pending_questions"])
        with self.assertRaises(TaskError):
            service.workspace.write("answer", dict(data, turn_state="ended"))
        service._desktop_control.steer.assert_not_called()
        self.assertFalse(self.queue)

    def shared_fixture(self):
        service, page, data = self.question_fixture()
        self.states["ordinary"]["waiting_for_input"] = True
        page["messages"][0]["reply_via"] = "desktop"
        shared = service.workspace.shared_input = mock.Mock()
        shared.preview.return_value = "d"*64
        data.update(mode="plan", answer_token=shared.preview.return_value)
        return service, shared, page, data

    def test_shared_plan_accepts_only_the_live_question_and_never_queues(self):
        service, shared, page, data = self.shared_fixture()
        block, = service.workspace.detail("ordinary")["pending_questions"]
        self.assertEqual(block["answer_token"], data["answer_token"])
        self.assertNotIn("can_queue", block)
        self.assertNotIn("can_steer", block)
        for changes in ({"mode":"steer"}, {"mode":"queue"}, {"confirm":False},
                        {"answer_token":None}, {"turn_id":"other"}, {"answers":{}}):
            with self.assertRaises(TaskError):
                service.workspace.write("answer", dict(data, **changes))
        shared.submit.assert_not_called()
        self.assertEqual(service.workspace.write("answer", data)["state"], "accepted")
        self.assertTrue(service.workspace.write("answer", data)["duplicate"])
        shared.submit.assert_called_once()
        tid, original, token, values, check = shared.submit.call_args.args
        self.assertEqual((tid, original["id"], token, values), ("ordinary", "100", "d"*64, ["One"]))
        self.assertTrue(check())
        block, = service.workspace.detail("ordinary")["pending_questions"]
        self.assertEqual(block["submitted"], "accepted")
        self.assertNotIn("answer_token", block)
        self.assertNotIn("One", service.workspace.path.read_text())
        self.assertNotIn(token, service.workspace.path.read_text())
        page["messages"].clear()
        self.assertFalse(check())
        service._desktop_control.steer.assert_not_called()
        self.assertFalse(self.queue)

    def test_shared_plan_disconnect_before_and_after_write_survives_reload(self):
        service, shared, page, data = self.shared_fixture()
        shared.submit.side_effect = [Unavailable(), Unconfirmed()]
        for code in ("answer_not_sent", "delivery_unknown"):
            with self.assertRaises(TaskError) as err:
                service.workspace.write("answer", data)
            self.assertEqual(err.exception.code, code)
            block, = service.workspace.detail("ordinary")["pending_questions"]
            if code == "answer_not_sent":
                self.assertTrue(block["not_sent"])
                self.assertIn("answer_token", block)
            else:
                self.assertEqual(block["submitted"], "unknown")
                self.assertNotIn("answer_token", block)
        restored = type(service.workspace)(service)
        restored.progress.read = mock.Mock(return_value=page)
        restored.shared_input = shared
        with self.assertRaises(TaskError) as repeat:
            restored.write("answer", data)
        self.assertEqual(repeat.exception.code, "delivery_unknown")
        self.assertEqual(shared.submit.call_count, 2)
        service._desktop_control.steer.assert_not_called()
        self.assertFalse(self.queue)

    def test_shared_plan_ignores_old_request_and_inactive_turn(self):
        service, shared, page, data = self.shared_fixture()
        page["messages"].append(dict(page["messages"][0], id="201", questions=[dict(id="fresh",title="Next?")]))
        old, new = service.workspace.detail("ordinary")["pending_questions"]
        self.assertNotIn("answer_token", old)
        self.assertIn("answer_token", new)
        with self.assertRaises(TaskError) as stale:
            service.workspace.write("answer", data)
        self.assertEqual(stale.exception.code, "question_changed")
        page["messages"].pop()
        self.states["ordinary"].pop("waiting_for_input")
        with self.assertRaises(TaskError):
            service.workspace.write("answer", data)
        shared.submit.assert_not_called()
        self.states["ordinary"].update(turn_id="new", waiting_for_input=True)
        self.assertFalse(service.workspace.detail("ordinary")["pending_questions"])
        shared.preview.assert_called_once()

    def test_qa_ended_turn_queues_once_and_never_crosses_into_replacement(self):
        service, page, data = self.question_fixture()
        self.states["ordinary"]["state"] = "ended"
        data.update(turn_state="ended")
        with mock.patch("codex_switcher.task_workspace.rollout_cursor",
                        side_effect=lambda tid: self.states[tid].update(turn_id="replacement")):
            with self.assertRaises(TaskError) as raised:
                service.workspace.write("answer", data)
        self.assertEqual(raised.exception.code, "turn_changed")
        self.assertFalse(self.queue)
        self.states["ordinary"]["turn_id"] = "original"
        with mock.patch.object(service, "_wake_for_watch"), mock.patch.object(service, "_queue_watch"):
            self.assertEqual(service.workspace.write("answer", data)["state"], "queued")
            self.assertTrue(service.workspace.write("answer", data)["duplicate"])
        self.assertEqual(len(self.queue), 1)
        service._desktop_control.steer.assert_not_called()

    def test_qa_unknown_delivery_does_not_fall_back_or_send_twice(self):
        from codex_switcher.desktop_ipc import DesktopIpcError
        service, page, data = self.question_fixture()
        service._desktop_control.steer.side_effect = DesktopIpcError("desktop_ipc_unavailable")
        for _ in range(2):
            with self.assertRaises(TaskError) as raised:
                service.workspace.write("answer", data)
            self.assertEqual(raised.exception.code, "delivery_unknown")
        self.assertEqual(service.workspace.detail("ordinary")["pending_questions"][0]["submitted"], "unknown")
        with self.assertRaises(TaskError):
            service.workspace.write("answer", dict(data, mode="queue"))
        service._desktop_control.steer.assert_called_once()
        self.assertFalse(self.queue)

    def test_qa_after_turn_preserves_disabled_desktop_wake_including_retries(self):
        service, _, data = self.question_fixture()
        self.states["ordinary"]["state"] = "ended"
        service._desktop = mock.Mock()
        service._queue_watch = mock.Mock()
        with mock.patch("codex_switcher.config.goal_resume_wake_enabled", return_value=False):
            self.assertEqual(service.workspace.write("answer", dict(data, turn_state="ended"))["state"], "queued")
            self.assertEqual(len(self.queue), 1)
            service._queue_watch.track.assert_called_once()
            skipped = {"ok": False, "skipped": True, "reason": "wake_disabled"}
            self.assertEqual(service._queue_watch.track.call_args.kwargs["wake"], skipped)
            self.assertEqual(service._wake_for_watch("ordinary"), skipped)
            service._desktop.wake_thread.assert_not_called()
        with mock.patch("codex_switcher.config.goal_resume_wake_enabled", return_value=True):
            service._desktop.wake_thread.return_value = {"ok": True}
            self.assertEqual(service._wake_for_watch("ordinary"), {"ok": True})
            service._desktop.wake_thread.assert_called_once_with("ordinary")

    def test_qa_disconnected_before_send_preserves_explicit_retry_or_queue(self):
        from codex_switcher.desktop_ipc import DesktopNotSent
        service, _, data = self.question_fixture()
        service._desktop_control.steer.side_effect = DesktopNotSent("desktop_ipc_unavailable")
        with self.assertRaises(TaskError) as failed:
            service.workspace.write("answer", data)
        self.assertEqual(failed.exception.code, "answer_not_sent")
        self.assertFalse(self.queue)
        block, = service.workspace.detail("ordinary")["pending_questions"]
        self.assertTrue(block["not_sent"] and block["can_queue"])
        self.assertNotIn("submitted", block)
        queued = dict(data, mode="queue")
        with mock.patch.object(service, "_wake_for_watch") as wake:
            self.assertEqual(service.workspace.write("answer", queued)["state"], "queued")
            self.assertTrue(service.workspace.write("answer", queued)["duplicate"])
            wake.assert_not_called()
        self.assertEqual(len(self.queue), 1)
        self.assertEqual(service.workspace.actions[-1]["observed_turn"], "original")
        self.assertEqual(len(service.workspace.actions), 1)
        service._desktop_control.steer.assert_called_once()
        self.assertNotIn("Choose", service.workspace.path.read_text())

    def test_qa_absent_steer_connection_is_reported_before_submit(self):
        service, page, _ = self.question_fixture()
        service._desktop_control.can_steer.return_value = False
        page["messages"].append(dict(id="101", turn_id="original",
                                     questions=[dict(id="q2", title="Two?", options=[])]))
        blocks = service.workspace.detail("ordinary")["pending_questions"]
        self.assertEqual(len(blocks), 2)
        self.assertTrue(all(b["can_queue"] and not b["can_steer"] for b in blocks))
        service._desktop_control.can_steer.assert_called_once_with()
        self.assertFalse(self.queue)
        service._desktop_control.steer.assert_not_called()

    def test_qa_queue_checks_original_question_after_snapshot(self):
        service, page, data = self.question_fixture()
        with self.assertRaises(TaskError):
            service.workspace.write("answer", dict(data, mode="unexpected"))
        with mock.patch("codex_switcher.task_workspace.rollout_cursor",
                        side_effect=lambda tid: page.update(messages=[])):
            with self.assertRaises(TaskError):
                service.workspace.write("answer", dict(data, mode="queue"))
        self.assertFalse(self.queue)
        service._desktop_control.steer.assert_not_called()

    def test_images_only_or_with_text_keep_payload_out_of_receipts(self):
        from test_task_media import sample
        url = sample()
        service = self.enrolled()
        body = dict(thread_id="ordinary", confirm=True, mode="steer", text="", images=[url],
                    request_id="client-images-000001", turn_id="original")
        with self.assertRaises(TaskError) as invalid:
            service.workspace.write("message", dict(body, images=["file:///path"]))
        self.assertEqual(invalid.exception.code, "invalid_image")
        self.assertEqual(service.workspace.write("message", body)["state"], "accepted")
        self.assertTrue(service.workspace.write("message", body)["duplicate"])
        with self.assertRaises(TaskError) as conflict:
            service.workspace.write("message", dict(body, images=[sample("JPEG")]))
        self.assertEqual(conflict.exception.code, "request_conflict")
        service._desktop_control.steer.assert_called_once()
        field = {"type":"image","url":url}
        self.assertEqual(service._desktop_control.steer.call_args.kwargs["images"], [field])
        body.update(mode="queue", request_id="client-images-000002", text="Look", observed_turn="original")
        self.assertEqual(service.workspace.write("message", body)["state"], "queued")
        params, = [v for k,v in self.calls if k == "thread/queue/add"]
        self.assertEqual(params["input"][0]["text"], "Look")
        self.assertEqual(params["input"][1], field)
        self.assertNotIn(url, service.workspace.path.read_text())

    def test_messages_are_deduplicated_and_bound_to_managed_turn(self):
        service = self.enrolled()
        body = dict(thread_id="ordinary", confirm=True, mode="steer", text="synthetic instruction",
                    request_id="client-unique-00001", turn_id="original")
        for change in ({"confirm": False}, {"thread_id": "unknown"}, {"turn_id": "later"}, {"text": " "}):
            with self.assertRaises(TaskError):
                service.workspace.write("message", {**body, **change})
        self.assertEqual(service.workspace.write("message", body)["state"], "accepted")
        self.assertTrue(self.service().workspace.write("message", body)["duplicate"])
        service._desktop_control.steer.assert_called_once()
        self.assertFalse(self.queue)
        self.assertNotIn(body["text"], service.workspace.path.read_text())

    def test_unknown_insertion_is_bound_to_one_turn_and_never_retried(self):
        from codex_switcher.desktop_ipc import DesktopIpcError
        service = self.enrolled()
        service._desktop_control.steer.side_effect = DesktopIpcError("desktop_ipc_unavailable")
        body = dict(thread_id="ordinary", confirm=True, mode="steer", text="example",
                    request_id="client-insertion-001", turn_id="original")
        with self.assertRaises(TaskError):
            service.workspace.write("message", body)
        action = service.workspace.detail("ordinary")["actions"][0]
        self.assertEqual(action["turn_id"], "original")
        self.assertEqual(action["state"], "unknown")
        self.assertTrue(action["current"])
        for state, turn in (("ended", "original"), ("running", "different")):
            self.states["ordinary"].update(state=state, turn_id=turn)
            action = service.workspace.detail("ordinary")["actions"][0]
            self.assertFalse(action["current"])
            with self.assertRaises(TaskError):
                service.workspace.write("message", body)
        service._desktop_control.steer.assert_called_once()
        self.assertFalse(self.queue)

    def test_queue_turn_is_revalidated_after_starting_a_slow_session(self):
        service = self.enrolled()
        data = dict(thread_id="ordinary", confirm=True, text="example", mode="queue",
                    request_id="client-queued-stale", observed_turn="original")
        with mock.patch("codex_switcher.task_workspace.rollout_cursor",
                        side_effect=lambda tid: self.states[tid].update(turn_id="different")):
            with self.assertRaises(TaskError) as raised:
                service.workspace.write("message", data)
        self.assertEqual(raised.exception.code, "turn_changed")
        self.assertFalse(self.queue)
        row = service.workspace.detail("ordinary")["actions"][0]
        self.assertFalse(row["current"])
        self.assertEqual(row["state"], "changed")
        self.assertEqual(row["observed_turn"], "original")

    def test_uncertain_queued_input_moves_to_history_after_the_observed_turn(self):
        service = self.enrolled()
        data = dict(thread_id="ordinary", confirm=True, text="example", mode="queue",
                    request_id="client-queued-doubt", observed_turn="original")
        with mock.patch.object(service, "_queue_resume", side_effect=AppServerError("timeout")):
            with self.assertRaises(TaskError):
                service.workspace.write("message", data)
        self.assertTrue(service.workspace.detail("ordinary")["actions"][0]["current"])
        self.states["ordinary"].update(state="ended")
        self.assertFalse(service.workspace.detail("ordinary")["actions"][0]["current"])
        self.assertFalse(self.queue)

    def test_stale_pause_and_send_never_target_a_replacement_turn(self):
        service = self.service()
        self.states["chat"] = {"state": "running", "turn_id": "other"}
        with self.assertRaises(GoalResumeError):
            service.pause(["chat"], expected_turns={"chat": "old"})
        self.assertFalse(service.is_paused("chat"))
        service = self.enrolled()
        with self.assertRaises(TaskError):
            service.workspace.write("message", dict(thread_id="ordinary", confirm=True,
                mode="queue", text="example", request_id="client-queue-000001", observed_turn=None))
        self.assertFalse(self.queue)

    def test_remove_withdraws_manual_switcher_inputs_only(self):
        service = self.service()
        service.start(["chat"], dry_run=False, confirm=True)
        self.wait(service)
        service.workspace.write("message", dict(thread_id="chat", confirm=True,
            mode="queue", text="example", request_id="client-queue-000002"))
        self.queue.append({"id": "external", "thread": "chat"})
        self.states["chat"] = {"state": "ended", "turn_id": "past"}
        with mock.patch("codex_switcher.task_workspace.queue_row_present", return_value=True):
            outcome = service.remove(["chat"], expected_turns={"chat": None})
        self.assertTrue(outcome["ok"], outcome)
        self.assertEqual(self.queue, [{"id": "external", "thread": "chat"}])

    def test_custom_message_waiting_blocks_automatic_nudge_and_can_be_withdrawn(self):
        service = self.enrolled()
        data = dict(thread_id="ordinary", confirm=True, request_id="client-unique-00002")
        service.workspace.write("message", dict(data, mode="queue", text="hello"))
        self.assertEqual(len(self.queue), 1)
        self.assertEqual(service.capture_before_switch()["skipped"][0]["reason"], "already_queued")
        with self.assertRaises(TaskError):
            service.workspace.write("withdraw", dict(data, request_id="other-message-00002"))
        self.assertTrue(service.workspace.write("withdraw", data)["ok"])
        self.assertFalse(self.queue)
        self.assertIn("ordinary", service.capture_before_switch()["eligible"])

    def test_preference_and_goal_edits_do_not_dispatch(self):
        service = self.enrolled()
        data = dict(thread_id="ordinary", confirm=True)
        text = "pending goal example"
        service.workspace.write("nudge", dict(data, text="custom continuation"))
        self.assertEqual(self.service().workspace.resume_text("ordinary", "default"), "custom continuation")
        result = service.workspace.write("goal", dict(data, objective=text, goal_revision=digest("")))
        self.assertEqual(result["state"], "deferred")
        self.assertNotIn(text, service.workspace.path.read_text())
        self.assertNotIn("custom continuation", service.workspace.path.read_text())
        with self.assertRaisesRegex(TaskError, "已在 Codex"):
            service.workspace.apply_goal(None, "ordinary", {"objective": "external change"})
        service.workspace.write("goal", dict(data, discard=True))
        self.assertFalse(service.workspace.preference("ordinary").get("pending_goal"))
        self.assertFalse(self.queue)
        self.states["ordinary"].update(state="ended", usage_limited=True)
        service.on_account_switched(SimpleNamespace(desktop_restart={"ok": True}))
        self.wait(service)
        entry = next(params for method, params in self.calls if method == "thread/queue/add")
        self.assertEqual(entry["input"][0]["text"], "custom continuation")
        self.assertNotIn("custom continuation", (self.root / "history.jsonl").read_text(encoding="utf-8"))
        self.assertEqual(service._last_resume_by_thread()["ordinary"]["message_digest"], digest("custom continuation"))

    def test_model_saved_only_upon_confirmation_and_can_be_cleared(self):
        service = self.enrolled()
        data = dict(thread_id="ordinary", confirm=True)
        service._desktop_control.read_model_settings.side_effect = [
            {"model": m} for m in ("base", "choice", "choice", "base")]
        with mock.patch.object(service.workspace, "models", return_value={"models": [{"id": "choice"}]}):
            with self.assertRaises(TaskError):
                service.workspace.write("model", dict(data, model="invalid"))
            service.workspace.write("model", dict(data, model="choice"))
            self.assertEqual(service.required_models(), ["choice"])
            service.workspace.write("model", dict(data, model=""))
        self.assertFalse(service.workspace.preference("ordinary").get("model"))
        self.assertEqual(service._desktop_control.update_settings.call_args_list,
                         [mock.call("ordinary", model="choice"), mock.call("ordinary", model="base")])
        self.assertFalse(self.calls)

    def test_same_registered_turn_recovers_after_quota_or_capacity_interruptions(self):
        service = self.service()
        self.states["ordinary"] = {"state": "running", "turn_id": "original"}
        service.register_running("ordinary", "original")
        self.states["ordinary"].update(state="interrupted", usage_limited=True)
        self.assertTrue(service.quota_recovery_signal())
        self.assertEqual(service.startup_recovery_ids(), ["ordinary"])
        self.states["ordinary"].update(capacity_limited=True, usage_limited=False)
        self.assertEqual(set(service.capacity_recovery_snapshot()["targets"]), {"ordinary"})
        self.assertFalse(self.calls)

    def test_removed_legacy_preference_is_hidden_until_explicit_reenrollment(self):
        service = self.service()
        service.start(["chat"], dry_run=False, confirm=True)
        self.wait(service)
        service.remove(["chat"])
        self.assertFalse(auto_resume_ids())
        set_auto_resume("chat", True)  # simulate the old stale preference
        self.states["chat"] = {"state": "running", "turn_id": "fresh"}
        restarted = self.service()
        state = restarted.list()
        self.assertEqual(state["auto_resume"]["thread_ids"], [])
        self.assertFalse(state["resume_queue"]["items"])
        self.assertFalse(restarted.capture_before_switch()["eligible"])
        restarted.register_running("chat", "fresh")
        self.assertFalse(restarted.is_paused("chat"))
        self.assertEqual(restarted.auto_resume_status()["thread_ids"], ["chat"])
        self.assertFalse(restarted.list()["resume_queue"]["items"])
        self.assertEqual(len(restarted.list()["resume_queue"]["registrations"]), 1)
        restarted.set_auto_resume_thread("chat", False)
        self.assertFalse(self.service().list()["resume_queue"]["items"])

    def test_graceful_pause_does_not_interrupt_and_transitions_to_paused(self):
        service = self.service()
        service.start(["chat"], dry_run=False, confirm=True)
        self.wait(service)
        service._desktop_control = mock.Mock()
        self.states["chat"] = {"state": "running", "turn_id": "live"}
        row = service.pause(["chat"])["results"][0]
        self.assertTrue(row["after_turn"])
        self.assertEqual(row["state"], "finishing")
        board = service.list()["resume_queue"]
        self.assertEqual(board["items"][0]["state"], "finishing")
        self.assertTrue(board["items"][0]["can_interrupt"])
        service._desktop_control.interrupt.assert_not_called()
        self.states["chat"] = {"state": "ended", "turn_id": "live"}
        self.assertEqual(self.service().list()["resume_queue"]["items"][0]["state"], "paused")

    def test_immediate_stop_keeps_task_and_preference_even_after_restart(self):
        service = self.service()
        service.start(["chat"], dry_run=False, confirm=True)
        self.wait(service)
        service._desktop_control = mock.Mock()
        service._desktop_control.interrupt.return_value = {"stopped": True, "turn_id": "live", "evidence": "desktop_ipc"}
        self.states["chat"] = {"state": "running", "turn_id": "live"}
        result = service.interrupt(["chat"], expected_turns={"chat": "live"})
        self.assertTrue(result["ok"])
        self.assertFalse(result["results"][0]["removed"])
        self.assertTrue(result["results"][0]["stopped"])
        service._desktop_control.interrupt.assert_called_once_with("chat", "live")
        self.assertEqual(self.goals["chat"], "paused")
        self.assertFalse(self.queue)
        self.assertEqual(auto_resume_ids(), ["chat"])
        restarted = self.service()
        self.assertEqual(restarted.list()["resume_queue"]["items"][0]["state"], "paused")
        self.assertFalse(restarted.capture_before_switch()["eligible"])
        self.states["chat"] = {"state": "interrupted", "turn_id": "live"}
        self.assertTrue(restarted.list()["resume_queue"]["items"][0]["can_resume"])

    def test_old_turn_cannot_interrupt_or_delete_a_newer_turn(self):
        service = self.service()
        service.start(["chat"], dry_run=False, confirm=True)
        self.wait(service)
        service._desktop_control = mock.Mock()
        self.states["chat"] = {"state": "running", "turn_id": "new"}
        for action in (service.interrupt, service.remove):
            with self.assertRaises(GoalResumeError):
                action(["chat"], expected_turns={"chat": "old"})
        with self.assertRaises(GoalResumeError):
            service.interrupt(["chat"], expected_turns={})
        self.assertFalse(service.is_paused("chat"))
        self.assertEqual(self.goals["chat"], "active")
        service._desktop_control.interrupt.assert_not_called()

    def test_manual_turn_is_not_owned_even_when_the_requested_id_is_current(self):
        service = self.service()
        service.start(["chat"], dry_run=False, confirm=True)
        self.wait(service)
        service._desktop_control = mock.Mock()
        self.states["chat"] = {"state": "running", "turn_id": "new", "trigger": "user"}
        for action in (service.interrupt, service.remove):
            with self.assertRaisesRegex(GoalResumeError, "不属于"):
                action(["chat"], expected_turns={"chat": "new"})
        self.assertFalse(service.is_paused("chat"))
        service._desktop_control.interrupt.assert_not_called()

    def test_legacy_delete_cannot_follow_a_different_turn_after_pausing(self):
        service = self.service()
        service.start(["chat"], dry_run=False, confirm=True)
        self.wait(service)
        service._desktop_control = mock.Mock()
        service._execution_provider = mock.Mock(side_effect=[
            {"chat": {"state": "running", "turn_id": "original"}},
            {"chat": {"state": "running", "turn_id": "new"}},
        ])
        result = service.remove(["chat"])
        self.assertFalse(result["ok"])
        self.assertFalse(result["results"][0]["removed"])
        service._desktop_control.interrupt.assert_not_called()

    def test_a_second_manual_dispatch_cannot_replace_a_pending_job_or_its_mode(self):
        service = self.service()
        service.start(["chat"], dry_run=False, confirm=True, skip_running=True)
        self.wait(service)
        with self.assertRaises(GoalResumeError):
            service.start(["chat"], dry_run=False, confirm=True, skip_running=True, continue_once=True)
        self.assertEqual(service.continuation_mode("chat"), "continuous")
        self.assertEqual(len(self.queue), 1)

    def test_pause_persists_and_switch_cannot_resume_it_even_after_service_restart(self):
        service = self.service()
        set_auto_resume("chat", True)
        self.states["chat"] = {"state": "running", "turn_id": "turn"}
        before = service.capture_before_switch()
        result = service.pause(["chat"])["results"][0]
        self.assertTrue(result["goal_paused"])
        self.assertFalse(result["needs_manual_stop"])
        self.assertTrue(result["after_turn"])
        self.assertEqual(self.goals["chat"], "paused")
        self.assertEqual(auto_resume_ids(), ["chat"])
        self.assertFalse(any(method == "turn/interrupt" for method, _ in self.calls))
        # A stale pre-switch snapshot and a stale goal flag cannot override pause.
        self.goals["chat"] = "active"
        self.states["chat"] = {}
        restarted = self.service()
        self.assertTrue(restarted.is_paused("chat"))
        outcome = restarted.on_account_switched(SimpleNamespace(resume_context=before, desktop_restart={"ok": True}))
        self.wait(restarted)
        self.assertFalse(self.queue)
        self.assertFalse(any(method == "thread/queue/add" for method, _ in self.calls))
        self.assertEqual(outcome.get("skipped"), "no_armable_goal")

    def test_pause_failure_is_explicit_and_still_prevents_switcher_recovery(self):
        service = self.service(fail_pause=True)
        result = service.pause(["chat"])
        self.assertFalse(result["ok"])
        self.assertIn("fixture goal pause failed", result["results"][0]["error"])
        self.assertTrue(service.is_paused("chat"))
        set_auto_resume("chat", True)
        self.states["chat"] = {"state": "running"}
        self.assertEqual(service.capture_before_switch()["skipped"][0]["reason"], "paused_by_user")

    def test_stop_error_stays_in_history_after_resume_and_restart(self):
        from codex_switcher.desktop_ipc import DesktopIpcError
        service = self.service()
        service.start(["chat"], dry_run=False, confirm=True, continue_once=False)
        self.wait(service)
        self.states["chat"] = {"state": "running", "turn_id": "turn"}
        service._desktop_control = mock.Mock()
        service._desktop_control.interrupt.side_effect = DesktopIpcError("desktop_ipc_unavailable")
        outcome = service.interrupt(["chat"], expected_turns={"chat": "turn"})
        self.assertFalse(outcome["ok"])
        self.states["chat"].update(state="ended", usage_limited=True)
        board = service.list()["resume_queue"]
        self.assertEqual(board["display_counts"]["paused"], 1)
        self.assertEqual(board["items"][0]["actions"], ["resume", "detach"])
        self.assertFalse(board["items"][0]["recovery"]["effective"])
        self.assertFalse(board["switch_preview"]["chat"]["eligible"])
        # A standalone message on the paused task creates a different turn.
        self.states["chat"].update(state="running", turn_id="manual", trigger="user")
        service = self.service()
        running = service.list()["resume_queue"]["items"][0]
        self.assertEqual(running["display"]["group"], "running")
        self.assertFalse(running["can_interrupt"])
        self.states["chat"].update(state="ended")
        with mock.patch.object(service, "_save_pauses") as write:
            self.assertTrue(service.list()["resume_queue"]["items"][0]["pause_reconciled"])
            write.assert_not_called()
        service.start(["chat"], dry_run=False, confirm=True, continue_once=False)
        self.wait(service)
        board = self.service().list()["resume_queue"]
        self.assertFalse(board["items"][0]["paused"])
        self.assertEqual(board["control_history"][0]["error"], "desktop_ipc_unavailable")
        self.assertEqual(board["control_history"][0]["turn_id"], "turn")
        self.assertFalse(board["switch_history"])

    def test_explicit_resume_clears_pause_but_a_preview_does_not(self):
        service = self.service()
        service.pause(["chat"])
        service.start(["chat"], dry_run=True, continue_once=True)
        self.wait(service)
        self.assertTrue(service.is_paused("chat"))
        service.start(["chat"], dry_run=False, confirm=True, continue_once=False)
        self.wait(service)
        self.assertFalse(service.is_paused("chat"))
        self.assertEqual(self.goals["chat"], "active")
        self.assertEqual(len(self.queue), 1)

    def test_pause_during_queue_add_withdraws_the_late_message_and_keeps_other_chat_running(self):
        service = self.service()
        self.goals["other"] = "active"
        self.block_add = True
        service.start(["chat", "other"], dry_run=False, confirm=True)
        self.assertTrue(self.block.wait(2))
        service.pause(["chat"])
        self.release.set()
        self.wait(service)
        self.assertEqual([row["thread"] for row in self.queue], ["other"])
        self.assertEqual(self.goals["chat"], "paused")
        self.assertEqual(self.goals["other"], "active")

    def test_stale_cancellation_does_not_withdraw_the_new_message(self):
        service = self.service()
        first = service.start(["chat"], dry_run=False, confirm=True)
        self.wait(service)
        original = self.queue[0]["id"]
        service.cancel_queued(["chat"], expected_requests={"chat": {"job_id": first["id"]}})
        self.assertEqual(self.queue, [])
        service.start(["chat"], dry_run=False, confirm=True)
        self.wait(service)
        new = self.queue[0]["id"]
        self.assertNotEqual(original, new)
        for stale in ({"job_id": first["id"]}, {"queued_id": original}, {}):
            with self.assertRaisesRegex(GoalResumeError, "已变化"):
                service.cancel_queued(["chat"], expected_requests={"chat": stale})
            self.assertEqual(self.queue[0]["id"], new)
        service.cancel_queued(["chat"], expected_requests={"chat": {"queued_id": new}})
        self.assertEqual(self.queue, [])

    def test_cancel_only_leaves_goal_and_auto_preference_intact(self):
        service = self.service()
        set_auto_resume("chat", True)
        service.start(["chat"], dry_run=False, confirm=True)
        self.wait(service)
        self.assertEqual(service.cancel_queued(["chat"])["results"][0]["state"], "cancelled")
        self.assertEqual(self.goals["chat"], "active")
        self.assertEqual(auto_resume_ids(), ["chat"])
        self.assertFalse(service.is_paused("chat"))

    def test_remove_force_stops_the_exact_chat_and_hides_only_that_request(self):
        service = self.service()
        service.start(["chat"], dry_run=False, confirm=True)
        self.wait(service)
        self.states["chat"] = {"state": "running", "turn_id": "actual-turn"}
        control = mock.Mock()
        control.interrupt.return_value = {"stopped": True, "turn_id": "actual-turn", "evidence": "desktop_ipc"}
        service._desktop_control = control
        result = service.remove(["chat"])["results"][0]
        self.assertTrue(result["removed"])
        self.assertTrue(result["stopped"])
        control.interrupt.assert_called_once_with("chat", "actual-turn")
        self.assertEqual(self.goals["chat"], "paused")
        self.assertFalse(self.queue)
        self.assertEqual(service.list()["resume_queue"]["items"], [])
        self.assertEqual(self.service().list()["resume_queue"]["items"], [])
        self.states.clear()
        service.start(["chat"], dry_run=False, confirm=True)
        self.wait(service)
        self.assertEqual(len(service.list()["resume_queue"]["items"]), 1)

    def test_a_failed_force_stop_keeps_the_record_and_error_visible(self):
        from codex_switcher.desktop_ipc import DesktopIpcError
        service = self.service()
        service.start(["chat"], dry_run=False, confirm=True)
        self.wait(service)
        self.states["chat"] = {"state": "running", "turn_id": "turn"}
        service._desktop_control = mock.Mock()
        service._desktop_control.interrupt.side_effect = DesktopIpcError("fixture refused to stop")
        result = service.remove(["chat"])
        self.assertFalse(result["ok"])
        self.assertFalse(result["results"][0]["removed"])
        row = service.list()["resume_queue"]["items"][0]
        self.assertIn("fixture refused", row["error"])
        self.assertTrue(row["can_remove"])

    def test_detail_merges_live_queue_with_redaction_and_unified_withdraw(self):
        import sqlite3
        service = self.enrolled()
        # Trigger one Switcher resume dispatch and one workspace queued message.
        self.states["ordinary"] = {"state": "ended", "turn_id": "original", "usage_limited": True}
        service.start(["ordinary"], dry_run=False, confirm=True, continue_once=False)
        self.wait(service)
        resume_qid = self.queue[0]["id"]

        data = dict(thread_id="ordinary", confirm=True, request_id="client-unique-queue-1")
        service.workspace.write("message", dict(data, mode="queue", text="secret token api_key=abcd12345 接下来修测试"))
        ws_row = service.workspace.actions[-1]
        ws_qid = ws_row["queued_id"]
        ws_cid = ws_row["client_message_id"]

        # Seed matching SQLite queue DB plus one external Codex desktop item.
        qdb = self.root / "queue.sqlite"
        conn = sqlite3.connect(qdb)
        try:
            conn.executescript(
                "CREATE TABLE queued_items ("
                "id TEXT PRIMARY KEY NOT NULL, thread_id TEXT NOT NULL, payload_json TEXT NOT NULL, "
                "queue_order INTEGER NOT NULL, created_at_ms INTEGER NOT NULL, updated_at_ms INTEGER NOT NULL);"
            )
            conn.execute(
                "INSERT INTO queued_items VALUES (?, ?, ?, 0, 1797387425951, 1797387425951)",
                (resume_qid, "ordinary", json.dumps({"UserInput": {"content": [{"type": "text", "text": "继续"}]}})),
            )
            conn.execute(
                "INSERT INTO queued_items VALUES (?, ?, ?, 1, 1797387480987, 1797387480987)",
                (ws_qid, "ordinary", json.dumps({"UserInput": {"content": [{"type": "text", "text": "secret api_key=abcd12345\n接下来修测试"}], "client_id": ws_cid}})),
            )
            conn.execute(
                "INSERT INTO queued_items VALUES (?, ?, ?, 2, 1797387490000, 1797387490000)",
                ("ext-1", "ordinary", json.dumps({"UserInput": {"content": [{"type": "text", "text": "桌面端自发消息"}]}})),
            )
            conn.commit()
        finally:
            conn.close()

        # FakeSession uses queue/delete so keep queue synced on delete.
        self.queue.append({"id": "ext-1", "thread": "ordinary"})

        detail = service.workspace.detail("ordinary")
        self.assertEqual(detail["queue_total"], 3)
        self.assertEqual(detail["owned_queue_count"], 2)
        q = detail["queue"]
        self.assertEqual([item["position"] for item in q], [1, 2, 3])
        self.assertEqual([item["source"] for item in q], ["resume", "workspace", "external"])
        self.assertEqual([item["can_withdraw"] for item in q], [True, True, False])
        self.assertEqual(q[0]["source_label"], "续跑消息")
        self.assertEqual(q[1]["source_label"], "我的消息")
        self.assertEqual(q[2]["source_label"], "Codex 桌面端")
        self.assertNotIn("abcd12345", q[1]["preview"])
        self.assertIn("已隐藏敏感内容", q[1]["preview"])
        # Plaintext messages must never be written to task-workspace.json.
        self.assertNotIn("接下来修测试", service.workspace.path.read_text(encoding="utf-8"))

        # Resume item appears in list queue_count too.
        board = service.list()["resume_queue"]
        self.assertEqual(board["items"][0]["queue_count"], 3)

        # Withdraw resume item by queued_id + source='resume' without cancelling external or workspace.
        res = service.workspace.write("withdraw", {
            "thread_id": "ordinary", "confirm": True, "queued_id": resume_qid, "source": "resume",
        })
        self.assertTrue(res["ok"])
        self.assertFalse(any(row["id"] == resume_qid for row in self.queue))
        self.assertTrue(any(row["id"] == ws_qid for row in self.queue))
        self.assertTrue(any(row["id"] == "ext-1" for row in self.queue))

        # Re-seed resume_qid and test all_owned clear leaves external item untouched.
        self.queue.insert(0, {"id": resume_qid, "thread": "ordinary"})
        with mock.patch.object(service.workspace, "_resume_queued_ids", return_value={resume_qid}):
            cleared = service.workspace.write("withdraw", {
                "thread_id": "ordinary", "confirm": True, "all_owned": True,
            })
        self.assertTrue(cleared["ok"])
        self.assertGreaterEqual(cleared["removed"], 1)
        self.assertEqual([row["id"] for row in self.queue], ["ext-1"])

    def test_edit_and_apply_goal_support_usage_limited_and_keep_terminal_blocked(self):
        service = self.enrolled()
        self.goals["ordinary"] = "usageLimited"
        data = dict(thread_id="ordinary", confirm=True)
        res = service.workspace.write("goal", dict(data, objective="limit recovery goal", goal_revision=digest("")))
        self.assertEqual(res["state"], "deferred")
        self.assertTrue(service.workspace.preference("ordinary").get("pending_goal"))

        with self.service().workspace._session() as session:
            self.states["ordinary"]["state"] = "ended"
            updated = service.workspace.apply_goal(session, "ordinary", {"status": "usageLimited", "objective": ""})
        self.assertEqual(updated["status"], "paused")
        self.assertEqual(self.goals["ordinary"], "paused")
        self.assertFalse(service.workspace.preference("ordinary").get("pending_goal"))
        goal_sets = [params for method, params in self.calls if method == "thread/goal/set"]
        self.assertEqual(goal_sets[-1], {
            "threadId": "ordinary", "origin": "user", "objective": "limit recovery goal", "status": "paused",
        })

        for terminal in ("complete", "blocked"):
            self.goals["ordinary"] = terminal
            with self.assertRaises(TaskError) as ctx:
                service.workspace.write("goal", dict(data, objective="blocked goal", goal_revision=digest("")))
            self.assertEqual(ctx.exception.code, "goal_status_changed")
            with self.service().workspace._session() as session:
                with self.assertRaises(TaskError) as ctx2:
                    service.workspace._write_goal(session, "ordinary", {"status": terminal}, "blocked goal",
                                                  status_override="paused")
                self.assertEqual(ctx2.exception.code, "goal_status_changed")

    def test_queue_message_allowed_while_paused_without_unpausing(self):
        service = self.enrolled()
        service.workspace.write("registration", dict(thread_id="ordinary", confirm=True, action="pause"))
        self.assertTrue(service.is_paused("ordinary"))
        res = service.workspace.write("message", {
            "thread_id": "ordinary", "confirm": True, "mode": "queue",
            "text": "follow up while paused", "request_id": "client-paused-queue-1",
        })
        self.assertEqual(res["state"], "queued")
        self.assertEqual(len(self.queue), 1)
        self.assertTrue(service.is_paused("ordinary"))
