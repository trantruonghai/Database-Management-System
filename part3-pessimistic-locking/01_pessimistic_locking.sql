-- Concurrency Control: Pessimistic Locking
-- shortcut: depends on ../part4-optimistic-locking/01_temp_schema.sql until the main schema SQL is merged.
--
-- Isolation & deadlock settings:
--   * SET TRANSACTION ISOLATION LEVEL must be issued by the caller right after BEGIN
--     (recommended default: READ COMMITTED; REPEATABLE READ raises 40001 on concurrent updates).
--   * deadlock_timeout is a server/superuser setting (default 1s in PostgreSQL).

DROP FUNCTION IF EXISTS hold_seats_pessimistic(INT, INT, INT[], INT);

CREATE OR REPLACE FUNCTION hold_seats_pessimistic(
    p_user_id         INT,
    p_showtime_id     INT,
    p_seat_ids        INT[],
    p_hold_seconds    INT DEFAULT 300,
    p_lock_mode       TEXT DEFAULT 'WAIT',
    p_lock_timeout_ms INT DEFAULT 3000
)
RETURNS TABLE (
    success      BOOLEAN,
    error_code   TEXT,
    message      TEXT,
    booking_id   INT,
    new_versions INT[]
)
LANGUAGE plpgsql
AS $$
DECLARE
    v_mode           TEXT := UPPER(COALESCE(p_lock_mode, 'WAIT'));
    v_now            TIMESTAMPTZ;
    v_booking_id     INT;
    v_total          NUMERIC(10, 2) := 0;
    v_price          NUMERIC(10, 2);
    v_new_ver        INT;
    v_versions       INT[];
    v_rec            RECORD;
    v_cur_status     TEXT;
    v_cur_held_until TIMESTAMPTZ;
    v_seat_num       TEXT;
    v_err_code       TEXT;
    v_err_msg        TEXT;
