"""Answer public plan questions on an existing, shared local Codex service.

Only the CLI's local control socket is supported. Never launch a daemon,
open a TCP endpoint, or try to take ownership of a desktop stdio session.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import subprocess
import threading
import time
from contextlib import contextmanager
from pathlib import Path

from . import __version__, config, plan_questions
from .resume_execution import rollout_cursor
from .task_progress import display_text


class Unavailable(Exception):
    """The answer has definitely not been sent."""


class Unconfirmed(Exception):
    """An answer write was attempted. Do not try another route."""


def _endpoint():
    home = config.state_db_path().parent
    directory = home / "app-server-control"
    path = directory / "app-server-control.sock"
    try:
        if (not home.is_absolute() or directory.is_symlink() or directory.is_junction()
                or (os.name == "nt" and home.drive.startswith("\\\\"))):
            return None
        info = path.lstat()
        # CPython on Windows exposes AF_UNIX as an IO_REPARSE_TAG_AF_UNIX.
        if stat.S_ISSOCK(info.st_mode) or getattr(info, "st_reparse_tag", 0) == 0x80000023:
            return path, info.st_dev, info.st_ino, info.st_ctime_ns
    except OSError:
        pass
    return None


class _Client:
    """Small bounded JSON-RPC client over the CLI's WebSocket byte proxy."""

    def __init__(self, proc):
        from wsproto import ConnectionType, WSConnection, events
        self.events = events
        self.proc = proc
        self.ws = WSConnection(ConnectionType.CLIENT)
        self.parts = []
        self.messages = []
        self.remaining = 2 * 1024 * 1024
        self.index = 0
        self._write(events.Request(host="localhost", target="/"))
        self._receive(handshake=True)
        self.call("initialize", {"clientInfo": {"name": "codex_switcher", "version": __version__},
                                 "capabilities": {"experimentalApi": True}})
        self.send({"method": "initialized", "params": {}})

    def _write(self, event):
        self.proc.stdin.write(self.ws.send(event))
        self.proc.stdin.flush()

    def send(self, data):
        self._write(self.events.TextMessage(data=json.dumps(data, ensure_ascii=False)))

    def _receive(self, handshake=False):
        while self.remaining > 0:
            raw = self.proc.stdout.read1(min(65536, self.remaining))
            if not raw:
                raise Unavailable()
            self.remaining -= len(raw)
            self.ws.receive_data(raw)
            ready = False
            for event in self.ws.events():
                if isinstance(event, self.events.AcceptConnection):
                    ready = handshake
                elif isinstance(event, self.events.Ping):
                    self._write(event.response())
                elif isinstance(event, self.events.TextMessage) and not handshake:
                    self.parts.append(event.data)
                    if event.message_finished:
                        message = json.loads("".join(self.parts))
                        self.parts.clear()
                        if not isinstance(message, dict) or len(self.messages) >= 64:
                            raise Unavailable()
                        if "method" not in message or message["method"] in (
                                "item/tool/requestUserInput", "serverRequest/resolved"):
                            self.messages.append(message)
                            ready = True
                else:
                    raise Unavailable()
            if ready:
                return
        raise Unavailable()

    def wait(self, matches):
        while True:
            for i, message in enumerate(self.messages):
                if matches(message):
                    return self.messages.pop(i)
            self._receive()

    def call(self, method, params):
        self.index += 1
        key = f"cs-{self.index}"
        self.send({"method": method, "params": params, "id": key})
        reply = self.wait(lambda m: "method" not in m and m.get("id") == key)
        if "error" in reply or not isinstance(reply.get("result"), dict):
            raise Unavailable()
        return reply["result"]


@contextmanager
def _connect(endpoint):
    # The proxy is only a transport. Closing it cannot stop the shared server.
    exe = config.find_codex_exe()
    if not exe or _endpoint() != endpoint:
        raise Unavailable()
    path = endpoint[0]
    with subprocess.Popen([exe, "app-server", "proxy", "--sock", str(path)], cwd=path.parent,
                          stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                          creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)) as proc:
        # Also bound a blocked pipe write if the local service disappears.
        timer = threading.Timer(3.5, proc.kill)
        timer.daemon = True
        timer.start()
        try:
            yield _Client(proc)
        finally:
            timer.cancel()
            proc.kill()


def _waiting(result, tid):
    thread = result.get("thread") or {}
    status = thread.get("status") or {}
    return (thread.get("id") == tid and status.get("type") == "active"
            and "waitingOnUserInput" in (status.get("activeFlags") or []))


def _request(client, tid):
    if tid not in client.call("thread/loaded/list", {}).get("data", []):
        raise Unavailable()
    if not _waiting(client.call("thread/read", {"threadId": tid, "includeTurns": False}), tid):
        raise Unavailable()
    # Only subscribe to a loaded conversation already waiting for input.
    # Do not send history, settings, model, turn/start or an automatic answer.
    if not _waiting(client.call("thread/resume", {"threadId": tid, "excludeTurns": True}), tid):
        raise Unavailable()
    return client.wait(lambda m: m.get("method") == "item/tool/requestUserInput")


