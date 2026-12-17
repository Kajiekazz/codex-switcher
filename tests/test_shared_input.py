"""A browser can only resolve the exact public request on its owning service."""
import copy
import json
import tempfile
import unittest
from contextlib import nullcontext
from pathlib import Path
from unittest import mock

from codex_switcher import shared_input as live
from codex_switcher.shared_input import _endpoint
from codex_switcher.task_progress import display_text


class SharedInputTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.log = self.root / "rollout.jsonl"
        self.endpoint = (self.root / "control.sock", 1, 2, 3)
        self.fields = [
            dict(id="layout", header="Layout", question="Choose a layout",
                 options=[dict(label="List", description="One column")]),
            dict(id="info", header="Details", question="Anything else?", options=[]),
        ]
        self.values = ["自定义", "保留说明"]
        self.request = dict(method="item/tool/requestUserInput", id=0, params=dict(
            threadId="chat", turnId="turn", isBlocking=True, itemId="call_outer",
            questions=[dict(q, isSecret=False, isOther=True) for q in self.fields]))
        status = dict(thread=dict(id="chat", status=dict(type="active", activeFlags=["waitingOnUserInput"])))
        self.client = mock.Mock()
        self.client.call.side_effect = lambda m, p: {"data": ["chat"]} if m == "thread/loaded/list" else status
        self.client.wait.side_effect = self.wait
        self.client.send.side_effect = lambda _: self.verify()
        self.service = live.SharedInput()
        self.endpoint_probe = self.enterContext(mock.patch.object(live, "_endpoint", return_value=self.endpoint))
        self.connect = self.enterContext(mock.patch.object(live, "_connect", return_value=nullcontext(self.client)))
        self.enterContext(mock.patch.object(live, "rollout_cursor", side_effect=lambda _: {
            "path": str(self.log), "offset": self.log.stat().st_size}))
        self.write_prompt()

    def write_prompt(self, code=False):
        fields = json.dumps(dict(questions=self.fields))
        if code:
            payload = dict(type="custom_tool_call", name="exec",
                           input=f"text(await tools.message_user__request_user_input({fields}));")
        else:
            payload = dict(type="function_call", name="request_user_input", arguments=fields)
        payload.update(turn_id="turn", call_id="call_outer")
        line = json.dumps(dict(type="response_item", payload=payload)).encode()
        self.log.write_bytes(b"{}\n" + line + b"\n")
        public = live.plan_questions.visible(live.plan_questions.parse(line), display_text)
        self.block = dict(id="3", turn_id="turn", questions=public["questions"], reply_via="desktop")

    def verify(self, values=None, turn="turn", item=None):
        questions = [dict(question=q["question"], answer=a) for q, a in zip(self.fields, values or self.values)]
        record = dict(type="retained_context", payload=dict(
            type="verified_answer", turn_id=turn, call_id=item or self.request["params"]["itemId"],
            questions=questions))
        with self.log.open("ab") as out:
            out.write(json.dumps(record).encode() + b"\n")

    def wait(self, matches):
        if matches(self.request):
            return self.request
        for tid, req in [("other", 0), ("chat", 1), ("chat", self.request["id"])]:
            event = dict(method="serverRequest/resolved", params=dict(threadId=tid, requestId=req))
            if matches(event):
                self.assertEqual((tid, req), ("chat", self.request["id"]))
                return event
        raise TimeoutError

    def preview(self):
        return self.service.preview("chat", self.block)

    def submit(self, token, check=lambda: True):
        return self.service.submit("chat", self.block, token, self.values, check)

    def test_preview_is_cached_but_submit_reconnects_and_sends_only_rpc_result(self):
        token = self.preview()
        self.assertRegex(token, "^[a-f0-9]{64}$")
        self.assertEqual(self.preview(), token)
        self.connect.assert_called_once()
        self.client.send.assert_not_called()
        self.submit(token)
        self.assertEqual(self.connect.call_count, 2)
        self.client.send.assert_called_once_with(dict(id=0, result={"answers": {
            "layout": {"answers": ["自定义"]}, "info": {"answers": ["保留说明"]}}}))
        self.assertEqual([c.args[0] for c in self.client.call.call_args_list],
                         ["thread/loaded/list", "thread/read", "thread/resume"] * 2)

    def test_code_mode_uses_stable_inner_item_id(self):
        self.write_prompt(code=True)
        self.request["params"]["itemId"] = "exec-a987e55a-848a-4303-af35-674a7789f781"
        token = self.preview()
        self.assertTrue(token)
        self.submit(token)
        self.request["params"]["itemId"] = "exec-2987e55a-848a-4303-af35-674a7789f781"
        with self.assertRaises(live.Unavailable):
            self.submit(token)
        self.client.send.assert_called_once()

    def test_missing_or_inactive_service_cannot_start_a_chat(self):
        self.endpoint_probe.return_value = None
        self.assertIsNone(self.preview())
        self.connect.assert_not_called()
        self.endpoint_probe.return_value = self.endpoint
        for calls in [[{"data": ["other"]}], [{"data": ["chat"]}, {"thread": {"id": "chat",
                      "status": {"type": "active", "activeFlags": []}}}]]:
            self.service = live.SharedInput()
            self.client.call.reset_mock()
            self.client.call.side_effect = calls
            self.assertIsNone(self.preview())
            self.assertEqual(self.client.call.call_count, len(calls))
        self.client.send.assert_not_called()

    def test_never_confuse_approvals_secrets_different_turns_or_changed_options(self):
        token = self.preview()
        original = self.request
        for change in ({"threadId":"other"}, {"turnId":"other"}, {"itemId":"different"},
                       {"isBlocking":False}, {"questions":[]},
                       {"questions":[dict(self.fields[0],isSecret=True),original["params"]["questions"][1]]}):
            self.request = dict(original, params=dict(original["params"], **change))
            with self.assertRaises(live.Unavailable):
                self.submit(token)
        self.request = dict(original, method="item/commandExecution/requestApproval")
        with self.assertRaises(live.Unavailable):
            self.submit(token)
        self.request = dict(original, id=1)
        with self.assertRaises(live.Unavailable):
            self.submit(token)
        self.request = copy.deepcopy(original)
        self.request["params"]["questions"][0]["options"][0]["description"] = "Changed"
        with self.assertRaises(live.Unavailable):
            self.submit(token)
        self.request = original
        with self.assertRaises(live.Unavailable):
            self.submit(token, lambda: False)
        self.client.send.assert_not_called()

    def test_resolved_or_broken_pipe_alone_is_not_success(self):
        token = self.preview()
        self.client.send.side_effect = lambda _: self.verify(["other answer", "保留说明"])
        with self.assertRaises(live.Unconfirmed):
            self.submit(token)
        self.client.send.side_effect = BrokenPipeError()
        with self.assertRaises(live.Unconfirmed):
            self.submit(token)

    def test_regular_file_is_not_a_socket(self):
        path = self.root / "app-server-control" / "app-server-control.sock"
        path.parent.mkdir()
        path.touch()
        with mock.patch.object(live.config, "state_db_path", return_value=self.root / "state.sqlite"):
            self.assertIsNone(_endpoint())
