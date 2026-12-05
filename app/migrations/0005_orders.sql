-- Orders, their lines, tickets, the append-only ledger and per-buyer idempotency keys.
-- (0003 is reserved for login attempts.)
--
-- Inventory lives on ticket_types (sold, held, CHECK sold + held <= quantity); an order
-- records what it holds or bought. Lock order, everywhere: idempotency advisory lock ->
-- event row -> order row -> ticket-type rows in ascending id. Exclusive row locks are
-- FOR NO KEY UPDATE, so they never block the FOR KEY SHARE that foreign-key inserts take.

CREATE TABLE orders (
    id text PRIMARY KEY,
    seq bigint GENERATED ALWAYS AS IDENTITY UNIQUE,
    user_id text NOT NULL REFERENCES users (id),
    event_id text NOT NULL REFERENCES events (id),
    status text NOT NULL CHECK (status IN
        ('pending', 'paid', 'cancelled', 'expired', 'partially_refunded', 'refunded')),
    total_cents bigint NOT NULL CHECK (total_cents >= 0),
    expires_at timestamptz,
    card_last4 text,
    paid_at timestamptz,
    created_at timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX orders_user_seq_idx ON orders (user_id, seq);
CREATE INDEX orders_event_seq_idx ON orders (event_id, seq);
CREATE INDEX orders_pending_expiry_idx ON orders (expires_at) WHERE status = 'pending';

-- One row per ticket type (lines merged); the price is captured at order time.
CREATE TABLE order_items (
    order_id text NOT NULL REFERENCES orders (id),
    ticket_type_id text NOT NULL REFERENCES ticket_types (id),
    quantity integer NOT NULL CHECK (quantity > 0),
    unit_price_cents integer NOT NULL,
    PRIMARY KEY (order_id, ticket_type_id)
);

CREATE TABLE tickets (
    id text PRIMARY KEY,
    seq bigint GENERATED ALWAYS AS IDENTITY UNIQUE,
    order_id text REFERENCES orders (id),          -- NULL for later complimentary imports
    event_id text NOT NULL REFERENCES events (id),
    ticket_type_id text NOT NULL REFERENCES ticket_types (id),
    holder_email text NOT NULL,
    holder_email_key text NOT NULL,
    holder_name text NOT NULL DEFAULT '',
    code text NOT NULL UNIQUE,
    status text NOT NULL DEFAULT 'valid' CHECK (status IN ('valid', 'void', 'checked_in')),
    price_cents integer NOT NULL,
    checked_in_at timestamptz,
    created_at timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX tickets_order_idx ON tickets (order_id);
CREATE INDEX tickets_event_seq_idx ON tickets (event_id, seq);
CREATE INDEX tickets_holder_seq_idx ON tickets (holder_email_key, seq);

-- Append-only. No code path updates or deletes a row; the trigger makes the database refuse it too.
CREATE TABLE ledger_entries (
    id text PRIMARY KEY,
    seq bigint GENERATED ALWAYS AS IDENTITY UNIQUE,
    org_id text NOT NULL REFERENCES organizations (id),
    order_id text NOT NULL REFERENCES orders (id),
    type text NOT NULL CHECK (type IN ('payment', 'refund')),
    amount_cents bigint NOT NULL CHECK (amount_cents >= 0),
    created_at timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX ledger_entries_org_seq_idx ON ledger_entries (org_id, seq);
-- The database refuses a second payment entry for one order.
CREATE UNIQUE INDEX ledger_entries_one_payment_per_order ON ledger_entries (order_id) WHERE type = 'payment';

CREATE FUNCTION ledger_entries_append_only() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION 'ledger_entries is append-only';
END;
$$;

CREATE TRIGGER ledger_entries_no_update_or_delete
    BEFORE UPDATE OR DELETE ON ledger_entries
    FOR EACH ROW EXECUTE FUNCTION ledger_entries_append_only();

-- Per-user idempotency records. Written only for a 201, in the same transaction as the
-- order, under a per-(user, key) advisory lock; response_body is the exact response text.
CREATE TABLE idempotency_keys (
    user_id text NOT NULL REFERENCES users (id),
    key text NOT NULL,
    fingerprint bytea NOT NULL,
    status_code integer NOT NULL,
    response_body text NOT NULL,
    order_id text REFERENCES orders (id),
    created_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (user_id, key)
);
