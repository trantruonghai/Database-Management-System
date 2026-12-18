# Part 4: Concurrency Control (Optimistic Locking) & Error Handling

- **Sinh viên thực hiện:** Quan Nguyễn Trọng Tài — MSSV: `035206009787`
- **Đề tài:** Cinema Ticket Booking System (Hệ thống đặt vé xem phim)
- **Hệ quản trị CSDL:** PostgreSQL 16

---

## 1. Danh sách tệp trong thư mục

| Tệp | Mục đích |
|---|---|
| `01_temp_schema.sql` | Schema tạm 6 bảng chuẩn 3NF + dữ liệu mẫu *(sẽ thay bằng script của Part 2 khi ghép nhánh)* |
| `02_optimistic_locking.sql` | Cài đặt Optimistic Locking (`hold_seats_optimistic`, `confirm_booking_optimistic`, `release_expired_holds`) và xử lý lỗi/rollback |
| `03_pessimistic_baseline.sql` | Bản đối chứng Pessimistic Locking (`SELECT ... FOR UPDATE`) tối giản để benchmark *(sẽ thay bằng Part 3 khi ghép nhánh)* |
| `benchmark_and_test.py` | Script Python kiểm thử đa luồng (0 double-booking, rollback, mã lỗi) và đo hiệu năng |
| `requirements.txt` | Thư viện Python cần thiết (`psycopg[binary]>=3.1`) |

---

## 2. Cơ chế Optimistic Locking

Thay vì giữ khóa dòng (`FOR UPDATE`) trong suốt lúc người dùng thao tác, bảng `tickets` sử dụng cột `version INT NOT NULL DEFAULT 1` (kết hợp `updated_at` để truy vết thời gian cập nhật). Chọn `version` số nguyên tăng dần thay cho `timestamp` vì hai giao dịch cùng mili-giây vẫn có thể trùng timestamp, trong khi `version = version + 1` là rời rạc và tuyệt đối không trùng.

```mermaid
sequenceDiagram
    participant U1 as User 1
    participant U2 as User 2
    participant DB as PostgreSQL (tickets)

    U1->>DB: Đọc ghế A1 (status=AVAILABLE, version=1)
    U2->>DB: Đọc ghế A1 (status=AVAILABLE, version=1)
    U1->>DB: hold_seats_optimistic(..., expected_version=1)
    DB-->>U1: UPDATE ... WHERE version=1 -> 1 row (version=2, HELD)
    U2->>DB: hold_seats_optimistic(..., expected_version=1)
    DB-->>U2: 0 rows -> Rollback & trả lỗi SEAT_ALREADY_HELD / VERSION_CONFLICT
```

---

## 3. Cơ chế Rollback & Bảng mã lỗi

- **Rollback nguyên tử khi đặt nhiều ghế:** Cả `hold_seats_optimistic` và `confirm_booking_optimistic` đều bọc phần ghi dữ liệu trong khối `BEGIN ... EXCEPTION` (implicit subtransaction của PL/pgSQL). Nếu đặt 2 ghế `[1, 2]` mà ghế `2` xung đột, cả thao tác giữ ghế `1` và bản ghi `bookings` vừa tạo đều tự động rollback, không để lại vé treo hoặc đơn rác.
- **Tránh deadlock theo thứ tự ghế:** Trước khi cập nhật, danh sách ghế được sắp xếp theo `seat_id ASC` để hai giao dịch đặt ngược thứ tự (`[2, 1]` và `[1, 2]`) không khóa chéo nhau.
- **Phía client:** Luôn `COMMIT` khi `success = TRUE` và `ROLLBACK` khi `success = FALSE` hoặc có ngoại lệ.

