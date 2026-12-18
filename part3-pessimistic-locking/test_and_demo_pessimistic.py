"""Automated concurrency, isolation, and deadlock tests for Pessimistic Locking."""

from concurrent.futures import ThreadPoolExecutor
import os
from pathlib import Path
import sys
import threading
import time

import psycopg
from psycopg import IsolationLevel

ROOT = Path(__file__).resolve().parent
SCHEMA_SQL = ROOT.parent / "part4-optimistic-locking" / "01_temp_schema.sql"
PESSIMISTIC_SQL = ROOT / "01_pessimistic_locking.sql"
DEFAULT_DSN = "postgresql://postgres:postgres@127.0.0.1:5432/cinema_booking_test"


def reset_db(dsn: str) -> None:
    with psycopg.connect(dsn, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute(SCHEMA_SQL.read_text(encoding="utf-8"))
            cur.execute(PESSIMISTIC_SQL.read_text(encoding="utf-8"))


def reset_tickets(conn: psycopg.Connection) -> None:
    with conn.cursor() as cur:
        cur.execute(
            "UPDATE tickets SET status = 'AVAILABLE', booking_id = NULL, "
            "held_until = NULL, version = 1, updated_at = NOW()"
        )
        cur.execute("DELETE FROM bookings")
    conn.commit()


def call_hold(conn: psycopg.Connection, user_id: int, showtime_id: int, seat_ids: list[int], hold_seconds: int = 300, lock_mode: str = "WAIT", lock_timeout_ms: int = 3000, commit_end: bool = True):
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT success, error_code, message, booking_id, new_versions "
                "FROM hold_seats_pessimistic(%s, %s, %s, %s, %s, %s)",
                (user_id, showtime_id, seat_ids, hold_seconds, lock_mode, lock_timeout_ms),
            )
            row = cur.fetchone()
        if commit_end:
            if row[0]:
                conn.commit()
            else:
                conn.rollback()
        return row
    except Exception:
        conn.rollback()
        raise


def call_confirm(conn: psycopg.Connection, booking_id: int, user_id: int, lock_mode: str = "WAIT", lock_timeout_ms: int = 3000, commit_end: bool = True):
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT success, error_code, message "
                "FROM confirm_booking_pessimistic(%s, %s, %s, %s)",
                (booking_id, user_id, lock_mode, lock_timeout_ms),
            )
            row = cur.fetchone()
        if commit_end:
            if row[0]:
                conn.commit()
            else:
                conn.rollback()
        return row
    except Exception:
        conn.rollback()
        raise


def call_cancel(conn: psycopg.Connection, booking_id: int, user_id: int, lock_mode: str = "WAIT", lock_timeout_ms: int = 3000):
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT success, error_code, message "
                "FROM cancel_booking_pessimistic(%s, %s, %s, %s)",
                (booking_id, user_id, lock_mode, lock_timeout_ms),
            )
            row = cur.fetchone()
        if row[0]:
            conn.commit()
        else:
            conn.rollback()
        return row
    except Exception:
        conn.rollback()
        raise


def run_with_deadlock_retry(dsn: str, fn, max_retries: int = 3, base_delay_s: float = 0.02):
    """Execute fn(conn) with automatic rollback + backoff retry on 40P01 / 40001."""
    for attempt in range(max_retries + 1):
        with psycopg.connect(dsn) as conn:
            try:
                res = fn(conn)
                conn.commit()
                return res
            except (psycopg.errors.DeadlockDetected, psycopg.errors.SerializationFailure):
                conn.rollback()
                if attempt >= max_retries:
                    raise
                time.sleep(base_delay_s * (2 ** attempt))


def check_seat_invariants(conn: psycopg.Connection, showtime_id: int, seat_ids: list[int]) -> int:
    with conn.cursor() as cur:
        cur.execute(
            "SELECT COUNT(*) FROM tickets WHERE showtime_id = %s AND seat_id = ANY(%s) AND status IN ('HELD', 'BOOKED')",
            (showtime_id, seat_ids),
        )
        active_tickets = cur.fetchone()[0]
        cur.execute(
            "SELECT COUNT(*) FROM bookings WHERE showtime_id = %s AND status IN ('HELD', 'CONFIRMED')",
            (showtime_id,),
        )
        active_bookings = cur.fetchone()[0]
    return max(0, active_bookings - active_tickets)