BEGIN
    IF p_user_id IS NULL OR p_showtime_id IS NULL
       OR p_seat_ids IS NULL
       OR COALESCE(array_length(p_seat_ids, 1), 0) = 0
       OR p_hold_seconds IS NULL OR p_hold_seconds <= 0
       OR v_mode NOT IN ('WAIT', 'NOWAIT')
       OR p_lock_timeout_ms IS NULL OR p_lock_timeout_ms <= 0 THEN
        RETURN QUERY SELECT FALSE, 'INVALID_INPUT', 'Tham số đầu vào, chế độ khóa hoặc thời gian giữ ghế không hợp lệ.', NULL::INT, NULL::INT[];
        RETURN;
    END IF;

    IF (SELECT COUNT(DISTINCT s) FROM unnest(p_seat_ids) AS s) <> array_length(p_seat_ids, 1) THEN
        RETURN QUERY SELECT FALSE, 'INVALID_INPUT', 'Danh sách ghế có mã ghế bị trùng lặp.', NULL::INT, NULL::INT[];
        RETURN;
    END IF;

    IF NOT EXISTS (SELECT 1 FROM users u WHERE u.user_id = p_user_id) THEN
        RETURN QUERY SELECT FALSE, 'USER_NOT_FOUND', format('Không tìm thấy người dùng #%s.', p_user_id), NULL::INT, NULL::INT[];
        RETURN;
    END IF;

    IF NOT EXISTS (SELECT 1 FROM showtimes sh WHERE sh.showtime_id = p_showtime_id) THEN
        RETURN QUERY SELECT FALSE, 'SHOWTIME_NOT_FOUND', format('Không tìm thấy suất chiếu #%s.', p_showtime_id), NULL::INT, NULL::INT[];
        RETURN;
    END IF;

    v_versions := array_fill(0, ARRAY[array_length(p_seat_ids, 1)]);

    -- NOTE: FOR UPDATE OF t locks only tickets rows (never shared seats rows) and holds until outer COMMIT/ROLLBACK.
    BEGIN
        IF v_mode = 'WAIT' THEN
            PERFORM set_config('lock_timeout', p_lock_timeout_ms::TEXT, true);
        END IF;

        -- Canonical seat_id ASC ordering prevents circular wait / deadlocks across multi-seat requests.
        FOR v_rec IN
            SELECT u.idx, u.seat_id
            FROM unnest(p_seat_ids) WITH ORDINALITY AS u(seat_id, idx)
            ORDER BY u.seat_id ASC
        LOOP
            IF v_mode = 'NOWAIT' THEN
                SELECT t.status, t.held_until, t.price, s.seat_number
                INTO v_cur_status, v_cur_held_until, v_price, v_seat_num
                FROM tickets t
                JOIN seats s ON s.seat_id = t.seat_id
                WHERE t.showtime_id = p_showtime_id
                  AND t.seat_id     = v_rec.seat_id
                FOR UPDATE OF t NOWAIT;
            ELSE
                SELECT t.status, t.held_until, t.price, s.seat_number
                INTO v_cur_status, v_cur_held_until, v_price, v_seat_num
                FROM tickets t
                JOIN seats s ON s.seat_id = t.seat_id
                WHERE t.showtime_id = p_showtime_id
                  AND t.seat_id     = v_rec.seat_id
                FOR UPDATE OF t;
            END IF;

            v_now := clock_timestamp();

            IF NOT FOUND THEN
                RAISE EXCEPTION USING
                    MESSAGE = 'SEAT_NOT_FOUND',
                    DETAIL  = format('Ghế #%s không tồn tại trong suất chiếu #%s.', v_rec.seat_id, p_showtime_id);
            ELSIF v_cur_status = 'BOOKED' THEN
                RAISE EXCEPTION USING
                    MESSAGE = 'SEAT_ALREADY_BOOKED',
                    DETAIL  = format('Ghế %s đã được đặt thành công trước đó.', v_seat_num);
            ELSIF v_cur_status = 'HELD' AND v_cur_held_until > v_now THEN
                RAISE EXCEPTION USING
                    MESSAGE = 'SEAT_ALREADY_HELD',
                    DETAIL  = format('Ghế %s đang được người khác giữ đến %s.', v_seat_num, to_char(v_cur_held_until, 'HH24:MI:SS'));
            END IF;

            v_total := v_total + v_price;
        END LOOP;

        v_now := clock_timestamp();

        INSERT INTO bookings (user_id, showtime_id, status, total_amount, created_at, updated_at)
        VALUES (p_user_id, p_showtime_id, 'HELD', v_total, v_now, v_now)
        RETURNING bookings.booking_id INTO v_booking_id;

        FOR v_rec IN
            SELECT u.idx, u.seat_id
            FROM unnest(p_seat_ids) WITH ORDINALITY AS u(seat_id, idx)
            ORDER BY u.seat_id ASC
        LOOP
            UPDATE tickets t
            SET status     = 'HELD',
                booking_id = v_booking_id,
                held_until = v_now + make_interval(secs => p_hold_seconds),
                version    = t.version + 1,
                updated_at = v_now
            WHERE t.showtime_id = p_showtime_id
              AND t.seat_id     = v_rec.seat_id
            RETURNING t.version INTO v_new_ver;

            v_versions[v_rec.idx] := v_new_ver;
        END LOOP;

        RETURN QUERY SELECT TRUE, NULL::TEXT, 'Giữ ghế thành công (Pessimistic).'::TEXT, v_booking_id, v_versions;
    EXCEPTION
        WHEN raise_exception THEN
            GET STACKED DIAGNOSTICS
                v_err_code = MESSAGE_TEXT,
                v_err_msg  = PG_EXCEPTION_DETAIL;
            RETURN QUERY SELECT FALSE, v_err_code, v_err_msg, NULL::INT, NULL::INT[];
        WHEN lock_not_available THEN
            IF v_mode = 'NOWAIT' THEN
                RETURN QUERY SELECT FALSE, 'LOCK_NOT_AVAILABLE', 'Ghế đang bị giao dịch khác khóa (chế độ NOWAIT), vui lòng thử lại.', NULL::INT, NULL::INT[];
            ELSE
                RETURN QUERY SELECT FALSE, 'LOCK_TIMEOUT', 'Quá thời gian chờ khóa dữ liệu (lock_timeout), vui lòng thử lại.', NULL::INT, NULL::INT[];
            END IF;
        WHEN deadlock_detected THEN
            RETURN QUERY SELECT FALSE, 'DEADLOCK_DETECTED', 'Hệ thống phát hiện xung đột khóa (deadlock), giao dịch đã được rollback.', NULL::INT, NULL::INT[];
        WHEN serialization_failure THEN
            RETURN QUERY SELECT FALSE, 'SERIALIZATION_FAILURE', 'Xung đột mức cô lập giao dịch, vui lòng thử lại.', NULL::INT, NULL::INT[];
        WHEN unique_violation THEN
            RETURN QUERY SELECT FALSE, 'DUPLICATE_TICKET', 'Xung đột dữ liệu: cặp suất chiếu và ghế đã tồn tại.', NULL::INT, NULL::INT[];
        WHEN OTHERS THEN
            RETURN QUERY SELECT FALSE, 'INTERNAL_ERROR', format('Lỗi hệ thống ngoài dự kiến: %s', SQLERRM), NULL::INT, NULL::INT[];
    END;
