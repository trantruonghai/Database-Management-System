DROP TABLE IF EXISTS tickets   CASCADE;
DROP TABLE IF EXISTS bookings  CASCADE;
DROP TABLE IF EXISTS seats     CASCADE;
DROP TABLE IF EXISTS showtimes CASCADE;
DROP TABLE IF EXISTS movies    CASCADE;
DROP TABLE IF EXISTS users     CASCADE;

-- ---------------------------------------------------------------------
-- 1. USERS
-- ---------------------------------------------------------------------
CREATE TABLE users (
    user_id     SERIAL       PRIMARY KEY,
    full_name   VARCHAR(100) NOT NULL,
    email       VARCHAR(150) NOT NULL UNIQUE,
    phone       VARCHAR(20),
    created_at  TIMESTAMP    NOT NULL DEFAULT NOW()
);

-- ---------------------------------------------------------------------
-- 2. MOVIES
-- ---------------------------------------------------------------------
CREATE TABLE movies (
    movie_id      SERIAL       PRIMARY KEY,
    title         VARCHAR(200) NOT NULL,
    genre         VARCHAR(50),
    duration_min  INT          NOT NULL CHECK (duration_min > 0),
    rating        VARCHAR(10),
    release_date  DATE
);

-- ---------------------------------------------------------------------
-- 3. SHOWTIMES
-- ---------------------------------------------------------------------
CREATE TABLE showtimes (
    showtime_id  SERIAL        PRIMARY KEY,
    movie_id     INT           NOT NULL REFERENCES movies(movie_id) ON DELETE CASCADE,
    hall_name    VARCHAR(30)   NOT NULL,
    start_time   TIMESTAMP     NOT NULL,
    ticket_price NUMERIC(10,2) NOT NULL CHECK (ticket_price >= 0),
    CONSTRAINT uq_showtime_hall_time UNIQUE (hall_name, start_time)
);

-- ---------------------------------------------------------------------
-- 4. SEATS  (one row per seat PER SHOWTIME = the row that gets locked)
--    status  : AVAILABLE -> HELD -> BOOKED   (HELD expires -> AVAILABLE)
--    version : used by Part 4 (optimistic locking)
--    held_by / held_until : used for the temporary hold
-- ---------------------------------------------------------------------
CREATE TABLE seats (
    seat_id      SERIAL      PRIMARY KEY,
    showtime_id  INT         NOT NULL REFERENCES showtimes(showtime_id) ON DELETE CASCADE,
    seat_row     CHAR(1)     NOT NULL,
    seat_number  INT         NOT NULL CHECK (seat_number > 0),
    status       VARCHAR(10) NOT NULL DEFAULT 'AVAILABLE'
                 CHECK (status IN ('AVAILABLE', 'HELD', 'BOOKED')),
    version      INT         NOT NULL DEFAULT 0,
    held_by      INT         REFERENCES users(user_id) ON DELETE SET NULL,
    held_until   TIMESTAMP,
    updated_at   TIMESTAMP   NOT NULL DEFAULT NOW(),

    -- the same seat cannot exist twice for one showtime
    CONSTRAINT uq_showtime_seat UNIQUE (showtime_id, seat_row, seat_number),

    -- a HELD seat must always say who holds it and until when
    CONSTRAINT chk_hold_consistency CHECK (
        (status = 'HELD' AND held_by IS NOT NULL AND held_until IS NOT NULL)
        OR (status <> 'HELD')
    )
);

-- ---------------------------------------------------------------------
-- 5. BOOKINGS
-- ---------------------------------------------------------------------
CREATE TABLE bookings (
    booking_id    SERIAL        PRIMARY KEY,
    user_id       INT           NOT NULL REFERENCES users(user_id),
    showtime_id   INT           NOT NULL REFERENCES showtimes(showtime_id),
    booking_time  TIMESTAMP     NOT NULL DEFAULT NOW(),
    total_amount  NUMERIC(10,2) NOT NULL DEFAULT 0 CHECK (total_amount >= 0),
    status        VARCHAR(10)   NOT NULL DEFAULT 'CONFIRMED'
                  CHECK (status IN ('PENDING', 'CONFIRMED', 'CANCELLED'))
);

-- ---------------------------------------------------------------------
-- 6. TICKETS
--    UNIQUE (seat_id): a seat of a showtime can have only ONE ticket.
--    This is the last line of defence against double-booking, even if
--    application-level locking has a bug.
-- ---------------------------------------------------------------------
CREATE TABLE tickets (
    ticket_id   SERIAL        PRIMARY KEY,
    booking_id  INT           NOT NULL REFERENCES bookings(booking_id) ON DELETE CASCADE,
    seat_id     INT           NOT NULL REFERENCES seats(seat_id),
    price       NUMERIC(10,2) NOT NULL CHECK (price >= 0),
    issued_at   TIMESTAMP     NOT NULL DEFAULT NOW(),
    CONSTRAINT uq_ticket_seat UNIQUE (seat_id)
);

-- ---------------------------------------------------------------------
-- INDEXES  (PK and UNIQUE columns are already indexed automatically)
-- ---------------------------------------------------------------------
-- Seat map of one showtime filtered by status (main query of the demo UI)
CREATE INDEX idx_seats_showtime_status ON seats (showtime_id, status);

