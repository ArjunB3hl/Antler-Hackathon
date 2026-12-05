-- Member lists are paginated oldest first by an internal seq (never returned), like every list.
-- Same number family as 0010_public_event_list_index (identity-events area); the two are
-- independent, so either may be applied first. Existing rows get seq values in table order.
ALTER TABLE memberships ADD COLUMN seq bigint GENERATED ALWAYS AS IDENTITY;
ALTER TABLE memberships ADD CONSTRAINT memberships_seq_key UNIQUE (seq);
CREATE INDEX memberships_org_seq_idx ON memberships (org_id, seq);
