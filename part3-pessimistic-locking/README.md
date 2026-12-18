# Concurrency Control: Pessimistic Locking

- **Đề tài:** Cinema Ticket Booking System (Hệ thống đặt vé xem phim)
- **Hệ quản trị CSDL:** PostgreSQL 16

---

## 1. Danh sách tệp & Schema dùng chung

| Tệp | Mục đích |
|---|---|
| `01_pessimistic_locking.sql` | Cài đặt Pessimistic Locking (`hold_seats_pessimistic`, `confirm_booking_pessimistic`, `cancel_booking_pessimistic`) với `SELECT ... FOR UPDATE OF t`, `WAIT`/`NOWAIT`, xử lý timeout/deadlock |
| `test_and_demo_pessimistic.py` | Script Python kiểm thử 10 kịch bản (khóa liên suất chiếu, `NOWAIT`/`lock_timeout`, `READ COMMITTED` vs `REPEATABLE READ`, phát hiện & retry deadlock `40P01`, 0 double-booking) |
| `../part4-optimistic-locking/01_temp_schema.sql` | Schema tạm 6 bảng dùng chung *(thay bằng schema chính thức khi tích hợp)* |
| `../part4-optimistic-locking/requirements.txt` | Thư viện Python cần thiết (`psycopg[binary]>=3.1`) |

---

## 2. Thiết kế Pessimistic Locking

- **Khóa đúng bảng cần ghi (`FOR UPDATE OF t`):** Khi `JOIN seats s ON s.seat_id = t.seat_id`, dùng `FOR UPDATE OF t` để chỉ khóa dòng trên `tickets` của suất chiếu đang xét, không khóa nhầm dòng `seats` dùng chung giữa các suất chiếu khác nhau.
- **Hai chế độ chờ khóa (`p_lock_mode`):**
  - `'WAIT'` (mặc định): chờ tối đa `p_lock_timeout_ms` (mặc định `3000 ms`) thông qua `set_config('lock_timeout', ..., true)`; quá hạn trả mã `LOCK_TIMEOUT`.
  - `'NOWAIT'`: thất bại tức thì nếu ghế đang bị giao dịch khác giữ khóa, trả mã `LOCK_NOT_AVAILABLE` (không dùng `SKIP LOCKED` vì người dùng tự chọn đúng ghế cụ thể).
- **Quy trình đặt vé trong 1 hoặc 2 bước:** Có thể giữ ghế rồi xác nhận riêng, hoặc giữ + xác nhận trong cùng 1 transaction (`BEGIN; SELECT * FROM hold_seats_pessimistic(...); SELECT * FROM confirm_booking_pessimistic(...); COMMIT;`), đồng thời vẫn tăng `version = version + 1` để đồng bộ với cơ chế Optimistic Locking.

---

## 3. Cấu hình Isolation Level

Trong PostgreSQL, `SET TRANSACTION ISOLATION LEVEL ...` phải được phía gọi đặt ngay khi `BEGIN` (không thể đổi bên trong hàm PL/pgSQL sau khi câu lệnh đã chạy).

| Mức cô lập | Hành vi khi 2 giao dịch tranh 1 ghế (`FOR UPDATE`) | Phù hợp cho đặt vé? |
|---|---|---|
| `READ UNCOMMITTED` | Trong PostgreSQL ánh xạ về `READ COMMITTED` (không có dirty read) | Không khác `READ COMMITTED` |
| **`READ COMMITTED` *(mặc định)*** | T2 chờ T1 commit xong rồi đọc lại bản ghi mới nhất → nhận `SEAT_ALREADY_HELD` / `SEAT_ALREADY_BOOKED` | **Khuyên dùng** — an toàn với `FOR UPDATE`, không bắt lỗi `40001` giả |
| `REPEATABLE READ` | T2 giữ snapshot cũ → khi T1 commit trước, T2 wake up bị abort với `SQLSTATE 40001` (`SERIALIZATION_FAILURE`) | Dùng khi cần đọc nhất quán nhiều bước, client phải retry `40001` |
| `SERIALIZABLE` | Tương tự `REPEATABLE READ` nhưng kiểm tra thêm xung đột đọc-ghi (`SIREAD`) | Dư thừa chi phí khi đã khóa bi quan `FOR UPDATE` |

---

## 4. Phòng tránh & Phát hiện Deadlock

