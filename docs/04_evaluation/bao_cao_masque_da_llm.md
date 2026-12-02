# Thực nghiệm Săn lỗi Thực tế trên Giao thức MASQUE (RFC 9297 / RFC 9298) & Đối chứng Đa Mô hình LLM

> **Mục tiêu thực nghiệm:** Đáp ứng trực tiếp 3 yêu cầu nâng cao chất lượng luận văn:
> 1. **Kiểm toán giao thức mới có uy tín học thuật cao — MASQUE** (RFC 9297 *HTTP Datagrams & Capsule Protocol*, RFC 9298 *CONNECT-UDP*, đang được triển khai thực tế bởi Apple iCloud Private Relay và Cloudflare) trên **2 cài đặt mã nguồn mở thực tế viết bằng 2 ngôn ngữ khác nhau** (**Go: `quic-go/masque-go`** và **Rust: `vcarus/volto v1.8.11`**), **không sử dụng lỗi giả lập (0% synthetic mutants)**.
> 2. **Đối chứng đa mô hình LLM (Trả phí vs. Mã nguồn mở)** trên cùng bài toán khám phá mù Dual-Loop (*Code-Driven Discovery → Docker Verification*).
> 3. **Phân tích chuyên sâu bản chất từng lỗi thật** (trích chuẩn RFC, bằng chứng gói tin mạng, đoạn mã nguồn sai, tác động thực tế và bản vá đề xuất) kèm bảng biểu trực quan.

---

## 1. Kiến trúc Khám phá Hai Chiều (Dual-Loop Discovery & Verification)

Để khắc phục hạn chế độ phủ của kiểm thử một chiều truyền thống, hệ thống `RFC-Audit` kết hợp hai chiều bổ trợ nhau:

```mermaid
flowchart LR
    RFC["Toàn văn RFC 9297 & 9298<br/>(82 câu chuẩn MUST/SHALL)"] --> P1["Pha 1: Khám phá Mù từ Mã nguồn<br/>(LLM đọc mã repo mới + RFC)"]
    CODE["Mã nguồn SUT thật<br/>(Go / Rust / C qua tree-sitter)"] --> P1
    P1 -->|"Danh sách nghi vấn<br/>(có thể chứa ảo giác LLM)"| P2["Pha 2: Kiểm chứng Thực thi Docker<br/>(--network none, đối chứng SUT vs. Ref)"]
    P2 -->|"SUT FAIL + Ref PASS"| V["VERIFIED_VIOLATION<br/>(Lỗi thật 100% có bằng chứng)"]
    P2 -->|"SUT PASS"| FP["REFUTED_FALSE_POSITIVE<br/>(Ảo giác LLM bị lọc sạch -> 0% báo oan)"]
    P2 -->|"Tầng OS/Kernel (DF, ECN)"| ST["STATIC_ONLY<br/>(Ghi nhận minh bạch để kỹ sư rà soát)"]
```

- **Kiểm kê toàn văn chuẩn:** Toàn bộ `rfc9297.txt` (29 câu `MUST/SHALL`) và `rfc9298.txt` (53 câu `MUST/SHALL`) gồm tổng cộng **82 câu chuẩn**, sau khi lọc phần định nghĩa/IANA/HTTP 1.1/Client-only còn **22 yêu cầu phía HTTP/3 Server** (20 yêu cầu kiểm chứng được trên dây mạng + 2 yêu cầu tầng nhân hệ điều hành `DF` bit và `ECN Not-ECT`).

---

## 2. Kết quả Đối chứng Đa Mô hình LLM (Quét mù `quic-go/masque-go` vs. `vcarus/volto`)

Toàn bộ **5 mô hình LLM** (gồm **4 họ mã nguồn mở** và **1 API trả phí**) được chạy **mù hoàn toàn** (không cung cấp sẵn ca test hay gợi ý vị trí lỗi) trên cùng toàn bộ mã nguồn Go của `quic-go/masque-go` (`35,049` ký tự nguồn), sau đó mọi nghi vấn đều đi qua **Pha 2 kiểm chứng Docker `--network none`** đối chứng với Rust `vcarus/volto v1.8.11`:

| Mô hình LLM | Phân nhóm | Nghi vấn đề xuất (Pha 1) | Lỗi thật được kiểm chứng (`VERIFIED`) | Báo oan bị Docker lọc sạch (`REFUTED_FP`) | Tỷ lệ báo oan sau `RFC-Audit` | Thời gian LLM | Tổng Token |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| **`Qwen3.8-27B`** | Mã nguồn mở (27B) | 15 | **4** | **4** | **0%** | 20.2s | 22,825 |
| **`deepseek-chat`** | Trả phí (DeepSeek API) | 15 | **3** | **6** | **0%** | 16.4s | 20,537 |
| **`gpt-oss-120b`** | Mã nguồn mở (120B) | 12 | **3** | **3** | **0%** | 43.3s | 24,771 |
| **`DeepSeek-V4-Flash`** | Mã nguồn mở (FPT) | 50 | **2** | **6** | **0%** | 32.7s | 29,111 |
| **`gemma-4-31B-it`** | Mã nguồn mở (31B) | 5 | **0** | 0 | **0%** | 14.0s | 20,916 |
| **Tổng hợp đa mô hình** | **5 mô hình** | **97** | **4 lỗi độc nhất (mù) + 2 lỗi (Top-Down) = 6 lỗi thật** | **19 báo oan bị chặn** | **0%** | — | — |

### Nhận xét khoa học rút ra từ thực nghiệm đa LLM
1. **Không có cơ chế kiểm chứng lại = tỷ lệ ảo giác rất cao:** Nếu chỉ dùng LLM đọc mã nguồn (không có Pha 2 Docker), các mô hình mạnh nhất đều sinh ra **3 đến 6 báo oan** (chiếm **50%–75%** số ca kiểm thử dây mạng). Nhờ bộ kiểm chứng `RFC-Audit`, toàn bộ **19/19 báo oan** bị loại bỏ tự động (**0% False VIOLATION**).
2. **Mô hình phân tích code mạnh tạo ra khác biệt lớn về độ phủ (Recall):** `Qwen3.8-27B` (4 lỗi thật), `deepseek-chat` trả phí (3 lỗi thật), và `gpt-oss-120b` (3 lỗi thật, kèm bản vá Go chính xác) vượt xa `gemma-4-31B-it` (0 lỗi thật) trên cùng đầu vào.
3. **Tính bổ trợ giữa các mô hình:** `Qwen3.8-27B` đạt Recall cao nhất ở chế độ quét mù (4/4 lỗi nhóm Request + Truncated Capsule), trong khi kết hợp thêm chiều Top-Down (`RFC-Audit`) phát hiện thêm lỗi bỏ rơi `DATAGRAM` Capsule `0x00` (`MASQUE-0010`) và giá trị nguyên `Capsule-Protocol: 1` (`MASQUE-0006`).

---

## 3. Đối chứng Chéo 2 Cài đặt MASQUE Thực tế (Go vs. Rust)

Toàn bộ 11 kịch bản kiểm thử chuẩn RFC 9297 & RFC 9298 được chạy trực tiếp trong Docker `--network none` với UDP echo server nội bộ trên cả **Go (`quic-go/masque-go`, 268★)** và **Rust (`vcarus/volto v1.8.11`)**:

| Mã ca | Điều khoản RFC | Hành vi chuẩn bắt buộc | Go `quic-go/masque-go` | Rust `vcarus/volto v1.8.11` | Kết luận |
| :--- | :--- | :--- | :---: | :---: | :--- |
| `MASQUE-0001` | RFC 9298 §3 | Từ chối `target_port = 65536` (`4xx`) | `400` (`PASS`) | `400` (`PASS`) | Cả 2 tuân thủ |
| `MASQUE-0002` | RFC 9297 §3.2 | Bỏ qua im lặng Capsule lạ `0x17`, giữ tunnel sống | Tunnel sống (`PASS`) | Tunnel sống (`PASS`) | Cả 2 tuân thủ |
| **`MASQUE-0003`** | **RFC 9297 §3.3** | Capsule bị cắt cụt kèm FIN → **`H3_MESSAGE_ERROR`** | **Đóng sạch `alert=none` (`FAIL`)** | **`H3_MESSAGE_ERROR` (`PASS`)** | **Lỗi thật #1** (`masque-go`) |
| `MASQUE-0004` | RFC 9298 §5 | Bỏ rơi im lặng Datagram có Context ID `= 2` | Bỏ rơi (`PASS`) | Bỏ rơi (`PASS`) | Cả 2 tuân thủ |
| **`MASQUE-0006`** | **RFC 9297 §3.4** | `Capsule-Protocol: 1` (không phải Boolean) → bỏ qua, trả `2xx` | **`400 Bad Request` (`FAIL`)** | **`200 OK` (`PASS`)** | **Lỗi thật #2** (`masque-go`) |
| **`MASQUE-0007`** | **RFC 9298 §3** | Từ chối `target_port = 0` (`4xx`, cấm `2xx`) | **`200 OK` mở socket cổng 0 (`FAIL`)** | **`400 Bad Request` (`PASS`)** | **Lỗi thật #3** (`masque-go`) |
| **`MASQUE-0008`** | **RFC 9297 §3.4** | `Capsule-Protocol: ?0` → ngữ nghĩa như vắng mặt (`2xx`) | **`400 Bad Request` (`FAIL`)** | **`200 OK` (`PASS`)** | **Lỗi thật #4** (`masque-go`) |
| **`MASQUE-0009`** | **RFC 9297 §3.2** | Cấm `Content-Type` kèm giao thức Capsule → từ chối `4xx` | **`200 OK` (`FAIL`)** | **`400 Bad Request` (`PASS`)** | **Lỗi thật #5** (`masque-go`) |
| **`MASQUE-0010`** | **RFC 9297 §3.5** | `DATAGRAM` Capsule `0x00` → chuyển tiếp UDP như Datagram | **Bỏ rơi im lặng (`FAIL`)** | **Chuyển tiếp UDP (`PASS`)** | **Lỗi thật #6** (`masque-go`) |
| `MASQUE-0011` | RFC 9298 §3.4 | Từ chối `:method=GET` kèm `:protocol=connect-udp` | `H3_MESSAGE_ERROR` (`PASS`) | `H3_MESSAGE_ERROR` (`PASS`) | Cả 2 tuân thủ |
| `MASQUE-0012` | RFC 9298 §3.4 | Từ chối `:protocol=connect-foo` lạ | `501` (`PASS`) | `501` (`PASS`) | Cả 2 tuân thủ |

---

## 4. Phân tích Chuyên sâu 6 Lỗi Không Tuân Thủ RFC Thật trên `quic-go/masque-go`

### Lỗi thật #1 (`MASQUE-0007`) — Chấp nhận `target_port = 0` và mở socket UDP tới cổng 0
- **Điều khoản vi phạm:** **RFC 9298 §3** (*`target_port` phải là cổng UDP đích hợp lệ trong `[1..65535]`; yêu cầu sai phải bị từ chối*).
- **Bằng chứng mạng (`T3`):** Gửi `CONNECT-UDP` tới `/.well-known/masque/udp/127.0.0.1/0/`:
  - `quic-go/masque-go` trả **`HTTP 200 OK`** và mở luôn kết nối UDP tới `127.0.0.1:0` (**FAIL**).
  - `vcarus/volto` trả **`HTTP 400 Bad Request`** (**PASS**).
