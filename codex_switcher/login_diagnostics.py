"""Public, bounded failure summaries for official Codex login.

Only fixed categories and display messages may leave this module. CLI output,
including an authorization URL, must never be interpolated into a message.
"""
from __future__ import annotations

import re
from pathlib import Path


DEVICE_ERRORS = {
    "device_network_error": "Codex 未能发送设备授权请求。请检查网络和代理，连接恢复后再发起授权。",
    "device_request_expired": "本次设备授权已过期，请重新发起登录。上一次的验证码不能继续使用。",
    "device_approval_declined": "本次设备授权未获同意，请在官方页面核对账号和工作区。",
    "device_request_rejected": "授权服务拒绝了本次请求。请查看官方页面提示，避免连续提交。",
    "device_rate_limited": "授权请求过于频繁，请等待服务恢复后再操作。",
    "account_deactivated": "该账号已被 OpenAI 封禁或停用（account_deactivated），无法继续登录。",
}
SMS_HANDOFFS = {
    "sms_timeout": "等待短信超时。请在原验证窗口核对提示，并确认短信订单状态。",
    "sms_failed": "短信验证未完成。请核对验证窗口和短信订单状态。",
    "sms_no_numbers": "短信服务暂时不可用。请在原验证窗口按提示完成验证。",
    "sms_no_balance": "短信服务余额不足。请在原验证窗口按提示完成验证。",
    "sms_not_configured": "此账号需要短信验证。请在原验证窗口按提示操作。",
    "sms_code_rejected": "页面未接受本次短信验证码，请在原验证窗口核对提示。",
    "sms_number_rejected": "页面未接受本次手机号验证，请在原验证窗口核对提示。",
    "sms_code_unexpected": "无法确认当前短信验证对应的请求，请在原验证窗口核对。",
}
_ANSI = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")


def device_failure(tail: str) -> str | None:
    """Classify terminal errors only, ignoring instructions printed at startup."""
    cleaned = _ANSI.sub("", tail[-4096:]).casefold()
    for line in reversed(cleaned.splitlines()):
        if not re.search(r"\b(?:error|failed|failure|denied|expired_token|access_denied|account_deactivated|account_deleted|user_deactivated)\b", line):
            continue
        # Query values, addresses and identifiers are not diagnostics.
        line = re.sub(r"https?://\S+", "", line)
        if any(hint in line for hint in ("account_deactivated", "account_deleted", "user_deactivated")):
            return "account_deactivated"
        if re.search(r"\b(?:http(?: status)?|status(?: code)?|response|error)[: =]+429\b", line) or any(
            hint in line for hint in ("too many requests", "rate limit", "rate_limit")
        ):
            return "device_rate_limited"
        if "access_denied" in line or "authorization denied" in line:
            return "device_approval_declined"
        if any(hint in line for hint in ("expired_token", "device code expired", "device code has expired",
                                         "device authorization expired", "device authorization has expired")):
            return "device_request_expired"
        if re.search(r"\b(?:http(?: status)?|status(?: code)?|response|error)[: =]+40[13]\b", line):
            return "device_request_rejected"
        if any(hint in line for hint in (
            "error sending request", "failed to send request", "connection refused",
            "connection reset", "dns error", "error trying to connect", "network is unreachable",
            "connection timed out", "request timed out", "tls handshake",
        )):
            return "device_network_error"
    return None


def old_device_failure(directory: Path, session_id: str) -> str | None:
    """Recover a category for older generic errors without trusting stored paths."""
    if not re.fullmatch(r"[0-9a-f]{12}", session_id):
        return None
    try:
        root = directory.resolve()
        log = root / session_id / "cli.log"
        if log.resolve() != log or not log.is_file():
            return None
        with log.open("rb") as stream:
            stream.seek(0, 2)
            stream.seek(max(0, stream.tell() - 4096))
            return device_failure(stream.read(4096).decode("utf-8", "replace"))
    except (OSError, ValueError, RuntimeError):
        return None
