-- Event cover images (door writer). Stored in Postgres: the API container is
-- stateless and its filesystem is read-only.
-- One cover per event; a new upload replaces the row. `has_cover` lets every event
-- read build `cover_url` without touching the image bytes.

CREATE TABLE event_covers (
    event_id text PRIMARY KEY REFERENCES events (id),
    content_type text NOT NULL CHECK (content_type IN ('image/png', 'image/jpeg')),
    data bytea NOT NULL,
    byte_size integer NOT NULL CHECK (byte_size BETWEEN 1 AND 5242880),
    updated_at timestamptz NOT NULL DEFAULT now()
);

-- Images are already compressed: store them out of line without trying to compress again.
ALTER TABLE event_covers ALTER COLUMN data SET STORAGE EXTERNAL;

ALTER TABLE events ADD COLUMN has_cover boolean NOT NULL DEFAULT false;
