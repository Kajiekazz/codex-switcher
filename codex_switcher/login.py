"""Device-code and Team browser OAuth login assistant.

Safety design:
- Both device login and the OAuth app-server use an isolated `CODEX_HOME`
  under the CodexSwitcher data directory. It never writes the real
  ~/.codex/auth.json.
- The resulting auth.json is stored as an encrypted snapshot in the account
  store. It is not copied to the live ~/.codex/auth.json.
- The assistant is disabled unless CODEX_SWITCHER_ENABLE_LOGIN=1.
"""

from __future__ import annotations

import hashlib
import json
import os
import queue
import re
import socket
import subprocess
import sys
import threading
import time
import uuid
from collections import deque
from urllib.parse import urlparse
from dataclasses import dataclass, field
from pathlib import Path

from . import config
from . import sms as sms_client
from .accounts import mask_email, totp_code, totp_remaining
from .auth_state import read_auth_state, read_auth_state_bytes
from .identity import is_team_plan
from .login_diagnostics import DEVICE_ERRORS, SMS_HANDOFFS, device_failure, old_device_failure
from .store import AccountStore

ANSI_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
DEVICE_CODE_RE = re.compile(r"\b([A-Z0-9]{4}-[A-Z0-9]{4,6})\b")
DEVICE_URL_RE = re.compile(r"https://auth\.openai\.com/codex/device")

DEFAULT_DEVICE_URL = "https://auth.openai.com/codex/device"
ACTIVE_STATUSES = {"starting", "waiting_for_browser", "waiting_for_cli", "waiting_for_input"}
EMAIL_INPUT_SELECTOR = 'input[type="email"]:visible, input[name="email"]:visible, input[autocomplete="username"]:visible, input[name="username"]:visible'
PASSWORD_INPUT_SELECTOR = 'input[type="password"]:visible'
OTP_INPUT_SELECTOR = ('input[autocomplete="one-time-code"]:visible, input[inputmode="numeric"]:visible, '
                      'input[name="code"]:visible, input[placeholder*="验证码"]:visible')
PASSWORD_LOGIN_LABEL = re.compile(
    r"^(?:(?:改为使用|改用|使用|通过|用)\s*(?:密码|密碼)\s*(?:登录|登入|继续|繼續)?|"
    r"(?:密码|密碼)\s*(?:登录|登入|继续|繼續)|"
    r"(?:use|enter|continue with|log in with|sign in with)\s+(?:a\s+|your\s+)?password(?:\s+instead)?)$",
    re.IGNORECASE,
)
PASSWORD_LOGIN_LINK_SELECTOR = (
    'a[href="/log-in/password"], '
    'a[href^="/log-in/password?"], '
    'a[href="https://auth.openai.com/log-in/password"], '
    'a[href^="https://auth.openai.com/log-in/password?"]'
)
# The official callback uses a fixed local port. Keep ownership until cleanup,
# including while the user is entering an OTP or choosing a workspace.
_BROWSER_AUTH_LOCK = threading.Lock()


def _redact_login_output(text):
    text = re.sub(r"\?[^\s]*", "?<redacted>", str(text))
    text = re.sub(r"(?i)\bBearer\s+[^\s\"']+", "Bearer <redacted>", text)
    text = re.sub(
        r"""(?i)(["']?(?:access_token|refresh_token|id_token|client_secret|code_verifier)["']?\s*[:=]\s*["']?)[^"',\s}]+""",
        r"\1<redacted>", text,
    )
    return DEVICE_CODE_RE.sub("<device-code>", text)


SUBMIT_ERROR_MARKERS = (
    "incorrect",
    "wrong email",
    "wrong password",
    "invalid code",
    "code expired",
    "too many attempts",
    "密码不正确",
    "密码错误",
    "电子邮件或密码不正确",
    "邮箱或密码不正确",
    "验证码不正确",
    "验证码错误",
    "验证码已过期",
    "代码不正确",
    "尝试次数过多",
)


def _email_verification_step(url, normalized_body):
    return (urlparse(url).path.rstrip("/") == "/email-verification"
            or any(label in normalized_body.casefold() for label in (
                "checkyouremail", "verifyyouremail", "checkyourinbox", "查看你的邮箱", "查看您的邮箱",
                "检查你的邮箱", "检查你的收件箱"))
            or ("一次性验证码" in normalized_body and "邮箱" in normalized_body))


def _is_totp_step(url: str, body: str, normalized_body: str) -> bool:
    if is_account_deactivated(body):
        return False
    path = urlparse(url).path.rstrip("/").lower()
    if any(segment in path for segment in ("/mfa", "/two-factor", "/totp", "/authenticator")):
        return True
    return (
        "查看你的身份验证器应用" in normalized_body
        or "身份验证器" in normalized_body
        or "验证器应用" in normalized_body
        or "authenticator" in (body or "").lower()
    )


def _has_submit_error(body: str, normalized_body: str) -> bool:
    lowered = (body or "").lower()
    norm_lowered = (normalized_body or "").lower()
    return any(marker in lowered or marker in norm_lowered for marker in SUBMIT_ERROR_MARKERS)


def _login_key(email, identity_type="personal", profile_id=None, workspace_id=None):
    if profile_id:
        return str(profile_id)
    if identity_type == "team" or workspace_id:
        return email.casefold() + "|" + identity_type + "|" + str(workspace_id or "new")
    return email.casefold()


class BrowserAuthProcess:
    """Owned app-server login, exposing the small Popen interface used below."""

    stdout = None

    def __init__(self, server, login_id, output):
        self.server, self.login_id, self.output = server, login_id, output
        self.failed = False
        self.closed = False

    def poll(self):
        notice = self.server.wait_notification(
            lambda n: n.get("method") == "account/login/completed" and
            (n.get("params") or {}).get("loginId") == self.login_id, timeout=0)
        if notice and not (notice.get("params") or {}).get("success"):
            self.failed = True
            self.output.add("Browser authorization failed; retry the workspace login.\n")
        return 1 if self.failed else self.server.proc.poll()

    def terminate(self):
        if self.closed:
            return
        self.closed = True
        try:
            self.server.request("account/login/cancel", {"loginId": self.login_id}, timeout=2)
        except Exception:
            pass
        finally:
            self.server.close()

    kill = terminate

    def wait(self, timeout=None):
        return self.server.proc.wait(timeout=timeout)


def _wait_for_callback_port(cancel_event=None, *, wait_seconds=60.0, progress=None):
    """Wait without replacing another application's pending authorization."""
    deadline = time.monotonic() + max(0.0, wait_seconds)
    waiting = False
    while True:
        if cancel_event is not None and cancel_event.is_set():
            raise LoginError("cancelled", "登录已取消")
        busy = False
        for family, address in ((socket.AF_INET, "127.0.0.1"), (socket.AF_INET6, "::1")):
            try:
                with socket.socket(family, socket.SOCK_STREAM) as probe:
                    probe.settimeout(.2)
                    if probe.connect_ex((address, 1455)) == 0:
                        busy = True
                        break
            except OSError:
                continue
        if not busy:
            if waiting and progress:
                progress("starting_browser_auth", "登录通道已释放，正在准备工作区授权")
            return
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise LoginError("callback_port_busy", "本机登录回调端口仍被其他授权占用，等待已超时；请完成或取消该授权后重试")
        if not waiting and progress:
            progress("waiting_for_callback_slot", f"本机登录通道正被其他授权使用，释放后会自动继续（最多等待 {wait_seconds:g} 秒）")
        waiting = True
        pause = min(.5, remaining)
        if cancel_event is not None:
            if cancel_event.wait(pause):
                raise LoginError("cancelled", "登录已取消")
        else:
            time.sleep(pause)


def start_browser_auth(codex_home, *, workspace_id=None, cancel_event=None, server_factory=None,
                       wait_seconds=60.0, progress=None):
    """Use the official OAuth callback without auto-opening a second browser.

    PKCE, state and the token exchange remain inside Codex. Only this isolated
    child reads the temporary file credential configuration.
    """
    from .appserver import AppServerSession
    if cancel_event is not None and cancel_event.is_set():
        raise LoginError("cancelled", "登录已取消")
    if server_factory is None:
        # Codex tries GET /cancel on 1455 before its 1457 fallback. Wait for
        # another application's login instead of allowing it to be cancelled.
        _wait_for_callback_port(cancel_event, wait_seconds=wait_seconds, progress=progress)
    codex_home = Path(codex_home)
    codex_home.mkdir(parents=True, exist_ok=True)
    settings = 'cli_auth_credentials_store = "file"\n'
    if workspace_id:
        settings += "forced_chatgpt_workspace_id = " + json.dumps(workspace_id) + "\n"
    (codex_home / "config.toml").write_text(settings, encoding="utf-8")
    env = os.environ.copy()
    env["CODEX_HOME"] = str(codex_home)
    for name in ("OPENAI_API_KEY", "CODEX_API_KEY", "CODEX_ACCESS_TOKEN"):
        env.pop(name, None)
    server = None
    try:
        server = (server_factory or AppServerSession)(env=env, cwd=codex_home)
        server.initialize()
        server.notify("initialized", {})
        if cancel_event is not None and cancel_event.is_set():
            raise LoginError("cancelled", "登录已取消")
        result = server.request("account/login/start", {"type": "chatgpt"}, timeout=30)
        url = (result or {}).get("authUrl") or ""
        parsed = urlparse(url)
        if (parsed.scheme != "https" or parsed.hostname != "auth.openai.com" or
                parsed.username or parsed.password or not (result or {}).get("loginId")):
            raise LoginError("invalid_authorization_url", "Codex 未返回有效的官方授权地址，请更新 Codex 后重试")
        output = ProcessOutput(codex_home / "cli.log")
        output.add("Browser OAuth callback ready.\n")
        return BrowserAuthProcess(server, result["loginId"], output), None, url, output
    except Exception as exc:
        if server is not None:
            server.close()
        if isinstance(exc, LoginError):
            raise
        if any(marker in str(exc).lower() for marker in ("method not found", "unknown method", "unsupported method")):
            raise LoginError("browser_auth_unsupported", "此版本不支持自动浏览器授权，改用系统浏览器完成登录") from None
        detail = _redact_login_output(str(exc))[:600]
        lower = str(exc).lower()
        if any(marker in lower for marker in ("address already in use", "address in use", "10048", "only one usage of each socket")):
            raise LoginError("callback_port_busy", "本机授权回调端口被占用，请完成或取消已有授权后重试", detail) from None
        if "10013" in lower or (any(marker in lower for marker in ("socket", "bind", "listen")) and
                                any(marker in lower for marker in ("access permissions", "permission denied"))):
            raise LoginError("callback_port_unavailable", "本机授权端口无法绑定，请检查系统权限或端口保留", detail) from None
        if any(marker in lower for marker in ("timed out", "timeout")):
            raise LoginError("browser_auth_timeout", "Codex 授权服务响应超时，请重试；这不代表端口被占用", detail) from None
        raise LoginError("browser_auth_start_failed", "无法启动浏览器授权，请重试；具体原因见本次登录的错误详情", detail) from None

# Phone verification shows up on the Codex OAuth path only. Match the URL
# first (cheap and stable) and fall back to page copy for localized variants.
PHONE_URL_MARKERS = (
    "phone-verification",
    "phone_verification",
    "add-phone",
    "add_phone",
    "/phone",
)
PHONE_BODY_MARKERS = (
    "verify your phone",
    "verify your phone number",
    "enter your phone number",
    "add a phone number",
    "add your phone number",
    "phone number verification",
    "验证你的手机号",
    "验证您的手机号",
    "验证手机号",
    "输入手机号",
    "请输入手机号",
    "添加手机号",
    "添加手机号码",
    "手机号码验证",
    "电话号码验证",
)

# The ChatGPT login landing page offers "使用手机号继续" as a *login method*;
# treating it as phone verification made the driver try to take a number
# before even typing the email/password. URL markers still win because the
# real verification page lives on /add-phone.
PHONE_LOGIN_CHOICE_MARKERS = (
    "使用手机号继续",
    "continue with phone",
    "sign up with phone",
)
PHONE_ERROR_MARKERS = (
    "invalid phone",
    "not a valid phone",
    "this phone number",
    "already in use",
    "too many attempts",
    "phone_suspended",
    "phone_banned",
    "phone_number_banned",
    "被暂停使用的账户",
    "suspended account",
    "无法使用该号码",
    "号码无效",
    "尝试次数过多",
    "incorrect code",
    "invalid code",
    "code expired",
    "验证码不正确",
    "验证码错误",
    "验证码已过期",
)

PHONE_SUSPENDED_MARKERS = (
    "phone_suspended",
    "关联到一个被暂停使用的账户",
    "被暂停使用的账户",
    "associated with a suspended account",
    "linked to a suspended account",
    "phone number is suspended",
    "phone_number_banned",
    "phone_banned",
)

ACCOUNT_DEACTIVATED_MARKERS = (
    "account_deactivated",
    "account_deleted",
    "user_deactivated",
    "你没有账户，因为该账户已被删除或停用",
    "你没有账号，因为该账号已被删除或停用",
    "该账户已被删除或停用",
    "该账号已被删除或停用",
    "此账户已被删除或停用",
    "此账号已被删除或停用",
    "账户已被删除或停用",
    "账号已被删除或停用",
    "账户已被停用",
    "账号已被停用",
    "you do not have an account because it has been deleted or deactivated",
    "account has been deleted or deactivated",
    "account has been deactivated",
    "your account was deactivated",
    "your account has been deactivated",
    "account is deactivated",
)

# OpenAI sometimes refuses to text a (virtual) number and silently falls back
# to WhatsApp: the code can never arrive, so treat it as a hard reject.
PHONE_SMS_UNAVAILABLE_MARKERS = (
    "无法向该电话号码发送短信",
    "无法向该号码发送短信",
    "已切换为 whatsapp",
    "switched to whatsapp",
    "unable to send a text message",
    "cannot send a text message",
    "can't send a text message",
    "couldn't send a text message",
)

HTTP_ERROR_PAGE_MARKERS = (
    "该网页无法正常运作",
    "目前无法处理此请求",
    "http error 500",
    "http error 502",
    "http error 503",
    "http error 504",
    "this page isn't working",
    "this page isn’t working",
    "currently unable to handle this request",
)


def is_phone_suspended(text: str) -> bool:
    if not isinstance(text, str) or not text:
        return False
    lowered = text.lower()
    return any(marker in lowered for marker in PHONE_SUSPENDED_MARKERS)


def is_account_deactivated(text: str) -> bool:
    if not isinstance(text, str) or not text:
        return False
    lowered = text.lower()
    if is_phone_suspended(lowered):
        return False
    collapsed = re.sub(r"\s+", " ", lowered)
    compact = re.sub(r"\s+", "", lowered)
    return any(
        marker in collapsed or (" " not in marker and marker in compact)
        for marker in ACCOUNT_DEACTIVATED_MARKERS
    )


def is_http_error_page(body: str) -> bool:
    lowered = (body or "").lower()
    return any(marker in lowered for marker in HTTP_ERROR_PAGE_MARKERS)


def is_sms_unavailable(text: str) -> bool:
    lowered = (text or "").lower()
    return any(marker in lowered for marker in PHONE_SMS_UNAVAILABLE_MARKERS)


def code_page_uses_whatsapp(body: str) -> bool:
    """True when the code page says the code was sent over WhatsApp."""
    lowered = (body or "").lower()
    if "whatsapp" not in lowered:
        return False
    return any(
        marker in lowered
        for marker in ("发送到", "发送至", "sent to", "send to", "message to")
    )


def is_phone_prompt(url: str, body: str) -> bool:
    """True when the current page is the phone-verification step."""
    if any(marker in (url or "").lower() for marker in PHONE_URL_MARKERS):
        return True
    if is_phone_suspended(body):
        return True
    text = (body or "").lower()
    if any(marker in text for marker in PHONE_LOGIN_CHOICE_MARKERS):
        return False
    return any(marker in text for marker in PHONE_BODY_MARKERS)


def phone_e164(digits: str) -> str:
    value = "".join(ch for ch in str(digits or "") if ch.isdigit())
    return f"+{value}" if value else ""


def mask_phone(digits: str) -> str:
    value = "".join(ch for ch in str(digits or "") if ch.isdigit())
    if not value:
        return ""
    if len(value) <= 4:
        return f"+{value}"
    return f"+{value[:2]}****{value[-4:]}"


def _official_login_page(url) -> bool:
    try:
        parsed = urlparse(url)
        return (parsed.scheme == "https" and parsed.hostname in {"auth.openai.com", "chatgpt.com"}
                and parsed.port in {None, 443} and not parsed.username and not parsed.password)
    except (ValueError, TypeError, AttributeError):
        return False


def _page_hint(page) -> str:
    """A progress indicator only. Never read field contents or select a login action."""
    if not _official_login_page(page.url):
        return "external"
    try:
        step = page.evaluate("""() => {
            const visible = [...document.querySelectorAll("input")].filter(el =>
                el.type !== "hidden" && el.getClientRects().length && getComputedStyle(el).visibility !== "hidden");
            const has = selector => visible.some(el => el.matches(selector));
            if (has('[autocomplete="new-password"]')) return "other";
            if (has('[autocomplete="current-password"],[type="password"]')) return "password";
            if (has('[autocomplete="one-time-code"]') ||
                visible.filter(el => el.maxLength === 1).length >= 4) return "verification";
            if (has('[autocomplete="username"],[autocomplete="email"],[type="email"]')) return "email";
            return "other";
        }""")
        if step in ("other", "verification") and urlparse(page.url).path.rstrip("/") == "/email-verification":
            return "email_verification"
        return step if step in ("email", "password", "verification") else "other"
    except Exception:
        return "other"


