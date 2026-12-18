"""Automated concurrency tests & Optimistic vs Pessimistic benchmark."""

from concurrent.futures import ThreadPoolExecutor
import os
from pathlib import Path
import sys
import threading
import time

import psycopg

ROOT = Path(__file__).resolve().parent
PART3_SQL = ROOT.parent / "part3-pessimistic-locking" / "01_pessimistic_locking.sql"
DEFAULT_DSN = "postgresql://postgres:postgres@127.0.0.1:5432/cinema_booking_test"


def reset_db(dsn: str) -> None:
    assert PART3_SQL.exists(), f"Missing Part 3 SQL file: {PART3_SQL}"
    with psycopg.connect(dsn, autocommit=True) as conn:
        with conn.cursor() as cur:
            for path in (ROOT / "01_temp_schema.sql", ROOT / "02_optimistic_locking.sql", PART3_SQL):
                cur.execute(path.read_text(encoding="utf-8"))


def reset_tickets(conn: psycopg.Connection) -> None:
    with conn.cursor() as cur:
        cur.execute(
            "UPDATE tickets SET status = 'AVAILABLE', booking_id = NULL, "
            "held_until = NULL, version = 1, updated_at = NOW()"
        )
        cur.execute("DELETE FROM bookings")
    conn.commit()


def call_hold_opt(conn: psycopg.Connection, user_id: int, showtime_id: int, seat_ids: list[int], versions: list[int], hold_seconds: int = 300):
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT success, error_code, message, booking_id, new_versions "
                "FROM hold_seats_optimistic(%s, %s, %s, %s, %s)",
                (user_id, showtime_id, seat_ids, versions, hold_seconds),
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


def call_confirm_opt(conn: psycopg.Connection, booking_id: int, user_id: int, seat_ids: list[int], versions: list[int]):
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT success, error_code, message "
                "FROM confirm_booking_optimistic(%s, %s, %s, %s)",
                (booking_id, user_id, seat_ids, versions),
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


def call_hold_pess(conn: psycopg.Connection, user_id: int, showtime_id: int, seat_ids: list[int], hold_seconds: int = 300, autocommit_end: bool = True):
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT success, error_code, message, booking_id, new_versions "
                "FROM hold_seats_pessimistic(%s, %s, %s, %s)",
                (user_id, showtime_id, seat_ids, hold_seconds),
            )
            row = cur.fetchone()
        if autocommit_end:
            if row[0]:
                conn.commit()
            else:
                conn.rollback()
        return row
    except Exception:
        conn.rollback()
        raise


def check_seat_invariants(conn: psycopg.Connection, showtime_id: int, seat_ids: list[int]) -> int:
    """Return number of double-bookings detected (must be 0)."""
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


def test_happy_path_hold_and_confirm(dsn: str) -> None:
    with psycopg.connect(dsn) as conn:
        reset_tickets(conn)
        ok, err, _, booking_id, new_vers = call_hold_opt(conn, 1, 1, [1, 2], [1, 1], 300)
        assert ok and err is None and booking_id is not None and new_vers == [2, 2], (ok, err, new_vers)

        ok2, err2, _ = call_confirm_opt(conn, booking_id, 1, [1, 2], new_vers)
        assert ok2 and err2 is None, (ok2, err2)

        with conn.cursor() as cur:
            cur.execute("SELECT status, version, held_until FROM tickets WHERE showtime_id = 1 AND seat_id IN (1, 2) ORDER BY seat_id")
            rows = cur.fetchall()
            assert rows == [("BOOKED", 3, None), ("BOOKED", 3, None)], rows
            cur.execute("SELECT status, total_amount FROM bookings WHERE booking_id = %s", (booking_id,))
            b_row = cur.fetchone()
            assert b_row[0] == "CONFIRMED" and float(b_row[1]) == 180000.0, b_row


