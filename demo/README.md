# Cinema seat demo (Demo Interface)

A web page that shows seat status (`AVAILABLE` / `HELD` / `BOOKED`) and lets the team reproduce and fix
double booking live on **PostgreSQL**. No `pip install` needed: Python 3 standard library only.

## Run it

```powershell
cd demo
$env:PGPASSWORD = "yourpassword"        # bash: export PGPASSWORD=yourpassword
python app.py                           # then open http://localhost:8000
python smoke_test.py                    # automated check of all four modes
```

| Variable | Default | Meaning |
| --- | --- | --- |
| `PGHOST`, `PGPORT` | `localhost`, `5432` | PostgreSQL server |
| `PGUSER`, `PGPASSWORD` | `postgres`, empty | Login |
| `PGDATABASE` | `cinema_demo` | Created automatically if missing. **The demo drops and recreates its tables here on every reset, use a dedicated database.** |
| `PORT` | `8000` | Web port |
| `RACE_DELAY` | `0.2` | Seconds between "check seat" and "write" (makes the race visible). Use `0` for benchmarks. |
| `HOLD_SECONDS` | `30` | How long a held seat is kept |
| `SQL_DIR` | `../part2_sql_scripts` | Folder containing `schema.sql` and `seed.sql` |

## Integration with the database & concurrency modules

On startup and every mode switch/reset, `app.py` loads:
- `../part2_sql_scripts/schema.sql` and `../part2_sql_scripts/seed.sql` (override via `SQL_DIR`)
- `../part3-pessimistic-locking/01_pessimistic_locking.sql`
- `../part4-optimistic-locking/02_optimistic_locking.sql`

| Mode | Database mechanism used | What you see |
| --- | --- | --- |
| Baseline | `READ COMMITTED`, no lock (direct `INSERT` into `bookings` & `tickets`) | Several users book the same seat: red striped seat, "Seats double booked" above 0 |
| Pessimistic | `READ COMMITTED` + `hold_seats_pessimistic` (`SELECT ... FOR UPDATE OF t`) + `confirm_booking_pessimistic` | One winner (`version` `1 -> 2 -> 3`), others wait then receive conflict message |
| Repeatable Read + retry | `REPEATABLE READ` + `hold_seats_pessimistic` / `confirm_booking_pessimistic`, retrying `40001` | One winner, losing concurrent transactions hit `SERIALIZATION_FAILURE`, retry, then see booked |
| Optimistic | No lock during read; `hold_seats_optimistic` (`WHERE version = ...`) + `confirm_booking_optimistic` + `UNIQUE (showtime_id, seat_id)` | One winner (`version` `1 -> 2 -> 3`), others get a clear conflict message and rollback |

Hold / Release buttons call `hold_seats_pessimistic` / `hold_seats_optimistic`, `cancel_booking_pessimistic`, and `release_expired_holds()`.
The `UNIQUE (showtime_id, seat_id)` constraint is kept only in optimistic mode so baseline can reproduce double booking and pessimistic/repeatable prove locking or isolation alone prevents it.

Note: `docs/screenshots/` contains earlier UI preview screenshots (5x8 seat grid) captured prior to integrating `part2_sql_scripts/` (10x10 `Room 1` grid).

## GitHub Actions

`.github/workflows/demo-test.yml` starts PostgreSQL 16, runs `smoke_test.py` on every push and pull
request, and prints the result table in the run's Summary.

## What has been verified, and what has not

Verified on **PostgreSQL 16.16** (Windows, Python 3.14 stdlib only via `smoke_test.py`):
- All four modes (`baseline`, `pessimistic`, `repeatable`, `optimistic`) with 2, 5, 10, and 20 concurrent users checked with direct SQL (`baseline` produces double-bookings; `pessimistic`, `repeatable`, and `optimistic` produce 1 `BOOKED` ticket at `version=3` and 0 double-bookings; `repeatable` logs `n-1` serialization retries).
- `GET /` HTTP 200 check, pessimistic hold/expire/release flow, optimistic hold/confirm flow, and `release_expired_holds()`.
- Automatic database creation (`cinema_demo`), loading `part2_sql_scripts/{schema,seed}.sql`, `part3-pessimistic-locking/01_pessimistic_locking.sql`, and `part4-optimistic-locking/02_optimistic_locking.sql`.

Not verified: running `.github/workflows/demo-test.yml` on GitHub Actions, SSL connections (`pgwire.py` does not support SSL, so managed cloud databases requiring SSL will not work), and live interactive browser rendering after switching to the 10x10 `Room 1` layout.
