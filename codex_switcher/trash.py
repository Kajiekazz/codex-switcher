"""Transactional, local recycle bin for account and workspace records.

The archive tables hold the same DPAPI ciphertext as their live counterparts.
Moving records never reads credentials into Python. All operations run inside
the account store's lock and transaction.
"""
from __future__ import annotations

import sqlite3
import uuid

from . import dpapi
from .accounts import mask_email


# Aliases must move before the profiles their selection depends on.
TABLES = ("accounts", "auth_profile_aliases", "auth_profiles", "quota_samples")


class TrashConflict(ValueError):
    """A restore would overwrite a live record or lacks its parent account."""


def initialize(db: sqlite3.Connection) -> None:
    db.execute("""
        CREATE TABLE IF NOT EXISTS account_trash (
            trash_id TEXT PRIMARY KEY,
            kind TEXT NOT NULL,
            email TEXT NOT NULL COLLATE NOCASE,
            deleted_at TEXT NOT NULL,
            profile_count INTEGER NOT NULL,
            workspace_name TEXT,
            plan TEXT
        )
    """)
    for table in TABLES:
        # No uniqueness constraints in the archive: deleting a reimported
        # address creates an independent, separately restorable version.
        db.execute(f"CREATE TABLE IF NOT EXISTS trash_{table} AS "
                   f"SELECT '' AS trash_id, * FROM {table} WHERE 0")
        db.execute(f"CREATE INDEX IF NOT EXISTS idx_trash_{table} ON trash_{table}(trash_id)")
        archived = {r["name"] for r in db.execute(f"PRAGMA table_info(trash_{table})")}
        for col in db.execute(f"PRAGMA table_info({table})").fetchall():
            if col["name"] not in archived:
                # Upgrades can add columns to the live tables.
                default = col["dflt_value"]
                suffix = "" if default is None else f" DEFAULT {default}"
                db.execute(f'ALTER TABLE trash_{table} ADD COLUMN "{col["name"]}" {col["type"]}{suffix}')


def _columns(db, table):
    return ",".join(f'"{r["name"]}"' for r in db.execute(f"PRAGMA table_info({table})"))


def move(db, email: str, now: str, *, profile_id=None, legacy=False) -> dict:
    if profile_id:
        where, ref = "profile_id=?", profile_id
        kind = "profile"
    else:
        where, ref = "email=? COLLATE NOCASE", email
        kind = "legacy" if legacy else "account"
    profiles = db.execute(
        f"SELECT workspace_name, auth_plan FROM auth_profiles WHERE {where}", (ref,)
    ).fetchall()
    single = profiles[0] if len(profiles) == 1 else None
    if (profile_id or legacy) and not profiles:
        return {"profile": False, "snapshot": False, "samples": 0}
    if kind == "account" and not db.execute(
        "SELECT 1 FROM accounts WHERE email=? COLLATE NOCASE", (email,)
    ).fetchone():
        return {"account": False, "snapshot": False, "samples": 0}
    item = uuid.uuid4().hex
    db.execute(
        "INSERT INTO account_trash(trash_id,kind,email,deleted_at,profile_count,workspace_name,plan) "
        "VALUES(?,?,?,?,?,?,?)",
        (item, kind, email, now, len(profiles),
         single["workspace_name"] if single else None, single["auth_plan"] if single else None),
    )
    counts = {}
    for table in TABLES:
        if table == "accounts" and kind != "account":
            continue
        condition = where
        if table == "auth_profile_aliases":
            condition = f"profile_id IN (SELECT profile_id FROM auth_profiles WHERE {where})"
        columns = _columns(db, table)
        db.execute(f"INSERT INTO trash_{table} (trash_id,{columns}) "
                   f"SELECT ?,{columns} FROM {table} WHERE {condition}", (item, ref))
        counts[table] = db.execute(f"DELETE FROM {table} WHERE {condition}", (ref,)).rowcount
    if profile_id:
        if not db.execute("SELECT 1 FROM auth_profiles WHERE email=?", (email,)).fetchone():
            db.execute("UPDATE accounts SET status='unknown',updated_at=? WHERE email=? COLLATE NOCASE",
                       (now, email))
    else:
        # Pending setup challenges cannot be resumed. The old pre-workspace
        # table is no longer authoritative and must not resurrect a login.
        db.execute("DELETE FROM pending_totp WHERE email=? COLLATE NOCASE", (email,))
        db.execute("DELETE FROM auth_snapshots WHERE email=? COLLATE NOCASE", (email,))
    return {
        "trash_id": item, "profile" if profile_id else "account": True,
        "snapshot": bool(counts["auth_profiles"]), "samples": counts["quota_samples"],
    }


