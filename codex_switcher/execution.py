"""Read-only turn evidence with bounded memory and incremental updates."""

from __future__ import annotations

import json
import hashlib
import os
import sqlite3
import threading
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path

from . import config, plan_questions

@dataclass(frozen=True)
class _RolloutCache:
    signature: tuple
    state: dict
    fingerprint: bytes
    complete_line: bool


_cache: dict[str, _RolloutCache] = {}
_lock = threading.Lock()
# A bounded set of locks merges simultaneous reads of the same active file.
# Holding the global cache lock during disk reads would serialize all chats.
_scan_locks = tuple(threading.Lock() for _ in range(16))
MAX_TAIL_BYTES = 8 * 1024 * 1024


def _usage_limit_error(value) -> bool:
    if isinstance(value, dict):
        return any(_usage_limit_error(value.get(key)) for key in (
            "message", "error_code", "code", "codex_error_info", "error",
        ))
    if not isinstance(value, str):
        return False
    return any(marker in value.casefold() for marker in (
        "usage_limit", "usage limit", "quota exceeded", "额度已用尽", "额度不足",
    ))


def is_capacity_error(value) -> bool:
    if isinstance(value, dict):
        return any(key in value for key in ("server_overloaded", "model_at_capacity", "model_capacity_exceeded")) or any(
            is_capacity_error(value.get(key)) for key in ("message", "error_code", "code", "codex_error_info", "error"))
    return isinstance(value, str) and any(marker in value.casefold() for marker in (
        "server_overloaded", "model_at_capacity", "model_capacity_exceeded",
        "model is at capacity", "model is currently at capacity",
    ))


def _signature(stat) -> tuple:
    return (stat.st_mtime_ns, stat.st_size, stat.st_dev, stat.st_ino,
            getattr(stat, "st_birthtime_ns", None))


def _boundary(stream, size: int) -> tuple[bytes, bool]:
    """Keep hashes, never log contents, for append-only boundary validation."""
    count = min(size, 256)
    stream.seek(0)
    prefix = stream.read(count)
    stream.seek(size - count)
    suffix = stream.read(count)
    return hashlib.blake2b(prefix + suffix, digest_size=16).digest(), not size or suffix.endswith(b"\n")


def _event(line):
    try:
        record = json.loads(line)
    except (ValueError, UnicodeError):
        return None
    if not isinstance(record, dict) or record.get("type") != "event_msg":
        return None
    payload = record.get("payload") or {}
    return (record, payload) if isinstance(payload, dict) else None


def _turn_state(record, payload):
    kind = payload.get("type")
    attribution = payload.get("turn_attribution") or {}
    return {
        "state": "running" if kind == "task_started" else "interrupted" if kind == "turn_aborted" else "ended",
        "turn_id": payload.get("turn_id"), "at": record.get("timestamp"),
        "trigger": attribution.get("turn_trigger") if isinstance(attribution, dict) else None,
        "turn_started_at": record.get("timestamp") if kind == "task_started" else None,
        "evidence": "rollout",
    }


def reverse_lines(stream, size, *, limit=None, max_line=2 * 1024 * 1024):
    """Read JSONL backwards. Skip whole oversized lines, never parse a fragment.

    Tool output can be larger than a turn's usual tail budget. Only retain one
    partial line as chunks, so even a huge image costs a bounded amount of RAM.
    """
    offset = size
    stop = max(0, size - limit) if limit is not None else 0
    pieces, length = [], 0
    while offset > stop:
        count = min(offset - stop, 256 * 1024)
        offset -= count
        stream.seek(offset)
        block = stream.read(count)
        if len(block) != count:
            raise OSError("rollout changed during read")
        end = len(block)
        while end > 0:
            start = block.rfind(b"\n", 0, end)
            length += end - start - 1
            if length <= max_line:
                pieces.append(block[start + 1:end])
            if start < 0 and offset > 0:
                break
            if length and length <= max_line:
                yield size - (offset + start + 1), b"".join(reversed(pieces))
            elif length > max_line:
                # Never confuse a giant terminal event with a running turn.
                pos = offset + start + 1
                stream.seek(pos)
                prefix = stream.read(min(length, 512))
                if b'"event_msg"' in prefix and any(key in prefix for key in (
                        b'"task_complete"', b'"task_completed"', b'"turn_aborted"', b'"task_started"')):
                    yield size - pos, None
            pieces, length = [], 0
            end = start
        if offset:
            yield size - offset, b""  # block boundary, including very long lines
    if not offset and length and length <= max_line:
        yield size, b"".join(reversed(pieces))


