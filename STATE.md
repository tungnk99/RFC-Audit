# STATE — bộ nhớ chung của planner và worker

> Nhánh làm việc: `dev`. Planner là bên duy nhất ghi mục "Chờ duyệt" và "Lỗi lặp"; worker chỉ thêm/di chuyển dòng của chính issue mình làm.
> Không ghi vào file này chi tiết lỗ hổng chưa được vá (repo công khai). Chỉ ghi mã issue + mô tả trung tính.

## Mục tiêu trung tâm (chủ repo chốt 2026-12-06; đơn giản, rõ ràng, hiệu quả)
Với BẤT KỲ repo mã nguồn + mô tả RFC, hệ thống phải:
1. Tìm các vị trí triển khai KHÔNG tuân thủ RFC.
2. Chỉ ra từ sự không tuân thủ đó có phát sinh lỗ hổng nào không (CVE-triage nối vào luồng chính).
3. Ngoài RFC, phát hiện được lỗ hổng nào khác không.
Đánh giá: (a) độ chính xác phát hiện đúng cao, mỗi phát hiện kèm giải thích bằng chứng chặt chẽ, hợp lý; (b) độ phủ (recall): repo có 10 lỗ hổng đã biết thì phát hiện được bao nhiêu.
Thứ tự ưu tiên cho planner: chạy được trên repo bất kỳ → giải thích bằng chứng cho mỗi phát hiện → CVE-triage cho bước 2 → thành phần phát hiện ngoài RFC cho bước 3 → bộ đo precision/recall trên repo có lỗ hổng đã biết. Việc phụ (tài liệu, checklist, hạ tầng vòng lặp) bị giảm tối đa.

## Thế hệ hiện tại
- Thế hệ: 1
- Hạ tầng vòng lặp đã sẵn sàng: PR của nền, quyền merge (PR của chính agent vào `dev`, issue `approved`), báo cáo Slack DM + bình luận Digest (#7)
- Độ sâu chuỗi tối đa: 3 (issue sinh ra từ issue sinh ra từ issue... quá 3 cấp thì planner dừng, báo người)

## Chờ duyệt (planner đề xuất, bạn gắn `approved` mới chạy)
<!-- dạng: - #<issue> [gen N] <mục tiêu> — rủi ro: thấp|vừa|cao — cha: #<issue hoặc BL-nn> -->
- #22 [gen 1] BL-32 `rfcv review` bảng NEEDS_REVIEW (chỉ đọc) — rủi ro: vừa — cha: BL-32
- #23 [gen 1] BL-50 phần phát hiện hàm đổi cho `rerun` — rủi ro: vừa — cha: BL-50
- #24 [gen 1] Hàm đo recall lỗi ngoài-RFC (offline) — rủi ro: thấp — cha: STATE
- #25 [gen 1] BL-24 phần offline: mọi câu có trạng thái cuối + lý do — rủi ro: vừa — cha: BL-24
- #26 [gen 1] BL-51 test cấu trúc SARIF — rủi ro: thấp — cha: BL-51
- #27 [gen 1] BL-44 test `unexplored` khi cạn ngân sách (agent giả) — rủi ro: thấp — cha: BL-44
- #28 [gen 1] Rà README Lộ trình khớp CLI — rủi ro: thấp — cha: docs
- #29 [gen 1] Đồng bộ checklist với backlog — rủi ro: thấp — cha: docs
- #11 [gen 1] BL-26: ghi phiên bản RFC, errata, hash vào mọi kết luận — rủi ro: vừa — cha: BL-26
- #12 [gen 1] BL-35: sinh kịch bản tái lập một lệnh cho mỗi VIOLATION (chỉ sinh nội dung, offline) — rủi ro: thấp–vừa — cha: BL-35
- #13 [gen 1] BL-93: rà soát tài liệu thiết kế cho khớp mã (chỉ sửa docs) — rủi ro: thấp — cha: BL-93

## Đang làm
<!-- dạng: - #<issue> → nhánh claude/<...> (PR #<n>) -->

## Đã xong (kèm link PR, kết quả test)
<!-- dạng: - #<issue> PR #<n> — pytest N passed, ruff/pyright/lint-imports sạch — còn dở: ... -->
- #21 PR #33 — pytest 909 passed, ruff/pyright/lint-imports sạch, CI xanh — còn dở: BL-35 giữ Chưa làm do giới hạn 2 việc Đang làm; E2 và chạy lại SUT thật chưa có
- #20 PR #32 — pytest 909 passed, ruff/pyright/lint-imports sạch, CI xanh — còn dở: chưa tách token vào/ra, giá theo mô hình (BL-34/BL-76 vẫn Đang làm)
- #13 PR #19 — pytest 907 passed, ruff/pyright/lint-imports sạch, CI xanh — còn dở: chỉ đối chiếu tên quy tắc R→V, chưa rà các mệnh đề khác
- #12 PR #18 — pytest 907 passed, ruff/pyright/lint-imports sạch, CI xanh — còn dở: chạy lại E2 bởi người ngoài, chưa có lệnh chạy lại SUT thật (BL-35 vẫn Chưa làm)
- #7 PR #9 — pytest 903 passed, ruff/pyright/lint-imports sạch, CI xanh — còn dở: không
- #11 PR #16 — pytest 905 passed, ruff/pyright/lint-imports sạch, CI xanh — còn dở: errata mới ghi UNCHECKED; RFC 8446/9846 chờ BL-25

## Lỗi lặp / cần người xem
- Nghi vấn `tests/test_naming` đỏ: đã xác minh KHÔNG đúng (2026-12-06): CI `dev` xanh, `tests/test_naming` 11 passed.
- PR #10 đã đóng/merge (không còn mở).
- Cần người xác nhận: nối giai đoạn CVE-triage (`rfcv/triage`, đã có trên `dev`) vào `run_all`; planner chưa đề xuất issue cho việc này.

## Việc mở sẵn đã biết (nguồn cho planner, chưa phải issue)
- Giai đoạn CVE-triage (đang ở thread/commit cục bộ khác; không động vào cho tới khi người báo đã vào `dev`).
- Nhánh `feat/multi-protocol-eval`: chưa merge, lớn; người quyết định merge, agent không tự merge/rebase nhánh này.
- Đo recall phát hiện lỗi ngoài-RFC (out-of-RFC): chưa có phép đo; cần thiết kế bộ đo trước (chỉ đề xuất, không chạy LLM thật).
- `docs/05_project/backlog.md` (BL-nn) và `improvement_log.md` (CT-nn) là nguồn việc chính thức; `tests/test_backlog.py` đòi mỗi YD/CT mở có ít nhất một BL.

## Ngân sách
- Tối đa 12 PR mới mỗi 24 giờ (chạy 24/7); mỗi đợt planner đề xuất tối thiểu 10 issue (dừng nếu đã có ≥ 15 `agent-todo` chưa duyệt); tối đa 2 issue `agent-wip` cùng lúc.
- Không chạy lệnh dùng LLM thật hay mạng ngoài (tốn tiền, cần key): chỉ test/offline.
