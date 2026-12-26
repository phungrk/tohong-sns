"""Lệnh không gọi mạng trên hàng chờ: add, intake, validate, cancel, approve."""
import base64
import json
import os
import re
import secrets
import stat
import unicodedata
from datetime import date, datetime

import sns_core as core
import sns_ed25519 as ed25519
from sns_core import Reject

PKCS8_ED25519_PREFIX = bytes.fromhex("302e020100300506032b657004220420")
APPROVE_LINE = re.compile(r"/ok[ \t]+([^ \t]+)[ \t]+([0-9a-f]{8})[ \t]*")
OWNER = "phungrk"


def parse_options(args, flags, positional=0):
    options, rest = {}, []
    index = 0
    while index < len(args):
        item = args[index]
        if item in flags:
            if index + 1 >= len(args):
                raise Reject("bad_args")
            if item in options:
                raise Reject("too_many_images" if item == "--image" else "bad_args")
            options[item] = args[index + 1]
            index += 2
        elif item.startswith("--") or len(rest) >= positional:
            raise Reject("bad_args")
        else:
            rest.append(item)
            index += 1
    if len(rest) != positional:
        raise Reject("bad_args")
    return options, rest


def _post_text(options):
    if ("--text" in options) == ("--text-file" in options):
        raise Reject("text_missing")
    try:
        if "--text" in options:
            text = options["--text"]
        else:
            with open(options["--text-file"], encoding="utf-8", newline="") as handle:
                text = handle.read()
        text = unicodedata.normalize("NFC", text)
        text.encode("utf-8")
    except (OSError, UnicodeError):
        raise Reject("text_missing")
    if not text.strip():
        raise Reject("text_missing")
    if core.text_length(text) > core.MAX_TEXT:
        raise Reject("text_too_long")
    return text


def _image(options):
    """(đường dẫn trong hàng chờ, byte, mục media) hoặc None."""
    if "--image" not in options:
        if "--alt" in options:
            raise Reject("alt_without_image")
        return None
    path = options["--image"]
    if not os.path.isfile(path):
        raise Reject("image_not_found")
    with open(path, "rb") as handle:
        data = handle.read(core.MAX_IMAGE + 1)
    extension = core.image_type(data)
    if not extension:
        raise Reject("image_bad_format")
    if len(data) > core.MAX_IMAGE:
        raise Reject("image_too_large")
    alt = unicodedata.normalize("NFC", options.get("--alt", ""))
    if len(alt) > 1000:
        raise Reject("alt_too_long")
    try:
        alt.encode("utf-8")
    except UnicodeError:
        raise Reject("bad_args")
    if not os.environ.get("SNS_MEDIA_BASE_URL"):
        raise Reject("media_base_url_missing")
    digest = core.hashlib.sha256(data).hexdigest()
    name = "media/%s.%s" % (digest, extension)
    return name, data, {"kind": "image", "file": name, "sha256": digest, "alt": alt}


def _repeat(options, first):
    every, until = options.get("--repeat-every-days"), options.get("--until")
    if every is None:
        if until is not None:
            raise Reject("bad_repeat")
        return None, None
    if not re.fullmatch(r"[0-9]{1,3}", every) or not 1 <= int(every) <= 365:
        raise Reject("bad_repeat")
    if until is not None:
        if not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", until):
            raise Reject("bad_repeat")
        try:
            if date.fromisoformat(until) < first.date():
                raise Reject("bad_repeat")
        except ValueError:
            raise Reject("bad_repeat")
    return int(every), until


