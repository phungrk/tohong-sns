"""Mọi request ra ngoài: chỉ tới THREADS_API_BASE và SNS_SLACK_WEBHOOK_URL; không theo chuyển hướng, không proxy."""
import http.client
import json
import os
import re
import urllib.error
import urllib.parse
import urllib.request

from sns_core import log, redact

DEFAULT_BASE = "https://graph.threads.net"
REMOTE_ID_RE = re.compile(r"[A-Za-z0-9_-]{1,128}")


class TokenRejected(Exception):
    """Nền tảng từ chối token (HTTP 401 hoặc error.code 190)."""


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())


class Reply:
    def __init__(self, status, body, message):
        self.status = status  # None khi không có phản hồi HTTP
        self.body = body
        self.message = message

    @property
    def ok(self):
        return self.status is not None and 200 <= self.status < 300

    @property
    def definite_refusal(self):
        """4xx khác 429: nền tảng từ chối rõ ràng, thử lại cũng vô ích."""
        return self.status is not None and 400 <= self.status < 500 and self.status != 429

    def error(self, code):
        out = {"code": code, "message": self.message}
        if self.status is not None:
            out["http_status"] = self.status
        return out


def _timeout():
    try:
        value = float(os.environ.get("SNS_HTTP_TIMEOUT_SECONDS") or 30)
    except ValueError:
        return 30.0
    return value if value > 0 else 30.0


def _send(request):
    try:
        with _OPENER.open(request, timeout=_timeout()) as response:
            return response.status, response.read(1_000_000)
    except urllib.error.HTTPError as err:
        try:
            return err.code, err.read(1_000_000)
        except (OSError, http.client.HTTPException):
            return err.code, b""


def threads(method, path, params):
    """Gọi API Threads. GET đặt tham số ở query, POST ở thân form (đúng cách tài liệu Threads mô tả)."""
    base = (os.environ.get("THREADS_API_BASE") or DEFAULT_BASE).rstrip("/")
    query = urllib.parse.urlencode(dict(params, access_token=os.environ["THREADS_ACCESS_TOKEN"].strip()))
    try:
        if method == "GET":
            request = urllib.request.Request(base + path + "?" + query, method="GET")
        else:
            request = urllib.request.Request(base + path, data=query.encode(), method="POST")
        status, raw = _send(request)
    except (OSError, http.client.HTTPException, ValueError) as err:
        return Reply(None, None, redact("không nhận được phản hồi: " + type(err).__name__))
    try:
        body = json.loads(raw.decode("utf-8"))
    except (ValueError, RecursionError):
        body = None
    body = body if isinstance(body, dict) else None
    error = (body or {}).get("error")
    error = error if isinstance(error, dict) else {}
    if status == 401 or (status >= 400 and error.get("code") == 190):
        raise TokenRejected()
    # che token TRƯỚC khi cắt, để không còn lại một nửa token
    message = redact(str(error.get("message") or "HTTP %d" % status))[:300]
    return Reply(status, body, message)


def remote_id(reply):
    value = (reply.body or {}).get("id")
    return value if reply.ok and isinstance(value, str) and REMOTE_ID_RE.fullmatch(value) else None


def slack(text):
    """True khi Slack trả 2xx. Chưa đặt webhook hay gửi hỏng: False, không làm đổi việc đăng."""
    url = os.environ.get("SNS_SLACK_WEBHOOK_URL", "").strip()
    if not url:
        return False
    data = json.dumps({"text": redact(text)}, ensure_ascii=False).encode("utf-8", "replace")
    try:
        status, _ = _send(urllib.request.Request(url, data=data, headers={"Content-Type": "application/json"}))
    except (OSError, http.client.HTTPException, ValueError) as err:
        log("SLACK_FAILED " + type(err).__name__)
        return False
    if 200 <= status < 300:
        return True
    log("SLACK_FAILED HTTP %d" % status)
    return False
