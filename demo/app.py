#!/usr/bin/env python3
"""CineLock — Cinema Ticket Booking web app (PostgreSQL + Python stdlib only).

Run:
    PGPASSWORD=yourpassword py demo/app.py   # then open http://localhost:8000

Uses ../part2_sql_scripts/{schema,seed}.sql together with the locking functions from
../part3-pessimistic-locking/01_pessimistic_locking.sql and
../part4-optimistic-locking/02_optimistic_locking.sql.
"""
import base64
import hashlib
import hmac
import json
import os
import random
import re
import secrets
import sys
import threading
import time
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import pgwire

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

ROOT = Path(__file__).resolve().parent
REPO_ROOT = ROOT.parent
SCHEMA_DIR = Path(os.environ.get("SQL_DIR", str(REPO_ROOT / "part2_sql_scripts"))).resolve()
PART3_SQL = REPO_ROOT / "part3-pessimistic-locking" / "01_pessimistic_locking.sql"
PART4_SQL = REPO_ROOT / "part4-optimistic-locking" / "02_optimistic_locking.sql"

CONFIG = {
    "host": os.environ.get("PGHOST", "127.0.0.1"),
    "port": int(os.environ.get("PGPORT", "5432")),
    "user": os.environ.get("PGUSER", "postgres"),
    "password": os.environ.get("PGPASSWORD", ""),
    "database": os.environ.get("PGDATABASE", "cinema_booking_app"),
}
HOLD_SECONDS = int(os.environ.get("HOLD_SECONDS", "300"))
RACE_DELAY = float(os.environ.get("RACE_DELAY", "0.2"))
MAX_RETRIES = 3
MAX_SEATS_PER_BOOKING = 8
COOKIE_NAME = "cinelock_session"
SESSION_TTL = 86400
SESSION_SECRET = os.environ.get("SESSION_SECRET", secrets.token_hex(32)).encode("utf-8")

MODES = ("baseline", "pessimistic", "repeatable", "optimistic")
BOOKING_MODES = ("optimistic", "pessimistic")
PAYMENT_METHODS = ("qr", "momo", "card")

STATE = {"version": ""}
RESET_LOCK = threading.Lock()
SWEEP_LOCK = threading.Lock()
_LAST_SWEEP = 0.0

POSTER_THEMES = {
    "Interstellar": {
        "genre": "Khoa học viễn tưởng · Phiêu lưu",
        "rating": "T13",
        "gradient": "linear-gradient(135deg, #0f2027 0%, #203a43 45%, #c58b32 100%)",
    },
    "Dune: Part Two": {
        "genre": "Khoa học viễn tưởng · Hành động",
        "rating": "T16",
        "gradient": "linear-gradient(135deg, #3c1e10 0%, #9b4f21 55%, #e2b15d 100%)",
    },
    "Oppenheimer": {
        "genre": "Tiểu sử · Chính kịch",
        "rating": "T18",
        "gradient": "linear-gradient(135deg, #1a1118 0%, #7d2520 55%, #f08a24 100%)",
    },
}
DEFAULT_THEME = {
    "genre": "Điện ảnh",
    "rating": "P",
    "gradient": "linear-gradient(135deg, #1e293b 0%, #4338ca 100%)",
}


# ------------------------------------------------------------------ helpers
def hash_password(pw: str) -> str:
    salt = secrets.token_bytes(16)
    dk = hashlib.pbkdf2_hmac("sha256", pw.encode("utf-8"), salt, 120_000)
    return "%s:%s" % (salt.hex(), dk.hex())


def verify_password(pw: str, stored: str) -> bool:
    if not stored or ":" not in stored:
        return False
    salt_hex, dk_hex = stored.split(":", 1)
    try:
        salt = bytes.fromhex(salt_hex)
        expected = bytes.fromhex(dk_hex)
    except ValueError:
        return False
    got = hashlib.pbkdf2_hmac("sha256", pw.encode("utf-8"), salt, 120_000)
    return hmac.compare_digest(got, expected)


def sign_session(user_id: int) -> str:
    payload = json.dumps({"uid": user_id, "exp": int(time.time()) + SESSION_TTL}, separators=(",", ":")).encode()
    b64 = base64.urlsafe_b64encode(payload).rstrip(b"=").decode("ascii")
    sig = hmac.new(SESSION_SECRET, b64.encode("ascii"), hashlib.sha256).hexdigest()
    return "%s.%s" % (b64, sig)


