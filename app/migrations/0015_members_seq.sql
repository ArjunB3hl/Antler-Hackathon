-- Member lists are paginated oldest first by an internal seq (never returned), like every list.
-- Identity-events area (numbers 0003, 0006, 0010, 0015). Existing rows get seq values in table
-- order. Safe to re-apply: development volumes that ran this file under its earlier name
-- (0010_members_seq) already have the column, constraint and index.
ALTER TABLE memberships ADD COLUMN IF NOT EXISTS seq bigint GENERATED ALWAYS AS IDENTITY;
DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'memberships_seq_key') THEN
        ALTER TABLE memberships ADD CONSTRAINT memberships_seq_key UNIQUE (seq);
    END IF;
END
$$;
CREATE INDEX IF NOT EXISTS memberships_org_seq_idx ON memberships (org_id, seq);
