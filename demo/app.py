#!/usr/bin/env python3
"""Cinema Ticket Booking: concurrency demo server (Demo Interface) on PostgreSQL.

Python standard library only (see pgwire.py). Run:

    PGPASSWORD=yourpassword python3 app.py        then open http://localhost:8000

Loads the shared schema/seed SQL (default: ../part2_sql_scripts/) together with the
Pessimistic Locking functions (../part3-pessimistic-locking/01_pessimistic_locking.sql)
and Optimistic Locking functions (../part4-optimistic-locking/02_optimistic_locking.sql).

Four booking modes:
  baseline     READ COMMITTED, no lock: check the seat, then write      -> double booking happens
  pessimistic  READ COMMITTED + hold_seats_pessimistic / confirm         -> others wait, then see 'booked'
  repeatable   REPEATABLE READ + retry on serialization failure (40001)  -> loser retries, then sees 'booked'
  optimistic   no lock; read version -> hold_seats_optimistic + confirm  -> loser gets a conflict message

The UNIQUE (showtime_id, seat_id) index on tickets is kept only in optimistic mode so baseline
reproduces double booking and pessimistic/repeatable prove locking or isolation alone prevents it.
"""
import json
import os
import random
import re
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pgwire

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

ROOT = Path(__file__).resolve().parent
REPO_ROOT = ROOT.parent
PART3_SQL = REPO_ROOT / "part3-pessimistic-locking" / "01_pessimistic_locking.sql"
PART4_SQL = REPO_ROOT / "part4-optimistic-locking" / "02_optimistic_locking.sql"

CONFIG = {
    "host": os.environ.get("PGHOST", "localhost"),
    "port": int(os.environ.get("PGPORT", "5432")),
    "user": os.environ.get("PGUSER", "postgres"),
    "password": os.environ.get("PGPASSWORD", ""),
    "database": os.environ.get("PGDATABASE", "cinema_demo"),
}
HOLD_SECONDS = int(os.environ.get("HOLD_SECONDS", "30"))
RACE_DELAY = float(os.environ.get("RACE_DELAY", "0.2"))     # seconds between "check" and "write"; 0 for benchmarks
MAX_RETRIES = 3
MODES = ("baseline", "pessimistic", "repeatable", "optimistic")

STATE = {"mode": "baseline", "users": [], "names": [], "version": "", "showtime": 1, "subtitle": ""}
RESET_LOCK = threading.Lock()


# ---------------------------------------------------------------- database
def db():
    conn = pgwire.connect(CONFIG["host"], CONFIG["port"], CONFIG["user"], CONFIG["password"],
                          CONFIG["database"])
    conn.query("SET lock_timeout = '10s'")
    return conn


def ensure_database():
    """Create the target database on first run."""
    try:
        db().close()
        return
    except pgwire.PgError as exc:
        if exc.sqlstate != "3D000":
            raise
    name = CONFIG["database"]
    if not re.fullmatch(r"[A-Za-z0-9_]+", name):
        raise SystemExit("PGDATABASE may only contain letters, digits and underscores")
    admin = pgwire.connect(CONFIG["host"], CONFIG["port"], CONFIG["user"], CONFIG["password"], "postgres")
    try:
        admin.query('CREATE DATABASE "%s"' % name)
    finally:
        admin.close()


class SetupError(pgwire.PgError):
    """The SQL files do not match what the demo needs. The message says what to fix."""

    def __init__(self, message):
        super().__init__({"C": "XX000", "M": message})

    def __str__(self):
        return self.message


DROP_ORDER = ("tickets", "booking_seats", "bookings", "seats", "showtimes", "rooms", "movies", "users")
REQUIRED_COLUMNS = {
    "users": ("user_id", "full_name"),
    "movies": ("movie_id", "title"),
    "showtimes": ("showtime_id", "movie_id", "room_name", "price"),
    "seats": ("seat_id", "room_name", "seat_number"),
    "bookings": ("booking_id", "user_id", "showtime_id", "status", "total_amount"),
    "tickets": ("ticket_id", "booking_id", "showtime_id", "seat_id", "status", "price", "held_until", "version"),
}


def sql_dir():
    """Use SQL_DIR if set, otherwise ../part2_sql_scripts/."""
    if os.environ.get("SQL_DIR"):
        return Path(os.environ["SQL_DIR"]).resolve()
    return REPO_ROOT / "part2_sql_scripts"