-- Only HELD rows: fast scan for expired holds
CREATE INDEX idx_seats_held_until ON seats (held_until) WHERE status = 'HELD';

CREATE INDEX idx_showtimes_movie_time ON showtimes (movie_id, start_time);
CREATE INDEX idx_bookings_user        ON bookings (user_id);
CREATE INDEX idx_bookings_showtime    ON bookings (showtime_id);
CREATE INDEX idx_tickets_booking      ON tickets (booking_id);

-- =====================================================================
-- SAMPLE DATA
-- =====================================================================
INSERT INTO users (full_name, email, phone) VALUES
    ('Nguyễn Văn An',   'an.nguyen@example.com',   '0901000001'),
    ('Trần Thị Bình',   'binh.tran@example.com',   '0901000002'),
    ('Lê Hoàng Cường',  'cuong.le@example.com',    '0901000003'),
    ('Phạm Minh Dũng',  'dung.pham@example.com',   '0901000004'),
    ('Võ Thanh Hà',     'ha.vo@example.com',       '0901000005'),
    ('Đặng Quốc Khánh', 'khanh.dang@example.com',  '0901000006'),
    ('Bùi Ngọc Lan',    'lan.bui@example.com',     '0901000007'),
    ('Hoàng Gia Minh',  'minh.hoang@example.com',  '0901000008'),
    ('Phan Thu Ngân',   'ngan.phan@example.com',   '0901000009'),
    ('Đỗ Anh Tuấn',     'tuan.do@example.com',     '0901000010');

INSERT INTO movies (title, genre, duration_min, rating, release_date) VALUES
    ('Avengers: Endgame',   'Action',  181, 'T13', '2019-04-26'),
    ('Inside Out 2',        'Animation',96, 'P',   '2024-06-14'),
    ('Dune: Part Two',      'Sci-Fi',  166, 'T13', '2024-03-01'),
    ('Mai',                 'Romance', 131, 'T18', '2024-02-10');

INSERT INTO showtimes (movie_id, hall_name, start_time, ticket_price) VALUES
    (1, 'Hall 1', '2026-12-20 18:00', 90000),
    (2, 'Hall 2', '2026-12-20 15:00', 80000),
    (3, 'Hall 1', '2026-12-21 20:00', 100000),
    (4, 'Hall 3', '2026-12-21 19:30', 95000);

-- 8 rows (A-H) x 10 seats = 80 seats for every showtime
INSERT INTO seats (showtime_id, seat_row, seat_number)
SELECT s.showtime_id, chr(64 + r), n
FROM showtimes s
CROSS JOIN generate_series(1, 8)  AS r
CROSS JOIN generate_series(1, 10) AS n;

-- Booked seats for showtime 1: user 1 buys A1, A2 / user 2 buys B5
INSERT INTO bookings (user_id, showtime_id, total_amount, status) VALUES
    (1, 1, 180000, 'CONFIRMED'),
    (2, 1,  90000, 'CONFIRMED');

INSERT INTO tickets (booking_id, seat_id, price)
SELECT 1, seat_id, 90000 FROM seats
 WHERE showtime_id = 1 AND seat_row = 'A' AND seat_number IN (1, 2);
INSERT INTO tickets (booking_id, seat_id, price)
SELECT 2, seat_id, 90000 FROM seats
 WHERE showtime_id = 1 AND seat_row = 'B' AND seat_number = 5;

UPDATE seats SET status = 'BOOKED', version = version + 1
 WHERE seat_id IN (SELECT seat_id FROM tickets);

-- Seats currently held (not yet paid) for showtime 1
UPDATE seats
   SET status = 'HELD', held_by = 3, held_until = NOW() + INTERVAL '5 minutes'
 WHERE showtime_id = 1 AND seat_row = 'C' AND seat_number IN (4, 5);

-- Hot seat for concurrency tests: showtime 2, seat D5 (left AVAILABLE)

-- =====================================================================
-- USEFUL QUERIES FOR OTHER PARTS
-- =====================================================================
-- Seat map for the demo UI (Part 5):
--   SELECT seat_row, seat_number, status FROM seats
--    WHERE showtime_id = 1 ORDER BY seat_row, seat_number;
--
-- Pessimistic locking (Part 3):
--   BEGIN;
--   SELECT * FROM seats WHERE seat_id = :id FOR UPDATE;
--   -- check status = 'AVAILABLE', then UPDATE + INSERT ticket
--   COMMIT;
--
-- Optimistic locking (Part 4):
--   UPDATE seats SET status = 'BOOKED', version = version + 1, updated_at = NOW()
--    WHERE seat_id = :id AND version = :old_version AND status = 'AVAILABLE';
--   -- 0 rows affected  => conflict, ROLLBACK and report error
--
-- Release expired holds:
--   UPDATE seats SET status = 'AVAILABLE', held_by = NULL, held_until = NULL,
--                    version = version + 1
--    WHERE status = 'HELD' AND held_until < NOW();
--
-- Reset test data (Part 6):
--   UPDATE seats SET status='AVAILABLE', held_by=NULL, held_until=NULL, version=0
--    WHERE showtime_id = 2;
--   DELETE FROM tickets WHERE seat_id IN (SELECT seat_id FROM seats WHERE showtime_id = 2);