END;
$$;


CREATE OR REPLACE FUNCTION confirm_booking_pessimistic(
    p_booking_id      INT,
    p_user_id         INT,
    p_lock_mode       TEXT DEFAULT 'WAIT',
    p_lock_timeout_ms INT DEFAULT 3000
)
RETURNS TABLE (
    success    BOOLEAN,
    error_code TEXT,
    message    TEXT
)
LANGUAGE plpgsql
AS $$
DECLARE
    v_mode           TEXT := UPPER(COALESCE(p_lock_mode, 'WAIT'));
    v_now            TIMESTAMPTZ;
    v_booking_user   INT;
    v_booking_status TEXT;
    v_booking_total  NUMERIC(10, 2);
    v_count          INT := 0;
    v_sum_price      NUMERIC(10, 2) := 0;
    v_rec            RECORD;
    v_err_code       TEXT;
    v_err_msg        TEXT;
BEGIN
    IF p_booking_id IS NULL OR p_user_id IS NULL
       OR v_mode NOT IN ('WAIT', 'NOWAIT')
       OR p_lock_timeout_ms IS NULL OR p_lock_timeout_ms <= 0 THEN
        RETURN QUERY SELECT FALSE, 'INVALID_INPUT', 'Thông tin đơn đặt vé hoặc chế độ khóa không hợp lệ.';
        RETURN;
    END IF;

    -- Global lock hierarchy: bookings -> tickets ORDER BY seat_id ASC.
    BEGIN
        IF v_mode = 'WAIT' THEN
            PERFORM set_config('lock_timeout', p_lock_timeout_ms::TEXT, true);
        END IF;

        IF v_mode = 'NOWAIT' THEN
            SELECT b.user_id, b.status, b.total_amount
            INTO v_booking_user, v_booking_status, v_booking_total
            FROM bookings b
            WHERE b.booking_id = p_booking_id
            FOR UPDATE OF b NOWAIT;
        ELSE
            SELECT b.user_id, b.status, b.total_amount
            INTO v_booking_user, v_booking_status, v_booking_total
            FROM bookings b
            WHERE b.booking_id = p_booking_id
            FOR UPDATE OF b;
        END IF;

        IF NOT FOUND THEN
            RAISE EXCEPTION USING
                MESSAGE = 'BOOKING_NOT_FOUND',
                DETAIL  = format('Không tìm thấy đơn giữ ghế #%s.', p_booking_id);
        ELSIF v_booking_user <> p_user_id THEN
            RAISE EXCEPTION USING
                MESSAGE = 'UNAUTHORIZED_BOOKING',
                DETAIL  = format('Người dùng #%s không có quyền xác nhận đơn #%s.', p_user_id, p_booking_id);
        ELSIF v_booking_status = 'CONFIRMED' THEN
            RAISE EXCEPTION USING
                MESSAGE = 'BOOKING_ALREADY_CONFIRMED',
                DETAIL  = format('Đơn đặt vé #%s đã được xác nhận trước đó.', p_booking_id);
        ELSIF v_booking_status <> 'HELD' THEN
            RAISE EXCEPTION USING
                MESSAGE = 'BOOKING_NOT_ACTIVE',
                DETAIL  = format('Đơn đặt vé #%s không còn hiệu lực (trạng thái: %s).', p_booking_id, v_booking_status);
        END IF;

        IF v_mode = 'NOWAIT' THEN
            PERFORM 1
            FROM tickets t
            WHERE t.booking_id = p_booking_id
            ORDER BY t.seat_id ASC
            FOR UPDATE OF t NOWAIT;
        ELSE
            PERFORM 1
            FROM tickets t
            WHERE t.booking_id = p_booking_id
            ORDER BY t.seat_id ASC
            FOR UPDATE OF t;
        END IF;

        v_now := clock_timestamp();

        FOR v_rec IN
            SELECT t.status, t.held_until, t.price, s.seat_number
            FROM tickets t
            JOIN seats s ON s.seat_id = t.seat_id
            WHERE t.booking_id = p_booking_id
            ORDER BY t.seat_id ASC
        LOOP
            IF v_rec.status = 'BOOKED' THEN
                RAISE EXCEPTION USING
                    MESSAGE = 'BOOKING_ALREADY_CONFIRMED',
                    DETAIL  = format('Ghế %s đã được xác nhận đặt vé trước đó.', v_rec.seat_number);
            ELSIF v_rec.status <> 'HELD' THEN
                RAISE EXCEPTION USING
                    MESSAGE = 'BOOKING_NOT_ACTIVE',
                    DETAIL  = format('Ghế %s không còn ở trạng thái giữ chỗ (hiện tại: %s).', v_rec.seat_number, v_rec.status);
            ELSIF v_rec.held_until <= v_now THEN
                RAISE EXCEPTION USING
                    MESSAGE = 'HOLD_EXPIRED',
                    DETAIL  = format('Ghế %s đã hết thời gian giữ chỗ (%s).', v_rec.seat_number, to_char(v_rec.held_until, 'HH24:MI:SS'));
            END IF;

            v_count := v_count + 1;
            v_sum_price := v_sum_price + v_rec.price;
        END LOOP;

        IF v_count = 0 OR v_sum_price <> v_booking_total THEN
            RAISE EXCEPTION USING
                MESSAGE = 'HOLD_EXPIRED',
                DETAIL  = format('Đơn giữ ghế #%s đã hết hạn hoặc có ghế đã được giao dịch khác lấy lại.', p_booking_id);
        END IF;

        UPDATE tickets t
        SET status     = 'BOOKED',
            held_until = NULL,
            version    = t.version + 1,
            updated_at = v_now
        WHERE t.booking_id = p_booking_id;

        UPDATE bookings b
        SET status     = 'CONFIRMED',
            updated_at = v_now
        WHERE b.booking_id = p_booking_id;

        RETURN QUERY SELECT TRUE, NULL::TEXT, 'Xác nhận đặt vé thành công (Pessimistic).'::TEXT;
    EXCEPTION
        WHEN raise_exception THEN
            GET STACKED DIAGNOSTICS
                v_err_code = MESSAGE_TEXT,
                v_err_msg  = PG_EXCEPTION_DETAIL;
            RETURN QUERY SELECT FALSE, v_err_code, v_err_msg;
        WHEN lock_not_available THEN
            IF v_mode = 'NOWAIT' THEN
                RETURN QUERY SELECT FALSE, 'LOCK_NOT_AVAILABLE', 'Đơn hoặc ghế đang bị giao dịch khác khóa (chế độ NOWAIT), vui lòng thử lại.';
            ELSE
                RETURN QUERY SELECT FALSE, 'LOCK_TIMEOUT', 'Quá thời gian chờ khóa dữ liệu (lock_timeout), vui lòng thử lại.';
            END IF;
        WHEN deadlock_detected THEN
            RETURN QUERY SELECT FALSE, 'DEADLOCK_DETECTED', 'Hệ thống phát hiện xung đột khóa (deadlock), giao dịch đã được rollback.';
        WHEN serialization_failure THEN
            RETURN QUERY SELECT FALSE, 'SERIALIZATION_FAILURE', 'Xung đột mức cô lập giao dịch, vui lòng thử lại.';
        WHEN unique_violation THEN
            RETURN QUERY SELECT FALSE, 'DUPLICATE_TICKET', 'Xung đột dữ liệu: vé cho suất chiếu và ghế này đã tồn tại.';
        WHEN OTHERS THEN
            RETURN QUERY SELECT FALSE, 'INTERNAL_ERROR', format('Lỗi hệ thống ngoài dự kiến: %s', SQLERRM);
    END;
