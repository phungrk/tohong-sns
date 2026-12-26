"""Lệnh gọi Threads và Slack: run (một nhịp đăng), metrics, token refresh."""
import hashlib
import os
import subprocess
from datetime import timedelta

import sns_core as core
import sns_net as net
from sns_core import Reject
from sns_queue import parse_options

LATE_AFTER = timedelta(hours=6)
CONFIRM_WINDOW = timedelta(minutes=5)
MAX_ATTEMPTS = 5
METRICS_WINDOW = timedelta(days=14)
METRICS = ("views", "likes", "replies", "reposts", "quotes", "shares")
SERIES_AHEAD = timedelta(days=7)


class Run:
    def __init__(self):
        self.token_rejected = False
        self.unconfigured = False
        self.invalid = False

    def can_call(self):
        if self.token_rejected:
            return False
        if not os.environ.get("THREADS_ACCESS_TOKEN", "").strip() or not net.REMOTE_ID_RE.fullmatch(
                os.environ.get("THREADS_USER_ID", "")):
            if not self.unconfigured:
                core.log("ERROR threads_config_missing")
            self.unconfigured = True
            return False
        return True


def reload(post_id):
    post, _ = core.load_entry("posts", post_id)
    return post


def fail(post, error):
    post["state"] = "failed"
    post["error"] = error
    core.save_post(post)
    core.log("FAILED %s %s" % (post["id"], error["code"]))


def transient(post, reply):
    post["attempts"] += 1
    if post["attempts"] >= MAX_ATTEMPTS:
        fail(post, reply.error("retries_exhausted"))
    else:
        core.save_post(post)


