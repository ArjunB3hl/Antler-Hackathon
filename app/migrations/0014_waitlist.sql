-- Waitlist entries (refunds-waitlist area). `seq` is internal: it fixes first-come-first-served
-- order and positions (position = 1 + entries of the same type with a smaller seq); never returned.
-- Joins, leaves, promotions and the event-cancel clear all run under the ticket-type row lock.

CREATE TABLE waitlist_entries (
    id text PRIMARY KEY,
    seq bigint GENERATED ALWAYS AS IDENTITY UNIQUE,
    ticket_type_id text NOT NULL REFERENCES ticket_types (id),
    user_id text NOT NULL REFERENCES users (id),
    created_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (ticket_type_id, user_id)
);

CREATE INDEX waitlist_entries_type_seq_idx ON waitlist_entries (ticket_type_id, seq);
