#!/usr/bin/env python3
"""End-to-end smoke test for the CineLock web booking app (stdlib + pgwire only).

Usage:
    PGHOST=127.0.0.1 PGPORT=55432 PGDATABASE=cinema_booking_app py demo/smoke_test.py
"""
import http.cookiejar
import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request

import pgwire

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

HERE = os.path.dirname(os.path.abspath(__file__))
PORT = int(os.environ.get("TEST_PORT", "8765"))
BASE = "http://127.0.0.1:%d" % PORT


class Client:
    def __init__(self):
        self.jar = http.cookiejar.CookieJar()
        self.opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(self.jar))

    def request(self, method: str, path: str, body=None):
        data = None if body is None else json.dumps(body).encode("utf-8")
        headers = {"Content-Type": "application/json"} if body is not None else {}
        req = urllib.request.Request(BASE + path, data=data, headers=headers, method=method)
        try:
            with self.opener.open(req, timeout=120) as resp:
                raw = resp.read().decode("utf-8")
                return resp.status, (json.loads(raw) if raw.startswith("{") else raw)
        except urllib.error.HTTPError as exc:
            raw = exc.read().decode("utf-8")
            try:
                return exc.code, json.loads(raw)
            except Exception:
                return exc.code, raw


def direct():
    return pgwire.connect(
        os.environ.get("PGHOST", "127.0.0.1"),
        int(os.environ.get("PGPORT", "5432")),
        os.environ.get("PGUSER", "postgres"),
        os.environ.get("PGPASSWORD", ""),
        os.environ.get("PGDATABASE", "cinema_booking_app"),
    )