def _source(tid, block):
    """Re-read just the original public request, never trust IDs from the page."""
    cursor = rollout_cursor(tid)
    if not cursor:
        raise Unavailable()
    with Path(cursor["path"]).open("rb") as stream:
        stream.seek(int(block["id"]))
        raw = stream.readline(plan_questions._MAX_RECORD + 1)
    parsed = plan_questions.parse(raw)
    if (not parsed or parsed[:2] != ("question", block["turn_id"])
            or plan_questions.visible(parsed, display_text)["questions"] != block["questions"]):
        raise Unavailable()
    code = json.loads(raw)["payload"].get("type") == "custom_tool_call"
    return parsed[2], parsed[3], code, cursor


def _match(endpoint, tid, block, source, request):
    original, fields, code, _ = source
    params = request.get("params") or {}
    item = params.get("itemId")
    ids = [q["id"] for q in fields]
    rpc = request.get("id")
    if (request.get("method") != "item/tool/requestUserInput"
            or not (type(rpc) is int or isinstance(rpc, str) and rpc)
            or params.get("threadId") != tid or params.get("turnId") != block["turn_id"]
            or params.get("isBlocking") is not True or not isinstance(item, str)
            or len(set(ids)) != len(ids) or len(params.get("questions") or []) != len(fields)):
        raise Unavailable()
    # Code-mode records the outer call; the live and verified IDs are inner.
    if item != original and not (code and re.fullmatch(r"exec-[0-9a-f-]{36}", item)):
        raise Unavailable()
    for raw, live, shown in zip(fields, params["questions"], block["questions"]):
        options = raw.get("options") or []
        if (live.get("isSecret") is not False or live.get("is_secret")
                or live.get("id") != raw["id"]
                or live.get("question") != raw["question"] or raw["question"].strip() != shown["title"]
                or (live.get("header") or "") != (raw.get("header") or "")
                or (raw.get("header") or "").strip() != shown["header"]
                or (live.get("options") or []) != options
                or [o["label"].strip() for o in options] != shown["options"]
                or [(o.get("description") or "").strip() for o in options] != shown["descriptions"]):
            raise Unavailable()
    identity = [list(endpoint[1:]), block["id"], original, request]
    return hashlib.sha256(json.dumps(identity, sort_keys=True).encode()).hexdigest()


def _verified(cursor, params, values):
    """Resolution alone also fires on cancellation. Require the actual answers."""
    end = time.monotonic() + 1.0
    offset = cursor["offset"]
    with Path(cursor["path"]).open("rb") as stream:
        stream.seek(offset)
        while time.monotonic() < end and stream.tell() - offset < 2 * 1024 * 1024:
            pos = stream.tell()
            line = stream.readline(2 * 1024 * 1024)
            if not line.endswith(b"\n"):
                stream.seek(pos)
                time.sleep(.04)
                continue
            parsed = plan_questions.parse(line)
            if not parsed or parsed[:3] != ("answer", params["turnId"], params["itemId"]):
                continue
            actual = parsed[3]
            return len(actual) == len(values) and all(
                a["answer"] == value and (a["question"] == q["question"]
                                          or a["question"].startswith(q["question"] + "\n"))
                for a, q, value in zip(actual, params["questions"], values))
    return False


class SharedInput:
    def __init__(self):
        self.lock = threading.Lock()
        self.cache = {}

    @staticmethod
    def _key(endpoint, tid, block):
        return endpoint, tid, block["turn_id"], block["id"]

    def preview(self, tid, block):
        """Cache discovery, never an authorization to send. Polls don't reattach."""
        endpoint = _endpoint()
        if not endpoint:
            return None
        key = self._key(endpoint, tid, block)
        with self.lock:
            now = time.monotonic()
            if key in self.cache and self.cache[key][0] > now:
                return self.cache[key][1]
            self.cache = {k: v for k, v in self.cache.items() if v[0] > now}
            if len(self.cache) >= 24:
                self.cache.pop(next(iter(self.cache)))
            try:
                source = _source(tid, block)
                with _connect(endpoint) as client:
                    token = _match(endpoint, tid, block, source, _request(client, tid))
            except Exception:
                # Missing optional dependencies, older CLIs, stale sockets and
                # malformed replies all leave the original desktop flow intact.
                token = None
            self.cache[key] = (time.monotonic() + (60 if token else 20), token)
            return token

    def submit(self, tid, block, token, values, check):
        endpoint = _endpoint()
        if not endpoint:
            raise Unavailable()
        with self.lock:
            self.cache.pop(self._key(endpoint, tid, block), None)
        writing = False
        try:
            with _connect(endpoint) as client:
                request = _request(client, tid)
                source = _source(tid, block)
                if _match(endpoint, tid, block, source, request) != token:
                    raise Unavailable()
                params = request["params"]
                result = {q["id"]: {"answers": [v]} for q, v in zip(params["questions"], values)}
                if len(result) != len(params["questions"]) or not check() or _endpoint() != endpoint:
                    raise Unavailable()
                writing = True
                client.send({"id": request["id"], "result": {"answers": result}})
                client.wait(lambda m: m.get("method") == "serverRequest/resolved"
                            and m["params"].get("requestId") == request["id"]
                            and m["params"].get("threadId") == tid)
            if not _verified(source[3], params, values):
                raise Unconfirmed()
        except Exception as exc:
            if writing:
                raise Unconfirmed() from exc
            raise Unavailable() from exc