def test_hold_confirm_and_cancel_lifecycle(dsn: str) -> None:
    with psycopg.connect(dsn) as conn:
        reset_tickets(conn)
        ok, err, _, bid1, vers1 = call_hold(conn, 1, 1, [1, 2], 300)
        assert ok and err is None and bid1 is not None and vers1 == [2, 2], (ok, err, vers1)

        ok_c, err_c, _ = call_confirm(conn, bid1, 1)
        assert ok_c and err_c is None, (ok_c, err_c)

        with conn.cursor() as cur:
            cur.execute("SELECT status, version, held_until FROM tickets WHERE showtime_id = 1 AND seat_id IN (1, 2) ORDER BY seat_id")
            assert cur.fetchall() == [("BOOKED", 3, None), ("BOOKED", 3, None)]
            cur.execute("SELECT status FROM bookings WHERE booking_id = %s", (bid1,))
            assert cur.fetchone()[0] == "CONFIRMED"

        ok2, err2, _, bid2, vers2 = call_hold(conn, 2, 1, [3, 4], 300)
        assert ok2 and err2 is None and vers2 == [2, 2]
        ok_x, err_x, _ = call_cancel(conn, bid2, 2)
        assert ok_x and err_x is None, (ok_x, err_x)

        with conn.cursor() as cur:
            cur.execute("SELECT status, version, booking_id FROM tickets WHERE showtime_id = 1 AND seat_id IN (3, 4) ORDER BY seat_id")
            assert cur.fetchall() == [("AVAILABLE", 3, None), ("AVAILABLE", 3, None)]
            cur.execute("SELECT status FROM bookings WHERE booking_id = %s", (bid2,))
            assert cur.fetchone()[0] == "CANCELLED"


def test_cross_showtime_no_false_locking(dsn: str) -> None:
    with psycopg.connect(dsn) as conn:
        reset_tickets(conn)
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO showtimes (movie_id, room_name, start_time, price) "
                "VALUES (1, 'Room 1', NOW() + INTERVAL '3 days', 95000) RETURNING showtime_id"
            )
            sh3 = cur.fetchone()[0]
            cur.execute(
                "INSERT INTO tickets (showtime_id, seat_id, status, price, version) "
                "VALUES (%s, 1, 'AVAILABLE', 95000, 1)",
                (sh3,),
            )
        conn.commit()

    with psycopg.connect(dsn) as c1, psycopg.connect(dsn) as c2:
        ok1, _, _, _, _ = call_hold(c1, 1, 1, [1], 300, "WAIT", 3000, commit_end=False)
        assert ok1
        # FOR UPDATE OF t must NOT lock shared seats row across different showtimes.
        ok2, err2, _, _, _ = call_hold(c2, 2, sh3, [1], 300, "NOWAIT", 3000, commit_end=True)
        assert ok2 and err2 is None, (ok2, err2)
        c1.commit()

    reset_db(dsn)


def test_lock_mode_nowait_and_timeout(dsn: str) -> None:
    with psycopg.connect(dsn) as conn:
        reset_tickets(conn)

    with psycopg.connect(dsn) as c1, psycopg.connect(dsn) as c2, psycopg.connect(dsn) as c3, psycopg.connect(dsn) as c4:
        ok1, _, _, _, _ = call_hold(c1, 1, 1, [1], 300, "WAIT", 3000, commit_end=False)
        assert ok1

        t0 = time.perf_counter()
        ok2, err2, _, _, _ = call_hold(c2, 2, 1, [1], 300, "NOWAIT", 3000, commit_end=True)
        dt_nowait = time.perf_counter() - t0
        assert not ok2 and err2 == "LOCK_NOT_AVAILABLE" and dt_nowait < 0.5, (ok2, err2, dt_nowait)

        t0 = time.perf_counter()
        ok3, err3, _, _, _ = call_hold(c3, 3, 1, [1], 300, "WAIT", 250, commit_end=True)
        dt_wait = time.perf_counter() - t0
        assert not ok3 and err3 == "LOCK_TIMEOUT" and 0.2 <= dt_wait < 1.5, (ok3, err3, dt_wait)

        c1.commit()
        ok4, err4, _, _, _ = call_hold(c4, 4, 1, [1], 300, "WAIT", 3000, commit_end=True)
        assert not ok4 and err4 == "SEAT_ALREADY_HELD", (ok4, err4)