def cmd_add(args):
    options, _ = parse_options(args, {"--platform", "--at", "--text", "--text-file", "--by", "--image", "--alt",
                                      "--repeat-every-days", "--until"})
    platform = options.get("--platform")
    if platform not in core.PLATFORMS:
        raise Reject("unsupported_platform")
    at = options.get("--at", "")
    if not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2} [0-9]{2}:[0-9]{2}", at):
        raise Reject("bad_time")
    try:
        first = datetime.strptime(at, "%Y-%m-%d %H:%M").replace(tzinfo=core.TZ)
    except ValueError:
        raise Reject("bad_time")
    if first <= core.now():
        raise Reject("at_in_past")
    text = _post_text(options)
    author = options.get("--by", "")
    if not core.BY_RE.fullmatch(author):
        raise Reject("bad_by")
    image = _image(options)
    every, until = _repeat(options, first)

    media = []
    if image:
        core.write_bytes(os.path.join(core.queue_dir(), image[0]), image[1])
        media = [image[2]]
    scheduled = core.local_iso(first)
    stamp = first.strftime("%Y%m%d-%H%M")
    series_id = None
    while True:
        suffix = secrets.token_hex(3)
        if every is None:
            post_id = "p-%s-%s" % (stamp, suffix)
        else:
            series_id = "s-%s-%s" % (stamp, suffix)
            post_id = "%s-%s" % (series_id, first.strftime("%Y%m%d"))
        if not os.path.lexists(core.entry_path("posts", post_id)) and not (
                series_id and os.path.lexists(core.entry_path("series", series_id))):
            break
    post = core.new_post(post_id, platform, text, media, scheduled, series_id, author)
    if series_id:
        series = dict(zip(core.SERIES_KEYS, (1, series_id, platform, text, media, scheduled, every, until, author,
                                             post["created_at"], "active")))
        core.write_json(core.entry_path("series", series_id), series)
    core.save_post(post)
    print(json.dumps({"id": post_id, "fingerprint": core.fingerprint(post), "series_id": series_id,
                      "scheduled_at": scheduled}, ensure_ascii=False))
    return 0


# ---------- intake ----------
def _regular_file(path):
    try:
        return stat.S_ISREG(os.lstat(path).st_mode)
    except OSError:
        return False


def _fresh_problem(source, kind, name):
    """(lý do từ chối, None) hoặc (None, [(đường dẫn tương đối, byte)]). Đọc mỗi file đúng một lần."""
    path = core.entry_path(kind, name, source)
    if not _regular_file(path) or os.path.getsize(path) > 1_000_000:
        return "không phải file thường cỡ hợp lệ", None
    try:
        with open(path, "rb") as handle:
            raw = handle.read()
        value = json.loads(raw.decode("utf-8"))
    except (OSError, ValueError, RecursionError):
        return "không đọc được JSON", None
    reason = (core.post_problem if kind == "posts" else core.series_problem)(value, name)
    if reason:
        return reason, None
    if value["platform"] not in core.PLATFORMS:
        return "nền tảng chưa hỗ trợ", None
    if not value["text"].strip() or core.text_length(value["text"]) > core.MAX_TEXT:
        return "độ dài bài không hợp lệ", None
    if len(value["media"]) > 1:
        return "nhiều hơn một ảnh", None
    if kind == "posts":
        untouched = (value["state"] == "pending" and value["approval"] is None and value["attempts"] == 0
                     and value["platform_state"] == {} and value["notified"] == []
                     and all(value[k] is None for k in ("remote_id", "remote_url", "published_at", "error", "metrics")))
        if not untouched:
            return "bài không mới tinh", None
        if core.parse_time(value["scheduled_at"]) <= core.now():
            return "giờ đăng đã qua", None
    elif value["state"] != "active":
        return "chuỗi không ở trạng thái active", None
    files = []
    for media in value["media"]:
        match = core.MEDIA_RE.fullmatch(media["file"])
        if media["kind"] != "image" or not match or match.group(1) != media["sha256"] or len(media["alt"]) > 1000:
            return "ảnh sai tên hoặc sai dạng", None
        folder, image = os.path.join(source, "media"), os.path.join(source, media["file"])
        if os.path.islink(folder) or not _regular_file(image) or os.path.getsize(image) > core.MAX_IMAGE:
            return "thiếu ảnh hoặc ảnh quá lớn", None
        with open(image, "rb") as handle:
            data = handle.read()
        if core.hashlib.sha256(data).hexdigest() != media["sha256"] or core.image_type(data) != match.group(2):
            return "ảnh không đúng sha256 hoặc định dạng", None
        files.append((media["file"], data))
    files.append(("%s/%s.json" % (kind, name), raw))
    return None, files


