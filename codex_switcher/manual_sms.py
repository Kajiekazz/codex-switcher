"""One local, user-confirmed SMS order, independent of login and test orders."""

from __future__ import annotations

import math
import secrets
import threading
import time

from . import config, sms


RESULT_SECONDS = 300
_ERRORS = {
    "no_numbers": "平台暂无可用号码，可检查国家和价格上限。",
    "no_balance": "接码平台余额不足。",
    "bad_key": "平台凭据无效，请检查接码设置。",
    "bad_request": "平台拒绝了取号参数，请检查服务码和国家。",
    "prohibited": "平台不提供此服务。",
    "not_configured": "请先配置接码平台和凭据。",
}


class ManualSms:
    def __init__(self, guard):
        self._guard = guard
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._worker = self._expiry = None
        self._closed = False
        self._reset()

    def _reset(self):
        if self._expiry:
            self._expiry.cancel()
            self._expiry = None
        self._client = None
        self._phone = self._code = self._message = ""
        self._release_at = 0
        self._move("idle")

    def _move(self, state, deadline=0):
        self._state = state
        self._deadline = deadline
        self._revision = secrets.token_hex(12)

    def _snapshot(self):
        if self._state == "idle":
            current = sms.SmsClient.current()
            if self._client != current:
                self._client = current
                self._move("idle")
        client = self._client
        return {
            "ok": True, "state": self._state, "revision": self._revision,
            "configured": bool(client.base and client.key and client.service),
            "provider": client.name, "service": client.service, "country": client.country,
            "max_price": client.max_price, "reusable": client.reusable,
            "phone": self._phone, "code": self._code, "message": self._message,
            "remaining": max(0, math.ceil(self._deadline - time.monotonic())),
        }

    def snapshot(self):
        with self._lock:
            return self._snapshot()

    def change(self, action, revision):
        with self._lock:
            before = self._snapshot()
            # Bind the user's confirmation to the settings and order they saw.
            if self._closed or revision != self._revision:
                raise sms.SmsError("stale_order", "订单或接码设置已变化，请核对后再操作。")
            if action == "acquire" and self._state == "idle":
                if not before["configured"]:
                    raise sms.SmsError("not_configured", _ERRORS["not_configured"])
                self._move("acquiring")
                self._stop.clear()
                self._worker = threading.Thread(
                    target=self._run, name="manual-sms", daemon=True,
                    args=(self._client, config.sms_code_wait(), config.sms_poll_interval()),
                )
                try:
                    self._worker.start()
                except RuntimeError:
                    self._reset()
                    raise sms.SmsError("start_failed", "暂时无法启动取号，请稍后再试。") from None
            elif action == "release" and self._state == "waiting":
                self._message = ""
                self._move("releasing", self._release_at)
                self._stop.set()
            elif action == "clear" and self._expiry:
                self._reset()
            else:
                raise sms.SmsError("invalid_action", "当前订单无法执行此操作。")
            return self._snapshot()

    def _expire(self, revision):
        with self._lock:
            if revision == self._revision:
                self._reset()

    def _finish(self, state, message=""):
        with self._lock:
            if self._closed:
                self._reset()
                return
            self._move(state, time.monotonic() + RESULT_SECONDS)
            self._message = message
            if state != "received":
                self._phone = ""
            self._expiry = threading.Timer(RESULT_SECONDS, self._expire, args=(self._revision,))
            self._expiry.daemon = True
            self._expiry.start()

    def _run(self, client, wait, interval):
        with self._guard.using("正在处理手动取号") as allowed:
            if not allowed or self._stop.is_set():
                self._finish("failed", "服务正在退出或更新，未取号。")
                return
            try:
                order, phone = client.take()
            except Exception as exc:
                # Responses may contain secrets. Never retry an ambiguous purchase.
                reason = exc.code if isinstance(exc, sms.SmsError) else ""
                self._finish("failed", _ERRORS.get(reason, "未确认取号结果，请先到平台核对订单，避免重复扣费。"))
                return
            started = time.monotonic()
            deadline = started + wait
            with self._lock:
                self._phone = phone
                self._release_at = started + (sms.MIN_CANCEL_DELAY if client.name == "grizzly" else 0)
                self._move("waiting", deadline)
            failed = False
            while not self._stop.is_set() and time.monotonic() < deadline:
                try:
                    code = client.poll(order)
                except Exception as exc:
                    if isinstance(exc, sms.SmsError) and exc.code in ("cancelled", "no_activation"):
                        self._finish("released", "平台已关闭订单，请在平台核对扣费。")
                        return
                    # A transient read failure must never trigger another purchase.
                    failed = True
                    with self._lock:
                        if self._state == "waiting":
                            self._message = "暂时无法查询短信，正在重试本单。"
                else:
                    if failed:
                        with self._lock:
                            self._message = ""
                        failed = False
                    if code:
                        # A code can arrive during a release request. Keep the receipt.
                        with self._lock:
                            self._code = code
                            self._move("finishing")
                        try:
                            client.status(order, 6)
                        except Exception:
                            self._finish("received", "已收到短信，订单完成状态请在平台核对。")
                        else:
                            self._finish("received")
                        return
                self._stop.wait(min(interval, max(0, deadline - time.monotonic())))
            with self._lock:
                cancelled = self._stop.is_set()
                self._message = ""
                self._move("releasing", self._release_at)
            time.sleep(max(0, self._release_at - time.monotonic()))
            try:
                client.release(order)
            except Exception:
                self._finish("failed", "未确认号码已释放，请到接码平台核对订单和扣费。")
            else:
                reason = "" if cancelled else ("查询短信失败，" if failed else "等待超时，")
                self._finish("released", reason + "已提交释放请求，扣费以平台记录为准。")

    def close(self):
        with self._lock:
            self._closed = True
            self._stop.set()
            if self._expiry:
                self._reset()
            worker = self._worker
        if worker and worker.is_alive():
            worker.join(timeout=1)
