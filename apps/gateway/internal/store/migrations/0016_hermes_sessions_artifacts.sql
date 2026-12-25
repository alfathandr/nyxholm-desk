-- Permanent Nyxholm-owned Hermes chat sessions, messages, and per-session artifacts.
-- Sessions and artifacts are NEVER pruned or deleted automatically; only explicit manual deletion by the user removes them.
CREATE TABLE hermes_sessions (
  id                TEXT PRIMARY KEY,
  profile_id        TEXT NOT NULL,
  hermes_session_id TEXT NOT NULL DEFAULT '',
  title             TEXT NOT NULL DEFAULT '',
  source            TEXT NOT NULL DEFAULT 'nyxholm',
  model             TEXT NOT NULL DEFAULT '',
  provider          TEXT NOT NULL DEFAULT '',
  message_count     INTEGER NOT NULL DEFAULT 0,
  artifact_count    INTEGER NOT NULL DEFAULT 0,
  created_at        INTEGER NOT NULL,
  updated_at        INTEGER NOT NULL
);
CREATE INDEX idx_hermes_sessions_profile ON hermes_sessions(profile_id, updated_at DESC);

CREATE TABLE hermes_messages (
  id               TEXT PRIMARY KEY,
  session_id       TEXT NOT NULL REFERENCES hermes_sessions(id) ON DELETE CASCADE,
  role             TEXT NOT NULL,
  content          TEXT NOT NULL DEFAULT '',
  reasoning        TEXT NOT NULL DEFAULT '',
  attachments_json TEXT NOT NULL DEFAULT '[]',
  tools_json       TEXT NOT NULL DEFAULT '[]',
  usage_json       TEXT NOT NULL DEFAULT '',
  runtime_json     TEXT NOT NULL DEFAULT '',
  finish_reason    TEXT NOT NULL DEFAULT '',
  error_code       TEXT NOT NULL DEFAULT '',
  error_text       TEXT NOT NULL DEFAULT '',
  seq              INTEGER NOT NULL DEFAULT 0,
  created_at       INTEGER NOT NULL
);
CREATE INDEX idx_hermes_messages_session ON hermes_messages(session_id, seq ASC, created_at ASC);

CREATE TABLE hermes_artifacts (
  id          TEXT PRIMARY KEY,
  session_id  TEXT NOT NULL REFERENCES hermes_sessions(id) ON DELETE CASCADE,
  profile_id  TEXT NOT NULL,
  message_id  TEXT NOT NULL DEFAULT '',
  identifier  TEXT NOT NULL,
  title       TEXT NOT NULL,
  kind        TEXT NOT NULL DEFAULT 'markdown',
  language    TEXT NOT NULL DEFAULT '',
  content     TEXT NOT NULL,
  version     INTEGER NOT NULL DEFAULT 1,
  created_at  INTEGER NOT NULL,
  updated_at  INTEGER NOT NULL
);
CREATE INDEX idx_hermes_artifacts_session ON hermes_artifacts(session_id, updated_at DESC);
CREATE INDEX idx_hermes_artifacts_ident ON hermes_artifacts(session_id, identifier, version DESC);