def quarantine_legacy(db, now: str) -> None:
    """Keep old outgoing snapshots out of the pool and available for recovery."""
    if db.execute("SELECT 1 FROM store_migrations WHERE name='account_trash_v1'").fetchone():
        return
    orphans = db.execute(
        "SELECT DISTINCT p.email FROM auth_profiles p WHERE NOT EXISTS "
        "(SELECT 1 FROM accounts a WHERE a.email=p.email COLLATE NOCASE)"
    ).fetchall()
    for row in orphans:
        move(db, row["email"], now, legacy=True)
    db.execute("INSERT INTO store_migrations VALUES('account_trash_v1',?)", (now,))


def entries(db) -> list[dict]:
    rows = db.execute(
        "SELECT trash_id,kind,email,deleted_at,profile_count,workspace_name,plan "
        "FROM account_trash ORDER BY deleted_at DESC,rowid DESC"
    )
    return [{**dict(row), "email_masked": mask_email(row["email"])} for row in rows]


def purge(db, item: str) -> bool:
    if not db.execute("DELETE FROM account_trash WHERE trash_id=?", (item,)).rowcount:
        return False
    for table in TABLES:
        db.execute(f"DELETE FROM trash_{table} WHERE trash_id=?", (item,))
    return True


def restore(db, item: str, now: str) -> str | None:
    """Return the restored address so only its cached quotas need refreshing."""
    row = db.execute("SELECT kind,email FROM account_trash WHERE trash_id=?", (item,)).fetchone()
    if row is None:
        return None
    email, kind = row["email"], row["kind"]
    exists = db.execute("SELECT 1 FROM accounts WHERE email=? COLLATE NOCASE", (email,)).fetchone()
    if kind == "profile" and not exists:
        raise TrashConflict("请先恢复该工作区所属的账号。")
    if kind != "profile" and exists:
        raise TrashConflict("账号池已有相同邮箱。请先处理现有账号，恢复不会覆盖它。")
    if db.execute(
        """SELECT 1 FROM trash_auth_profiles t JOIN auth_profiles p
           ON t.profile_id=p.profile_id OR
              (t.email=p.email COLLATE NOCASE AND t.auth_account_id IS p.auth_account_id
               AND (t.auth_user_id IS NULL OR p.auth_user_id IS NULL OR t.auth_user_id=p.auth_user_id))
           WHERE t.trash_id=?""", (item,)
    ).fetchone():
        raise TrashConflict("该工作区已有新授权，已保留现有授权和垃圾箱记录。")
    if kind == "legacy":
        # The old version saved only a workspace authorization. Never infer
        # credentials or trigger a new login when a user recovers it.
        db.execute(
            "INSERT INTO accounts(email,email_masked,secret_blob,status,created_at,updated_at) "
            "VALUES(?,?,?,'ready',?,?)",
            (email, mask_email(email), dpapi.protect(b'{"password":"","totp":""}'), now, now),
        )
    try:
        for table in TABLES:
            columns = _columns(db, table)
            db.execute(f"INSERT INTO {table} ({columns}) "
                       f"SELECT {columns} FROM trash_{table} WHERE trash_id=?", (item,))
    except sqlite3.IntegrityError as exc:
        raise TrashConflict("与现有记录冲突，已取消恢复，原数据保持不变。") from exc
    if kind == "profile":
        db.execute("UPDATE accounts SET status='ready',updated_at=? "
                   "WHERE email=? COLLATE NOCASE AND status='unknown'", (now, email))
    if not purge(db, item):
        raise TrashConflict("垃圾箱记录已改变，请刷新后重试。")
    return email
