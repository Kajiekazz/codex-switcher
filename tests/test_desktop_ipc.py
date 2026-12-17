"""Coordination framing and exact-turn stop validation, without a desktop."""
import json
import struct
import unittest
from unittest.mock import patch

from codex_switcher.desktop_ipc import DesktopControl, DesktopIpcError, DesktopNotSent, WindowsPipe


class FakePipe:
    def __init__(self, interrupt=None, owner_error=None):
        self.buffer, self.messages, self.closed = bytearray(), [], False
        self.interrupt_result = interrupt if interrupt is not None else {"ok": True, "interruptedTurnId": "turn"}
        self.owner_error = owner_error

    def write(self, data):
        size = struct.unpack("<I", data[:4])[0]
        assert size == len(data) - 4
        message = json.loads(data[4:])
        self.messages.append(message)
        if message["type"] == "client-discovery-response":
            return
        result = {"initialize": {"clientId": "switcher"}, "thread-owner-discovery": {"supportsUntrustedAppInput": True},
                  "thread-follower-steer-turn": self.interrupt_result,
                  "thread-follower-read-model-settings": {"settings": {"model": "local-model", "reasoningEffort": "high"}},
                  "thread-follower-update-thread-settings": {"applied": True},
                  "thread-follower-interrupt-turn": self.interrupt_result}[message["method"]]
        reply = {"type": "response", "requestId": message["requestId"], "resultType": "success",
                 "handledByClientId": "actual-owner", "result": result}
        if self.owner_error and message["method"] == "thread-owner-discovery":
            reply.update(resultType="error", error=self.owner_error)
        self.enqueue({"type": "client-discovery-request", "requestId": "foreign"})
        self.enqueue({"type": "broadcast", "method": "ignore-this"})
        self.enqueue(reply)

    def enqueue(self, value):
        data = json.dumps(value).encode()
        self.buffer.extend(struct.pack("<I", len(data)) + data)

    def read(self, size, deadline):
        assert len(self.buffer) >= size
        data = bytes(self.buffer[:size])
        del self.buffer[:size]
        return data

    def close(self):
        self.closed = True


