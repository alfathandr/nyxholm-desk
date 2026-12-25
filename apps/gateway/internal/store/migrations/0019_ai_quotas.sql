-- AI subscription quota accounts (Claude, Codex, Antigravity, OpenCode Go) and utilization history.
-- Credentials (OAuth tokens or API keys) are envelope-encrypted with the server KEK (AAD: "aiquota:" + id)
-- and never returned to the browser.
CREATE TABLE ai_quota_accounts (
  id                  TEXT PRIMARY KEY,
  provider            TEXT NOT NULL,                   -- claude | codex | antigravity | opencode
  label               TEXT NOT NULL,
  color               TEXT NOT NULL DEFAULT '',
  enc_creds           BLOB NOT NULL,
  auth_mode           TEXT NOT NULL DEFAULT 'oauth',   -- oauth | token | api_key
  has_refresh         INTEGER NOT NULL DEFAULT 0,
  visibility          TEXT NOT NULL DEFAULT 'auto',    -- auto | paused | always
  renews_at           INTEGER NOT NULL DEFAULT 0,      -- optional unix timestamp (0 = unset)
  alert_threshold     INTEGER NOT NULL DEFAULT 85,     -- 0 = disabled, 1..100
  alert_on_reset      INTEGER NOT NULL DEFAULT 0,      -- 0 | 1
  subscription_status TEXT NOT NULL DEFAULT 'unknown', -- subscribed | unsubscribed | auth_error | error | unknown
  plan_name           TEXT NOT NULL DEFAULT '',
  snapshot_json       TEXT NOT NULL DEFAULT '',
  last_checked_at     INTEGER NOT NULL DEFAULT 0,
  last_ok_at          INTEGER NOT NULL DEFAULT 0,
  last_error          TEXT NOT NULL DEFAULT '',
  backoff_until       INTEGER NOT NULL DEFAULT 0,
  consecutive_429     INTEGER NOT NULL DEFAULT 0,
  last_alert_pct      INTEGER NOT NULL DEFAULT 0,
  last_primary_pct    REAL NOT NULL DEFAULT -1,
  last_renew_notified INTEGER NOT NULL DEFAULT 0,
  position            INTEGER NOT NULL DEFAULT 0,
  created_at          INTEGER NOT NULL
);

CREATE TABLE ai_quota_history (
  id          INTEGER PRIMARY KEY AUTOINCREMENT,
  account_id  TEXT NOT NULL REFERENCES ai_quota_accounts(id) ON DELETE CASCADE,
  at          INTEGER NOT NULL,
  primary_pct REAL NOT NULL DEFAULT -1,
  weekly_pct  REAL NOT NULL DEFAULT -1
);

CREATE INDEX ai_quota_history_acct_at ON ai_quota_history(account_id, at);