def test_multi_seat_rollback_and_errors(dsn: str) -> None:
    with psycopg.connect(dsn) as conn:
        reset_tickets(conn)
        ok, _, _, _, _ = call_hold(conn, 1, 1, [6], 300)
        assert ok

        ok2, err2, _, bid2, _ = call_hold(conn, 2, 1, [5, 6], 300)
        assert not ok2 and err2 == "SEAT_ALREADY_HELD" and bid2 is None

        with conn.cursor() as cur:
            cur.execute("SELECT status, version, booking_id FROM tickets WHERE showtime_id = 1 AND seat_id = 5")
            assert cur.fetchone() == ("AVAILABLE", 1, None)
            cur.execute("SELECT COUNT(*) FROM bookings")
            assert cur.fetchone()[0] == 1

        for args in [
            (1, 1, [], 300, "WAIT", 3000),
            (1, 1, [5, 5], 300, "WAIT", 3000),
            (1, 1, [5], 0, "WAIT", 3000),
            (1, 1, [5], 300, "SKIP", 3000),
            (1, 1, [5], 300, "WAIT", 0),
        ]:
            assert call_hold(conn, *args)[1] == "INVALID_INPUT", args

        assert call_hold(conn, 99999, 1, [5])[1] == "USER_NOT_FOUND"
        assert call_hold(conn, 1, 99999, [5])[1] == "SHOWTIME_NOT_FOUND"
        assert call_hold(conn, 1, 1, [99999])[1] == "SEAT_NOT_FOUND"

        ok, _, _, bid, _ = call_hold(conn, 1, 1, [7], 300)
        assert ok
        assert call_confirm(conn, 99999, 1)[1] == "BOOKING_NOT_FOUND"
        assert call_confirm(conn, bid, 2)[1] == "UNAUTHORIZED_BOOKING"
        assert call_cancel(conn, bid, 2)[1] == "UNAUTHORIZED_BOOKING"
        assert call_confirm(conn, bid, 1)[0]
        assert call_confirm(conn, bid, 1)[1] == "BOOKING_ALREADY_CONFIRMED"
        assert call_cancel(conn, bid, 1)[1] == "BOOKING_ALREADY_CONFIRMED"

        ok_exp, _, _, bid_exp, _ = call_hold(conn, 3, 1, [8], 1)
        assert ok_exp
        time.sleep(1.15)
        assert call_confirm(conn, bid_exp, 3)[1] == "HOLD_EXPIRED"


def test_isolation_read_committed_vs_repeatable_read(dsn: str) -> None:
    with psycopg.connect(dsn) as conn:
        reset_tickets(conn)

    # READ COMMITTED: T2 waits for T1, sees committed HELD state, returns SEAT_ALREADY_HELD.
    with psycopg.connect(dsn) as c1:
        assert call_hold(c1, 1, 1, [10], 300, commit_end=False)[0]
        rc_result = []

        def run_rc():
            with psycopg.connect(dsn) as c2:
                c2.isolation_level = IsolationLevel.READ_COMMITTED
                rc_result.append(call_hold(c2, 2, 1, [10], 300))

        t = threading.Thread(target=run_rc)
        t.start()
        time.sleep(0.12)
        c1.commit()
        t.join()
        assert rc_result[0][:2] == (False, "SEAT_ALREADY_HELD"), rc_result

    # REPEATABLE READ: T2 pins snapshot before T1 commits -> 40001 SERIALIZATION_FAILURE.
    with psycopg.connect(dsn) as c1:
        assert call_hold(c1, 1, 1, [11], 300, commit_end=False)[0]
        rr_result = []
        pinned = threading.Event()

        def run_rr():
            with psycopg.connect(dsn) as c2:
                c2.isolation_level = IsolationLevel.REPEATABLE_READ
                with c2.cursor() as cur:
                    cur.execute("SELECT 1")
                pinned.set()
                rr_result.append(call_hold(c2, 2, 1, [11], 300))

        t = threading.Thread(target=run_rr)
        t.start()
        pinned.wait()
        time.sleep(0.12)
        c1.commit()
        t.join()
        assert rr_result[0][:2] == (False, "SERIALIZATION_FAILURE"), rr_result


