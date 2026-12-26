-- Exness account registry. API key and secret are sealed with the server KEK (aad "exness:<id>").
CREATE TABLE IF NOT EXISTS exness_accounts (
  id                     TEXT PRIMARY KEY,
  alias                  TEXT NOT NULL,
  platform               TEXT NOT NULL DEFAULT 'exness_api' CHECK (platform IN ('exness_api','mt5','mt4','exness_terminal')),
  account_id             TEXT NOT NULL,
  server_label           TEXT NOT NULL DEFAULT '',
  mode                   TEXT NOT NULL DEFAULT 'real' CHECK (mode IN ('real','demo')),
  account_type           TEXT NOT NULL DEFAULT 'auto' CHECK (account_type IN ('auto','standard_cent','standard','pro','raw_spread','zero')),
  detected_account_type  TEXT NOT NULL DEFAULT '',
  currency               TEXT NOT NULL DEFAULT '',
  leverage               BIGINT NOT NULL DEFAULT 0,
  sealed_api_key         BYTEA NOT NULL,
  sealed_api_secret      BYTEA NOT NULL,
  discovery_base_url     TEXT NOT NULL DEFAULT '',
  enabled                BIGINT NOT NULL DEFAULT 1,
  is_active              BIGINT NOT NULL DEFAULT 0,
  last_test_at           BIGINT NOT NULL DEFAULT 0,
  last_test_status       TEXT NOT NULL DEFAULT '',
  last_test_message      TEXT NOT NULL DEFAULT '',
  spec_synced_at         BIGINT NOT NULL DEFAULT 0,
  created_at             BIGINT NOT NULL,
  updated_at             BIGINT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS exness_accounts_one_active ON exness_accounts(is_active) WHERE is_active = 1;
