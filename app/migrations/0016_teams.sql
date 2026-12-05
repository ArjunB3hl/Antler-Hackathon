-- Addendum A: nested teams inside an organization (identity-events area).
-- `seq` columns are internal: they order lists and back pagination cursors and are never returned.
-- Applies over a populated database: existing events get team_id NULL ("no team").
--
-- Integrity the database enforces by itself:
--   * a team's parent, a team membership's team and an event's team all belong to the SAME org
--     (composite foreign keys on (team id, org_id));
--   * a team member is a member of the org: removing someone from the org (memberships row
--     deleted) removes all their team memberships in that org (ON DELETE CASCADE);
--   * deleting a team removes its memberships (ON DELETE CASCADE); a team that still has child
--     teams or events cannot be deleted (plain foreign keys, no cascade).
-- Depth (at most 5 levels) and cycles are validated by the application under the organization
-- row lock, which serializes all team administration of an org.

CREATE TABLE teams (
    id text PRIMARY KEY,
    seq bigint GENERATED ALWAYS AS IDENTITY UNIQUE,
    org_id text NOT NULL REFERENCES organizations (id),
    name text NOT NULL,
    parent_team_id text,
    created_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (id, org_id),
    CHECK (parent_team_id IS NULL OR parent_team_id <> id),
    FOREIGN KEY (parent_team_id, org_id) REFERENCES teams (id, org_id)
);

CREATE INDEX teams_org_seq_idx ON teams (org_id, seq);
CREATE INDEX teams_parent_team_id_idx ON teams (parent_team_id);

CREATE TABLE team_memberships (
    team_id text NOT NULL,
    user_id text NOT NULL REFERENCES users (id),
    org_id text NOT NULL,
    role text NOT NULL CHECK (role IN ('lead', 'member')),
    seq bigint GENERATED ALWAYS AS IDENTITY UNIQUE,
    created_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (team_id, user_id),
    FOREIGN KEY (team_id, org_id) REFERENCES teams (id, org_id) ON DELETE CASCADE,
    FOREIGN KEY (org_id, user_id) REFERENCES memberships (org_id, user_id) ON DELETE CASCADE
);

CREATE INDEX team_memberships_org_user_idx ON team_memberships (org_id, user_id);
CREATE INDEX team_memberships_team_seq_idx ON team_memberships (team_id, seq);

ALTER TABLE events ADD COLUMN team_id text;
ALTER TABLE events
    ADD CONSTRAINT events_team_fkey FOREIGN KEY (team_id, org_id) REFERENCES teams (id, org_id);
CREATE INDEX events_team_id_idx ON events (team_id);
