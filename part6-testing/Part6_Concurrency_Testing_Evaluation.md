# Part 6: Concurrency Testing & Evaluation
**Author:** Nguyễn Nhật Huy (060206007986)

> NOTE FOR HUY: the numbers below were produced by running the repo's own scripts on PostgreSQL 16.16 (Ubuntu, local, 1 machine). Before submitting, re-run the commands in Section 6.6 on YOUR machine and replace the numbers (or keep these and state the environment honestly). Absolute milliseconds depend on hardware; the pattern (1 winner, 0 double bookings) should be identical.

## 6.1 Test Goal and Method

Goal: prove that when 2 or more users try to book the same seat at the same time, the system never sells it twice (zero double bookings), and measure what each protection mechanism costs in time.

Method:
1. Reset the database to a known state (seat free, `version = 1`).
2. Start N users (threads) that all try to book the same seat at the same moment.
3. Check the **real database with direct SQL** (not only the API response): number of BOOKED tickets, number of CONFIRMED bookings, final `version`, presence of the UNIQUE index.
4. Repeat for 4 mechanisms: Baseline (no lock), Pessimistic (`FOR UPDATE`), Repeatable Read + retry, Optimistic (`version` + UNIQUE).

Pass condition: protected modes give exactly 1 BOOKED ticket, 1 CONFIRMED booking, `version = 3`, 0 double bookings. Baseline is expected to FAIL (this proves the problem is real).

## 6.2 Test Environment

| Item | Value |
|---|---|
| Database | PostgreSQL 16.16 (local) |
| OS | Ubuntu 24.04 |
| Client | Python 3 (standard library `pgwire.py` for smoke test, `psycopg` 3 for benchmark_and_test.py) |
| Artificial delay | `RACE_DELAY = 0` (no sleep between "check seat" and "write", so this is the real cost) |

## 6.3 Results: Correctness (smoke_test.py, RACE_DELAY = 0)

| Mode | Users | Succeeded | Tickets | Bookings | Double booked | Retries | Total (ms) |
|---|---:|---:|---:|---:|---:|---:|---:|
| Baseline | 2 | 2 | 2 | 2 | **1** | 0 | 11 |
| Baseline | 5 | 5 | 5 | 5 | **1** | 0 | 28 |
| Baseline | 10 | 10 | 10 | 10 | **1** | 0 | 53 |
| Baseline | 20 | 20 | 20 | 20 | **1** | 0 | 109 |
| Pessimistic | 2 | 1 | 1 | 1 | 0 | 0 | 14 |
| Pessimistic | 5 | 1 | 1 | 1 | 0 | 0 | 31 |
| Pessimistic | 10 | 1 | 1 | 1 | 0 | 0 | 62 |
| Pessimistic | 20 | 1 | 1 | 1 | 0 | 0 | 125 |
| Repeatable Read | 2 | 1 | 1 | 1 | 0 | 1 | 40 |
| Repeatable Read | 5 | 1 | 1 | 1 | 0 | 4 | 78 |
| Repeatable Read | 10 | 1 | 1 | 1 | 0 | 9 | 100 |
| Repeatable Read | 20 | 1 | 1 | 1 | 0 | 19 | 156 |
| Optimistic | 2 | 1 | 1 | 1 | 0 | 0 | 17 |
| Optimistic | 5 | 1 | 1 | 1 | 0 | 0 | 36 |
| Optimistic | 10 | 1 | 1 | 1 | 0 | 0 | 87 |
| Optimistic | 20 | 1 | 1 | 1 | 0 | 0 | 161 |

Other checks in the same run: pessimistic hold flow `(True, False, False, True, False, True, True)`, optimistic hold flow `(True, False, False, True, False)`, `release_expired_holds()` released 1 seat, **"All checks passed."**

Reading the table:
- Baseline: everyone "succeeds", so the same seat is sold to 2, 5, 10, 20 people. Double booking is reproduced.
- The 3 protected modes: always exactly 1 winner. Repeatable Read shows `n - 1` retries (1, 4, 9, 19), exactly as expected, because every loser gets a serialization failure (`40001`) once and retries.

## 6.4 Table 9: 20 users, 1 seat, no artificial delay

| Implementation | Succeeded | Conflicts / Retries | Total (ms) | Throughput (users/s) |
|---|---:|---:|---:|---:|
| Baseline (READ COMMITTED, no lock) | 20 (wrong) | 0 | 109 | 183 |
| Pessimistic (`FOR UPDATE OF t`) | 1 | 19 conflicts | 125 | 160 |
| Repeatable Read + retry (`40001`) | 1 | 19 retries | 156 | 128 |
| Serializable + retry | N/A (not implemented) | N/A | N/A | N/A |
| Optimistic (`version` + UNIQUE) | 1 | 19 conflicts | 161 | 124 |

Throughput = 20 users ÷ total time. Baseline looks "fastest" only because it does no checking and gives wrong answers. `smoke_test.py` prints only the total time, so average per-user time is not available for this table (use Table 10 for Avg/P95/Max).

## 6.5 Table 10: Multi-round benchmark (benchmark_and_test.py, 1 warm-up round discarded)

