-- Hermes Agent profiles (multiplexed /p/<slug> or standalone gateways): API_SERVER_KEY sealed with server KEK.
CREATE TABLE hermes_profiles (
  id               TEXT PRIMARY KEY,
  name             TEXT NOT NULL,
  slug             TEXT NOT NULL DEFAULT '',
  description      TEXT NOT NULL DEFAULT '',
  color            TEXT NOT NULL DEFAULT 'sky',
  base_url         TEXT NOT NULL,
  enc_key          BLOB NOT NULL,
  allow_private    INTEGER NOT NULL DEFAULT 0,
  default_provider TEXT NOT NULL DEFAULT '',
  default_model    TEXT NOT NULL DEFAULT '',
  reasoning_effort TEXT NOT NULL DEFAULT '',
  service_tier     TEXT NOT NULL DEFAULT '',
  system_prompt    TEXT NOT NULL DEFAULT '',
  is_default       INTEGER NOT NULL DEFAULT 0,
  position         INTEGER NOT NULL DEFAULT 0,
  created_at       INTEGER NOT NULL
);

CREATE TABLE hermes_settings (
  key        TEXT PRIMARY KEY,
  value      TEXT NOT NULL,
  updated_at INTEGER NOT NULL
);
