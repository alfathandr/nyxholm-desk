-- SSH connection history (SSH-70). Holds no credentials; labels and addresses are what the user typed.
CREATE TABLE ssh_log (
  id            TEXT PRIMARY KEY,
  host_id       TEXT NOT NULL DEFAULT '',
  label         TEXT NOT NULL DEFAULT '',
  address       TEXT NOT NULL,
  username      TEXT NOT NULL DEFAULT '',
  method        TEXT NOT NULL DEFAULT '',
  source        TEXT NOT NULL DEFAULT '',
  started_at    INTEGER NOT NULL,
  ended_at      INTEGER NOT NULL,
  result        TEXT NOT NULL,
  error         TEXT NOT NULL DEFAULT '',
  recording_key TEXT NOT NULL DEFAULT ''
);
CREATE INDEX ssh_log_started ON ssh_log(started_at DESC, id DESC);
CREATE INDEX ssh_log_host ON ssh_log(host_id, started_at DESC);