| Scenario | Mode | OK | Conf. | Abort | Err | Dbl | Avg (ms) | P95 (ms) | Max (ms) | Wall/rnd (ms) |
|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| A. Low (50 users → 50 seats, 5 rnds) | Optimistic | 250 | 0 | 0 | 0 | 0 | 67.25 | 84.23 | 86.99 | 79.45 |
| A. Low (50 users → 50 seats, 5 rnds) | Pessimistic | 250 | 0 | 0 | 0 | 0 | 41.52 | 51.66 | 55.22 | 56.30 |
| B. High (30 users → 1 seat, 10 rnds) | Optimistic | 10 | 290 | 0 | 0 | 0 | 25.78 | 35.17 | 39.73 | 32.52 |
| B. High (30 users → 1 seat, 10 rnds) | Pessimistic | 10 | 290 | 0 | 0 | 0 | 15.27 | 23.98 | 26.66 | 21.48 |
| C. High + 30 ms, 5 aborts (10 → 1, 5 rnds) | Optimistic | 5 | 20 | 25 | 0 | 0 | 34.63 | 38.05 | 38.26 | 38.35 |
| C. High + 30 ms, 5 aborts (10 → 1, 5 rnds) | Pessimistic | 5 | 38 | 7 | 0 | 0 | 68.85 | 128.45 | 129.07 | 79.73 |

Unit tests (8/8 PASS): happy path hold + confirm, multi-seat rollback, reverse-order (no deadlock), error codes, duplicate-ticket UNIQUE violation, 30 users × 3 rounds zero double booking, 5 simultaneous confirms (1 wins, 4 get `BOOKING_ALREADY_CONFIRMED`), expired-hold reclaim race.

## 6.6 How to reproduce

```bash
# smoke test (from the demo folder)
cd demo
export PGHOST=localhost PGPORT=5432 PGUSER=postgres PGPASSWORD=yourpassword
RACE_DELAY=0 python smoke_test.py

# unit tests + benchmark (needs: pip install "psycopg[binary]")
cd ../part4-optimistic-locking
createdb cinema_booking_test        # database must use UTF8 encoding
export DATABASE_URL="postgresql://postgres:yourpassword@127.0.0.1:5432/cinema_booking_test"
python benchmark_and_test.py
```

PowerShell: use `$env:RACE_DELAY = "0"` and `$env:DATABASE_URL = "..."`.

## 6.7 Analysis and Evaluation

1. **Correctness.** In every run, Baseline sold the seat to all users (double booking), while Pessimistic, Repeatable Read and Optimistic always produced exactly 1 BOOKED ticket, 1 CONFIRMED booking and 0 double bookings, for 2, 5, 10 and 20 users and in 30-user × 10-round stress runs. Zero double bookings in all protected tests.

2. **Cost of protection (20 users, 1 seat).** Compared with the unsafe baseline (109 ms), Pessimistic cost about +15% (125 ms), Repeatable Read +43% (156 ms) and Optimistic +48% (161 ms). Repeatable Read is slower because all 19 losers abort, wait a short random delay, and run a second transaction.

3. **Low contention (Scenario A, different seats).** No conflicts occurred; both mechanisms booked all 250 seats. Pessimistic was faster here (avg 41.5 ms vs 67.3 ms). A likely reason is that optimistic needs an extra read of the `version` before the write, but this explanation was not separately measured.

4. **High contention (Scenario B).** Both mechanisms gave 10 winners and 290 clean rejections in 10 rounds. Pessimistic was again faster (avg 15.3 ms vs 25.8 ms), because losers are rejected as soon as they see the seat is taken.

5. **Transactions that abort while holding locks (Scenario C).** This is where the two behave differently. With 5 users aborting after the check, Pessimistic had much higher average and P95 latency (68.9 / 128.5 ms vs 34.6 / 38.1 ms for Optimistic), since other users must wait while a lock is held by a transaction that later aborts. Optimistic never blocks, so it is more predictable here.

6. **Trade-off summary.** Pessimistic: simplest guarantee, fast under short transactions, but waiting and lock-holding risk when transactions are slow. Optimistic: no waiting, better tail latency when transactions are slow or abort, but needs a retry/conflict message in the UI and extra work when conflicts are common. Repeatable Read + retry: no custom locking code, but highest retry cost.

7. **Limitations.** (a) Single machine, client and database on the same host, so network latency is not represented. (b) One hot seat; real cinemas have many seats and showtimes. (c) Serializable isolation is not implemented. (d) Results vary slightly between runs; the pattern, not the exact ms, is the finding. (e) `smoke_test.py` reports total time only, not per-user averages.

## Replace in the main report
- Table 7 note: remove "(raw ms logs pending Part 6)".
- Table 9 and Table 10: replace the `[Pending]` / `—` cells with sections 6.4 and 6.5 above.
- Section 6.4 intro sentence "Populate Tables 9 and 10 ..." → "Tables 9 and 10 were produced from the executed logs below."
- Section 6.5 item 2: add the RACE_DELAY = 0 results from this part.
