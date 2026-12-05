-- Failed-login records for the per-email rate limit. One row per attempt that
-- reached the credential check and has not (yet) succeeded. Keyed by the email's
-- comparison key whether or not an account exists, so the limit reveals nothing.

CREATE TABLE login_attempts (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    email_key text NOT NULL,
    attempted_at timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX login_attempts_key_time_idx ON login_attempts (email_key, attempted_at);
