"""Targeted desktop interruption through its local coordination pipe.

The desktop forwards follower requests to the actual conversation owner. This
does not start a second app-server or terminate any application process.
"""
from __future__ import annotations

import json
import os
import struct
import time
import uuid


class DesktopIpcError(RuntimeError):
    pass


class DesktopNotSent(DesktopIpcError):
    """No action was written. Never infer this from an owner's error text."""


class WindowsPipe:
    PATH = r"\\.\pipe\codex-ipc"

    @staticmethod
    def available():
        """A missing pipe rules out live steering. Do not open a connection."""
        if os.name != "nt":
            return False
        import ctypes
        from ctypes import wintypes
        wait = ctypes.WinDLL("kernel32", use_last_error=True).WaitNamedPipeW
        wait.argtypes = [wintypes.LPCWSTR, wintypes.DWORD]
        wait.restype = wintypes.BOOL
        # A busy server may time out, but is still a valid delivery option.
        return bool(wait(WindowsPipe.PATH, 1)) or ctypes.get_last_error() != 2

    def __init__(self, path=PATH, timeout=5):
        if os.name != "nt":
            raise DesktopIpcError("desktop_stop_unsupported_platform")
        import ctypes
        from ctypes import wintypes
        self.ctypes, self.timeout = ctypes, timeout
        self.kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        self.kernel.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
                                           wintypes.LPVOID, wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
        self.kernel.CreateFileW.restype = wintypes.HANDLE
        self.kernel.PeekNamedPipe.argtypes = [wintypes.HANDLE, wintypes.LPVOID, wintypes.DWORD,
                                            wintypes.LPDWORD, wintypes.LPDWORD, wintypes.LPDWORD]
        self.kernel.ReadFile.argtypes = [wintypes.HANDLE, wintypes.LPVOID, wintypes.DWORD, wintypes.LPDWORD, wintypes.LPVOID]
        self.kernel.WriteFile.argtypes = self.kernel.ReadFile.argtypes
        self.kernel.CloseHandle.argtypes = [wintypes.HANDLE]
        self.handle = self.kernel.CreateFileW(path, 0xC0000000, 0, None, 3, 0, None)
        if self.handle == ctypes.c_void_p(-1).value:
            self.handle = None
            raise DesktopIpcError("desktop_ipc_unavailable")

    def write(self, data):
        written = self.ctypes.c_ulong()
        if not self.kernel.WriteFile(self.handle, data, len(data), self.ctypes.byref(written), None) or written.value != len(data):
            raise DesktopIpcError("desktop_ipc_write_failed")

    def read(self, count, deadline):
        data = bytearray()
        while len(data) < count:
            if time.monotonic() >= deadline:
                raise DesktopIpcError("desktop_ipc_timeout")
            available = self.ctypes.c_ulong()
            if not self.kernel.PeekNamedPipe(self.handle, None, 0, None, self.ctypes.byref(available), None):
                raise DesktopIpcError("desktop_ipc_disconnected")
            size = min(count - len(data), available.value)
            if not size:
                time.sleep(.01)
                continue
            buffer = self.ctypes.create_string_buffer(size)
            read = self.ctypes.c_ulong()
            if not self.kernel.ReadFile(self.handle, buffer, size, self.ctypes.byref(read), None) or not read.value:
                raise DesktopIpcError("desktop_ipc_read_failed")
            data.extend(buffer.raw[:read.value])
        return bytes(data)

    def close(self):
        if self.handle is not None:
            self.kernel.CloseHandle(self.handle)
            self.handle = None


