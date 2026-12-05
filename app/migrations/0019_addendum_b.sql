-- Addendum B (promo codes, fees and tax, reserved seats, transfers): the ONE shared schema
-- migration, written from the shared contract section B1 verbatim (identity-events area).
-- Applies over a populated database; the three UPDATEs backfill legacy rows.

ALTER TABLE ticket_types ADD COLUMN fee_cents integer NOT NULL DEFAULT 0 CHECK (fee_cents BETWEEN 0 AND 100000000);
ALTER TABLE ticket_types ADD COLUMN seated boolean NOT NULL DEFAULT false;
ALTER TABLE events ADD COLUMN tax_rate_bps integer NOT NULL DEFAULT 0 CHECK (tax_rate_bps BETWEEN 0 AND 2500);

CREATE TABLE promo_codes (
    id text PRIMARY KEY,
    seq bigint GENERATED ALWAYS AS IDENTITY UNIQUE,
    event_id text NOT NULL REFERENCES events (id),
    code text NOT NULL,                              -- stored UPPER CASE; matching = upper(input)
    discount_type text NOT NULL CHECK (discount_type IN ('percent', 'amount')),
    discount_value integer NOT NULL CHECK (discount_value >= 1),
    max_redemptions integer CHECK (max_redemptions IS NULL OR max_redemptions >= 1),
    ticket_type_ids text[] NOT NULL DEFAULT '{}',    -- empty = every ticket type of the event
    starts_at timestamptz,
    ends_at timestamptz,
    active boolean NOT NULL DEFAULT true,
    redemptions integer NOT NULL DEFAULT 0 CHECK (redemptions >= 0),
    created_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (event_id, code),
    CHECK (discount_type <> 'percent' OR discount_value <= 100),
    CHECK (max_redemptions IS NULL OR redemptions <= max_redemptions),
    CHECK (starts_at IS NULL OR ends_at IS NULL OR ends_at > starts_at)
);
CREATE INDEX promo_codes_event_seq_idx ON promo_codes (event_id, seq);

ALTER TABLE orders ADD COLUMN subtotal_cents bigint NOT NULL DEFAULT 0;
ALTER TABLE orders ADD COLUMN discount_cents bigint NOT NULL DEFAULT 0;
ALTER TABLE orders ADD COLUMN fees_cents bigint NOT NULL DEFAULT 0;
ALTER TABLE orders ADD COLUMN tax_cents bigint NOT NULL DEFAULT 0;
ALTER TABLE orders ADD COLUMN promo_code_id text REFERENCES promo_codes (id);
UPDATE orders SET subtotal_cents = total_cents;      -- legacy orders: no discount, fee or tax

-- One redemption per (code, user) while that user's order is pending or was ever paid.
-- The row is DELETED (and promo_codes.redemptions decremented) when the order expires or is
-- cancelled before payment. Refunds never touch it.
CREATE TABLE promo_redemptions (
    promo_code_id text NOT NULL REFERENCES promo_codes (id),
    user_id text NOT NULL REFERENCES users (id),
    order_id text NOT NULL UNIQUE REFERENCES orders (id),
    created_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (promo_code_id, user_id)
);

-- Per-unit quote stored with the pending order, before tickets exist. Within one line every unit
-- has the same price, discount, fee and tax, so per-line unit columns are exact.
ALTER TABLE order_items ADD COLUMN unit_discount_cents integer NOT NULL DEFAULT 0;
ALTER TABLE order_items ADD COLUMN unit_fee_cents integer NOT NULL DEFAULT 0;
ALTER TABLE order_items ADD COLUMN unit_tax_cents integer NOT NULL DEFAULT 0;

CREATE TABLE seats (
    id text PRIMARY KEY,
    seq bigint GENERATED ALWAYS AS IDENTITY UNIQUE,   -- creation order = seat-map order
    ticket_type_id text NOT NULL REFERENCES ticket_types (id),
    label text NOT NULL,                              -- as created
    label_key text NOT NULL,                          -- lower(label), for matching
    status text NOT NULL DEFAULT 'available' CHECK (status IN ('available', 'held', 'sold')),
    order_id text REFERENCES orders (id),             -- the pending or paid order that has it; NULL when available
    UNIQUE (ticket_type_id, label_key),
    CHECK ((status = 'available') = (order_id IS NULL))
);
CREATE INDEX seats_type_seq_idx ON seats (ticket_type_id, seq);
CREATE INDEX seats_order_idx ON seats (order_id) WHERE order_id IS NOT NULL;

ALTER TABLE tickets ADD COLUMN price_paid_cents integer NOT NULL DEFAULT 0;
ALTER TABLE tickets ADD COLUMN fee_cents integer NOT NULL DEFAULT 0;
ALTER TABLE tickets ADD COLUMN tax_cents integer NOT NULL DEFAULT 0;
ALTER TABLE tickets ADD COLUMN refunded_cents integer NOT NULL DEFAULT 0;
ALTER TABLE tickets ADD COLUMN seat_id text REFERENCES seats (id);
ALTER TABLE tickets ADD COLUMN seat_label text;       -- copy of seats.label; NULL for unseated
ALTER TABLE tickets ADD COLUMN transfer_count integer NOT NULL DEFAULT 0 CHECK (transfer_count BETWEEN 0 AND 3);
UPDATE tickets SET price_paid_cents = price_cents;    -- legacy tickets paid their list price
UPDATE tickets SET refunded_cents = price_cents WHERE status = 'void';  -- legacy refunds returned the price
CREATE UNIQUE INDEX tickets_live_seat_idx ON tickets (seat_id) WHERE seat_id IS NOT NULL AND status <> 'void';
