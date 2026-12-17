"""Recognise only the public fields of Codex's blocking plan questions.

Newer desktop versions store a literal message_user request in a code-mode
call, then a verified_answer with a *different* (inner) call id. The source
and tool results must never be executed, passed to the browser or logged.
"""
from __future__ import annotations

import json
import re


_MAX_RECORD = 96 * 1024
_ID = re.compile(r"[\w-]{1,160}", re.ASCII)
_CALL = re.compile(
    r"^\s*(?://\s*@exec:[^\n]*\n\s*)?"
    r"(?:(?:const|let|var)\s+[\w$]+\s*=\s*|text\s*\(\s*)?"
    r"await\s+tools\.message_user__request_user_input\s*\(\s*(?=\{)", re.ASCII)
_TOKEN = re.compile(
    r'''\s*("(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|[a-zA-Z_]\w*|[][{}:,])''', re.ASCII)


def _unique(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("duplicate key")
    return obj


def _literal(source):
    """Read a single data literal. Never search arbitrary code for a substring."""
    start = _CALL.match(source)
    if not start:
        return None
    pos, depth, tokens = start.end(), 0, []
    while match := _TOKEN.match(source, pos):
        pos, token = match.end(), match[1]
        if token in ("[", "{"):
            depth += 1
            if depth > 6:
                return None
        elif token in ("]", "}"):
            depth -= 1
            if tokens and tokens[-1] == ",":
                tokens.pop()
        elif token.startswith("'"):
            token = '"' + token[1:-1].replace("\\'", "'").replace('"', '\\"') + '"'
        elif token[0].isalpha() and token not in ("true", "false", "null"):
            if not source.startswith(":", pos) and not re.match(r"\s+:", source[pos:pos+80]):
                return None
            token = json.dumps(token)
        tokens.append(token)
        if depth == 0:
            if not source[pos:].lstrip().startswith(")"):
                return None
            return json.loads("".join(tokens), object_pairs_hook=_unique)
    return None


def _request(payload):
    name, kind = payload.get("name"), payload.get("type")
    if kind == "custom_tool_call" and name == "exec":
        src = payload.get("input")
        if isinstance(src, str):
            return _literal(src)
    if kind == "function_call" and name in ("request_user_input", "message_user__request_user_input"):
        args = payload.get("arguments")
        if isinstance(args, str):
            return json.loads(args, object_pairs_hook=_unique)
        return args
    return None


def _public(group):
    return (isinstance(group, list) and 1 <= len(group) <= 10
            and all(isinstance(q, dict) and not (q.get("isSecret") or q.get("is_secret"))
                    and isinstance(q.get("question"), str) and 0 < len(q["question"].strip()) <= 4000
                    for q in group))


def parse(line):
    """Fast negative path shared by the execution indicator and chat reader."""
    if not line or len(line) > _MAX_RECORD:
        return None
    if b'"retained_context"' in line[:256]:
        if b'"verified_answer"' not in line[:512]:
            return None
    elif b'"response_item"' not in line[:256] or b'request_user_input' not in line[:1024]:
        return None
    try:
        record = json.loads(line)
        payload = record.get("payload")
        if not isinstance(payload, dict):
            return None
        call = payload.get("call_id")
        if not isinstance(call, str) or not _ID.fullmatch(call):
            return None
        if record.get("type") == "retained_context" and payload.get("type") == "verified_answer":
            turn = payload.get("turn_id")
            group = payload.get("questions")
            kind = "answer"
        elif record.get("type") == "response_item":
            meta = payload.get("internal_chat_message_metadata_passthrough") or {}
            turn = payload.get("turn_id") or meta.get("turn_id")
            args = _request(payload)
            if not isinstance(args, dict) or set(args) != {"questions"}:
                return None
            group = args["questions"]
            kind = "question"
        else:
            return None
        if not isinstance(turn, str) or not _ID.fullmatch(turn) or not _public(group):
            return None
        if kind == "answer" and not all(isinstance(q.get("answer"), str) for q in group):
            return None
        if kind == "question" and any(not isinstance(q.get("id"), str) or not _ID.fullmatch(q["id"])
                                       for q in group):
            return None
        return kind, turn, call, group, record.get("timestamp")
    except (AttributeError, ValueError, TypeError, RecursionError):
        return None


def visible(parsed, display):
    kind, turn, call, group, stamp = parsed
    base = dict(turn_id=turn, at=stamp, phase=None, reply_via="desktop")
    if kind == "answer":
        # Unmatched records are discarded before returning or caching a page.
        return dict(base, _verified=[(display(q["question"]), display(q["answer"])[:4000]) for q in group])
    fields = []
    for i, q in enumerate(group):
        options, descriptions = [], []
        for option in (q.get("options") or [])[:20] if isinstance(q.get("options"), list) else []:
            if isinstance(option, dict) and (label := display(option.get("label"))):
                options.append(label[:1000])
                descriptions.append(display(option.get("description"))[:1000])
        fields.append(dict(id=json.dumps(["request_user_input", call, i], separators=(",", ":")),
                           title=display(q["question"]), header=display(q.get("header"))[:100],
                           options=options, descriptions=descriptions))
    return dict(base, role="assistant", questions=fields, text="\n".join(q["title"] for q in fields)[:4000])


def pair(rows):
    """Match ordered titles in the same turn. Never expose an unrelated answer."""
    pending = {}
    for row in rows:
        if row.get("reply_via") == "desktop":
            turn = row["turn_id"]
            if row.get("questions"):
                pending[turn] = row["questions"]
            elif "_verified" in row:
                verified = row.pop("_verified")
                fields = pending.pop(turn, [])
                # The desktop can append the selected option and its description.
                if not fields or len(fields) != len(verified) or not all(
                        title == q["title"] or title.startswith(q["title"] + "\n")
                        for q, (title, _) in zip(fields, verified)):
                    continue
                answers = [dict(id=q["id"], title=q["title"], answer=value)
                           for q, (_, value) in zip(fields, verified)]
                row.update(role="user", answers=answers, text="\n".join(a["answer"] for a in answers)[:4000])
            elif row.get("answers"):
                pending.pop(turn, None)
        yield row
