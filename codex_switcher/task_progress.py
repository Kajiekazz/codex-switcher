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

from . import plan_questions, task_images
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


_REPLY_START = "<send_user_message_question_reply>"
_REPLY_END = "</send_user_message_question_reply>"


def _questions(item):
    key = item.get("id")
    questions = item.get("questions")
    if (not isinstance(key, str) or not re.fullmatch(r"[\w-]{1,160}", key, re.ASCII)
            or not isinstance(questions, list) or not 1 <= len(questions) <= 10):
        return []
    result = []
    for index, question in enumerate(questions):
        if not isinstance(question, dict) or question.get("isSecret") or question.get("is_secret"):
            return []
        title = display_text(question.get("title") or question.get("question"))
        if not title or len(title) > 2000:
            return []
        options = question.get("options")
        choices = []
        for option in (options[:20] if isinstance(options, list) else []):
            value = option.get("label") if isinstance(option, dict) else option
            if isinstance(value, str) and value.strip():
                choices.append(display_text(value[:1000]))
        result.append({"id": json.dumps(["request_user_input_async", key, index], separators=(",", ":")),
                       "title": title, "options": choices})
    return result


def _answers(value):
    if not value.startswith(_REPLY_START) or not value.endswith(_REPLY_END):
        return []
    try:
        data = json.loads(value[len(_REPLY_START):-len(_REPLY_END)])
        items = [data] if isinstance(data, dict) else data
        if not isinstance(items, list) or len(items) > 10:
            return []
        answers = []
        for item in items:
            key = json.loads(item["questionItemId"])
            if not (isinstance(key, list) and len(key) == 3 and key[0] == "request_user_input_async"
                    and isinstance(key[1], str) and re.fullmatch(r"[\w-]{1,160}", key[1], re.ASCII)
                    and type(key[2]) is int and 0 <= key[2] < 10):
                return []
            answers.append({"id": json.dumps(key, separators=(",", ":")),
                            "title": display_text(item.get("question"))[:2000],
                            "answer": display_text(item.get("answer"))[:4000]})
        return answers
    except (TypeError, KeyError, ValueError, RecursionError):
        return []


def reply_text(items):
    return _REPLY_START + "\n" + json.dumps(items, ensure_ascii=False, separators=(",", ":")) + "\n" + _REPLY_END


def pending_questions(page, current):
    turn = current.get("turn_id")
    if not turn or current.get("state") not in ("running", "ended") or current.get("archived"):
        return []
    answered = {a["id"] for m in page.get("messages", []) for a in m.get("answers", [])}
    pending = []
    for row in page.get("messages", []):
        if row.get("turn_id") != turn:
            continue
        desktop = row.get("reply_via") == "desktop"
        if desktop and current["state"] != "running":
            continue
        fields = [q for q in row.get("questions", []) if q["id"] not in answered]
        if fields:
            block = {"turn_id": turn, "id": row["id"], "questions": fields}
            if desktop:
                block["reply_via"] = "desktop"
            pending.append(block)
    return pending


