-- WhatsApp via OpenWA: one connection (URL + API key sealed with the KEK).
CREATE TABLE wa_connection (
  id            TEXT PRIMARY KEY CHECK (id = 'main'),
  url           TEXT NOT NULL,
  enc_key       BLOB NOT NULL,
  allow_private INTEGER NOT NULL DEFAULT 0,
  created_at    INTEGER NOT NULL
);
