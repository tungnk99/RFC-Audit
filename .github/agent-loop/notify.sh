#!/usr/bin/env bash
# Gửi một tin ngắn qua Telegram. Dùng: notify.sh "Đã xong: ... | Tiếp theo: ..."
# Cần biến môi trường TELEGRAM_BOT_TOKEN và TELEGRAM_CHAT_ID (lưu dạng secret của môi trường cloud, KHÔNG commit).
# Thiếu biến thì bỏ qua êm (exit 0) để không làm hỏng lượt chạy.
set -u
[ -n "${TELEGRAM_BOT_TOKEN:-}" ] && [ -n "${TELEGRAM_CHAT_ID:-}" ] || { echo "notify: chưa cấu hình Telegram, bỏ qua"; exit 0; }
msg="${1:-}"
[ -n "$msg" ] || exit 0
curl -sS --max-time 20 -o /dev/null -w "notify: HTTP %{http_code}\n" \
  "https://api.telegram.org/bot${TELEGRAM_BOT_TOKEN}/sendMessage" \
  --data-urlencode "chat_id=${TELEGRAM_CHAT_ID}" \
  --data-urlencode "text=${msg:0:3500}" || echo "notify: gửi lỗi, bỏ qua"
exit 0
