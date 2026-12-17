"""Model-specific reasoning controls never create a turn or write global defaults."""
import sqlite3
import tempfile
import threading
import unittest
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from codex_switcher.desktop_ipc import DesktopIpcError
from codex_switcher.model_access import thread_models, thread_settings
from codex_switcher.task_workspace import TaskError, TaskWorkspace

OPTIONS = {"id": "alpha", "efforts": ["low", "high", "persistent"], "default_effort": "low"}
OTHER = {"id": "beta", "efforts": ["low", "high"], "default_effort": "high"}


class EffortTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.current = {"state": "running", "turn_id": "one"}
        self.owner = mock.Mock()
        self.live = {"model": "alpha", "effort": "high"}
        self.owner.read_model_settings.side_effect = lambda tid: self.live.copy()
        self.owner.update_settings.side_effect = lambda tid, **changes: self.live.update(changes)
        self.session = mock.Mock()
        self.factory = mock.Mock(return_value=self.session)
        self.service = SimpleNamespace(_history_path=self.root / "history",
            _desktop_control=self.owner, _control_lock=threading.RLock(), _session_factory=self.factory,
            _execution_provider=lambda ids: {"chat": self.current}, _visible_ids=lambda: {"chat"},
            enabled=lambda: True, running=lambda: False)
        self.workspace = TaskWorkspace(self.service)
        self.workspace.catalog = (float("inf"), {"models": [OPTIONS, OTHER]})
        self.data = {"thread_id": "chat", "confirm": True}
        for name, value in [("thread_archived", False), ("held_thread_ids", set()),
                            ("thread_settings", {"chat": self.live})]:
            patch = mock.patch("codex_switcher.task_workspace." + name, return_value=value)
            patch.start()
            self.addCleanup(patch.stop)

    def write(self, value, model="alpha"):
        return self.workspace.write("model", dict(self.data, effort=value, expected_model=model))

    def test_model_specific_catalog_preserves_future_ids_and_excludes_hidden_models(self):
        self.session.request.return_value = {"data": [
            {"model": "alpha", "defaultReasoningEffort": "low", "supportedReasoningEfforts": [
                {"reasoningEffort": "low"}, {"reasoningEffort": "persistent"},
                {"reasoningEffort": "future-2"}, "low", None, {}, "<script>"]},
            {"model": "beta", "hidden": True}, {"model": "old"}]}
        result = self.workspace.models(force=True)
        self.assertEqual(result["models"][0]["efforts"], ["low", "persistent", "future-2"])
        self.assertEqual(result["models"][0]["default_effort"], "low")
        self.assertEqual(result["models"][1]["efforts"], [])
        self.assertEqual(len(result["models"]), 2)
        self.assertEqual(result, self.workspace.models())
        self.factory.assert_called_once()

    def test_independent_effort_and_restore_original_across_restarts(self):
        self.write("persistent")
        self.write("low")
        self.workspace = TaskWorkspace(self.service)
        self.workspace.catalog = (float("inf"), {"models": [OPTIONS]})
        self.write("")
        self.assertEqual(self.owner.update_settings.call_args_list, [
            mock.call("chat", effort=v) for v in ("persistent", "low", "high")])
        self.assertEqual(self.workspace.preference("chat"), {})
        self.factory.assert_not_called()

    def test_follow_restores_model_default_when_codex_did_not_record_effort(self):
        self.live["effort"] = None
        self.write("persistent")
        self.write("")
        self.assertEqual(self.live["effort"], "low")

    def test_later_manual_choice_wins_on_reset(self):
        self.write("persistent")
        self.live["effort"] = "low"
        self.write("")
        self.assertEqual(self.live["effort"], "low")
        self.assertEqual(self.owner.update_settings.call_count, 1)

    def test_stale_model_invalid_values_and_combined_request_are_rejected(self):
        for effort in [None, True, [], "very-high", "x" * 65]:
            with self.subTest(effort=effort), self.assertRaises(TaskError):
                self.write(effort)
        with self.assertRaisesRegex(TaskError, "模型已变化"):
            self.write("low", "beta")
        with self.assertRaises(TaskError):
            self.workspace.write("model", dict(self.data, model="beta", effort="high"))
        self.owner.update_settings.assert_not_called()
        self.assertFalse(self.workspace.preference("chat"))

    def test_unconfirmed_write_is_never_saved_or_retried(self):
        self.owner.update_settings.side_effect = None
        with self.assertRaisesRegex(TaskError, "未确认"):
            self.write("persistent")
        self.owner.update_settings.assert_called_once()
        self.assertFalse(self.workspace.preference("chat"))
        self.factory.assert_not_called()

    def test_model_change_resets_an_incompatible_level_in_one_write(self):
        self.write("persistent")
        result = self.workspace.write("model", dict(self.data, model="beta"))
        self.assertTrue(result["effort_reset"])
        self.owner.update_settings.assert_called_with("chat", model="beta", effort="high")
        self.assertIsNone(self.workspace.preference("chat").get("effort"))

    def test_owner_offline_saves_intent_only_then_applies_once(self):
        self.owner.read_model_settings.side_effect = DesktopIpcError("unavailable")
        result = self.write("persistent")
        self.assertEqual(result["state"], "deferred")
        self.assertNotIn("effort", self.workspace.preference("chat"))
        self.factory.assert_not_called()
        self.owner.read_model_settings.side_effect = lambda tid: self.live.copy()
        self.workspace.apply_pending_effort("chat")
        self.workspace.apply_pending_effort("chat")
        self.assertNotIn("pending_effort", self.workspace.preference("chat"))
        self.assertEqual(self.workspace.preference("chat")["effort"], "persistent")
        self.owner.update_settings.assert_called_once_with("chat", effort="persistent")

    def test_pending_can_be_cancelled_and_will_not_overwrite_later_desktop_change(self):
        self.owner.read_model_settings.side_effect = DesktopIpcError("unavailable")
        self.write("persistent")
        self.write("")
        self.assertNotIn("pending_effort", self.workspace.preference("chat"))
        self.write("persistent")
        self.owner.read_model_settings.side_effect = lambda tid: self.live.copy()
        self.live["effort"] = "low"
        self.workspace.apply_pending_effort("chat")
        self.owner.update_settings.assert_not_called()
        self.assertFalse(self.workspace.preference("chat"))

    def test_idle_fallback_checks_identity_and_reads_back_exact_setting(self):
        self.current["state"] = "ended"
        self.owner.read_model_settings.side_effect = DesktopIpcError("unavailable")
        self.session.request.side_effect = [
            {"data": []}, {"goal": None},
            {"thread": {"id": "chat"}, "model": "alpha", "reasoningEffort": "high"}, {},
            {"thread": {"id": "chat", "model": "alpha", "reasoningEffort": "persistent"}}]
        self.write("persistent")
        self.assertEqual([c.args[0] for c in self.session.request.call_args_list],
                         ["thread/queue/list", "thread/goal/get", "thread/resume",
                          "thread/settings/update", "thread/read"])
        self.assertEqual(self.session.request.call_args_list[3].args[1], {"threadId": "chat", "effort": "persistent"})
        self.session.close.assert_called_once()

    def test_never_resume_a_queued_or_target_driven_chat_to_change_effort(self):
        self.current["state"] = "ended"
        self.owner.read_model_settings.side_effect = DesktopIpcError("unavailable")
        for queue, goal in (([{"id": "waiting"}], None), ([], {"status": "active"})):
            self.session.request.side_effect = [{"data": queue}, {"goal": goal}]
            self.assertEqual(self.write("low")["state"], "deferred")
        self.assertFalse(any(c.args[0] == "thread/resume" for c in self.session.request.call_args_list))

    def test_account_change_discards_slow_catalog(self):
        def switch_during_read(*args, **kwargs):
            self.workspace.invalidate_models()
            return {"data": [{"id": "previous"}]}
        self.session.request.side_effect = switch_during_read
        with self.assertRaisesRegex(TaskError, "账号已变化"):
            self.workspace.models(force=True)
        self.assertIsNone(self.workspace.catalog)
        self.session.request.side_effect = None
        self.session.request.return_value = {"data": [{"id": "after"}]}
        self.assertEqual(self.workspace.models()["models"][0]["id"], "after")

    def test_cancel_pending_only_keeps_confirmed_override_and_checks_identity(self):
        self.write("low")
        self.owner.read_model_settings.side_effect = DesktopIpcError("unavailable")
        self.write("persistent")
        with self.assertRaises(TaskError):
            self.workspace.write("model", dict(self.data, cancel_pending_effort="low", expected_model="alpha"))
        self.assertTrue(self.workspace.preference("chat").get("pending_effort"))
        self.workspace.write("model", dict(self.data, cancel_pending_effort="persistent", expected_model="alpha"))
        self.assertEqual(self.workspace.preference("chat"), {"effort": "low", "previous_effort": "high"})
        self.owner.update_settings.assert_called_once_with("chat", effort="low")

    def test_does_not_write_when_owner_changes_between_resume_and_update(self):
        self.current["state"] = "ended"
        self.owner.read_model_settings.side_effect = DesktopIpcError("unavailable")
        def request(method, params, **kwargs):
            if method == "thread/resume":
                self.current.update(state="running", turn_id="other")
                return {"thread": {"id": "chat"}, "model": "alpha"}
            return {"data": [], "goal": None}
        self.session.request.side_effect = request
        with self.assertRaisesRegex(TaskError, "状态已变化"):
            self.write("persistent")
        self.assertFalse(self.workspace.preference("chat"))
        self.assertEqual(self.session.request.call_count, 3)

    def test_schema_compatibility(self):
        path = self.root / "state.sqlite"
        with closing(sqlite3.connect(path)) as db, mock.patch(
                "codex_switcher.config.state_db_path", return_value=path):
            db.executescript("CREATE TABLE threads(id TEXT,model TEXT);INSERT INTO threads VALUES('chat','alpha');")
            self.assertEqual(thread_models(["chat"]), {"chat": "alpha"})
            self.assertIsNone(thread_settings(["chat"])["chat"]["effort"])
            db.executescript("ALTER TABLE threads ADD COLUMN reasoning_effort TEXT DEFAULT 'persistent';")
            self.assertEqual(thread_settings(["chat"])["chat"]["effort"], "persistent")
