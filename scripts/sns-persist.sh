#!/usr/bin/env bash
# Lưu thư mục dữ liệu lên nhánh đích của origin mà không ghi đè commit của bên khác.
# Dùng: bash scripts/sns-persist.sh [--redo '<lệnh chạy lại khi xung đột>']
set -u

redo=""
if [ "${1:-}" = "--redo" ]; then
  redo="${2:?thiếu lệnh sau --redo}"
fi
dir="${SNS_QUEUE_DIR:-docs}"
dir="${dir#./}"
dir="${dir%/}"
br="${SNS_PERSIST_BRANCH:-main}"
case "$dir" in
  "" | . | .. | /* | *..*) echo "PERSIST_REFUSED ?"; exit 1 ;;
esac

G() {
  git -c user.name=sns-bot -c user.email=sns-bot@users.noreply.github.com \
    -c commit.gpgsign=false -c core.quotePath=false "$@"
}

# 0: vừa tạo commit; 1: không có gì mới; lỗi git thì dừng hẳn
commit_data() {
  if [ -e "$dir" ] || [ -n "$(G ls-files -- "$dir")" ]; then
    G add -A -- "$dir" || { echo "PERSIST_FAILED add"; exit 1; }
  fi
  G diff --cached --quiet -- "$dir" && return 1
  G commit -q -m "sns: cập nhật dữ liệu" -- "$dir" || { echo "PERSIST_FAILED commit"; exit 1; }
}

# Không còn commit nào chờ đẩy
nothing_ahead() {
  [ "$(G rev-list --count "origin/$br..HEAD" 2>/dev/null)" = 0 ]
}

# Từ chối mọi commit chạm file ngoài thư mục dữ liệu, kể cả commit đã được hoàn tác sau đó
guard() {
  local net each f
  G fetch -q origin "+refs/heads/$br:refs/remotes/origin/$br" || { echo "PERSIST_REFUSED ?"; exit 1; }
  net="$(G diff --no-renames --name-only "origin/$br...HEAD")" || { echo "PERSIST_REFUSED ?"; exit 1; }
  each="$(G log -m --no-renames --name-only --format= "origin/$br..HEAD")" || { echo "PERSIST_REFUSED ?"; exit 1; }
  while IFS= read -r f; do
    case "$f" in
      "" | "$dir"/*) ;;
      *) echo "PERSIST_REFUSED $f"; exit 1 ;;
    esac
  done <<<"$net
$each"
}

# một commit còn chờ từ lần đẩy hỏng trước vẫn phải được đẩy, không được báo NOOP
if ! commit_data && nothing_ahead; then
  echo "PERSIST_NOOP"
  exit 0
fi

for _ in 1 2 3 4 5; do
  guard
  if G push -q origin "HEAD:$br"; then
    echo "PERSIST_OK $(G rev-parse HEAD)"
    exit 0
  fi
  G fetch -q origin "+refs/heads/$br:refs/remotes/origin/$br" || continue
  if ! G rebase -q --autostash "origin/$br"; then
    G rebase --abort
    if [ -z "$redo" ]; then
      echo "PERSIST_CONFLICT"
      exit 1
    fi
    G reset -q --hard "origin/$br" || { echo "PERSIST_FAILED reset"; exit 1; }
    bash -c "$redo" || { echo "PERSIST_REDO_FAILED"; exit 1; }
    if ! commit_data && nothing_ahead; then
      echo "PERSIST_NOOP"
      exit 0
    fi
  fi
done
echo "PERSIST_GIVEUP"
exit 1
