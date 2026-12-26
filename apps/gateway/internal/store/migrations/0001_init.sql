-- Gateway state. Times are unix seconds (UTC).

CREATE TABLE kv (
  key        TEXT PRIMARY KEY,
  value      BYTEA NOT NULL,
  updated_at BIGINT NOT NULL
);

CREATE TABLE users (
  id            TEXT PRIMARY KEY,
  email         TEXT NOT NULL UNIQUE CHECK (email = lower(email)),
  name          TEXT NOT NULL,
  role          TEXT NOT NULL CHECK (role IN ('admin', 'user')),
  password_hash TEXT NOT NULL,  -- Argon2id with its salt and cost; the password itself is never stored
  created_at    BIGINT NOT NULL,
  disabled_at   BIGINT
);

-- Bots an admin lets a user see and start. Admins are not limited by this table.
CREATE TABLE bot_access (
  user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  bot_id  TEXT NOT NULL CHECK (bot_id IN ('mm_hunter', 'trend_runner')),
  PRIMARY KEY (user_id, bot_id)
);

CREATE TABLE sessions (
  id           TEXT PRIMARY KEY,
  user_id      TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  family_id    TEXT NOT NULL,
  refresh_hash BYTEA NOT NULL UNIQUE,  -- SHA-256 of the refresh token; the token itself is never stored
  device_label TEXT NOT NULL,
  ip           TEXT NOT NULL,
  country      TEXT NOT NULL DEFAULT '',
  created_at   BIGINT NOT NULL,
  last_seen_at BIGINT NOT NULL,
  expires_at   BIGINT NOT NULL,
  revoked_at   BIGINT
);
CREATE INDEX sessions_family ON sessions(family_id);
CREATE INDEX sessions_user ON sessions(user_id);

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
