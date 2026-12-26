"""Lệnh calendar: trang lịch tĩnh, không JavaScript, không tài nguyên ngoài."""
import html
import os
from datetime import date, timedelta

import sns_core as core
from sns_core import Reject
from sns_queue import parse_options

LABELS = {"pending_approval": "Chờ duyệt", "approved": "Đã duyệt, chờ đăng", "publishing": "Đang đăng",
          "published": "Đã đăng", "failed": "Thất bại", "cancelled": "Đã huỷ", "unconfirmed": "Chưa xác nhận"}
DAY_NAMES = ("Thứ Hai", "Thứ Ba", "Thứ Tư", "Thứ Năm", "Thứ Sáu", "Thứ Bảy", "Chủ nhật")
STYLE = ("body{font-family:system-ui,sans-serif;margin:1rem auto;max-width:48rem;padding:0 1rem}"
         "h2{border-bottom:2px solid #c44;font-size:1.1rem}h3{font-size:.95rem;margin:.8rem 0 .3rem;color:#555}"
         "article{border:1px solid #ddd;border-radius:6px;padding:.5rem .7rem;margin:.4rem 0}"
         "article p{margin:.25rem 0}.text{white-space:pre-wrap;overflow-wrap:anywhere}.meta{font-size:.85rem;color:#555}")


def esc(value):
    return html.escape(str(value), quote=True)


def render_post(post, when):
    status = post["state"]
    if status == "pending":
        status = "approved" if core.is_approved(post) else "pending_approval"
    out = ['<article data-post-id="%s" data-status="%s">' % (esc(post["id"]), status),
           '<p class="meta"><strong>%s</strong> · %s · %s</p>' % (when.strftime("%H:%M"), esc(post["platform"]), LABELS[status]),
           '<p class="text">%s</p>' % esc(post["text"])]
    if status in ("failed", "unconfirmed") and post["error"]:
        out.append('<p class="meta">%s: %s</p>' % (esc(post["error"].get("code")), esc(post["error"].get("message"))))
    if status == "published":
        url = post["remote_url"] or ""
        if url.startswith("https://"):
            out.append('<p class="meta"><a href="%s" rel="noopener">Xem bài</a></p>' % esc(url))
        values = (post["metrics"] or {}).get("values")
        if isinstance(values, dict) and values:
            out.append('<p class="meta">%s</p>' % " · ".join("%s %s" % (esc(k), esc(v)) for k, v in values.items()))
    out.append("</article>")
    return "\n".join(out)


def render():
    current = core.now().astimezone(core.UTC).replace(minute=0, second=0, microsecond=0)
    local = current.astimezone(core.TZ)
    entries = []
    for post_id in core.list_ids("posts"):
        post, reason = core.load_entry("posts", post_id)
        if reason:
            core.log("SKIP_INVALID posts/%s.json" % post_id)
            continue
        entries.append((core.parse_time(post["scheduled_at"]).astimezone(core.TZ), post_id, post))
    entries.sort(key=lambda item: item[:2])
    days = {when.date() for when, _, _ in entries} | {local.date()}
    mondays = sorted({day - timedelta(days=day.weekday()) for day in days})
    out = ['<!doctype html>', '<html lang="vi">', '<head>', '<meta charset="utf-8">',
           '<meta name="viewport" content="width=device-width, initial-scale=1">',
           '<meta name="robots" content="noindex">', '<title>Lịch bài đăng Tơ Hồng</title>',
           '<style>%s</style>' % STYLE, '</head>', '<body>', '<h1>Lịch bài đăng Tơ Hồng</h1>',
           '<p data-generated-at="%s">Cập nhật lần cuối: %s (Asia/Saigon)</p>'
           % (current.strftime("%Y-%m-%dT%H:00:00Z"), local.strftime("%H:%M %d/%m/%Y"))]
    for monday in mondays:
        iso = date.isocalendar(monday)
        out.append('<section data-week="%04d-W%02d">' % (iso[0], iso[1]))
        out.append('<h2>Tuần %d/%d</h2>' % (iso[1], iso[0]))
        for offset in range(7):
            day = monday + timedelta(days=offset)
            out.append('<div data-day="%s">' % day.isoformat())
            out.append('<h3>%s %s</h3>' % (DAY_NAMES[offset], day.strftime("%d/%m")))
            out.extend(render_post(post, when) for when, _, post in entries if when.date() == day)
            out.append('</div>')
        out.append('</section>')
    out += ['</body>', '</html>']
    return core.redact("\n".join(out) + "\n")


def cmd_calendar(args):
    options, _ = parse_options(args, {"--out"})
    if not options.get("--out"):
        raise Reject("bad_args")
    core.write_bytes(os.path.join(options["--out"], "index.html"), render().encode("utf-8"))
    return 0
