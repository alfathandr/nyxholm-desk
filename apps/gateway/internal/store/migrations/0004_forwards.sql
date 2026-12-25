-- Port forwards (SSH-50..52): rule in data, credentials sealed with the server KEK.
CREATE TABLE forwards (
  id         TEXT PRIMARY KEY,
  data       TEXT NOT NULL,
  enc_hops   BLOB NOT NULL,
  created_at INTEGER NOT NULL
);
