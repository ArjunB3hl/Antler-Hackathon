-- GET /api/events?org={slug}: published events of one org in seq order, one index range scan.
-- (The unfiltered public list uses events_published_seq_idx from 0004.)
CREATE INDEX events_org_published_seq_idx ON events (org_id, seq) WHERE status = 'published';
