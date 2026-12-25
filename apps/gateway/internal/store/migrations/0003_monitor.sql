-- Monitoring, notifications, uptime and backup watching (Phase 2). Host credentials are sealed with the server KEK.
CREATE TABLE mon_hosts (
  host_id     TEXT PRIMARY KEY,
  label       TEXT NOT NULL,
  address     TEXT NOT NULL,
  enc_hops    BLOB NOT NULL,
  enabled     INTEGER NOT NULL DEFAULT 1,
  thresholds  TEXT NOT NULL DEFAULT '{}',
  ssl_domains TEXT NOT NULL DEFAULT '[]',
  created_at  INTEGER NOT NULL,
  updated_at  INTEGER NOT NULL
);
CREATE TABLE mon_samples (
  host_id TEXT NOT NULL,
  res     INTEGER NOT NULL,
  ts      INTEGER NOT NULL,
  data    TEXT NOT NULL,
  PRIMARY KEY (host_id, res, ts)
) WITHOUT ROWID;
CREATE TABLE mon_heavy (
  host_id TEXT PRIMARY KEY,
  at      INTEGER NOT NULL,
  data    TEXT NOT NULL
);
CREATE TABLE notifications (
  id       TEXT PRIMARY KEY,
  at       INTEGER NOT NULL,
  kind     TEXT NOT NULL,
  severity TEXT NOT NULL,
  title    TEXT NOT NULL,
  body     TEXT NOT NULL DEFAULT '',
  ref      TEXT NOT NULL DEFAULT '',
  read     INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX notifications_at ON notifications(at DESC, id DESC);
CREATE TABLE push_subs (
  endpoint   TEXT PRIMARY KEY,
  p256dh     TEXT NOT NULL,
  auth       TEXT NOT NULL,
  created_at INTEGER NOT NULL
);
CREATE TABLE mon_kv (
  name TEXT PRIMARY KEY,
  blob BLOB NOT NULL
);
CREATE TABLE up_monitors (
  id         TEXT PRIMARY KEY,
  data       TEXT NOT NULL,
  enabled    INTEGER NOT NULL DEFAULT 1,
  created_at INTEGER NOT NULL
);
CREATE TABLE up_checks (
  monitor_id TEXT NOT NULL,
  ts         INTEGER NOT NULL,
  ok         INTEGER NOT NULL,
  status     INTEGER NOT NULL DEFAULT 0,
  total_ms   INTEGER NOT NULL DEFAULT 0,
  dns_ms     INTEGER NOT NULL DEFAULT 0,
  tcp_ms     INTEGER NOT NULL DEFAULT 0,
  tls_ms     INTEGER NOT NULL DEFAULT 0,
  ttfb_ms    INTEGER NOT NULL DEFAULT 0,
  ip         TEXT NOT NULL DEFAULT '',
  err        TEXT NOT NULL DEFAULT '',
  PRIMARY KEY (monitor_id, ts)
) WITHOUT ROWID;
CREATE TABLE up_incidents (
  id         TEXT PRIMARY KEY,
  monitor_id TEXT NOT NULL,
  started_at INTEGER NOT NULL,
  ended_at   INTEGER,
  cause      TEXT NOT NULL DEFAULT ''
);
CREATE INDEX up_incidents_mon ON up_incidents(monitor_id, started_at DESC);
CREATE TABLE up_ssl (
  monitor_id TEXT PRIMARY KEY,
  not_after  INTEGER NOT NULL,
  issuer     TEXT NOT NULL DEFAULT '',
  name_ok    INTEGER NOT NULL DEFAULT 1,
  checked_at INTEGER NOT NULL
);
CREATE TABLE domain_expiry (
  domain     TEXT PRIMARY KEY,
  expires_at INTEGER NOT NULL,
  checked_at INTEGER NOT NULL
);
CREATE TABLE bak_sources (
  id         TEXT PRIMARY KEY,
  data       TEXT NOT NULL,
  created_at INTEGER NOT NULL
);
CREATE TABLE bak_history (
  source_id TEXT NOT NULL,
  ts        INTEGER NOT NULL,
  key       TEXT NOT NULL DEFAULT '',
  size      INTEGER NOT NULL DEFAULT 0,
  status    TEXT NOT NULL,
  PRIMARY KEY (source_id, ts)
) WITHOUT ROWID;
