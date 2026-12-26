# tohong-sns

Hệ thống đăng bài mạng xã hội của Tơ Hồng (đợt đầu: Threads). Spec: T-262 trong sổ cái `tohong-hq`.
Không máy chủ, không cơ sở dữ liệu: hàng chờ là file JSON trong git, GitHub Actions chạy việc đăng.

## Agent thêm bài

```bash
git checkout -b claude/<tên> origin/main      # tên: chữ thường, số, gạch ngang
bin/sns add --platform threads --at "2026-12-31 09:00" --text "Nội dung" --by bien-tap
#   ảnh:       --image anh.jpg --alt "mô tả"   (đặt SNS_MEDIA_BASE_URL=https://phungrk.github.io/tohong-sns/media)
#   bài lặp:   --repeat-every-days 7 [--until 2027-03-31]
bin/sns validate
git add sns-data && git commit -m "Bài mới" && git push origin HEAD
```

`sns-run` chỉ lấy thư mục `sns-data/` của nhánh như dữ liệu, không chạy mã của nhánh.
Sửa bài đã vào hàng chờ: huỷ (Actions → `sns-cancel`) rồi thêm bài mới.

## Duyệt

Slack gửi mỗi bài một dòng `/ok <id> <8 ký tự>`. Chủ hệ thống dán vào issue "Duyệt bài SNS".
Phiên agent không dùng đăng nhập cá nhân của chủ hệ thống để bình luận trên repo này.

## Cấu hình (mức repo)

| Loại | Tên |
| --- | --- |
| Secret | `THREADS_ACCESS_TOKEN`, `SNS_SLACK_WEBHOOK_URL`, `SNS_APPROVAL_SIGNING_KEY`, `SNS_SECRET_WRITER_TOKEN` |
| Variable | `SNS_APPROVAL_PUBLIC_KEYS`, `SNS_APPROVAL_KEY_ID`, `THREADS_USER_ID`, `SNS_MEDIA_BASE_URL`, `SNS_APPROVAL_ISSUE_URL` |

GitHub Pages: "Deploy from a branch", `main`, `/docs`. Mọi job chỉ chạy trên nhánh `main`.

Khi có bài lạ trên Threads: thu hồi token Threads phía Meta trước, rồi tắt các workflow `sns-*` (spec T-262 mục 9.6).

## Kiểm

```bash
python3 -m unittest discover -s tests
```
