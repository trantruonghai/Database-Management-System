-- shortcut: minimal pessimistic locking baseline for benchmarking, replace with Part 3 implementation once merged

CREATE OR REPLACE FUNCTION hold_seats_pessimistic(
    p_user_id      INT,
    p_showtime_id  INT,
    p_seat_ids     INT[],
    p_hold_seconds INT DEFAULT 300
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
    v_cur_held_until TIMESTAMPTZ;
    v_seat_num       TEXT;
    v_err_code       TEXT;
    v_err_msg        TEXT;
BEGIN
    IF p_user_id IS NULL OR p_showtime_id IS NULL
       OR p_seat_ids IS NULL
       OR COALESCE(array_length(p_seat_ids, 1), 0) = 0
       OR p_hold_seconds IS NULL OR p_hold_seconds <= 0 THEN
        RETURN QUERY SELECT FALSE, 'INVALID_INPUT', 'Danh sách ghế hoặc thời gian giữ ghế không hợp lệ.', NULL::INT, NULL::INT[];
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

    -- NOTE: FOR UPDATE row locks acquired here remain held until the caller commits or rolls back the outer transaction.
    BEGIN
        PERFORM set_config('lock_timeout', '3000', true);

        FOR v_rec IN
            SELECT u.idx, u.seat_id
            FROM unnest(p_seat_ids) WITH ORDINALITY AS u(seat_id, idx)
            ORDER BY u.seat_id ASC
        LOOP
            SELECT t.status, t.held_until, t.price, s.seat_number
            INTO v_cur_status, v_cur_held_until, v_price, v_seat_num
            FROM tickets t
            JOIN seats s ON s.seat_id = t.seat_id
            WHERE t.showtime_id = p_showtime_id
              AND t.seat_id     = v_rec.seat_id
            FOR UPDATE;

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
