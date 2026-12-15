"""Recycle bin, orphaned outgoing identities and stale-client regression tests."""
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import Mock, call, patch

import test_api as fixtures
from test_workspace_store import auth
from codex_switcher import dpapi
from codex_switcher.auto_switch import AutoSwitchMonitor
from codex_switcher.store import AccountStore, InvalidProfileError
from codex_switcher.switcher import SwitchError, SwitchManager, read_backup
from codex_switcher.trash import TABLES, TrashConflict


EMAIL = "member@example.com"


class TrashTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.path = self.root / "pool.sqlite3"
        self.store = AccountStore(self.path)
        self.addCleanup(lambda: self.store.close())
        self.store.upsert({"email": EMAIL, "password": "fake-password", "tags": "dev", "note": "note", "priority": 42})
        self.a = self.store.save_auth_snapshot(EMAIL, auth())
        self.b = self.store.save_auth_snapshot(EMAIL, auth(workspace="other"))
        self.store.update_auth_profile(self.b, disabled=True, workspace_name="Example team", priority=37)
        for ref in (self.a, self.b):
            self.store.record_quota_sample(ref, {"ok": True, "primary_window": {"used_percent": 42}})

    def reopen(self):
        self.store.close()
        self.store = AccountStore(self.path)

    def test_round_trip_preserves_ciphertext_aliases_settings_and_history(self):
        old = self.store.save_auth_snapshot(EMAIL, auth(workspace="legacy", user=None))
        new = self.store.save_auth_snapshot(EMAIL, auth(workspace="legacy"))
        self.store.update_account(EMAIL, disabled=True)
        before = self.store.get(EMAIL)
        self.store.stage_totp(EMAIL, "pending-only")
        with patch.object(dpapi, "unprotect", side_effect=AssertionError("archive must not decrypt")):
            moved = self.store.delete(EMAIL.upper())
            self.assertEqual(moved["samples"], 2)
            self.assertEqual(self.store.count(), 0)
            self.assertEqual(self.store.list_auth_snapshots(), [])
            self.assertIsNone(self.store.get_secret(EMAIL))
            self.assertIsNone(self.store.resolve_auth_profile(old))
            entry, = self.store.list_trash()
            self.assertEqual(entry["profile_count"], 3)
            self.assertNotIn("secret", json.dumps(entry))
            self.assertNotIn("blob", json.dumps(entry))
            self.reopen()
            self.assertTrue(self.store.restore_trash(moved["trash_id"]))
        self.assertEqual(self.store.get(EMAIL), before)
        self.assertEqual(self.store.get_secret(EMAIL)["password"], "fake-password")
        self.assertIsNone(self.store.pending_totp(EMAIL))
        self.assertEqual(self.store.resolve_auth_profile(old)["profile_id"], new)
        self.assertEqual(self.store.get_auth_snapshot(self.a), auth())
        self.assertEqual(self.store.get_auth_snapshot(self.b), auth(workspace="other"))
        self.assertEqual(len(self.store.quota_history(self.b)), 1)
        self.assertEqual(self.store.trash_count(), 0)
        self.assertFalse(self.store.restore_trash(moved["trash_id"]))

    def test_independent_workspace_requires_parent_and_preserves_siblings(self):
        item = self.store.delete_auth_profile(self.b)["trash_id"]
        self.assertEqual(self.store.list_trash()[0]["workspace_name"], "Example team")
        self.assertEqual(self.store.get(EMAIL)["profile_count"], 1)
        self.assertEqual(len(self.store.quota_history(self.a)), 1)
        self.assertFalse(self.store.quota_history(self.b))
        parent = self.store.delete(EMAIL)["trash_id"]
        with self.assertRaises(TrashConflict):
            self.store.restore_trash(item)
        self.assertEqual(self.store.trash_count(), 2)
        self.store.restore_trash(parent)
        self.store.restore_trash(item)
        self.assertEqual(self.store.get(EMAIL)["profile_count"], 2)
        self.assertTrue(self.store.resolve_auth_profile(self.b)["disabled"])
        self.assertEqual(len(self.store.quota_history(self.b)), 1)

    def test_restore_does_not_overwrite_new_authorization(self):
        item = self.store.delete_auth_profile(self.a)["trash_id"]
        updated = auth(last_refresh="fresh")
        self.store.save_auth_snapshot(EMAIL, updated)
        with self.assertRaises(TrashConflict):
            self.store.restore_trash(item)
        self.assertEqual(self.store.get_auth_snapshot(self.a), updated)
        self.assertEqual(self.store.trash_count(), 1)

    def test_purge_is_scoped_to_one_version(self):
        first = self.store.delete(EMAIL)["trash_id"]
        self.store.upsert({"email": EMAIL, "password": "another-fixture"})
        with self.assertRaises(TrashConflict):
            self.store.restore_trash(first)
        second = self.store.delete(EMAIL)["trash_id"]
        self.assertNotEqual(first, second)
        self.assertTrue(self.store.purge_trash(first))
        self.assertFalse(self.store.purge_trash(first))
        for table in TABLES:
            self.assertIsNone(self.store._conn.execute(
                f"SELECT 1 FROM trash_{table} WHERE trash_id=?", (first,)).fetchone())
        self.assertTrue(self.store.restore_trash(second))
        self.assertEqual(self.store.get_secret(EMAIL)["password"], "another-fixture")
        self.assertEqual(self.store.list_auth_snapshots(), [])

    def test_partial_archive_and_restore_are_rolled_back(self):
        db = self.store._conn
        db.execute("CREATE TRIGGER fail_move BEFORE INSERT ON trash_quota_samples "
                   "BEGIN SELECT RAISE(ABORT, 'fixture'); END")
        with self.assertRaises(sqlite3.IntegrityError):
            self.store.delete(EMAIL)
        self.assertEqual(self.store.trash_count(), 0)
        self.assertEqual(self.store.get(EMAIL)["profile_count"], 2)
        db.execute("DROP TRIGGER fail_move")
        item = self.store.delete(EMAIL)["trash_id"]
        db.execute("CREATE TRIGGER fail_restore BEFORE INSERT ON quota_samples "
                   "BEGIN SELECT RAISE(ABORT, 'fixture'); END")
        with self.assertRaises(TrashConflict):
            self.store.restore_trash(item)
        self.assertIsNone(self.store.get(EMAIL))
        self.assertEqual(self.store.list_auth_snapshots(), [])
        self.assertEqual(self.store.trash_count(), 1)

    def test_legacy_orphans_are_quarantined_once_and_can_be_recovered(self):
        with self.store._conn as db:
            db.execute("DELETE FROM accounts")
            db.execute("DELETE FROM store_migrations WHERE name='account_trash_v1'")
        self.reopen()
        self.reopen()
        self.assertFalse(self.store.list_auth_snapshots())
        entry, = self.store.list_trash()
        self.assertEqual(entry["kind"], "legacy")
        self.assertEqual(entry["profile_count"], 2)
        self.store.restore_trash(entry["trash_id"])
        self.assertFalse(self.store.get(EMAIL)["has_password"])
        self.assertEqual(self.store.get_auth_snapshot(self.a), auth())
        self.assertEqual(len(self.store.quota_history(self.b)), 1)

    def manager(self):
        live = self.root / "auth.json"
        live.write_bytes(auth(last_refresh="live"))
        return SwitchManager(self.store, live, self.root / "backups", enabled=lambda: True)

    def test_deleted_current_is_not_saved_again_after_switch(self):
        manager = self.manager()
        self.store.delete(EMAIL)
        self.store.upsert({"email": "next@example.com"})
        target = self.store.save_auth_snapshot("next@example.com", auth(email="next@example.com", user="two"))
        result = manager.switch_to(target, confirm=True, restart_desktop=False)
        self.assertEqual(read_backup(Path(result.backup_path)), auth(last_refresh="live"))
        self.assertIsNone(self.store.get(EMAIL))
        self.assertFalse(self.store.has_auth_snapshot(self.a))
        self.assertEqual([x["profile_id"] for x in manager.list_targets()], [target])
        with self.assertRaises(InvalidProfileError):
            self.store.save_auth_snapshot(EMAIL, auth(), require_account=True)

    def test_deleted_current_workspace_stays_removed_on_same_email_switch(self):
        manager = self.manager()
        self.store.delete_auth_profile(self.a)
        manager.switch_to(self.b, confirm=True, restart_desktop=False)
        self.assertFalse(self.store.has_auth_snapshot(self.a))
        self.assertEqual(len(manager.list_targets()), 1)

    def test_known_outgoing_workspace_still_refreshes(self):
        manager = self.manager()
        manager.switch_to(self.b, confirm=True, restart_desktop=False)
        self.assertEqual(self.store.get_auth_snapshot(self.a), auth(last_refresh="live"))

    def test_out_of_pool_profile_is_not_selectable_or_probed(self):
        manager = self.manager()
        orphan = self.store.save_auth_snapshot("missing@example.com", auth(email="missing@example.com", user="stray"))
        self.assertNotIn(orphan, [s["profile_id"] for s in manager.list_targets()])
        with self.assertRaises(SwitchError) as error:
            manager.switch_to(orphan, confirm=True)
        self.assertEqual(error.exception.code, "snapshot_not_found")
        self.assertEqual(manager.auth_path.read_bytes(), auth(last_refresh="live"))
        quota = Mock()
        monitor = AutoSwitchMonitor(self.store, manager, quota, enabled=lambda: True,
                                    reset_enabled=lambda: False, log_path=self.root / "monitor.log")
        self.assertIsNone(monitor._choose_candidate(self.a, 1000))
        quota.for_email.assert_not_called()