| `error_code` | Điều kiện kích hoạt | Thông điệp mẫu |
|---|---|---|
| `INVALID_INPUT` | Danh sách ghế/version rỗng, lệch độ dài, trùng `seat_id`, `hold_seconds <= 0`, hoặc xác nhận thiếu ghế trong đơn | `Danh sách ghế, version hoặc thời gian giữ ghế không hợp lệ.` |
| `USER_NOT_FOUND` | `user_id` không tồn tại | `Không tìm thấy người dùng #99999.` |
| `SHOWTIME_NOT_FOUND` | `showtime_id` không tồn tại | `Không tìm thấy suất chiếu #99999.` |
| `SEAT_NOT_FOUND` | `seat_id` không thuộc suất chiếu | `Ghế #99999 không tồn tại trong suất chiếu #1.` |
| `SEAT_ALREADY_BOOKED` | Ghế đã có trạng thái `BOOKED` | `Ghế A10 đã được đặt thành công trước đó.` |
| `SEAT_ALREADY_HELD` | Ghế đang `HELD` và còn hạn `held_until > clock_timestamp()` | `Ghế A2 đang được người khác giữ đến HH:MI:SS.` |
| `VERSION_CONFLICT` | Ghế `AVAILABLE` (hoặc giữ hết hạn) nhưng `version` hiện tại khác `expected_version` | `Ghế A5 vừa thay đổi bởi giao dịch khác (kỳ vọng version=1, hiện tại version=3). Vui lòng tải lại sơ đồ ghế.` |
| `BOOKING_NOT_FOUND` | Không tìm thấy `booking_id` khi xác nhận | `Không tìm thấy đơn giữ ghế #99999.` |
| `UNAUTHORIZED_BOOKING` | `user_id` không phải chủ của `booking_id` | `Người dùng #2 không có quyền xác nhận đơn #1.` |
| `BOOKING_ALREADY_CONFIRMED` | Đơn hoặc ghế đã `CONFIRMED`/`BOOKED` | `Đơn đặt vé #1 đã được xác nhận trước đó.` |
| `BOOKING_NOT_ACTIVE` | Đơn không còn ở trạng thái `HELD` (`CANCELLED`/`EXPIRED`) | `Đơn đặt vé #1 không còn hiệu lực.` |
| `HOLD_EXPIRED` | Quá hạn `held_until` hoặc ghế đã thuộc đơn khác | `Ghế B2 đã hết thời gian giữ chỗ.` |
| `DUPLICATE_TICKET` | Vi phạm `UNIQUE (showtime_id, seat_id)` (`23505`) | `Xung đột dữ liệu: cặp suất chiếu và ghế đã tồn tại.` |
| `DEADLOCK_DETECTED` | PostgreSQL báo deadlock (`40P01`) | `Hệ thống phát hiện xung đột khóa (deadlock), giao dịch đã được rollback.` |
| `LOCK_TIMEOUT` | Chờ khóa vượt `lock_timeout` (`55P03`) | `Quá thời gian chờ khóa dữ liệu, vui lòng thử lại.` |
| `SERIALIZATION_FAILURE` | Lỗi cô lập giao dịch (`40001`) | `Xung đột mức cô lập giao dịch, vui lòng thử lại.` |

---

## 4. Kết quả kiểm thử & So sánh hiệu năng với Pessimistic Locking

### Kết quả kiểm thử tự động (`benchmark_and_test.py`)
Tất cả **8/8 test case** đều đạt (`ALL TESTS PASSED`, **0 double-bookings**, **0 errors**):
- `test_happy_path_hold_and_confirm` — giữ 2 ghế (`version 1 -> 2`) và xác nhận (`version 2 -> 3`, `BOOKED`, `total_amount = 180000`).
- `test_multi_seat_rollback_on_conflict` — đặt 2 ghế trong đó ghế thứ 2 bị giữ: ghế 1 tự động rollback về `AVAILABLE`, `version = 1`, không sinh `booking` rác.
- `test_reverse_order_no_deadlock` — 2 luồng đặt `[2, 1]` và `[1, 2]` đồng thời: không deadlock nhờ sắp xếp `seat_id ASC`.
- `test_error_codes` — kiểm tra đầy đủ các mã lỗi (`INVALID_INPUT`, `USER_NOT_FOUND`, `SHOWTIME_NOT_FOUND`, `SEAT_NOT_FOUND`, `VERSION_CONFLICT`, `UNAUTHORIZED_BOOKING`, `BOOKING_ALREADY_CONFIRMED`, `SEAT_ALREADY_BOOKED`, `HOLD_EXPIRED`).
- `test_unique_constraint_duplicate_ticket` — xác minh `UNIQUE (showtime_id, seat_id)` chặn chèn trùng vé.
- `test_concurrent_single_seat_zero_double_booking` — 30 luồng × 3 lượt tranh 1 ghế cho cả Optimistic và Pessimistic: luôn chỉ đúng 1 người thành công, 29 xung đột, 0 double-booking.
- `test_concurrent_confirm_race` — 5 luồng xác nhận cùng 1 đơn giữ ghế: đúng 1 thành công, 4 nhận `BOOKING_ALREADY_CONFIRMED`.
- `test_reclaim_expired_hold_race` — 10 người giành lại ghế vừa hết hạn giữ trong khi chủ cũ cố xác nhận muộn: xác nhận muộn thất bại, đúng 1 người mới giữ được ghế.

### Bảng so sánh hiệu năng đo thực tế (PostgreSQL 16)

*(Mỗi kịch bản chạy 1 vòng warmup bỏ qua trước khi ghi nhận số liệu. Cột `Aborted` tách riêng các luồng hủy sớm khi kiểm tra điều kiện nghiệp vụ; cột `Conflicts` là số giao dịch bị từ chối do đụng ghế/khóa.)*

