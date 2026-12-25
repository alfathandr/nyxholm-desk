-- Hermes session organization (pin, archive, tags), per-profile prompt presets,
-- and configurable stale-session retention policy (pinned sessions are always protected).
ALTER TABLE hermes_sessions ADD COLUMN pinned INTEGER NOT NULL DEFAULT 0;
ALTER TABLE hermes_sessions ADD COLUMN archived INTEGER NOT NULL DEFAULT 0;
ALTER TABLE hermes_sessions ADD COLUMN tags_json TEXT NOT NULL DEFAULT '[]';

CREATE INDEX idx_hermes_sessions_pin_upd ON hermes_sessions(profile_id, pinned DESC, updated_at DESC);

CREATE TABLE hermes_presets (
  id         TEXT PRIMARY KEY,
  profile_id TEXT NOT NULL,
  title      TEXT NOT NULL,
  prompt     TEXT NOT NULL,
  position   INTEGER NOT NULL DEFAULT 0,
  created_at INTEGER NOT NULL
);
CREATE INDEX idx_hermes_presets_profile ON hermes_presets(profile_id, position ASC, created_at ASC);

CREATE TABLE hermes_settings (
  key        TEXT PRIMARY KEY,
  value      TEXT NOT NULL,
  updated_at INTEGER NOT NULL
);
