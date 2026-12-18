-- Part 4: Concurrency Control (Optimistic Locking) & Error Handling
-- Author: Quan Nguyen Trong Tai (035206009787)
--
-- Integration snippet for Part 2 schema (uncomment if Part 2 tickets table lacks these columns):
-- ALTER TABLE tickets
--     ADD COLUMN IF NOT EXISTS held_until TIMESTAMPTZ,
--     ADD COLUMN IF NOT EXISTS version    INT NOT NULL DEFAULT 1 CHECK (version >= 1),
--     ADD COLUMN IF NOT EXISTS updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW();

CREATE OR REPLACE FUNCTION hold_seats_optimistic(
    p_user_id           INT,
    p_showtime_id       INT,
    p_seat_ids          INT[],
    p_expected_versions INT[],
    p_hold_seconds      INT DEFAULT 300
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
    v_now            TIMESTAMPTZ := clock_timestamp();
    v_booking_id     INT;
    v_total          NUMERIC(10, 2) := 0;
    v_price          NUMERIC(10, 2);
    v_new_ver        INT;
    v_versions       INT[];
    v_rec            RECORD;
    v_cur_status     TEXT;
    v_cur_ver        INT;
    v_cur_held_until TIMESTAMPTZ;
    v_seat_num       TEXT;
    v_err_code       TEXT;
    v_err_msg        TEXT;
BEGIN
    IF p_user_id IS NULL OR p_showtime_id IS NULL
       OR p_seat_ids IS NULL OR p_expected_versions IS NULL
       OR COALESCE(array_length(p_seat_ids, 1), 0) = 0
       OR array_length(p_seat_ids, 1) IS DISTINCT FROM array_length(p_expected_versions, 1)
       OR p_hold_seconds IS NULL OR p_hold_seconds <= 0 THEN
        RETURN QUERY SELECT FALSE, 'INVALID_INPUT', 'Danh sách ghế, version hoặc thời gian giữ ghế không hợp lệ.', NULL::INT, NULL::INT[];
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

    -- Subtransaction ensures multi-seat updates and the booking insert roll back atomically on any conflict.
    BEGIN
        INSERT INTO bookings (user_id, showtime_id, status, total_amount, created_at, updated_at)
        VALUES (p_user_id, p_showtime_id, 'HELD', 0, v_now, v_now)
        RETURNING bookings.booking_id INTO v_booking_id;

        -- Sort by seat_id ASC so multi-seat transactions never deadlock across opposite seat orders.
        FOR v_rec IN
            SELECT u.idx, u.seat_id, p_expected_versions[u.idx] AS expected_version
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
              AND t.version     = v_rec.expected_version
              AND (t.status = 'AVAILABLE' OR (t.status = 'HELD' AND t.held_until <= v_now))
            RETURNING t.price, t.version INTO v_price, v_new_ver;

            IF NOT FOUND THEN
                SELECT t.status, t.version, t.held_until, s.seat_number
                INTO v_cur_status, v_cur_ver, v_cur_held_until, v_seat_num
                FROM tickets t
                JOIN seats s ON s.seat_id = t.seat_id
                WHERE t.showtime_id = p_showtime_id
                  AND t.seat_id     = v_rec.seat_id;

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
                ELSE
                    RAISE EXCEPTION USING
                        MESSAGE = 'VERSION_CONFLICT',
                        DETAIL  = format('Ghế %s vừa thay đổi bởi giao dịch khác (kỳ vọng version=%s, hiện tại version=%s). Vui lòng tải lại sơ đồ ghế.', v_seat_num, v_rec.expected_version, v_cur_ver);
                END IF;
            END IF;

            v_total := v_total + v_price;
            v_versions[v_rec.idx] := v_new_ver;
        END LOOP;

        UPDATE bookings b
        SET total_amount = v_total,
            updated_at   = v_now
        WHERE b.booking_id = v_booking_id;

        RETURN QUERY SELECT TRUE, NULL::TEXT, 'Giữ ghế thành công.'::TEXT, v_booking_id, v_versions;
    EXCEPTION
        WHEN raise_exception THEN
            GET STACKED DIAGNOSTICS
                v_err_code = MESSAGE_TEXT,
                v_err_msg  = PG_EXCEPTION_DETAIL;
            RETURN QUERY SELECT FALSE, v_err_code, v_err_msg, NULL::INT, NULL::INT[];
        WHEN unique_violation THEN
            RETURN QUERY SELECT FALSE, 'DUPLICATE_TICKET', 'Xung đột dữ liệu: cặp suất chiếu và ghế đã tồn tại.', NULL::INT, NULL::INT[];
        WHEN deadlock_detected THEN
            RETURN QUERY SELECT FALSE, 'DEADLOCK_DETECTED', 'Hệ thống phát hiện xung đột khóa (deadlock), giao dịch đã được rollback.', NULL::INT, NULL::INT[];
        WHEN lock_not_available THEN
            RETURN QUERY SELECT FALSE, 'LOCK_TIMEOUT', 'Quá thời gian chờ khóa dữ liệu, vui lòng thử lại.', NULL::INT, NULL::INT[];
        WHEN serialization_failure THEN
            RETURN QUERY SELECT FALSE, 'SERIALIZATION_FAILURE', 'Xung đột mức cô lập giao dịch, vui lòng thử lại.', NULL::INT, NULL::INT[];
        WHEN OTHERS THEN
            RETURN QUERY SELECT FALSE, 'INTERNAL_ERROR', format('Lỗi hệ thống ngoài dự kiến: %s', SQLERRM), NULL::INT, NULL::INT[];
    END;
END;
$$;


CREATE OR REPLACE FUNCTION confirm_booking_optimistic(
    p_booking_id        INT,
    p_user_id           INT,
    p_seat_ids          INT[],
    p_expected_versions INT[]
)
RETURNS TABLE (
    success    BOOLEAN,
    error_code TEXT,
    message    TEXT
)
LANGUAGE plpgsql
AS $$
DECLARE
    v_now            TIMESTAMPTZ := clock_timestamp();
    v_booking_user   INT;
    v_showtime_id    INT;
    v_booking_status TEXT;
    v_held_count     INT;
    v_rec            RECORD;
    v_cur_booking_id INT;
    v_cur_status     TEXT;
    v_cur_ver        INT;
    v_cur_held_until TIMESTAMPTZ;
    v_seat_num       TEXT;
    v_err_code       TEXT;
    v_err_msg        TEXT;
BEGIN
    IF p_booking_id IS NULL OR p_user_id IS NULL
       OR p_seat_ids IS NULL OR p_expected_versions IS NULL
       OR COALESCE(array_length(p_seat_ids, 1), 0) = 0
       OR array_length(p_seat_ids, 1) IS DISTINCT FROM array_length(p_expected_versions, 1) THEN
        RETURN QUERY SELECT FALSE, 'INVALID_INPUT', 'Thông tin đơn đặt vé, danh sách ghế hoặc version không hợp lệ.';
        RETURN;
    END IF;

    IF (SELECT COUNT(DISTINCT s) FROM unnest(p_seat_ids) AS s) <> array_length(p_seat_ids, 1) THEN
        RETURN QUERY SELECT FALSE, 'INVALID_INPUT', 'Danh sách ghế xác nhận có mã ghế bị trùng lặp.';
        RETURN;
    END IF;

    BEGIN
        SELECT b.user_id, b.showtime_id, b.status
        INTO v_booking_user, v_showtime_id, v_booking_status
        FROM bookings b
        WHERE b.booking_id = p_booking_id;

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

        SELECT COUNT(*) INTO v_held_count
        FROM tickets t
        WHERE t.booking_id = p_booking_id;

        IF v_held_count > array_length(p_seat_ids, 1) THEN
            RAISE EXCEPTION USING
                MESSAGE = 'INVALID_INPUT',
                DETAIL  = format('Phải xác nhận đầy đủ %s ghế trong đơn #%s.', v_held_count, p_booking_id);
        END IF;

        FOR v_rec IN
            SELECT u.idx, u.seat_id, p_expected_versions[u.idx] AS expected_version
            FROM unnest(p_seat_ids) WITH ORDINALITY AS u(seat_id, idx)
            ORDER BY u.seat_id ASC
        LOOP
            UPDATE tickets t
            SET status     = 'BOOKED',
                held_until = NULL,
                version    = t.version + 1,
                updated_at = v_now
            WHERE t.showtime_id = v_showtime_id
              AND t.booking_id  = p_booking_id
              AND t.seat_id     = v_rec.seat_id
              AND t.status      = 'HELD'
              AND t.held_until  > v_now
              AND t.version     = v_rec.expected_version;

            IF NOT FOUND THEN
                SELECT t.booking_id, t.status, t.version, t.held_until, s.seat_number
                INTO v_cur_booking_id, v_cur_status, v_cur_ver, v_cur_held_until, v_seat_num
                FROM tickets t
                JOIN seats s ON s.seat_id = t.seat_id
                WHERE t.showtime_id = v_showtime_id
                  AND t.seat_id     = v_rec.seat_id;

                IF NOT FOUND THEN
                    RAISE EXCEPTION USING
                        MESSAGE = 'SEAT_NOT_FOUND',
                        DETAIL  = format('Ghế #%s không tồn tại trong suất chiếu #%s.', v_rec.seat_id, v_showtime_id);
                ELSIF v_cur_booking_id IS DISTINCT FROM p_booking_id THEN
                    RAISE EXCEPTION USING
                        MESSAGE = 'HOLD_EXPIRED',
                        DETAIL  = format('Ghế %s đã hết thời gian giữ hoặc đã thuộc về giao dịch khác.', v_seat_num);
                ELSIF v_cur_status = 'BOOKED' THEN
                    RAISE EXCEPTION USING
                        MESSAGE = 'BOOKING_ALREADY_CONFIRMED',
                        DETAIL  = format('Ghế %s đã được xác nhận đặt vé trước đó.', v_seat_num);
                ELSIF v_cur_status <> 'HELD' THEN
                    RAISE EXCEPTION USING
                        MESSAGE = 'BOOKING_NOT_ACTIVE',
                        DETAIL  = format('Ghế %s không còn ở trạng thái giữ chỗ (hiện tại: %s).', v_seat_num, v_cur_status);
                ELSIF v_cur_held_until <= v_now THEN
                    RAISE EXCEPTION USING
                        MESSAGE = 'HOLD_EXPIRED',
                        DETAIL  = format('Ghế %s đã hết thời gian giữ chỗ (%s).', v_seat_num, to_char(v_cur_held_until, 'HH24:MI:SS'));
                ELSE
                    RAISE EXCEPTION USING
                        MESSAGE = 'VERSION_CONFLICT',
                        DETAIL  = format('Ghế %s có version không khớp (kỳ vọng=%s, hiện tại=%s).', v_seat_num, v_rec.expected_version, v_cur_ver);
                END IF;
            END IF;
        END LOOP;

        UPDATE bookings b
        SET status     = 'CONFIRMED',
            updated_at = v_now
        WHERE b.booking_id = p_booking_id
          AND b.status     = 'HELD';

        IF NOT FOUND THEN
            RAISE EXCEPTION USING
                MESSAGE = 'BOOKING_ALREADY_CONFIRMED',
                DETAIL  = format('Đơn đặt vé #%s đã được xử lý bởi giao dịch đồng thời khác.', p_booking_id);
        END IF;

        RETURN QUERY SELECT TRUE, NULL::TEXT, 'Xác nhận đặt vé thành công.'::TEXT;
    EXCEPTION
        WHEN raise_exception THEN
            GET STACKED DIAGNOSTICS
                v_err_code = MESSAGE_TEXT,
                v_err_msg  = PG_EXCEPTION_DETAIL;
            RETURN QUERY SELECT FALSE, v_err_code, v_err_msg;
        WHEN unique_violation THEN
            RETURN QUERY SELECT FALSE, 'DUPLICATE_TICKET', 'Xung đột dữ liệu: vé cho suất chiếu và ghế này đã tồn tại.';
        WHEN deadlock_detected THEN
            RETURN QUERY SELECT FALSE, 'DEADLOCK_DETECTED', 'Hệ thống phát hiện xung đột khóa (deadlock), giao dịch đã được rollback.';
        WHEN lock_not_available THEN
            RETURN QUERY SELECT FALSE, 'LOCK_TIMEOUT', 'Quá thời gian chờ khóa dữ liệu, vui lòng thử lại.';
        WHEN serialization_failure THEN
            RETURN QUERY SELECT FALSE, 'SERIALIZATION_FAILURE', 'Xung đột mức cô lập giao dịch, vui lòng thử lại.';
        WHEN OTHERS THEN
            RETURN QUERY SELECT FALSE, 'INTERNAL_ERROR', format('Lỗi hệ thống ngoài dự kiến: %s', SQLERRM);
    END;
END;
$$;


CREATE OR REPLACE FUNCTION release_expired_holds()
RETURNS INT
LANGUAGE plpgsql
AS $$
DECLARE
    v_now            TIMESTAMPTZ := clock_timestamp();
    v_released_count INT := 0;
BEGIN
    WITH released AS (
        UPDATE tickets t
        SET status     = 'AVAILABLE',
            booking_id = NULL,
            held_until = NULL,
            version    = t.version + 1,
            updated_at = v_now
        WHERE t.status     = 'HELD'
          AND t.held_until <= v_now
        RETURNING t.ticket_id
    )
    SELECT COUNT(*) INTO v_released_count FROM released;

    UPDATE bookings b
    SET status     = 'EXPIRED',
        updated_at = v_now
    WHERE b.status = 'HELD'
      AND NOT EXISTS (
          SELECT 1 FROM tickets t WHERE t.booking_id = b.booking_id
      );

    RETURN v_released_count;
END;
$$;

-- Manual 2-session conflict walkthrough in psql:
-- Session A & B both read seat_id = 1: SELECT version FROM tickets WHERE showtime_id = 1 AND seat_id = 1; -- returns version = 1
-- Session A: BEGIN; SELECT * FROM hold_seats_optimistic(1, 1, ARRAY[1], ARRAY[1], 300); COMMIT;
--            -> success = true, new_versions = {2}
-- Session B: BEGIN; SELECT * FROM hold_seats_optimistic(2, 1, ARRAY[1], ARRAY[1], 300);
--            -> success = false, error_code = 'SEAT_ALREADY_HELD' (or 'VERSION_CONFLICT' if released); ROLLBACK;