| Scenario | Mechanism | Success | Conflicts | Aborted | Errors | Double-Book | Avg (ms) | P95 (ms) | Max (ms) | Wall/round (ms) |
|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| A. Low contention (50 users -> 50 seats, 5 rounds) | Optimistic | 250 | 0 | 0 | 0 | 0 | 53.72 | 63.56 | 65.61 | 70.30 |
| A. Low contention (50 users -> 50 seats, 5 rounds) | Pessimistic | 250 | 0 | 0 | 0 | 0 | 29.17 | 34.66 | 36.89 | 43.79 |
| B. High contention (30 users -> 1 seat, 10 rounds) | Optimistic | 10 | 290 | 0 | 0 | 0 | 28.76 | 32.49 | 33.58 | 38.34 |
| B. High contention (30 users -> 1 seat, 10 rounds) | Pessimistic | 10 | 290 | 0 | 0 | 0 | 16.14 | 19.35 | 21.00 | 24.65 |
| C. High contention + 30ms check, 5 aborts (10 users -> 1 seat, 5 rounds) | Optimistic | 5 | 20 | 25 | 0 | 0 | 38.53 | 59.19 | 59.57 | 46.12 |
| C. High contention + 30ms check, 5 aborts (10 users -> 1 seat, 5 rounds) | Pessimistic | 5 | 40 | 5 | 0 | 0 | 65.61 | 135.54 | 136.03 | 75.31 |

### Nhận xét & Đánh đổi
- **Kịch bản A & B (0ms xử lý ngoài DB):** Pessimistic nhanh hơn ở đây vì chỉ tốn **1 round-trip** vào DB (khóa và cập nhật ngay), trong khi Optimistic phải tốn **2 round-trip** (`SELECT version` rồi mới gọi `hold_seats_optimistic`) và trên xung đột vẫn tạo/rollback subtransaction `bookings`.
- **Kịch bản C (có 30ms kiểm tra nghiệp vụ trước khi chốt, 5/10 luồng hủy sớm):** Optimistic vượt trội rõ rệt (**Avg 38.53 ms vs 65.61 ms**, **P95 59.19 ms vs 135.54 ms**, **Wall/round 46.12 ms vs 75.31 ms**). Lý do là Pessimistic giữ khóa `FOR UPDATE` trong lúc chạy bước kiểm tra 30ms rồi mới `ROLLBACK`, làm nghẽn toàn bộ các luồng khác (`40` conflicts so với `20`), còn Optimistic không giữ khóa DB trong lúc người dùng/ứng dụng kiểm tra dữ liệu.
- **Khi nào chọn cơ chế nào:** Dùng **Optimistic Locking** khi có thao tác đọc/hiển thị sơ đồ ghế hoặc kiểm tra logic ngoài DB trước khi xác nhận (giảm tắc nghẽn và tránh giữ lock qua thời gian chờ người dùng); dùng **Pessimistic Locking** cho giao dịch thuần DB cực ngắn trên ghế nóng mà không muốn client phải tải lại `version`.
- **Gợi ý mở rộng phía client:** Khi gặp `VERSION_CONFLICT` mà ghế vẫn `AVAILABLE`, ứng dụng có thể tự động đọc lại `version` mới và retry tối đa 1–2 lần kèm backoff + jitter ngắn.

---

## 5. Hướng dẫn chạy kiểm thử & benchmark

> [!WARNING]
> `01_temp_schema.sql` sẽ `DROP TABLE IF EXISTS ... CASCADE` 6 bảng mẫu. Luôn chạy trên một database test riêng (ví dụ `cinema_booking_test`), không chạy lên database có dữ liệu thật.

```powershell
# 1. Tạo database test (chạy một lần)
createdb -h 127.0.0.1 -p 5432 -U postgres cinema_booking_test

# 2. Cài driver Python (nếu chưa có psycopg)
pip install -r part4-optimistic-locking/requirements.txt

# 3. Chạy toàn bộ test + benchmark
$env:DATABASE_URL = "postgresql://postgres:<password>@127.0.0.1:5432/cinema_booking_test"
python part4-optimistic-locking/benchmark_and_test.py
```

---

## 6. Phối hợp & Ghép nối với các thành viên khác

- **Part 2 (Võ Quang Nhân):** Khi có script SQL chính thức, bỏ `01_temp_schema.sql`; nếu bảng `tickets` của Part 2 chưa có `held_until`, `version`, `updated_at`, chạy đoạn `ALTER TABLE` ở đầu `02_optimistic_locking.sql`.
- **Part 3 (Phạm Bá Minh Đức):** Thay `03_pessimistic_baseline.sql` bằng hàm/procedure Pessimistic chính thức của Part 3 để benchmark lại công bằng.
- **Part 5 (Cao Huyền Linh):** Giao diện dùng 3 trạng thái `AVAILABLE` / `HELD` / `BOOKED` từ `tickets.status`, hiển thị `message` tiếng Việt trả về từ hàm khi có lỗi, và gợi ý tải lại sơ đồ ghế khi gặp `VERSION_CONFLICT`.
- **Part 6 (Nguyễn Nhật Huy):** Có thể gọi trực tiếp `hold_seats_optimistic`, `confirm_booking_optimistic`, `release_expired_holds` hoặc tái sử dụng khung test đa luồng trong `benchmark_and_test.py` để kiểm chứng 0 double-booking.
