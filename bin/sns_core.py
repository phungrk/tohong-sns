"""Phần dùng chung: giờ, hàng chờ trên đĩa, định dạng bài, dấu vân tay, bằng chứng duyệt, che bí mật."""
import base64
import hashlib
import json
import os
import re
import urllib.parse
from datetime import datetime, timedelta, timezone

import sns_ed25519 as ed25519

TZ = timezone(timedelta(hours=7))  # Asia/Saigon, không có giờ mùa hè
UTC = timezone.utc
PLATFORMS = ("threads",)
STATES = ("pending", "publishing", "published", "failed", "cancelled", "unconfirmed")
POST_KEYS = ("schema_version", "id", "platform", "text", "media", "scheduled_at", "series_id", "created_by",
             "created_at", "approval", "state", "attempts", "platform_state", "remote_id", "remote_url",
             "published_at", "error", "metrics", "notified")
SERIES_KEYS = ("schema_version", "id", "platform", "text", "media", "first_at", "every_days", "until",
               "created_by", "created_at", "state")
ID_RE = re.compile(r"[a-z0-9][a-z0-9-]{2,63}")
BY_RE = re.compile(r"[a-z0-9-]{1,40}")
KEY_ID_RE = re.compile(r"[a-z][0-9a-z]{1,8}")
MEDIA_RE = re.compile(r"media/([0-9a-f]{64})\.(jpg|png)")
SECRET_VARS = ("THREADS_ACCESS_TOKEN", "SNS_APPROVAL_SIGNING_KEY", "SNS_SLACK_WEBHOOK_URL", "SNS_SECRET_WRITER_TOKEN")
MAX_TEXT = 500
MAX_IMAGE = 8 * 1024 * 1024
POST_DOMAIN = b"tohong-sns-post-v1|"
APPROVAL_DOMAIN = b"tohong-sns-approval-v1|"


class Reject(Exception):
    """Đầu vào hay cấu hình bị từ chối. code in ra sau chữ ERROR; status là mã thoát."""

    def __init__(self, code, status=2):
        super().__init__(code)
        self.code = code
        self.status = status


# ---------- giờ ----------
def now():
    raw = os.environ.get("SNS_NOW")
    if not raw:
        return datetime.now(UTC)
    return parse_time(raw)


def parse_time(raw):
    value = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    if value.tzinfo is None:
        raise ValueError("thời điểm thiếu múi giờ")
    return value


def utc_stamp(value):
    return value.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def local_iso(value):
    return value.astimezone(TZ).strftime("%Y-%m-%dT%H:%M:00+07:00")


# ---------- che bí mật ----------
def redact(text):
    out = str(text)
    for name in SECRET_VARS:
        secret = os.environ.get(name, "").strip()
        if len(secret) >= 8:
            for form in (secret, urllib.parse.quote(secret, safe="")):
                out = out.replace(form, "[REDACTED]")
    return out


def printable(text):
    """Chuỗi an toàn để in ra log công khai: không xuống dòng (tránh giả lệnh của Actions), không bí mật."""
    return "".join(c if c.isprintable() else "?" for c in redact(text))


def log(line):
    print(printable(line), flush=True)


# ---------- hàng chờ ----------
def queue_dir():
    return os.environ.get("SNS_QUEUE_DIR") or "sns-data"


def entry_path(kind, entry_id, root=None):
    return os.path.join(root or queue_dir(), kind, entry_id + ".json")


def list_ids(kind, root=None):
    folder = os.path.join(root or queue_dir(), kind)
    if not os.path.isdir(folder):
        return []
    return sorted(name[:-5] for name in os.listdir(folder) if name.endswith(".json"))


def read_json(path):
    with open(path, encoding="utf-8") as handle:
        return json.load(handle)


def write_bytes(path, data):
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "wb") as handle:
        handle.write(data)
    os.replace(tmp, path)


def write_json(path, value):
    write_bytes(path, (json.dumps(value, ensure_ascii=False, indent=2) + "\n").encode("utf-8"))


def save_post(post):
    write_json(entry_path("posts", post["id"]), post)


def load_entry(kind, entry_id):
    """(nội dung, None) khi file đúng định dạng; (None, lý do) khi hỏng. Luôn đọc lại từ đĩa."""
    try:
        value = read_json(entry_path(kind, entry_id))
    except (OSError, ValueError, RecursionError):
        return None, "không đọc được JSON"
    reason = (post_problem if kind == "posts" else series_problem)(value, entry_id)
    return (None, reason) if reason else (value, None)


# ---------- định dạng ----------
def _is_text(value):
    if not isinstance(value, str):
        return False
    try:
        value.encode("utf-8")
    except UnicodeError:
        return False
    return True


def _is_time(value):
    if not _is_text(value):
        return False
    try:
        parse_time(value)
    except ValueError:
        return False
    return True


def _media_shape(media):
    return isinstance(media, list) and all(
        isinstance(m, dict) and set(m) == {"kind", "file", "sha256", "alt"} and all(_is_text(v) for v in m.values())
        for m in media)


