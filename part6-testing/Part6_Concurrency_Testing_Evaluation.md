# Part 6: Concurrency Testing & Evaluation
**Author:** Nguyễn Nhật Huy (060206007986)

## 6.1 Test Goal and Method

Goal: prove that when 2 or more users try to book the same seat at the same time, the system never sells it twice (zero double bookings), and measure what each protection mechanism costs in time.

Method:
1. Reset the database to a known state (seat free, `version = 1`).
2. Start N users (threads) that all try to book the same seat at the same moment.
3. Check the **real database with direct SQL** (not only the API response): number of BOOKED tickets, number of CONFIRMED bookings, final `version`, presence of the UNIQUE index.
4. Repeat for 4 mechanisms: Baseline (no lock), Pessimistic (`FOR UPDATE`), Repeatable Read + retry, Optimistic (`version` + UNIQUE).

Pass condition: each protected mode gives exactly 1 BOOKED ticket, 1 CONFIRMED booking and 0 double bookings. Baseline is expected to FAIL, which proves the problem is real.

## 6.2 Test Environment

| Item | Value |
|---|---|
| Database | PostgreSQL 14.25 (local) |
| OS | Windows (local machine, client and database on the same host) |
| Client | Python 3 (`pgwire.py` for the smoke test, `psycopg` 3 for `benchmark_and_test.py`) |
| Artificial delay | `RACE_DELAY = 0` (no sleep between "check seat" and "write", so the numbers show the real cost) |
| Runs | One run of each script. Millisecond values vary between runs, so only trends are compared. |

## 6.3 Results: Correctness (`smoke_test.py`, RACE_DELAY = 0)

| Mode | Users | Succeeded | Tickets | Bookings | Double booked | Retries | Total (ms) |
|---|---:|---:|---:|---:|---:|---:|---:|
| Baseline | 2 | 2 | 2 | 2 | **1** | 0 | 266 |
| Baseline | 5 | 4 | 4 | 4 | **1** | 0 | 315 |
| Baseline | 10 | 6 | 6 | 6 | **1** | 0 | 700 |
| Baseline | 20 | 9 | 9 | 9 | **1** | 0 | 1059 |
| Pessimistic | 2 | 1 | 1 | 1 | 0 | 0 | 293 |
| Pessimistic | 5 | 1 | 1 | 1 | 0 | 0 | 469 |
| Pessimistic | 10 | 1 | 1 | 1 | 0 | 0 | 597 |
| Pessimistic | 20 | 1 | 1 | 1 | 0 | 0 | 1409 |
| Repeatable Read | 2 | 1 | 1 | 1 | 0 | 1 | 271 |
| Repeatable Read | 5 | 1 | 1 | 1 | 0 | 4 | 384 |
| Repeatable Read | 10 | 1 | 1 | 1 | 0 | 9 | 536 |
| Repeatable Read | 20 | 1 | 1 | 1 | 0 | 19 | 907 |
| Optimistic | 2 | 1 | 1 | 1 | 0 | 0 | 404 |
| Optimistic | 5 | 1 | 1 | 1 | 0 | 0 | 288 |
| Optimistic | 10 | 1 | 1 | 1 | 0 | 0 | 414 |
| Optimistic | 20 | 1 | 1 | 1 | 0 | 0 | 745 |

Other checks in the same run: pessimistic hold flow `(True, False, False, True, False, True, True)`, optimistic hold flow `(True, False, False, True, False)`, `release_expired_holds()` released 1 seat. Final line: **"All checks passed."**

Reading the table:
- **Baseline** is wrong in every run: the seat ends with more than one BOOKED ticket (Double = 1). Not all users succeed (for example 9 of 20), because some baseline transactions also fail while competing for the same rows, but the seat is still sold more than once.
- **Pessimistic, Repeatable Read and Optimistic** always end with exactly 1 BOOKED ticket, 1 CONFIRMED booking and 0 double bookings, for 2, 5, 10 and 20 users.
- **Repeatable Read** shows `n - 1` retries (1, 4, 9, 19): every losing transaction gets a serialization failure (`40001`) once, then retries and sees the seat is taken.

## 6.4 Table 9: 20 users, 1 seat, no artificial delay (RACE_DELAY = 0)

| Implementation | Succeeded | Conflicts / Retries | Total (ms) | Throughput (users/s) |
|---|---:|---:|---:|---:|
| Baseline (READ COMMITTED, no lock) | 9 (wrong: double booked) | 0 | 1059 | 18.9 |
| Pessimistic (`FOR UPDATE OF t`) | 1 | 19 conflicts | 1409 | 14.2 |
| Repeatable Read + retry (`40001`) | 1 | 19 retries | 907 | 22.1 |
| Serializable + retry | N/A (not implemented) | N/A | N/A | N/A |
| Optimistic (`version` + UNIQUE) | 1 | 19 conflicts | 745 | 26.8 |

Throughput = 20 users divided by total time in seconds. `smoke_test.py` prints only the total time, so per-user average time is not available here; Table 10 gives Avg, P95 and Max.

## 6.5 Table 10: Multi-round benchmark (`benchmark_and_test.py`, 1 warm-up round discarded)