def cmd_intake(args):
    options, _ = parse_options(args, {"--from"})
    source = options.get("--from", "").rstrip("/")
    if not source or os.path.islink(source) or not os.path.isdir(source):
        raise Reject("bad_source")
    rejected = False
    # chuỗi trước bài, để bài đầu của chuỗi không vào một mình khi chuỗi bị từ chối
    for kind in ("series", "posts"):
        if os.path.islink(os.path.join(source, kind)):
            core.log("REJECTED %s liên kết tượng trưng" % kind)
            rejected = True
            continue
        for name in core.list_ids(kind, source):
            relative = "%s/%s.json" % (kind, name)
            if os.path.lexists(core.entry_path(kind, name)):
                core.log("SKIP_EXISTING " + relative)
                continue
            try:
                reason, files = _fresh_problem(source, kind, name)
            except OSError:
                reason, files = "không đọc được", None
            if reason:
                core.log("REJECTED %s %s" % (relative, reason))
                rejected = True
                continue
            for target, data in files:
                destination = os.path.join(core.queue_dir(), target)
                if not os.path.lexists(destination):
                    core.write_bytes(destination, data)
            core.log("ADDED " + relative)
    return 1 if rejected else 0


def cmd_validate(args):
    parse_options(args, set())
    bad = False
    for name in core.list_ids("posts"):
        _, reason = core.load_entry("posts", name)
        if reason:
            core.log("INVALID posts/%s.json %s" % (name, reason))
            bad = True
    return 1 if bad else 0


# ---------- cancel ----------
def cmd_cancel(args):
    options, rest = parse_options(args, {"--by"}, positional=1)
    if not core.BY_RE.fullmatch(options.get("--by", "")):
        raise Reject("bad_by")
    target = rest[0]
    if not core.ID_RE.fullmatch(target):
        raise Reject("unknown_id")
    if os.path.isfile(core.entry_path("series", target)):
        series, reason = core.load_entry("series", target)
        if reason:
            raise Reject("invalid_file")
        series["state"] = "cancelled"
        core.write_json(core.entry_path("series", target), series)
        for name in core.list_ids("posts"):
            post, _ = core.load_entry("posts", name)
            if post and post["series_id"] == target and post["state"] == "pending":
                post["state"] = "cancelled"
                core.save_post(post)
                core.log("CANCELLED " + name)
        core.log("CANCELLED " + target)
        return 0
    if not os.path.isfile(core.entry_path("posts", target)):
        raise Reject("unknown_id")
    post, reason = core.load_entry("posts", target)
    if reason:
        raise Reject("invalid_file")
    if post["state"] != "pending":
        raise Reject("not_cancellable")
    post["state"] = "cancelled"
    core.save_post(post)
    core.log("CANCELLED " + target)
    return 0


# ---------- approve ----------
def _owner_comment(event):
    try:
        comment = event["comment"]
        return (event["action"] == "created"
                and comment["user"]["login"] == OWNER
                and event["sender"]["login"] == OWNER
                and comment["user"]["type"] == "User"
                and "pull_request" not in event["issue"]
                and "performed_via_github_app" in comment
                and comment["performed_via_github_app"] is None
                and isinstance(comment["body"], str))
    except (KeyError, TypeError):
        return False


