"""Local, read-only excerpts of visible Codex conversation events."""
from __future__ import annotations

import hashlib
import hmac
import json
import secrets
import os
import re
import threading
from collections import OrderedDict
from pathlib import Path

from .execution import reverse_lines
from .resume_execution import rollout_cursor


# A conservative second line of defence for pasted credentials in visible text.
# Never show raw response items, context, tool arguments/output or reasoning.
_PRIVATE = re.compile(
    r"(?i)(?:[^\s@]{1,128}@[^\s@]{1,255}-{3,}[^\r\n]+|"
    r"\b(?:password|passphrase|passwd|cookie|authorization|api[_ -]?key|access[_ -]?token|"
    r"refresh[_ -]?token|id[_ -]?token|totp|secret|密码|验证码|密钥)[\"']?\s*[:=：]\s*[^\r\n]+|"
    r"\bbearer\s+\S+|\b(?:sk-|gh[pousr]_|github_pat_)[\w-]{12,}|"
    r"\beyJ[\w-]+\.[\w-]+\.[\w.-]+|\botpauth://\S+|"
    r"https?://[\w.-]+\.opentunnel\.xyz\S*)"
)
_MAX_BYTES = 8 * 1024 * 1024
_MAX_MESSAGES = 32


def display_text(value):
    if not isinstance(value, str):
        return ""
    if "-----BEGIN " in value and "PRIVATE KEY" in value:
        return "〔已隐藏敏感内容〕"
    return _PRIVATE.sub("〔已隐藏敏感内容〕", value.strip())


def _visible(record):
    if not isinstance(record, dict) or record.get("type") != "event_msg":
        return None
    payload = record.get("payload")
    if not isinstance(payload, dict):
        return None
    kind = payload.get("type")
    if kind in ("agent_message", "user_message"):
        text = payload.get("message")
        phase = payload.get("phase")
        role = "assistant" if kind == "agent_message" else "user"
    elif kind == "item_completed":
        item = payload.get("item")
        if not isinstance(item, dict) or item.get("type") not in ("UserMessage", "AgentMessage"):
            return None
        phase = item.get("phase")
        role = "assistant" if item["type"] == "AgentMessage" else "user"
        content = item.get("content")
        if not isinstance(content, list):
            return None
        text = "\n".join(part["text"] for part in content if isinstance(part, dict)
                         and part.get("type") in ("Text", "text", "input_text", "output_text")
                         and isinstance(part.get("text"), str))
    else:
        return None
    if phase not in (None, "commentary", "final_answer") or not isinstance(text, str):
        return None
    if text.lstrip().startswith(("<environment_context>", "<permissions instructions>", "<turn_aborted>",
                                "<developer_instructions>", "<system-reminder>", "<app-context>")):
        return None
    long = len(text) > 4000
    text = display_text(text[:8192])
    if not text:
        return None
    return {"role": role, "text": text[:4000], "truncated": long,
            "at": record.get("timestamp"), "phase": phase}


class StaleCursor(ValueError):
    pass


def _read(path, size, *, after=0, older=()):
    """Read at most one tail window. All offsets refer to complete JSONL rows."""
    rows = []
    end = max(0, size - _MAX_BYTES)
    next_end = None
    with path.open("rb") as stream:
        for distance, line in reverse_lines(stream, size, limit=min(size - after + 1, _MAX_BYTES),
                                            max_line=512 * 1024):
            if not line or b'"event_msg"' not in line[:256] or not any(
                    key in line[:768] for key in (b'"item_completed"', b'"agent_message"', b'"user_message"')):
                continue
            try:
                record = json.loads(line)
            except (ValueError, UnicodeError, RecursionError):
                continue
            row = _visible(record)
            if row is None:
                continue
            pos = size - distance
            row.update(id=str(pos), _kind=record["payload"]["type"], _end=pos + len(line))
            if _same_item(rows, row):
                continue
            if len(rows) == _MAX_MESSAGES:
                next_end = row["_end"]
                break
            rows.append(row)
        if os.fstat(stream.fileno()).st_size < size:
            raise OSError("conversation changed")
        stream.seek(max(0, size - 1))
        complete = not size or stream.read(1) == b"\n"
        if next_end is None and not after and end:
            # The boundary may be inside a row. Include its end on the next
            # page, without re-reading visible rows above that boundary.
            stream.seek(end)
            crossing = stream.readline(512 * 1024 + 1)
            next_end = end + len(crossing) if crossing.endswith(b"\n") else end
            next_end = min(next_end, size - 1)
    if after and next_end is None:
        for row in reversed(older):
            if _same_item(rows, row):
                continue
            if len(rows) == _MAX_MESSAGES:
                next_end = row["_end"]
                break
            rows.append(row)
    return list(reversed(rows)), next_end, complete


def _same_item(rows, row):
    # Some releases emit both old and new visible events for the same item.
    return (rows and rows[-1]["role"] == row["role"] and rows[-1]["text"] == row["text"]
            and rows[-1]["_kind"] != row["_kind"])


class ProgressReader:
    """Only the selected chat is scanned. Never persist a transcript."""
    def __init__(self):
        self.cache = OrderedDict()
        self.lock = threading.Lock()
        self._secret = secrets.token_bytes(32)

    def _token(self, identity, end):
        marker = f"{identity!r}:{end}".encode()
        return f"{end:x}." + hmac.new(self._secret, marker, hashlib.sha256).hexdigest()[:24]

    def read(self, tid, before=None):
        cursor = rollout_cursor(tid)
        missing = {"messages": [], "unavailable": True}
        if not cursor:
            return missing
        path = Path(cursor["path"])
        try:
            stat = path.stat()
            identity = (tid, str(path), stat.st_dev, stat.st_ino)
            size = stat.st_size
            if before is not None:
                if not isinstance(before, str) or not re.fullmatch(r"[0-9a-f]{1,16}\.[0-9a-f]{24}", before):
                    raise StaleCursor()
                size = int(before.partition(".")[0], 16)
                if not 0 < size <= stat.st_size or not hmac.compare_digest(before, self._token(identity, size)):
                    raise StaleCursor()
            version = (identity, stat.st_mtime_ns, size)
            key = (tid, before)
            with self.lock:
                cached = self.cache.get(key)
                if cached and cached[0] == version:
                    self.cache.move_to_end(key)
                    return cached[1]
            # A renderer may append thousands of tool events without adding a
            # single new message. Only parse the appended region in that case.
            incremental = (not before and cached and cached[0][0] == identity and cached[3]
                           and 0 < size - cached[0][2] < _MAX_BYTES and cached[0][2] > 0)
            if incremental:
                rows, next_end, complete = _read(path, size, after=cached[0][2], older=cached[2])
                next_end = next_end or cached[4]
            else:
                rows, next_end, complete = _read(path, size)
            result = {
                "messages": [{k: v for k, v in row.items() if not k.startswith("_")} for row in rows],
                "limited": bool(next_end),
                "before": self._token(identity, next_end) if next_end else None,
            }
            with self.lock:
                self.cache[key] = (version, result, rows, complete, next_end)
                self.cache.move_to_end(key)
                while len(self.cache) > 8:
                    self.cache.popitem(last=False)
            return result
        except StaleCursor:
            raise
        except (OSError, ValueError):
            return missing