def trace_login(session, message: str) -> None:
    """Append a short diagnostic line next to the session's artifacts."""
    # Log transitions only. Redirect paths, fragments and query strings can
    # contain per-login values, even on a successful authorization.
    safe = re.sub(r"https?://[^\s]+", "<url>", str(message))
    safe = _redact_login_output(safe)
    try:
        path = session.codex_home / "driver.log"
        with path.open("a", encoding="utf-8") as handle:
            handle.write(f"{time.strftime('%H:%M:%S')} {safe}\n")
    except Exception:
        pass



class LoginError(Exception):
    def __init__(self, code: str, message: str, detail: str | None = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.detail = detail


def parse_device_code_output(text: str) -> tuple[str, str | None]:
    clean = ANSI_RE.sub("", text or "")
    url_match = DEVICE_URL_RE.search(clean)
    code_match = DEVICE_CODE_RE.search(clean)
    return (
        url_match.group(0) if url_match else DEFAULT_DEVICE_URL,
        code_match.group(1) if code_match else None,
    )


class ProcessOutput:
    """Bounded in-memory tail plus the complete, redacted CLI log on disk."""

    MEMORY_LIMIT = 64 * 1024

    def __init__(self, path: Path | None = None, *, max_chars=MEMORY_LIMIT):
        self.path = path
        self._lines: deque[str] = deque()
        self._max_chars = max(1, int(max_chars))
        self._chars = 0
        self._lock = threading.Lock()
        self.done = threading.Event()
        if path is not None:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("", encoding="utf-8")

    def add(self, line: str) -> None:
        with self._lock:
            if line:
                chunk = line[-self._max_chars:]
                self._lines.append(chunk)
                self._chars += len(chunk)
                while self._chars > self._max_chars:
                    excess = self._chars - self._max_chars
                    first = self._lines.popleft()
                    if len(first) > excess:
                        self._lines.appendleft(first[excess:])
                        self._chars -= excess
                    else:
                        self._chars -= len(first)
            if self.path is not None:
                try:
                    with self.path.open("a", encoding="utf-8") as fh:
                        fh.write(_redact_login_output(line))
                except Exception:
                    pass

    def text(self) -> str:
        with self._lock:
            return "".join(self._lines)

    def tail(self, limit: int = 1500) -> str:
        remaining = max(0, limit)
        pieces = []
        with self._lock:
            for line in reversed(self._lines):
                if not remaining:
                    break
                pieces.append(line[-remaining:])
                remaining -= min(remaining, len(line))
        return _redact_login_output("".join(reversed(pieces)))


def start_device_auth(
    codex_cmd: list[str],
    codex_home: Path,
    output_path: Path | None = None,
    timeout: float = 45.0,
    cancel_event: threading.Event | None = None,
    browser_auth: bool = False,
) -> tuple[subprocess.Popen, str, str, ProcessOutput]:
    """Start `codex login --device-auth` and parse the device code.

    The process is left running so the browser can approve it.
    """
    env = os.environ.copy()
    env["CODEX_HOME"] = str(codex_home)
    env.setdefault("RUST_BACKTRACE", "0")
    creationflags = (
        subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
    )
    out = ProcessOutput(output_path)
    proc = subprocess.Popen(
        codex_cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        stdin=subprocess.DEVNULL,
        text=True,
        encoding="utf-8",
        errors="replace",
        bufsize=1,
        env=env,
        creationflags=creationflags,
    )
    assert proc.stdout is not None
    # Only the first parsed result crosses threads. Raw output must not keep
    # accumulating in an unconsumed queue during a long manual authorization.
    startup_queue: queue.Queue[tuple[str, str | None] | None] = queue.Queue(maxsize=1)
    startup_finished = threading.Event()

    def reader() -> None:
        startup_text = ""
        try:
            for line in proc.stdout:  # type: ignore[union-attr]
                out.add(line)
                if startup_finished.is_set():
                    continue
                startup_text += line
                if browser_auth:
                    match = re.search(r"https://auth\.openai\.com/[^\s\x1b]+", ANSI_RE.sub("", startup_text))
                    result = (match.group(0), None) if match else None
                else:
                    found_url, found_code = parse_device_code_output(startup_text)
                    result = (found_url, found_code) if found_code else None
                if result:
                    startup_finished.set()
                    startup_queue.put_nowait(result)
                    startup_text = ""
                else:
                    startup_text = startup_text[-ProcessOutput.MEMORY_LIMIT:]
        finally:
            # Only the reading thread closes this TextIOWrapper. Closing it
            # from the completion thread can wait indefinitely for the reader
            # lock when a helper still holds the write end of the pipe.
            try:
                proc.stdout.close()
            except Exception:
                pass
            out.done.set()
            if not startup_finished.is_set():
                startup_queue.put_nowait(None)

    threading.Thread(target=reader, daemon=True, name="codex-login-reader").start()

    deadline = time.time() + timeout
    url = "" if browser_auth else DEFAULT_DEVICE_URL
    code: str | None = None
    try:
        while time.time() < deadline:
            if cancel_event is not None and cancel_event.is_set():
                break
            try:
                result = startup_queue.get(timeout=0.5)
            except queue.Empty:
                if out.done.is_set():
                    break
                continue
            if result is None:
                break
            url, code = result
            break
    finally:
        startup_finished.set()

    if not (url if browser_auth else code):
        try:
            proc.terminate()
        except Exception:
            pass
        try:
            proc.wait(timeout=2)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass
        out.done.wait(0.1)
        if cancel_event is not None and cancel_event.is_set():
            raise LoginError("cancelled", "登录已取消")
        raise LoginError(
            "browser_authorization_url_missing" if browser_auth else "device_code_not_found",
            "没有从 CLI 获取到浏览器授权地址，请检查回调端口后重试" if browser_auth else "没有从 CLI 输出里解析到设备码",
            out.tail(),
        )
    return proc, code, url, out


def _authorization_exit(proc, out, exit_code, *, browser=False):
    """Classify a completed CLI's output. Never forward the raw text to the UI."""
    if browser or (isinstance(proc, BrowserAuthProcess) and proc.failed):
        return LoginError("browser_auth_failed", "浏览器授权未完成，请在官方页面核对账号和工作区。")
    if isinstance(out, ProcessOutput):
        # The reader can still be draining the final line when poll() sees exit.
        out.done.wait(0.15)
        code = device_failure(out.tail(4096))
        if code:
            return LoginError(code, DEVICE_ERRORS[code])
    return LoginError("cli_failed", f"设备授权程序已退出（退出码 {exit_code}），未收到授权结果。")


def wait_for_auth(
    proc: subprocess.Popen,
    auth_path: Path,
    out: ProcessOutput,
    timeout: float = 14 * 60,
    cancel_event: threading.Event | None = None,
) -> bytes:
    """Wait for the CLI to write auth.json and return its bytes."""
    deadline = time.time() + timeout
    last_size = -1
    stable = 0
    while time.time() < deadline:
        if cancel_event is not None and cancel_event.is_set():
            raise LoginError("cancelled", "登录已取消")
        if auth_path.exists():
            try:
                size = auth_path.stat().st_size
                if size > 0 and size == last_size:
                    stable += 1
                else:
                    stable = 0
                last_size = size
                if stable >= 2:
                    data = auth_path.read_bytes()
                    if data.strip():
                        return data
            except Exception:
                pass
        exit_code = proc.poll()
        if exit_code is not None:
            if auth_path.exists():
                data = auth_path.read_bytes()
                if data.strip():
                    return data
            raise _authorization_exit(proc, out, exit_code)
        time.sleep(0.4)
    raise LoginError("timeout", "等待 CLI 写入 auth.json 超时", out.tail())


@dataclass
class LoginSession:
    id: str
    email: str
    codex_home: Path
    status: str = "starting"
    message: str = ""
    device_code: str | None = None
    verification_url: str = DEFAULT_DEVICE_URL
    driver: str = "manual"
    error: str | None = None
    source: str = "manual"
    phase: str = "queued"
    attempt: int = 1
    initial_login: bool = False
    purpose: str = "login"
    identity_type: str = "personal"
    login_method: str = "device"
    profile_id: str | None = None
    workspace_id: str | None = None
    queue_key: str = ""
    callback_owned: bool = field(default=False, repr=False)
    browser_opened_by_cli: bool = field(default=False, repr=False)
    needs_input: bool = False
    browser_step: str = ""
    attempt_errors: list[dict] = field(default_factory=list)
    started_at: float = field(default_factory=time.time)
    updated_at: float = field(default_factory=time.time)
    auth_path: Path = field(init=False)
    process: subprocess.Popen | None = field(default=None, repr=False)
    output: ProcessOutput | None = field(default=None, repr=False)
    sms_activation_id: str | None = None
    sms_number: str | None = None
    cancel_event: threading.Event = field(default_factory=threading.Event, repr=False)
    done_event: threading.Event = field(default_factory=threading.Event, repr=False)
    manual_event: threading.Event = field(default_factory=threading.Event, repr=False)
    show_browser_event: threading.Event = field(default_factory=threading.Event, repr=False)
    challenge: dict | None = None
    _input_lock: object = field(default_factory=threading.RLock, repr=False)
    _input_code: tuple | None = field(default=None, repr=False)
    on_change: object = field(default=None, repr=False, compare=False)

    def __post_init__(self) -> None:
        self.auth_path = self.codex_home / "auth.json"
        if not self.queue_key:
            self.queue_key = _login_key(self.email, self.identity_type, self.profile_id, self.workspace_id)

    def touch(self) -> None:
        self.updated_at = time.time()

    def progress(self, phase: str, message: str = "") -> None:
        """Change the displayed step without carrying over an old form or prompt."""
        if self.status in {"success", "failed", "cancelled"}:
            return
        previous = self.phase
        self.phase = phase
        self.message = message
        self.browser_step = ""
        self.touch()
        if previous != phase and re.fullmatch(r"[a-z_]{1,40}", phase):
            trace_login(self, f"progress phase={phase}")

    def observe_page(self, page) -> str:
        step = _page_hint(page)
        if step != self.browser_step:
            self.browser_step = step
            self.touch()
            trace_login(self, f"signin step={step} manual={self.needs_input}")
        return step

    def handoff_message(self, exc, default):
        """Keep an earlier failed step visible even if the CLI later disconnects."""
        code = getattr(exc, "code", None)
        if code in SMS_HANDOFFS:
            event = {"phase": "waiting_for_sms", "error": code}
            if not self.attempt_errors or self.attempt_errors[-1] != event:
                self.attempt_errors.append(event)
                trace_login(self, f"manual_handoff cause={code}")
            return SMS_HANDOFFS[code]
        return default

    def waiting_for_input(self, message: str) -> None:
        self.clear_challenge()
        self.status = "waiting_for_input"
        self.needs_input = True
        self.phase = "manual_verification"
        self.browser_step = ""
        self.message = message
        self.touch()
        if self.on_change:
            self.on_change(self)

    def input_finished(self) -> None:
        self.clear_challenge()
        self.needs_input = False
        self.browser_step = ""
        self.status = "waiting_for_browser"
        self.touch()
        if self.on_change:
            self.on_change(self)

    def clear_challenge(self):
        with self._input_lock:
            self.challenge = None
            self._input_code = None

    def offer_code(self, kind, length, fingerprint, error=None):
        with self._input_lock:
            self._input_code = None
            self.challenge = {"id": uuid.uuid4().hex, "kind": kind, "length": length,
                              "fingerprint": fingerprint, "submitting": False, "error": error}
        self.touch()
        if self.on_change:
            self.on_change(self)

    def submit_code(self, challenge_id, email, code):
        with self._input_lock:
            challenge = self.challenge
            if (self.status != "waiting_for_input" or self.cancel_event.is_set() or
                    not challenge or challenge["id"] != challenge_id or
                    email.casefold() != self.email.casefold()):
                raise LoginError("verification_changed", "验证步骤已变化，请刷新登录进度后重试")
            if challenge["submitting"]:
                raise LoginError("verification_busy", "正在验证，请等待结果")
            if not isinstance(code, str) or not re.fullmatch(r"[0-9]{%d}" % challenge["length"], code):
                raise LoginError("invalid_code", f"请输入 {challenge['length']} 位数字验证码")
            self._input_code = (challenge_id, code)
            challenge["submitting"] = True
            challenge["error"] = None
        self.touch()

    def take_code(self):
        with self._input_lock:
            value, self._input_code = self._input_code, None
            return value

    def code_challenge(self):
        with self._input_lock:
            return dict(self.challenge) if self.challenge else None

    def to_public(self) -> dict:
        active = self.status in ACTIVE_STATUSES
        can_verify = active and self.phase not in {"waiting_for_callback", "saving_credentials"}
        with self._input_lock:
            challenge = dict(self.challenge) if self.challenge else None
        payload = {
            "id": self.id,
            "email": self.email,
            "email_masked": mask_email(self.email),
            "status": self.status,
            "message": self.message,
            "device_code": self.device_code if can_verify else None,
            "verification_url": self.verification_url if can_verify else None,
            "driver": self.driver,
            "error": self.error,
            "source": self.source,
            "phase": self.phase,
            "attempt": self.attempt,
            "initial_login": self.initial_login,
            "purpose": self.purpose,
            "identity_type": self.identity_type,
            "login_method": self.login_method,
            "profile_id": self.profile_id,
            "workspace_id": self.workspace_id,
            "needs_input": self.needs_input,
            "browser_step": self.browser_step if active and self.phase in {
                "signing_in", "authorizing_workspace", "manual_verification"
            } else "",
            "challenge": ({key: value for key, value in challenge.items() if key != "fingerprint"}
                          if active and challenge else None),
            "attempt_errors": list(self.attempt_errors),
            "started_at": self.started_at,
            "updated_at": self.updated_at,
            "codex_home": str(self.codex_home),
        }
        if active and (self.sms_number or self.sms_activation_id):
            payload["sms_number"] = mask_phone(self.sms_number or "")
            payload["sms_active"] = bool(self.sms_activation_id)
        return payload


class ManualDriver:
    """Leave the browser step to the user; CLI still runs in isolated home."""

    name = "manual"

    def complete_login(
        self,
        *,
        email: str,
        password: str,
        totp: str,
        device_url: str,
        device_code: str,
        session: LoginSession,
    ) -> None:
        if session.login_method == "browser":
            session.waiting_for_input("请在系统浏览器完成登录并确认目标工作区，授权完成后会自动保存")
            import webbrowser
            if not session.browser_opened_by_cli:
                webbrowser.open(device_url, new=2)
            return
        session.waiting_for_input(
            f"请在浏览器打开 {device_url}，选择 {mask_email(email)}，"
            f"输入设备码 {device_code}。完成后 CLI 会自动写入临时 auth.json。"
        )
        try:
            import webbrowser
            webbrowser.open(device_url, new=2)
        except Exception:
            pass


class PlaywrightDriver:
    """Headed browser automation for device-code and browser OAuth login.

    Select this driver in Settings. It uses a separate browser profile per
    account and never touches the user's browser
    profile or the real ~/.codex/auth.json.
    """

    name = "playwright"
    SMS_TIMEOUT_MAX_RETRIES = 3

    def __init__(self, profile_dir: Path, timeout_ms: int = 30_000):
        self.profile_dir = Path(profile_dir)
        self.timeout_ms = timeout_ms
        self._pw = None
        self._context = None
        self._page = None

    def complete_login(
        self,
        *,
        email: str,
        password: str,
        totp: str,
        device_url: str,
        device_code: str,
        session: LoginSession,
    ) -> None:
        try:
            self._start()
            page = self._page
            assert page is not None
            self._ensure_visible(page)
            session.progress("signing_in")
            if session.login_method == "browser":
                session.progress("authorizing_workspace")
                try:
                    self._ensure_target_account(page, email, password, totp, session, start_url=device_url)
                except Exception as exc:
                    if isinstance(exc, LoginError) and exc.code in {
                        "cancelled", "browser_closed", "manual_verification_timeout",
                        "browser_auth_failed", "account_deactivated",
                    }:
                        raise
                    reason = exc.message if isinstance(exc, LoginError) else "自动登录未完成，请在浏览器继续"
                    self._wait_manual_signin(page, email, session, session.handoff_message(exc, _redact_login_output(reason)))
                self._approve_browser_authorization(page, session)
                return
            self._signin_or_manual(page, email, password, totp, session)
            session.progress("authorizing_device")
            try:
                self._approve_device_code(page, email, device_url, device_code, session)
                session.progress("waiting_for_callback", "无需再次提交。")
                self._settle_after_approval(page, session)
            except Exception as exc:
                if isinstance(exc, LoginError) and (exc.code in DEVICE_ERRORS or exc.code in {
                    "cancelled", "browser_closed", "manual_verification_timeout", "cli_failed", "account_deactivated",
                }):
                    raise
                reason = session.handoff_message(exc, "自动设备授权未完成")
                self._wait_manual_authorization(page, session, reason)
        except Exception as exc:
            if isinstance(exc, LoginError):
                raise
            try:
                closed = self._page is not None and self._page.is_closed()
            except Exception:
                closed = False
            if closed:
                raise LoginError("browser_closed", "验证窗口已关闭，可以重新打开任务继续") from None
            raise
        finally:
            self._close()

    def _signin_or_manual(self, page, email, password, totp, session):
        try:
            self._ensure_target_account(page, email, password, totp, session)
        except Exception as exc:
            if isinstance(exc, LoginError) and (exc.code in DEVICE_ERRORS or exc.code in {
                "cancelled", "browser_closed", "manual_verification_timeout", "cli_failed", "account_deactivated",
            }):
                raise
            reason = exc.message if isinstance(exc, LoginError) else "自动登录未完成，请在浏览器继续"
            self._wait_manual_signin(page, email, session, session.handoff_message(exc, reason))

    def _manual_check(self, page, session, deadline):
        if session.cancel_event.is_set():
            raise LoginError("cancelled", "操作已取消")
        if page.is_closed():
            raise LoginError("browser_closed", "验证窗口已关闭，可以重新打开任务继续")
        if session.purpose == "login" and session.login_method == "device" and session.process is not None:
            exit_code = session.process.poll()
            if exit_code is not None and not session.auth_path.exists():
                raise _authorization_exit(session.process, session.output, exit_code)
        if time.monotonic() >= deadline:
            raise LoginError("manual_verification_timeout", "等待手动验证超时，账号资料已保留，可以重试")
        if session.show_browser_event.is_set():
            session.show_browser_event.clear()
            self._ensure_visible(page)

    def _wait_manual_signin(self, page, email, session, reason, *, authorization_step=False):
        session.waiting_for_input(reason + "。请在当前浏览器完成验证，完成后会自动继续。")
        self._ensure_visible(page)
        deadline = time.monotonic() + 14 * 60
        while True:
            self._manual_check(page, session, deadline)
            previous = session.browser_step
            step = session.observe_page(page)
            if step == "other":
                self._check_account_deactivated(page, session)
            if step != previous:
                hints = {
                    "email": "请在浏览器确认登录邮箱。",
                    "password": "请在浏览器完成密码验证。",
                    "verification": "请按浏览器提示完成本次验证。",
                    "email_verification": "请在原窗口核对可用的登录方式。",
                    "external": "请在浏览器完成跳转或组织登录。",
                }
                if previous and step == "other":
                    session.message = "页面已切换，请查看浏览器中的下一步。"
                elif step in hints and (previous or step in {"email", "password"}):
                    session.message = hints[step]
            if session.login_method == "browser" and (session.auth_path.exists() or self._official_workspace_consent(page)):
                session.input_finished()
                return
            if authorization_step and not self._code_form(page):
                fields = page.locator('input[maxlength="1"]')
                if "/sign-in-with-chatgpt/codex/consent" in page.url or fields.count() >= 9:
                    session.input_finished()
                    return
            # OAuth completion is tied to this request's callback, and the
            # manager validates its email/workspace before saving. Polling the
            # separate ChatGPT session here can stall every OTP interaction.
            actual = None
            if session.login_method != "browser" and not authorization_step:
                actual = (self._get_chatgpt_email(page, timeout_ms=1500)
                          if step in {"email", "password", "verification", "email_verification"} else self._get_chatgpt_email(page))
            if actual and actual.casefold() == email.casefold() and session.login_method != "browser":
                session.input_finished()
                return
            if actual and actual.casefold() != email.casefold():
                session.clear_challenge()
                session.message = "验证窗口登录了其他账号，请在原窗口切回目标账号后继续"
                page.wait_for_timeout(1_000)
                continue
            descriptor = self._code_form(page)
            if descriptor:
                kind, length, fingerprint, fields = descriptor
                challenge = session.code_challenge()
                if not challenge or challenge["fingerprint"] != fingerprint:
                    session.offer_code(kind, length, fingerprint)
                submitted = session.take_code()
                if submitted:
                    challenge_id, code = submitted
                    submitted = None
                    challenge = session.code_challenge()
                    if challenge and challenge["id"] == challenge_id:
                        try:
                            # Re-read after the HTTP handoff: never fill an old step.
                            current = self._code_form(page)
                            if not current or current[2] != fingerprint:
                                session.clear_challenge()
                                continue
                            self._manual_check(page, session, deadline)
                            if fields.count() == 1:
                                fields.first.fill(code)
                            else:
                                for index, digit in enumerate(code):
                                    fields.nth(index).fill(digit)
                            code = ""
                            if self._code_form(page):
                                self._click_continue(page)
                            page.wait_for_timeout(1500)
                            current = self._code_form(page)
                            if current and current[2] == fingerprint:
                                session.offer_code(kind, length, fingerprint, "验证码未通过或已过期，请重新输入；也可前往验证窗口处理")
                            else:
                                session.clear_challenge()
                        except LoginError:
                            code = ""
                            raise
                        except Exception:
                            code = ""
                            session.clear_challenge()
                            session.message = "验证页面已变化，请检查验证窗口或等待下一步"
            elif session.challenge:
                session.clear_challenge()
            page.wait_for_timeout(1_000)

    def _code_form(self, page):
        """Recognize a code step; its DOM token changes after navigation/re-render."""
        try:
            if not _official_login_page(page.url):
                return None
            body = re.sub(r"\s+", "", self._body_text(page)).lower()
            if any(word in body for word in ("authenticator", "身份验证器", "验证器应用")):
                kind = "authenticator"
            elif _email_verification_step(page.url, body) or ("验证码" in body and "邮箱" in body):
                kind = "email"
            else:
                return None
            fields = page.locator('input[autocomplete="one-time-code"]:visible, input[inputmode="numeric"]:visible, input[name="code"]:visible, input[placeholder*="验证码"]:visible')
            count = fields.count()
            if not count or count > 10 or not fields.first.is_enabled():
                return None
            maximum = fields.first.get_attribute("maxlength")
            if count > 1:
                if not 4 <= count <= 10 or maximum != "1":
                    return None
                length = count
            else:
                length = int(maximum) if maximum and maximum.isdigit() and 4 <= int(maximum) <= 10 else 6
            token = fields.first.evaluate("(el, token) => { if (!el.dataset.switcherVerification) el.dataset.switcherVerification = token; return el.dataset.switcherVerification; }", uuid.uuid4().hex)
            return kind, length, page.url.split("?", 1)[0] + ":" + token, fields
        except Exception:
            return None

    def _wait_manual_authorization(self, page, session, reason, *, resume_browser_authorization=False):
        suffix = "。请在当前浏览器继续，完成后会自动保存。" if session.login_method == "browser" else "。请在当前浏览器完成设备授权，登录码可在 Switcher 中查看。"
        session.waiting_for_input(reason + suffix)
        self._ensure_visible(page)
        deadline = time.monotonic() + 14 * 60
        while True:
            self._manual_check(page, session, deadline)
            if session.auth_path.exists():
                session.input_finished()
                return
            if (resume_browser_authorization and not session.manual_event.is_set()
                    and self._official_workspace_consent(page)):
                session.input_finished()
                return
            if not self._official_workspace_consent(page):
                self._check_account_deactivated(page, session)
            if session.login_method == "browser" and session.process is not None and session.process.poll() is not None:
                raise _authorization_exit(session.process, session.output, None, browser=True)
            try:
                page.wait_for_timeout(1_000)
            except Exception:
                if page.is_closed():
                    raise LoginError("browser_closed", "验证窗口已关闭，可以重新打开任务继续") from None
                raise

    def _wait_manual_totp(self, page, email, session, store, reason, candidate=None):
        from .totp_setup import factor_enabled, read_binding_secret
        session.waiting_for_input(reason + "。请在浏览器继续设置，也可在 Switcher 填写已有密钥；不想配置时可跳过。")
        self._ensure_visible(page)
        deadline = time.monotonic() + 14 * 60
        while True:
            self._manual_check(page, session, deadline)
            self._check_account_deactivated(page, session)
            actual = self._get_chatgpt_email(page)
            if actual and actual.casefold() == email.casefold():
                if not candidate:
                    try:
                        if page.locator('input[name="verification-code"]').is_visible():
                            candidate = read_binding_secret(page, email, allow_toggle=False)
                            store.stage_totp(email, candidate)
                    except Exception:
                        pass
                if factor_enabled(page):
                    if candidate and not (store.get_secret(email) or {}).get("totp"):
                        store.confirm_totp(email)
                    if (store.get_secret(email) or {}).get("totp"):
                        session.input_finished()
                        return "TOTP 已配置，密钥已加密保存"
                    session.message = "验证器已开启。请在 Switcher 填写绑定密钥以便自动登录，也可暂时跳过。"
                    session.touch()
            page.wait_for_timeout(1_000)

    def configure_totp(self, *, email, password, totp, session, store):
        from .totp_setup import BINDING_URL, SECURITY_URL, TotpSetupError, factor_enabled, factor_state, read_binding_secret
        candidate = None
        try:
            if session.cancel_event.is_set():
                raise LoginError("cancelled", "设置已取消")
            self._start()
            page = self._page
            assert page is not None
            self._signin_or_manual(page, email, password, totp, session)
            session.phase = "configuring_totp"
            session.message = "正在打开安全设置"
            session.touch()
            self._goto(page, SECURITY_URL, session)
            page.get_by_text(re.compile(r"^(身份验证器应用|Authenticator app)$", re.I)).first.wait_for(timeout=15_000)
            actual = self._get_chatgpt_email(page)
            if not actual or actual.casefold() != email.casefold():
                raise LoginError("account_mismatch", "设置页面所属账号未确认，请在浏览器核对账号")
            state = factor_state(page)
            if state == "enabled":
                return self._wait_manual_totp(page, email, session, store, "该账号已开启验证器，无法再次读取原密钥")
            if state != "disabled":
                return self._wait_manual_totp(page, email, session, store, "无法确认验证器状态，请在浏览器中手动设置")
            if session.cancel_event.is_set():
                raise LoginError("cancelled", "设置已取消")
            self._goto(page, BINDING_URL, session)
            actual = self._get_chatgpt_email(page)
            if not actual or actual.casefold() != email.casefold():
                raise LoginError("account_mismatch", "设置页面所属账号未确认，请在浏览器核对账号")
            if session.manual_event.is_set():
                return self._wait_manual_totp(page, email, session, store, "已切换为手动设置")
            candidate = read_binding_secret(page, email)
            if session.cancel_event.is_set():
                raise LoginError("cancelled", "设置已取消")
            # The seed must survive a service interruption after the server
            # accepts the code. Unconfirmed seeds never appear as configured.
            store.stage_totp(email, candidate)
            session.phase = "configuring_totp"
            session.message = "正在验证绑定码并确认开启结果"
            session.touch()
            remaining = totp_remaining()
            if remaining < 6 and session.cancel_event.wait(remaining + 1):
                raise LoginError("cancelled", "设置已取消")
            if session.cancel_event.is_set():
                raise LoginError("cancelled", "设置已取消")
            if session.manual_event.is_set():
                return self._wait_manual_totp(page, email, session, store, "已切换为手动设置", candidate)
            dialog = page.get_by_role("dialog").filter(has=page.locator('input[name="verification-code"]')).first
            dialog.locator('input[name="verification-code"]').fill(totp_code(candidate))
            if session.cancel_event.is_set():
                raise LoginError("cancelled", "设置已取消")
            dialog.get_by_role("button", name=re.compile(r"^(验证|Verify)$", re.I)).click()
            deadline = time.monotonic() + 30
            while time.monotonic() < deadline:
                if session.cancel_event.is_set():
                    raise LoginError("cancelled", "设置已取消")
                if session.manual_event.is_set():
                    break
                if not dialog.is_visible() and factor_enabled(page):
                    actual = self._get_chatgpt_email(page)
                    if actual and actual.casefold() == email.casefold():
                        store.confirm_totp(email)
                        return "TOTP 已开启，密钥已加密保存"
                page.wait_for_timeout(500)
            raise TotpSetupError("尚未确认绑定成功，请在浏览器检查并继续")
        except LoginError as exc:
            if exc.code in {"cancelled", "browser_closed", "manual_verification_timeout", "account_deactivated"} or self._page is None:
                raise
            return self._wait_manual_totp(self._page, email, session, store, exc.message, candidate)
        except Exception as exc:
            if self._page is None:
                raise LoginError("browser_start_failed", "无法打开设置窗口，请改用手动设置") from None
            reason = str(exc) if isinstance(exc, TotpSetupError) else "自动设置未完成"
            return self._wait_manual_totp(self._page, email, session, store, reason, candidate)
        finally:
            self._close()

    #: A fresh Chrome profile sometimes stalls on its first navigation when the
    #: system proxy (Clash/VPN) is switching nodes: ``page.goto`` then burns the
    #: whole timeout and the tab stays white. Retry instead of failing login.
    NAV_ATTEMPTS = 3
    NAV_TIMEOUT_MS = 45_000

    def _goto(self, page, url: str, session: LoginSession | None = None):
        """Navigate with retries and a message that names the real cause."""
        last_error: Exception | None = None
        for attempt in range(1, self.NAV_ATTEMPTS + 1):
            if session is not None and session.cancel_event.is_set():
                raise LoginError("cancelled", "操作已取消")
            try:
                page.goto(url, wait_until="commit", timeout=self.NAV_TIMEOUT_MS)
                try:
                    page.wait_for_load_state("domcontentloaded", timeout=20_000)
                except Exception:
                    pass
                if session is not None:
                    trace_login(session, f"nav ok attempt={attempt} url={page.url}")
                return page
            except Exception as exc:  # noqa: BLE001 - retried below
                last_error = exc
                if session is not None:
                    trace_login(
                        session,
                        f"nav retry attempt={attempt} err={type(exc).__name__}",
                    )
                try:
                    page.wait_for_timeout(1500 * attempt)
                except Exception:
                    pass
        site = urlparse(url).hostname if _official_login_page(url) else "授权站点"
        raise LoginError(
            "navigation_failed",
            f"尝试 {self.NAV_ATTEMPTS} 次仍无法打开 {site}，请检查网络和代理，或改用系统浏览器授权。",
        ) from last_error

    def _start(self) -> None:
        from playwright.sync_api import sync_playwright  # lazy import
        from .components import browser_launch_options

        self.profile_dir.mkdir(parents=True, exist_ok=True)
        self._pw = sync_playwright().start()
        self._context = self._pw.chromium.launch_persistent_context(
            user_data_dir=str(self.profile_dir),
            **browser_launch_options(),
            headless=False,
            args=[
                "--no-first-run",
                "--no-default-browser-check",
                "--start-maximized",
                "--disable-blink-features=AutomationControlled",
            ],
            ignore_default_args=["--enable-automation"],
            viewport=None,
        )
        self._page = (
            self._context.pages[0]
            if self._context.pages
            else self._context.new_page()
        )
        self._page.set_default_timeout(self.timeout_ms)

    def _close(self) -> None:
        try:
            if self._context is not None:
                self._context.close()
        except Exception:
            pass
        try:
            if self._pw is not None:
                self._pw.stop()
        except Exception:
            pass
        self._context = None
        self._pw = None
        self._page = None

    def _settle_after_approval(self, page, session: LoginSession) -> None:
        """Keep the approval page alive briefly so the POST can land.

        The device page can render the success text before the browser has
        finished the approval request. Closing the context immediately can
        abort it, leaving the CLI polling until timeout.
        """
        try:
            page.wait_for_load_state("networkidle", timeout=6_000)
        except Exception:
            pass
        page.wait_for_timeout(2_500)

    def _ensure_visible(self, page) -> None:
        try:
            if page.evaluate("document.visibilityState === 'visible' && document.hasFocus()") is True:
                return
        except Exception:
            pass
        for _ in range(8):
            try:
                page.bring_to_front()
            except Exception:
                pass
            page.wait_for_timeout(350)
            try:
                if page.evaluate("document.visibilityState") == "visible":
                    return
            except Exception:
                pass
        raise LoginError(
            "page_hidden",
            "自动化 Chrome 窗口处于隐藏/遮挡状态，Sentinel 无法生成 token。"
            "请把 Codex Switcher 打开的 Chrome 窗口切到前台后重试。",
        )

    def _get_chatgpt_email(self, page, *, timeout_ms=10_000) -> str | None:
        try:
            resp = page.context.request.get(
                "https://chatgpt.com/api/auth/session", timeout=timeout_ms
            )
            if not resp.ok:
                return None
            data = resp.json()
            return (data.get("user") or {}).get("email")
        except Exception:
            return None

    def _body_text(self, page) -> str:
        try:
            text = page.evaluate("document.body ? document.body.innerText : ''")
            return text if isinstance(text, str) else ""
        except Exception:
            return ""

    def _check_account_deactivated(
        self, page, session: LoginSession | None = None, body: str | None = None
    ) -> None:
        url = getattr(page, "url", "")
        if not _official_login_page(url):
            return
        text = self._body_text(page) if body is None else body
        if is_account_deactivated(text):
            if session is not None:
                trace_login(session, f"account_deactivated url={url}")
            raise LoginError(
                "account_deactivated",
                "该账号已被 OpenAI 封禁或停用（account_deactivated），无法继续登录。",
            )

    def _has_text(self, page, text: str, timeout: int = 10_000) -> bool:
        try:
            page.wait_for_function(
                "(t) => document.body && document.body.innerText.includes(t)",
                arg=text,
                timeout=timeout,
            )
            return True
        except Exception:
            return False

    def _js_click_text(self, page, text: str) -> bool:
        result = page.evaluate(
            """(text) => {
                const nodes = [...document.querySelectorAll('button, [role="button"], a')];
                const visible = (el) => {
                    const r = el.getBoundingClientRect();
                    return r.width > 0 && r.height > 0;
                };
                const enabled = (el) => !el.disabled && el.getAttribute('aria-disabled') !== 'true';
                let el = nodes.find(n => (n.textContent || '').trim() === text && visible(n) && enabled(n));
                if (!el) {
                    el = nodes.find(n => (n.textContent || '').includes(text) && visible(n) && enabled(n));
                }
                if (!el) return {ok: false, count: nodes.length};
                el.click();
                return {ok: true, tag: el.tagName, text: (el.textContent || '').trim()};
            }""",
            text,
        )
        return bool(result and result.get("ok"))

    def _click_any_text(self, page, texts: list[str]) -> bool:
        for text in texts:
            if self._js_click_text(page, text):
                return True
        return False

    EMAIL_VERIFICATION_WAIT_S = 18.0
    EMAIL_VERIFICATION_SETTLE_S = 2.0
    PASSWORD_SWITCH_POLL_MS = 350
    PASSWORD_PAGE_WAIT_S = 8.0
    SUBMIT_TRANSITION_WAIT_S = 15.0
    SUBMIT_POLL_MS = 300

    @staticmethod
    def _page_closed(page) -> bool:
        try:
            return bool(page.is_closed())
        except Exception:
            return False

    def _click_continue(self, page) -> bool:
        return self._click_any_text(page, ["继续", "下一步", "Continue", "Next"])

    def _try_choose_password_login(self, page) -> str:
        url = urlparse(page.url)
        if (
            url.scheme != "https"
            or url.hostname != "auth.openai.com"
            or url.port not in {None, 443}
            or url.username
            or url.password
        ):
            return "not_found"
        candidates = (
            page.get_by_role("link", name=PASSWORD_LOGIN_LABEL).first,
            page.get_by_role("button", name=PASSWORD_LOGIN_LABEL).first,
            page.locator(PASSWORD_LOGIN_LINK_SELECTOR).first,
        )
        saw_disabled = False
        saw_transient = False
        for option in candidates:
            try:
                if not option.is_visible():
                    continue
                aria_disabled = None
                try:
                    aria_disabled = option.get_attribute("aria-disabled")
                except Exception:
                    aria_disabled = None
                if aria_disabled == "true" or not option.is_enabled():
                    saw_disabled = True
                    continue
                option.click(timeout=2_500)
                return "clicked"
            except Exception:
                saw_transient = True
        if saw_disabled:
            return "disabled"
        if saw_transient:
            return "transient"
        return "not_found"

    def _choose_password_login(self, page) -> bool:
        return self._try_choose_password_login(page) == "clicked"

    def _wait_and_choose_password_login(self, page, session: LoginSession, password_input, otp_input) -> str:
        """Wait for /email-verification controls to mount/enable and click password login."""
        poll_ms = self.PASSWORD_SWITCH_POLL_MS
        poll_s = poll_ms / 1000.0
        waited_s = 0.0
        form_settled_s = 0.0
        while True:
            if session.cancel_event.is_set():
                raise LoginError("cancelled", "登录已取消")
            if self._page_closed(page):
                raise LoginError("browser_closed", "验证窗口已关闭，可以重新打开任务继续")
            if session.manual_event.is_set():
                return "manual"
            if not _official_login_page(page.url):
                return "left"
            if self._is_visible(password_input):
                return "left"
            body = self._body_text(page)
            self._check_account_deactivated(page, session, body=body)
            if "糟糕，出错了" in body:
                return "left"
            body_norm = re.sub(r"\s+", "", body)
            if not _email_verification_step(page.url, body_norm):
                return "left"
            outcome = self._try_choose_password_login(page)
            if outcome == "clicked":
                return "clicked"
            otp_ready = False
            if outcome == "not_found":
                try:
                    otp_ready = self._is_visible(otp_input) and bool(otp_input.first.is_enabled())
                except Exception:
                    otp_ready = False
            if waited_s >= self.EMAIL_VERIFICATION_WAIT_S or (
                otp_ready and form_settled_s >= self.EMAIL_VERIFICATION_SETTLE_S
            ):
                return outcome
            before = time.monotonic()
            page.wait_for_timeout(poll_ms)
            step = max(time.monotonic() - before, poll_s)
            waited_s += step
            form_settled_s = (form_settled_s + step) if otp_ready else 0.0

    def _wait_for_password_step(self, page, session: LoginSession, password_input) -> bool:
        poll_ms = 250
        poll_s = poll_ms / 1000.0
        waited_s = 0.0
        while waited_s < self.PASSWORD_PAGE_WAIT_S:
            if session.cancel_event.is_set():
                raise LoginError("cancelled", "登录已取消")
            if self._page_closed(page):
                raise LoginError("browser_closed", "验证窗口已关闭，可以重新打开任务继续")
            if session.manual_event.is_set() or not _official_login_page(page.url):
                return False
            self._check_account_deactivated(page, session)
            if self._is_visible(password_input):
                return True
            before = time.monotonic()
            page.wait_for_timeout(poll_ms)
            waited_s += max(time.monotonic() - before, poll_s)
        return False

    def _fill_totp_code(self, page, code: str) -> None:
        fields = page.locator(OTP_INPUT_SELECTOR)
        fields.first.wait_for(state="visible", timeout=15_000)
        try:
            maximum = fields.first.get_attribute("maxlength")
        except Exception:
            maximum = None
        if maximum == "1":
            try:
                count = fields.count()
            except Exception:
                count = 0
            if count < len(code):
                single = page.locator('input[maxlength="1"]:visible')
                try:
                    if single.count() >= len(code):
                        fields = single
                        count = single.count()
                except Exception:
                    pass
            if count >= len(code):
                for index, digit in enumerate(code):
                    fields.nth(index).fill(digit)
                return
        fields.first.fill(code)

    def _wait_after_submit(self, page, session: LoginSession, *, step: str, field_locator) -> bool:
        """Wait for an in-flight password or TOTP submit to leave the current step."""
        poll_ms = self.SUBMIT_POLL_MS
        poll_s = poll_ms / 1000.0
        waited_s = 0.0
        while True:
            if session.cancel_event.is_set():
                raise LoginError("cancelled", "登录已取消")
            if self._page_closed(page):
                raise LoginError("browser_closed", "验证窗口已关闭，可以重新打开任务继续")
            if (
                session.manual_event.is_set()
                or not _official_login_page(page.url)
                or self._official_workspace_consent(page)
            ):
                return True
            body = self._body_text(page)
            self._check_account_deactivated(page, session, body=body)
            body_norm = re.sub(r"\s+", "", body)
            if "糟糕，出错了" in body or "今天想聊点什么" in body or "新聊天" in body:
                return True
            if step == "password":
                if _is_totp_step(page.url, body, body_norm):
                    return True
                still_on_step = self._is_visible(field_locator) or ("输入密码" in body_norm)
            else:
                still_on_step = _is_totp_step(page.url, body, body_norm) or self._is_visible(field_locator)
            if not still_on_step:
                return True
            field_enabled = False
            try:
                field_enabled = self._is_visible(field_locator) and bool(field_locator.first.is_enabled())
            except Exception:
                field_enabled = False
            if field_enabled and _has_submit_error(body, body_norm):
                return False
            if waited_s >= self.SUBMIT_TRANSITION_WAIT_S:
                return False
            before = time.monotonic()
            page.wait_for_timeout(poll_ms)
            waited_s += max(time.monotonic() - before, poll_s)

    def _is_visible(self, locator) -> bool:
        try:
            return locator.count() > 0 and locator.first.is_visible()
        except Exception:
            return False

    def _wait_for_error_or(self, page, success_markers: list[str], timeout: int = 20_000) -> str:
        """Wait for an error page or any success marker. Returns 'error'/'ok'."""
        deadline = time.time() + timeout / 1000
        while time.time() < deadline:
            body = self._body_text(page)
            if "糟糕，出错了" in body:
                return "error"
            if any(marker in body for marker in success_markers):
                return "ok"
            page.wait_for_timeout(300)
        return "timeout"

    # ------------------------------------------------------------------ SMS
    def _phone_error_text(self, page) -> str:
        body = self._body_text(page)
        lowered = body.lower()
        for marker in PHONE_ERROR_MARKERS:
            if marker in lowered:
                for line in body.splitlines():
                    if marker in line.lower():
                        return line.strip()[:200]
                return marker
        return ""

    def _phone_code_locator(self, page):
        try:
            return page.locator(
                'input[autocomplete="one-time-code"], '
                'input[inputmode="numeric"], input[name="code"]'
            )
        except Exception:
            return None

    def _has_visible_phone_code_input(self, page) -> bool:
        locator = self._phone_code_locator(page)
        if locator is None:
            return False
        try:
            for index in range(min(locator.count(), 3)):
                if locator.nth(index).is_visible():
                    return True
        except Exception:
            return False
        return False

    def _phone_input_locator(self, page):
        try:
            return page.locator(
                'input[type="tel"], input[name="phone"], '
                'input[autocomplete="tel"], input[inputmode="tel"]'
            )
        except Exception:
            return None

    def _phone_input_visible(self, page) -> bool:
        try:
            locator = self._phone_input_locator(page)
            if locator is None:
                return False
            count = locator.count()
            return any(
                locator.nth(index).is_visible() for index in range(min(count, 3))
            )
        except Exception:
            return False

    def _wait_phone_input(self, page, timeout: float = 10.0) -> bool:
        deadline = time.time() + timeout
        while time.time() < deadline:
            if self._phone_input_visible(page):
                return True
            try:
                page.wait_for_timeout(400)
            except Exception:
                time.sleep(0.4)
        return False

    def _select_sms_channel(self, page) -> None:
        """Prefer the SMS channel when the page offers several options."""
        try:
            page.evaluate(
                """() => {
                    const words = ['短信', 'sms', 'text message', 'text'];
                    const nodes = [...document.querySelectorAll(
                        'label, [role="radio"], button, [role="button"], li'
                    )];
                    const visible = (el) => {
                        const r = el.getBoundingClientRect();
                        return r.width > 0 && r.height > 0;
                    };
                    const hit = nodes.find((el) => {
                        const text = (el.textContent || '').trim().toLowerCase();
                        return text && visible(el) && words.some((w) => text.includes(w));
                    });
                    if (!hit) return false;
                    hit.click();
                    return true;
                }"""
            )
        except Exception:
            pass

    def _fill_phone(self, page, digits: str) -> bool:
        value = phone_e164(digits)
        if not value:
            return False
        try:
            locator = self._phone_input_locator(page)
            if locator is None:
                return False
            field = locator.first
            field.wait_for(state="visible", timeout=12_000)
            try:
                field.click()
                field.fill(value)
            except Exception:
                pass
            # React-controlled inputs sometimes ignore fill(); force the value
            # through the native setter and fire the change events manually.
            return bool(
                page.evaluate(
                    """(value) => {
                        const el = document.querySelector(
                            'input[type="tel"], input[name="phone"], '
                            + 'input[autocomplete="tel"], input[inputmode="tel"]'
                        );
                        if (!el) return false;
                        const setter = Object.getOwnPropertyDescriptor(
                            window.HTMLInputElement.prototype, 'value'
                        ).set;
                        setter.call(el, value);
                        el.dispatchEvent(new Event('input', {bubbles: true}));
                        el.dispatchEvent(new Event('change', {bubbles: true}));
                        return true;
                    }""",
                    value,
                )
            )
        except Exception:
            return False

    def _wait_phone_code_page(
        self, page, timeout: int = 30, previous_error: str = ""
    ) -> bool:
        deadline = time.time() + timeout
        started = time.monotonic()
        while time.time() < deadline:
            if self._has_visible_phone_code_input(page):
                # OpenAI sometimes renders the code page but sends it over
                # WhatsApp: the SMS provider will never see it, so fail fast
                # instead of burning the full timeout on a wasted number.
                if self._code_page_via_whatsapp(page):
                    return False
                return True
            body = self._body_text(page)
            if (
                is_http_error_page(body)
                or is_phone_suspended(body)
                or is_account_deactivated(body)
                or is_sms_unavailable(body)
            ):
                return False
            err = self._phone_error_text(page)
            if err and not (
                previous_error
                and err == previous_error
                and (time.monotonic() - started) < 2.0
            ):
                return False
            page.wait_for_timeout(700)
        return False

    def _code_page_via_whatsapp(self, page) -> bool:
        return code_page_uses_whatsapp(self._body_text(page))

    def _fill_phone_code(self, page, code: str) -> bool:
        code = str(code or "").strip()
        if not code:
            return False
        try:
            single = page.locator('input[maxlength="1"]')
            visible_single = [
                single.nth(i)
                for i in range(min(single.count(), 8))
                if single.nth(i).is_visible()
            ]
            if len(visible_single) >= len(code):
                for index, char in enumerate(code):
                    visible_single[index].fill(char)
                return True
            locator = self._phone_code_locator(page)
            if locator is None:
                return False
            field = locator.first
            field.wait_for(state="visible", timeout=12_000)
            field.fill(code)
            return True
        except Exception:
            return False

    def _click_resend_sms(self, page) -> bool:
        """Click the 'Resend SMS' control on OpenAI's phone code page once."""
        try:
            return bool(
                page.evaluate(
                    r"""() => {
                        const pattern = /^(?:重新发送(?:短信|验证码|代码)?|resend(?:\s+(?:sms|code|text|message))?)$/i;
                        const visible = (el) => {
                            const r = el.getBoundingClientRect();
                            const s = getComputedStyle(el);
                            return r.width > 0 && r.height > 0 && s.visibility !== 'hidden' && s.display !== 'none';
                        };
                        const nodes = [...document.querySelectorAll('button, a, [role="button"]')];
                        const target = nodes.find((el) => {
                            if (!visible(el)) return false;
                            if (el.disabled || el.getAttribute('aria-disabled') === 'true') return false;
                            const text = (el.textContent || '').replace(/\s+/g, ' ').trim();
                            return pattern.test(text);
                        });
                        if (!target) return false;
                        target.click();
                        return true;
                    }"""
                )
            )
        except Exception:
            return False

    def _finish_phone_code(self, page, session: LoginSession):
        activation = session.sms_activation_id
        if not activation:
            return True
        session.message = f"等待短信验证码：{mask_phone(session.sms_number or '')}"
        session.touch()

        class _PhoneSuspendedDuringWait(Exception):
            pass

        state = {"resent": False}

        def _on_sms_wait(elapsed: float, total: int) -> None:
            if self._page_closed(page):
                raise LoginError("browser_closed", "验证窗口已关闭，可以重新打开任务继续")
            if session.manual_event.is_set():
                raise LoginError("sms_manual", "已切换为手动验证")
            if (
                session.purpose == "login"
                and session.login_method == "device"
                and session.process is not None
                and session.process.poll() is not None
                and not session.auth_path.exists()
            ):
                raise _authorization_exit(
                    session.process, session.output, session.process.poll()
                )
            body_wait = self._body_text(page)
            self._check_account_deactivated(page, session, body=body_wait)
            if is_phone_suspended(body_wait):
                raise _PhoneSuspendedDuringWait()
            if (
                not state["resent"]
                and total >= 60
                and elapsed >= min(45.0, total * 0.45)
                and self._has_visible_phone_code_input(page)
            ):
                if self._click_resend_sms(page):
                    state["resent"] = True
                    trace_login(session, "sms_resend_clicked")
                    session.message = (
                        f"已重新发送短信，继续等待验证码：{mask_phone(session.sms_number or '')}"
                    )
                    session.touch()

        try:
            code = sms_client.wait_for_code(
                activation,
                stop_event=session.cancel_event,
                on_wait=_on_sms_wait,
            )
        except _PhoneSuspendedDuringWait:
            sms_client.cancel(activation)
            session.sms_activation_id = None
            session.sms_number = None
            trace_login(session, "phone_suspended during_wait")
            return "phone_suspended"
        except sms_client.SmsTimeout:
            sms_client.cancel(activation)
            session.sms_activation_id = None
            session.sms_number = None
            return "sms_timeout"
        except LoginError:
            sms_client.cancel(activation)
            session.sms_activation_id = None
            session.sms_number = None
            raise
        except sms_client.SmsError as exc:
            sms_client.cancel(activation)
            session.sms_activation_id = None
            session.sms_number = None
            if exc.code == "cancelled":
                raise LoginError("cancelled", "登录已取消") from exc
            raise LoginError("sms_failed", exc.message) from exc

        session.progress("checking_sms", "短信已收到。")
        if not self._fill_phone_code(page, code):
            sms_client.cancel(activation)
            session.sms_activation_id = None
            session.sms_number = None
            raise LoginError("ui_changed", "找不到短信验证码输入框")
        clicked = self._click_continue(page)
        poll_ms = 400
        poll_s = poll_ms / 1000.0
        waited_s = 0.0
        gone_settled_s = 0.0
        while True:
            if session.cancel_event.is_set():
                sms_client.cancel(activation)
                session.sms_activation_id = None
                session.sms_number = None
                raise LoginError("cancelled", "登录已取消")
            if self._page_closed(page):
                sms_client.cancel(activation)
                session.sms_activation_id = None
                session.sms_number = None
                raise LoginError("browser_closed", "验证窗口已关闭，可以重新打开任务继续")
            body = self._body_text(page)
            if is_account_deactivated(body):
                sms_client.complete(activation)
                session.sms_activation_id = None
                session.sms_number = None
                self._check_account_deactivated(page, session, body=body)
            if is_phone_suspended(body):
                sms_client.complete(activation)
                session.sms_activation_id = None
                session.sms_number = None
                trace_login(session, "phone_suspended after_code")
                return "phone_suspended"
            still_on_code = self._has_visible_phone_code_input(page)
            if still_on_code:
                gone_settled_s = 0.0
                if self._phone_error_text(page):
                    break
            else:
                if not is_phone_prompt(page.url, body) and "糟糕，出错了" not in body:
                    break
                if "糟糕，出错了" in body and self._phone_error_text(page):
                    break
                if "糟糕，出错了" not in body and gone_settled_s >= 1.6:
                    break
            if waited_s >= 6.0:
                break
            before = time.monotonic()
            page.wait_for_timeout(poll_ms)
            step = max(time.monotonic() - before, poll_s)
            waited_s += step
            if not still_on_code:
                gone_settled_s += step

        body = self._body_text(page)
        if is_account_deactivated(body):
            sms_client.complete(activation)
            session.sms_activation_id = None
            session.sms_number = None
            self._check_account_deactivated(page, session, body=body)
        if is_phone_suspended(body):
            sms_client.complete(activation)
            session.sms_activation_id = None
            session.sms_number = None
            trace_login(session, "phone_suspended after_code")
            return "phone_suspended"
        still_on_code = self._has_visible_phone_code_input(page)
        error = self._phone_error_text(page)
        if error or (not clicked and still_on_code):
            sms_client.cancel(activation)
            session.sms_activation_id = None
            session.sms_number = None
            raise LoginError(
                "sms_code_rejected",
                f"短信验证码未被接受：{error or '找不到「继续」按钮'}",
            )

        sms_client.complete(activation)
        session.sms_activation_id = None
        session.sms_number = None
        session.progress("awaiting_auth_page", "短信验证已提交，尚未确认最终授权。")
        page.wait_for_timeout(1500)
        return True

    def _recover_phone_input_page(
        self, page, session: LoginSession, *, email: str = "", restart_url: str | None = None
    ) -> bool:
        """Recover from an error/suspended phone screen back to a fresh phone input."""
        entry_body = self._body_text(page)
        if (
            self._phone_input_visible(page)
            and not is_phone_suspended(entry_body)
            and not is_http_error_page(entry_body)
        ):
            return True
        if restart_url:
            self._goto(page, restart_url, session)
            page.wait_for_timeout(1500)
            stuck_on_code = 0
            http_error_retries = 0
            for _ in range(10):
                if session.cancel_event.is_set():
                    raise LoginError("cancelled", "登录已取消")
                if self._page_closed(page):
                    raise LoginError("browser_closed", "验证窗口已关闭，可以重新打开任务继续")
                body = self._body_text(page)
                self._check_account_deactivated(page, session, body=body)
                if self._phone_input_visible(page) and not is_phone_suspended(body):
                    return True
                if is_http_error_page(body):
                    trace_login(
                        session,
                        f"phone_recover_http_error retry={http_error_retries + 1}",
                    )
                    if http_error_retries < 2:
                        http_error_retries += 1
                        stuck_on_code = 0
                        page.wait_for_timeout(2000)
                        try:
                            if http_error_retries == 1:
                                page.reload(wait_until="domcontentloaded", timeout=15_000)
                            else:
                                self._goto(page, restart_url, session)
                        except Exception:
                            self._goto(page, restart_url, session)
                        page.wait_for_timeout(1500)
                        continue
                    break
                if self._retry_error_page(page):
                    stuck_on_code = 0
                    page.wait_for_timeout(1500)
                    continue
                if (
                    "选择账户" in body
                    or "欢迎回来" in body
                    or "choose an account" in body.lower()
                ):
                    clicked = False
                    if email:
                        clicked = bool(
                            page.evaluate(
                                """(email) => {
                                    const buttons = [...document.querySelectorAll('button, [role="button"]')];
                                    const el = buttons.find(b => (b.textContent || '').toLowerCase().includes(email.toLowerCase()));
                                    if (!el) return false;
                                    el.click();
                                    return true;
                                }""",
                                email,
                            )
                        )
                    if not clicked:
                        clicked = bool(
                            page.evaluate(
                                """() => {
                                    const buttons = [...document.querySelectorAll('button, [role="button"]')];
                                    const el = buttons.find(b => (b.textContent || '').includes('@'));
                                    if (!el) return false;
                                    el.click();
                                    return true;
                                }"""
                            )
                        )
                    if clicked:
                        page.wait_for_timeout(2500)
                        continue
                if self._click_any_text(
                    page, ["使用手机号继续", "Continue with phone", "Sign up with phone"]
                ):
                    if self._wait_phone_input(page, timeout=8) and not is_phone_suspended(
                        self._body_text(page)
                    ):
                        return True
                if (
                    "/sign-in-with-chatgpt/codex/consent" in page.url
                    or "使用你的设备代码" in body
                    or "Enter the code" in body
                    or self._device_flow_done(page, submitted=False)
                ):
                    return False
                if self._has_visible_phone_code_input(page):
                    stuck_on_code += 1
                    if stuck_on_code >= 2:
                        if self._click_any_text(
                            page,
                            ["更换手机号", "更改手机号", "更改号码", "Change phone", "Change number"],
                        ) and self._wait_phone_input(page, timeout=5):
                            return True
                        break
                else:
                    stuck_on_code = 0
                page.wait_for_timeout(1200)
        try:
            page.go_back(wait_until="domcontentloaded", timeout=10_000)
            self._wait_phone_input(page, timeout=5)
        except Exception:
            pass
        final_body = self._body_text(page)
        return bool(
            self._phone_input_visible(page)
            and not is_phone_suspended(final_body)
            and not is_http_error_page(final_body)
        )

    def _handle_phone_verification(
        self, page, session: LoginSession, *, email: str = "", restart_url: str | None = None
    ) -> bool:
        """Handle the phone-verification step if it is on screen.

        Returns True when the page was a phone step (handled or already in
        progress), False when there is nothing to do.
        """
        if not is_phone_prompt(page.url, self._body_text(page)):
            return False
        attempts = config.sms_max_retries()
        timeout_limit = min(attempts, self.SMS_TIMEOUT_MAX_RETRIES)
        timeouts = 0
        recovered_suspended = False
        if self._has_visible_phone_code_input(page):
            if session.sms_activation_id:
                res = self._finish_phone_code(page, session)
                if res == "sms_timeout":
                    timeouts += 1
                    trace_login(session, f"sms_timeout on_entry timeouts={timeouts}")
                    if timeouts >= timeout_limit:
                        raise LoginError(
                            "sms_timeout",
                            "等待短信超时（已释放号码）。建议在「设置 → 接码」更换国家/平台后再试，或在验证窗口手动完成。",
                        )
                    session.progress(
                        "waiting_for_sms",
                        "等待短信超时，已释放旧号码，正在重新打开验证页并更换新号码",
                    )
                    if not self._recover_phone_input_page(
                        page, session, email=email, restart_url=restart_url
                    ) and not is_phone_prompt(page.url, self._body_text(page)):
                        return True
                elif res == "phone_suspended":
                    recovered_suspended = True
                    session.progress(
                        "waiting_for_sms",
                        "该号码已被 OpenAI 暂停使用（phone_suspended），正在重新打开验证页并更换新号码",
                    )
                    if not self._recover_phone_input_page(
                        page, session, email=email, restart_url=restart_url
                    ) and not is_phone_prompt(page.url, self._body_text(page)):
                        return True
                else:
                    return bool(res)
            else:
                raise LoginError(
                    "sms_code_unexpected",
                    "页面要求输入短信验证码，但当前没有进行中的接码记录。",
                )
        if not sms_client.enabled():
            raise LoginError(
                "sms_not_configured",
                "该账号需要短信验证。可在设置中配置接码平台，或在验证窗口手动完成。",
            )

        if not recovered_suspended and is_phone_suspended(self._body_text(page)):
            trace_login(session, "phone_suspended on_entry")
            session.progress(
                "waiting_for_sms",
                "该号码已被 OpenAI 暂停使用（phone_suspended），正在重新打开验证页并更换新号码",
            )
            if not self._recover_phone_input_page(
                page, session, email=email, restart_url=restart_url
            ) and not is_phone_prompt(page.url, self._body_text(page)):
                return True

        if is_http_error_page(self._body_text(page)):
            trace_login(session, "phone_http_error on_entry")
            session.progress(
                "waiting_for_sms",
                "手机验证页返回临时错误（HTTP 500），正在刷新重试",
            )
            if not self._recover_phone_input_page(
                page, session, email=email, restart_url=restart_url
            ) and not is_phone_prompt(page.url, self._body_text(page)):
                return True

        self._select_sms_channel(page)
        # Never buy a number until the phone form is actually on screen: the
        # add-phone URL can briefly render the account/login chooser first.
        if not self._wait_phone_input(page, timeout=4):
            if self._click_any_text(
                page, ["使用手机号继续", "Continue with phone", "Sign up with phone"]
            ):
                self._wait_phone_input(page, timeout=10)
            if not self._phone_input_visible(page):
                raise LoginError(
                    "ui_changed",
                    "手机号验证页没有出现输入框（未取号，避免浪费号码）",
                )
        last_error = "未知错误"
        rejected = 0
        for attempt in range(1, attempts + 1):
            activation = None
            try:
                if attempt > 1 and (
                    is_phone_suspended(self._body_text(page))
                    or is_http_error_page(self._body_text(page))
                    or self._has_visible_phone_code_input(page)
                    or not self._wait_phone_input(page, timeout=4)
                ):
                    if not self._recover_phone_input_page(
                        page, session, email=email, restart_url=restart_url
                    ):
                        if not is_phone_prompt(page.url, self._body_text(page)):
                            return True
                        last_error = "提交失败后无法回到手机号输入页"
                        break
                activation, phone = sms_client.acquire_number()
                session.sms_activation_id = activation
                session.progress("waiting_for_sms")
                session.sms_number = phone
                session.message = (
                    f"接码中（第 {attempt}/{attempts} 次）：{mask_phone(phone)}"
                )
                session.touch()

                if not self._fill_phone(page, phone):
                    last_error = "找不到手机号输入框"
                    sms_client.cancel(activation)
                    session.sms_activation_id = None
                    session.sms_number = None
                    continue
                previous_error = self._phone_error_text(page)
                if not self._click_continue(page):
                    last_error = "手机号页找不到「继续」按钮"
                    sms_client.cancel(activation)
                    session.sms_activation_id = None
                    session.sms_number = None
                    continue
                if not self._wait_phone_code_page(
                    page, timeout=30, previous_error=previous_error
                ):
                    body_now = self._body_text(page)
                    trace_login(
                        session,
                        f"phone_before_code_retry attempt={attempt} "
                        f"http_error={is_http_error_page(body_now)} "
                        f"whatsapp={self._code_page_via_whatsapp(page)}",
                    )
                    if is_account_deactivated(body_now):
                        sms_client.cancel(activation)
                        session.sms_activation_id = None
                        session.sms_number = None
                        self._check_account_deactivated(page, session, body=body_now)
                    if is_phone_suspended(body_now):
                        last_error = "该号码已关联到被暂停使用的账户（phone_suspended）"
                        trace_login(session, f"phone_suspended before_code attempt={attempt}")
                        sms_client.cancel(activation)
                        session.sms_activation_id = None
                        session.sms_number = None
                        if attempt < attempts:
                            session.message = (
                                f"该号码已被 OpenAI 暂停使用（phone_suspended），"
                                f"正在更换新号码重试（第 {attempt + 1}/{attempts} 次）"
                            )
                            session.touch()
                        continue
                    if self._code_page_via_whatsapp(page):
                        last_error = (
                            "验证码改由 WhatsApp 发送，接码平台收不到"
                            "（该号码被 OpenAI 判定为虚拟号）"
                        )
                    else:
                        last_error = self._phone_error_text(page) or (
                            "提交手机号后没有进入短信验证码页"
                        )
                    sms_client.cancel(activation)
                    session.sms_activation_id = None
                    session.sms_number = None
                    if is_sms_unavailable(last_error) or "WhatsApp" in last_error:
                        rejected += 1
                        # OpenAI is refusing to text this country's numbers and
                        # falls back to WhatsApp; buying more wastes money.
                        if rejected >= 2:
                            raise LoginError(
                                "sms_number_rejected",
                                "平台连续拒绝向该号码发送短信（自动切到 WhatsApp）。"
                                "请更换接码国家/平台后再试。",
                            )
                    continue
                result = self._finish_phone_code(page, session)
                if result == "phone_suspended":
                    last_error = "该号码已关联到被暂停使用的账户（phone_suspended）"
                    if attempt < attempts:
                        session.progress(
                            "waiting_for_sms",
                            f"该号码已被 OpenAI 暂停使用（phone_suspended），"
                            f"正在更换新号码重试（第 {attempt + 1}/{attempts} 次）",
                        )
                    continue
                if result == "sms_timeout":
                    timeouts += 1
                    last_error = "等待短信验证码超时"
                    trace_login(session, f"sms_timeout attempt={attempt} timeouts={timeouts}")
                    if timeouts >= timeout_limit or attempt >= attempts:
                        raise LoginError(
                            "sms_timeout",
                            f"连续 {timeouts} 个号码均未收到短信验证码（已释放号码）。"
                            "建议在「设置 → 接码」更换国家/平台后再试，或在验证窗口手动完成。",
                        )
                    session.progress(
                        "waiting_for_sms",
                        f"等待短信超时，已释放旧号码，正在更换新号码重试（第 {attempt + 1}/{attempts} 次）",
                    )
                    continue
                return bool(result)
            except LoginError:
                raise
            except sms_client.SmsNoNumbers as exc:
                raise LoginError("sms_no_numbers", exc.message) from exc
            except sms_client.SmsNoBalance as exc:
                raise LoginError("sms_no_balance", exc.message) from exc
            except Exception as exc:  # noqa: BLE001 - retry with a new number
                last_error = str(exc) or exc.__class__.__name__
                if activation:
                    sms_client.cancel(activation)
                    session.sms_activation_id = None
                    session.sms_number = None
                if session.cancel_event.is_set():
                    raise LoginError("cancelled", "登录已取消") from exc
                continue

        raise LoginError(
            "sms_failed",
            f"接码失败（已尝试 {attempts} 个号码）：{last_error}",
        )

    def _retry_error_page(self, page) -> bool:
        body = self._body_text(page)
        if is_http_error_page(body):
            self._ensure_visible(page)
            page.wait_for_timeout(2000)
            try:
                page.reload(wait_until="domcontentloaded", timeout=15_000)
            except Exception:
                return False
            page.wait_for_timeout(1500)
            return True
        if is_account_deactivated(body):
            return False
        if "糟糕，出错了" not in body or is_phone_suspended(body):
            return False
        self._ensure_visible(page)
        if not self._js_click_text(page, "重试"):
            return False
        page.wait_for_timeout(1500)
        return True

    @staticmethod
    def _official_workspace_consent(page):
        parsed = urlparse(page.url)
        return (parsed.scheme == "https" and parsed.netloc == "auth.openai.com"
                and parsed.path.rstrip("/") == "/sign-in-with-chatgpt/codex/consent")

    @staticmethod
    def _workspace_options(page):
        # Read labels as rendered, including hidden native radios whose labels
        # provide the visible controls. Never infer Team from its display name.
        return page.locator('input[type="radio"][name="workspace_id"]').evaluate_all(r"""elements => {
            const visible = el => {
                const rect = el.getBoundingClientRect(), style = getComputedStyle(el);
                return rect.width > 0 && rect.height > 0 && style.visibility !== 'hidden' && style.display !== 'none';
            };
            const labels = [...document.querySelectorAll('label')];
            return elements.map((el, index) => {
                const ownLabels = [...(el.labels || [])], label = ownLabels.find(visible);
                return {index, value: el.value, label: ownLabels.map(item => item.innerText).join('\n').trim(),
                    checked: el.checked, enabled: !el.disabled && el.getAttribute('aria-disabled') !== 'true',
                    visible: visible(el) || !!label, input_visible: visible(el), label_index: labels.indexOf(label)};
            });
        }""")

    @staticmethod
    def _choose_workspace(options, workspace_id):
        personal_labels = {"personal", "personal account", "personal workspace", "个人账户", "个人账号",
                           "个人工作区", "个人工作空间", "個人帳戶", "個人帳號", "個人工作區", "個人工作空間"}
        def personal(option):
            return any(" ".join(line.casefold().split()) in personal_labels
                       for line in str(option.get("label") or "").splitlines())
        if not options or any(not item.get("value") or not item.get("label") for item in options):
            return None
        if len({item["value"] for item in options}) != len(options):
            return None
        if workspace_id:
            candidates = [item for item in options if item["value"] == workspace_id and not personal(item)]
        else:
            # A single unlabelled identity is not proof of a Team workspace.
            # The observed official form separates a named workspace from an
            # explicitly labelled personal account; require that distinction.
            if not any(personal(item) for item in options):
                return None
            candidates = [item for item in options if not personal(item)]
        if len(candidates) != 1 or not candidates[0].get("enabled") or not candidates[0].get("visible"):
            return None
        return candidates[0]

    def _approve_browser_authorization(self, page, session):
        """Confirm only an unambiguous official workspace form, once.

        Selecting a radio or clicking Continue is not proof of authorization;
        the official callback must still save auth.json for this login request.
        """
        deadline = time.monotonic() + 14 * 60
        submitted = False
        reason = "请选择目标工作区并完成授权"
        session.input_finished()
        session.phase = "authorizing_workspace"
        for _ in range(40):
            self._manual_check(page, session, deadline)
            if session.auth_path.exists():
                session.input_finished()
                return
            if session.process is not None and session.process.poll() is not None:
                raise LoginError("browser_auth_failed", "浏览器授权未通过，请检查工作区权限并重新登录")
            if session.manual_event.is_set():
                reason = "已切换为手动授权"
                break
            if submitted:
                page.wait_for_timeout(500)
                continue
            if not self._official_workspace_consent(page):
                reason = "请完成浏览器登录和授权"
                break
            try:
                options = self._workspace_options(page)
                if not options:  # The consent route renders before its form.
                    page.wait_for_timeout(500)
                    continue
                choice = self._choose_workspace(options, session.workspace_id)
                if choice is None:
                    break
                if not choice["checked"]:
                    if not self._official_workspace_consent(page):
                        break
                    if session.manual_event.is_set() or session.cancel_event.is_set():
                        continue
                    if choice["label_index"] >= 0:
                        page.locator("label").nth(choice["label_index"]).click(timeout=1500)
                    else:
                        page.locator('input[type="radio"][name="workspace_id"]').nth(choice["index"]).check(timeout=1500)
                # Re-read after React change handlers: a stale radio/selection
                # must not cause a different workspace to be authorized.
                current = self._workspace_options(page)
                selected = self._choose_workspace(current, session.workspace_id)
                if (not self._official_workspace_consent(page) or selected is None
                        or selected["value"] != choice["value"]
                        or [item["value"] for item in current if item["checked"]] != [choice["value"]]):
                    break
                buttons = [button for button in page.get_by_role("button", name=re.compile(r"^(?:继续|Continue)$")).all()
                           if button.is_visible() and button.is_enabled()]
                if len(buttons) != 1:
                    page.wait_for_timeout(500)
                    continue
                if not self._official_workspace_consent(page):
                    break
                if session.manual_event.is_set() or session.cancel_event.is_set():
                    continue
                # Set before click: a timeout may still have submitted the form.
                submitted = True
                session.message = "已确认工作区，正在等待授权结果"
                session.touch()
                buttons[0].click(timeout=2000, no_wait_after=True)
            except LoginError:
                raise
            except Exception:
                # DOM transitions and navigation can detach controls. If the
                # click was attempted, do not repeat it or restart OAuth.
                pass
            page.wait_for_timeout(500)
        if submitted:
            reason = "已提交工作区授权，正在等待结果；若页面仍需确认，请手动完成"
        self._wait_manual_authorization(page, session, reason)

    def _ensure_target_account(
        self, page, email: str, password: str, totp: str, session: LoginSession, start_url=None
    ) -> None:
        self._goto(page, start_url or "https://chatgpt.com/auth/login", session)
        page.wait_for_timeout(1200)
        self._ensure_visible(page)

        current = self._get_chatgpt_email(page, timeout_ms=2_000) if start_url else self._get_chatgpt_email(page)
        if session.cancel_event.is_set():
            raise LoginError("cancelled", "登录已取消")
        if current and current.lower() == email.lower() and not start_url:
            return

        # A per-account profile should not normally hold another account, but
        # clear cookies if it does so the target account can log in cleanly.
        if current and current.lower() != email.lower():
            try:
                page.context.clear_cookies()
            except Exception:
                pass
            self._goto(page, start_url or "https://chatgpt.com/auth/login", session)
            page.wait_for_timeout(1200)

        disabled_email = 0
        password_switch_attempts = 0
        unknown_since = None
        submitted_step = None
        for _ in range(24):
            if session.cancel_event.is_set():
                raise LoginError("cancelled", "登录已取消")
            if start_url and (session.auth_path.exists() or self._official_workspace_consent(page)):
                return
            if not _official_login_page(page.url):
                if start_url:
                    self._wait_manual_authorization(page, session, "请完成浏览器授权或组织 SSO 登录", resume_browser_authorization=True)
                else:
                    self._wait_manual_signin(page, email, session, "请在浏览器确认当前登录页面")
                return
            session.observe_page(page)
            if session.manual_event.is_set():
                self._wait_manual_signin(page, email, session, "已切换为手动验证")
                return
            self._ensure_visible(page)
            self._check_account_deactivated(page, session)

            if self._retry_error_page(page):
                page.wait_for_timeout(1200)
                continue

            if self._handle_phone_verification(
                page, session, email=email, restart_url=start_url or "https://chatgpt.com/auth/login"
            ):
                continue

            body = self._body_text(page)
            # Headings can wrap across lines (e.g. "查看你的身份验证器\n应用"),
            # so match on a whitespace-stripped copy for step detection.
            body_norm = re.sub(r"\s+", "", body)

            # Already logged in?
            if "今天想聊点什么" in body or "新聊天" in body:
                page.wait_for_timeout(1200)
                current = self._get_chatgpt_email(page)
                if current and current.lower() == email.lower():
                    trace_login(session, f"signin_done url={page.url}")
                    return
                # The session endpoint may lag behind the UI; retry.
                page.wait_for_timeout(1200)
                continue

            # The ordinary email/password forms also say "Welcome back".
            # Visible fields take precedence over that shared heading. Keep
            # these locators identical to the actual form handlers below.
            email_input = page.locator(EMAIL_INPUT_SELECTOR)
            password_input = page.locator(PASSWORD_INPUT_SELECTOR)
            otp_input = page.locator(OTP_INPUT_SELECTOR)
            password_visible = self._is_visible(password_input)
            email_verification = not password_visible and _email_verification_step(page.url, body_norm)
            has_login_form = (email_verification or password_visible or self._is_visible(email_input)
                              or self._is_visible(otp_input))
            if has_login_form:
                unknown_since = None
            if not has_login_form and any(marker in body.casefold() for marker in (
                    "选择账户", "选择账号", "欢迎回来", "choose an account", "welcome back")):
                if not self._click_any_text(
                    page,
                    ["使用其他帐户", "使用其他账户", "Use another account"],
                ):
                    clicked = page.evaluate(
                        """(email) => {
                            const buttons = [...document.querySelectorAll('button, [role="button"]')];
                            const el = buttons.find(b => (b.textContent || '').toLowerCase().includes(email.toLowerCase()));
                            if (!el) return false;
                            el.click();
                            return true;
                        }""",
                        email,
                    )
                    if not clicked:
                        page.wait_for_timeout(800)
                        continue
                page.wait_for_timeout(1800)
                continue

            if email_verification:
                if password and password_switch_attempts < 2:
                    outcome = self._wait_and_choose_password_login(page, session, password_input, otp_input)
                    if outcome == "clicked":
                        password_switch_attempts += 1
                        trace_login(session, f"email_verification_password_clicked attempt={password_switch_attempts}")
                        self._wait_for_password_step(page, session, password_input)
                        continue
                    if outcome == "left":
                        continue
                    if outcome == "manual":
                        self._wait_manual_signin(page, email, session, "已切换为手动验证")
                        return
                    trace_login(session, f"email_verification_password_skip reason={outcome}")
                else:
                    reason = "no_password" if not password else "max_attempts"
                    trace_login(session, f"email_verification_password_skip reason={reason}")
                self._wait_manual_signin(page, email, session, "请输入邮箱验证码")
                return

            # TOTP step.
            if _is_totp_step(page.url, body, body_norm):
                if submitted_step == "verification":
                    self._wait_manual_signin(page, email, session, "验证页面仍未完成，请在浏览器核对提示")
                    return
                if not totp:
                    self._wait_manual_signin(page, email, session, "该账号需要验证器验证码，尚未提供 TOTP 密钥")
                    return
                remaining = totp_remaining()
                if remaining < 6:
                    page.wait_for_timeout((remaining + 1) * 1000)
                code = totp_code(totp)
                try:
                    self._fill_totp_code(page, code)
                    submitted_step = "verification"
                except LoginError:
                    raise
                except Exception:
                    # React can disable/detach the OTP input the moment the
                    # code is accepted and start the callback navigation.
                    # Let the outer loop re-detect the next state instead
                    # of turning a successful login into a failure.
                    page.wait_for_timeout(1200)
                    continue
                trace_login(session, "totp_submitted")
                try:
                    self._click_continue(page)
                except Exception:
                    pass
                self._wait_after_submit(
                    page,
                    session,
                    step="verification",
                    field_locator=page.locator(OTP_INPUT_SELECTOR),
                )
                continue

            # Password step.
            if "输入密码" in body_norm or password_visible:
                if submitted_step == "password":
                    self._wait_manual_signin(page, email, session, "密码已提交，请在浏览器核对提示")
                    return
                if not password:
                    raise LoginError("password_missing", "账号池里没有保存密码")
                try:
                    field = password_input.first
                    field.wait_for(state="visible", timeout=15_000)
                    # The previous step's password input can remain briefly as
                    # a detached node while the next page renders. Do not fill
                    # a disabled/detached field; let the loop re-detect the
                    # actual step (password, TOTP, or error).
                    if not field.is_enabled():
                        page.wait_for_timeout(900)
                        continue
                    field.fill(password)
                    submitted_step = "password"
                    if not self._click_continue(page):
                        raise LoginError(
                            "ui_changed", "找不到密码步骤的「继续」按钮"
                        )
                except LoginError:
                    raise
                except Exception:
                    # A DOM transition (password -> TOTP) can detach the field
                    # mid-fill. Retry from the top instead of failing the login.
                    page.wait_for_timeout(1200)
                    continue
                trace_login(session, "password_submitted")
                self._wait_after_submit(
                    page,
                    session,
                    step="password",
                    field_locator=password_input,
                )
                continue

            # Email step.
            if self._is_visible(email_input):
                try:
                    field = email_input.first
                    # The field renders disabled until the page hydrates, and it
                    # disappears entirely when OpenAI already knows the address
                    # and jumps straight to /log-in/password. Neither is an
                    # error: re-detect the step on the next iteration.
                    if not field.is_enabled():
                        disabled_email += 1
                        if disabled_email >= 10:
                            raise LoginError(
                                "email_disabled",
                                "邮箱输入框一直是禁用状态（通常是人机校验/Cloudflare 没通过，"
                                "或页面停在半截）。请在前台 Chrome 窗口里重试一次。",
                            )
                        page.wait_for_timeout(700)
                        continue
                    disabled_email = 0
                    field.fill(email)
                    if not self._click_continue(page):
                        raise LoginError(
                            "ui_changed", "找不到邮箱步骤的「继续」按钮"
                        )
                except LoginError:
                    raise
                except Exception:
                    # Detached mid-fill（通常是自动跳到了密码步骤）属于进度，
                    # 让循环重新识别当前步骤，不要把登录判死。
                    page.wait_for_timeout(1200)
                    continue
                page.wait_for_timeout(2200)
                continue

            # A short rendering transition is normal. On a persistent unknown
            # page give control back, keeping the same authorization request.
            if unknown_since is None:
                unknown_since = time.monotonic()
            elif time.monotonic() - unknown_since >= 8:
                self._wait_manual_signin(page, email, session, "当前页面需要在浏览器中确认")
                return
            page.wait_for_timeout(1200)

        raise LoginError(
            "login_flow_timeout",
            "尚未确认登录结果，请查看当前验证窗口，或取消后改用系统浏览器授权。",
        )

    def _fill_device_code(self, page, code: str) -> bool:
        """Fill the 9 device-code boxes, verifying each one stuck.

        React re-renders these inputs as the code is entered; a plain
        ``fill()`` loop can lose a character and leave 继续 disabled. Retry the
        empty/mismatched boxes a few times and verify the concatenated value.
        """
        chars = str(code).replace("-", "").strip()
        if not chars:
            return False
        inputs = page.locator('input[maxlength="1"]')
        try:
            count = inputs.count()
        except Exception:
            return False
        if count == 0:
            return False
        for _ in range(3):
            for index, char in enumerate(chars[:count]):
                box = inputs.nth(index)
                try:
                    if box.input_value() == char:
                        continue
                    box.click()
                    box.fill(char)
                except Exception:
                    continue
            page.wait_for_timeout(450)
            try:
                values = "".join(inputs.nth(i).input_value() for i in range(count))
            except Exception:
                values = ""
            if values.startswith(chars):
                return True
        return False

    def _device_flow_done(self, page, submitted: bool = True) -> bool:
        """Strict success check for the device approval page.

        The OAuth callback URL (``/deviceauth/callback?code=...``) is the SPA
        route that *hosts* the code-entry form, so a URL check alone returns
        success while the form is still empty (and the CLI keeps waiting).
        The form and its 9 inputs always win; only after the code has been
        submitted do the success banners count.
        """
        body = self._body_text(page)
        if "使用你的设备代码" in body or "Enter the code" in body:
            return False
        inputs = page.locator('input[maxlength="1"]')
        try:
            for index in range(min(inputs.count(), 3)):
                if inputs.nth(index).is_visible():
                    return False
        except Exception:
            pass
        if not submitted:
            return False
        if any(
            marker in body
            for marker in (
                "已登录 Codex",
                "Signed in to Codex",
                "设备已授权",
                "Device authorized",
                "You may now close this window",
                "You can close this window",
            )
        ):
            return True
        # Fallback: the flow left the auth host for an app page without the
        # code form (some builds redirect straight to chatgpt.com).
        url = page.url.lower()
        return "chatgpt.com" in url and "auth.openai.com" not in url

    def _enable_device_code_login(self, page) -> bool:
        """Enable 设置 → 安全 → 「设备代码登录」 for accounts that block the flow.

        New accounts default to the toggle being off; the consent page then
        refuses to authorize the CLI. The browser is already signed in, so we
        can flip it and re-enter the device flow instead of asking the user.
        """
        script = """() => {
            const switches = [...document.querySelectorAll('[role="switch"]')];
            const detail = (el) => {
                const id = el.getAttribute('aria-labelledby') || '';
                const labelEl = id ? document.getElementById(id) : null;
                let text = labelEl ? (labelEl.textContent || '') : '';
                if (!/设备代码|device code/i.test(text)) {
                    let node = el.parentElement;
                    for (let i = 0; i < 5 && node; i += 1) {
                        text += ' ' + (node.innerText || '');
                        node = node.parentElement;
                    }
                }
                return text;
            };
            const target = switches.find(
                (el) => /设备代码|device code/i.test(detail(el))
            );
            if (!target) return {found: false};
            const checked = target.getAttribute('aria-checked') === 'true';
            return {found: true, checked};
        }"""
        try:
            self._goto(page, "https://chatgpt.com/settings/security")
            page.wait_for_timeout(4000)
            state = {}
            for _ in range(10):
                state = page.evaluate(script) or {}
                if state.get("found"):
                    break
                page.wait_for_timeout(1200)
            if not state.get("found"):
                return False
            if state.get("checked"):
                return True
            page.evaluate(
                """() => {
                    const switches = [...document.querySelectorAll('[role="switch"]')];
                    const target = switches.find((el) => {
                        const id = el.getAttribute('aria-labelledby') || '';
                        const labelEl = id ? document.getElementById(id) : null;
                        let text = labelEl ? (labelEl.textContent || '') : '';
                        if (!/设备代码|device code/i.test(text)) {
                            let node = el.parentElement;
                            for (let i = 0; i < 5 && node; i += 1) {
                                text += ' ' + (node.innerText || '');
                                node = node.parentElement;
                            }
                        }
                        return /设备代码|device code/i.test(text);
                    });
                    if (target) target.click();
                }"""
            )
            page.wait_for_timeout(2500)
            for _ in range(6):
                after = page.evaluate(script) or {}
                if after.get("found") and after.get("checked"):
                    return True
                page.wait_for_timeout(900)
            return False
        except LoginError:
            raise
        except Exception:
            return False

    def _approve_device_code(
        self,
        page,
        email: str,
        device_url: str,
        device_code: str,
        session: LoginSession,
    ) -> None:
        self._goto(page, device_url, session)
        page.wait_for_timeout(1500)
        self._ensure_visible(page)
        trace_login(session, f"device_start url={page.url}")
        if session.manual_event.is_set():
            self._wait_manual_authorization(page, session, "已切换为手动授权")
            return

        error_retries = 0
        submitted = False
        setting_fixed = False
        for iteration in range(1, 15):
            if session.cancel_event.is_set():
                raise LoginError("cancelled", "登录已取消")
            if session.manual_event.is_set():
                self._wait_manual_authorization(page, session, "已切换为手动授权")
                return
            if not _official_login_page(page.url):
                self._wait_manual_authorization(page, session, "请在浏览器中确认授权页面")
                return
            self._ensure_visible(page)
            self._check_account_deactivated(page, session)

            if self._retry_error_page(page):
                error_retries += 1
                if error_retries > 3:
                    raise LoginError(
                        "sentinel_timeout",
                        "设备码授权页反复出现「糟糕，出错了」，通常是 Sentinel token 超时。"
                        "请确认自动化 Chrome 窗口保持前台可见后重试。",
                    )
                page.wait_for_timeout(1500)
                continue

            if self._handle_phone_verification(page, session, email=email, restart_url=device_url):
                continue

            body = self._body_text(page)
            trace_login(
                session,
                f"iter={iteration} submitted={submitted} url={page.url}",
            )
            if self._device_flow_done(page, submitted):
                trace_login(session, "device_done url=%s" % page.url)
                page.wait_for_timeout(1200)
                return

            # Device consent can require a fresh email/authenticator challenge
            # even when the separate ChatGPT session is already signed in.
            if self._code_form(page):
                self._wait_manual_signin(page, email, session, "设备授权需要额外验证", authorization_step=True)
                session.input_finished()
                session.phase = "authorizing_device"
                continue

            if "请在 ChatGPT 安全设置中" in body or (
                "启用设备代码登录" in body and not submitted
            ):
                if not setting_fixed and self._enable_device_code_login(page):
                    setting_fixed = True
                    trace_login(session, "device_code_setting_enabled")
                    self._goto(page, device_url, session)
                    page.wait_for_timeout(1800)
                    continue
                raise LoginError(
                    "device_code_login_disabled",
                    "该账号没有启用「为 Codex、Excel、PowerPoint 和 Word 启用设备代码登录」。"
                    "请先在 chatgpt.com/settings/security 打开该开关，再重试。",
                )

            if "选择账户" in body or "欢迎回来" in body:
                clicked = page.evaluate(
                    """(email) => {
                        const buttons = [...document.querySelectorAll('button, [role="button"]')];
                        const el = buttons.find(b => (b.textContent || '').toLowerCase().includes(email.toLowerCase()));
                        if (!el) return false;
                        el.click();
                        return true;
                    }""",
                    email,
                )
                if not clicked:
                    clicked = page.evaluate(
                        """() => {
                            const buttons = [...document.querySelectorAll('button, [role="button"]')];
                            const el = buttons.find(b => (b.textContent || '').includes('@'));
                            if (!el) return false;
                            el.click();
                            return true;
                        }"""
                    )
                if clicked:
                    page.wait_for_timeout(3000)
                    continue

            if "/sign-in-with-chatgpt/codex/consent" in page.url:
                if self._click_continue(page):
                    page.wait_for_timeout(3500)
                    continue
                raise LoginError("ui_changed", "同意页找不到「继续」按钮")

            inputs = page.locator('input[maxlength="1"]')
            if "使用你的设备代码" in body or inputs.count() >= 9:
                if not self._fill_device_code(page, device_code):
                    trace_login(session, "device_code_fill_failed")
                    page.wait_for_timeout(1200)
                    continue
                page.wait_for_timeout(400)
                if not self._click_continue(page):
                    trace_login(session, "device_code_continue_not_clickable")
                    page.wait_for_timeout(1500)
                    continue
                submitted = True
                trace_login(session, "device_code_submitted")
                page.wait_for_timeout(3500)
                continue

            page.wait_for_timeout(1500)

        body = self._body_text(page)
        if self._device_flow_done(page, submitted):
            return
        raise LoginError(
            "device_code_not_accepted",
            "设备码授权没有完成。请检查设备码是否过期，或手动在浏览器完成。",
            body[-1000:],
        )


class LoginManager:
    def __init__(
        self,
        store: AccountStore,
        codex_cmd: list[str] | None = None,
        driver_name: str | None = None,
        sessions_dir: Path | None = None,
        profile_root: Path | None = None,
        driver_factory=None,
        history_path: Path | None = None,
        concurrency: int | None = None,
    ):
        self.store = store
        self.codex_cmd = codex_cmd
        # ``None`` means "ask config on every use", so a driver change from the
        # dashboard takes effect without restarting the service.
        self._driver_name = driver_name
        self.sessions_dir = sessions_dir or config.login_sessions_dir()
        self.profile_root = profile_root or config.browser_profile_dir()
        self.driver_factory = driver_factory
        # ``None`` means "ask config on every use" (hot-apply from the UI).
        self._concurrency = concurrency
        # Login history survives a service restart: without it the dashboard
        # looked like "no logins ever happened" after every restart.
        self.history_path = Path(history_path) if history_path else (
            self.sessions_dir.parent / "login-history.json"
        )
        self._sessions: dict[str, LoginSession] = {}
        self._lock = threading.RLock()
        # Login queue: each Playwright login opens its own headed Chrome, so
        # several may run at once but the ceiling stays low (default 2).
        self._active: dict[str, str] = {}
        self._queue: list[str] = []
        self._pending: dict[str, str] = {}
        self._reserved = 0
        self._queue_cv = threading.Condition(self._lock)
        self._workers: list[threading.Thread] = []
        # Scrub any plaintext auth.json left by an interrupted older run.
        try:
            for stale in self.sessions_dir.glob("*/auth.json"):
                try:
                    stale.unlink()
                except Exception:
                    pass
        except Exception:
            pass
        self._load_history()

    def concurrency(self) -> int:
        value = self._concurrency
        if value is None:
            try:
                value = config.login_concurrency()
            except Exception:
                value = 1
        try:
            return max(1, min(4, int(value)))
        except (TypeError, ValueError):
            return 1

    # ------------------------------------------------------------- history
    HISTORY_LIMIT = 50

    def _load_history(self) -> None:
        try:
            raw = self.history_path.read_text(encoding="utf-8")
            entries = json.loads(raw)
        except (OSError, ValueError):
            return
        if not isinstance(entries, list):
            return
        loaded: dict[str, LoginSession] = {}
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            session_id = str(entry.get("id") or "")
            email = str(entry.get("email") or "")
            if not session_id or not email:
                continue
            status = str(entry.get("status") or "failed")
            message = str(entry.get("message") or "")
            error = entry.get("error")
            if status == "failed" and error == "cli_failed" and entry.get("login_method", "device") == "device":
                diagnostic = old_device_failure(self.sessions_dir, session_id)
                if diagnostic:
                    error, message = diagnostic, DEVICE_ERRORS[diagnostic]
            if status in ACTIVE_STATUSES | {"queued"}:
                # The service died while this login was in flight; the codex
                # process and Chrome window went with it.
                status = "failed"
                error = "interrupted"
                message = "服务重启，这次登录被中断（需要重新点一次登录）。"
            session = LoginSession(
                id=session_id,
                email=email,
                codex_home=Path(
                    entry.get("codex_home") or (self.sessions_dir / session_id)
                ),
                status=status,
                message=message,
                driver=str(entry.get("driver") or "playwright"),
                error=error,
                source=str(entry.get("source") or "unknown"),
                phase=str(entry.get("phase") or "unknown"),
                attempt=int(entry.get("attempt") or 1),
                initial_login=bool(entry.get("initial_login")),
                purpose=str(entry.get("purpose") or "login"),
                identity_type=str(entry.get("identity_type") or "personal"),
                login_method=str(entry.get("login_method") or "device"),
                profile_id=entry.get("profile_id"),
                workspace_id=entry.get("workspace_id"),
                attempt_errors=list(entry.get("attempt_errors") or []),
                started_at=float(entry.get("started_at") or 0.0),
                updated_at=float(entry.get("updated_at") or 0.0),
            )
            session.done_event.set()
            loaded[session_id] = session
        with self._lock:
            for session_id, session in loaded.items():
                self._sessions.setdefault(session_id, session)

    def _persist(self) -> None:
        with self._lock:
            ordered = sorted(
                self._sessions.values(), key=lambda item: item.started_at, reverse=True
            )
            # History is capped on disk; drop the same overflow from memory so a
            # long-running service does not accumulate dead sessions forever.
            for stale in ordered[self.HISTORY_LIMIT :]:
                if stale.status not in ACTIVE_STATUSES | {"queued"}:
                    self._sessions.pop(stale.id, None)
            records = []
            retained = [s for s in ordered if s.status in ACTIVE_STATUSES | {"queued"}]
            retained += [s for s in ordered if s not in retained][:self.HISTORY_LIMIT]
            for session in retained:
                record = session.to_public()
                # Never write the one-time device code or CLI output to disk.
                record.pop("device_code", None)
                record.pop("sms_number", None)
                record.pop("sms_active", None)
                record.pop("challenge", None)
                record.pop("browser_step", None)
                if session.login_method == "browser":
                    record.pop("verification_url", None)
                records.append(record)
            try:
                self.history_path.parent.mkdir(parents=True, exist_ok=True)
                tmp = self.history_path.with_suffix(".tmp")
                tmp.write_text(
                    json.dumps(records, ensure_ascii=False, indent=1), encoding="utf-8"
                )
                os.replace(tmp, self.history_path)
            except OSError:
                pass

    def _note(self, session: LoginSession) -> None:
        session.message = _redact_login_output(session.message)
        session.touch()
        self._persist()

    def _session_changed(self, session):
        with self._queue_cv:
            self._note(session)
            self._queue_cv.notify_all()

    @property
    def driver_name(self) -> str:
        """Effective login driver (dashboard > env > default)."""
        return self._driver_name or config.login_driver()

    @driver_name.setter
    def driver_name(self, value: str | None) -> None:
        self._driver_name = value

    def _command(self, browser=False) -> list[str]:
        if self.codex_cmd:
            return self.codex_cmd
        exe = config.find_codex_exe()
        if not exe:
            raise LoginError(
                "codex_not_found",
                "找不到 codex.exe。请在设置中的使用引导重新检测或选择位置。",
            )
        if exe.lower().endswith((".cmd", ".bat")):
            return ["cmd.exe", "/c", exe, "login"] + ([] if browser else ["--device-auth"])
        return [exe, "login"] + ([] if browser else ["--device-auth"])

    def _identity_options(self, email, identity_type, profile_id, workspace_id):
        if identity_type not in {"personal", "team"}:
            raise LoginError("invalid_identity_type", "请选择个人或 Team 身份")
        if profile_id:
            profile = self.store.resolve_auth_profile(profile_id)
            if not profile:
                raise LoginError("profile_not_found", "工作区记录不存在，请刷新账号池")
            if (profile.get("email") or "").casefold() != email.casefold():
                raise LoginError("account_mismatch", "工作区不属于本次登录账号")
            actual_workspace = profile.get("workspace_id") or profile.get("account_id")
            if workspace_id and workspace_id != actual_workspace:
                raise LoginError("workspace_mismatch", "工作区与所选记录不一致")
            workspace_id = actual_workspace
            identity_type = "team" if is_team_plan(profile.get("plan")) else "personal"
        return identity_type, profile_id, workspace_id

    def _initial_login(self, email, profile_id=None, workspace_id=None, identity_type="personal"):
        if identity_type == "team" and not profile_id:
            return True
        try:
            return not self.store.has_auth_snapshot(profile_id or email)
        except ValueError:
            return True

    def _release_callback(self, session):
        if session.callback_owned:
            session.callback_owned = False
            _BROWSER_AUTH_LOCK.release()

    def start(self, email: str, *, source: str = "manual", queued_session_id: str | None = None, purpose="login", identity_type="personal", profile_id=None, workspace_id=None) -> LoginSession:
        if not config.login_enabled():
            raise LoginError(
                "login_disabled",
                "登录助手未开启，请在「设置 → 登录」中启用登录助手。",
            )
        queued = self._sessions.get(queued_session_id) if queued_session_id else None
        if queued and queued.driver == "manual" and queued.login_method == "browser":
            # Official browser authorization has no use for stored secrets.
            secret = {} if self.store.get(email) else None
        else:
            secret = self.store.get_secret(email)
        if secret is None:
            raise LoginError("account_not_found", f"账号池里没有 {email}")
        purpose = queued.purpose if queued else purpose
        if queued:
            identity_type, profile_id, workspace_id = queued.identity_type, queued.profile_id, queued.workspace_id
        else:
            identity_type, profile_id, workspace_id = self._identity_options(email, identity_type, profile_id, workspace_id)
        requested_driver = queued.driver if queued else ("playwright" if purpose == "totp_setup" else self.driver_name)
        if purpose not in {"login", "totp_setup"}:
            raise LoginError("invalid_purpose", "不支持的账号操作")
        if not secret.get("password") and purpose == "login" and requested_driver != "manual":
            requested_driver = "manual"

        key = queued.queue_key if queued else _login_key(email, identity_type, profile_id, workspace_id)
        with self._queue_cv:
            if queued_session_id:
                queued_session = self._sessions.get(queued_session_id)
                if queued_session and (queued_session.cancel_event.is_set() or self._pending.get(key) != queued_session_id):
                    return queued_session
            existing_id = self._active.get(key)
            existing = self._sessions.get(existing_id) if existing_id else None
            if existing is not None and existing.status in ACTIVE_STATUSES:
                return existing

            pending_id = self._pending.pop(key, None)
            session = self._sessions.get(pending_id) if pending_id else None
            if session is None:
                session_id = uuid.uuid4().hex[:12]
                session = LoginSession(
                    id=session_id, email=email, codex_home=self.sessions_dir / session_id,
                    driver=requested_driver, source=source, purpose=purpose,
                    identity_type=identity_type, profile_id=profile_id, workspace_id=workspace_id,
                    login_method="browser" if identity_type == "team" and purpose == "login" else "device",
                    initial_login=self._initial_login(email, profile_id, workspace_id, identity_type),
                )
                self._sessions[session.id] = session
            self._queue = [value for value in self._queue if value.lower() != key]
            self._active[key] = session.id
            session.on_change = self._session_changed
            session.status = "starting"
            session.phase = "starting_browser_auth" if session.login_method == "browser" else "generating_device_code"
            session.message = "正在准备工作区授权" if session.login_method == "browser" else "正在生成设备登录码"
            self._note(session)
            self._persist()
        # Register before starting the CLI. Cold starts and their failures must
        # remain visible, and duplicate clicks must attach to this same task.
        try:
            from .components import ComponentError, browser_components, managed_browser_required
            if self.driver_factory is None and session.driver == "playwright" and managed_browser_required() and not (session.purpose == "totp_setup" and secret.get("totp")):
                def progress(message):
                    if session.message != "准备登录浏览器：" + message:
                        session.phase = "preparing_browser"
                        session.message = "准备登录浏览器：" + message
                        self._note(session)
                try:
                    browser_components().ensure_ready(session.cancel_event, progress)
                except ComponentError as exc:
                    if session.login_method != "browser":
                        raise LoginError("browser_component_failed", str(exc)) from exc
                    session.driver = "manual"
                session.phase = "starting_browser_auth" if session.login_method == "browser" else "generating_device_code"
                session.message = "正在准备工作区授权" if session.login_method == "browser" else "正在生成设备登录码"
                self._note(session)
            if session.purpose == "totp_setup":
                session.phase = "configuring_totp"
                session.message = "正在打开该账号的安全设置"
                self._note(session)
                threading.Thread(target=self._run_totp_setup, args=(session, secret), daemon=True,
                                 name=f"totp-setup-{session.id}").start()
                return session
            session.codex_home.mkdir(parents=True, exist_ok=True)
            if session.login_method == "browser":
                session.phase = "waiting_for_callback_slot"
                session.message = "等待浏览器授权通道"
                self._note(session)
                while not _BROWSER_AUTH_LOCK.acquire(timeout=0.2):
                    if session.cancel_event.is_set():
                        raise LoginError("cancelled", "登录已取消")
                session.callback_owned = True
                session.phase = "starting_browser_auth"
                self._note(session)
            for startup_attempt in range(1, 3):
                session.attempt = startup_attempt
                try:
                    if session.login_method == "browser":
                        try:
                            def callback_progress(phase, message):
                                session.phase, session.message = phase, message
                                self._note(session)
                            proc, code, url, out = start_browser_auth(session.codex_home,
                                workspace_id=session.workspace_id, cancel_event=session.cancel_event,
                                progress=callback_progress)
                        except LoginError as exc:
                            if exc.code != "browser_auth_unsupported":
                                raise
                            session.driver = "manual"
                            session.browser_opened_by_cli = True
                            session.message = "当前 Codex 版本改用系统浏览器授权，请在弹出的页面完成登录"
                            self._note(session)
                            proc, code, url, out = start_device_auth(self._command(browser=True),
                                session.codex_home, output_path=session.codex_home / "cli.log",
                                cancel_event=session.cancel_event, browser_auth=True)
                    else:
                        proc, code, url, out = start_device_auth(
                            self._command(), session.codex_home,
                            output_path=session.codex_home / "cli.log",
                            cancel_event=session.cancel_event,
                        )
                    break
                except LoginError as exc:
                    detail = str(exc.detail or "").lower()
                    transient = exc.code == "device_code_not_found" and any(value in detail for value in (
                        "timed out", "timeout", "connection reset", "connection refused", "tls", "502", "503", "504",
                    )) and not any(value in detail for value in ("429", "403", "401", "rate limit"))
                    if startup_attempt == 2 or not transient:
                        raise
                    session.attempt_errors.append({"phase": session.phase, "error": exc.code})
                    session.message = "生成设备码时网络暂时失败，正在重试（1/1）"
                    self._note(session)
                    if session.cancel_event.wait(2):
                        raise LoginError("cancelled", "登录已取消")
        except Exception as exc:
            self._release_callback(session)
            session.status = "cancelled" if session.cancel_event.is_set() else "failed"
            session.error = getattr(exc, "code", "cli_start_failed")
            session.message = getattr(exc, "message", str(exc))
            detail = getattr(exc, "detail", None)
            if detail:
                session.attempt_errors.append({
                    "phase": session.phase, "error": session.error,
                    "detail": _redact_login_output(detail)[:600],
                })
            self._note(session)
            with self._queue_cv:
                self._active.pop(key, None)
                self._queue_cv.notify_all()
            session.done_event.set()
            return session
        session.process = proc
        session.output = out
        session.device_code = code
        session.verification_url = url
        session.status = "waiting_for_browser"
        session.progress("opening_browser", "" if session.login_method == "browser" else "设备码已生成。")
        self._note(session)

        threading.Thread(
            target=self._run,
            args=(session, secret),
            daemon=True,
            name=f"login-{session.id}",
        ).start()
        return session

    def enqueue(self, email: str, *, source: str = "manual", purpose="login", identity_type="personal",
                profile_id=None, workspace_id=None, system_browser=False) -> dict:
        """Queue an account for login (auto-login / per-row button).

        Returns ``{"state": "running"|"queued", "position": n, "session": ...}``.
        Up to ``concurrency()`` accounts log in at once (each with its own
        headed Chrome window); the rest wait in order.
        """
        if not config.login_enabled():
            raise LoginError(
                "login_disabled",
                "登录助手未开启，请在「设置 → 登录」中启用登录助手。",
            )
        if system_browser and purpose != "login":
            raise LoginError("invalid_purpose", "系统浏览器授权仅用于登录")
        if system_browser:
            secret = {} if self.store.get(email) else None
        else:
            secret = self.store.get_secret(email)
        if secret is None:
            raise LoginError("account_not_found", f"账号池里没有 {email}")
        if purpose not in {"login", "totp_setup"}:
            raise LoginError("invalid_purpose", "不支持的账号操作")
        identity_type, profile_id, workspace_id = self._identity_options(email, identity_type, profile_id, workspace_id)
        requested_driver = "playwright" if purpose == "totp_setup" else self.driver_name
        if not secret.get("password") and purpose == "login":
            requested_driver = "manual"

        key = _login_key(email, identity_type, profile_id, workspace_id)
        with self._queue_cv:
            active_id = self._active.get(key)
            if active_id:
                session = self._sessions.get(active_id)
                if session is not None:
                    return {
                        "state": "running",
                        "position": 0,
                        "email": email,
                        "session": session.to_public(),
                    }
            for index, queued in enumerate(self._queue):
                if queued.lower() == key:
                    return {
                        "state": "queued",
                        "position": index + 1,
                        "email": email,
                        "session": self._sessions[self._pending[key]].to_public(),
                    }
            pending_id = self._pending.get(key)
            if pending_id:
                return {"state": "queued", "position": 1, "email": email,
                        "session": self._sessions[pending_id].to_public()}
            session_id = uuid.uuid4().hex[:12]
            session = LoginSession(
                id=session_id, email=email, codex_home=self.sessions_dir / session_id,
                status="queued", source=source, driver=requested_driver, purpose=purpose,
                identity_type=identity_type, profile_id=profile_id, workspace_id=workspace_id,
                login_method="browser" if system_browser or (identity_type == "team" and purpose == "login") else "device",
                message="等待登录", initial_login=self._initial_login(email, profile_id, workspace_id, identity_type),
            )
            self._sessions[session_id] = session
            session.on_change = self._session_changed
            self._pending[key] = session_id
            self._queue.append(key)
            self._persist()
            self._ensure_worker_locked()
            return {
                "state": "queued",
                "position": len(self._queue),
                "email": email,
                "session": session.to_public(),
            }

    def queue_info(self) -> list[dict]:
        with self._lock:
            return [
                {"email": self._sessions[self._pending[email.lower()]].email, "position": index + 1,
                 "profile_id": self._sessions[self._pending[email.lower()]].profile_id,
                 "identity_type": self._sessions[self._pending[email.lower()]].identity_type,
                 "session_id": self._pending.get(email.lower())}
                for index, email in enumerate(self._queue)
            ]

    def active_map(self) -> dict[str, dict]:
        with self._lock:
            result: dict[str, dict] = {}
            for key, session_id in self._active.items():
                session = self._sessions.get(session_id)
                if session is not None:
                    result[key] = session.to_public()
            return result

    def _ensure_worker_locked(self) -> None:
        """Top the worker pool up to ``concurrency()`` (caller holds the lock)."""
        self._workers = [worker for worker in self._workers if worker.is_alive()]
        limit = self.concurrency()
        while len(self._workers) < limit and self._queue:
            worker = threading.Thread(
                target=self._worker_loop,
                name=f"login-queue-{len(self._workers) + 1}",
                daemon=True,
            )
            self._workers.append(worker)
            worker.start()

    def _worker_loop(self) -> None:
        while True:
            with self._queue_cv:
                while self._queue:
                    pending = self._sessions.get(self._pending.get(self._queue[0].lower()))
                    cold_active = any(
                        not self._sessions[sid].needs_input and self._sessions[sid].initial_login and self._sessions[sid].source in {"import", "account_add"}
                        for sid in self._active.values()
                    )
                    cold_pending = pending and pending.initial_login and pending.source in {"import", "account_add"}
                    busy = sum(not self._sessions[sid].needs_input for sid in self._active.values()) + self._reserved
                    # Waiting windows retain their account/profile ownership,
                    # but do not occupy every automatic-login slot. Bound the
                    # extra windows so a large import cannot flood the desktop.
                    room = len(self._active) + self._reserved < self.concurrency() + 4
                    if room and busy < self.concurrency() and not cold_active and not (cold_pending and busy):
                        break
                    self._queue_cv.wait(0.5)
                if not self._queue:
                    return
                email = self._queue.pop(0)
                queued_session_id = self._pending.get(email.lower())
                self._reserved += 1
                self._queue_cv.notify_all()
            session = None
            try:
                session = self.start(self._sessions[queued_session_id].email, queued_session_id=queued_session_id)
            except Exception as exc:  # noqa: BLE001 - keep the queue alive
                with self._queue_cv:
                    failed = self._sessions.get(queued_session_id)
                    if failed is not None and failed.status != "cancelled":
                        failed.status = "failed"
                        failed.error = getattr(exc, "code", "login_start_failed")
                        failed.message = getattr(exc, "message", str(exc))
                        self._note(failed)
                        failed.done_event.set()
                    if self._pending.get(email.lower()) == queued_session_id:
                        self._pending.pop(email.lower(), None)
                sys.stderr.write(f"[login-queue] login start failed: {type(exc).__name__}\n")
            finally:
                with self._queue_cv:
                    self._reserved = max(0, self._reserved - 1)
                    self._queue_cv.notify_all()
            if session is not None:
                while not session.done_event.wait(0.2):
                    if session.needs_input:
                        break

    def _driver_for(self, session: LoginSession):
        if self.driver_factory is not None:
            return self.driver_factory(session)
        if session.driver == "playwright":
            digest = hashlib.sha256(session.queue_key.encode("utf-8")).hexdigest()[:16]
            return PlaywrightDriver(self.profile_root / digest)
        return ManualDriver()

    def _mark_account_deactivated(self, email: str) -> None:
        mark = getattr(self.store, "mark_deactivated", None)
        if callable(mark):
            try:
                mark(email)
            except Exception:
                pass

    def _run_totp_setup(self, session, secret):
        try:
            if session.cancel_event.is_set():
                raise LoginError("cancelled", "设置已取消")
            if secret.get("totp"):
                message = "该账号已有 TOTP 密钥，未重复绑定"
            else:
                driver = self._driver_for(session)
                message = driver.configure_totp(email=session.email, password=secret.get("password", ""),
                                                totp="", session=session, store=self.store)
            session.status = "success"
            session.phase = "ready"
            session.message = message
            session.error = None
        except Exception as exc:
            session.status = "cancelled" if session.cancel_event.is_set() else "failed"
            session.error = "cancelled" if session.cancel_event.is_set() else getattr(exc, "code", "totp_setup_failed")
            session.message = "已停止本次设置；若已提交绑定码，请到官方设置确认结果。账号资料已保留。" if session.cancel_event.is_set() else getattr(exc, "message", "TOTP 设置未完成，可改用手动设置")
            if session.error == "account_deactivated":
                self._mark_account_deactivated(session.email)
        finally:
            session.needs_input = False
            session.clear_challenge()
            self._note(session)
            with self._queue_cv:
                self._active.pop(session.queue_key, None)
                self._queue_cv.notify_all()
            session.done_event.set()

    def _run(self, session: LoginSession, secret: dict) -> None:
        try:
            if session.cancel_event.is_set():
                raise LoginError("cancelled", "登录已取消")
            driver = self._driver_for(session)
            for attempt in range(1, 3):
                try:
                    driver.complete_login(
                        email=session.email, password=secret.get("password", ""),
                        totp=secret.get("totp", ""), device_url=session.verification_url,
                        device_code=session.device_code or "", session=session,
                    )
                    break
                except Exception as exc:
                    if session.login_method == "browser" and not session.cancel_event.is_set() and getattr(exc, "code", "") not in {
                        "cancelled", "browser_closed", "manual_verification_timeout",
                        "browser_auth_failed", "cli_failed", "account_deactivated",
                    }:
                        # Reuse this authorization request when automation is
                        # unavailable. No second callback server/device flow.
                        session.driver = "manual"
                        driver = ManualDriver()
                        driver.complete_login(email=session.email, password="", totp="",
                            device_url=session.verification_url, device_code="", session=session)
                        break
                    # SMS, password and verification failures are not retried
                    # as a fresh login (which could buy another phone number).
                    if attempt == 2 or getattr(exc, "code", "") not in {"navigation_failed", "sentinel_timeout"}:
                        raise
                    session.attempt_errors.append({"phase": session.phase, "error": exc.code})
                    session.attempt += 1
                    session.message = "网络或页面加载暂时失败，正在重试（1/1）"
                    session.phase = "retrying"
                    self._note(session)
                    if session.cancel_event.wait(2):
                        raise LoginError("cancelled", "登录已取消")
                    driver = self._driver_for(session)
            if getattr(driver, "name", "") == "manual":
                session.waiting_for_input("等待你在默认浏览器完成授权，完成后会自动保存登录凭据")
            else:
                session.status = "waiting_for_cli"
                session.progress("waiting_for_callback", "无需再次提交。")
            self._note(session)
            auth_bytes = wait_for_auth(
                session.process,  # type: ignore[arg-type]
                session.auth_path,
                session.output,  # type: ignore[arg-type]
                timeout=14 * 60,
                cancel_event=session.cancel_event,
            )
            if session.cancel_event.is_set():
                raise LoginError("cancelled", "登录已取消")
            session.needs_input = False
            session.status = "waiting_for_cli"
            session.progress("saving_credentials")
            state = read_auth_state_bytes(auth_bytes)
            if not state.get("logged_in") or state.get("identity_error"):
                raise LoginError("invalid_auth", "CLI 生成的 auth.json 无法解析")
            if not state.get("email") or state["email"].lower() != session.email.lower():
                raise LoginError(
                    "account_mismatch",
                    "授权结果的账号与本次登录不一致，请在浏览器选择正确账号",
                )
            actual_workspace = state.get("workspace_id") or state.get("account_id")
            if session.workspace_id and session.workspace_id != actual_workspace:
                raise LoginError("workspace_mismatch", "授权结果不是目标工作区，原有快照已保留，请重新选择工作区")
            if session.identity_type == "team":
                if not actual_workspace or not is_team_plan(state.get("plan")):
                    raise LoginError("workspace_mismatch", "未取得 Team 工作区授权，请在授权页选择 Team 工作区")
            elif is_team_plan(state.get("plan")):
                raise LoginError("workspace_mismatch", "授权结果为 Team 工作区，请选择 Team 身份后重新登录")
            if session.profile_id:
                expected = self.store.resolve_auth_profile(session.profile_id)
                if expected and expected.get("user_id") and expected["user_id"] != state.get("user_id"):
                    raise LoginError("account_mismatch", "授权结果不是该工作区原有用户，原快照已保留")
            if session.cancel_event.is_set():
                raise LoginError("cancelled", "登录已取消")
            saved_profile = self.store.save_auth_snapshot(
                session.email,
                auth_bytes,
                {
                    "email": state.get("email"),
                    "name": state.get("name"),
                    "plan": state.get("plan"),
                    "account_id": state.get("account_id"),
                    "expires_at": state.get("expires_at"),
                    "user_id": state.get("user_id"),
                    "workspace_name": state.get("workspace_name"),
                },
                require_account=True,
            )
            session.profile_id = saved_profile or state.get("profile_id") or session.profile_id
            session.workspace_id = actual_workspace
            session.status = "success"
            session.phase = "ready"
            session.error = None
            session.message = (
                "登录成功，工作区凭据已加密保存。"
            )
        except LoginError as exc:
            if session.cancel_event.is_set() or session.status == "cancelled":
                session.status = "cancelled"
                session.error = "cancelled"
                session.message = "登录已取消"
            else:
                session.status = "failed"
                session.error = exc.code
                session.message = exc.message
                if exc.code == "account_deactivated":
                    self._mark_account_deactivated(session.email)
                if exc.code in DEVICE_ERRORS:
                    trace_login(session, f"device_exit cause={exc.code}")
        except Exception as exc:
            if session.cancel_event.is_set() or session.status == "cancelled":
                session.status = "cancelled"
                session.error = "cancelled"
                session.message = "登录已取消"
            else:
                session.status = "failed"
                session.error = "unexpected"
                session.message = _redact_login_output(str(exc))
        finally:
            # Never leave a paid 接码 activation open after the session ends.
            session.needs_input = False
            session.clear_challenge()
            if session.sms_activation_id:
                try:
                    sms_client.cancel(session.sms_activation_id)
                except Exception:
                    pass
                session.sms_activation_id = None
                session.sms_number = None
            self._note(session)
            proc = session.process
            if proc is not None:
                if proc.poll() is None:
                    try:
                        proc.terminate()
                    except Exception:
                        pass
                try:
                    proc.wait(timeout=2)
                except Exception:
                    try:
                        proc.kill()
                    except Exception:
                        pass
                if proc.stdout is not None and session.output is not None:
                    session.output.done.wait(0.1)
            # Do not leave a plaintext auth.json in the temp CODEX_HOME.
            try:
                if session.auth_path.exists():
                    session.auth_path.unlink()
            except Exception:
                pass
            self._release_callback(session)
            with self._queue_cv:
                self._active.pop(session.queue_key, None)
                self._queue_cv.notify_all()
            session.done_event.set()

    def get(self, session_id: str) -> LoginSession | None:
        with self._lock:
            return self._sessions.get(session_id)

    def list(self) -> list[dict]:
        with self._lock:
            sessions = list(self._sessions.values())
        sessions.sort(key=lambda s: s.started_at, reverse=True)
        return [s.to_public() for s in sessions]

    def cancel(self, session_id: str) -> bool:
        with self._queue_cv:
            session = self._sessions.get(session_id)
            if session is None or session.status in {"success", "failed", "cancelled"}:
                return False
            key = session.queue_key
            if session.status == "queued":
                self._pending.pop(key, None)
                self._queue = [email for email in self._queue if email.lower() != key]
                session.done_event.set()
                self._queue_cv.notify_all()
        if session is None:
            return False
        session.cancel_event.set()
        session.clear_challenge()
        if session.process is not None and session.process.poll() is None:
            try:
                session.process.terminate()
            except Exception:
                pass
        session.status = "cancelled"
        session.error = "cancelled"
        session.message = "登录已取消"
        session.phase = "cancelled"
        self._note(session)
        return True

    def manual(self, session_id: str) -> bool:
        with self._lock:
            session = self._sessions.get(session_id)
            if session is None or session.status not in ACTIVE_STATUSES:
                return False
            session.manual_event.set()
            session.show_browser_event.set()
            session.message = "已请求手动接管，请在该账号的浏览器窗口中继续"
            self._note(session)
            return True

    def submit_code(self, session_id, challenge_id, email, code):
        with self._lock:
            session = self._sessions.get(session_id)
            if session is None or session.driver != "playwright":
                raise LoginError("verification_changed", "当前任务无法提交验证码，请使用原验证窗口")
            session.submit_code(challenge_id, email, code)
            return session.to_public()