END;
$$;


CREATE OR REPLACE FUNCTION cancel_booking_pessimistic(
    p_booking_id      INT,
    p_user_id         INT,
    p_lock_mode       TEXT DEFAULT 'WAIT',
    p_lock_timeout_ms INT DEFAULT 3000
)
RETURNS TABLE (
    success    BOOLEAN,
    error_code TEXT,
    message    TEXT
)
LANGUAGE plpgsql
AS $$
DECLARE
    v_mode           TEXT := UPPER(COALESCE(p_lock_mode, 'WAIT'));
    v_now            TIMESTAMPTZ;
    v_booking_user   INT;
    v_booking_status TEXT;
    v_err_code       TEXT;
    v_err_msg        TEXT;
BEGIN
    IF p_booking_id IS NULL OR p_user_id IS NULL
       OR v_mode NOT IN ('WAIT', 'NOWAIT')
       OR p_lock_timeout_ms IS NULL OR p_lock_timeout_ms <= 0 THEN
        RETURN QUERY SELECT FALSE, 'INVALID_INPUT', 'Thông tin hủy đơn hoặc chế độ khóa không hợp lệ.';
        RETURN;
    END IF;

    BEGIN
        IF v_mode = 'WAIT' THEN
            PERFORM set_config('lock_timeout', p_lock_timeout_ms::TEXT, true);
        END IF;

        IF v_mode = 'NOWAIT' THEN
            SELECT b.user_id, b.status
            INTO v_booking_user, v_booking_status
            FROM bookings b
            WHERE b.booking_id = p_booking_id
            FOR UPDATE OF b NOWAIT;
        ELSE
            SELECT b.user_id, b.status
            INTO v_booking_user, v_booking_status
            FROM bookings b
            WHERE b.booking_id = p_booking_id
            FOR UPDATE OF b;
        END IF;

        IF NOT FOUND THEN
            RAISE EXCEPTION USING
                MESSAGE = 'BOOKING_NOT_FOUND',
                DETAIL  = format('Không tìm thấy đơn giữ ghế #%s.', p_booking_id);
        ELSIF v_booking_user <> p_user_id THEN
            RAISE EXCEPTION USING
                MESSAGE = 'UNAUTHORIZED_BOOKING',
                DETAIL  = format('Người dùng #%s không có quyền hủy đơn #%s.', p_user_id, p_booking_id);
        ELSIF v_booking_status = 'CONFIRMED' THEN
            RAISE EXCEPTION USING
                MESSAGE = 'BOOKING_ALREADY_CONFIRMED',
                DETAIL  = format('Đơn đặt vé #%s đã xác nhận, không thể hủy giữ chỗ.', p_booking_id);
        ELSIF v_booking_status <> 'HELD' THEN
            RAISE EXCEPTION USING
                MESSAGE = 'BOOKING_NOT_ACTIVE',
                DETAIL  = format('Đơn đặt vé #%s không còn ở trạng thái giữ chỗ (trạng thái: %s).', p_booking_id, v_booking_status);
        END IF;

        IF v_mode = 'NOWAIT' THEN
            PERFORM 1
            FROM tickets t
            WHERE t.booking_id = p_booking_id
            ORDER BY t.seat_id ASC
            FOR UPDATE OF t NOWAIT;
        ELSE
            PERFORM 1
            FROM tickets t
            WHERE t.booking_id = p_booking_id
            ORDER BY t.seat_id ASC
            FOR UPDATE OF t;
        END IF;

        v_now := clock_timestamp();

        UPDATE tickets t
        SET status     = 'AVAILABLE',
            booking_id = NULL,
            held_until = NULL,
            version    = t.version + 1,
            updated_at = v_now
        WHERE t.booking_id = p_booking_id
          AND t.status     = 'HELD';

        UPDATE bookings b
        SET status     = 'CANCELLED',
            updated_at = v_now
        WHERE b.booking_id = p_booking_id;

        RETURN QUERY SELECT TRUE, NULL::TEXT, 'Hủy giữ ghế thành công.'::TEXT;
    EXCEPTION
        WHEN raise_exception THEN
            GET STACKED DIAGNOSTICS
                v_err_code = MESSAGE_TEXT,
                v_err_msg  = PG_EXCEPTION_DETAIL;
            RETURN QUERY SELECT FALSE, v_err_code, v_err_msg;
        WHEN lock_not_available THEN
            IF v_mode = 'NOWAIT' THEN
                RETURN QUERY SELECT FALSE, 'LOCK_NOT_AVAILABLE', 'Đơn hoặc ghế đang bị giao dịch khác khóa (chế độ NOWAIT), vui lòng thử lại.';
            ELSE
                RETURN QUERY SELECT FALSE, 'LOCK_TIMEOUT', 'Quá thời gian chờ khóa dữ liệu (lock_timeout), vui lòng thử lại.';
            END IF;
        WHEN deadlock_detected THEN
            RETURN QUERY SELECT FALSE, 'DEADLOCK_DETECTED', 'Hệ thống phát hiện xung đột khóa (deadlock), giao dịch đã được rollback.';
        WHEN serialization_failure THEN
            RETURN QUERY SELECT FALSE, 'SERIALIZATION_FAILURE', 'Xung đột mức cô lập giao dịch, vui lòng thử lại.';
        WHEN unique_violation THEN
            RETURN QUERY SELECT FALSE, 'DUPLICATE_TICKET', 'Xung đột dữ liệu: vé cho suất chiếu và ghế này đã tồn tại.';
        WHEN OTHERS THEN
            RETURN QUERY SELECT FALSE, 'INTERNAL_ERROR', format('Lỗi hệ thống ngoài dự kiến: %s', SQLERRM);
    END;