def test_multi_seat_rollback_on_conflict(dsn: str) -> None:
    with psycopg.connect(dsn) as conn:
        reset_tickets(conn)
        ok, _, _, _, _ = call_hold_opt(conn, 1, 1, [2], [1], 300)
        assert ok

        ok2, err2, msg2, b2, _ = call_hold_opt(conn, 2, 1, [1, 2], [1, 1], 300)
        assert not ok2 and err2 == "SEAT_ALREADY_HELD" and b2 is None and msg2, (ok2, err2, msg2)

        with conn.cursor() as cur:
            cur.execute("SELECT status, version, booking_id FROM tickets WHERE showtime_id = 1 AND seat_id = 1")
            assert cur.fetchone() == ("AVAILABLE", 1, None)
            cur.execute("SELECT COUNT(*) FROM bookings")
            assert cur.fetchone()[0] == 1


def test_reverse_order_no_deadlock(dsn: str) -> None:
    with psycopg.connect(dsn) as conn:
        reset_tickets(conn)

    barrier = threading.Barrier(2)

    def worker(uid: int, seats: list[int]):
        with psycopg.connect(dsn) as c:
            barrier.wait()
            return call_hold_opt(c, uid, 1, seats, [1, 1], 300)

    with ThreadPoolExecutor(max_workers=2) as pool:
        r1 = pool.submit(worker, 1, [2, 1])
        r2 = pool.submit(worker, 2, [1, 2])
        res = [r1.result(), r2.result()]

    successes = [r for r in res if r[0]]
    failures = [r for r in res if not r[0]]
    assert len(successes) == 1 and len(failures) == 1, res
    assert failures[0][1] == "SEAT_ALREADY_HELD", failures[0]

    with psycopg.connect(dsn) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT COUNT(*) FROM bookings")
            assert cur.fetchone()[0] == 1


def test_error_codes(dsn: str) -> None:
    with psycopg.connect(dsn) as conn:
        reset_tickets(conn)

        # INVALID_INPUT variants
        for args in [
            (1, 1, [], [], 300),
            (1, 1, [1, 2], [1], 300),
            (1, 1, [1, 1], [1, 1], 300),
            (1, 1, [1], [1], 0),
        ]:
            ok, err, _, _, _ = call_hold_opt(conn, *args)
            assert not ok and err == "INVALID_INPUT", (args, err)

        assert call_hold_opt(conn, 99999, 1, [1], [1])[1] == "USER_NOT_FOUND"
        assert call_hold_opt(conn, 1, 99999, [1], [1])[1] == "SHOWTIME_NOT_FOUND"
        assert call_hold_opt(conn, 1, 1, [99999], [1])[1] == "SEAT_NOT_FOUND"

        # VERSION_CONFLICT after hold -> expire -> release makes seat AVAILABLE at version=3
        ok, _, _, _, _ = call_hold_opt(conn, 1, 1, [5], [1], 1)
        assert ok
        time.sleep(1.15)
        with conn.cursor() as cur:
            cur.execute("SELECT release_expired_holds()")
            assert cur.fetchone()[0] == 1
        conn.commit()

        ok, err, msg, _, _ = call_hold_opt(conn, 2, 1, [5], [1], 300)
        assert not ok and err == "VERSION_CONFLICT" and "version=3" in msg, (ok, err, msg)

        # Hold 2 seats -> test partial confirm, unauthorized confirm, already confirmed, booked seat
        ok, _, _, bid, vers = call_hold_opt(conn, 1, 1, [10, 11], [1, 1], 300)
        assert ok
        assert call_confirm_opt(conn, 99999, 1, [10], [2])[1] == "BOOKING_NOT_FOUND"
        assert call_confirm_opt(conn, bid, 2, [10, 11], vers)[1] == "UNAUTHORIZED_BOOKING"
        assert call_confirm_opt(conn, bid, 1, [10], [2])[1] == "INVALID_INPUT"

        ok, err, _ = call_confirm_opt(conn, bid, 1, [10, 11], vers)
        assert ok and err is None
        assert call_confirm_opt(conn, bid, 1, [10, 11], vers)[1] == "BOOKING_ALREADY_CONFIRMED"
        assert call_hold_opt(conn, 2, 1, [10], [3])[1] == "SEAT_ALREADY_BOOKED"

        # HOLD_EXPIRED
        ok, _, _, bid_exp, vers_exp = call_hold_opt(conn, 3, 1, [12], [1], 1)
        assert ok
        time.sleep(1.15)
        assert call_confirm_opt(conn, bid_exp, 3, [12], vers_exp)[1] == "HOLD_EXPIRED"


