-- shortcut: temporary 6-table schema and seed data, replace with the main schema SQL once merged
-- PostgreSQL 16+

DROP TABLE IF EXISTS tickets, bookings, seats, showtimes, movies, users CASCADE;

CREATE TABLE users (
    user_id    SERIAL PRIMARY KEY,
    full_name  TEXT NOT NULL,
    email      TEXT NOT NULL UNIQUE,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE movies (
    movie_id         SERIAL PRIMARY KEY,
    title            TEXT NOT NULL,
    duration_minutes INT NOT NULL CHECK (duration_minutes > 0),
    created_at       TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE showtimes (
    showtime_id SERIAL PRIMARY KEY,
    movie_id    INT NOT NULL REFERENCES movies(movie_id),
    room_name   TEXT NOT NULL,
    start_time  TIMESTAMPTZ NOT NULL,
    price       NUMERIC(10, 2) NOT NULL CHECK (price >= 0)
);

CREATE TABLE seats (
    seat_id     SERIAL PRIMARY KEY,
    room_name   TEXT NOT NULL,
    seat_number TEXT NOT NULL,
    UNIQUE (room_name, seat_number)
);

CREATE TABLE bookings (
    booking_id   SERIAL PRIMARY KEY,
    user_id      INT NOT NULL REFERENCES users(user_id),
    showtime_id  INT NOT NULL REFERENCES showtimes(showtime_id),
    status       TEXT NOT NULL CHECK (status IN ('HELD', 'CONFIRMED', 'CANCELLED', 'EXPIRED')),
    total_amount NUMERIC(10, 2) NOT NULL DEFAULT 0 CHECK (total_amount >= 0),
    created_at   TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at   TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE tickets (
    ticket_id   SERIAL PRIMARY KEY,
    booking_id  INT REFERENCES bookings(booking_id) ON DELETE SET NULL,
    showtime_id INT NOT NULL REFERENCES showtimes(showtime_id),
    seat_id     INT NOT NULL REFERENCES seats(seat_id),
    status      TEXT NOT NULL DEFAULT 'AVAILABLE' CHECK (status IN ('AVAILABLE', 'HELD', 'BOOKED')),
    price       NUMERIC(10, 2) NOT NULL CHECK (price >= 0),
    held_until  TIMESTAMPTZ,
    version     INT NOT NULL DEFAULT 1 CHECK (version >= 1),
    updated_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (showtime_id, seat_id),
    CONSTRAINT chk_tickets_state CHECK (
        (status = 'AVAILABLE' AND booking_id IS NULL AND held_until IS NULL) OR
        (status = 'HELD' AND booking_id IS NOT NULL AND held_until IS NOT NULL) OR
        (status = 'BOOKED' AND booking_id IS NOT NULL AND held_until IS NULL)
    )
);

CREATE INDEX idx_tickets_showtime_status ON tickets (showtime_id, status);
CREATE INDEX idx_tickets_held_until ON tickets (held_until) WHERE status = 'HELD';
CREATE INDEX idx_tickets_booking_id ON tickets (booking_id) WHERE booking_id IS NOT NULL;
CREATE INDEX idx_bookings_user_id ON bookings (user_id);

-- Seed sample data
INSERT INTO users (full_name, email)
SELECT 'User ' || g, 'user' || g || '@example.com'
FROM generate_series(1, 50) AS g;

INSERT INTO movies (title, duration_minutes)
VALUES
    ('Interstellar', 169),
    ('Dune: Part Two', 166);

INSERT INTO showtimes (movie_id, room_name, start_time, price)
VALUES
    (1, 'Room 1', NOW() + INTERVAL '1 day', 90000),
    (2, 'Room 2', NOW() + INTERVAL '2 days', 110000);

INSERT INTO seats (room_name, seat_number)
SELECT 'Room 1', chr(64 + r) || c
FROM generate_series(1, 10) AS r
CROSS JOIN generate_series(1, 10) AS c;

INSERT INTO seats (room_name, seat_number)
SELECT 'Room 2', 'A' || c
FROM generate_series(1, 10) AS c;

INSERT INTO tickets (showtime_id, seat_id, status, price, version)
SELECT sh.showtime_id, s.seat_id, 'AVAILABLE', sh.price, 1
FROM showtimes sh
JOIN seats s ON s.room_name = sh.room_name;