def _tail_state(stream, size: int, previous: dict | None = None) -> dict:
    state = {"state": "unknown"}
    prompt = None
    usage_limited = capacity_limited = False
    for distance, line in reverse_lines(stream, size):
        # Look back for separate errors at most one normal tail window.
        # On a cold start a quota/capacity failure may need the matching
        # start beyond that window. Only look for lifecycle markers then.
        if state["state"] != "unknown" and distance >= MAX_TAIL_BYTES:
            if (previous and state.get("turn_id") and state["turn_id"] == previous.get("turn_id")
                    and previous.get("turn_started_at")):
                state["trigger"] = previous.get("trigger") or state.get("trigger")
                state["turn_started_at"] = previous["turn_started_at"]
                break
            if not state.get("turn_id") or not (usage_limited or capacity_limited):
                break
        if line is None:
            break
        # Reuse the lifecycle scan. No transcript fetches or question text in
        # the board snapshot; the newest blocking request/answer wins.
        if prompt is None and state["state"] == "unknown" and (signal := plan_questions.parse(line)):
            prompt = signal[:2]
            continue
        if b'"event_msg"' not in line:
            continue
        if not any(marker in line for marker in (
            b'"task_started"', b'"task_complete"', b'"task_completed"', b'"turn_aborted"', b'"error"'
        )):
            continue
        event = _event(line)
        if event is None:
            continue
        record, payload = event
        kind = payload.get("type")
        if kind == "error" and (state["state"] == "unknown" or distance < MAX_TAIL_BYTES):
            usage_limited = usage_limited or _usage_limit_error(payload)
            capacity_limited = capacity_limited or is_capacity_error(payload)
        if kind not in {"task_started", "task_complete", "task_completed", "turn_aborted"}:
            continue
        if state.get("turn_id") and payload.get("turn_id") not in (state["turn_id"], None):
            break
        if kind != "task_started":
            usage_limited = usage_limited or _usage_limit_error(payload.get("error"))
            capacity_limited = capacity_limited or is_capacity_error(payload.get("error"))
        if state["state"] == "unknown":
            state = _turn_state(record, payload)
        if kind == "task_started":
            # Terminal rows usually omit turn_attribution. Keep the origin only
            # when the start record belongs to this exact turn.
            if state.get("turn_id") and state["turn_id"] == payload.get("turn_id"):
                start = _turn_state(record, payload)
                state["trigger"] = start["trigger"]
                state["turn_started_at"] = start["at"]
            break
    if state["state"] == "running" and prompt == ("question", state.get("turn_id")):
        state["waiting_for_input"] = True
    return {**state, "usage_limited": usage_limited, "capacity_limited": capacity_limited}


def _appended_state(stream, offset: int, size: int, previous: dict) -> dict | None:
    stream.seek(offset)
    data = stream.read(size - offset)
    if not data.endswith(b"\n"):
        # A partial last line must be reconsidered in full on the next read.
        return None
    state = dict(previous)
    for line in data.split(b"\n"):
        if signal := plan_questions.parse(line):
            if state.get("state") == "running" and state.get("turn_id") == signal[1]:
                if signal[0] == "question":
                    state["waiting_for_input"] = True
                else:
                    state.pop("waiting_for_input", None)
            continue
        event = _event(line)
        if event is None:
            continue
        record, payload = event
        kind = payload.get("type")
        if kind == "error":
            state["usage_limited"] |= _usage_limit_error(payload)
            state["capacity_limited"] |= is_capacity_error(payload)
        elif kind in {"task_started", "task_complete", "task_completed", "turn_aborted"}:
            usage = kind != "task_started" and (state["usage_limited"] or _usage_limit_error(payload.get("error")))
            capacity = kind != "task_started" and (state["capacity_limited"] or is_capacity_error(payload.get("error")))
            previous_turn = state
            state = {**_turn_state(record, payload), "usage_limited": usage, "capacity_limited": capacity}
            if (kind != "task_started" and state.get("turn_id")
                    and state["turn_id"] == previous_turn.get("turn_id")):
                state["trigger"] = previous_turn.get("trigger") or state.get("trigger")
                state["turn_started_at"] = previous_turn.get("turn_started_at")
    return state


def _rollout_state(path: Path) -> dict:
    key = str(path)
    with _scan_locks[hash(key) % len(_scan_locks)]:
        try:
            signature = _signature(path.stat())
            with _lock:
                cached = _cache.get(key)
                if cached and cached.signature == signature:
                    return dict(cached.state)
            with path.open("rb") as stream:
                signature = _signature(os.fstat(stream.fileno()))
                size = signature[1]
                state = None
                append_only = (cached and cached.complete_line and signature[2:] == cached.signature[2:]
                               and size > cached.signature[1]
                               and _boundary(stream, cached.signature[1])[0] == cached.fingerprint)
                if append_only and size - cached.signature[1] <= MAX_TAIL_BYTES:
                    state = _appended_state(stream, cached.signature[1], size, cached.state)
                if state is None:
                    state = _tail_state(stream, size, cached.state if append_only else None)
                fingerprint, complete = _boundary(stream, size)
                # A concurrent write will be reconsidered on the next poll.
                # Do not attach a mixed read to a newer file signature.
                stable = _signature(os.fstat(stream.fileno())) == signature
            if stable:
                with _lock:
                    if key not in _cache and len(_cache) >= 256:
                        _cache.pop(next(iter(_cache)))
                    _cache[key] = _RolloutCache(signature, state, fingerprint, complete)
            return dict(state)
        except (OSError, ValueError):
            with _lock:
                _cache.pop(key, None)
            return {"state": "unknown"}


def snapshot_threads(thread_ids: list[str]) -> dict[str, dict]:
    ids = list(dict.fromkeys(value for value in thread_ids if isinstance(value, str) and value))
    if not ids:
        return {}
    path = config.state_db_path()
    if not path.exists():
        return {}
    try:
        with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=1)) as conn:
            columns = {row[1] for row in conn.execute("PRAGMA table_info(threads)")}
            if "rollout_path" not in columns:
                return {}
            archived = "archived" if "archived" in columns else "0"
            rows = conn.execute(
                f"SELECT id, rollout_path, {archived} FROM threads WHERE id IN ("
                + ",".join("?" for _ in ids) + ")", ids,
            ).fetchall()
    except sqlite3.Error:
        return {}
    from .goals import held_thread_ids
    held = held_thread_ids()
    result = {
        tid: {**(_rollout_state(Path(rollout)) if rollout else {"state": "unknown"}),
              "archived": bool(archived)}
        for tid, rollout, archived in rows
    }
    for tid, state in result.items():
        if state["state"] == "running" and tid not in held:
            state.update(state="unknown", reason="writer_not_confirmed")
    return result