def _common_problem(value, name, keys, time_key):
    if not isinstance(value, dict) or set(value) != set(keys):
        return "sai bộ khoá"
    if value["schema_version"] != 1:
        return "schema_version khác 1"
    if not _is_text(value["id"]) or not ID_RE.fullmatch(value["id"]) or value["id"] != name:
        return "id sai dạng hoặc khác tên file"
    if not _is_text(value["platform"]) or not _is_text(value["text"]):
        return "platform/text không phải chuỗi"
    if not _media_shape(value["media"]):
        return "media sai dạng"
    if not _is_time(value[time_key]):
        return time_key + " không phải thời điểm có múi giờ"
    if not _is_text(value["created_by"]) or not _is_text(value["created_at"]):
        return "created_by/created_at sai"
    return None


def post_problem(post, name):
    reason = _common_problem(post, name, POST_KEYS, "scheduled_at")
    if reason:
        return reason
    if post["state"] not in STATES:
        return "state lạ"
    if type(post["attempts"]) is not int or post["attempts"] < 0:
        return "attempts sai"
    if not isinstance(post["platform_state"], dict):
        return "platform_state sai"
    if not isinstance(post["notified"], list) or not all(_is_text(n) for n in post["notified"]):
        return "notified sai"
    if post["approval"] is not None and not isinstance(post["approval"], (dict, bool, str)):
        return "approval sai"
    if post["error"] is not None and not isinstance(post["error"], dict):
        return "error sai"
    if post["metrics"] is not None and not isinstance(post["metrics"], dict):
        return "metrics sai"
    for key in ("series_id", "remote_id", "remote_url", "published_at"):
        if post[key] is not None and not _is_text(post[key]):
            return key + " sai"
    for key in ("publish_called_at", "published_at"):
        stamp = post["platform_state"].get(key) if key == "publish_called_at" else post[key]
        if stamp is not None and not _is_time(stamp):
            return key + " không phải thời điểm"
    return None


def series_problem(series, name):
    reason = _common_problem(series, name, SERIES_KEYS, "first_at")
    if reason:
        return reason
    if type(series["every_days"]) is not int or not 1 <= series["every_days"] <= 365:
        return "every_days sai"
    if series["until"] is not None and not (_is_text(series["until"]) and re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", series["until"])):
        return "until sai"
    if series["state"] not in ("active", "cancelled"):
        return "state lạ"
    return None


def text_length(text):
    return sum(1 if ord(c) < 0x2000 else len(c.encode("utf-8")) for c in text)


def image_type(data):
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    if data.startswith(b"\xff\xd8\xff"):
        return "jpg"
    return None


def new_post(post_id, platform, text, media, scheduled_at, series_id, created_by):
    return dict(zip(POST_KEYS, (1, post_id, platform, text, media, scheduled_at, series_id, created_by,
                                utc_stamp(now()), None, "pending", 0, {}, None, None, None, None, None, [])))


# ---------- dấu vân tay, chữ ký duyệt ----------
def _enc(value):
    data = value.encode("utf-8")
    return str(len(data)).encode() + b":" + data + b","


def fingerprint(post):
    out = POST_DOMAIN + _enc(post["id"]) + _enc(post["platform"]) + _enc(post["scheduled_at"]) + _enc(post["text"])
    out += _enc(str(len(post["media"])))
    for media in post["media"]:
        out += _enc(media["kind"]) + _enc(media["sha256"]) + _enc(media["alt"])
    return hashlib.sha256(out).hexdigest()


def approval_message(key_id, finger, approved_at):
    return APPROVAL_DOMAIN + _enc(key_id) + _enc(finger) + _enc(approved_at)


def public_keys():
    """{mã khoá: 32 byte}. Mục sai dạng bị bỏ; rỗng nghĩa là không bài nào được coi là đã duyệt."""
    keys = {}
    for item in os.environ.get("SNS_APPROVAL_PUBLIC_KEYS", "").split(","):
        key_id, sep, encoded = item.strip().partition("=")
        if not sep or not KEY_ID_RE.fullmatch(key_id):
            continue
        try:
            raw = base64.b64decode(encoded, validate=True)
        except ValueError:
            continue
        if len(raw) == 32:
            keys[key_id] = raw
    return keys


def is_approved(post):
    approval = post.get("approval")
    if not isinstance(approval, dict) or set(approval) != {"key_id", "fingerprint", "approved_at", "source", "sig"}:
        return False
    try:
        pub = public_keys().get(approval["key_id"])
        if pub is None or approval["fingerprint"] != fingerprint(post):
            return False
        sig = base64.urlsafe_b64decode(approval["sig"] + "=" * (-len(approval["sig"]) % 4))
        return ed25519.verify(pub, approval_message(approval["key_id"], approval["fingerprint"], approval["approved_at"]), sig)
    except (ValueError, TypeError, AttributeError, KeyError):
        return False