def parse_session(cookie_header: str):
    if not cookie_header:
        return None
    jar = SimpleCookie()
    try:
        jar.load(cookie_header)
    except Exception:
        return None
    morsel = jar.get(COOKIE_NAME)
    if not morsel or "." not in morsel.value:
        return None
    b64, sig = morsel.value.rsplit(".", 1)
    expected = hmac.new(SESSION_SECRET, b64.encode("ascii"), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(sig, expected):
        return None
    try:
        pad = "=" * (-len(b64) % 4)
        data = json.loads(base64.urlsafe_b64decode(b64 + pad).decode("utf-8"))
        if int(data.get("exp", 0)) < int(time.time()):
            return None
        return int(data["uid"])
    except Exception:
        return None


def session_cookie(token: str, max_age: int = SESSION_TTL) -> str:
    # shortcut: add Secure flag when served behind HTTPS
    return "%s=%s; HttpOnly; SameSite=Lax; Path=/; Max-Age=%d" % (COOKIE_NAME, token, max_age)


def int_array_sql(values) -> tuple[str, list[int]]:
    if not isinstance(values, list) or not values:
        raise ValueError("Danh sách ghế phải là mảng không rỗng.")
    out = []
    for v in values:
        if isinstance(v, bool) or not isinstance(v, int):
            raise ValueError("Mã ghế / version phải là số nguyên.")
        out.append(v)
    return "ARRAY[" + ",".join(["%s"] * len(out)) + "]", out


def parse_int_csv(text) -> list[int]:
    if not text:
        return []
    return [int(x) for x in str(text).split(",") if x]


def parse_label_csv(text) -> list[str]:
    if not text:
        return []
    return [x.strip() for x in str(text).split(",") if x.strip()]


def map_error(code: str) -> tuple[str, int]:
    if code in ("SEAT_ALREADY_HELD", "SEAT_ALREADY_BOOKED", "VERSION_CONFLICT", "DUPLICATE_TICKET",
                "SERIALIZATION_FAILURE", "BOOKING_ALREADY_CONFIRMED", "BOOKING_NOT_ACTIVE", "HOLD_EXPIRED"):
        return "conflict", 409
    if code in ("LOCK_TIMEOUT", "LOCK_NOT_AVAILABLE"):
        return "timeout", 409
    if code == "DEADLOCK_DETECTED":
        return "deadlock", 409
    if code == "UNAUTHORIZED_BOOKING":
        return "forbidden", 403
    if code in ("BOOKING_NOT_FOUND", "SHOWTIME_NOT_FOUND", "SEAT_NOT_FOUND", "USER_NOT_FOUND"):
        return "not_found", 404
    return "bad_request", 400


def describe_pg_error(exc: pgwire.PgError) -> tuple[dict, int]:
    st = exc.sqlstate
    if st == "23505":
        return {"ok": False, "code": "conflict", "error_code": "DUPLICATE_TICKET",
                "message": "Xung đột dữ liệu: ghế này đã có vé."}, 409
    if st == "40001":
        return {"ok": False, "code": "conflict", "error_code": "SERIALIZATION_FAILURE",
                "message": "Xung đột mức cô lập giao dịch, vui lòng thử lại."}, 409
    if st == "55P03":
        return {"ok": False, "code": "timeout", "error_code": "LOCK_TIMEOUT",
                "message": "Quá thời gian chờ khóa dữ liệu, vui lòng thử lại."}, 409
    if st == "40P01":
        return {"ok": False, "code": "deadlock", "error_code": "DEADLOCK_DETECTED",
                "message": "Phát hiện xung đột khóa (deadlock), giao dịch đã được rollback."}, 409
    return {"ok": False, "code": "error", "error_code": st,
            "message": "Lỗi cơ sở dữ liệu: %s" % exc.message}, 500


# ----------------------------------------------------------------- database
def db():
    conn = pgwire.connect(CONFIG["host"], CONFIG["port"], CONFIG["user"], CONFIG["password"], CONFIG["database"])
    conn.query("SET lock_timeout = '10s'")
    return conn


def ensure_database():
    try:
        db().close()
        return
    except pgwire.PgError as exc:
        if exc.sqlstate != "3D000":
            raise
    name = CONFIG["database"]
    if not re.fullmatch(r"[A-Za-z0-9_]+", name):
        raise SystemExit("PGDATABASE chỉ được chứa chữ cái, chữ số và dấu gạch dưới.")
    admin = pgwire.connect(CONFIG["host"], CONFIG["port"], CONFIG["user"], CONFIG["password"], "postgres")
    try:
        admin.query('CREATE DATABASE "%s"' % name)
    finally:
        admin.close()


def drop_ticket_unique(conn):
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


def has_ticket_unique(conn) -> bool:
    return conn.query(
        "SELECT count(*) AS n "
        "FROM pg_index x JOIN pg_class t ON t.oid = x.indrelid "
        "WHERE t.relname = 'tickets' AND t.relnamespace = current_schema()::regnamespace "
        "AND x.indisunique AND NOT x.indisprimary "
        "AND (SELECT array_agg(a.attname::text ORDER BY a.attname) FROM pg_attribute a "
        "     WHERE a.attrelid = t.oid AND a.attnum = ANY (x.indkey)) = ARRAY['seat_id', 'showtime_id']"
    ).scalar() > 0


def ensure_ticket_unique(conn) -> bool:
    if has_ticket_unique(conn):
        return True
    dups = conn.query(
        "SELECT count(*) AS n FROM ("
        "  SELECT 1 FROM tickets GROUP BY showtime_id, seat_id HAVING count(*) > 1"
        ") d"
    ).scalar()
    if dups == 0:
        conn.query("CREATE UNIQUE INDEX uq_tickets_showtime_seat ON tickets (showtime_id, seat_id)")
        return True
    return False


def init_database(force_reset: bool = False):
    with RESET_LOCK:
        required = [SCHEMA_DIR / "schema.sql", SCHEMA_DIR / "seed.sql", PART3_SQL, PART4_SQL]
        missing = [str(p) for p in required if not p.exists()]
        if missing:
            raise SystemExit("Thiếu file SQL bắt buộc: %s" % ", ".join(missing))

        conn = db()
        try:
            exists = conn.query("SELECT to_regclass('public.users') AS t").scalar() is not None
            if force_reset or not exists:
                conn.query((SCHEMA_DIR / "schema.sql").read_text(encoding="utf-8"))
                conn.query((SCHEMA_DIR / "seed.sql").read_text(encoding="utf-8"))
                conn.query("ALTER TABLE users ADD COLUMN IF NOT EXISTS password_hash TEXT")

                # Enrich catalog idempotently so the movie picker feels complete without altering seed.sql.
                movie_count = conn.query("SELECT count(*) AS n FROM movies").scalar()
                if movie_count < 3:
                    conn.query(
                        "INSERT INTO movies (title, duration_minutes) "
                        "SELECT 'Oppenheimer', 180 WHERE NOT EXISTS (SELECT 1 FROM movies WHERE title = 'Oppenheimer')"
                    )
                    m_inter = conn.query("SELECT movie_id FROM movies WHERE title = 'Interstellar' LIMIT 1").scalar()
                    m_dune = conn.query("SELECT movie_id FROM movies WHERE title = 'Dune: Part Two' LIMIT 1").scalar()
                    m_opp = conn.query("SELECT movie_id FROM movies WHERE title = 'Oppenheimer' LIMIT 1").scalar()
                    if m_inter:
                        conn.query(
                            "INSERT INTO showtimes (movie_id, room_name, start_time, price) "
                            "VALUES (%s, 'Room 1', NOW() + INTERVAL '1 day 2 hours 30 minutes', 95000)",
                            [m_inter],
                        )
                    if m_dune:
                        conn.query(
                            "INSERT INTO showtimes (movie_id, room_name, start_time, price) "
                            "VALUES (%s, 'Room 1', NOW() + INTERVAL '1 day' - INTERVAL '3 hours', 100000)",
                            [m_dune],
                        )
                    if m_opp:
                        conn.query(
                            "INSERT INTO showtimes (movie_id, room_name, start_time, price) "
                            "VALUES (%s, 'Room 2', NOW() + INTERVAL '2 days 2 hours', 110000)",
                            [m_opp],
                        )
                    conn.query(
                        "INSERT INTO tickets (showtime_id, seat_id, status, price, version) "
                        "SELECT sh.showtime_id, s.seat_id, 'AVAILABLE', sh.price, 1 "
                        "FROM showtimes sh JOIN seats s ON s.room_name = sh.room_name "
                        "ON CONFLICT (showtime_id, seat_id) DO NOTHING"
                    )

                demo_hash = hash_password("123456")
                conn.query(
                    "UPDATE users SET password_hash = %s WHERE password_hash IS NULL AND email LIKE 'user%%@example.com'",
                    [demo_hash],
                )
            else:
                conn.query("ALTER TABLE users ADD COLUMN IF NOT EXISTS password_hash TEXT")

            # Always ensure locking functions are loaded and up to date.
            conn.query(PART3_SQL.read_text(encoding="utf-8"))
            conn.query(PART4_SQL.read_text(encoding="utf-8"))
            STATE["version"] = conn.server_params.get("server_version", "").split(" ")[0]
        finally:
            conn.close()


def maybe_sweep_expired(conn, force: bool = False):
    global _LAST_SWEEP
    now = time.monotonic()
    if not force and (now - _LAST_SWEEP) < 3.0:
        return
    if not SWEEP_LOCK.acquire(blocking=force):
        return
    try:
        if force or (time.monotonic() - _LAST_SWEEP) >= 3.0:
            conn.query("SELECT release_expired_holds()")
            _LAST_SWEEP = time.monotonic()
    finally:
        SWEEP_LOCK.release()


def get_current_user(handler, conn):
    uid = parse_session(handler.headers.get("Cookie", ""))
    if uid is None:
        return None
    row = conn.query("SELECT user_id, full_name, email FROM users WHERE user_id = %s", [uid]).one()
    if not row:
        return None
    return {"id": row["user_id"], "full_name": row["full_name"], "email": row["email"]}


# ------------------------------------------------------------ booking helpers
def query_booking_receipt(conn, booking_id: int, payment_method: str = "qr") -> dict:
    row = conn.query(
        "SELECT b.booking_id, b.status, b.total_amount, u.full_name AS user_name, "
        "       m.title AS movie_title, sh.room_name, "
        "       to_char(sh.start_time AT TIME ZONE 'Asia/Ho_Chi_Minh', 'HH24:MI') AS time_label, "
        "       to_char(sh.start_time AT TIME ZONE 'Asia/Ho_Chi_Minh', 'DD/MM/YYYY') AS date_label, "
        "       COALESCE(string_agg(s.seat_number, ', ' ORDER BY s.seat_id), '') AS seat_labels_csv "
        "FROM bookings b "
        "JOIN users u ON u.user_id = b.user_id "
        "JOIN showtimes sh ON sh.showtime_id = b.showtime_id "
        "JOIN movies m ON m.movie_id = sh.movie_id "
        "LEFT JOIN tickets t ON t.booking_id = b.booking_id "
        "LEFT JOIN seats s ON s.seat_id = t.seat_id "
        "WHERE b.booking_id = %s "
        "GROUP BY b.booking_id, u.full_name, m.title, sh.room_name, sh.start_time",
        [booking_id],
    ).one()
    return {
        "id": row["booking_id"],
        "code": "BK-%04d" % row["booking_id"],
        "status": row["status"],
        "user_name": row["user_name"],
        "movie_title": row["movie_title"],
        "room_name": row["room_name"],
        "time_label": row["time_label"],
        "date_label": row["date_label"],
        "seat_labels": parse_label_csv(row["seat_labels_csv"]),
        "total_amount": float(row["total_amount"]),
        "payment_method": payment_method,
    }


def query_active_booking(conn, user_id: int, showtime_id: int):
    b = conn.query(
        "SELECT b.booking_id, b.total_amount, "
        "       COALESCE(string_agg(t.seat_id::text, ',' ORDER BY t.seat_id), '') AS seat_ids_csv, "
        "       COALESCE(string_agg(s.seat_number, ',' ORDER BY t.seat_id), '') AS seat_labels_csv, "
        "       COALESCE(string_agg(t.version::text, ',' ORDER BY t.seat_id), '') AS versions_csv, "
        "       GREATEST(0, FLOOR(EXTRACT(EPOCH FROM (MIN(t.held_until) - clock_timestamp()))))::int AS expires_in "
        "FROM bookings b "
        "JOIN tickets t ON t.booking_id = b.booking_id "
        "JOIN seats s ON s.seat_id = t.seat_id "
        "WHERE b.user_id = %s AND b.showtime_id = %s AND b.status = 'HELD' "
        "  AND t.status = 'HELD' AND t.held_until > clock_timestamp() "
        "GROUP BY b.booking_id "
        "ORDER BY b.booking_id DESC LIMIT 1",
        [user_id, showtime_id],
    ).one()
    if not b or not b["seat_ids_csv"]:
        return None
    return {
        "id": b["booking_id"],
        "code": "BK-%04d" % b["booking_id"],
        "seat_ids": parse_int_csv(b["seat_ids_csv"]),
        "seat_labels": parse_label_csv(b["seat_labels_csv"]),
        "versions": parse_int_csv(b["versions_csv"]),
        "total_amount": float(b["total_amount"]),
        "expires_in_seconds": b["expires_in"],
    }


# ------------------------------------------------------------ demo race logic
def _race_worker_book(mode: str, user_id: int, showtime_id: int, seat_id: int, conn) -> dict:
    try:
        if mode == "baseline":
            conn.begin("READ COMMITTED")
            row = conn.query(
                "SELECT t.status, t.price, s.seat_number "
                "FROM tickets t JOIN seats s ON s.seat_id = t.seat_id "
                "WHERE t.showtime_id = %s AND t.seat_id = %s "
                "ORDER BY CASE t.status WHEN 'BOOKED' THEN 0 WHEN 'HELD' THEN 1 ELSE 2 END, t.ticket_id DESC LIMIT 1",
                [showtime_id, seat_id],
            ).one()
            if not row:
                conn.rollback()
                return {"ok": False, "code": "not_found", "message": "Không tìm thấy ghế.", "retries": 0}
            if row["status"] == "BOOKED":
                conn.rollback()
                return {"ok": False, "code": "conflict", "message": "Ghế %s đã được đặt." % row["seat_number"], "retries": 0}
            time.sleep(RACE_DELAY)
            bid = conn.query(
                "INSERT INTO bookings (user_id, showtime_id, status, total_amount) "
                "VALUES (%s, %s, 'CONFIRMED', %s) RETURNING booking_id",
                [user_id, showtime_id, row["price"]],
            ).scalar()
            conn.query(
                "INSERT INTO tickets (booking_id, showtime_id, seat_id, status, price, version) "
                "VALUES (%s, %s, %s, 'BOOKED', %s, 2)",
                [bid, showtime_id, seat_id, row["price"]],
            )
            conn.commit()
            return {"ok": True, "code": "booked", "message": "Đã đặt ghế %s." % row["seat_number"], "retries": 0}

        if mode == "optimistic":
            row = conn.query(
                "SELECT t.version, s.seat_number FROM tickets t JOIN seats s ON s.seat_id = t.seat_id "
                "WHERE t.showtime_id = %s AND t.seat_id = %s "
                "ORDER BY CASE t.status WHEN 'BOOKED' THEN 0 WHEN 'HELD' THEN 1 ELSE 2 END, t.ticket_id DESC LIMIT 1",
                [showtime_id, seat_id],
            ).one()
            if not row:
                return {"ok": False, "code": "not_found", "message": "Không tìm thấy ghế.", "retries": 0}
            time.sleep(RACE_DELAY)
            conn.begin("READ COMMITTED")
            h = conn.query(
                "SELECT success, error_code, message, booking_id, new_versions[1] AS new_version "
                "FROM hold_seats_optimistic(%s, %s, ARRAY[%s], ARRAY[%s], %s)",
                [user_id, showtime_id, seat_id, row["version"], HOLD_SECONDS],
            ).one()
            if not h["success"]:
                conn.rollback()
                return {"ok": False, "code": map_error(h["error_code"])[0], "message": h["message"], "retries": 0}
            c = conn.query(
                "SELECT success, error_code, message FROM confirm_booking_optimistic(%s, %s, ARRAY[%s], ARRAY[%s])",
                [h["booking_id"], user_id, seat_id, h["new_version"]],
            ).one()
            if c["success"]:
                conn.commit()
                return {"ok": True, "code": "booked", "message": "Đã đặt ghế %s." % row["seat_number"], "retries": 0}
            conn.rollback()
            return {"ok": False, "code": map_error(c["error_code"])[0], "message": c["message"], "retries": 0}

        # pessimistic / repeatable
        retries = 0
        iso = "REPEATABLE READ" if mode == "repeatable" else "READ COMMITTED"
        while True:
            try:
                conn.begin(iso)
                conn.query(
                    "SELECT 1 FROM tickets WHERE showtime_id = %s AND seat_id = %s LIMIT 1",
                    [showtime_id, seat_id],
                )
                h = conn.query(
                    "SELECT success, error_code, message, booking_id "
                    "FROM hold_seats_pessimistic(%s, %s, ARRAY[%s], %s, 'WAIT', 10000)",
                    [user_id, showtime_id, seat_id, HOLD_SECONDS],
                ).one()
                if not h["success"]:
                    conn.rollback()
                    if mode == "repeatable" and h["error_code"] == "SERIALIZATION_FAILURE" and retries < MAX_RETRIES:
                        retries += 1
                        time.sleep(random.uniform(0.01, 0.05))
                        continue
                    return {"ok": False, "code": map_error(h["error_code"])[0], "message": h["message"], "retries": retries}
                time.sleep(RACE_DELAY)
                c = conn.query(
                    "SELECT success, error_code, message FROM confirm_booking_pessimistic(%s, %s)",
                    [h["booking_id"], user_id],
                ).one()
                if c["success"]:
                    label = conn.query("SELECT seat_number FROM seats WHERE seat_id = %s", [seat_id]).scalar()
                    conn.commit()
                    return {"ok": True, "code": "booked", "message": "Đã đặt ghế %s." % label, "retries": retries}
                conn.rollback()
                if mode == "repeatable" and c["error_code"] == "SERIALIZATION_FAILURE" and retries < MAX_RETRIES:
                    retries += 1
                    time.sleep(random.uniform(0.01, 0.05))
                    continue
                return {"ok": False, "code": map_error(c["error_code"])[0], "message": c["message"], "retries": retries}
            except pgwire.PgError as exc:
                conn.rollback()
                if mode == "repeatable" and exc.sqlstate == "40001" and retries < MAX_RETRIES:
                    retries += 1
                    time.sleep(random.uniform(0.01, 0.05))
                    continue
                body, _ = describe_pg_error(exc)
                body["retries"] = retries
                return body
    except pgwire.PgError as exc:
        conn.rollback()
        body, _ = describe_pg_error(exc)
        body["retries"] = 0
        return body
    finally:
        conn.close()


def run_demo_race(showtime_id: int, seat_id: int, n: int, mode: str) -> dict:
    # shortcut: unauthenticated demo endpoint for classroom concurrency testing, guard or remove before production
    with RESET_LOCK:
        ctrl = db()
        try:
            users = ctrl.query(
                "SELECT user_id, full_name FROM users WHERE email LIKE 'user%%@example.com' ORDER BY user_id LIMIT %s",
                [n],
            ).rows
            if len(users) < n:
                return {"ok": False, "message": "Cần ít nhất %d tài khoản mẫu trong cơ sở dữ liệu." % n}, 400
            if not ctrl.query("SELECT 1 FROM tickets WHERE showtime_id = %s AND seat_id = %s LIMIT 1",
                              [showtime_id, seat_id]).one():
                return {"ok": False, "message": "Ghế không thuộc suất chiếu này."}, 404
            if mode == "baseline":
                drop_ticket_unique(ctrl)
            else:
                ensure_ticket_unique(ctrl)
        finally:
            ctrl.close()

        barrier = threading.Barrier(n)
        results = [None] * n

        def worker(i):
            uid, uname = users[i]["user_id"], users[i]["full_name"]
            conn = None
            err = None
            try:
                conn = db()
            except (pgwire.PgError, OSError) as exc:
                err = {"ok": False, "code": "error", "message": "Lỗi kết nối: %s" % exc, "retries": 0}
            barrier.wait()
            t0 = time.perf_counter()
            res = _race_worker_book(mode, uid, showtime_id, seat_id, conn) if conn else err
            res["user"] = uname
            res["ms"] = round((time.perf_counter() - t0) * 1000)
            results[i] = res

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(n)]
        t_all = time.perf_counter()
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        total_ms = round((time.perf_counter() - t_all) * 1000)

        ctrl = db()
        try:
            booked = ctrl.query(
                "SELECT count(*) AS n FROM tickets WHERE showtime_id = %s AND seat_id = %s AND status = 'BOOKED'",
                [showtime_id, seat_id],
            ).scalar()
            unique_present = has_ticket_unique(ctrl)
        finally:
            ctrl.close()

        return {
            "ok": True,
            "mode": mode,
            "total_ms": total_ms,
            "winners": sum(1 for r in results if r["ok"]),
            "retries": sum(r.get("retries", 0) for r in results),
            "booked_tickets": booked,
            "double_booked": booked > 1,
            "unique_present": unique_present,
            "results": results,
        }, 200