def _visible(record):
    if not isinstance(record, dict) or record.get("type") != "event_msg":
        return None
    payload = record.get("payload")
    if not isinstance(payload, dict):
        return None
    kind = payload.get("type")
    images = task_images.parts(record)
    extra = {}
    if images:
        extra["_images"] = len(images)
    if kind in ("agent_message", "user_message"):
        text = payload.get("message") or ""
        phase = payload.get("phase")
        role = "assistant" if kind == "agent_message" else "user"
    elif images and (kind == "image_generation_end" or (
            kind == "item_completed" and (payload.get("item") or {}).get("type") in ("ImageGeneration", "imageGeneration"))):
        role, phase, text = "assistant", "final_answer", ""
    elif kind == "item_completed":
        item = payload.get("item")
        if not isinstance(item, dict) or item.get("type") not in ("UserMessage", "AgentMessage"):
            return None
        phase = item.get("phase")
        role = "assistant" if item["type"] == "AgentMessage" else "user"
        if role == "assistant" and (questions := _questions(item)):
            extra.update(questions=questions, turn_id=payload.get("turn_id"))
        content = item.get("content") or []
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
    if role == "user" and text.strip().startswith(_REPLY_START):
        if not (answers := _answers(text.strip())):
            return None
        extra.update(answers=answers)
        text = "\n".join(a["answer"] for a in answers)
    if images and role == "user" and text.lstrip().startswith("# Files mentioned by the user:"):
        # Hide local clipboard paths when a prompt includes Codex's file block.
        text = text.partition("## My request:")[2].strip() or "已附图片"
    if extra.get("questions"):
        text = "\n".join(q["title"] for q in extra["questions"])
    long = len(text) > 4000
    text = display_text(text[:8192])
    if not text and not extra:
        return None
    return {"role": role, "text": text[:4000], "truncated": long,
            "at": record.get("timestamp"), "phase": phase, **extra}


class StaleCursor(ValueError):
    pass


def _read(path, size, *, after=0, older=()):
    """Usually read one window. Allow sparse pages to cross a large compaction."""
    rows = []
    limit = min(size - after + 1, _MAX_BYTES) if after else min(size, 3 * _MAX_BYTES)
    end = max(0, size - limit)
    next_end = None
    with path.open("rb") as stream:
        for distance, line in reverse_lines(stream, size, limit=limit, max_line=task_images.MAX_ROW):
            if not line:
                continue
            pos = size - distance
            if distance > _MAX_BYTES and len(rows) >= _MAX_MESSAGES // 2 and "_verified" not in rows[-1]:
                next_end = pos + len(line)
                break
            if b'"event_msg"' in line[:256]:
                if not any(key in line[:768] for key in (
                        b'"item_completed"', b'"agent_message"', b'"user_message"', b'"image_generation_end"')):
                    continue
                try:
                    record = json.loads(line)
                except (ValueError, UnicodeError, RecursionError):
                    continue
                row = _visible(record)
                if row is None:
                    continue
                kind = record["payload"]["type"]
            elif parsed := plan_questions.parse(line):
                row = plan_questions.visible(parsed, display_text)
                kind = parsed[0]
            else:
                continue
            row.update(id=str(pos), _kind=kind, _end=pos + len(line))
            if row.get("_images"):
                row["_fingerprint"] = hashlib.sha256(line).hexdigest()
            if _same_item(rows, row):
                if row.get("questions") or row.get("_images") and not rows[-1].get("_images"):
                    rows[-1] = row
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
            crossing = stream.readline(min(_MAX_BYTES, task_images.MAX_ROW) + 1)
            next_end = end + len(crossing) if crossing.endswith(b"\n") else end
    if after and next_end is None:
        for row in reversed(older):
            if _same_item(rows, row):
                continue
            if len(rows) == _MAX_MESSAGES:
                next_end = row["_end"]
                break
            rows.append(row)
    # Keep an answer together with its request on the next page if the
    # message limit would otherwise strand it at the start of this page.
    if next_end and len(rows) > 1 and "_verified" in rows[-1]:
        next_end = rows.pop()["_end"]
    return list(plan_questions.pair(reversed(rows))), next_end, complete


def _same_item(rows, row):
    # Some releases emit both old and new visible events for the same item.
    return (rows and not (row.get("reply_via") or rows[-1].get("reply_via"))
            and rows[-1]["role"] == row["role"] and rows[-1]["text"] == row["text"]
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

    def image(self, tid, token, *, large=False):
        cursor = rollout_cursor(tid)
        if not cursor:
            raise ValueError("unknown conversation")
        return task_images.preview(Path(cursor["path"]), tid, self._secret, token, large=large)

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
                "messages": [{**{k: v for k, v in row.items() if not k.startswith("_")},
                              **({"images": task_images.references(self._secret, identity, row)}
                                 if row.get("_images") else {})} for row in rows],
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
