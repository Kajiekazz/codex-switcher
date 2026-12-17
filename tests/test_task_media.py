"""Conversation media fixtures, no live accounts, IPC or model calls."""
import base64
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from PIL import Image

from codex_switcher import execution, task_images
from codex_switcher.task_progress import ProgressReader, pending_questions, reply_text


def sample(kind="PNG", size=(440, 66)):
    out = io.BytesIO()
    Image.new("RGB", size, "teal").save(out, kind)
    return "data:image/" + kind.lower() + ";base64," + base64.b64encode(out.getvalue()).decode()


def event(kind, **kw):
    return dict(type="event_msg", payload={"type": kind, **kw})


def item(kind, *parts, turn="t1", **kw):
    return event("item_completed", turn_id=turn, item={"type": kind, "content": list(parts), **kw})


def plan_prompt(turn="t1", call="call_outer", code=None):
    return dict(type="response_item", payload=dict(
        type="custom_tool_call", name="exec", status="completed", call_id=call,
        internal_chat_message_metadata_passthrough={"turn_id": turn},
        input=code or '''const r=await tools.message_user__request_user_input({questions:[
          {header:"场景",id:"use",question:"在哪看？",options:[
            {label:"电脑",description:"横屏，放在首页。"},
            {label:"手机",description:"竖屏"}]},
          {id:'tone',header:'风格',question:'画面风格？',options:[]},
          {id:"clip",header:"时长",question:"多长？",options:[]},
        ]});store("private-script-value",r);text(r);'''))


def plan_response(turn="t1"):
    return dict(type="retained_context", payload=dict(
        type="verified_answer", turn_id=turn, call_id="exec-inner-uuid",
        questions=[{"question": "在哪看？\n电脑: 横屏，放在首页。", "answer": "电脑"},
                   {"question": "画面风格？", "answer": "深色"},
                   {"question": "多长？", "answer": "两分钟"}]))


