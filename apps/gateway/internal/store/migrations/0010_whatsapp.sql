-- WhatsApp via OpenWA: one connection (URL + API key sealed with the KEK).
CREATE TABLE wa_connection (
  id            TEXT PRIMARY KEY CHECK (id = 'main'),
  url           TEXT NOT NULL,
  enc_key       BYTEA NOT NULL,
  allow_private BIGINT NOT NULL DEFAULT 0,
  created_at    BIGINT NOT NULL
);