def main():
    env = dict(os.environ, HOST="127.0.0.1", PORT=str(PORT), PYTHONUTF8="1")
    server = subprocess.Popen(
        [sys.executable, os.path.join(HERE, "app.py")],
        env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        text=True, encoding="utf-8", errors="replace",
    )
    try:
        anon = Client()
        for _ in range(100):
            if server.poll() is not None:
                raise SystemExit("server exited:\n" + server.stdout.read())
            try:
                st, _ = anon.request("GET", "/api/me")
                if st == 200:
                    break
            except Exception:
                time.sleep(0.1)
        else:
            raise SystemExit("server did not start")

        pg = direct()
        print("PostgreSQL %s" % pg.server_params.get("server_version"))

        # Ensure clean baseline before testing
        st, _ = anon.request("POST", "/api/demo/reset", {})
        assert st == 200, st

        # 1. Home HTML & catalog
        st, html = anon.request("GET", "/")
        assert st == 200 and "CineLock" in html, st
        st, movies_res = anon.request("GET", "/api/movies")
        assert st == 200 and len(movies_res["movies"]) >= 3, movies_res
        sh_id = movies_res["movies"][0]["showtimes"][0]["id"]
        st, seats_res = anon.request("GET", f"/api/showtimes/{sh_id}/seats")
        assert st == 200 and len(seats_res["seats"]) >= 100, seats_res
        seat_map = {s["label"]: s for s in seats_res["seats"]}
        print("[PASS] catalog & 10x10 seat map")

        # 2. Auth guards, register, duplicate, logout, login
        st, _ = anon.request("POST", "/api/bookings/hold", {"showtime_id": sh_id, "seat_ids": [seat_map["A1"]["id"]], "versions": [1]})
        assert st == 401, st
        st, _ = anon.request("POST", "/api/auth/register", {"full_name": "Short", "email": "s@example.com", "password": "123"})
        assert st == 400, st
        st, reg = anon.request("POST", "/api/auth/register", {"full_name": "Test User", "email": "test.user@example.com", "password": "password123"})
        assert st == 201 and reg["user"]["email"] == "test.user@example.com", (st, reg)
        st, _ = anon.request("POST", "/api/auth/register", {"full_name": "Dup", "email": "test.user@example.com", "password": "password123"})
        assert st == 409, st
        st, _ = anon.request("POST", "/api/auth/logout", {})
        assert st == 200
        st, _ = anon.request("POST", "/api/auth/login", {"email": "user1@example.com", "password": "wrong"})
        assert st == 401

        u1, u2 = Client(), Client()
        assert u1.request("POST", "/api/auth/login", {"email": "user1@example.com", "password": "123456"})[0] == 200
        assert u2.request("POST", "/api/auth/login", {"email": "user2@example.com", "password": "123456"})[0] == 200
        print("[PASS] auth register/login/logout/guards")

        # 3. Multi-seat optimistic hold, atomic rollback, unauthorized confirm, confirm
        a1, a2, a3 = seat_map["A1"], seat_map["A2"], seat_map["A3"]
        st, hold1 = u1.request("POST", "/api/bookings/hold", {
            "showtime_id": sh_id, "seat_ids": [a1["id"], a2["id"]],
            "versions": [a1["version"], a2["version"]], "mode": "optimistic",
        })
        assert st == 201 and hold1["booking"]["seat_labels"] == ["A1", "A2"], (st, hold1)
        bid1 = hold1["booking"]["id"]

        # Reload seat map -> active_booking persists for User 1
        st, s_u1 = u1.request("GET", f"/api/showtimes/{sh_id}/seats")
        assert st == 200 and s_u1["active_booking"]["id"] == bid1, s_u1

        # User 2 conflicts on [A2, A3] -> 409 and A3 stays AVAILABLE
        st, conflict = u2.request("POST", "/api/bookings/hold", {
            "showtime_id": sh_id, "seat_ids": [a2["id"], a3["id"]],
            "versions": [a2["version"], a3["version"]], "mode": "optimistic",
        })
        assert st == 409 and conflict["error_code"] == "SEAT_ALREADY_HELD", (st, conflict)
        a3_status = pg.query("SELECT status FROM tickets WHERE showtime_id = %s AND seat_id = %s", [sh_id, a3["id"]]).scalar()
        assert a3_status == "AVAILABLE", a3_status

        # User 2 cannot confirm User 1's booking
        st, unauth = u2.request("POST", f"/api/bookings/{bid1}/confirm", {
            "seat_ids": hold1["booking"]["seat_ids"], "versions": hold1["booking"]["versions"],
            "mode": "optimistic", "payment_method": "qr",
        })
        assert st == 403 and unauth["error_code"] == "UNAUTHORIZED_BOOKING", (st, unauth)

        # User 1 confirms
        st, conf1 = u1.request("POST", f"/api/bookings/{bid1}/confirm", {
            "seat_ids": hold1["booking"]["seat_ids"], "versions": hold1["booking"]["versions"],
            "mode": "optimistic", "payment_method": "momo",
        })
        assert st == 200 and conf1["receipt"]["status"] == "CONFIRMED", (st, conf1)
        a1_row = pg.query("SELECT status, version FROM tickets WHERE showtime_id = %s AND seat_id = %s", [sh_id, a1["id"]]).one()
        assert a1_row["status"] == "BOOKED" and a1_row["version"] == 3, a1_row
        st, mine1 = u1.request("GET", "/api/bookings/mine")
        assert st == 200 and mine1["bookings"][0]["status"] == "CONFIRMED", mine1
        print("[PASS] optimistic multi-seat hold, rollback, authz & confirm")

        # 4. Pessimistic hold & cancel
        b1, b2 = seat_map["B1"], seat_map["B2"]
        st, hold2 = u2.request("POST", "/api/bookings/hold", {
            "showtime_id": sh_id, "seat_ids": [b1["id"], b2["id"]], "mode": "pessimistic",
        })
        assert st == 201, (st, hold2)
        st, canc = u2.request("POST", f"/api/bookings/{hold2['booking']['id']}/cancel", {})
        assert st == 200, (st, canc)
        b1_row = pg.query("SELECT status, version FROM tickets WHERE showtime_id = %s AND seat_id = %s", [sh_id, b1["id"]]).one()
        assert b1_row["status"] == "AVAILABLE" and b1_row["version"] == 3, b1_row
        print("[PASS] pessimistic hold & cancel")

        # 5. Expired hold auto-sweep
        c1 = seat_map["C1"]
        st, hold3 = u1.request("POST", "/api/bookings/hold", {
            "showtime_id": sh_id, "seat_ids": [c1["id"]], "versions": [c1["version"]], "mode": "optimistic",
        })
        assert st == 201
        pg.query("UPDATE tickets SET held_until = now() - interval '1 second' WHERE showtime_id = %s AND seat_id = %s", [sh_id, c1["id"]])
        st, _ = u1.request("GET", f"/api/showtimes/{sh_id}/seats?sweep=1")
        assert st == 200
        c1_st = pg.query("SELECT status FROM tickets WHERE showtime_id = %s AND seat_id = %s", [sh_id, c1["id"]]).scalar()
        b3_st = pg.query("SELECT status FROM bookings WHERE booking_id = %s", [hold3["booking"]["id"]]).scalar()
        assert c1_st == "AVAILABLE" and b3_st == "EXPIRED", (c1_st, b3_st)
        print("[PASS] expired hold auto-release")

        # 6. Demo race endpoint (all 4 modes)
        d5 = seat_map["D5"]["id"]
        st, r_base = anon.request("POST", "/api/demo/race", {"showtime_id": sh_id, "seat_id": d5, "n": 5, "mode": "baseline"})
        assert st == 200 and r_base["double_booked"] and r_base["winners"] >= 2, (st, r_base)
        print(f"[PASS] demo race baseline: winners={r_base['winners']}, double={r_base['double_booked']}, {r_base['total_ms']}ms")

        assert anon.request("POST", "/api/demo/reset", {})[0] == 200
        for mode in ("pessimistic", "repeatable", "optimistic"):
            st, r = anon.request("POST", "/api/demo/race", {"showtime_id": sh_id, "seat_id": d5, "n": 10, "mode": mode})
            assert st == 200 and r["winners"] == 1 and not r["double_booked"], (mode, st, r)
            if mode == "repeatable":
                assert r["retries"] >= 1, r
            print(f"[PASS] demo race {mode}: winners={r['winners']}, retries={r['retries']}, double={r['double_booked']}, {r['total_ms']}ms")
            assert anon.request("POST", "/api/demo/reset", {})[0] == 200

        pg.close()
        print("\nAll checks passed.")
    finally:
        server.terminate()
        server.wait(timeout=10)


if __name__ == "__main__":
    main()
