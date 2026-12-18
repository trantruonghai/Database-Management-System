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