def check_contract(conn):
    have = {}
    for r in conn.query("SELECT table_name, column_name FROM information_schema.columns "
                        "WHERE table_schema = current_schema()").rows:
        have.setdefault(r["table_name"], set()).add(r["column_name"])
    problems = []
    for table, columns in REQUIRED_COLUMNS.items():
        if table not in have:
            problems.append("table '%s' does not exist" % table)
            continue
        missing = [c for c in columns if c not in have[table]]
        if missing:
            problems.append("table '%s' is missing column(s): %s" % (table, ", ".join(missing)))
    if not problems:
        if conn.query("SELECT count(*) AS n FROM users").scalar() < 2:
            problems.append("seed data needs at least 2 users")
        if conn.query("SELECT count(*) AS n FROM tickets").scalar() < 1:
            problems.append("seed data needs pre-seeded tickets")
    if problems:
        raise SetupError("SQL files in %s do not match what the demo needs: %s."
                         % (sql_dir(), "; ".join(problems)))


def drop_ticket_unique(conn):
    """Remove any UNIQUE (showtime_id, seat_id) on tickets, so each mode starts from a known state."""
    rows = conn.query(
        "SELECT i.relname AS index_name, c.conname AS constraint_name "
        "FROM pg_index x JOIN pg_class t ON t.oid = x.indrelid JOIN pg_class i ON i.oid = x.indexrelid "
        "LEFT JOIN pg_constraint c ON c.conindid = x.indexrelid AND c.contype = 'u' "
        "WHERE t.relname = 'tickets' AND t.relnamespace = current_schema()::regnamespace "
        "AND x.indisunique AND NOT x.indisprimary "
        "AND (SELECT array_agg(a.attname::text ORDER BY a.attname) FROM pg_attribute a "
        "     WHERE a.attrelid = t.oid AND a.attnum = ANY (x.indkey)) = ARRAY['seat_id', 'showtime_id']").rows
    for row in rows:
        if row["constraint_name"]:
            conn.query('ALTER TABLE tickets DROP CONSTRAINT "%s"' % row["constraint_name"].replace('"', '""'))
        else:
            conn.query('DROP INDEX "%s"' % row["index_name"].replace('"', '""'))


def reset(mode):
    """Rebuild schema, seed data, and PL/pgSQL functions. Only optimistic mode keeps UNIQUE on tickets."""
    with RESET_LOCK:
        folder = sql_dir()
        required_files = [folder / "schema.sql", folder / "seed.sql", PART3_SQL, PART4_SQL]
        missing = [str(p) for p in required_files if not p.exists()]
        if missing:
            raise SetupError("Missing required SQL file(s): %s" % ", ".join(missing))

        conn = db()
        try:
            conn.query("DROP TABLE IF EXISTS %s CASCADE" % ", ".join(DROP_ORDER))
            for path in required_files:
                conn.query(path.read_text(encoding="utf-8"))
            check_contract(conn)
            drop_ticket_unique(conn)
            if mode == "optimistic":       # the constraint is the safeguard only in this mode
                conn.query("CREATE UNIQUE INDEX uq_tickets_showtime_seat ON tickets (showtime_id, seat_id)")

            sh = conn.query(
                "SELECT sh.showtime_id, sh.room_name, m.title "
                "FROM showtimes sh JOIN movies m ON m.movie_id = sh.movie_id "
                "ORDER BY sh.showtime_id LIMIT 1"
            ).one()
            STATE["showtime"] = sh["showtime_id"]
            STATE["subtitle"] = "Concurrency Control Demo · %s · %s" % (sh["title"], sh["room_name"])
            user_rows = conn.query("SELECT user_id, full_name FROM users ORDER BY user_id").rows
            STATE["users"] = [(r["user_id"], r["full_name"]) for r in user_rows]
            STATE["names"] = [r["full_name"] for r in user_rows]
            STATE["version"] = conn.server_params.get("server_version", "").split(" ")[0]
            STATE["mode"] = mode
        finally:
            conn.close()