def _signing_key():
    """(mã khoá, seed). Khoá phải khớp khoá công khai đã đăng ký, nếu không chữ ký sẽ vô dụng."""
    key_id = os.environ.get("SNS_APPROVAL_KEY_ID", "").strip()
    try:
        der = base64.b64decode(os.environ.get("SNS_APPROVAL_SIGNING_KEY", "").strip(), validate=True)
    except ValueError:
        return None
    if len(der) != 48 or not der.startswith(PKCS8_ED25519_PREFIX):
        return None
    seed = der[16:]
    if core.public_keys().get(key_id) != ed25519.public_key(seed):
        return None
    return key_id, seed


def _verdict(post_id, finger8):
    """(verdict, reason, bài) cho một dòng /ok, đọc từ đĩa."""
    if not core.ID_RE.fullmatch(post_id) or not os.path.isfile(core.entry_path("posts", post_id)):
        return "rejected", "unknown_post", None
    post, reason = core.load_entry("posts", post_id)
    if reason:
        return "rejected", "invalid_file", None
    if post["state"] != "pending":
        return "rejected", "not_pending", None
    if core.fingerprint(post)[:8] != finger8:
        return "rejected", "fingerprint_mismatch", None
    if core.is_approved(post):
        return "duplicate", "", None
    return "approved", "", post


def _replies(results):
    saved = []
    for item in results:
        if item["verdict"] == "approved":
            saved.append("%s: đã duyệt" % item["id"])
        elif item["verdict"] == "duplicate":
            saved.append("%s: đã duyệt từ trước" % item["id"])
        else:
            saved.append("%s: bị từ chối (%s)" % (item["id"], item["reason"]))
    pending = [item["id"] for item in results if item["verdict"] == "approved"]
    target = (" cho " + ", ".join(pending)) if pending else ""
    return "\n".join(saved), "Chưa ghi được lượt duyệt%s. Anh hãy dán lại dòng /ok." % target


def _safe_id(value):
    return value if core.ID_RE.fullmatch(value) else "(mã bài không hợp lệ)"


def cmd_approve(args):
    options, _ = parse_options(args, {"--event"})
    try:
        event = core.read_json(options["--event"])
    except (KeyError, OSError, ValueError, RecursionError):
        raise Reject("bad_event")
    commands = []
    if isinstance(event, dict) and _owner_comment(event):
        for line in event["comment"]["body"].split("\n"):
            match = APPROVE_LINE.fullmatch(line.rstrip("\r"))
            if match:
                commands.append(match.groups())
    if not commands:
        print(json.dumps({"verdict": "ignored", "reason": "không phải lệnh duyệt của chủ hệ thống", "results": [],
                          "reply_if_saved": "", "reply_if_not_saved": ""}, ensure_ascii=False))
        return 0
    key = None
    if any(_verdict(post_id, finger)[0] == "approved" for post_id, finger in commands):
        key = _signing_key()
        if key is None:
            print(json.dumps({"verdict": "error", "reason": "signing_key", "results": [], "reply_if_saved": "",
                              "reply_if_not_saved": "Chưa ghi được lượt duyệt: khoá ký thiếu hoặc không khớp khoá công khai. "
                                                    "Sửa cấu hình rồi dán lại dòng /ok."}, ensure_ascii=False))
            raise Reject("signing_key", 3)
    results = []
    for post_id, finger in commands:
        verdict, reason, post = _verdict(post_id, finger)
        if verdict == "approved":
            approved_at = core.utc_stamp(core.now())
            full = core.fingerprint(post)
            signature = ed25519.sign(key[1], core.approval_message(key[0], full, approved_at))
            post["approval"] = {"key_id": key[0], "fingerprint": full, "approved_at": approved_at,
                                "source": str(event["comment"].get("html_url") or ""),
                                "sig": base64.urlsafe_b64encode(signature).rstrip(b"=").decode()}
            core.save_post(post)
        results.append({"id": _safe_id(post_id), "verdict": verdict, "reason": reason})
    saved, not_saved = _replies(results)
    print(json.dumps({"verdict": "processed", "reason": "", "results": results, "reply_if_saved": saved,
                      "reply_if_not_saved": not_saved}, ensure_ascii=False))
    return 0