def test_deadlock_detection_and_retry_recovery(dsn: str) -> None:
    with psycopg.connect(dsn) as conn:
        reset_tickets(conn)

    barrier = threading.Barrier(2)

    def raw_opposite_order(first_seat: int, second_seat: int):
        with psycopg.connect(dsn) as c:
            with c.cursor() as cur:
                cur.execute("SET LOCAL deadlock_timeout = '100ms'")
                cur.execute("SET LOCAL lock_timeout = '2000ms'")
                cur.execute("SELECT ticket_id FROM tickets WHERE showtime_id = 1 AND seat_id = %s FOR UPDATE", (first_seat,))
                barrier.wait()
                t0 = time.perf_counter()
                try:
                    cur.execute("SELECT ticket_id FROM tickets WHERE showtime_id = 1 AND seat_id = %s FOR UPDATE", (second_seat,))
                    c.commit()
                    return ("committed", 0.0)
                except psycopg.errors.DeadlockDetected:
                    dt_ms = (time.perf_counter() - t0) * 1000.0
                    c.rollback()
                    return ("deadlock_40P01", dt_ms)

    with ThreadPoolExecutor(max_workers=2) as pool:
        f1 = pool.submit(raw_opposite_order, 20, 21)
        f2 = pool.submit(raw_opposite_order, 21, 20)
        outcomes = [f1.result(), f2.result()]

    committed = [o for o in outcomes if o[0] == "committed"]
    deadlocked = [o for o in outcomes if o[0] == "deadlock_40P01"]
    assert len(committed) == 1 and len(deadlocked) == 1, outcomes

    # Verify helper retries on DeadlockDetected and succeeds after rollback.
    attempts = {"count": 0}

    def retryable_hold(conn: psycopg.Connection):
        attempts["count"] += 1
        if attempts["count"] == 1:
            raise psycopg.errors.DeadlockDetected("simulated 40P01")
        return call_hold(conn, 2, 1, [22], 300, commit_end=False)

    res = run_with_deadlock_retry(dsn, retryable_hold)
    assert attempts["count"] == 2 and res[0], (attempts, res)
    print(f"    (40P01 deadlock detected in {deadlocked[0][1]:.1f} ms; retry succeeded on attempt {attempts['count']})")


def test_deadlock_prevention_canonical_order(dsn: str) -> None:
    for orders in (([30, 31], [31, 30]), ([32, 33, 34], [34, 33, 32], [33, 32, 34], [32, 34, 33])):
        workers = len(orders)
        for _ in range(10):
            with psycopg.connect(dsn) as conn:
                reset_tickets(conn)
            barrier = threading.Barrier(workers)

            def run_one(idx: int):
                with psycopg.connect(dsn) as c:
                    barrier.wait()
                    return call_hold(c, idx + 1, 1, orders[idx], 300)

            with ThreadPoolExecutor(max_workers=workers) as pool:
                res = list(pool.map(run_one, range(workers)))

            succ = sum(1 for r in res if r[0])
            conf = sum(1 for r in res if not r[0] and r[1] == "SEAT_ALREADY_HELD")
            dead = sum(1 for r in res if not r[0] and r[1] == "DEADLOCK_DETECTED")
            other = sum(1 for r in res if not r[0] and r[1] not in ("SEAT_ALREADY_HELD", "DEADLOCK_DETECTED"))
            assert succ == 1 and conf == workers - 1 and dead == 0 and other == 0, res
            with psycopg.connect(dsn) as conn:
                assert check_seat_invariants(conn, 1, orders[0]) == 0


