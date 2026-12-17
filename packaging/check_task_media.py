"""Offline interactions with synthetic question cards and a generated attachment."""
import argparse
import base64
import io
from pathlib import Path
from urllib.parse import urlsplit, parse_qs

from PIL import Image, ImageDraw
from playwright.sync_api import expect, sync_playwright

from check_tasks import ROOT, ago, scenario, browser_launch_options


def picture(fmt):
    image = Image.new("RGB", (560, 315), "#1e2026")
    draw = ImageDraw.Draw(image)
    for i, height in enumerate((58, 154, 173, 105, 190, 236, 206, 258)):
        x = 30 + i * 64
        draw.rounded_rectangle((x, 285-height, x+48, 285), 9, fill="#28b896" if i < 5 else "#84d7c8")
    out = io.BytesIO()
    image.save(out, fmt)
    return out.getvalue()


def run(output):
    fixtures, details, a, b = scenario()
    current = details[a]
    turn = current["execution"]["turn_id"]
    questions = [
        dict(id="q1", title="图表在小屏上采用哪种布局？", options=["单列排列", "横向滚动"]),
        dict(id="q2", title="还需要保留哪些说明？", options=[]),
    ]
    block = dict(id="q", turn_id=turn, questions=questions)
    current.update(queue=[], queue_total=0, pending_questions=[block], messages=[
        dict(id="m", role="user", at=ago(3), images=["photo-1"], text="请调整这张图表的移动端布局。"),
        dict(**block, role="assistant", at=ago(2), text="图表在小屏上采用哪种布局？")])
    file = dict(name="chart.png", mimeType="image/png", buffer=picture("PNG"))
    url = "data:image/webp;base64," + base64.b64encode(picture("WEBP")).decode()
    writes, errors, sizes = [], [], []

    def intercept(route):
        req = route.request
        parts = urlsplit(req.url)
        path, query = parts.path, parse_qs(parts.query)
        if parts.netloc not in ("tasks.test", "127.0.0.1:38177"):
            errors.append(path)
            return route.abort()
        if req.method == "GET":
            if path == "/":
                return route.fulfill(content_type="text/html; charset=utf-8", path=ROOT/"codex_switcher/dashboard.html")
            if path == "/api/theme/events":
                return route.fulfill(content_type="text/event-stream", body='data: {"theme":"dark"}\n\n')
            if path == "/api/tasks/detail":
                return route.fulfill(json=details[query["thread_id"][0]])
            if path == "/api/tasks/image":
                assert query["id"] == ["photo-1"] and query["thread_id"] == [a]
                assert req.headers["x-switcher-task"] == "dashboard"
                sizes.append(query["size"][0])
                return route.fulfill(json=dict(ok=True, image=url))
            if path in fixtures:
                return route.fulfill(json=fixtures[path])
        elif path in ("/api/tasks/answer", "/api/tasks/message"):
            assert req.headers["x-switcher-task"] == "dashboard"
            body = req.post_data_json
            assert body["thread_id"] == a and body["confirm"] is True
            writes.append((path, body))
            if path.endswith("/answer"):
                assert body["answers"] == {"q1":"单列排列", "q2":"保留单位"}
                assert body["turn_id"] == turn and body["turn_state"] == "running" and body["message_id"] == "q"
                block["submitted"] = "accepted"
                return route.fulfill(json=dict(ok=True, state="accepted"))
            assert body["images"] == ["data:image/png;base64," + base64.b64encode(file["buffer"]).decode()]
            if body["mode"] == "steer":
                return route.fulfill(status=409, json=dict(error="turn_changed", message="回合已变化"))
            assert body["mode"] == "queue" and body["text"] == "保留我的草稿"
            return route.fulfill(json=dict(ok=True, state="queued"))
        errors.append(path)
        return route.abort()

    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True, **browser_launch_options())
        try:
            ctx = browser.new_context(locale="zh-CN", color_scheme="dark", service_workers="block",
                                      viewport=dict(width=1366, height=866))
            ctx.route("**/*", intercept)
            page = ctx.new_page()
            page.set_default_timeout(5000)
            page.on("pageerror", lambda e: errors.append(str(e)))
            loc = page.locator
            page.goto("https://tasks.test/#resumeQueue", wait_until="domcontentloaded")
            expect(loc("#tdQuestions")).to_be_visible()
            loc("#tdQuestions").click()
            expect(loc(".td-qa-submit button")).to_be_disabled()
            loc(".td-qa .td-choice").first.click()
            loc(".td-qa textarea").last.fill("保留单位")
            expect(loc(".td-qa-submit button")).to_be_enabled()
            loc("#tdFeed .td-photo img").click()
            expect(loc("#tdPhotoDialog")).to_be_visible()
            expect(loc("#tdPhotoHint")).to_have_text("对话图片")
            loc("#tdPhotoClose").click()
            assert "large" in sizes and "thumb" in sizes
            loc("#tdFiles").set_input_files(file)
            expect(loc("#tdAttachments img")).to_have_count(1)
            expect(loc("#tdSend")).to_be_enabled()
            loc("#tdText").fill("保留我的草稿")
            loc("#resumeQueueList .td-select").last.click()
            expect(loc("#tdAttachments")).to_be_hidden()
            expect(loc("#tdQuestions")).to_be_hidden()
            loc("#resumeQueueList .td-select").first.click()
            expect(loc("#tdAttachments img")).to_have_count(1)
            expect(loc("#tdText")).to_have_value("保留我的草稿")
            expect(loc(".td-qa textarea").last).to_have_value("保留单位")
            expect(loc(".td-qa input").first).to_be_checked()
            for width, height in ((1366,866), (390,844), (320,568)):
                page.set_viewport_size(dict(width=width,height=height))
                if width < 768 and not loc("#tdPane").is_visible():
                    loc("#resumeQueueList .td-select").first.click()
                expect(loc("#tdQuestions")).to_be_visible()
                loc("#tdQuestions").click()
                expect(loc(".td-qa-submit button")).to_be_enabled()
                bad = page.evaluate("""() => {
                    const nodes=['#app','#resumeQueue','#tdPane','#tdFeed','.td-qa','#tdAttachments','.td-compose'];
                    const bad = nodes.filter(s=>{const e=document.querySelector(s);return e.scrollWidth>e.clientWidth+2});
                    const rect = s => document.querySelector(s).getBoundingClientRect();
                    if(rect('#tdSend').bottom>=rect('.dock').top) bad.push('dock');
                    if(rect('#tdFeed').height<55) bad.push('height');
                    return bad;
                }""")
                page.screenshot(path=output/f"questions-{width}.png", animations="disabled")
                assert not bad, (width,bad)
            loc(".td-qa-submit button").evaluate("b=>{ b.click(); b.click(); }")
            expect(loc(".td-qa")).to_contain_text("回答已提交")
            expect(loc("#tdQuestions")).to_be_hidden()
            expect(loc("#tdText")).to_have_value("保留我的草稿")
            expect(loc("#tdAttachments img")).to_have_count(1)
            assert len(writes)==1
            loc("#tdSend").click()
            expect(loc("#tdMode")).to_have_value("review")
            expect(loc("#tdText")).to_have_value("保留我的草稿")
            expect(loc("#tdAttachments img")).to_have_count(1)
            loc("#tdMode").select_option("queue")
            loc("#tdSend").click()
            expect(loc("#tdText")).to_have_value("")
            expect(loc("#tdAttachments")).to_be_hidden()
            assert len(writes)==3 and writes[1][1]["request_id"] != writes[2][1]["request_id"]
            # Paste and drag must use the same staging/removal path.
            for action in ("paste", "drop"):
                page.evaluate("""async ([action, url])=>{
                    const bytes=Uint8Array.from(atob(url.split(',')[1]), c=>c.charCodeAt(0));
                    const dt = new DataTransfer();
                    dt.items.add(new File([bytes], 'clip.webp', {type:'image/webp'}));
                    const event = action === "paste" ? new ClipboardEvent(action,{clipboardData:dt,bubbles:true})
                                                     : new DragEvent(action,{dataTransfer:dt,bubbles:true});
                    document.querySelector('#tdText').dispatchEvent(event);
                }""", [action,url])
                expect(loc("#tdAttachments img")).to_have_count(1)
                loc(".td-remove-photo").click()
                expect(loc("#tdAttachments")).to_be_hidden()
            # Blocking plan prompts belong to the desktop's request connection.
            # Exercise both origins without following a URI or opening Codex.
            page.set_viewport_size(dict(width=1366,height=866))
            loc("#resumeQueueList .td-select").last.click()
            plan = dict(id="plan", turn_id=turn, reply_via="desktop", questions=[
                dict(id="p1", title="在哪里观看？", options=["电脑","手机"],
                     descriptions=["适合宽屏播放。","适合竖屏播放。"]),
                dict(id="p2", title="保留哪种布局？", options=["单列","双列"]),
                dict(id="p3", title="需要补充什么？", options=[])])
            current.update(messages=[dict(**plan, role="assistant", text="在哪里观看？", at=ago(1))],
                           pending_questions=[plan])
            current["execution"]["waiting_for_input"] = True
            fixtures["/api/goals"]["execution"][a]["waiting_for_input"] = True
            loc("#tdRefresh").click()
            expect(loc("#resumeQueueList .td-select").first).to_contain_text("待回答")
            loc("#resumeQueueList .td-select").first.click()
            expect(loc("#tdQuestions")).to_be_visible()
            expect(loc(".td-plan")).to_have_count(3)
            expect(loc(".td-qa")).to_contain_text("适合宽屏播放。")
            expect(loc(".td-qa")).to_contain_text("Codex 原会话")
            expect(loc(".td-qa button,.td-qa input,.td-qa textarea,.td-qa a")).to_have_count(0)
            for width,height in [(1366,866), (390,844), (320,568)]:
                page.set_viewport_size(dict(width=width,height=height))
                if not loc("#tdPane").is_visible():
                    loc("#resumeQueueList .td-select").first.click()
                loc("#tdQuestions").click()
                expect(loc(".td-plan-state")).to_be_in_viewport()
                assert loc(".td-qa").evaluate("e=>e.scrollWidth<=e.clientWidth+2")
                page.screenshot(path=output/f"plan-{width}.png", animations="disabled")
            page.set_viewport_size(dict(width=1366,height=866))
            page.goto("http://127.0.0.1:38177/#resumeQueue", wait_until="domcontentloaded")
            expect(loc(".td-qa a")).to_have_attribute("href","codex://threads/"+a)
            expect(loc(".td-qa a")).to_have_text("在 Codex 中回答")
            current["execution"].pop("waiting_for_input",None)
            fixtures["/api/goals"]["execution"][a].pop("waiting_for_input",None)
            current["pending_questions"] = []
            current["messages"].append(dict(id="verified", role="user", text="电脑", answers=[
                dict(id=q["id"], title=q["title"], answer=v)
                for q,v in zip(plan["questions"], ["电脑","单列","保留单位"])]))
            loc("#tdRefresh").click()
            expect(loc(".td-qa")).to_contain_text("已回答")
            expect(loc(".td-qa-answer")).to_have_count(3)
            expect(loc("#tdQuestions")).to_be_hidden()
            expect(loc("#resumeQueueList .td-select").first).not_to_contain_text("待回答")
            assert len(writes)==3
            assert not errors, errors
            print("OK: async + desktop Q&A, history, local/remote, drafts, media, no duplicates, 1366/390/320")
        finally:
            browser.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", type=Path, default=ROOT/"work/tasks-media")
    output = parser.parse_args().output
    output.mkdir(parents=True, exist_ok=True)
    run(output)
