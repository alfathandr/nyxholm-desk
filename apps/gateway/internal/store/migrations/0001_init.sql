-- Gateway state. Times are unix seconds (UTC).

CREATE TABLE kv (
  key        TEXT PRIMARY KEY,
  value      BYTEA NOT NULL,
  updated_at BIGINT NOT NULL
);

CREATE TABLE passkeys (
  id            TEXT PRIMARY KEY,
  credential_id BYTEA NOT NULL UNIQUE,
  credential    BYTEA NOT NULL,  -- JSON go-webauthn Credential (public key, sign count, flags)
  label         TEXT NOT NULL,
  prf           BIGINT NOT NULL DEFAULT 0,
  created_at    BIGINT NOT NULL,
  last_used_at  BIGINT
);

CREATE TABLE sessions (
  id           TEXT PRIMARY KEY,
  family_id    TEXT NOT NULL,
  refresh_hash BYTEA NOT NULL UNIQUE,  -- SHA-256 of the refresh token; the token itself is never stored
  device_label TEXT NOT NULL,
  ip           TEXT NOT NULL,
  country      TEXT NOT NULL DEFAULT '',
  passkey_id   TEXT,
  created_at   BIGINT NOT NULL,
  last_seen_at BIGINT NOT NULL,
  expires_at   BIGINT NOT NULL,
  revoked_at   BIGINT
);
CREATE INDEX sessions_family ON sessions(family_id);

-- Hashes of already-rotated refresh tokens, to detect reuse (token theft, blueprint §4.5).
CREATE TABLE used_refresh (
  hash       BYTEA PRIMARY KEY,
  session_id TEXT NOT NULL,
  family_id  TEXT NOT NULL,
  used_at    BIGINT NOT NULL
);

CREATE TABLE login_attempts (
  key          TEXT PRIMARY KEY,
  failures     BIGINT NOT NULL,
  locked_until BIGINT NOT NULL,
  updated_at   BIGINT NOT NULL
);

CREATE TABLE audit (
  id      TEXT PRIMARY KEY,
  at      BIGINT NOT NULL,
  action  TEXT NOT NULL,
  outcome TEXT NOT NULL,
  actor   TEXT NOT NULL DEFAULT '',
  ip      TEXT NOT NULL DEFAULT '',
  detail  TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX audit_at ON audit(at DESC, id DESC);
