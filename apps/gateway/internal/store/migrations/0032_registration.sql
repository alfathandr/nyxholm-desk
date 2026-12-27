-- The WhatsApp number of the user, for password codes. Digits with country code, empty until they give one.
ALTER TABLE users ADD COLUMN phone TEXT NOT NULL DEFAULT '';

-- One pending code per user. Only a keyed hash of the code is stored.
CREATE TABLE password_codes (
  user_id    TEXT PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
  code_hash  BYTEA NOT NULL,
  attempts   BIGINT NOT NULL DEFAULT 0,
  expires_at BIGINT NOT NULL
);