def test_concurrent_single_seat_zero_double_booking(dsn: str) -> None:
    workers = 30
    for _ in range(3):
        with psycopg.connect(dsn) as conn:
            reset_tickets(conn)
        barrier = threading.Barrier(workers)

        def run_one(uid: int):
            with psycopg.connect(dsn) as c:
                barrier.wait()
                return call_hold(c, uid, 1, [40], 300)

        with ThreadPoolExecutor(max_workers=workers) as pool:
            results = list(pool.map(run_one, range(1, workers + 1)))

        succ = sum(1 for r in results if r[0])
        conf = sum(1 for r in results if not r[0] and r[1] in ("SEAT_ALREADY_HELD", "LOCK_TIMEOUT"))
        other = sum(1 for r in results if not r[0] and r[1] not in ("SEAT_ALREADY_HELD", "LOCK_TIMEOUT"))
        assert succ == 1 and conf == workers - 1 and other == 0, (succ, conf, other, results)
        with psycopg.connect(dsn) as conn:
            assert check_seat_invariants(conn, 1, [40]) == 0


def test_concurrent_confirm_race(dsn: str) -> None:
    with psycopg.connect(dsn) as conn:
        reset_tickets(conn)
        ok, _, _, bid, _ = call_hold(conn, 1, 1, [45], 300)
        assert ok

    workers = 5
    barrier = threading.Barrier(workers)

    def run_one(_: int):
        with psycopg.connect(dsn) as c:
            barrier.wait()
            return call_confirm(c, bid, 1)

    with ThreadPoolExecutor(max_workers=workers) as pool:
        res = list(pool.map(run_one, range(workers)))

    succ = [r for r in res if r[0]]
    fail = [r for r in res if not r[0]]
    assert len(succ) == 1 and len(fail) == workers - 1, res
    assert all(r[1] == "BOOKING_ALREADY_CONFIRMED" for r in fail), fail


def test_hold_vs_confirm_expired_race(dsn: str) -> None:
    with psycopg.connect(dsn) as conn:
        reset_tickets(conn)
        ok, _, _, bid1, _ = call_hold(conn, 1, 1, [48], 1)
        assert ok

    time.sleep(1.15)
    workers = 6
    barrier = threading.Barrier(workers)

    def run_one(idx: int):
        with psycopg.connect(dsn) as c:
            barrier.wait()
            if idx == 0:
                return ("confirm", call_confirm(c, bid1, 1))
            return ("hold", call_hold(c, idx + 1, 1, [48], 300))

    with ThreadPoolExecutor(max_workers=workers) as pool:
        res = list(pool.map(run_one, range(workers)))

    confirm_res = [r[1] for r in res if r[0] == "confirm"][0]
    hold_res = [r[1] for r in res if r[0] == "hold"]
    assert not confirm_res[0] and confirm_res[1] == "HOLD_EXPIRED", confirm_res
    assert sum(1 for r in hold_res if r[0]) == 1, hold_res
    assert all(r[1] != "DEADLOCK_DETECTED" for r in hold_res), hold_res
    with psycopg.connect(dsn) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT status, booking_id FROM tickets WHERE showtime_id = 1 AND seat_id = 48")
            st, cur_bid = cur.fetchone()
            assert st == "HELD" and cur_bid is not None and cur_bid != bid1, (st, cur_bid, bid1)
            cur.execute("SELECT status FROM bookings WHERE booking_id = %s", (bid1,))
            assert cur.fetchone()[0] != "CONFIRMED"
            cur.execute("SELECT COUNT(*) FROM bookings WHERE showtime_id = 1 AND booking_id <> %s", (bid1,))
            assert cur.fetchone()[0] == 1


def run_tests(dsn: str) -> None:
    reset_db(dsn)
    tests = [
        test_hold_confirm_and_cancel_lifecycle,
        test_cross_showtime_no_false_locking,
        test_lock_mode_nowait_and_timeout,
        test_multi_seat_rollback_and_errors,
        test_isolation_read_committed_vs_repeatable_read,
        test_deadlock_detection_and_retry_recovery,
        test_deadlock_prevention_canonical_order,
        test_concurrent_single_seat_zero_double_booking,
        test_concurrent_confirm_race,
        test_hold_vs_confirm_expired_race,
    ]
    for fn in tests:
        fn(dsn)
        print(f"[PASS] {fn.__name__}")


if __name__ == "__main__":
    dsn = os.environ.get("DATABASE_URL", DEFAULT_DSN)
    run_tests(dsn)
    print("\nALL PART 3 TESTS PASSED")
    sys.exit(0)
