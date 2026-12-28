CREATE TABLE account_engines (
  account_id  TEXT PRIMARY KEY REFERENCES exness_accounts(id) ON DELETE CASCADE,
  user_id     TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  port        BIGINT NOT NULL UNIQUE,
  schema_name TEXT NOT NULL UNIQUE,
  created_at  BIGINT NOT NULL
);
CREATE INDEX account_engines_user_idx ON account_engines(user_id);

ALTER TABLE removed_engines ADD COLUMN IF NOT EXISTS schema_name TEXT NOT NULL DEFAULT '';

-- Migrate existing active Exness account of each user to inherit their existing engine port & schema.
INSERT INTO account_engines (account_id, user_id, port, schema_name, created_at)
SELECT a.id, a.user_id, e.port, 'engine_' || replace(e.user_id, '-', ''), e.created_at
FROM exness_accounts a
JOIN engines e ON e.user_id = a.user_id
WHERE a.is_active = 1 AND a.enabled = 1
ON CONFLICT (account_id) DO NOTHING;

DELETE FROM engines e
WHERE EXISTS (SELECT 1 FROM account_engines ae WHERE ae.user_id = e.user_id);
