-- Server-side secrets generated inside the database, never in the repo or the environment.
-- cursor_key: the HMAC key that signs pagination cursors (app/pagination.py). 64 hex-ish
-- characters from two random UUIDs (gen_random_uuid is built into Postgres 13+), about 244 bits.
-- Read once per worker at startup. Rotating it (UPDATE + restart) invalidates every issued cursor.

CREATE TABLE app_secrets (
    name text PRIMARY KEY,
    value text NOT NULL
);

INSERT INTO app_secrets (name, value)
VALUES ('cursor_key', gen_random_uuid()::text || gen_random_uuid()::text);