# ------------------------------------------------------------- booking logic
TICKET_SQL = (
    "SELECT t.ticket_id, t.seat_id, t.booking_id, t.status, t.price, t.version, "
    "s.seat_number, b.user_id AS holder_id, u.full_name AS holder, "
    "(t.status = 'HELD' AND t.held_until > clock_timestamp()) AS hold_active, "
    "GREATEST(0, CEIL(EXTRACT(EPOCH FROM (t.held_until - clock_timestamp()))))::int AS hold_left "
    "FROM tickets t "
    "JOIN seats s ON s.seat_id = t.seat_id "
    "LEFT JOIN bookings b ON b.booking_id = t.booking_id "
    "LEFT JOIN users u ON u.user_id = b.user_id "
    "WHERE t.showtime_id = %s AND t.seat_id = %s "
    "ORDER BY CASE t.status WHEN 'BOOKED' THEN 0 WHEN 'HELD' THEN 1 ELSE 2 END, t.ticket_id DESC "
    "LIMIT 1"
)


def fetch_ticket(conn, seat_id):
    return conn.query(TICKET_SQL, [STATE["showtime"], seat_id]).one()


def seat_label(conn, seat_id):
    return conn.query("SELECT seat_number FROM seats WHERE seat_id = %s", [seat_id]).scalar() or str(seat_id)


def block_reason(row, user_id):
    """None if `user_id` may book this seat now, else a human-readable reason."""
    if row["status"] == "BOOKED":
        return "Seat %s is already booked." % row["seat_number"]
    if row["status"] == "HELD" and row["hold_active"] and row["holder_id"] != user_id:
        return "Seat %s is held by %s for %ds more." % (row["seat_number"], row["holder"], row["hold_left"])
    return None


def ok(label, extra=""):
    return {"ok": True, "code": "booked", "message": "Booked seat %s.%s" % (label, extra)}


def fail(msg, code="rejected"):
    return {"ok": False, "code": code, "message": msg}


def map_error(code):
    if code in ("SEAT_ALREADY_HELD", "SEAT_ALREADY_BOOKED", "VERSION_CONFLICT", "DUPLICATE_TICKET",
                "SERIALIZATION_FAILURE", "BOOKING_ALREADY_CONFIRMED"):
        return "conflict"
    if code in ("LOCK_TIMEOUT", "LOCK_NOT_AVAILABLE"):
        return "timeout"
    if code == "DEADLOCK_DETECTED":
        return "deadlock"
    return "rejected"


def describe(exc):
    state = exc.sqlstate
    if state == "23505":
        return fail("Blocked by the UNIQUE constraint: this seat already has a ticket. "
                    "Booking rolled back.", "conflict")
    if state == "40001":
        return fail("Could not serialize access due to a concurrent update. Booking rolled back.", "conflict")
    if state == "55P03":
        return fail("Timed out waiting for another booking on this seat. Booking rolled back.", "timeout")
    if state == "40P01":
        return fail("Deadlock detected. Booking rolled back.", "deadlock")
    return fail("Database error: %s" % exc.message, "error")


def book_baseline(user_id, seat_id, conn=None):
    """READ COMMITTED, no lock: check, then insert new BOOKED ticket. Shows double booking."""
    conn = conn or db()
    try:
        conn.begin("READ COMMITTED")
        row = fetch_ticket(conn, seat_id)
        if not row:
            conn.rollback()
            return fail("Seat not found.")
        reason = block_reason(row, user_id)
        if reason:
            conn.rollback()
            return fail(reason)
        time.sleep(RACE_DELAY)                       # another user can slip in here
        booking_id = conn.query(
            "INSERT INTO bookings (user_id, showtime_id, status, total_amount) "
            "VALUES (%s, %s, 'CONFIRMED', %s) RETURNING booking_id",
            [user_id, STATE["showtime"], row["price"]]).scalar()
        conn.query(
            "INSERT INTO tickets (booking_id, showtime_id, seat_id, status, price, version) "
            "VALUES (%s, %s, %s, 'BOOKED', %s, 2)",
            [booking_id, STATE["showtime"], seat_id, row["price"]])
        conn.commit()
        return ok(row["seat_number"])
    except pgwire.PgError as exc:
        conn.rollback()
        return describe(exc)
    finally:
        conn.close()