def test_unique_constraint_duplicate_ticket(dsn: str) -> None:
    with psycopg.connect(dsn) as conn:
        reset_tickets(conn)
        raised = False
        try:
            with conn.cursor() as cur:
                cur.execute(
                    "INSERT INTO tickets (showtime_id, seat_id, status, price, version) "
                    "VALUES (1, 1, 'AVAILABLE', 90000, 1)"
                )
        except psycopg.errors.UniqueViolation:
            raised = True
            conn.rollback()
        assert raised, "Expected UniqueViolation on duplicate (showtime_id, seat_id)"


def test_concurrent_single_seat_zero_double_booking(dsn: str) -> None:
    workers = 30
    for mode in ("optimistic", "pessimistic"):
        for _ in range(3):
            with psycopg.connect(dsn) as conn:
                reset_tickets(conn)
            barrier = threading.Barrier(workers)

            def run_one(uid: int):
                with psycopg.connect(dsn) as c:
                    barrier.wait()
                    if mode == "optimistic":
                        return call_hold_opt(c, uid, 1, [1], [1], 300)
                    return call_hold_pess(c, uid, 1, [1], 300)

            with ThreadPoolExecutor(max_workers=workers) as pool:
                results = list(pool.map(run_one, range(1, workers + 1)))

            succ = sum(1 for r in results if r[0])
            conf = sum(1 for r in results if not r[0] and r[1] in ("SEAT_ALREADY_HELD", "VERSION_CONFLICT", "LOCK_TIMEOUT"))
            other = sum(1 for r in results if not r[0] and r[1] not in ("SEAT_ALREADY_HELD", "VERSION_CONFLICT", "LOCK_TIMEOUT"))
            assert succ == 1 and conf == workers - 1 and other == 0, (mode, succ, conf, other, results)

            with psycopg.connect(dsn) as conn:
                assert check_seat_invariants(conn, 1, [1]) == 0
                with conn.cursor() as cur:
                    cur.execute("SELECT COUNT(*) FROM bookings WHERE showtime_id = 1")
                    assert cur.fetchone()[0] == 1


def test_concurrent_confirm_race(dsn: str) -> None:
    with psycopg.connect(dsn) as conn:
        reset_tickets(conn)
        ok, _, _, bid, vers = call_hold_opt(conn, 1, 1, [20], [1], 300)
        assert ok

    workers = 5
    barrier = threading.Barrier(workers)

    def worker(_: int):
        with psycopg.connect(dsn) as c:
            barrier.wait()
            return call_confirm_opt(c, bid, 1, [20], vers)

    with ThreadPoolExecutor(max_workers=workers) as pool:
        results = list(pool.map(worker, range(workers)))

    succ = [r for r in results if r[0]]
    fail = [r for r in results if not r[0]]
    assert len(succ) == 1 and len(fail) == workers - 1, results
    assert all(r[1] == "BOOKING_ALREADY_CONFIRMED" for r in fail), fail