# --------------------------------------------------------------------- HTTP
class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        pass

    def send_json(self, payload, status: int = 200, extra_headers=None):
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for k, v in (extra_headers or []):
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def read_json(self):
        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0:
            return {}
        return json.loads(self.rfile.read(length).decode("utf-8"))

    def do_GET(self):
        parsed = urlparse(self.path)
        path = parsed.path
        qs = parse_qs(parsed.query)
        try:
            if path in ("/", "/index.html"):
                body = (ROOT / "index.html").read_bytes()
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(body)
                return

            conn = db()
            try:
                if path == "/api/me":
                    user = get_current_user(self, conn)
                    return self.send_json({
                        "user": user,
                        "db_version": STATE["version"],
                        "hold_seconds": HOLD_SECONDS,
                    })

                if path == "/api/movies":
                    maybe_sweep_expired(conn)
                    movie_rows = conn.query(
                        "SELECT movie_id, title, duration_minutes FROM movies ORDER BY movie_id"
                    ).rows
                    show_rows = conn.query(
                        "WITH latest AS ("
                        "  SELECT DISTINCT ON (t.showtime_id, t.seat_id) t.showtime_id, t.seat_id, t.status, t.held_until "
                        "  FROM tickets t "
                        "  ORDER BY t.showtime_id, t.seat_id, "
                        "           CASE t.status WHEN 'BOOKED' THEN 0 WHEN 'HELD' THEN 1 ELSE 2 END, t.ticket_id DESC"
                        ") "
                        "SELECT sh.showtime_id, sh.movie_id, sh.room_name, sh.price, "
                        "       to_char(sh.start_time AT TIME ZONE 'Asia/Ho_Chi_Minh', 'HH24:MI') AS time_label, "
                        "       to_char(sh.start_time AT TIME ZONE 'Asia/Ho_Chi_Minh', 'DD/MM/YYYY') AS date_label, "
                        "       COUNT(l.seat_id) AS total_count, "
                        "       COUNT(l.seat_id) FILTER ("
                        "           WHERE l.status = 'AVAILABLE' OR (l.status = 'HELD' AND l.held_until <= clock_timestamp())"
                        "       ) AS available_count "
                        "FROM showtimes sh LEFT JOIN latest l ON l.showtime_id = sh.showtime_id "
                        "GROUP BY sh.showtime_id ORDER BY sh.start_time, sh.showtime_id"
                    ).rows
                    by_movie = {}
                    for sr in show_rows:
                        by_movie.setdefault(sr["movie_id"], []).append({
                            "id": sr["showtime_id"],
                            "room_name": sr["room_name"],
                            "time_label": sr["time_label"],
                            "date_label": sr["date_label"],
                            "price": float(sr["price"]),
                            "available_count": sr["available_count"],
                            "total_count": sr["total_count"],
                        })
                    movies = []
                    for mr in movie_rows:
                        theme = POSTER_THEMES.get(mr["title"], DEFAULT_THEME)
                        movies.append({
                            "id": mr["movie_id"],
                            "title": mr["title"],
                            "duration_minutes": mr["duration_minutes"],
                            "genre": theme["genre"],
                            "rating": theme["rating"],
                            "gradient": theme["gradient"],
                            "showtimes": by_movie.get(mr["movie_id"], []),
                        })
                    return self.send_json({"movies": movies})

                m = re.fullmatch(r"/api/showtimes/(\d+)/seats", path)
                if m:
                    showtime_id = int(m.group(1))
                    force_sweep = "sweep" in qs and qs["sweep"][0] in ("1", "true")
                    maybe_sweep_expired(conn, force=force_sweep)
                    sh = conn.query(
                        "SELECT sh.showtime_id, sh.room_name, sh.price, m.title AS movie_title, m.duration_minutes, "
                        "       to_char(sh.start_time AT TIME ZONE 'Asia/Ho_Chi_Minh', 'HH24:MI') AS time_label, "
                        "       to_char(sh.start_time AT TIME ZONE 'Asia/Ho_Chi_Minh', 'DD/MM/YYYY') AS date_label "
                        "FROM showtimes sh JOIN movies m ON m.movie_id = sh.movie_id "
                        "WHERE sh.showtime_id = %s",
                        [showtime_id],
                    ).one()
                    if not sh:
                        return self.send_json({"ok": False, "message": "Không tìm thấy suất chiếu."}, 404)

                    user = get_current_user(self, conn)
                    uid = user["id"] if user else None

                    owners_map = {}
                    for r in conn.query(
                        "SELECT t.seat_id, u.full_name FROM tickets t "
                        "JOIN bookings b ON b.booking_id = t.booking_id "
                        "JOIN users u ON u.user_id = b.user_id "
                        "WHERE t.showtime_id = %s AND t.status = 'BOOKED' ORDER BY t.ticket_id",
                        [showtime_id],
                    ).rows:
                        owners_map.setdefault(r["seat_id"], []).append(r["full_name"])

                    seat_rows = conn.query(
                        "SELECT DISTINCT ON (s.seat_id) "
                        "       s.seat_id, s.seat_number, t.version, b.user_id AS owner_id, "
                        "       CASE "
                        "           WHEN t.status = 'BOOKED' THEN 'booked' "
                        "           WHEN t.status = 'HELD' AND t.held_until > clock_timestamp() THEN 'held' "
                        "           ELSE 'available' "
                        "       END AS status, "
                        "       GREATEST(0, CEIL(EXTRACT(EPOCH FROM (t.held_until - clock_timestamp()))))::int AS hold_left "
                        "FROM seats s "
                        "JOIN showtimes sh ON sh.room_name = s.room_name "
                        "JOIN tickets t ON t.showtime_id = sh.showtime_id AND t.seat_id = s.seat_id "
                        "LEFT JOIN bookings b ON b.booking_id = t.booking_id "
                        "WHERE sh.showtime_id = %s "
                        "ORDER BY s.seat_id, CASE t.status WHEN 'BOOKED' THEN 0 WHEN 'HELD' THEN 1 ELSE 2 END, t.ticket_id DESC",
                        [showtime_id],
                    ).rows

                    row_counts = {}
                    seats = []
                    for sr in seat_rows:
                        rlabel = sr["seat_number"][0]
                        row_counts[rlabel] = row_counts.get(rlabel, 0) + 1
                        owners = owners_map.get(sr["seat_id"], [])
                        is_held = sr["status"] == "held"
                        seats.append({
                            "id": sr["seat_id"],
                            "label": sr["seat_number"],
                            "row": rlabel,
                            "status": sr["status"],
                            "version": sr["version"],
                            "is_mine": bool(uid and sr["owner_id"] == uid and sr["status"] in ("held", "booked")),
                            "hold_left": sr["hold_left"] if is_held else 0,
                            "double": len(owners) > 1,
                            "owners": owners,
                        })
                    active_booking = query_active_booking(conn, uid, showtime_id) if uid else None
                    return self.send_json({
                        "showtime": {
                            "id": sh["showtime_id"],
                            "movie_title": sh["movie_title"],
                            "duration_minutes": sh["duration_minutes"],
                            "room_name": sh["room_name"],
                            "time_label": sh["time_label"],
                            "date_label": sh["date_label"],
                            "price": float(sh["price"]),
                            "cols": max(row_counts.values()) if row_counts else 10,
                        },
                        "seats": seats,
                        "active_booking": active_booking,
                    })

                if path == "/api/bookings/mine":
                    user = get_current_user(self, conn)
                    if not user:
                        return self.send_json({"ok": False, "message": "Vui lòng đăng nhập để xem vé của bạn."}, 401)
                    maybe_sweep_expired(conn)
                    rows = conn.query(
                        "SELECT b.booking_id, b.showtime_id, b.status, b.total_amount, "
                        "       m.title AS movie_title, sh.room_name, "
                        "       to_char(sh.start_time AT TIME ZONE 'Asia/Ho_Chi_Minh', 'HH24:MI') AS time_label, "
                        "       to_char(sh.start_time AT TIME ZONE 'Asia/Ho_Chi_Minh', 'DD/MM/YYYY') AS date_label, "
                        "       to_char(b.created_at AT TIME ZONE 'Asia/Ho_Chi_Minh', 'HH24:MI DD/MM/YYYY') AS created_label, "
                        "       COALESCE(string_agg(s.seat_number, ', ' ORDER BY s.seat_id), '') AS seat_labels_csv, "
                        "       GREATEST(0, FLOOR(EXTRACT(EPOCH FROM (MIN(t.held_until) - clock_timestamp()))))::int AS expires_in "
                        "FROM bookings b "
                        "JOIN showtimes sh ON sh.showtime_id = b.showtime_id "
                        "JOIN movies m ON m.movie_id = sh.movie_id "
                        "LEFT JOIN tickets t ON t.booking_id = b.booking_id "
                        "LEFT JOIN seats s ON s.seat_id = t.seat_id "
                        "WHERE b.user_id = %s "
                        "GROUP BY b.booking_id, m.title, sh.room_name, sh.start_time "
                        "ORDER BY b.booking_id DESC",
                        [user["id"]],
                    ).rows
                    bookings = [{
                        "id": r["booking_id"],
                        "code": "BK-%04d" % r["booking_id"],
                        "showtime_id": r["showtime_id"],
                        "status": r["status"],
                        "movie_title": r["movie_title"],
                        "room_name": r["room_name"],
                        "time_label": r["time_label"],
                        "date_label": r["date_label"],
                        "created_label": r["created_label"],
                        "seat_labels": parse_label_csv(r["seat_labels_csv"]),
                        "total_amount": float(r["total_amount"]),
                        "expires_in_seconds": r["expires_in"] if r["status"] == "HELD" else 0,
                    } for r in rows]
                    return self.send_json({"bookings": bookings})

                return self.send_json({"ok": False, "message": "Không tìm thấy đường dẫn."}, 404)
            finally:
                conn.close()
        except pgwire.PgError as exc:
            body, st = describe_pg_error(exc)
            return self.send_json(body, st)
        except OSError as exc:
            return self.send_json({"ok": False, "message": "Không kết nối được cơ sở dữ liệu: %s" % exc}, 503)

    def do_POST(self):
        path = urlparse(self.path).path
        try:
            data = self.read_json()
        except (ValueError, UnicodeDecodeError):
            return self.send_json({"ok": False, "message": "Dữ liệu JSON không hợp lệ."}, 400)
        if not isinstance(data, dict):
            return self.send_json({"ok": False, "message": "Dữ liệu JSON phải là đối tượng."}, 400)

        try:
            if path == "/api/auth/logout":
                return self.send_json({"ok": True}, 200, [("Set-Cookie", session_cookie("", max_age=0))])

            if path == "/api/demo/reset":
                # shortcut: unauthenticated demo endpoint for classroom concurrency testing, guard or remove before production
                init_database(force_reset=True)
                return self.send_json({"ok": True, "message": "Đã khôi phục dữ liệu mẫu sạch."})

            if path == "/api/demo/race":
                showtime_id = int(data["showtime_id"])
                seat_id = int(data["seat_id"])
                n = int(data.get("n", 5))
                mode = str(data.get("mode", "optimistic"))
                if mode not in MODES or not (2 <= n <= 20):
                    return self.send_json({"ok": False, "message": "Chế độ hoặc số lượng người dùng (2-20) không hợp lệ."}, 400)
                body, st = run_demo_race(showtime_id, seat_id, n, mode)
                return self.send_json(body, st)

            conn = db()
            try:
                if path == "/api/auth/register":
                    full_name = str(data.get("full_name", "")).strip()
                    email = str(data.get("email", "")).strip().lower()
                    password = str(data.get("password", ""))
                    if not (2 <= len(full_name) <= 100):
                        return self.send_json({"ok": False, "message": "Họ tên phải từ 2 đến 100 ký tự."}, 400)
                    if "@" not in email or "." not in email.split("@")[-1] or len(email) > 180:
                        return self.send_json({"ok": False, "message": "Email không hợp lệ."}, 400)
                    if len(password) < 6:
                        return self.send_json({"ok": False, "message": "Mật khẩu phải có ít nhất 6 ký tự."}, 400)
                    try:
                        uid = conn.query(
                            "INSERT INTO users (full_name, email, password_hash) VALUES (%s, %s, %s) RETURNING user_id",
                            [full_name, email, hash_password(password)],
                        ).scalar()
                    except pgwire.PgError as exc:
                        if exc.sqlstate == "23505":
                            return self.send_json({"ok": False, "message": "Email này đã được đăng ký."}, 409)
                        raise
                    user = {"id": uid, "full_name": full_name, "email": email}
                    return self.send_json({"ok": True, "user": user}, 201,
                                          [("Set-Cookie", session_cookie(sign_session(uid)))])

                if path == "/api/auth/login":
                    email = str(data.get("email", "")).strip().lower()
                    password = str(data.get("password", ""))
                    row = conn.query(
                        "SELECT user_id, full_name, email, password_hash FROM users WHERE lower(email) = %s",
                        [email],
                    ).one()
                    if not row or not verify_password(password, row["password_hash"]):
                        return self.send_json({"ok": False, "message": "Email hoặc mật khẩu không đúng."}, 401)
                    user = {"id": row["user_id"], "full_name": row["full_name"], "email": row["email"]}
                    return self.send_json({"ok": True, "user": user}, 200,
                                          [("Set-Cookie", session_cookie(sign_session(row["user_id"])))])

                if path == "/api/bookings/hold":
                    user = get_current_user(self, conn)
                    if not user:
                        return self.send_json({"ok": False, "message": "Vui lòng đăng nhập để giữ ghế."}, 401)
                    showtime_id = int(data["showtime_id"])
                    mode = str(data.get("mode", "optimistic"))
                    if mode not in BOOKING_MODES:
                        return self.send_json({"ok": False, "message": "Chế độ khóa không hợp lệ."}, 400)
                    seat_arr_sql, seat_ids = int_array_sql(data.get("seat_ids"))
                    if len(seat_ids) > MAX_SEATS_PER_BOOKING or len(set(seat_ids)) != len(seat_ids):
                        return self.send_json({"ok": False, "message": "Chọn tối đa 8 ghế không trùng nhau."}, 400)

                    conn.begin("READ COMMITTED")
                    if mode == "optimistic":
                        ver_arr_sql, versions = int_array_sql(data.get("versions"))
                        if len(versions) != len(seat_ids):
                            conn.rollback()
                            return self.send_json({"ok": False, "message": "Số lượng version không khớp số ghế."}, 400)
                        res = conn.query(
                            "SELECT success, error_code, message, booking_id, "
                            "       array_to_string(new_versions, ',') AS new_versions_csv "
                            "FROM hold_seats_optimistic(%s, %s, " + seat_arr_sql + ", " + ver_arr_sql + ", %s)",
                            [user["id"], showtime_id] + seat_ids + versions + [HOLD_SECONDS],
                        ).one()
                    else:
                        res = conn.query(
                            "SELECT success, error_code, message, booking_id, "
                            "       array_to_string(new_versions, ',') AS new_versions_csv "
                            "FROM hold_seats_pessimistic(%s, %s, " + seat_arr_sql + ", %s, 'WAIT', 5000)",
                            [user["id"], showtime_id] + seat_ids + [HOLD_SECONDS],
                        ).one()

                    if not res["success"]:
                        conn.rollback()
                        code, st = map_error(res["error_code"])
                        return self.send_json({"ok": False, "code": code, "error_code": res["error_code"],
                                               "message": res["message"]}, st)

                    bid = res["booking_id"]
                    binfo = query_active_booking(conn, user["id"], showtime_id)
                    conn.commit()
                    booking_out = binfo or {
                        "id": bid,
                        "code": "BK-%04d" % bid,
                        "seat_ids": seat_ids,
                        "seat_labels": [],
                        "versions": parse_int_csv(res["new_versions_csv"]),
                        "total_amount": 0.0,
                        "expires_in_seconds": HOLD_SECONDS,
                    }
                    booking_out["mode"] = mode
                    return self.send_json({"ok": True, "message": res["message"], "booking": booking_out}, 201)

                mc = re.fullmatch(r"/api/bookings/(\d+)/confirm", path)
                if mc:
                    # shortcut: simulated payment method validation without an external gateway, integrate VNPay/MoMo/Stripe before production
                    user = get_current_user(self, conn)
                    if not user:
                        return self.send_json({"ok": False, "message": "Vui lòng đăng nhập để thanh toán."}, 401)
                    booking_id = int(mc.group(1))
                    mode = str(data.get("mode", "optimistic"))
                    payment_method = str(data.get("payment_method", "qr"))
                    if mode not in BOOKING_MODES:
                        return self.send_json({"ok": False, "message": "Chế độ khóa không hợp lệ."}, 400)
                    if payment_method not in PAYMENT_METHODS:
                        return self.send_json({"ok": False, "message": "Phương thức thanh toán không hợp lệ."}, 400)

                    conn.begin("READ COMMITTED")
                    if mode == "optimistic":
                        seat_arr_sql, seat_ids = int_array_sql(data.get("seat_ids"))
                        ver_arr_sql, versions = int_array_sql(data.get("versions"))
                        if len(seat_ids) != len(versions):
                            conn.rollback()
                            return self.send_json({"ok": False, "message": "Số lượng version không khớp số ghế."}, 400)
                        res = conn.query(
                            "SELECT success, error_code, message "
                            "FROM confirm_booking_optimistic(%s, %s, " + seat_arr_sql + ", " + ver_arr_sql + ")",
                            [booking_id, user["id"]] + seat_ids + versions,
                        ).one()
                    else:
                        res = conn.query(
                            "SELECT success, error_code, message FROM confirm_booking_pessimistic(%s, %s)",
                            [booking_id, user["id"]],
                        ).one()

                    if not res["success"]:
                        conn.rollback()
                        code, st = map_error(res["error_code"])
                        return self.send_json({"ok": False, "code": code, "error_code": res["error_code"],
                                               "message": res["message"]}, st)

                    receipt = query_booking_receipt(conn, booking_id, payment_method)
                    conn.commit()
                    return self.send_json({"ok": True, "message": res["message"], "receipt": receipt})

                mx = re.fullmatch(r"/api/bookings/(\d+)/cancel", path)
                if mx:
                    user = get_current_user(self, conn)
                    if not user:
                        return self.send_json({"ok": False, "message": "Vui lòng đăng nhập để hủy giữ ghế."}, 401)
                    booking_id = int(mx.group(1))
                    conn.begin("READ COMMITTED")
                    res = conn.query(
                        "SELECT success, error_code, message FROM cancel_booking_pessimistic(%s, %s)",
                        [booking_id, user["id"]],
                    ).one()
                    if not res["success"]:
                        conn.rollback()
                        code, st = map_error(res["error_code"])
                        return self.send_json({"ok": False, "code": code, "error_code": res["error_code"],
                                               "message": res["message"]}, st)
                    conn.commit()
                    return self.send_json({"ok": True, "message": res["message"]})

                return self.send_json({"ok": False, "message": "Không tìm thấy đường dẫn."}, 404)
            finally:
                conn.close()
        except (KeyError, ValueError, TypeError) as exc:
            return self.send_json({"ok": False, "message": "Tham số không hợp lệ: %s" % exc}, 400)
        except pgwire.PgError as exc:
            body, st = describe_pg_error(exc)
            return self.send_json(body, st)
        except OSError as exc:
            return self.send_json({"ok": False, "message": "Không kết nối được cơ sở dữ liệu: %s" % exc}, 503)


def main():
    ensure_database()
    init_database(force_reset=False)
    host = os.environ.get("HOST", "127.0.0.1")
    port = int(os.environ.get("PORT", "8000"))
    server = ThreadingHTTPServer((host, port), Handler)
    server.daemon_threads = True
    print("CineLock PostgreSQL %s at %s:%s, db '%s'" % (STATE["version"], CONFIG["host"], CONFIG["port"], CONFIG["database"]))
    print("Running at http://localhost:%d  (Ctrl+C to stop)" % port)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
