-- Refunds (refunds-waitlist area). One row per successful POST .../refunds.
-- `seq` is internal (ordering only, never returned). The money itself lives in
-- ledger_entries (one `refund` entry per row here, written in the same transaction);
-- this table remembers which tickets a refund covered, for the refund object.

CREATE TABLE refunds (
    id text PRIMARY KEY,
    seq bigint GENERATED ALWAYS AS IDENTITY UNIQUE,
    org_id text NOT NULL REFERENCES organizations (id),
    order_id text NOT NULL REFERENCES orders (id),
    amount_cents bigint NOT NULL CHECK (amount_cents >= 0),
    ticket_ids text[] NOT NULL CHECK (cardinality(ticket_ids) > 0),
    created_at timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX refunds_order_seq_idx ON refunds (order_id, seq);