END;
$$;

-- Manual 2-session examples in psql:
-- (a) Standard 1-transaction hold + confirm under READ COMMITTED:
--   Session A: BEGIN ISOLATION LEVEL READ COMMITTED;
--              SELECT * FROM hold_seats_pessimistic(1, 1, ARRAY[1, 2], 300, 'WAIT', 3000);
--   Session B: BEGIN ISOLATION LEVEL READ COMMITTED;
--              SELECT * FROM hold_seats_pessimistic(2, 1, ARRAY[1], 300, 'WAIT', 3000); -- blocks until A commits/rolls back
--   Session A: SELECT * FROM confirm_booking_pessimistic(1, 1); COMMIT;
--              -> Session B unblocks and receives SEAT_ALREADY_BOOKED (under REPEATABLE READ -> SERIALIZATION_FAILURE 40001).
-- (b) Opposite-order deadlock demo (bypassing hold_seats_pessimistic's canonical ordering):
--   Session A: BEGIN; SELECT ticket_id FROM tickets WHERE showtime_id=1 AND seat_id=1 FOR UPDATE;
--   Session B: BEGIN; SELECT ticket_id FROM tickets WHERE showtime_id=1 AND seat_id=2 FOR UPDATE;
--   Session A: SELECT ticket_id FROM tickets WHERE showtime_id=1 AND seat_id=2 FOR UPDATE; -- waits on B
--   Session B: SELECT ticket_id FROM tickets WHERE showtime_id=1 AND seat_id=1 FOR UPDATE; -- PostgreSQL aborts one with 40P01
