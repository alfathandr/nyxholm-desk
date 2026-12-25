-- Cloudflare (CF-01): API tokens sealed with the server KEK; one row per added account/token.
CREATE TABLE cf_accounts (
  id         TEXT PRIMARY KEY,
  label      TEXT NOT NULL,
  enc_token  BLOB NOT NULL,
  accounts   TEXT NOT NULL DEFAULT '[]', -- [{"id":"…","name":"…"}] visible to the token
  created_at INTEGER NOT NULL
);
CREATE TABLE cf_alerts (
  k TEXT PRIMARY KEY,   -- dedupe key of an alert already raised
  at INTEGER NOT NULL
);