def _pessimistic_once(conn, user_id, seat_id):
    existing = conn.query(
        "SELECT t.booking_id FROM tickets t JOIN bookings b ON b.booking_id = t.booking_id "
        "WHERE t.showtime_id = %s AND t.seat_id = %s AND t.status = 'HELD' "
        "AND t.held_until > clock_timestamp() AND b.user_id = %s LIMIT 1",
        [STATE["showtime"], seat_id, user_id]).one()
    if existing:
        time.sleep(RACE_DELAY)
        return conn.query("SELECT success, error_code, message FROM confirm_booking_pessimistic(%s, %s)",
                          [existing["booking_id"], user_id]).one()

    hold_res = conn.query(
        "SELECT success, error_code, message, booking_id "
        "FROM hold_seats_pessimistic(%s, %s, ARRAY[%s], %s, 'WAIT', 10000)",
        [user_id, STATE["showtime"], seat_id, HOLD_SECONDS]).one()
    if not hold_res["success"]:
        return hold_res
    time.sleep(RACE_DELAY)                           # holds FOR UPDATE OF t row lock across check
    return conn.query("SELECT success, error_code, message FROM confirm_booking_pessimistic(%s, %s)",
                      [hold_res["booking_id"], user_id]).one()


def book_pessimistic(user_id, seat_id, conn=None):
    """Lock the ticket row first via hold_seats_pessimistic, then confirm."""
    conn = conn or db()
    try:
        conn.begin("READ COMMITTED")
        res = _pessimistic_once(conn, user_id, seat_id)
        if res["success"]:
            label = seat_label(conn, seat_id)
            conn.commit()
            return ok(label)
        conn.rollback()
        return fail(res["message"], map_error(res["error_code"]))
    except pgwire.PgError as exc:
        conn.rollback()
        return describe(exc)
    finally:
        conn.close()


def book_repeatable(user_id, seat_id, conn=None):
    """REPEATABLE READ: PostgreSQL aborts the later writer (40001); the app retries the transaction."""
    conn = conn or db()
    retries = 0
    try:
        while True:
            try:
                conn.begin("REPEATABLE READ")
                res = _pessimistic_once(conn, user_id, seat_id)
                if res["success"]:
                    label = seat_label(conn, seat_id)
                    conn.commit()
                    out = ok(label, " (after %d retry)" % retries if retries else "")
                    out["retries"] = retries
                    return out
                conn.rollback()
                if res["error_code"] == "SERIALIZATION_FAILURE" and retries < MAX_RETRIES:
                    retries += 1
                    time.sleep(random.uniform(0.01, 0.05))
                    continue
                out = fail(res["message"], map_error(res["error_code"]))
                out["retries"] = retries
                return out
            except pgwire.PgError as exc:
                conn.rollback()
                if exc.sqlstate == "40001" and retries < MAX_RETRIES:
                    retries += 1
                    time.sleep(random.uniform(0.01, 0.05))
                    continue
                out = describe(exc)
                out["retries"] = retries
                return out
    finally:
        conn.close()


def book_optimistic(user_id, seat_id, conn=None):
    """Read version with no lock, then hold + confirm via Optimistic Locking functions."""
    conn = conn or db()
    try:
        row = fetch_ticket(conn, seat_id)            # plain read, no lock, no open transaction
        if not row:
            return fail("Seat not found.")
        reason = block_reason(row, user_id)
        if reason:
            return fail(reason)
        time.sleep(RACE_DELAY)
        conn.begin("READ COMMITTED")
        if row["status"] == "HELD" and row["hold_active"] and row["holder_id"] == user_id:
            res = conn.query(
                "SELECT success, error_code, message "
                "FROM confirm_booking_optimistic(%s, %s, ARRAY[%s], ARRAY[%s])",
                [row["booking_id"], user_id, seat_id, row["version"]]).one()
        else:
            hold_res = conn.query(
                "SELECT success, error_code, message, booking_id, new_versions[1] AS new_version "
                "FROM hold_seats_optimistic(%s, %s, ARRAY[%s], ARRAY[%s], %s)",
                [user_id, STATE["showtime"], seat_id, row["version"], HOLD_SECONDS]).one()
            if not hold_res["success"]:
                conn.rollback()
                return fail(hold_res["message"], map_error(hold_res["error_code"]))
            res = conn.query(
                "SELECT success, error_code, message "
                "FROM confirm_booking_optimistic(%s, %s, ARRAY[%s], ARRAY[%s])",
                [hold_res["booking_id"], user_id, seat_id, hold_res["new_version"]]).one()
        if res["success"]:
            conn.commit()
            return ok(row["seat_number"])
        conn.rollback()
        return fail(res["message"], map_error(res["error_code"]))
    except pgwire.PgError as exc:
        conn.rollback()
        return describe(exc)
    finally:
        conn.close()


BOOKERS = {"baseline": book_baseline, "pessimistic": book_pessimistic,
           "repeatable": book_repeatable, "optimistic": book_optimistic}