class ConversationMediaTests(unittest.TestCase):
    def setUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.path = Path(root.name) / "rollout.jsonl"
        patch = mock.patch("codex_switcher.task_progress.rollout_cursor", return_value={"path": str(self.path)})
        patch.start()
        self.addCleanup(patch.stop)
        self.reader = ProgressReader()
        self.current = dict(turn_id="t1", state="running")

    def add(self, *rows):
        with self.path.open("ab") as f:
            for row in rows:
                f.write(json.dumps(row, ensure_ascii=False).encode("utf8") + b"\r\n")
        return self.reader.read("one")

    def test_question_reply_and_partial_group_are_bound_to_the_turn(self):
        page = self.add(item("AgentMessage", id="call_3", delivery="async", questions=[
            {"title":"Start?", "options":["Left", {"label":"Right"}]}, {"title":"Why?"}]))
        block, = pending_questions(page, self.current)
        self.assertEqual(block["questions"][0]["options"], ["Left", "Right"])
        for change in ({"turn_id":"later"}, {"archived":True}, {"state":"unknown"}):
            self.assertFalse(pending_questions(page, {**self.current, **change}))
        for i, q in enumerate(block["questions"]):
            self.assertEqual(json.loads(q["id"]), ["request_user_input_async", "call_3", i])
            text = reply_text([dict(questionItemId=q["id"], question=q["title"], answer="sample")])
            page = self.add(item("UserMessage", dict(type="text", text=text)))
            self.assertEqual(page["messages"][-1]["text"], "sample")
            self.assertNotIn("send_user_message_question_reply", json.dumps(page))
            if not i:
                remaining, = pending_questions(page, dict(self.current, state="ended"))
                self.assertEqual(remaining["questions"], block["questions"][1:])
        self.assertFalse(pending_questions(page, self.current))

    def test_blocking_questions_while_waiting_then_verified_with_a_different_id(self):
        page = self.add(event("task_started", turn_id="t1"), plan_prompt())
        self.assertTrue(execution._rollout_state(self.path)["waiting_for_input"])
        block, = pending_questions(page, self.current)
        self.assertEqual(block["reply_via"], "desktop")
        self.assertEqual([q["title"] for q in block["questions"]], ["在哪看？", "画面风格？", "多长？"])
        self.assertEqual(block["questions"][0]["options"], ["电脑", "手机"])
        self.assertEqual(block["questions"][0]["descriptions"], ["横屏，放在首页。", "竖屏"])
        for change in ({"state": "ended"}, {"state": "interrupted"}, {"turn_id": "later"}, {"archived": True}):
            self.assertFalse(pending_questions(page, {**self.current, **change}))
        page = self.add(plan_response(), dict(type="response_item", payload=dict(
            type="custom_tool_call_output", call_id="call_outer", output="unrelated raw tool data")))
        self.assertFalse(pending_questions(page, self.current))
        self.assertFalse(execution._rollout_state(self.path).get("waiting_for_input"))
        answers = page["messages"][-1]["answers"]
        self.assertEqual([a["answer"] for a in answers], ["电脑", "深色", "两分钟"])
        self.assertEqual([a["id"] for a in answers], [q["id"] for q in block["questions"]])
        self.assertEqual(page["messages"], ProgressReader().read("one")["messages"])
        self.assertFalse(any(s in json.dumps(page) for s in (
            "private-script-value", "raw tool data", "exec-inner", "verified_answer", "tools.message_user")))
        page = self.add(plan_prompt(call="call_second"))
        again, = pending_questions(page, self.current)
        self.assertNotEqual(again["id"], block["id"])
        self.assertTrue(execution._rollout_state(self.path)["waiting_for_input"])
        self.add(event("task_complete", turn_id="t1"), event("task_started", turn_id="later"))
        self.assertFalse(execution._rollout_state(self.path).get("waiting_for_input"))

    def test_plan_function_call_and_redaction(self):
        args = dict(questions=[dict(id="choice", header="用途", question="Which?", options=[
            dict(label="One", description="Bearer private-value")])])
        page = self.add(dict(type="response_item", payload=dict(
            type="function_call", name="request_user_input", call_id="call_direct", turn_id="t1",
            arguments=json.dumps(args))))
        block, = pending_questions(page, self.current)
        self.assertEqual(block["questions"][0]["descriptions"], ["〔已隐藏敏感内容〕"])
        self.assertEqual(block["reply_via"], "desktop")
        self.assertNotIn("private-value", json.dumps(page))

    def test_only_data_literals_and_matched_public_answers_are_displayed(self):
        prefix = "await tools.message_user__request_user_input("
        data = '{questions:[{id:"x",question:"private",options:[]}]}'
        for bad in (
                'text("' + prefix + '");', 'if (false) ' + prefix + data + ")",
                prefix + data.replace('"private"', "readFile()") + ")",
                prefix + data.replace('options:', 'isSecret:true,options:') + ")",
                prefix + data.replace('options:', 'is_secret:true,is_secret:false,options:') + ")",
                prefix + data.replace('"private"', 'dynamicName') + ")",
                prefix + data.replace('"private"', '"private" + variable') + ")",
                prefix + data.replace('"private"', 'null') + ")",
                prefix + data + ",otherArg)", prefix + data[:-1]):
            self.assertFalse(self.add(plan_prompt(code=bad))["messages"])
        mismatch = plan_response()
        mismatch["payload"]["questions"][1].update(question="Unrelated", answer="hidden")
        page = self.add(plan_response(), plan_prompt(), plan_response(turn="foreign"), mismatch)
        self.assertEqual(len(page["messages"]), 1)
        self.assertNotIn("hidden", json.dumps(page))
        self.assertTrue(pending_questions(page, self.current))

    def test_plan_history_after_compaction_larger_than_a_tail_window(self):
        other = dict(type="compacted", payload={"replacement_history": ["x" * 14_000_000]})
        page = self.add(plan_prompt(), plan_response(), other,
                        item("AgentMessage", dict(type="text", text="after"), turn="t2"))
        self.assertEqual([row["role"] for row in page["messages"]], ["assistant", "user", "assistant"])
        self.assertFalse(page["before"])
        self.assertFalse(pending_questions(page, dict(turn_id="t2", state="running")))

    def test_verified_pair_is_not_split_by_the_message_limit(self):
        page = self.add(plan_prompt(), plan_response(),
                        *(event("agent_message", message=str(i)) for i in range(31)))
        older = self.reader.read("one", page["before"])
        self.assertEqual(len(page["messages"]), 31)
        self.assertEqual([row["role"] for row in older["messages"]], ["assistant", "user"])
        self.assertFalse(pending_questions(older, self.current))

    def test_no_private_questions_or_raw_tool_responses(self):
        page = self.add(item("AgentMessage", id="call", questions=[{"title":"Enter", "isSecret":True}]),
                        item("FunctionCall", dict(type="image", url=sample())),
                        event("user_message", message="<send_user_message_question_reply>invalid"),
                        event("item_completed", item={"type":"UserMessage", "content": 1}),
                        event("item_completed", item={"type":"AgentMessage","id":"bad id", "questions":[{"title":"?"}]}))
        self.assertEqual(page["messages"], [])

    def test_user_clipboard_pair_thumb_and_large_are_scoped_to_the_chat(self):
        url = sample()
        text = "# Files mentioned by the user:\nC:/private/File.png\n## My request:\nDescribe"
        page = self.add(dict(type="response_item", payload={"type":"message", "role":"user",
                              "content":[dict(type="input_image", image_url=url)]}),
                        item("UserMessage", dict(type="text", text=text), dict(type="local_image", path="C:/private/File.png")))
        row, = page["messages"]
        self.assertEqual(row["text"], "Describe")
        self.assertNotIn("private", json.dumps(page))
        self.assertNotIn("base64", json.dumps(page))
        handle, = row["images"]
        for large, width in ((False, 300), (True, 440)):
            result = self.reader.image("one", handle, large=large)
            header, payload = result.split(",")
            self.assertEqual(header, "data:image/webp;base64")
            with Image.open(io.BytesIO(base64.b64decode(payload))) as img:
                self.assertEqual(img.width, width)
        for tid, key in (("two", handle), ("one", "file:///C:/foo"), ("one", handle + "a")):
            with self.assertRaises(ValueError):
                self.reader.image(tid, key)
        self.path.write_bytes(self.path.read_bytes().replace(b"Describe", b"Replaced"))
        with self.assertRaises(ValueError):
            self.reader.image("one", handle)

    def test_unavailable_images_never_fetch_files_urls_or_tool_output(self):
        page = self.add(dict(type="response_item", payload={"type":"message", "role":"tool",
                              "content":[dict(type="input_image", image_url=sample())]}),
                        item("UserMessage", dict(type="local_image", path=str(self.path))),
                        item("AgentMessage", dict(type="image", url="https://invalid.test/x")))
        self.assertEqual(len(page["messages"]), 2)
        for row in page["messages"]:
            with self.assertRaises(ValueError):
                self.reader.image("one", row["images"][0])

    def test_generated_image_and_append_keep_handles_out_of_text(self):
        original = sample()
        page = self.add(event("image_generation_end", result=original.partition(",")[2]))
        row, = page["messages"]
        self.assertEqual(row["role"], "assistant")
        handle, = row["images"]
        self.assertTrue(self.reader.image("one", handle).startswith("data:image/webp;"))
        updated = self.add(event("agent_message", message="done"))
        self.assertEqual(updated["messages"][0], row)
        self.assertNotIn(original.partition(",")[2], json.dumps(updated))

    def test_image_inputs_have_bounded_type_size_count_and_dimensions(self):
        for kind in ("JPEG", "PNG", "WEBP", "GIF"):
            url = sample(kind)
            self.assertEqual(task_images.inputs([url]), [{"type":"image", "url":url}])
        bad = ("file:///private", "https://invalid.test/a.png", "data:image/svg+xml;base64,AAA=",
               "data:image/png;base64,@@@", sample().replace("png", "jpeg"), sample(size=(12500, 1)), 0)
        for invalid in (None, {}, [sample()] * 5, *([v] for v in bad)):
            with self.assertRaises(ValueError):
                task_images.inputs(invalid)
        with mock.patch.object(task_images, "MAX_BYTES", 1):
            with self.assertRaises(ValueError):
                task_images.inputs([sample()])