- **Nguyên nhân gốc trong mã nguồn (`T1`):** [proxy_request.go](file:///e:/HUST/THESIS/RFC-Audit/backend/eval/sut/masque-go/proxy_request.go#L104-L114) (`ParseProxyRequest`):
  ```go
  targetPort, err := strconv.Atoi(targetPortStr)
  if err != nil {
      return nil, &ProxyRequestParseError{HTTPStatus: http.StatusBadRequest, Err: ...}
  }
  return &ProxyRequest{Target: fmt.Sprintf("%s:%d", targetHost, targetPort), Host: r.Host}, nil
  ```
  Hàm chỉ kiểm tra chuỗi có chuyển được sang số nguyên hay không, hoàn toàn thiếu kiểm tra miền giá trị `1 <= targetPort <= 65535`. Trên Linux, `net.DialUDP("udp", nil, 127.0.0.1:0)` thành công, dẫn đến mở đường hầm tới cổng dự phòng `0`.
- **Tác động:** Tiêu tốn tài nguyên file descriptor/socket cho đường hầm vô nghĩa và vi phạm ngữ nghĩa địa chỉ đích của RFC 9298.
- **Đề xuất bản vá:**
  ```go
  if err != nil || targetPort < 1 || targetPort > 65535 {
      return nil, &ProxyRequestParseError{
          HTTPStatus: http.StatusBadRequest,
          Err:        fmt.Errorf("invalid target_port: %s", targetPortStr),
      }
  }
  ```

---

### Lỗi thật #2 & #4 (`MASQUE-0006`, `MASQUE-0008`) — Từ chối `Capsule-Protocol` không phải Boolean hoặc mang giá trị `?0`
- **Điều khoản vi phạm:** **RFC 9297 §3.4**:
  > *"Its value MUST be a Boolean; **any other value type MUST be handled as if the field were not present** by recipients... A `Capsule-Protocol` header field with a **false value (`?0`) has the same semantics as when the header is not present**."*
- **Bằng chứng mạng (`T3`):**
  - Gửi `Capsule-Protocol: 1` (kiểu Integer) hoặc `Capsule-Protocol: ?0` (Boolean `false`): `quic-go/masque-go` trả **`HTTP 400 Bad Request`** (**FAIL**), trong khi `vcarus/volto` bỏ qua header và trả **`HTTP 200 OK`** (**PASS**).
- **Nguyên nhân gốc trong mã nguồn (`T1`):** [proxy_request.go](file:///e:/HUST/THESIS/RFC-Audit/backend/eval/sut/masque-go/proxy_request.go#L65-L85) (`ParseProxyRequest`):
  ```go
  if v, ok := item.Value.(bool); !ok {
      return nil, &ProxyRequestParseError{HTTPStatus: http.StatusBadRequest, ...}
  } else if !v {
      return nil, &ProxyRequestParseError{HTTPStatus: http.StatusBadRequest, ...}
  }
  ```
  Mặc dù chú thích ở dòng 63 ghi rõ header này là tuỳ chọn, mã nguồn lại chủ động trả `400 Bad Request` khi kiểu khác Boolean hoặc khi `v == false`, trái ngược trực tiếp với yêu cầu `MUST` của RFC 9297 §3.4.
- **Tác động:** Gãy khả năng tương thích (interoperability) với các client hoặc intermediary gửi lặp header `Capsule-Protocol` (khiến Structured Field thành List) hoặc gửi tường minh `?0`.
- **Đề xuất bản vá:** Bỏ khối trả `400 Bad Request`; khi parse lỗi, sai kiểu hoặc `!v`, xử lý giống hệt trường hợp không có header.

---

### Lỗi thật #3 (`MASQUE-0003`) — Bỏ qua Capsule bị cắt cụt khi nhận `FIN` (không gửi `H3_MESSAGE_ERROR`)
- **Điều khoản vi phạm:** **RFC 9297 §3.3**:
  > *"If the receive side of a stream carrying Capsules is terminated cleanly (FIN bit set) and the last Capsule on the stream was truncated, this **MUST** be treated as if it were a malformed or incomplete message (`H3_MESSAGE_ERROR`, `0x10e`)."*
- **Bằng chứng mạng (`T3`):** Mở tunnel hợp lệ, gửi 1 Capsule khai báo `length=10` nhưng chỉ truyền `5` byte kèm cờ `FIN=true`:
  - `quic-go/masque-go` đóng luồng sạch với **`alert=none`** (**FAIL**).
  - `vcarus/volto` lập tức huỷ luồng với mã lỗi **`H3_MESSAGE_ERROR (0x10e)`** (**PASS**).
- **Nguyên nhân gốc trong mã nguồn (`T1`):** [proxy.go](file:///e:/HUST/THESIS/RFC-Audit/backend/eval/sut/masque-go/proxy.go#L193-L198) và [conn.go](file:///e:/HUST/THESIS/RFC-Audit/backend/eval/sut/masque-go/conn.go#L196-L208) (`skipCapsules`):
  ```go
  if err := skipCapsules(str); err == io.EOF {
      log.Printf("reading from request stream failed: %v", err)
  }
  str.Close()
  ```
  Khi `skipCapsules` gặp `io.ErrUnexpectedEOF`, lỗi bị bỏ qua hoàn toàn (thậm chí điều kiện `if` còn viết ngược thành `err == io.EOF`!) và luồng chỉ gọi `str.Close()` thay vì `CancelWrite`/`CancelRead` với `http3.ErrCodeMessageError`.
- **Tác động:** Mất khả năng phát hiện cắt cụt khung Capsule trên đường truyền, có thể gây sai lệch trạng thái khi mở rộng thêm các loại Capsule điều khiển (như `ADDRESS_ASSIGN` của CONNECT-IP).
- **Đề xuất bản vá:** Kiểm tra `err != nil && !errors.Is(err, io.EOF)` → gọi `str.CancelRead(http3.ErrCodeMessageError)` và `str.CancelWrite(http3.ErrCodeMessageError)`.

---

### Lỗi thật #5 (`MASQUE-0009`) — Chấp nhận `CONNECT-UDP` mang header bị cấm (`Content-Type`)
- **Điều khoản vi phạm:** **RFC 9297 §3.2**:
  > *"The Capsule Protocol **MUST NOT** be used with messages that contain `Content-Length`, `Content-Type`, or `Transfer-Encoding` header fields... A receiver that observes a violation of these requirements **MUST** treat the HTTP message as malformed."*
- **Bằng chứng mạng (`T3`):** Gửi `CONNECT-UDP` kèm `Content-Type: text/plain`:
  - `quic-go/masque-go` chấp nhận và trả **`HTTP 200 OK`** kèm `Capsule-Protocol: ?1` (**FAIL**).
  - `vcarus/volto` từ chối ngay với **`HTTP 400 Bad Request`** (**PASS**).
- **Nguyên nhân gốc trong mã nguồn (`T1`):** [proxy_request.go](file:///e:/HUST/THESIS/RFC-Audit/backend/eval/sut/masque-go/proxy_request.go#L36-L86) không kiểm tra sự hiện diện của `Content-Type`, `Content-Length`, `Transfer-Encoding` trên yêu cầu trước khi thiết lập giao thức Capsule.
- **Đề xuất bản vá:** Trong `ParseProxyRequest`, từ chối `400 Bad Request` nếu `r.Header` chứa bất kỳ khóa nào trong `{Content-Length, Content-Type, Transfer-Encoding}`.

---

### Lỗi thật #6 (`MASQUE-0010`) — Quảng bá `Capsule-Protocol: ?1` nhưng bỏ rơi im lặng toàn bộ `DATAGRAM` Capsule (`0x00`)
- **Điều khoản vi phạm:** **RFC 9297 §3.5**:
  > *"HTTP Datagrams sent using the `DATAGRAM` Capsule (`0x00`) have the **same semantics as those sent in QUIC DATAGRAM frames**."*
- **Bằng chứng mạng (`T3`):** Mở tunnel hợp lệ (server trả `200 OK` kèm `Capsule-Protocol: ?1`), gửi 1 `DATAGRAM` Capsule (`type=0x00, context_id=0, payload="rfcv-dgram-cap"`) trên luồng HTTP/3 `DATA`:
  - `quic-go/masque-go` **không chuyển tiếp gói tin** tới đích UDP (`udp_forwarded=False`) (**FAIL**).
  - `vcarus/volto` giải mã và chuyển tiếp đúng payload tới đích UDP (`udp_forwarded=True`) (**PASS**).
- **Nguyên nhân gốc trong mã nguồn (`T1`):** [conn.go](file:///e:/HUST/THESIS/RFC-Audit/backend/eval/sut/masque-go/conn.go#L196-L208) (`skipCapsules`) và [proxy.go](file:///e:/HUST/THESIS/RFC-Audit/backend/eval/sut/masque-go/proxy.go#L194):
  Hàm `skipCapsules` vứt bỏ **mọi** Capsule nhận được trên luồng mà không phân biệt loại `0x00` (`DATAGRAM` Capsule) với các loại Capsule chưa biết.
- **Tác động:** Mọi client hoặc intermediary dự phòng chuyển HTTP Datagram sang dạng `DATAGRAM` Capsule (khi mạng chặn QUIC DATAGRAM hoặc chạy qua HTTP/2 proxy trung gian) sẽ bị **mất 100% gói tin UDP** trong im lặng.
- **Đề xuất bản vá:** Trong vòng lặp đọc Capsule, khi `capsuleType == 0x00`, giải mã `Context ID` (nếu `0` thì chuyển tiếp payload qua `conn.Write`) thay vì bỏ qua.


---

## 5. Đánh giá Độc lập: Hướng 1 (Top-Down) vs. Hướng 2 (Bottom-Up) vs. Mô hình Kết hợp (Hybrid Dual-Loop)

Để kiểm chứng xem hai hướng có hiệu quả như nhau hay bổ trợ lẫn nhau trước khi chốt mô hình kết hợp, hệ thống được đánh giá độc lập từng hướng trên cùng 2 cài đặt MASQUE thực tế (**Go `quic-go/masque-go`** có 6 lỗi thật `B1..B6` và **Rust `vcarus/volto v1.8.11`** tuân thủ chuẩn 100%):

### 5.1. Đánh giá độc lập Hướng 1 (Top-Down — `run-4ba0a55549d2`, kèm `write-masque-scenarios/SKILL.md`)
- **Kết quả trên 7 ca (`MASQUE-0002` đối chứng + 6 lỗi thật `0003, 0006, 0007, 0008, 0009, 0010`):**
  - **Độ chính xác phán quyết:** **7 / 7 = 100%** (`6/6 VIOLATION V2` + `1/1 COMPLIANT V6`, **0% False VIOLATION**).
  - **Độ chính xác định vị dòng mã Go (`STRICT`):** **5 / 6 = 83.3%** (`conn.go:200-201`, `proxy_request.go:104-110`, `proxy_request.go:79-83`, `proxy.go:194-196`, `proxy_request.go:45-49`).
  - **An toàn cô lập IFC (`leak_scan`):** `clean = True` (21 tệp, 0 rò rỉ).
  - **Chi phí:** `340.6 giây` (~5.7 phút), `1,077,452 tokens` (~154k tokens/ca).

### 5.2. Đánh giá độc lập Hướng 2 (Bottom-Up — quét mù trên cả repo lỗi `masque-go` và repo sạch Rust `volto`)
- **Trên repo có lỗi (`quic-go/masque-go`):** Mô hình mã nguồn mở tốt nhất (`Qwen3.8-27B`) tự phát hiện mù **4 / 6 lỗi thật (66.7%)** chỉ trong **20.2 giây / 22,825 tokens** (**nhanh hơn ~10×, tiết kiệm 47× token** so với Hướng 1), định vị trúng dòng **4/4 (100%)** vì xuất phát trực tiếp từ mã nguồn, nhưng **bỏ sót 2 lỗi** (`DATAGRAM` Capsule `0x00` và `Capsule-Protocol: 1`).
- **Trên repo sạch (`vcarus/volto v1.8.11`, 107 KB mã nguồn Rust):**

| Mô hình LLM (Quét mù `volto`) | Nghi vấn đề xuất (Pha 1) | Báo oan bị Docker chặn (`REFUTED_FP`) | Lỗi thật sau kiểm chứng (`VERIFIED`) | Tỷ lệ báo oan (`False VIOLATION`) | Thời gian LLM |
| :--- | :---: | :---: | :---: | :---: | :---: |
| **`Qwen3.8-27B`** (OSS 27B) | 15 | **4** | **0** | **0%** | 26.9s |
| **`deepseek-chat`** (Trả phí) | 15 | **6** | **0** | **0%** | 21.6s |

### 5.3. Bảng so sánh đối đầu thực đo & Chứng minh tính bổ trợ của Mô hình Kết hợp (Coupled Hybrid Dual-Loop)

| Tiêu chí | **Hướng 1: Top-Down** *(RFC → Test → Code)* | **Hướng 2: Bottom-Up** *(Code+RFC → Nghi vấn → Verify)* | **Mô hình Kết hợp Thực đo (Coupled Hybrid)** *(Nhịp 1 → Nhịp 2 → Nhịp 3 lặp với `patience=3`)* |
| :--- | :---: | :---: | :---: |
| **Khởi chạy trên repo mới** | Cần `.rbs` + skill của giao thức | **0 ca test viết sẵn** | Tự động quét ngay bằng Nhịp 1, đào sâu phần thiếu ở Nhịp 2 & Nhịp 3 |
| **Độ phủ lỗi thật (`Recall`)** | **6 / 6 (100%)** | **4 / 6 (66.7%)** | **6 / 6 (100%)** *(+ Nhịp 3 phát hiện thêm biến thể Token `Capsule-Protocol: foo`)* |
| **Định vị đúng dòng (`STRICT`)** | **5 / 6 (83.3%)** | **4 / 4 (100%)** trên lỗi bắt được | **6 / 6 (100%)** |
| **Tỷ lệ báo oan (`False VIOLATION`)** | **0%** | **0%** (trên cả `masque-go` & `volto`) | **0%** (`leak_scan.clean = True`) |
| **Thời gian chạy thực đo** | 340.6s | **83.3s** *(Nhịp 1 gồm cả Docker verify)* | **263.25s** *(giảm thực tế **-22.7%** so với chỉ chạy H1)* |
| **Tổng chi phí Token LLM thực đo** | 1,077,452 tokens | **22,825 tokens** *(tiết kiệm 47×)* | **509,998 tokens** *(giảm thực tế **-52.7%** so với chỉ chạy H1)* |

> **Kết luận thực nghiệm (có số đo thực tế 100%):**
> - **Nhịp 1 (Bottom-Up Scout — `Qwen3.8-27B`):** chạy `83.34s` / `22,825 tokens`, tự phát hiện và kiểm chứng Docker **4/6 lỗi thật** (`MASQUE-0003, 0007, 0008, 0009`), lọc sạch **4 báo oan**, và chỉ chuyển đúng **3 ca chưa phủ** (`MASQUE-0002, 0006, 0010`) sang Nhịp 2.
> - **Nhịp 2 (Targeted Top-Down Audit):** chạy `179.91s` / `487,173 tokens`, đạt **3/3 phán quyết chính xác** (`MASQUE-0002 COMPLIANT V6`, `MASQUE-0006 VIOLATION V2`, `MASQUE-0010 VIOLATION V2`), `leak_scan.clean = True`.
> - **Nhịp 3 (Feedback-Guided Iterative Discovery, `patience = 3`):** nhận toàn bộ mẫu lỗi nóng và danh sách báo oan đã bác bỏ từ Nhịp 1 + Nhịp 2 để tiếp tục đào sâu săn lỗi mới (`61.4s` / `21,784 tokens`, tự tổng hợp thêm ca vi phạm `Capsule-Protocol: foo` và chỉ dừng hội tụ sau **3 lượt liên tiếp** có 0 lỗi mới).
> - **Tổng hiệu quả thực đo:** Mô hình **Coupled Hybrid Dual-Loop** giữ trọn **100% Recall (6/6), 0% False VIOLATION, `leak_scan.clean = True`**, đồng thời **cắt giảm thực tế 52.7% chi phí token và 22.7% thời gian chạy** so với chỉ chạy Hướng 1!


---

## 6. Cơ chế Mở rộng kiểu "Vết dầu loang" (Oil-Spill Ripple Expansion) ở Nhịp 3

Để Nhịp 3 không lặp lại lỗi cũ mà thực sự mở rộng phạm vi phát hiện trên repo mới, hệ thống áp dụng chiến lược **loang dần ra vành ngoài (`Oil-Spill Ripple Expansion`)** kèm **khử trùng theo gốc lỗi (`_root_cause_key`)** và **ngưỡng kiên nhẫn hội tụ (`patience = 3` lượt liên tiếp 0 lỗi mới)**:

- **Vành 1 (Hàm chưa phủ & biến thể kề cận):** Tự động trích xuất danh sách **32 hàm Go chưa chạm tới** (`uncovered_fns = 32`) và khóa các cặp `(tệp, nhóm dòng, kích hoạt)` đã chốt ở Nhịp 1 + Nhịp 2.
- **Kết quả chạy thực tế 4 vòng loang trên `quic-go/masque-go` vs. `vcarus/volto`:**

| Vòng loang (Nhịp 3) | Thời gian | Token LLM | Các góc mới đã tự động kiểm chứng Docker | Lỗi gốc mới (`NEW_VERIFIED`) | Chuỗi 0 lỗi (`zero_streak`) |
| :---: | :---: | :---: | :--- | :---: | :---: |
| **Vòng 1** | 67.1s | 24,223 | `target_port = -1` (OK), `Transfer-Encoding: chunked` (`h3_message_error`, OK), `raw_empty` QUIC DATAGRAM (`h3_datagram_error`, OK), **`Content-Length: 5` (`200 OK` vs `volto` `400`!)** | **+1 lỗi thật mới (#7: `Content-Length: 5`, RFC 9297 §3.2)** | `0 / 3` |
| **Vòng 2** | 63.7s | 24,499 | IPv6 không escape `2001:db8::1` (`400`, OK), `:scheme` & `:path` rỗng (`h3_message_error`, OK), DNS không tồn tại `nonexistent.invalid` (`502`, OK) | **0** *(1 ca trùng bị bộ khử trùng chặn)* | `1 / 3` |
| **Vòng 3** | 45.6s | 30,295 | IPv6 zone ID `fe80::1%25eth0` (`400` cả hai, OK) | **0** | `2 / 3` |
| **Vòng 4** | 22.8s | 25,348 | Cạn bề mặt dây mạng → tự chuyển sang liệt kê 7 mục `STATIC_ONLY` tầng OS (`DF` bit, `ECN`, vòng đời socket) | **0** | **Hội tụ!** |

> **Tổng kết sau toàn bộ 3 nhịp Coupled Hybrid + Vết dầu loang:** Hệ thống phát hiện và kiểm chứng tự động **7 lỗi không tuân thủ RFC 9297/9298 thật** trên `quic-go/masque-go` (gồm 4 lỗi ở Nhịp 1 + 2 lỗi ở Nhịp 2 + **1 lỗi mới `Content-Length: 5` ở Nhịp 3**), kiểm chứng loại trừ thêm **10 ca biên phức tạp** (IPv6 zone ID, `Transfer-Encoding`, `raw_empty` DATAGRAM, `port=-1`, DNS lỗi...), đạt **0% báo oan** và hội tụ tự nhiên khi cạn bề mặt lỗi dây mạng.


---

## 7. Mở rộng Kiểm toán Tự động sang Repo MASQUE thứ 3 (`Kotodian/masque-rs` — Rust + Cloudflare `quiche`)

Để chứng minh khả năng **tự phát hiện tổng quát trên repo hoàn toàn mới chưa từng biết trước**, hệ thống được thả trực tiếp vào cài đặt MASQUE thứ 3 viết bằng **Rust trên nền Cloudflare `quiche`** (`Kotodian/masque-rs`, commit `a2ea5d6`), giữ nguyên đối chứng với `vcarus/volto v1.8.11` (**0 ca giả lập**).

### Kết quả săn lỗi tự động trên `Kotodian/masque-rs` (**6 lỗi thật mới**, **0% báo oan**)
- **Quét mù Hướng 2 (`Qwen3.8-27B` đọc 33.8 KB mã Rust trong `25.5s` / `22,271 tokens`):** Đề xuất 15 nghi vấn → Docker Verification chặn sạch **3 báo oan** (`0% False VIOLATION`) và xác minh **3 lỗi thật** — trong đó có **2 lớp lỗi hoàn toàn mới chưa từng gặp ở `quic-go/masque-go`** (`H-05`: QUIC DATAGRAM rỗng thiếu `H3_DATAGRAM_ERROR` và `H-07`: IPv6 literal percent-encoded bị trả `502`).
- **Kết hợp với Hướng 1 (Top-Down):** Xác minh thêm 3 lỗi RFC 9297 (`Content-Type`, `Content-Length: 5`, và bỏ rơi `DATAGRAM` Capsule `0x00`), nâng tổng số lên **6 lỗi thật** trên `Kotodian/masque-rs`.

### Bảng tổng hợp toàn diện trên 3 Repo MASQUE Thực tế (Go & Rust — Tổng **13 lỗi thật**, **0% báo oan**)

| Lớp lỗi RFC 9297 / RFC 9298 | Go `quic-go/masque-go` (268★) | Rust `Kotodian/masque-rs` (`quiche`) | Rust `vcarus/volto v1.8.11` |
| :--- | :---: | :---: | :---: |
| **RFC 9298 §3** — Chấp nhận `target_port = 0` (`200 OK`) | **LỖI (#1)** | Tuân thủ (`400`) | Tuân thủ (`400`) |
| **RFC 9297 §3.4** — Từ chối `Capsule-Protocol: 1` (`400`) | **LỖI (#2)** | Tuân thủ (`200`) | Tuân thủ (`200`) |
| **RFC 9297 §3.4** — Từ chối `Capsule-Protocol: ?0` (`400`) | **LỖI (#3)** | Tuân thủ (`200`) | Tuân thủ (`200`) |
| **RFC 9297 §3.3** — Truncated Capsule + FIN thiếu `H3_MESSAGE_ERROR` | **LỖI (#4)** | **LỖI (#8)** (`src/capsule/decoder.rs:43-59`) | Tuân thủ (`h3_message_error`) |
| **RFC 9297 §3.2** — Chấp nhận `Content-Type` bị cấm (`200 OK`) | **LỖI (#5)** | **LỖI (#9)** | Tuân thủ (`400`) |
| **RFC 9297 §3.2** — Chấp nhận `Content-Length: 5` bị cấm (`200 OK`) | **LỖI (#6)** *(Nhịp 3 Vết dầu loang)* | **LỖI (#10)** | Tuân thủ (`400`) |
| **RFC 9297 §3.5** — Bỏ rơi im lặng `DATAGRAM` Capsule `0x00` | **LỖI (#7)** | **LỖI (#11)** | Tuân thủ (`forward_udp`) |
| **RFC 9297 §2.1** — QUIC DATAGRAM rỗng thiếu `H3_DATAGRAM_ERROR` | Tuân thủ (`h3_datagram_error`) | **LỖI (#12)** *(Mới — Quét mù Rust!)* | Tuân thủ (`h3_datagram_error`) |
| **RFC 9298 §3** — Lỗi xử lý IPv6 literal percent-encoded (`502`) | Tuân thủ | **LỖI (#13)** *(Mới — Quét mù Rust!)* | Tuân thủ (`200`) |
| **Tổng lỗi thật xác minh Docker (`VERIFIED`)** | **7 lỗi thật** | **6 lỗi thật** | **0 lỗi (100% tuân thủ)** |
| **Báo oan sau kiểm chứng (`False VIOLATION`)** | **0%** | **0%** | **0%** *(chặn 10/10 FP)* |
