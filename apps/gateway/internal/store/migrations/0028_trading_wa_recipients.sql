-- Per-recipient WhatsApp notification routing (label, enabled, Exness account scope, report categories).
-- Global enabled + wa_session stay in trading_wa_notifications.
CREATE TABLE IF NOT EXISTS trading_wa_recipients (
    id            TEXT PRIMARY KEY,
    label         TEXT NOT NULL DEFAULT '',
    number        TEXT NOT NULL,
    enabled       BIGINT NOT NULL DEFAULT 1,
    account_scope TEXT NOT NULL DEFAULT 'all' CHECK (account_scope IN ('all','selected')),
    account_ids   TEXT NOT NULL DEFAULT '[]',
    categories    TEXT NOT NULL DEFAULT '[]',
    created_at    BIGINT NOT NULL DEFAULT 0,
    updated_at    BIGINT NOT NULL DEFAULT 0,
    seq           BIGINT GENERATED ALWAYS AS IDENTITY  -- list order within one second
);
CREATE UNIQUE INDEX IF NOT EXISTS trading_wa_recipients_number ON trading_wa_recipients(number);
