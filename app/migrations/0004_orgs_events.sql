-- Tenancy, events and ticket-type inventory.
-- `seq` columns are internal: they order lists and back pagination cursors and are never returned.
-- (0003 is reserved for login attempts on the slice-1-login-logout branch.)

CREATE TABLE organizations (
    id text PRIMARY KEY,
    seq bigint GENERATED ALWAYS AS IDENTITY UNIQUE,
    name text NOT NULL,
    slug text NOT NULL UNIQUE,
    created_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE memberships (
    org_id text NOT NULL REFERENCES organizations (id),
    user_id text NOT NULL REFERENCES users (id),
    role text NOT NULL CHECK (role IN ('owner', 'staff')),
    created_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (org_id, user_id)
);

CREATE INDEX memberships_user_id_idx ON memberships (user_id);

-- An event row owns its status. Every mutation of an event or of its ticket-type
-- definitions locks this row first (SELECT ... FOR NO KEY UPDATE), which serializes them.
CREATE TABLE events (
    id text PRIMARY KEY,
    seq bigint GENERATED ALWAYS AS IDENTITY UNIQUE,
    org_id text NOT NULL REFERENCES organizations (id),
    title text NOT NULL,
    description text NOT NULL DEFAULT '',
    timezone text NOT NULL,
    starts_at_local text NOT NULL,
    ends_at_local text NOT NULL,
    starts_at timestamptz NOT NULL,
    ends_at timestamptz NOT NULL,
    status text NOT NULL DEFAULT 'draft' CHECK (status IN ('draft', 'published', 'cancelled')),
    created_at timestamptz NOT NULL DEFAULT now(),
    CHECK (ends_at > starts_at)
);

CREATE INDEX events_org_seq_idx ON events (org_id, seq);
CREATE INDEX events_published_seq_idx ON events (seq) WHERE status = 'published';

-- A ticket-type row owns its inventory counters. remaining = quantity - sold - held.
-- The CHECK makes the database itself refuse an oversell, whatever the application does.
CREATE TABLE ticket_types (
    id text PRIMARY KEY,
    seq bigint GENERATED ALWAYS AS IDENTITY UNIQUE,
    event_id text NOT NULL REFERENCES events (id),
    name text NOT NULL,
    price_cents integer NOT NULL CHECK (price_cents BETWEEN 0 AND 100000000),
    quantity integer NOT NULL CHECK (quantity BETWEEN 1 AND 1000000),
    max_per_order integer NOT NULL DEFAULT 10 CHECK (max_per_order BETWEEN 1 AND 1000),
    sales_start timestamptz,
    sales_end timestamptz,
    sold integer NOT NULL DEFAULT 0,
    held integer NOT NULL DEFAULT 0,
    created_at timestamptz NOT NULL DEFAULT now(),
    CHECK (sold >= 0 AND held >= 0 AND sold + held <= quantity),
    CHECK (sales_start IS NULL OR sales_end IS NULL OR sales_end > sales_start)
);

CREATE INDEX ticket_types_event_seq_idx ON ticket_types (event_id, seq);
