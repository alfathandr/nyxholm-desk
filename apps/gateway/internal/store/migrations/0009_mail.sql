-- Mail (MAIL-04, 25, 26, 31, 36): outbox (undo/scheduled send), snooze returns, new-mail watcher state, settings.
CREATE TABLE mail_outbox (
  id         TEXT PRIMARY KEY,
  account    TEXT NOT NULL,
  enc_raw    BLOB NOT NULL,
  thread_id  TEXT NOT NULL DEFAULT '',
  send_at    INTEGER NOT NULL,
  scheduled  INTEGER NOT NULL DEFAULT 0,
  status     TEXT NOT NULL DEFAULT 'pending', -- pending | sending | sent | failed | cancelled
  attempts   INTEGER NOT NULL DEFAULT 0,
  error      TEXT NOT NULL DEFAULT '',
  subject    TEXT NOT NULL DEFAULT '',
  created_at INTEGER NOT NULL,
  sent_at    INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX mail_outbox_due ON mail_outbox(status, send_at);

CREATE TABLE mail_snooze (
  id        TEXT PRIMARY KEY,
  account   TEXT NOT NULL,
  thread_id TEXT NOT NULL,
  label_id  TEXT NOT NULL,
  until     INTEGER NOT NULL,
  status    TEXT NOT NULL DEFAULT 'pending' -- pending | done | cancelled
);
CREATE INDEX mail_snooze_due ON mail_snooze(status, until);

CREATE TABLE mail_watch (
  account    TEXT PRIMARY KEY,
  history_id TEXT NOT NULL
);

CREATE TABLE mail_kv (
  k TEXT PRIMARY KEY,
  v TEXT NOT NULL
);
