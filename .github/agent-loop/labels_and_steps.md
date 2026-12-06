# Nhãn (label) cần tạo
| Nhãn | Ý nghĩa | Ai gắn |
|---|---|---|
| `agent-todo` | planner đề xuất, chờ duyệt | planner |
| `approved` | bạn đồng ý cho worker làm | CHỈ bạn |
| `agent-wip` | worker đang làm (tránh nhận trùng) | worker |
| `agent-blocked` | lỗi lặp 2 lần, cần người xem | worker |
| `gen-1`, `gen-2`, `gen-3` | thế hệ/độ sâu chuỗi | planner |

Lệnh tạo (chưa chạy, chờ bạn đồng ý):
```bash
for l in agent-todo approved agent-wip agent-blocked gen-1 gen-2 gen-3; do gh label create "$l" -R tungnk99/RFC-Audit; done
```

# Việc chỉ bạn bấm được
1. claude.ai/connect-github: kết nối GitHub (quyền clone/push). Cài Claude GitHub App cho repo `tungnk99/RFC-Audit` (github.com/apps/claude) nếu muốn trigger theo sự kiện PR merge.
2. Branch protection (repo Settings → Branches): bảo vệ `dev` (và `main`): bắt buộc PR, bắt buộc check `check` (workflow `ci`) xanh, cấm force-push. Tạo quy tắc cho cả `dev` vì PR của agent nhắm vào `dev`. Token hiện tại của mình không có quyền xem/đặt protection nên phải bạn làm.
3. Cloud environment: tạo môi trường riêng; Network = Limited, chỉ cho `pypi.org`, `files.pythonhosted.org`, `github.com`; Setup script: `cd backend && uv python install 3.12 && uv sync --locked`. KHÔNG đưa API key LLM vào môi trường này (worker/planner không cần).
4. Plan Team/Enterprise: Owner bật Scheduled tasks trong Organization settings (nếu là tài khoản cá nhân thì bỏ qua).
5. Routines (claude.ai/code/routines): worker (24/7: mỗi 3 giờ, phút lẻ như 07 phút, tức 00:07, 03:07, 06:07...) và planner (mỗi giờ + tuỳ chọn GitHub event `pull_request` is merged); dán prompt từ `worker_prompt.md`, `planner_prompt.md`. Mình có thể tạo giúp bằng công cụ trigger sau khi bạn đồng ý.
6. Chạy thử: tạo issue nhỏ rủi ro thấp, gắn `approved`, bấm Run now cho worker, đọc transcript, rồi Run now cho planner. Đề xuất issue đầu tiên: sửa `test_naming` đỏ trên `dev`.
7. Cả hai chạy 24/7: worker mỗi 3 giờ (tối đa 8 lần/ngày, mỗi lần 1 issue), planner mỗi giờ + khi PR merge. Chốt chặn chi phí: ngân sách PR trong STATE.md, nhãn `approved`, và công tắc tắt mỗi task.
7b. Theo dõi hạn mức ở claude.ai/settings/usage sau vài đêm; kết nối GitHub hết hạn thì task tự tắt sau 72 giờ.

# Nhận thông báo "đã xong gì / tiếp theo làm gì"
- Agent bình luận vào issue ghim "Digest" sau mỗi lượt. Lưu ý: commit và comment mang danh GitHub của bạn, nên GitHub KHÔNG gửi thông báo cho chính bạn khi bạn là tác giả. Muốn GitHub mobile báo được, cần một tài khoản GitHub riêng cho agent (hoặc nhờ ai đó), hoặc dùng kênh khác.
- Kênh khác khả thi: thông báo đẩy của ứng dụng Claude (nếu routine gọi được PushNotification) hoặc email/Slack qua connector. Sẽ kiểm chứng trong lần chạy thử.

# Báo cáo qua Telegram (bạn làm, không dán token vào chat)
1. Trong Telegram, chat với @BotFather → `/newbot` → đặt tên → lấy token.
2. Mở chat với bot vừa tạo, bấm Start và gửi một tin bất kỳ.
3. Lấy chat id: mở `https://api.telegram.org/bot<TOKEN>/getUpdates` trên trình duyệt của bạn, tìm `"chat":{"id":...}`.
4. Cloud environment: thêm secret `TELEGRAM_BOT_TOKEN` và `TELEGRAM_CHAT_ID` (dạng network secret/secret, không phải biến môi trường thường); thêm `api.telegram.org` vào danh sách domain được phép.
5. Chạy thử: routine worker "Run now", xem tin có đến điện thoại không.
Rủi ro: token nằm trong môi trường nên agent đọc được. Token chỉ gửi được tin qua bot của bạn, thiệt hại tối đa là spam; nếu lộ, đổi bằng `/revoke` ở BotFather.