| Scenario | Mode | OK | Conf. | Abort | Err | Dbl | Avg (ms) | P95 (ms) | Max (ms) | Wall/rnd (ms) |
|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| A. Low (50 users → 50 seats, 5 rnds) | Optimistic | 250 | 0 | 0 | 0 | 0 | 62.72 | 79.17 | 84.04 | 105.58 |
| A. Low (50 users → 50 seats, 5 rnds) | Pessimistic | 250 | 0 | 0 | 0 | 0 | 35.93 | 52.59 | 60.21 | 109.57 |
| B. High (30 users → 1 seat, 10 rnds) | Optimistic | 10 | 290 | 0 | 0 | 0 | 33.15 | 42.57 | 47.42 | 60.32 |
| B. High (30 users → 1 seat, 10 rnds) | Pessimistic | 10 | 290 | 0 | 0 | 0 | 18.88 | 26.15 | 28.90 | 45.48 |
| C. High + 30 ms, 5 aborts (10 → 1, 5 rnds) | Optimistic | 5 | 20 | 25 | 0 | 0 | 37.72 | 45.12 | 51.82 | 50.30 |
| C. High + 30 ms, 5 aborts (10 → 1, 5 rnds) | Pessimistic | 5 | 40 | 5 | 0 | 0 | 77.66 | 124.36 | 125.40 | 93.79 |

Unit tests (8 of 8 PASS): happy path hold and confirm, multi-seat rollback on conflict, reverse-order seats with no deadlock, error codes, duplicate-ticket UNIQUE violation, 30 users × 3 rounds with zero double booking, concurrent confirm race (1 wins, the rest get `BOOKING_ALREADY_CONFIRMED`), and expired-hold reclaim race. The benchmark finished with **ALL TESTS PASSED**.

## 6.6 How to Reproduce

```powershell
# smoke test
cd demo
$env:PGHOST="localhost"; $env:PGPORT="5432"; $env:PGUSER="postgres"; $env:PGPASSWORD="<password>"; $env:RACE_DELAY="0"
python smoke_test.py

# unit tests and benchmark (pip install "psycopg[binary]")
psql -U postgres -c "CREATE DATABASE cinema_booking_test ENCODING 'UTF8' TEMPLATE template0;"
cd ..\part4-optimistic-locking
$env:DATABASE_URL="postgresql://postgres:<password>@127.0.0.1:5432/cinema_booking_test"
$env:PYTHONUTF8="1"
python benchmark_and_test.py
```

Raw logs: `smoke_test_result.txt` and `benchmark_result.txt` in this folder.

## 6.7 Analysis and Evaluation

1. **Correctness.** Baseline double-booked the seat in every run, while Pessimistic, Repeatable Read and Optimistic produced exactly 1 BOOKED ticket and 0 double bookings for 2, 5, 10 and 20 users, and across all benchmark rounds (Double-Book = 0 in every row of Table 10). This confirms all three mechanisms solve the problem.

2. **Total time with 20 users and 1 seat (Table 9).** Optimistic was fastest (745 ms), then Repeatable Read (907 ms), Baseline (1059 ms) and Pessimistic (1409 ms). Pessimistic was slowest because the 19 losing users wait in line for the row lock one after another. Optimistic does not wait: losers are rejected as soon as they see the version changed. Baseline is not a fair "fast" reference, since it gives wrong results.

3. **Low contention (Scenario A, different seats).** There were no conflicts, and both mechanisms booked all 250 seats. Pessimistic had lower per-user time (avg 35.9 ms vs 62.7 ms), while the time per round was almost the same (109.6 ms vs 105.6 ms). Optimistic is likely slower per user because it needs an extra read of the `version` before writing; this was not measured separately.

4. **High contention (Scenario B, 30 users on 1 seat).** Both mechanisms gave 10 winners and 290 clean rejections. Pessimistic was faster in this test (avg 18.9 ms vs 33.2 ms), because losers quickly read that the seat is taken after the lock is released.

5. **Transactions that abort while holding locks (Scenario C).** Here Pessimistic became much worse: avg 77.7 ms and P95 124.4 ms, against 37.7 ms and 45.1 ms for Optimistic. When a transaction holds a lock and then aborts, everyone behind it waits for nothing. Optimistic never blocks, so its latency stays predictable.

6. **Trade-offs.**
   - *Pessimistic:* simple guarantee and good when transactions are short, but waiting and lock-holding make it slow when many users collide or transactions are slow.
   - *Optimistic:* no waiting and better tail latency under contention, but the application must handle conflicts (show a message, reload seats) and it does extra work when there are no conflicts.
   - *Repeatable Read + retry:* needs no custom locking code, but every loser aborts and retries (n - 1 retries), which adds cost.

7. **Limitations.**
   - One run on one machine; client and database share the same host, so network latency is not represented.
   - Millisecond values change between runs (for example Optimistic with 2 users took 404 ms but with 5 users took 288 ms), so the conclusions rely on trends and on the correctness results, not on exact numbers.
   - Only one hot seat is tested; a real cinema has many seats and showtimes.
   - Serializable isolation is not implemented.
   - `smoke_test.py` reports total time only, not per-user averages.

## Changes to make in the main report
- Table 7 note: remove "(raw ms logs pending Part 6)".
- Tables 9 and 10: replace the `[Pending]` and `—` cells with sections 6.4 and 6.5.
- Section 6.4 intro: change "Populate Tables 9 and 10 ..." to "Tables 9 and 10 were produced from the executed logs below."
