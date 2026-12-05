-- Failed-login records for the per-email rate limit. One row per COMPLETED credential
-- mismatch (wrong password or no such account), written only after verification, stamped
-- with clock_timestamp() read under the per-key advisory lock. Keyed by the email's
-- comparison key whether or not an account exists, so the limit reveals nothing.

CREATE TABLE login_attempts (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    email_key text NOT NULL,
    attempted_at timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX login_attempts_key_time_idx ON login_attempts (email_key, attempted_at);
