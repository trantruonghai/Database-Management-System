# CineLock — Ứng dụng Web Đặt Vé Xem Phim

Ứng dụng web đặt vé xem phim hoàn chỉnh chạy bằng **Python 3 (chỉ thư viện chuẩn, không cần `pip install`)** + **PostgreSQL**, tích hợp trực tiếp:
- Schema & dữ liệu mẫu: `../part2_sql_scripts/{schema,seed}.sql`
- Khóa bi quan (Pessimistic Locking): `../part3-pessimistic-locking/01_pessimistic_locking.sql`
- Khóa lạc quan (Optimistic Locking): `../part4-optimistic-locking/02_optimistic_locking.sql`

## Chạy nhanh

```powershell
$env:PGPASSWORD = "yourpassword"
py demo/app.py                 # mở http://localhost:8000
py demo/smoke_test.py          # chạy kiểm thử tự động toàn luồng
```

### Tài khoản dùng thử sẵn
- `user1@example.com` / `123456`
- `user2@example.com` / `123456` *(tất cả `user1..user50@example.com` đều dùng mật khẩu `123456`)*
- Hoặc bấm **Đăng ký** để tạo tài khoản mới.

## Các màn hình chính

1. **Đặt vé — Phim & Lịch chiếu:** Hiển thị danh sách phim, thời lượng, phân loại độ tuổi, giá vé, số ghế trống thực tế theo từng suất chiếu.
2. **Chọn ghế & Thanh toán:** Chọn tối đa 8 ghế trên sơ đồ phòng chiếu co giãn không tràn khung; chuyển đổi linh hoạt giữa `Optimistic (version)` và `Pessimistic (FOR UPDATE)`. Giữ ghế 5 phút có đồng hồ đếm ngược (tự phục hồi khi tải lại trang), chọn phương thức thanh toán mô phỏng (`QR Ngân hàng`, `Ví MoMo`, `Thẻ nội địa`), xuất vé điện tử.
3. **Vé của tôi:** Xem lịch sử đơn `Đang giữ`, `Đã xác nhận`, `Đã hủy`, `Hết hạn`; thanh toán tiếp hoặc hủy giữ chỗ.
4. **Demo tranh chấp:** Mô phỏng 2–20 người dùng cùng bấm đặt 1 ghế theo 4 chế độ (`baseline`, `pessimistic`, `repeatable` retry `40001`, `optimistic`) và nút **Reset dữ liệu mẫu**.

## Biến môi trường

| Biến | Mặc định | Ý nghĩa |
| --- | --- | --- |
| `PGHOST`, `PGPORT` | `127.0.0.1`, `5432` | Địa chỉ PostgreSQL |
| `PGUSER`, `PGPASSWORD` | `postgres`, rỗng | Tài khoản DB |
| `PGDATABASE` | `cinema_booking_app` | Tự tạo nếu chưa có; **dữ liệu được giữ nguyên qua các lần khởi động lại** cho tới khi bấm Reset |
| `HOST`, `PORT` | `127.0.0.1`, `8000` | Địa chỉ web server |
| `HOLD_SECONDS` | `300` | Thời gian giữ ghế (giây) |
| `RACE_DELAY` | `0.2` | Độ trễ mô phỏng tranh chấp (giây) |
| `SESSION_SECRET` | ngẫu nhiên mỗi lần chạy | Khóa ký cookie phiên đăng nhập |
| `SQL_DIR` | `../part2_sql_scripts` | Thư mục chứa `schema.sql` và `seed.sql` |

## Lưu ý
- Thanh toán ở bước xác nhận là **thanh toán mô phỏng** (chưa nối cổng thanh toán thật).
- `pgwire.py` không hỗ trợ SSL nên chỉ dùng cho PostgreSQL cục bộ/nội bộ.