# ---------- chuỗi lặp ----------
def generate_series(run):
    current = core.now()
    for series_id in core.list_ids("series"):
        series, reason = core.load_entry("series", series_id)
        if reason:
            core.log("SKIP_INVALID series/%s.json" % series_id)
            run.invalid = True
            continue
        if series["state"] != "active" or series["platform"] not in core.PLATFORMS:
            continue
        first = core.parse_time(series["first_at"]).astimezone(core.TZ)
        step = timedelta(days=series["every_days"])
        index = max(0, (current - first) // step)
        while first + index * step <= current + SERIES_AHEAD:
            when = first + index * step
            index += 1
            if series["until"] and when.date().isoformat() > series["until"]:
                break
            post_id = "%s-%s" % (series_id, when.strftime("%Y%m%d"))
            if when <= current or not core.ID_RE.fullmatch(post_id) or os.path.lexists(core.entry_path("posts", post_id)):
                continue
            core.save_post(core.new_post(post_id, series["platform"], series["text"], series["media"],
                                         core.local_iso(when), series_id, series["created_by"]))
            core.log("GENERATED " + post_id)


# ---------- một bước của một bài ----------
def media_form(post):
    """Tham số container theo nội dung đã duyệt. None nếu ảnh trên đĩa không đúng ảnh đã duyệt."""
    if not post["media"]:
        return {"media_type": "TEXT", "text": post["text"]}
    media = post["media"][0]
    match = core.MEDIA_RE.fullmatch(media["file"])
    # tên file không nằm trong dấu vân tay nên phải trùng sha256 đã duyệt: Threads tải ảnh theo tên
    if len(post["media"]) != 1 or media["kind"] != "image" or not match or match.group(1) != media["sha256"]:
        return None
    try:
        with open(os.path.join(core.queue_dir(), media["file"]), "rb") as handle:
            data = handle.read()
    except OSError:
        return None
    if hashlib.sha256(data).hexdigest() != media["sha256"]:
        return None
    form = {"media_type": "IMAGE", "text": post["text"],
            "image_url": os.environ.get("SNS_MEDIA_BASE_URL", "").rstrip("/") + "/" + media["file"].split("/", 1)[1]}
    if media["alt"]:
        form["alt_text"] = media["alt"]
    return form


def create_container(run, post):
    form = media_form(post)
    if form is None:
        fail(post, {"code": "media_mismatch", "message": "ảnh trên đĩa thiếu hoặc khác ảnh đã duyệt"})
        return
    if post["media"] and not os.environ.get("SNS_MEDIA_BASE_URL"):
        core.log("ERROR media_base_url_missing")
        run.unconfigured = True
        return
    if not run.can_call():
        return
    reply = net.threads("POST", "/v1.0/%s/threads" % os.environ["THREADS_USER_ID"], form)
    container = net.remote_id(reply)
    if container:
        post["state"] = "publishing"
        post["platform_state"] = {"container_id": container, "container_created_at": core.utc_stamp(core.now())}
        post["error"] = None
        core.save_post(post)
        core.log("CONTAINER " + post["id"])
    elif reply.definite_refusal:
        fail(post, reply.error("rejected_by_platform"))
    else:
        transient(post, reply)


def container_status(post):
    container = post["platform_state"].get("container_id")
    if not isinstance(container, str) or not net.REMOTE_ID_RE.fullmatch(container):
        return None, None
    reply = net.threads("GET", "/v1.0/" + container, {"fields": "status,error_message"})
    status = (reply.body or {}).get("status") if reply.ok else None
    return reply, status


def mark_published(post, media_id):
    post["state"] = "published"
    post["remote_id"] = media_id or post["remote_id"]
    post["published_at"] = core.utc_stamp(core.now())
    post["error"] = None
    core.save_post(post)
    core.log("PUBLISHED " + post["id"])


def container_dead(post, reply, status):
    if status == "ERROR":
        message = core.redact(str(reply.body.get("error_message") or "UNKNOWN"))[:300]
        fail(post, {"code": "container_error", "message": message})
        return True
    if status == "EXPIRED":
        fail(post, {"code": "container_expired", "message": "container hết hạn trước khi đăng"})
        return True
    return False


def settle_called(run, post):
    """Đã có dấu publish_called_at: KHÔNG BAO GIỜ gọi publish nữa, chỉ hỏi trạng thái."""
    if not run.can_call():
        return
    reply, status = container_status(post)
    if status == "PUBLISHED":
        mark_published(post, None)
        return
    if reply is not None and container_dead(post, reply, status):
        return
    called = core.parse_time(post["platform_state"]["publish_called_at"])
    if core.now() - called > CONFIRM_WINDOW:
        post["state"] = "unconfirmed"
        post["error"] = {"code": "publish_unconfirmed", "message": "đã gọi publish nhưng không xác nhận được trạng thái"}
        core.save_post(post)
        core.log("UNCONFIRMED " + post["id"])


def persist():
    """Chạy SNS_PERSIST_CMD. Lệnh lưu chỉ cần git, nên không trao bí mật cho nó."""
    command = os.environ.get("SNS_PERSIST_CMD")
    if not command:
        return True
    env = {k: v for k, v in os.environ.items() if k not in core.SECRET_VARS}
    try:
        return subprocess.run(command, shell=True, env=env, timeout=300).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def advance_container(run, post):
    """Bài publishing chưa có dấu: hỏi trạng thái; FINISHED thì ghi dấu, lưu bền, rồi mới publish."""
    if not run.can_call():
        return
    reply, status = container_status(post)
    if status == "PUBLISHED":
        mark_published(post, None)
        return
    if reply is None:
        fail(post, {"code": "container_error", "message": "thiếu mã container"})
        return
    if container_dead(post, reply, status):
        return
    if status != "FINISHED":
        if reply.definite_refusal:
            fail(post, reply.error("rejected_by_platform"))
            return
        if status == "IN_PROGRESS":
            reply.message = "container vẫn IN_PROGRESS"
        transient(post, reply)
        return
    if not core.is_approved(post):
        core.log("NOT_APPROVED " + post["id"])
        return
    container = post["platform_state"]["container_id"]
    called = core.utc_stamp(core.now())
    post["platform_state"]["publish_called_at"] = called
    core.save_post(post)
    saved = persist()
    # lần lưu (rebase) có thể kéo về lệnh huỷ hay duyệt mới: từ đây chỉ tin file trên đĩa
    post = reload(post["id"])
    if post is None:
        return
    state = post["platform_state"]
    if not saved:
        if state.get("publish_called_at") == called:
            del state["publish_called_at"]
            core.save_post(post)
        core.log("PERSIST_FAILED " + post["id"])
        return
    if (post["state"] != "publishing" or state.get("publish_called_at") != called
            or state.get("container_id") != container or not core.is_approved(post)):
        core.log("CHANGED " + post["id"])
        return
    reply = net.threads("POST", "/v1.0/%s/threads_publish" % os.environ["THREADS_USER_ID"], {"creation_id": container})
    media_id = net.remote_id(reply)
    if media_id:
        mark_published(post, media_id)
        try:
            link = net.threads("GET", "/v1.0/" + media_id, {"fields": "id,permalink"})
            url = (link.body or {}).get("permalink") if link.ok else None
            if isinstance(url, str) and url.startswith("https://"):
                post["remote_url"] = url
                core.save_post(post)
        except net.TokenRejected:
            pass  # bài đã lên; lượt sau sẽ thấy token hỏng
    elif reply.definite_refusal:
        fail(post, reply.error("rejected_by_platform"))
    # mọi kết quả khác: không rõ bài có lên không, giữ dấu, lượt sau chỉ hỏi trạng thái


def step(run, post_id):
    post, reason = core.load_entry("posts", post_id)
    if reason:
        core.log("SKIP_INVALID posts/%s.json" % post_id)
        run.invalid = True
        return
    if post["platform"] not in core.PLATFORMS or post["state"] not in ("pending", "publishing"):
        return
    called = post["platform_state"].get("publish_called_at")
    scheduled = core.parse_time(post["scheduled_at"])
    if not called and core.now() > scheduled + LATE_AFTER:
        if post["state"] == "publishing" or core.is_approved(post):
            fail(post, {"code": "too_late", "message": "quá giờ đăng hơn 6 giờ"})
        else:
            fail(post, {"code": "not_approved_in_time", "message": "quá giờ đăng hơn 6 giờ mà chưa được duyệt"})
        return
    try:
        if post["state"] == "publishing":
            if called:
                settle_called(run, post)
            else:
                advance_container(run, post)
        elif not called and scheduled <= core.now() and core.is_approved(post):
            create_container(run, post)
    except net.TokenRejected:
        run.token_rejected = True
        core.log("ERROR token_rejected")


# ---------- Slack ----------
def message_for(post):
    """(khoá trong notified, nội dung) hoặc None."""
    post_id = post["id"]
    if post["state"] == "pending" and not core.is_approved(post):
        finger = core.fingerprint(post)[:8]
        when = core.parse_time(post["scheduled_at"]).astimezone(core.TZ).strftime("%Y-%m-%d %H:%M")
        lines = ["[SNS] Chờ duyệt: " + post_id,
                 "Nền tảng: %s · Giờ đăng: %s (Asia/Saigon)" % (post["platform"], when), "", post["text"], ""]
        base = os.environ.get("SNS_MEDIA_BASE_URL", "").rstrip("/")
        for media in post["media"]:
            lines.append("Ảnh: " + base + "/" + media["file"].split("/")[-1])
        if os.environ.get("SNS_APPROVAL_ISSUE_URL"):
            lines.append("Dán dòng dưới đây vào: " + os.environ["SNS_APPROVAL_ISSUE_URL"])
        lines.append("/ok %s %s" % (post_id, finger))
        return "pending_approval:" + finger, "\n".join(lines)
    if post["state"] == "published":
        url = post["remote_url"] or ""
        return "published", "[SNS] Đã đăng: %s%s" % (post_id, "\n" + url if url else "")
    if post["state"] == "failed":
        error = post["error"] or {}
        return "failed", "[SNS] Thất bại: %s\n%s: %s" % (post_id, error.get("code"), error.get("message"))
    if post["state"] == "unconfirmed":
        state = post["platform_state"]
        return "unconfirmed", (
            "[SNS] Cần kiểm tay: %s\nGọi publish lúc %s, container %s.\nKiểm trên Threads xem bài đã lên chưa: "
            "chưa lên thì thêm bài mới và duyệt lại; lên rồi thì không cần làm gì."
            % (post_id, state.get("publish_called_at"), state.get("container_id")))
    return None


def notify():
    for post_id in core.list_ids("posts"):
        post = reload(post_id)
        if post is None or post["platform"] not in core.PLATFORMS:
            continue
        message = message_for(post)
        if message and message[0] not in post["notified"] and net.slack(message[1]):
            post["notified"].append(message[0])
            core.save_post(post)


def token_alert():
    path = os.path.join(core.queue_dir(), "state", "alerts.json")
    try:
        alerts = core.read_json(path)
        last = core.parse_time(alerts["token"])
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        alerts, last = {}, None
    if last is not None and core.now() - last < timedelta(hours=24):
        return
    if net.slack("[SNS] Thất bại: nền tảng từ chối token Threads\nKhông bài nào được đăng cho tới khi "
                 "THREADS_ACCESS_TOKEN được thay."):
        alerts["token"] = core.utc_stamp(core.now())
        core.write_json(path, alerts)


def cmd_run(args):
    parse_options(args, set())
    run = Run()
    generate_series(run)
    for post_id in core.list_ids("posts"):
        step(run, post_id)
    notify()
    if run.token_rejected:
        token_alert()
    if run.token_rejected or run.unconfigured:
        return 3
    return 1 if run.invalid else 0


# ---------- số liệu ----------
def _values(body):
    data = (body or {}).get("data")
    if not isinstance(data, list):
        return None
    values = {}
    for item in data:
        if not isinstance(item, dict) or item.get("name") not in METRICS:
            continue
        value = None
        series = item.get("values")
        if isinstance(series, list) and series and isinstance(series[0], dict):
            value = series[0].get("value")
        if value is None and isinstance(item.get("total_value"), dict):
            value = item["total_value"].get("value")
        if type(value) is int:
            values[item["name"]] = value
    return values


def cmd_metrics(args):
    parse_options(args, set())
    run = Run()
    for post_id in core.list_ids("posts"):
        post = reload(post_id)
        if (post is None or post["platform"] not in core.PLATFORMS or post["state"] != "published"
                or not post["remote_id"] or not post["published_at"]
                or not net.REMOTE_ID_RE.fullmatch(post["remote_id"])):
            continue
        if core.now() - core.parse_time(post["published_at"]) > METRICS_WINDOW:
            continue
        if not run.can_call():
            break
        try:
            reply = net.threads("GET", "/v1.0/%s/insights" % post["remote_id"], {"metric": ",".join(METRICS)})
        except net.TokenRejected:
            run.token_rejected = True
            core.log("ERROR token_rejected")
            break
        values = _values(reply.body) if reply.ok else None
        if values is None:
            core.log("METRICS_FAILED " + post_id)
            continue
        post["metrics"] = {"fetched_at": core.utc_stamp(core.now()), "values": values}
        core.save_post(post)
    return 3 if run.token_rejected or run.unconfigured else 0


# ---------- token ----------
def cmd_token(args):
    if not args or args[0] != "refresh":
        raise Reject("bad_args")
    options, _ = parse_options(args[1:], {"--out"})
    out = options.get("--out")
    if not out:
        raise Reject("bad_args")
    path = os.path.join(core.queue_dir(), "state", "tokens.json")
    try:
        ledger = core.read_json(path)
        expires = core.parse_time(ledger["threads"]["expires_at"])
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        ledger, expires = {}, None
    if expires is not None and expires - core.now() > timedelta(days=30):
        print("TOKEN_FRESH")
        return 0
    if not os.environ.get("THREADS_ACCESS_TOKEN", "").strip():
        raise Reject("threads_config_missing", 3)
    try:
        reply = net.threads("GET", "/refresh_access_token", {"grant_type": "th_refresh_token"})
    except net.TokenRejected:
        reply = net.Reply(None, None, "nền tảng từ chối token")
    token = (reply.body or {}).get("access_token") if reply.ok else None
    lifetime = (reply.body or {}).get("expires_in") if reply.ok else None
    if not (isinstance(token, str) and token.isascii() and token.isprintable() and token.strip() == token and token
            and type(lifetime) is int and 0 < lifetime <= 366 * 86400):
        reason = reply.message if not reply.ok else "phản hồi thiếu token hoặc hạn"
        core.log("TOKEN_REFRESH_FAILED " + reason)
        net.slack("[SNS] Thất bại: làm mới token Threads\n" + reason)
        return 1
    descriptor = os.open(out, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(descriptor, "w", encoding="ascii") as handle:
        os.fchmod(handle.fileno(), 0o600)
        handle.write(token)
    expires = core.utc_stamp(core.now() + timedelta(seconds=lifetime))
    ledger["threads"] = {"expires_at": expires, "refreshed_at": core.utc_stamp(core.now())}
    core.write_json(path, ledger)
    print("TOKEN_REFRESHED expires_at=" + expires)
    return 0
