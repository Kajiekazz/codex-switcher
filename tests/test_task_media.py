"""Conversation media fixtures, no live accounts, IPC or model calls."""
import base64
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from PIL import Image

from codex_switcher import task_images
from codex_switcher.task_progress import ProgressReader, pending_questions, reply_text


def sample(kind="PNG", size=(440, 66)):
    out = io.BytesIO()
    Image.new("RGB", size, "teal").save(out, kind)
    return "data:image/" + kind.lower() + ";base64," + base64.b64encode(out.getvalue()).decode()


def event(kind, **kw):
    return dict(type="event_msg", payload={"type": kind, **kw})


def item(kind, *parts, turn="t1", **kw):
    return event("item_completed", turn_id=turn, item={"type": kind, "content": list(parts), **kw})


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