class DesktopControlTests(unittest.TestCase):
    def test_steer_availability_does_not_open_a_connection(self):
        with patch.object(WindowsPipe, "available", return_value=False), patch.object(WindowsPipe, "__init__") as open_pipe:
            self.assertFalse(DesktopControl().can_steer())
            self.assertTrue(DesktopControl(FakePipe).can_steer())
            open_pipe.assert_not_called()

    def test_only_errors_before_writing_the_action_are_known_to_be_unsent(self):
        def disconnected():
            raise DesktopIpcError("desktop_ipc_unavailable")

        for factory in (disconnected, lambda: FakePipe(owner_error="not-found")):
            with self.assertRaises(DesktopNotSent):
                DesktopControl(factory).steer("chat", "turn", "hi", "client", check_turn=lambda: True)

        class LostReply(FakePipe):
            def read(self, size, deadline):
                if any(row.get("method") == "thread-follower-steer-turn" for row in self.messages):
                    raise DesktopIpcError("desktop_ipc_unavailable")
                return super().read(size, deadline)
        with self.assertRaises(DesktopIpcError) as raised:
            DesktopControl(LostReply).steer("chat", "turn", "hi", "client", check_turn=lambda: True)
        self.assertNotIsInstance(raised.exception, DesktopNotSent)

    def test_stop_discovers_owner_and_targets_only_the_confirmed_turn(self):
        pipe = FakePipe()
        result = DesktopControl(lambda: pipe).interrupt("chat", "turn")
        requests = [row for row in pipe.messages if row["type"] == "request"]
        self.assertEqual([row["method"] for row in requests], ["initialize", "thread-owner-discovery", "thread-follower-interrupt-turn"])
        self.assertEqual(requests[-1]["params"], {"conversationId": "chat", "mode": "user-stop", "expectedTurnId": "turn"})
        self.assertEqual(requests[-1]["targetClientId"], "actual-owner")
        self.assertEqual(requests[-1]["version"], 4)
        self.assertEqual(result, {"stopped": True, "turn_id": "turn", "evidence": "desktop_ipc"})
        self.assertTrue(pipe.closed)
        self.assertTrue(all(row["response"] == {"canHandle": False} for row in pipe.messages if row["type"] == "client-discovery-response"))

    def test_missing_owner_never_falls_back_to_broadcasting_an_interrupt(self):
        pipe = FakePipe(owner_error="no-client-found")
        with self.assertRaisesRegex(DesktopIpcError, "no-client-found"):
            DesktopControl(lambda: pipe).interrupt("chat", "turn")
        self.assertFalse(any(row.get("method") == "thread-follower-interrupt-turn" for row in pipe.messages))
        self.assertTrue(pipe.closed)

    def test_a_different_or_absent_interrupted_turn_is_not_a_success(self):
        for result in ({"ok": True, "interruptedTurnId": "other"}, {"ok": True, "interruptedTurnId": None}, {"ok": False}):
            with self.subTest(result=result):
                pipe = FakePipe(interrupt=result)
                with self.assertRaisesRegex(DesktopIpcError, "desktop_stop_not_confirmed"):
                    DesktopControl(lambda: pipe).interrupt("chat", "turn")
                self.assertTrue(pipe.closed)

    def test_steer_only_the_confirmed_turn_and_never_fall_back_to_queue(self):
        for match in (True, False):
            pipe = FakePipe(interrupt={"result": {"turnId": "turn" if match else "other"}})
            control = DesktopControl(lambda: pipe)
            if match:
                self.assertEqual(control.steer("chat", "turn", "hello", "client", check_turn=lambda: True)["turn_id"], "turn")
            else:
                with self.assertRaises(DesktopIpcError):
                    control.steer("chat", "turn", "hello", "client", check_turn=lambda: True)
            request = [row for row in pipe.messages if row["type"] == "request"][-1]
            self.assertEqual(request["method"], "thread-follower-steer-turn")
            self.assertEqual(request["params"]["expectedTurnId"], "turn")
            self.assertEqual(request["params"]["input"][0]["text"], "hello")
            self.assertEqual(request["targetClientId"], "actual-owner")
            self.assertTrue(pipe.closed)
        pipe = FakePipe()
        with self.assertRaisesRegex(DesktopIpcError, "turn_changed"):
            DesktopControl(lambda: pipe).steer("chat", "turn", "hello", "client", check_turn=lambda: False)
        self.assertFalse(any(row.get("method") == "thread-follower-steer-turn" for row in pipe.messages))

    def test_image_only_steer_uses_the_same_owner_and_exact_turn(self):
        pipe = FakePipe(interrupt={"result": {"turnId": "turn"}})
        control = DesktopControl(lambda: pipe)
        images = [{"type":"image","url":"data:image/webp;base64,fixture"}]
        control.steer("chat", "turn", "", "client", check_turn=lambda: True, images=images)
        request = [row for row in pipe.messages if row["type"] == "request"][-1]
        self.assertEqual(request["params"]["input"], images)
        self.assertEqual(request["targetClientId"], "actual-owner")
        self.assertEqual(request["params"]["expectedTurnId"], "turn")

    def test_update_changes_only_next_turn_model(self):
        pipe = FakePipe()
        control = DesktopControl(lambda: pipe)
        self.assertEqual(control.read_model("chat"), "local-model")
        control.update_model("chat", "next-model")
        request = next(r for r in pipe.messages if r.get("method") == "thread-follower-update-thread-settings")
        self.assertEqual(request["params"], {"conversationId": "chat", "threadSettings": {"model": "next-model"}})
        self.assertEqual(request["version"], 2)

    def test_effort_only_does_not_overwrite_model_or_other_thread_settings(self):
        pipe = FakePipe()
        control = DesktopControl(lambda: pipe)
        self.assertEqual(control.read_model_settings("chat"), {"model": "local-model", "effort": "high"})
        control.update_settings("chat", effort="persistent")
        request = next(r for r in pipe.messages if r.get("method") == "thread-follower-update-thread-settings")
        self.assertEqual(request["params"], {"conversationId": "chat", "threadSettings": {"effort": "persistent"}})
        self.assertEqual(request["targetClientId"], "actual-owner")
        self.assertEqual(request["version"], 2)

    def test_missing_turn_does_not_connect(self):
        def forbidden():
            self.fail("must not connect")
        with self.assertRaisesRegex(DesktopIpcError, "confirmed_turn_required"):
            DesktopControl(forbidden).interrupt("chat", "")
