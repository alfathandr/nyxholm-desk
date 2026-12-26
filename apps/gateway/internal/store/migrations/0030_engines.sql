-- One engine per user: where it listens, whose Exness accounts it trades and whose events it reports.
-- Its token and database password are derived from the server KEK and are not stored.
CREATE TABLE engines (
  user_id    TEXT PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
  port       BIGINT NOT NULL UNIQUE,
  created_at BIGINT NOT NULL
);

ALTER TABLE exness_accounts ADD COLUMN user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE;
DROP INDEX exness_accounts_one_active;
CREATE UNIQUE INDEX exness_accounts_one_active ON exness_accounts(user_id) WHERE is_active = 1;
-- Two engines on one Exness account would change each other's positions.
CREATE UNIQUE INDEX exness_accounts_number ON exness_accounts(account_id);

ALTER TABLE desk_events ADD COLUMN user_id TEXT NOT NULL DEFAULT '';
CREATE INDEX desk_events_user ON desk_events(user_id, id);
