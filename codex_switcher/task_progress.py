"""Local, read-only excerpts of visible Codex conversation events."""
from __future__ import annotations

import json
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


def _read(path, size):
    rows = []
    previous_kind = None
    with path.open("rb") as stream:
        for _, line in reverse_lines(stream, size, limit=_MAX_BYTES, max_line=512 * 1024):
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
            kind = record["payload"]["type"]
            # Some releases emit the old and new visible event for the same item.
            if (rows and rows[-1]["role"] == row["role"] and rows[-1]["text"] == row["text"]
                    and previous_kind != kind):
                continue
            previous_kind = kind
            rows.append(row)
            if len(rows) == _MAX_MESSAGES:
                break
        if os.fstat(stream.fileno()).st_size < size:
            raise OSError("conversation changed")
    return {"messages": list(reversed(rows)), "limited": len(rows) == _MAX_MESSAGES or size > _MAX_BYTES}


class ProgressReader:
    """Only the selected chat is scanned. Never persist a transcript."""
    def __init__(self):
        self.cache = OrderedDict()
        self.lock = threading.Lock()

    def read(self, tid):
        cursor = rollout_cursor(tid)
        missing = {"messages": [], "unavailable": True}
        if not cursor:
            return missing
        path = Path(cursor["path"])
        try:
            stat = path.stat()
            key = (path, stat.st_ino, stat.st_mtime_ns, stat.st_size)
            with self.lock:
                if tid in self.cache and self.cache[tid][0] == key:
                    self.cache.move_to_end(tid)
                    return self.cache[tid][1]
            result = _read(path, stat.st_size)
            with self.lock:
                self.cache[tid] = (key, result)
                self.cache.move_to_end(tid)
                while len(self.cache) > 8:
                    self.cache.popitem(last=False)
            return result
        except (OSError, ValueError):
            return missing