def hold_seat(user_id, seat_id):
    conn = db()
    try:
        if STATE["mode"] == "optimistic":
            row = fetch_ticket(conn, seat_id)
            if not row:
                return fail("Seat not found.")
            conn.begin("READ COMMITTED")
            res = conn.query(
                "SELECT success, error_code, message FROM hold_seats_optimistic(%s, %s, ARRAY[%s], ARRAY[%s], %s)",
                [user_id, STATE["showtime"], seat_id, row["version"], HOLD_SECONDS]).one()
        else:
            conn.begin("READ COMMITTED")
            res = conn.query(
                "SELECT success, error_code, message FROM hold_seats_pessimistic(%s, %s, ARRAY[%s], %s, 'WAIT', 10000)",
                [user_id, STATE["showtime"], seat_id, HOLD_SECONDS]).one()
        if res["success"]:
            conn.commit()
            return {"ok": True, "code": "held", "message": res["message"]}
        conn.rollback()
        return fail(res["message"], map_error(res["error_code"]))
    except pgwire.PgError as exc:
        conn.rollback()
        return describe(exc)
    finally:
        conn.close()


def release_seat(user_id, seat_id):
    conn = db()
    try:
        conn.begin("READ COMMITTED")
        existing = conn.query(
            "SELECT t.booking_id FROM tickets t JOIN bookings b ON b.booking_id = t.booking_id "
            "WHERE t.showtime_id = %s AND t.seat_id = %s AND t.status = 'HELD' AND b.user_id = %s LIMIT 1",
            [STATE["showtime"], seat_id, user_id]).one()
        if not existing:
            conn.rollback()
            return fail("You do not hold this seat.")
        res = conn.query("SELECT success, error_code, message FROM cancel_booking_pessimistic(%s, %s)",
                         [existing["booking_id"], user_id]).one()
        if res["success"]:
            conn.commit()
            return {"ok": True, "code": "released", "message": res["message"]}
        conn.rollback()
        return fail(res["message"], map_error(res["error_code"]))
    except pgwire.PgError as exc:
        conn.rollback()
        return describe(exc)
    finally:
        conn.close()


def run_booking(mode, user_id, seat_id, conn=None):
    try:
        return BOOKERS[mode](user_id, seat_id, conn)
    except (pgwire.PgError, OSError) as exc:
        return fail("Error: %s" % exc, "error")


def race(seat_id, n, mode):
    """Fire n booking requests for one seat at the same instant."""
    n = max(2, min(int(n), len(STATE["users"])))
    barrier = threading.Barrier(n)
    results = [None] * n

    def worker(i):
        uid, uname = STATE["users"][i]
        try:
            conn = db()                     # connect first, so connection setup is not part of the race
        except (pgwire.PgError, OSError) as exc:
            conn = None
            failure = fail("Error: %s" % exc, "error")
        barrier.wait()
        started = time.perf_counter()
        res = run_booking(mode, uid, seat_id, conn) if conn else failure
        res["user"] = uname
        res["ms"] = round((time.perf_counter() - started) * 1000)
        results[i] = res

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(n)]
    started = time.perf_counter()
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    return {"results": results, "total_ms": round((time.perf_counter() - started) * 1000)}


# ------------------------------------------------------------------- views
SNAPSHOT_SQL = (
    "SELECT DISTINCT ON (s.seat_id) "
    "s.seat_id, s.seat_number, t.version, u.full_name AS holder, "
    "CASE "
    "    WHEN t.status = 'BOOKED' THEN 'booked' "
    "    WHEN t.status = 'HELD' AND t.held_until > clock_timestamp() THEN 'held' "
    "    ELSE 'available' "
    "END AS status, "
    "GREATEST(0, CEIL(EXTRACT(EPOCH FROM (t.held_until - clock_timestamp()))))::int AS hold_left "
    "FROM seats s "
    "JOIN showtimes sh ON sh.room_name = s.room_name "
    "JOIN tickets t ON t.showtime_id = sh.showtime_id AND t.seat_id = s.seat_id "
    "LEFT JOIN bookings b ON b.booking_id = t.booking_id "
    "LEFT JOIN users u ON u.user_id = b.user_id "
    "WHERE sh.showtime_id = %s "
    "ORDER BY s.seat_id, CASE t.status WHEN 'BOOKED' THEN 0 WHEN 'HELD' THEN 1 ELSE 2 END, t.ticket_id DESC"
)


