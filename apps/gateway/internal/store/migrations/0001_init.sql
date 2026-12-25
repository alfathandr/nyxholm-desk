-- Gateway operational state. Everything here may be rebuilt from Google/Cloudflare except token blobs,
-- which have a copy in the vault bundle (HPKE-sealed, ADR-0005). Times are unix seconds (UTC).

CREATE TABLE kv (
  key        TEXT PRIMARY KEY,
  value      BLOB NOT NULL,
  updated_at INTEGER NOT NULL
);

CREATE TABLE passkeys (
  id            TEXT PRIMARY KEY,
  credential_id BLOB NOT NULL UNIQUE,
  credential    BLOB NOT NULL,  -- JSON go-webauthn Credential (public key, sign count, flags)
  label         TEXT NOT NULL,
  prf           INTEGER NOT NULL DEFAULT 0,
  created_at    INTEGER NOT NULL,
  last_used_at  INTEGER
);

CREATE TABLE sessions (
  id           TEXT PRIMARY KEY,
  family_id    TEXT NOT NULL,
  refresh_hash BLOB NOT NULL UNIQUE,  -- SHA-256 of the refresh token; the token itself is never stored
  device_label TEXT NOT NULL,
  ip           TEXT NOT NULL,
  country      TEXT NOT NULL DEFAULT '',
  passkey_id   TEXT,
  created_at   INTEGER NOT NULL,
  last_seen_at INTEGER NOT NULL,
  expires_at   INTEGER NOT NULL,
  revoked_at   INTEGER
);
CREATE INDEX sessions_family ON sessions(family_id);

-- Hashes of already-rotated refresh tokens, to detect reuse (token theft, blueprint §4.5).
CREATE TABLE used_refresh (
  hash       BLOB PRIMARY KEY,
  session_id TEXT NOT NULL,
  family_id  TEXT NOT NULL,
  used_at    INTEGER NOT NULL
);

CREATE TABLE login_attempts (
  key          TEXT PRIMARY KEY,
  failures     INTEGER NOT NULL,
  locked_until INTEGER NOT NULL,
  updated_at   INTEGER NOT NULL
);

CREATE TABLE integrations (
  id          TEXT PRIMARY KEY,
  provider    TEXT NOT NULL,
  label       TEXT NOT NULL,
  account     TEXT NOT NULL DEFAULT '',
  scopes      TEXT NOT NULL DEFAULT '',
  status      TEXT NOT NULL DEFAULT 'ok',
  token_blob  BLOB NOT NULL,  -- Envelope(KEK) sealed secret, AAD = "integration:<id>"
  escrow_blob BLOB,           -- HPKE-sealed copy that is stored in the vault bundle
  checked_at  INTEGER,
  created_at  INTEGER NOT NULL
);

CREATE TABLE audit (
  id      TEXT PRIMARY KEY,
  at      INTEGER NOT NULL,
  action  TEXT NOT NULL,
  outcome TEXT NOT NULL,
  actor   TEXT NOT NULL DEFAULT '',
  ip      TEXT NOT NULL DEFAULT '',
  detail  TEXT NOT NULL DEFAULT '{}',
  flushed INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX audit_at ON audit(at DESC, id DESC);
CREATE INDEX audit_unflushed ON audit(flushed, at);

CREATE TABLE jobs (
  id       TEXT PRIMARY KEY,
  kind     TEXT NOT NULL,
  run_at   INTEGER NOT NULL,
  payload  BLOB NOT NULL,
  state    TEXT NOT NULL DEFAULT 'pending',
  attempts INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX jobs_due ON jobs(state, run_at);
