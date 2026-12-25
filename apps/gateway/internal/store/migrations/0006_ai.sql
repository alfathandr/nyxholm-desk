-- AI assistant (AI-01..07): providers (key sealed with the server KEK) and a usage log.
CREATE TABLE ai_providers (
  id            TEXT PRIMARY KEY,
  label         TEXT NOT NULL,
  kind          TEXT NOT NULL,      -- gemini | anthropic | openai
  base_url      TEXT NOT NULL,
  model         TEXT NOT NULL,
  enc_key       BLOB NOT NULL,
  allow_private INTEGER NOT NULL DEFAULT 0,
  position      INTEGER NOT NULL DEFAULT 0,
  created_at    INTEGER NOT NULL
);
CREATE TABLE ai_usage (
  id          INTEGER PRIMARY KEY AUTOINCREMENT,
  at          INTEGER NOT NULL,
  feature     TEXT NOT NULL,
  provider_id TEXT NOT NULL,
  label       TEXT NOT NULL,
  model       TEXT NOT NULL,
  tokens_in   INTEGER NOT NULL DEFAULT 0,
  tokens_out  INTEGER NOT NULL DEFAULT 0,
  ok          INTEGER NOT NULL,
  latency_ms  INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX ai_usage_at ON ai_usage(at);
