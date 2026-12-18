# Cinema Ticket Booking System – Part 2: SQL Schema & Sample Data

Author: **Võ Quang Nhân** (075206003760)

Project goal: handle concurrency control when two or more users try to book the same seat.

## Requirements

- PostgreSQL 14 or later (tested with PostgreSQL 16)
- pgAdmin 4 or psql (SQL Shell)

## Folder structure

```
cinema-ticket-booking/
├── cinema_schema.sql   # tables, constraints, indexes and sample data
└── README.md
```

## Tables

| Table | Description |
|-------|-------------|
| `users` | Users |
| `movies` | Movies |
| `showtimes` | Showtimes (movie, hall, start time, ticket price) |
| `seats` | One row per seat per showtime; has `status`, `version`, `held_by`, `held_until` |
| `bookings` | Booking orders |
| `tickets` | Tickets; `UNIQUE (seat_id)` so a seat can have only one ticket |

Seat status flow: `AVAILABLE` → `HELD` → `BOOKED` (an expired HELD seat goes back to AVAILABLE).

Double-booking protection:
- `uq_showtime_seat`: `UNIQUE (showtime_id, seat_row, seat_number)` on `seats`
- `uq_ticket_seat`: `UNIQUE (seat_id)` on `tickets`

## Run with pgAdmin 4

1. Open pgAdmin 4 and enter your password.
2. Right-click **Databases** → **Create** → **Database...** → name it `cinema_booking` → **Save**.
3. Right-click `cinema_booking` → **Query Tool**.
4. Click the **Open File** icon and select `cinema_schema.sql`.
5. Click the ▶ button (or press F5) to run.
6. Right-click **Tables** (under `cinema_booking` → Schemas → public) → **Refresh** to see the 6 tables.

## Run with psql (SQL Shell)

Open SQL Shell, press Enter at Server, Database, Port and Username, then enter your password. Then:

```
CREATE DATABASE cinema_booking;
\c cinema_booking
\i 'C:/path/to/cinema_schema.sql'
```

Note: use `/` instead of `\` in the path, and replace it with the real path to the file.

Or run directly from Command Prompt:

```
psql -U postgres -c "CREATE DATABASE cinema_booking;"
psql -U postgres -d cinema_booking -f cinema_schema.sql
```

## Verify

```sql
SELECT status, COUNT(*) FROM seats WHERE showtime_id = 1 GROUP BY status;
```

Expected result: `AVAILABLE` 75, `BOOKED` 3, `HELD` 2.

Test the double-booking constraint (must fail with `uq_ticket_seat`):

```sql
INSERT INTO tickets (booking_id, seat_id, price)
SELECT 2, seat_id, 90000 FROM seats
WHERE showtime_id = 1 AND seat_row = 'A' AND seat_number = 1;
```

## Sample data

10 users, 4 movies, 4 showtimes, 320 seats (80 per showtime: rows A–H, numbers 1–10), 3 booked tickets and 2 held seats for showtime 1.

Showtime 2, seat `D5` is left free as the "hot seat" for concurrency testing (Part 6).

## Notes for other parts

- **Part 3 (pessimistic locking):** `SELECT * FROM seats WHERE seat_id = :id FOR UPDATE;`
- **Part 4 (optimistic locking):** `UPDATE seats SET status='BOOKED', version=version+1 WHERE seat_id=:id AND version=:old_version AND status='AVAILABLE';` (0 rows affected means a conflict)
- **Part 5 (demo interface):** `SELECT seat_row, seat_number, status FROM seats WHERE showtime_id = 1 ORDER BY seat_row, seat_number;`
- **Part 6 (testing):** see the reset queries at the end of `cinema_schema.sql`.

Warning: the script starts with `DROP TABLE IF EXISTS`, so running it again deletes and recreates all data in the 6 tables.