class DesktopControl:
    def __init__(self, pipe_factory=WindowsPipe, timeout=12):
        self.pipe_factory, self.timeout = pipe_factory, timeout

    def can_steer(self):
        return self.pipe_factory is not WindowsPipe or WindowsPipe.available()

    def interrupt(self, thread_id: str, turn_id: str) -> dict:
        if not thread_id or not turn_id:
            raise DesktopIpcError("confirmed_turn_required")
        result = self._owner(thread_id, "thread-follower-interrupt-turn", {
            "mode": "user-stop", "expectedTurnId": turn_id,
        }, 4)
        if result.get("ok") is not True or result.get("interruptedTurnId") != turn_id:
            raise DesktopIpcError("desktop_stop_not_confirmed")
        if result.get("goalPauseError"):
            raise DesktopIpcError(str(result["goalPauseError"])[:300])
        return {"stopped": True, "turn_id": turn_id, "evidence": "desktop_ipc"}

    def steer(self, thread_id, turn_id, text, client_id, *, check_turn, images=()):
        """The owner performs turn/steer. Never retry an ambiguous delivery."""
        if not thread_id or not turn_id or not (text or images) or not client_id:
            raise DesktopIpcError("confirmed_turn_required")
        response = self._owner(thread_id, "thread-follower-steer-turn", {
            "expectedTurnId": turn_id, "clientUserMessageId": client_id,
            "input": ([{"type": "text", "text": text, "text_elements": []}] if text else []) + list(images),
            "attachments": [], "restoreMessage": {
                "id": client_id, "text": text, "context": {"commentAttachments": []},
            },
        }, 1, check_turn=check_turn)
        result = response.get("result", response)
        if not isinstance(result, dict) or result.get("turnId") != turn_id:
            raise DesktopIpcError("desktop_steer_not_confirmed")
        return {"turn_id": turn_id, "evidence": "desktop_ipc"}

    def read_model_settings(self, thread_id):
        settings = self._owner(thread_id, "thread-follower-read-model-settings", {}, 1).get("settings")
        model = settings.get("model") if isinstance(settings, dict) else None
        if not isinstance(model, str) or not model:
            raise DesktopIpcError("desktop_model_not_confirmed")
        effort = settings.get("effort", settings.get("reasoningEffort"))
        return {"model": model, "effort": effort if isinstance(effort, str) else None}

    def read_model(self, thread_id):
        return self.read_model_settings(thread_id)["model"]

    def update_model(self, thread_id, model):
        self.update_settings(thread_id, model=model)

    def update_settings(self, thread_id, *, model=None, effort=None):
        changes = {k: v for k, v in (("model", model), ("effort", effort)) if v}
        if not changes:
            raise DesktopIpcError("desktop_settings_required")
        response = self._owner(thread_id, "thread-follower-update-thread-settings", {
            "threadSettings": changes,
        }, 2)
        if response.get("applied") is not True:
            raise DesktopIpcError("desktop_model_not_confirmed")

    def _owner(self, thread_id, action, params, version, *, check_turn=None):
        if not thread_id:
            raise DesktopIpcError("thread_required")
        try:
            pipe = self.pipe_factory()
        except (DesktopIpcError, OSError) as exc:
            raise DesktopNotSent(str(exc)) from exc
        deadline = time.monotonic() + self.timeout
        client = "initializing-client"

        def send(message):
            data = json.dumps(message, ensure_ascii=False).encode("utf-8")
            pipe.write(struct.pack("<I", len(data)) + data)

        def request(method, params, version, target=None):
            rid = str(uuid.uuid4())
            message = dict(type="request", requestId=rid, sourceClientId=client, method=method,
                           params=params, version=version, timeoutMs=max(1, int((deadline - time.monotonic()) * 1000)))
            if target:
                message["targetClientId"] = target
            send(message)
            while True:
                size = struct.unpack("<I", pipe.read(4, deadline))[0]
                if not 0 < size <= 8 * 1024 * 1024:
                    raise DesktopIpcError("desktop_ipc_invalid_frame")
                try:
                    reply = json.loads(pipe.read(size, deadline))
                except (ValueError, UnicodeError) as exc:
                    raise DesktopIpcError("desktop_ipc_invalid_json") from exc
                if reply.get("type") == "client-discovery-request":
                    send(dict(type="client-discovery-response", requestId=reply.get("requestId"), response=dict(canHandle=False)))
                if reply.get("type") != "response" or reply.get("requestId") != rid:
                    continue
                if reply.get("resultType") != "success":
                    raise DesktopIpcError(str(reply.get("error") or "desktop_ipc_request_failed")[:300])
                return reply

        try:
            try:
                initialized = request("initialize", {"clientType": "codex-switcher"}, 0)
                client = (initialized.get("result") or {}).get("clientId")
                if not isinstance(client, str) or not client:
                    raise DesktopIpcError("desktop_ipc_not_initialized")
                owner = request("thread-owner-discovery", {"hostId": "local", "conversationId": thread_id}, 1)
                target = owner.get("handledByClientId")
                if not isinstance(target, str) or not target:
                    raise DesktopIpcError("desktop_thread_owner_not_found")
            except (DesktopIpcError, OSError) as exc:
                raise DesktopNotSent(str(exc)) from exc
            if check_turn is not None and not check_turn():
                raise DesktopIpcError("turn_changed")
            response = request(action, {"conversationId": thread_id, **params}, version, target)
            if response.get("handledByClientId", target) != target:
                raise DesktopIpcError("desktop_owner_changed")
            result = response.get("result")
            if not isinstance(result, dict):
                raise DesktopIpcError("desktop_ipc_invalid_response")
            return result
        except (OSError, ValueError, TypeError, KeyError) as exc:
            raise DesktopIpcError("desktop_ipc_invalid_response") from exc
        finally:
            pipe.close()
