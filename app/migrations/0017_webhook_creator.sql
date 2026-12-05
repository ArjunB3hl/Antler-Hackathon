-- Addendum A (Teams): who created a webhook, in which capacity, and which ticketed event a
-- webhook event belongs to. Depends only on 0008; no team tables are referenced, so team
-- changes never touch these rows.

-- `created_as` is the capacity at creation: 'owner' (receives everything, as before) or
-- 'lead' (receives only events its creator leads when the event fires). Existing rows were
-- created by owners. `created_by` is NULL only for rows that predate this migration.
ALTER TABLE webhooks
    ADD COLUMN created_by text REFERENCES users (id),
    ADD COLUMN created_as text NOT NULL DEFAULT 'owner' CHECK (created_as IN ('owner', 'lead'));

ALTER TABLE webhooks
    ADD CONSTRAINT webhooks_lead_has_creator CHECK (created_as = 'owner' OR created_by IS NOT NULL);

-- A lead's own list, and the recipient check's "does this org have a subscribed lead webhook".
CREATE INDEX webhooks_live_lead_idx ON webhooks (org_id, created_by, seq)
    WHERE deleted_at IS NULL AND created_as = 'lead';

-- The Gatehouse event (the ticketed event an order, ticket or waitlist entry belongs to)
-- that a webhook event concerns; NULL when the producer did not say. Not a foreign key:
-- it is a record of what the producer passed, used to choose recipients at record time.
ALTER TABLE webhook_events ADD COLUMN ticketing_event_id text;
