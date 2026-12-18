#!/usr/bin/env python3
"""Start the demo server, race N users for one seat in every mode, and check the real database.

Usage:  PGPASSWORD=... python3 smoke_test.py [repeat]      (same PG* variables as app.py)

Results are verified with direct SQL against PostgreSQL, not only through the API:
  baseline                      more than one BOOKED ticket for the seat (double booking), UNIQUE index absent
  pessimistic / repeatable      exactly one BOOKED ticket and one CONFIRMED booking, version=3, UNIQUE absent
  optimistic                    exactly one BOOKED ticket and one CONFIRMED booking, version=3, UNIQUE present
"""
import json
import os
import subprocess
import sys
import time
import urllib.request

import pgwire

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

HERE = os.path.dirname(os.path.abspath(__file__))
PORT = int(os.environ.get("TEST_PORT", "8765"))
BASE = "http://127.0.0.1:%d" % PORT
MODES = ("baseline", "pessimistic", "repeatable", "optimistic")


def call(path, body=None):
    data = None if body is None else json.dumps(body).encode()
    req = urllib.request.Request(BASE + path, data=data, headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=120) as resp:
        return json.load(resp)


def direct():
    return pgwire.connect(os.environ.get("PGHOST", "localhost"), int(os.environ.get("PGPORT", "5432")),
                          os.environ.get("PGUSER", "postgres"), os.environ.get("PGPASSWORD", ""),
                          os.environ.get("PGDATABASE", "cinema_demo"))