def snapshot():
    with RESET_LOCK:
        conn = db()
        try:
            owners = {}
            for row in conn.query(
                    "SELECT t.seat_id, u.full_name FROM tickets t "
                    "JOIN bookings b ON b.booking_id = t.booking_id "
                    "JOIN users u ON u.user_id = b.user_id "
                    "WHERE t.showtime_id = %s AND t.status = 'BOOKED' ORDER BY t.ticket_id",
                    [STATE["showtime"]]).rows:
                owners.setdefault(row["seat_id"], []).append(row["full_name"])
            seats, double = [], 0
            for s in conn.query(SNAPSHOT_SQL, [STATE["showtime"]]).rows:
                tickets = owners.get(s["seat_id"], [])
                is_double = len(tickets) > 1
                double += is_double
                held = s["status"] == "held"
                seats.append({"id": s["seat_id"], "label": s["seat_number"], "row": s["seat_number"][0],
                              "status": s["status"], "double": is_double, "version": s["version"],
                              "held_by": s["holder"] if held else None,
                              "hold_left": s["hold_left"] if held else 0, "tickets": tickets})
            total = conn.query("SELECT count(*) AS n FROM tickets WHERE showtime_id = %s AND status = 'BOOKED'",
                               [STATE["showtime"]]).scalar()
            return {"mode": STATE["mode"], "hold_seconds": HOLD_SECONDS, "subtitle": STATE["subtitle"],
                    "users": STATE["names"][:4], "seats": seats,
                    "stats": {"tickets": total, "double_booked_seats": double},
                    "db": {"version": STATE["version"], "host": CONFIG["host"], "port": CONFIG["port"],
                           "name": CONFIG["database"]}}
        finally:
            conn.close()


# -------------------------------------------------------------------- http
class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        pass

    def send_json(self, payload, status=200):
        body = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        try:
            if self.path in ("/", "/index.html"):
                body = (ROOT / "index.html").read_bytes()
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            elif self.path.startswith("/api/seats"):
                self.send_json(snapshot())
            else:
                self.send_json({"error": "not found"}, 404)
        except (pgwire.PgError, OSError) as exc:
            self.send_json({"ok": False, "message": "Database unavailable: %s" % exc}, 503)

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        try:
            data = json.loads(self.rfile.read(length) or b"{}")
            path = self.path
            if path == "/api/mode":
                if data.get("mode") not in MODES:
                    return self.send_json({"error": "unknown mode"}, 400)
                reset(data["mode"])
                return self.send_json({"ok": True})
            if path == "/api/reset":
                reset(STATE["mode"])
                return self.send_json({"ok": True})
            seat_id = int(data["seat_id"])
            if path == "/api/hold":
                return self.send_json(hold_seat(int(data["user_id"]), seat_id))
            if path == "/api/release":
                return self.send_json(release_seat(int(data["user_id"]), seat_id))
            if path == "/api/book":
                return self.send_json(run_booking(STATE["mode"], int(data["user_id"]), seat_id))
            if path == "/api/race":
                return self.send_json(race(seat_id, data.get("n", 2), STATE["mode"]))
            self.send_json({"error": "not found"}, 404)
        except (KeyError, ValueError, TypeError) as exc:
            self.send_json({"error": "bad request: %s" % exc}, 400)
        except (pgwire.PgError, OSError) as exc:
            self.send_json({"ok": False, "code": "error", "message": "Database error: %s" % exc}, 500)


def main():
    try:
        ensure_database()
        reset("baseline")
    except SetupError as exc:
        sys.exit("Setup problem: %s" % exc)
    except (pgwire.PgError, OSError) as exc:
        sys.exit("Cannot connect to PostgreSQL at %s:%s as user '%s' (database '%s'): %s\n"
                 "Set PGHOST, PGPORT, PGUSER, PGPASSWORD and PGDATABASE, then run again."
                 % (CONFIG["host"], CONFIG["port"], CONFIG["user"], CONFIG["database"], exc))
    port = int(os.environ.get("PORT", "8000"))
    server = ThreadingHTTPServer(("0.0.0.0", port), Handler)
    server.daemon_threads = True
    print("PostgreSQL %s at %s:%s, database '%s'" % (STATE["version"], CONFIG["host"], CONFIG["port"],
                                                    CONFIG["database"]))
    print("SQL files from %s (+ Part 3 & Part 4 functions)" % sql_dir())
    print("Cinema demo running at http://localhost:%d  (Ctrl+C to stop)" % port)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