- **Phòng tránh (Deadlock Prevention):**
  1. **Sắp xếp khóa theo thứ tự chuẩn (`seat_id ASC`):** Luôn khóa ghế theo `ORDER BY seat_id ASC` nên đặt `[2, 1]` và `[1, 2]` không thể tạo chu trình chờ vòng.
  2. **Phân cấp khóa toàn cục (`bookings -> tickets`):** Cả `confirm_booking_pessimistic` và `cancel_booking_pessimistic` luôn khóa `bookings` trước rồi mới khóa `tickets ORDER BY seat_id ASC`, còn `hold_seats_pessimistic` chỉ khóa `tickets` rồi chèn `bookings` mới nên không bao giờ khóa chéo.
  3. **Giới hạn thời gian chờ (`lock_timeout` / `NOWAIT`):** Ngăn treo kết nối vô thời hạn khi lưu lượng cao.
- **Phát hiện & Khôi phục (Deadlock Detection & Recovery):**
  - PostgreSQL kiểm tra đồ thị chờ khóa sau `deadlock_timeout` (cấu hình cấp server/superuser, mặc định `1s`), chọn 1 giao dịch làm nạn nhân và báo `SQLSTATE 40P01` (`DEADLOCK_DETECTED`).
  - Trong PL/pgSQL, khối `EXCEPTION` tự động rollback toàn bộ thay đổi dở dang; phía ứng dụng dùng `run_with_deadlock_retry` để `ROLLBACK` và thử lại kèm exponential backoff.

---

## 5. Kết quả kiểm thử tự động (`test_and_demo_pessimistic.py`)

Chạy thực tế trên **PostgreSQL 16** — **10/10 test case đạt (`ALL PART 3 TESTS PASSED`)**, **0 double-bookings**:
- `test_hold_confirm_and_cancel_lifecycle` — giữ `[1, 2]` → xác nhận (`BOOKED`, `CONFIRMED`, `version=3`); giữ `[3, 4]` → hủy (`AVAILABLE`, `CANCELLED`, `version=3`).
- `test_cross_showtime_no_false_locking` — suất chiếu 1 khóa ghế `A1`, suất chiếu 3 vẫn đặt được `A1` ở chế độ `NOWAIT` ngay lập tức (chứng minh `FOR UPDATE OF t` không khóa nhầm bảng `seats`).
- `test_lock_mode_nowait_and_timeout` — `NOWAIT` trả `LOCK_NOT_AVAILABLE` tức thì (`< 0.5s`); `WAIT` với `lock_timeout_ms=250` trả `LOCK_TIMEOUT` sau ~`0.25s`.
- `test_multi_seat_rollback_and_errors` — xung đột ghế thứ 2 tự rollback ghế 1 và không sinh `booking` rác; kiểm tra đủ `INVALID_INPUT`, `USER_NOT_FOUND`, `SHOWTIME_NOT_FOUND`, `SEAT_NOT_FOUND`, `UNAUTHORIZED_BOOKING`, `BOOKING_ALREADY_CONFIRMED`, `HOLD_EXPIRED`.
- `test_isolation_read_committed_vs_repeatable_read` — xác minh `READ COMMITTED` nhận `SEAT_ALREADY_HELD` sau khi T1 commit, còn `REPEATABLE READ` nhận `SERIALIZATION_FAILURE` (`40001`).
- `test_deadlock_detection_and_retry_recovery` — tạo deadlock ngược thứ tự giữa 2 phiên (`deadlock_timeout = 100ms`), PostgreSQL phát hiện và ngắt `40P01` trong **`116.9 ms`**; `run_with_deadlock_retry` rollback và retry thành công ở lần thử thứ 2.
- `test_deadlock_prevention_canonical_order` — 20 lượt đa luồng đặt chéo thứ tự (`2` luồng × 10 lượt và `4` luồng × 10 lượt): **0 deadlock**, 0 double-booking.
- `test_concurrent_single_seat_zero_double_booking` — 30 luồng × 3 lượt tranh 1 ghế: luôn đúng 1 thành công, 29 xung đột, 0 double-booking.
- `test_concurrent_confirm_race` — 5 luồng xác nhận cùng 1 đơn giữ ghế: đúng 1 thành công, 4 nhận `BOOKING_ALREADY_CONFIRMED`.
- `test_hold_vs_confirm_expired_race` — xác nhận muộn sau hết hạn bị từ chối `HOLD_EXPIRED`, đúng 1 người mới giành lại được ghế.

---

## 6. Hướng dẫn chạy kiểm thử

> [!WARNING]
> `../part4-optimistic-locking/01_temp_schema.sql` sẽ `DROP TABLE IF EXISTS ... CASCADE` 6 bảng mẫu. Luôn chạy trên database test riêng.

```powershell
createdb -h 127.0.0.1 -p 5432 -U postgres cinema_booking_test
pip install -r part4-optimistic-locking/requirements.txt

$env:DATABASE_URL = "postgresql://postgres:<password>@127.0.0.1:5432/cinema_booking_test"
python part3-pessimistic-locking/test_and_demo_pessimistic.py
```