def test_reclaim_expired_hold_race(dsn: str) -> None:
    with psycopg.connect(dsn) as conn:
        reset_tickets(conn)
        ok, _, _, bid1, vers1 = call_hold_opt(conn, 1, 1, [25], [1], 1)
        assert ok
        stale_ver = vers1[0]  # 2

    time.sleep(1.15)
    workers = 11  # 1 late confirm + 10 reclaimers
    barrier = threading.Barrier(workers)

    def worker(idx: int):
        with psycopg.connect(dsn) as c:
            barrier.wait()
            if idx == 0:
                return ("confirm", call_confirm_opt(c, bid1, 1, [25], [stale_ver]))
            return ("hold", call_hold_opt(c, idx + 1, 1, [25], [stale_ver], 300))

    with ThreadPoolExecutor(max_workers=workers) as pool:
        results = list(pool.map(worker, range(workers)))

    confirm_res = [r[1] for r in results if r[0] == "confirm"][0]
    hold_res = [r[1] for r in results if r[0] == "hold"]
    assert not confirm_res[0], confirm_res
    assert sum(1 for r in hold_res if r[0]) == 1, hold_res

    with psycopg.connect(dsn) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT status, booking_id FROM tickets WHERE showtime_id = 1 AND seat_id = 25")
            st, cur_bid = cur.fetchone()
            assert st == "HELD" and cur_bid != bid1


def run_tests(dsn: str) -> None:
    reset_db(dsn)
    tests = [
        test_happy_path_hold_and_confirm,
        test_multi_seat_rollback_on_conflict,
        test_reverse_order_no_deadlock,
        test_error_codes,
        test_unique_constraint_duplicate_ticket,
        test_concurrent_single_seat_zero_double_booking,
        test_concurrent_confirm_race,
        test_reclaim_expired_hold_race,
    ]
    for fn in tests:
        fn(dsn)
        print(f"[PASS] {fn.__name__}")