def main():
    repeat = int(sys.argv[1]) if len(sys.argv) > 1 else 1
    env = dict(os.environ, PORT=str(PORT), PYTHONUTF8="1")
    server = subprocess.Popen(
        [sys.executable, os.path.join(HERE, "app.py")],
        env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        text=True, encoding="utf-8", errors="replace",
    )
    failures = []
    try:
        for _ in range(100):
            if server.poll() is not None:
                raise SystemExit("server exited:\n" + server.stdout.read())
            try:
                call("/api/seats")
                break
            except Exception:
                time.sleep(0.1)
        else:
            raise SystemExit("server did not start")

        with urllib.request.urlopen(BASE + "/", timeout=10) as resp:
            html = resp.read().decode("utf-8")
            if resp.status != 200 or "<title>Cinema seat demo</title>" not in html:
                failures.append("GET / unexpected response: status=%s" % resp.status)

        pg = direct()
        print("PostgreSQL %s" % pg.server_params.get("server_version"))
        SHOWTIME = pg.query("SELECT min(showtime_id) AS s FROM showtimes").scalar()
        ids = [s["id"] for s in call("/api/seats")["seats"]]      # works with any seed data
        if len(ids) < 4:
            raise SystemExit("seed data needs at least 4 seats, found %d" % len(ids))
        SEAT = ids[min(11, len(ids) - 1)]
        HOLD_A, HOLD_B = ids[0], ids[1]
        print("%-12s %5s %9s %7s %8s %7s %8s %9s" % ("mode", "users", "succeeded", "tickets", "bookings",
                                                    "double", "retries", "total ms"))
        for _ in range(repeat):
            for mode in MODES:
                for n in (2, 5, 10, 20):
                    call("/api/mode", {"mode": mode})
                    res = call("/api/race", {"seat_id": SEAT, "n": n})
                    won = sum(r["ok"] for r in res["results"])
                    retries = sum(r.get("retries", 0) for r in res["results"])
                    tickets = pg.query(
                        "SELECT count(*) AS n FROM tickets WHERE showtime_id = %s AND seat_id = %s AND status = 'BOOKED'",
                        [SHOWTIME, SEAT]).scalar()
                    bookings = pg.query(
                        "SELECT count(*) AS n FROM bookings WHERE showtime_id = %s AND status = 'CONFIRMED'",
                        [SHOWTIME]).scalar()
                    seat = pg.query(
                        "SELECT status, version FROM tickets WHERE showtime_id = %s AND seat_id = %s "
                        "ORDER BY CASE status WHEN 'BOOKED' THEN 0 WHEN 'HELD' THEN 1 ELSE 2 END, ticket_id DESC LIMIT 1",
                        [SHOWTIME, SEAT]).one()
                    unique = pg.query("SELECT count(*) AS n FROM pg_indexes "
                                      "WHERE indexname = 'uq_tickets_showtime_seat'").scalar()
                    double = call("/api/seats")["stats"]["double_booked_seats"]
                    print("%-12s %5d %9d %7d %8d %7d %8d %9d" % (mode, n, won, tickets, bookings, double,
                                                                 retries, res["total_ms"]))
                    tag = "%s n=%d" % (mode, n)
                    if mode == "baseline":
                        if not (tickets >= 2 and tickets == won and double == 1 and unique == 0):
                            failures.append("%s: expected double booking, got tickets=%d won=%d double=%d unique=%d"
                                            % (tag, tickets, won, double, unique))
                    else:
                        if not (won == 1 and tickets == 1 and bookings == 1 and double == 0
                                and unique == (1 if mode == "optimistic" else 0)
                                and seat["status"] == "BOOKED" and seat["version"] == 3):
                            failures.append("%s: won=%d tickets=%d bookings=%d double=%d unique=%d seat=%s"
                                            % (tag, won, tickets, bookings, double, unique, seat))
                    if mode == "repeatable" and retries < 1:
                        failures.append("%s: expected at least one serialization retry, got %d" % (tag, retries))

        # Pessimistic hold flow: held seat is protected, expired hold can be reclaimed, holder can book & release
        call("/api/mode", {"mode": "pessimistic"})
        a = call("/api/hold", {"seat_id": HOLD_A, "user_id": 1})
        b = call("/api/hold", {"seat_id": HOLD_A, "user_id": 2})
        c = call("/api/book", {"seat_id": HOLD_A, "user_id": 2})
        d = call("/api/book", {"seat_id": HOLD_A, "user_id": 1})
        e = call("/api/book", {"seat_id": HOLD_A, "user_id": 2})
        call("/api/hold", {"seat_id": HOLD_B, "user_id": 1})
        pg.query("UPDATE tickets SET held_until = now() - interval '1 second' WHERE showtime_id = %s AND seat_id = %s",
                 [SHOWTIME, HOLD_B])
        f = call("/api/hold", {"seat_id": HOLD_B, "user_id": 2})     # expired hold can be taken
        g = call("/api/release", {"seat_id": HOLD_B, "user_id": 2})
        flow = (a["ok"], b["ok"], c["ok"], d["ok"], e["ok"], f["ok"], g["ok"])
        print("pessimistic hold flow:", flow)
        if flow != (True, False, False, True, False, True, True):
            failures.append("pessimistic hold flow did not behave as expected: %s" % (flow,))
        print("sample rejection:", e["message"])

        # Optimistic hold flow + release_expired_holds()
        call("/api/mode", {"mode": "optimistic"})
        oa = call("/api/hold", {"seat_id": HOLD_A, "user_id": 1})
        ob = call("/api/hold", {"seat_id": HOLD_A, "user_id": 2})
        oc = call("/api/book", {"seat_id": HOLD_A, "user_id": 2})
        od = call("/api/book", {"seat_id": HOLD_A, "user_id": 1})
        oe = call("/api/book", {"seat_id": HOLD_A, "user_id": 2})
        call("/api/hold", {"seat_id": HOLD_B, "user_id": 1})
        pg.query("UPDATE tickets SET held_until = now() - interval '1 second' WHERE showtime_id = %s AND seat_id = %s",
                 [SHOWTIME, HOLD_B])
        released = pg.query("SELECT release_expired_holds() AS n").scalar()
        hb = pg.query("SELECT status FROM tickets WHERE showtime_id = %s AND seat_id = %s",
                      [SHOWTIME, HOLD_B]).scalar()
        opt_flow = (oa["ok"], ob["ok"], oc["ok"], od["ok"], oe["ok"])
        print("optimistic hold flow:", opt_flow, "released:", released, "HOLD_B:", hb)
        if opt_flow != (True, False, False, True, False) or released < 1 or hb != "AVAILABLE":
            failures.append("optimistic hold flow failed: %s released=%s HOLD_B=%s" % (opt_flow, released, hb))
        pg.close()
    finally:
        server.terminate()
        server.wait(timeout=10)

    if failures:
        print("\nFAILED:\n  " + "\n  ".join(failures))
        sys.exit(1)
    print("\nAll checks passed.")


if __name__ == "__main__":
    main()