class TrashApiTests(unittest.TestCase):
    setUp = fixtures.ApiTests.setUp
    tearDown = fixtures.ApiTests.tearDown
    request = fixtures.ApiTests.request
    path = "/api/accounts/trash"

    def remove(self):
        self.store.upsert({"email": EMAIL, "password": "fixture-private"})
        self.store.save_auth_snapshot(EMAIL, auth())
        status, _, data = self.request("POST", "/api/accounts/delete", {"confirm": True, "email": EMAIL})
        self.assertEqual(status, 200, data)
        return data["deleted"]["trash_id"]

    def test_local_listing_and_restore(self):
        self.quota_service.invalidate = Mock(wraps=self.quota_service.invalidate)
        item = self.remove()
        self.assertEqual(self.request("GET", "/api/accounts")[2]["trash_count"], 1)
        status, headers, data = self.request("GET", self.path)
        self.assertEqual(status, 200)
        self.assertNotIn("Access-Control-Allow-Origin", headers)
        self.assertEqual(headers["Cache-Control"], "no-store")
        self.assertEqual(data["items"][0]["trash_id"], item)
        self.assertFalse(any(s in json.dumps(data) for s in ["fixture-private", "private-fixture", "secret_blob", "auth_blob"]))
        self.assertFalse(self.request("GET", "/api/snapshots")[2]["snapshots"])
        self.assertEqual(self.request("POST", self.path + "/restore", {"trash_id": item})[0], 400)
        self.assertEqual(self.request("POST", self.path + "/restore", {"confirm": True, "trash_id": item})[0], 200)
        self.assertEqual(self.request("GET", "/api/accounts")[2]["trash_count"], 0)
        self.assertEqual(len(self.request("GET", "/api/snapshots")[2]["snapshots"]), 1)
        self.assertEqual(self.quota_service.invalidated, 2)
        self.assertEqual(self.quota_service.invalidate.call_args_list, [call(EMAIL), call(EMAIL)])

    def test_permanent_delete_requires_confirmation_and_cannot_be_replayed(self):
        item = self.remove()
        payload = {"trash_id": item, "confirm": True}
        self.assertEqual(self.request("POST", self.path + "/purge", {"trash_id": item})[0], 400)
        for path in ("", "/restore", "/purge"):
            method = "POST" if path else "GET"
            result = self.request(method, self.path + path, payload if path else None, headers={"Origin": "https://example.org"})
            self.assertEqual(result[0], 403)
        self.assertEqual(self.request("POST", self.path + "/purge", payload)[0], 200)
        self.assertEqual(self.request("POST", self.path + "/restore", payload)[0], 404)
        self.assertEqual(self.store.trash_count(), 0)

    def test_busy_switch_or_login_does_not_remove_a_record(self):
        self.store.upsert({"email": EMAIL})
        post = lambda: self.request("POST", "/api/accounts/delete", {"confirm": True, "email": EMAIL})
        with self.server.switch_manager.exclusive_change():
            self.assertEqual(post()[0], 409)
        with patch.object(self.server.login_manager, "queue_info", return_value=[{"email": EMAIL}]):
            self.assertEqual(post()[0], 409)
        self.assertEqual(self.store.count(), 1)
        self.assertEqual(self.store.trash_count(), 0)
