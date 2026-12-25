-- WhatsApp via OpenWA (WA-02): one connection (URL + API key sealed with the KEK), webhook ids per session, and seen webhook ids for dedupe (WA-44).
CREATE TABLE wa_connection (
  id            TEXT PRIMARY KEY CHECK (id = 'main'),
  url           TEXT NOT NULL,
  enc_key       BLOB NOT NULL,
  enc_secret    BLOB NOT NULL,   -- HMAC secret for /hooks/wa
  allow_private INTEGER NOT NULL DEFAULT 0,
  created_at    INTEGER NOT NULL
);
CREATE TABLE wa_webhooks (
  session    TEXT PRIMARY KEY,
  webhook_id TEXT NOT NULL,
  created_at INTEGER NOT NULL
);
CREATE TABLE wa_seen (
  id TEXT PRIMARY KEY,
  at INTEGER NOT NULL
);
