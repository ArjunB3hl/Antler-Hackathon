-- Webhooks: subscriptions, logical events, one delivery per (webhook, event), and attempts.
-- `seq` columns are internal: they order lists and back pagination cursors and are never returned.
-- Policy that an addendum may change (the event-type list, the attempt cap, the backoff)
-- lives in app/webhooks, not in CHECK constraints. Only the delivery status set is fixed here.

-- A subscription. `secret` keys the HMAC signature, so it is stored recoverably; it is
-- returned once, by the create route, and never logged. A delete sets `deleted_at`: the
-- row stays because attempts and deliveries reference it.
CREATE TABLE webhooks (
    id text PRIMARY KEY,
    seq bigint GENERATED ALWAYS AS IDENTITY UNIQUE,
    org_id text NOT NULL REFERENCES organizations (id),
    url text NOT NULL,
    event_types text[] NOT NULL,
    secret text NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    deleted_at timestamptz
);

CREATE INDEX webhooks_live_org_seq_idx ON webhooks (org_id, seq) WHERE deleted_at IS NULL;

-- A logical event, written by app.webhooks.events.record_event inside the producer's
-- transaction. `body` is the exact JSON sent on every attempt ({"id","type","created_at","data"}),
-- serialized once so every retry sends identical bytes.
CREATE TABLE webhook_events (
    id text PRIMARY KEY,
    seq bigint GENERATED ALWAYS AS IDENTITY UNIQUE,
    org_id text NOT NULL REFERENCES organizations (id),
    type text NOT NULL,
    body text NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now()
);

-- One logical delivery per subscribed webhook and event, created in the same transaction as
-- the event (fan-out at record time). The UNIQUE constraint makes a duplicate impossible.
-- A worker claims a due row by setting `lease_until`; it records the outcome only while the
-- lease it set is still the row's lease (fencing), so a worker that lost its lease cannot
-- overwrite a newer outcome.
CREATE TABLE webhook_deliveries (
    id text PRIMARY KEY,
    seq bigint GENERATED ALWAYS AS IDENTITY UNIQUE,
    webhook_id text NOT NULL REFERENCES webhooks (id),
    event_id text NOT NULL REFERENCES webhook_events (id),
    status text NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'delivered', 'failed')),
    attempts integer NOT NULL DEFAULT 0 CHECK (attempts >= 0),
    next_attempt_at timestamptz NOT NULL DEFAULT now(),
    lease_until timestamptz,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (webhook_id, event_id)
);

CREATE INDEX webhook_deliveries_due_idx ON webhook_deliveries (next_attempt_at) WHERE status = 'pending';

-- One row per HTTP attempt: what GET .../webhooks/{id}/deliveries lists.
-- `status_code` is NULL when there was no response (timeout, refused, blocked address).
CREATE TABLE webhook_attempts (
    id text PRIMARY KEY,
    seq bigint GENERATED ALWAYS AS IDENTITY UNIQUE,
    webhook_id text NOT NULL REFERENCES webhooks (id),
    delivery_id text NOT NULL REFERENCES webhook_deliveries (id),
    attempt integer NOT NULL CHECK (attempt >= 1),
    status_code integer,
    created_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (delivery_id, attempt)
);

CREATE INDEX webhook_attempts_webhook_seq_idx ON webhook_attempts (webhook_id, seq);
