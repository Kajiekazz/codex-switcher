"""Auto resume after an account switch (per-goal opt-in 「自动」 toggle)."""

import json
import os
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from codex_switcher import settings
from codex_switcher.api import create_server
from codex_switcher.goal_resume import (
    GoalResumeService,
    auto_resume_ids,
    set_auto_resume,
)
from codex_switcher.store import AccountStore

from test_api import fake_auth_file, free_port
from test_goal_resume import FakeSession, NullDesktop, StuckSession


THREAD = "01a17a9b-88bf-7620-a979-c2ecbf5dcc26"
PAUSED = "01a0818b-6a6c-7000-8000-000000000002"
ENV_KEYS = (
    "CODEX_SWITCHER_DATA",
    "CODEX_SWITCHER_ENABLE_GOAL_RESUME",
    "CODEX_SWITCHER_AUTO_RESUME_AFTER_SWITCH",
    "CODEX_SWITCHER_AUTO_RESUME_THREADS",
    "CODEX_SWITCHER_AUTO_RESUME_DISABLED_THREADS",
    "CODEX_SWITCHER_QUEUE_DB",
)


class AutoResumeEnv(unittest.TestCase):
    """Shared temp data dir so settings.json is isolated per test."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.old_env = {key: os.environ.get(key) for key in ENV_KEYS}
        self.addCleanup(self._restore_env)
        for key in ENV_KEYS:
            os.environ.pop(key, None)
        os.environ["CODEX_SWITCHER_DATA"] = str(self.root / "data")
        os.environ["CODEX_SWITCHER_ENABLE_GOAL_RESUME"] = "1"
        os.environ["CODEX_SWITCHER_AUTO_RESUME_AFTER_SWITCH"] = "1"
        os.environ["CODEX_SWITCHER_QUEUE_DB"] = str(self.root / "queue_1.sqlite")
        settings.reset_cache()
        self.addCleanup(settings.reset_cache)

    def _restore_env(self):
        for key, value in self.old_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


class AutoResumeSettingsTests(AutoResumeEnv):
    def test_toggle_persists_and_dedupes(self):
        ids = set_auto_resume(THREAD, True)
        self.assertEqual(ids, [THREAD])
        self.assertEqual(set_auto_resume(THREAD, True), [THREAD])
        self.assertEqual(auto_resume_ids(), [THREAD])
        # Survives a reload from disk.
        settings.reset_cache()
        self.assertEqual(auto_resume_ids(), [THREAD])

    def test_toggle_off_removes_only_that_thread(self):
        set_auto_resume(THREAD, True)
        set_auto_resume(PAUSED, True)
        self.assertEqual(set_auto_resume(THREAD, False), [PAUSED])
        settings.reset_cache()
        self.assertEqual(auto_resume_ids(), [PAUSED])

    def test_garbage_setting_is_ignored(self):
        os.environ["CODEX_SWITCHER_AUTO_RESUME_THREADS"] = "{not json"
        self.assertEqual(auto_resume_ids(), [])


class AutoResumeSwitchTests(AutoResumeEnv):
    def _service(self, goals, session=None):
        session = session or FakeSession(
            goal_status="usageLimited",
            final_status="complete",
            notifications=[
                {"method": "turn/started", "params": {"threadId": THREAD}},
                {"method": "turn/completed", "params": {"threadId": THREAD}},
            ],
        )
        return (
            GoalResumeService(
                session_factory=lambda: session,
                goals_provider=lambda: list(goals),
                execution_provider=lambda ids: {},  # Never consult the user's live turn history.
                history_path=self.root / "goal-resume-history.jsonl",
                sessions_provider=lambda **kwargs: {
                    "total": 0,
                    "pinned": [],
                    "projects": [],
                    "recent": [],
                    "counts": {},
                },
                desktop_client=NullDesktop(),
            ),
            session,
        )

    def _wait(self, service, timeout=5.0):
        deadline = time.time() + timeout
        while time.time() < deadline:
            job = service.status()["job"]
            if job and job.get("state") != "running":
                return job
            time.sleep(0.02)
        self.fail(f"job did not finish: {service.status()}")

    def test_switches_resume_marked_usage_limited_goals(self):
        set_auto_resume(THREAD, True)
        goals = [
            {"thread_id": THREAD, "status": "usage_limited"},
            {"thread_id": PAUSED, "status": "paused"},
        ]
        service, session = self._service(goals)
        outcome = service.on_account_switched(
            mock.Mock(target_email="next@example.com")
        )
        self.assertTrue(outcome["ok"])
        self.assertEqual(outcome["thread_ids"], [THREAD])
        job = self._wait(service)
        self.assertEqual(job["state"], "done")
        self.assertEqual(job["started_via"], "switch:next@example.com")
        self.assertEqual(job["thread_ids"], [THREAD])
        self.assertEqual(job["results"][0]["started_via"], "switch:next@example.com")
        self.assertIn("thread/queue/add", session.methods())
        self.assertNotIn("thread/resume", session.methods())

    def test_quota_recovery_dispatches_only_blocked_opted_in_chats(self):
        for tid in (THREAD, PAUSED):
            set_auto_resume(tid, True)
        service, session = self._service([{"thread_id": THREAD, "status": "usage_limited"},
                                          {"thread_id": PAUSED, "status": "paused"}])
        service._execution_provider = lambda ids: {tid: {"state": "ended", "usage_limited": True} for tid in ids}
        outcome = service.on_quota_recovered("fixture@example.com")
        self.assertEqual(outcome["thread_ids"], [THREAD])
        job = self._wait(service)
        self.assertEqual(job["started_via"], "quota_recovery:fixture@example.com")
        self.assertIn("thread/queue/add", session.methods())

    def test_quota_recovery_does_not_stop_running_dispatch_or_queue_an_active_chat(self):
        set_auto_resume(THREAD, True)
        service, session = self._service([{"thread_id": THREAD, "status": "usage_limited"}])
        with mock.patch.object(service, "running", return_value=True), mock.patch.object(service, "_cancel_stale_job") as cancel:
            self.assertEqual(service.on_quota_recovered("fixture@example.com")["skipped"], "job_running")
            cancel.assert_not_called()
        service._execution_provider = lambda ids: {tid: {"state": "running", "usage_limited": True} for tid in ids}
        self.assertEqual(service.on_quota_recovered("fixture@example.com")["skipped"], "no_armable_goal")
        self.assertEqual(session.methods(), [])

    def test_queue_turn_starts_during_close_only_exact_interrupted_receipt_can_follow(self):
        from types import SimpleNamespace
        set_auto_resume(THREAD, True)
        service, session = self._service([{"thread_id": THREAD, "status": "active"}])
        state = {"turn_id": "old", "state": "ended", "usage_limited": True}
        service._execution_provider = lambda ids: {THREAD: dict(state)}
        plan = service.capture_before_switch()
        self.assertEqual(plan["limited_turns"], {THREAD: "old"})
        plan["at"] = "2026-12-17T04:06:08Z"
        start = "2026-12-17T04:06:09.435Z"
        restart = {"ok": True, "restart_confirmed": True, "launched": True,
                   "old_exited_at": "2026-12-17T04:06:10.510Z"}
        switch = SimpleNamespace(resume_context=plan, desktop_restart=restart)
        state = {"turn_id": "queued-turn", "trigger": "queue", "state": "unknown", "evidence": "rollout",
                 "reason": "writer_not_confirmed", "turn_started_at": start}
        receipt = {"state": "started", "turn_id": "queued-turn", "started_at": start, "correlation": "client_message_id"}
        result = {"owned_queue": True, "queued_id": "q", "client_message_id": "mine", "execution": receipt}
        with mock.patch.object(service, "_last_resume_by_thread", return_value={THREAD: result}):
            for obj, replacement in [(state, {"trigger": "user"}), (state, {"state": "running"}),
                                     (state, {"state": "ended"}), (result, {"owned_queue": False}),
                                     (receipt, {"correlation": "queue_turn_message"}), (receipt, {"turn_id": "later"}),
                                     (restart, {"old_exited_at": "2026-12-17T04:06:09Z"}),
                                     (restart, {"old_exited_at": None}), (result, {"cancelled": True})]:
                with self.subTest(replacement=replacement), mock.patch.dict(obj, replacement):
                    outcome = service.on_account_switched(switch)
                    self.assertEqual(outcome["skipped_goals"][0]["reason"], "registration_turn_changed")
            self.assertFalse(session.methods())
            outcome = service.on_account_switched(switch)
            self.assertEqual(outcome["thread_ids"], [THREAD])
            self._wait(service)
            self.assertEqual(session.methods().count("thread/queue/add"), 1)
            self.assertEqual(service._job["recovery_turns"], {THREAD: "queued-turn"})

    def test_multichat_watchdog_does_not_block_second_wake_on_first_confirmation(self):
        service, session = self._service([])
        service._queue_watch = mock.Mock()
        job = {"thread_ids": [THREAD, PAUSED]}
        session.request = mock.Mock(return_value={"data": [{"id": "q"}]})
        with mock.patch.object(service, "_sleep") as sleep:
            observed = {}
            self.assertFalse(service._wait_queued_delivery(session, job, THREAD, "q", report=observed))
            self.assertTrue(observed["observed"])
            sleep.assert_not_called()
            self.assertEqual(session.request.call_count, 1)

    def test_failed_restart_never_dispatches_even_a_usage_limited_goal(self):
        set_auto_resume(THREAD, True)
        service, session = self._service([{"thread_id": THREAD, "status": "usage_limited"}])
        from types import SimpleNamespace
        outcome = service.on_account_switched(SimpleNamespace(
            target_email="next@example.com", desktop_restart={"ok": False, "reason": "restart_not_confirmed"}))
        self.assertEqual(outcome["skipped"], "desktop_restart_failed")
        self.assertFalse(outcome["ok"])
        self.assertEqual(session.methods(), [])

    def test_recovery_needs_a_limited_idle_chat_and_skips_pending_queue(self):
        set_auto_resume(THREAD, True)
        service, session = self._service([{"thread_id": THREAD, "status": "active"}])
        service._execution_provider = lambda ids: {tid: {"state": "ended", "usage_limited": True} for tid in ids}
        self.assertTrue(service.quota_recovery_needed())
        with mock.patch.object(service, "_pending_by_thread", return_value={THREAD: {"pending": True}}):
            self.assertFalse(service.quota_recovery_needed())
        service._execution_provider = lambda ids: {tid: {"state": "running", "usage_limited": True} for tid in ids}
        self.assertFalse(service.quota_recovery_needed())

    def test_quota_detection_never_combines_failed_turn_with_healthy_successor(self):
        set_auto_resume(THREAD, True)
        service, _ = self._service([{"thread_id": THREAD, "status": "active"}])
        query = service._execution_provider = mock.Mock(side_effect=[
            {THREAD: {"state":"ended", "turn_id":"limited", "usage_limited":True}},
            {THREAD: {"state":"ended", "turn_id":"healthy"}},
        ])
        self.assertEqual(service.quota_recovery_signal(), ((THREAD, "limited"),))
        query.assert_called_once()
        self.assertFalse(service.quota_recovery_signal())

    def test_quota_signal_tracks_each_failed_turn_without_dispatching_or_unpausing(self):
        for tid in (THREAD, PAUSED):
            set_auto_resume(tid, True)
        service, session = self._service([{"thread_id": THREAD, "status": "active"},
                                          {"thread_id": PAUSED, "status": "active"}])
        states = {tid: {"state": "ended", "usage_limited": True, "turn_id": "failed-" + tid}
                  for tid in (THREAD, PAUSED)}
        service._execution_provider = lambda ids: {tid: dict(states[tid]) for tid in ids}
        service._pauses[PAUSED] = {"at": "fixture-pause"}
        first = service.quota_recovery_signal()
        self.assertEqual(first, ((THREAD, "failed-" + THREAD),))
        states[THREAD]["turn_id"] = "new-failed-turn"
        self.assertNotEqual(first, service.quota_recovery_signal())
        with mock.patch.object(service, "_pending_by_thread", return_value={THREAD: {"pending": True}}):
            self.assertEqual(service.quota_recovery_signal(), ())
        self.assertTrue(service.is_paused(PAUSED))
        self.assertEqual(session.methods(), [])
        os.environ["CODEX_SWITCHER_AUTO_RESUME_AFTER_SWITCH"] = "0"
        self.assertEqual(service.quota_recovery_signal(), ())

    def test_boot_restores_only_opted_in_unfinished_goals_with_their_existing_modes(self):
        goals = [{"thread_id": THREAD, "status": "active"},
                 {"thread_id": PAUSED, "status": "paused"},
                 {"thread_id": "unmarked", "status": "active"}]
        set_auto_resume(THREAD, True)
        set_auto_resume(PAUSED, True)
        service, session = self._service(goals)
        service._execution_provider = lambda ids: {tid: {"state": "unknown"} for tid in ids}
        self.assertEqual(service.startup_recovery_ids(), [THREAD])
        with mock.patch.object(service, "start", return_value={"id": "boot", "thread_ids": [THREAD]}) as start:
            outcome = service.on_startup()
        self.assertEqual(outcome["job"]["id"], "boot")
        self.assertEqual(start.call_args.kwargs["started_via"], "startup")
        self.assertEqual(start.call_args.kwargs["continuation_modes"], {THREAD: "continuous"})
        service._execution_provider = lambda ids: {tid: {"state": "running"} for tid in ids}
        self.assertEqual(service.startup_recovery_ids(), [])
        service._execution_provider = lambda ids: {tid: {"state": "unknown"} for tid in ids}
        os.environ["CODEX_SWITCHER_AUTO_RESUME_AFTER_SWITCH"] = "0"
        self.assertEqual(service.startup_recovery_ids(), [])

    def test_boot_preserves_an_unfinished_single_turn_and_respects_a_durable_pause(self):
        set_auto_resume(THREAD, True)
        service, session = self._service([{"thread_id": THREAD, "status": "paused"}])
        service._modes[THREAD] = "once"
        service._execution_provider = lambda ids: {tid: {"state": "ended", "usage_limited": True} for tid in ids}
        with mock.patch.object(service, "_last_resume_by_thread", return_value={
            THREAD: {"continue_once": True, "execution": {"state": "failed"}}}):
            self.assertEqual(service.startup_recovery_ids(), [THREAD])
            with mock.patch.object(service, "start", return_value={"id": "boot", "thread_ids": [THREAD]}) as start:
                service.on_startup()
            self.assertEqual(start.call_args.kwargs["continuation_modes"], {THREAD: "once"})
            service._pauses[THREAD] = {"at": "2026-11-04T00:00:00Z"}
            self.assertEqual(service.startup_recovery_ids(), [])

    def test_boot_restores_opted_in_codex_paused_goal_but_never_switcher_paused(self):
        for tid in (THREAD, PAUSED):
            set_auto_resume(tid, True)
        stamp = 1794844098
        goals = [{"thread_id": tid, "status": "paused", "updated_at": "2026-11-16T15:48:18Z"}
                 for tid in (THREAD, PAUSED)]
        session = FakeSession(goal_status="paused")
        request = session.request
        def timed_request(method, params=None, timeout=30):
            result = request(method, params, timeout)
            if method == "thread/goal/get":
                result["goal"]["updatedAt"] = stamp
            return result
        session.request = timed_request
        service, _ = self._service(goals, session)
        service._execution_provider = lambda ids: {tid: {"state": "interrupted"} for tid in ids}
        service._pauses[PAUSED] = {"at": "fixture-pause"}
        plan = service.startup_recovery_plan()
        self.assertEqual(plan["thread_ids"], [THREAD])
        self.assertEqual(plan["paused_goals"], {THREAD: stamp})
        self.assertEqual(plan["skipped"][0]["reason"], "paused_in_switcher")
        service.on_startup()
        job = self._wait(service)
        self.assertEqual(job["state"], "done")
        self.assertEqual(job["results"][0]["status_after"], "active")
        self.assertEqual(session.methods().count("thread/queue/add"), 1)

    def test_a_new_codex_stop_after_boot_selection_is_not_overridden(self):
        set_auto_resume(THREAD, True)
        session = FakeSession(goal_status="paused")
        request = session.request
        def timed_request(method, params=None, timeout=30):
            result = request(method, params, timeout)
            if method == "thread/goal/get":
                result["goal"]["updatedAt"] = 1794844100
            return result
        session.request = timed_request
        service, _ = self._service([{"thread_id": THREAD, "status": "paused", "updated_at": "2026-11-16T15:48:18Z"}], session)
        service._execution_provider = lambda ids: {}
        service.on_startup()
        job = self._wait(service)
        self.assertEqual(job["results"][0]["error"], "state_changed_before_dispatch")
        self.assertNotIn("thread/goal/set", session.methods())
        self.assertNotIn("thread/queue/add", session.methods())

    def test_boot_plan_explains_unfinished_single_turn_and_terminal_states(self):
        goals = []
        for tid, status in ((THREAD, "complete"), (PAUSED, "paused"), ("budget", "budget_limited"), ("blocked", "blocked")):
            set_auto_resume(tid, True)
            goals.append({"thread_id": tid, "status": status, "updated_at": "2026-11-16T15:48:18Z"})
        service, _ = self._service(goals)
        service._execution_provider = lambda ids: {}
        service._modes[PAUSED] = "once"
        plan = service.startup_recovery_plan()
        self.assertEqual(plan["thread_ids"], [])
        self.assertEqual({row["thread_id"]: row["reason"] for row in plan["skipped"]},
                         {THREAD: "complete", PAUSED: "single_turn_finished", "budget": "budget_limited", "blocked": "blocked"})

    def test_switch_does_not_revive_paused_or_merely_active_goals(self):
        for status in ("paused", "active", "complete", "blocked"):
            with self.subTest(status=status):
                set_auto_resume(THREAD, True)
                service, session = self._service([{"thread_id": THREAD, "status": status}])
                outcome = service.on_account_switched(mock.Mock(target_email="x@y"))
                self.assertEqual(outcome["skipped"], "no_armable_goal")
                self.assertEqual(session.calls, [])

    def test_switch_cancels_the_stale_job_then_resumes(self):
        """A job left over from the previous account must not block the new one.

        Its app-server still holds the old token and the thread writer locks
        the re-launched desktop app needs, so the switch cancels it and re-arms
        the goals with the fresh account instead of skipping with job_running.
        """
        set_auto_resume(THREAD, True)
        goals = [{"thread_id": THREAD, "status": "usage_limited"}]
        created = []

        def factory():
            if not created:
                session = StuckSession()
            else:
                session = FakeSession(
                    goal_status="usageLimited",
                    final_status="complete",
                    notifications=[
                        {"method": "turn/started", "params": {"threadId": THREAD}},
                        {"method": "turn/completed", "params": {"threadId": THREAD}},
                    ],
                )
            created.append(session)
            return session

        service = GoalResumeService(
            session_factory=factory,
            goals_provider=lambda: list(goals),
            history_path=self.root / "goal-resume-history.jsonl",
            desktop_client=NullDesktop(),
            sessions_provider=lambda **kwargs: {
                "total": 0,
                "pinned": [],
                "projects": [],
                "recent": [],
                "counts": {},
            },
        )
        service.start([THREAD], dry_run=False, confirm=True)
        deadline = time.time() + 5.0
        while time.time() < deadline and service._session is None:
            time.sleep(0.01)
        self.assertIsNotNone(service._session)
        self.assertTrue(service.running())
        stale_job = service.status()["job"]["id"]

        outcome = service.on_account_switched(
            mock.Mock(target_email="next@example.com")
        )
        self.assertTrue(outcome["ok"])
        self.assertTrue(outcome["cancelled_stale_job"])
        self.assertEqual(outcome["thread_ids"], [THREAD])
        job = self._wait(service)
        self.assertEqual(len(created), 2)
        self.assertTrue(created[0].closed)
        self.assertEqual(job["state"], "done")
        self.assertNotEqual(job["id"], stale_job)
        self.assertEqual(job["thread_ids"], [THREAD])
        self.assertEqual(job["results"][0]["started_via"], "switch:next@example.com")

    def test_switch_cancels_the_stale_job_even_after_recovery_is_disabled(self):
        """Switching invalidates a running job even after recovery is disabled.

        The app-server behind it still sends the previous account's token, so
        letting it run only burns the old quota and keeps the writer locks.
        """
        goals = [{"thread_id": THREAD, "status": "usage_limited"}]
        session = StuckSession()
        service = GoalResumeService(
            session_factory=lambda: session,
            goals_provider=lambda: list(goals),
            history_path=self.root / "goal-resume-history.jsonl",
            desktop_client=NullDesktop(),
            sessions_provider=lambda **kwargs: {
                "total": 0,
                "pinned": [],
                "projects": [],
                "recent": [],
                "counts": {},
            },
        )
        service.start([THREAD], dry_run=False, confirm=True)
        deadline = time.time() + 5.0
        while time.time() < deadline and service._session is None:
            time.sleep(0.01)
        self.assertIsNotNone(service._session)
        self.assertTrue(service.running())

        set_auto_resume(THREAD, False)
        outcome = service.on_account_switched(mock.Mock(target_email="next@example.com"))
        self.assertEqual(outcome["skipped"], "no_marked_goal")
        self.assertTrue(outcome["cancelled_stale_job"])
        self.assertTrue(session.closed)
        self.assertFalse(service.running())

    def test_nothing_marked_means_no_job(self):
        goals = [{"thread_id": THREAD, "status": "usage_limited"}]
        service, session = self._service(goals)
        outcome = service.on_account_switched(mock.Mock(target_email="x@y"))
        self.assertEqual(outcome["skipped"], "no_marked_goal")
        self.assertFalse(outcome["cancelled_stale_job"])
        self.assertEqual(service.auto_resume_status()["last"]["skipped"], "no_marked_goal")
        self.assertIsNone(service.status()["job"])
        self.assertEqual(session.methods(), [])

    def test_finished_goals_are_reported_as_skipped(self):
        set_auto_resume(THREAD, True)
        goals = [{"thread_id": THREAD, "status": "complete"}]
        service, _ = self._service(goals)
        outcome = service.on_account_switched(mock.Mock(target_email="x@y"))
        self.assertTrue(outcome["ok"])
        self.assertEqual(outcome["skipped"], "no_armable_goal")
        self.assertEqual(outcome["skipped_goals"][0]["status"], "complete")
        self.assertIsNone(service.status()["job"])

    def test_master_switch_off_disables_auto_resume(self):
        os.environ["CODEX_SWITCHER_AUTO_RESUME_AFTER_SWITCH"] = "0"
        set_auto_resume(THREAD, True)
        goals = [{"thread_id": THREAD, "status": "usage_limited"}]
        service, _ = self._service(goals)
        outcome = service.on_account_switched(mock.Mock(target_email="x@y"))
        self.assertEqual(outcome["skipped"], "auto_resume_disabled")
        self.assertFalse(outcome["cancelled_stale_job"])
        self.assertEqual(service.auto_resume_status()["last"]["skipped"], "auto_resume_disabled")

    def test_switch_stops_old_job_when_auto_resume_is_disabled(self):
        os.environ["CODEX_SWITCHER_AUTO_RESUME_AFTER_SWITCH"] = "0"
        session = StuckSession()
        service, _ = self._service([], session=session)
        service.start([THREAD], dry_run=False, confirm=True)
        deadline = time.time() + 5.0
        while time.time() < deadline and service._session is None:
            time.sleep(0.01)
        self.assertIsNotNone(service._session)
        outcome = service.on_account_switched(mock.Mock(target_email="next@example.com"))
        try:
            self.assertTrue(outcome["cancelled_stale_job"])
            self.assertEqual(outcome["skipped"], "auto_resume_disabled")
            self.assertTrue(session.closed)
            self.assertFalse(service.running())
        finally:
            service.cancel()
            if service._thread:
                service._thread.join(timeout=2)

    def test_legacy_feature_flag_does_not_override_explicit_auto_opt_in(self):
        os.environ["CODEX_SWITCHER_ENABLE_GOAL_RESUME"] = "0"
        set_auto_resume(THREAD, True)
        service, _ = self._service([{"thread_id": THREAD, "status": "usage_limited"}])
        outcome = service.on_account_switched(mock.Mock(target_email="x@y"))
        self.assertEqual(outcome["thread_ids"], [THREAD])
        self._wait(service)


class AutoResumeApiTests(AutoResumeEnv):
    def setUp(self):
        super().setUp()
        self.auth = self.root / "auth.json"
        fake_auth_file(self.auth)
        self.store = AccountStore(self.root / "accounts.sqlite3")
        self.addCleanup(self.store.close)
        self.session = FakeSession(
            goal_status="usageLimited",
            final_status="complete",
            notifications=[
                {"method": "turn/started", "params": {"threadId": THREAD}},
                {"method": "turn/completed", "params": {"threadId": THREAD}},
            ],
        )
        self.goals = [{"thread_id": THREAD, "status": "usage_limited"}]
        self.service = GoalResumeService(
            session_factory=lambda: self.session,
            goals_provider=lambda: list(self.goals),
            history_path=self.root / "goal-resume-history.jsonl",
            desktop_client=NullDesktop(),
            sessions_provider=lambda **kwargs: {
                "total": 0,
                "pinned": [],
                "projects": [],
                "recent": [],
                "counts": {},
            },
        )
        self.port = free_port()
        self.base = f"http://127.0.0.1:{self.port}"
        self.server = create_server(
            self.store,
            self.auth,
            "127.0.0.1",
            self.port,
            goal_resume=self.service,
        )
        self.addCleanup(self._stop)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        for _ in range(100):
            try:
                self.request("GET", "/api/health")
                break
            except Exception:
                time.sleep(0.05)

    def _stop(self):
        self.server.shutdown()
        self.server.server_close()

    def request(self, method, path, payload=None):
        import urllib.request

        data = json.dumps(payload).encode("utf-8") if payload is not None else None
        req = urllib.request.Request(
            self.base + path, data=data, method=method
        )
        if data is not None:
            req.add_header("Content-Type", "application/json")
        with urllib.request.urlopen(req, timeout=5) as resp:
            return json.loads(resp.read().decode("utf-8"))

    def test_goals_payload_exposes_auto_resume(self):
        state = self.request("GET", "/api/goals")
        self.assertEqual(
            state["auto_resume"],
            {"enabled": True, "thread_ids": [], "last": None},
        )

    def test_toggle_endpoint_round_trip(self):
        payload = self.request(
            "POST", "/api/goals/auto-resume", {"thread_id": THREAD, "enabled": True}
        )
        self.assertEqual(payload["thread_ids"], [THREAD])
        self.assertEqual(
            self.request("GET", "/api/goals")["auto_resume"]["thread_ids"], [THREAD]
        )
        payload = self.request(
            "POST", "/api/goals/auto-resume", {"thread_id": THREAD, "enabled": False}
        )
        self.assertEqual(payload["thread_ids"], [])

    def test_toggle_endpoint_requires_thread(self):
        import urllib.error

        with self.assertRaises(urllib.error.HTTPError) as ctx:
            self.request("POST", "/api/goals/auto-resume", {"enabled": True})
        self.assertEqual(ctx.exception.code, 400)

    def test_server_wires_the_switch_hook(self):
        manager = getattr(self.server, "switch_manager", None)
        if manager is None:  # server keeps it on the handler factory
            self.skipTest("switch manager not exposed")
        self.assertEqual(manager.on_switched, self.service.on_account_switched)
        self.assertEqual(self.server.auto_switch.quota_recovery_signal, self.service.quota_recovery_signal)


if __name__ == "__main__":
    unittest.main()