def percentile(sorted_vals: list[float], pct: float) -> float:
    if not sorted_vals:
        return 0.0
    idx = min(len(sorted_vals) - 1, max(0, int((len(sorted_vals) * pct + 99) // 100) - 1))
    return sorted_vals[idx]


def bench_scenario(
    dsn: str,
    name: str,
    mode: str,
    workers: int,
    rounds: int,
    distinct_seats: bool,
    validation_delay_s: float = 0.0,
    abort_count: int = 0,
) -> dict:
    # Include 1 unmeasured warmup round before recorded rounds.
    conns = [psycopg.connect(dsn) for _ in range(workers)]
    setup_conn = psycopg.connect(dsn)
    latencies_ms: list[float] = []
    wall_rounds_ms: list[float] = []
    total_success = total_conflicts = total_aborted = total_errors = total_double_books = 0

    try:
        for r_idx in range(rounds + 1):
            reset_tickets(setup_conn)
            barrier = threading.Barrier(workers)
            round_results = [None] * workers

            def task(i: int):
                uid = i + 1
                seat_id = (i + 1) if distinct_seats else 1
                c = conns[i]
                barrier.wait()
                t0 = time.perf_counter()
                outcome = "error"
                try:
                    if mode == "optimistic":
                        with c.cursor() as cur:
                            cur.execute(
                                "SELECT version FROM tickets WHERE showtime_id = 1 AND seat_id = %s",
                                (seat_id,),
                            )
                            ver = cur.fetchone()[0]
                        c.commit()  # No lock held during validation.
                        if validation_delay_s > 0:
                            time.sleep(validation_delay_s)
                        if i < abort_count:
                            outcome = "aborted"
                        else:
                            ok, err, _, _, _ = call_hold_opt(c, uid, 1, [seat_id], [ver], 300)
                            if ok:
                                outcome = "success"
                            elif err in ("SEAT_ALREADY_HELD", "VERSION_CONFLICT"):
                                outcome = "conflict"
                            else:
                                outcome = f"error:{err}"
                    else:
                        ok, err, _, _, _ = call_hold_pess(c, uid, 1, [seat_id], 300, autocommit_end=False)
                        if ok:
                            if validation_delay_s > 0:
                                time.sleep(validation_delay_s)
                            if i < abort_count:
                                c.rollback()
                                outcome = "aborted"
                            else:
                                c.commit()
                                outcome = "success"
                        else:
                            c.rollback()
                            if err in ("SEAT_ALREADY_HELD", "LOCK_TIMEOUT"):
                                outcome = "conflict"
                            else:
                                outcome = f"error:{err}"
                except Exception as exc:
                    try:
                        c.rollback()
                    except Exception:
                        pass
                    outcome = f"error:{type(exc).__name__}"
                elapsed = (time.perf_counter() - t0) * 1000.0
                round_results[i] = (outcome, elapsed)

            t_round0 = time.perf_counter()
            with ThreadPoolExecutor(max_workers=workers) as pool:
                list(pool.map(task, range(workers)))
            round_wall = (time.perf_counter() - t_round0) * 1000.0

            checked_seats = list(range(1, workers + 1)) if distinct_seats else [1]
            dbl = check_seat_invariants(setup_conn, 1, checked_seats)
            assert dbl == 0, f"Double booking detected in {name}/{mode}: {dbl}"

            if r_idx == 0:
                continue  # discard warmup round

            wall_rounds_ms.append(round_wall)
            total_double_books += dbl
            for outcome, elapsed in round_results:
                latencies_ms.append(elapsed)
                if outcome == "success":
                    total_success += 1
                elif outcome == "conflict":
                    total_conflicts += 1
                elif outcome == "aborted":
                    total_aborted += 1
                else:
                    total_errors += 1
    finally:
        for c in conns:
            c.close()
        setup_conn.close()

    sorted_lat = sorted(latencies_ms)
    return {
        "scenario": name,
        "mechanism": mode.capitalize(),
        "success": total_success,
        "conflicts": total_conflicts,
        "aborted": total_aborted,
        "errors": total_errors,
        "double_books": total_double_books,
        "avg_ms": sum(latencies_ms) / len(latencies_ms),
        "p95_ms": percentile(sorted_lat, 95),
        "max_ms": max(latencies_ms),
        "wall_ms": sum(wall_rounds_ms) / len(wall_rounds_ms),
    }


def run_benchmarks(dsn: str) -> None:
    scenarios = [
        ("A. Low contention (50 users -> 50 seats, 5 rounds)", 50, 5, True, 0.0, 0),
        ("B. High contention (30 users -> 1 seat, 10 rounds)", 30, 10, False, 0.0, 0),
        ("C. High contention + 30ms check, 5 aborts (10 users -> 1 seat, 5 rounds)", 10, 5, False, 0.03, 5),
    ]
    rows = []
    for name, workers, rounds, distinct, delay, aborts in scenarios:
        rows.append(bench_scenario(dsn, name, "optimistic", workers, rounds, distinct, delay, aborts))
        rows.append(bench_scenario(dsn, name, "pessimistic", workers, rounds, distinct, delay, aborts))

    print("\n### Benchmark Results (PostgreSQL 16)\n")
    print("| Scenario | Mechanism | Success | Conflicts | Aborted | Errors | Double-Book | Avg (ms) | P95 (ms) | Max (ms) | Wall/round (ms) |")
    print("|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|")
    for r in rows:
        print(
            f"| {r['scenario']} | {r['mechanism']} | {r['success']} | {r['conflicts']} | "
            f"{r['aborted']} | {r['errors']} | {r['double_books']} | "
            f"{r['avg_ms']:.2f} | {r['p95_ms']:.2f} | {r['max_ms']:.2f} | {r['wall_ms']:.2f} |"
        )


if __name__ == "__main__":
    dsn = os.environ.get("DATABASE_URL", DEFAULT_DSN)
    run_tests(dsn)
    run_benchmarks(dsn)
    print("\nALL TESTS PASSED")
    sys.exit(0)
