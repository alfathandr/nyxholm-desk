-- Google Calendar push channel (PLAN realtime): the channel id, a hash of its secret token and its expiry (Google expires them within 7 days).
CREATE TABLE cal_watch (
  id         TEXT PRIMARY KEY CHECK (id = 'main'),
  channel_id TEXT NOT NULL,
  token_hash TEXT NOT NULL,
  resource_id TEXT NOT NULL DEFAULT '',
  expires_at INTEGER NOT NULL
);
