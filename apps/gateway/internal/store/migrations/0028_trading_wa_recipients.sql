-- Per-recipient WhatsApp notification routing (label, enabled, Exness account scope, report categories).
-- Global enabled + wa_session stay in trading_wa_notifications.
CREATE TABLE IF NOT EXISTS trading_wa_recipients (
    id            TEXT PRIMARY KEY,
    label         TEXT NOT NULL DEFAULT '',
    number        TEXT NOT NULL,
    enabled       INTEGER NOT NULL DEFAULT 1,
    account_scope TEXT NOT NULL DEFAULT 'all' CHECK (account_scope IN ('all','selected')),
    account_ids   TEXT NOT NULL DEFAULT '[]',
    categories    TEXT NOT NULL DEFAULT '[]',
    created_at    INTEGER NOT NULL DEFAULT 0,
    updated_at    INTEGER NOT NULL DEFAULT 0
);
CREATE UNIQUE INDEX IF NOT EXISTS trading_wa_recipients_number ON trading_wa_recipients(number);

-- Move the legacy recipients array into rows (max 25). Categories follow the legacy flags.
INSERT OR IGNORE INTO trading_wa_recipients (id, label, number, enabled, account_scope, account_ids, categories, created_at, updated_at)
SELECT lower(hex(randomblob(16))),
       'Penerima ' || (CAST(j.key AS INTEGER) + 1),
       CAST(j.value AS TEXT),
       1, 'all', '[]',
       '[' || substr(
           CASE WHEN n.notify_open != 0 OR n.notify_close != 0 THEN ',"execution"' ELSE '' END ||
           CASE WHEN n.notify_sltp != 0 THEN ',"ratchet"' ELSE '' END ||
           ',"audit_cooldown","system_health","daily_report"', 2) || ']',
       CAST(strftime('%s','now') AS INTEGER),
       CAST(strftime('%s','now') AS INTEGER)
FROM trading_wa_notifications n, json_each(n.recipients) j
WHERE n.id = 1 AND j.type = 'text' AND CAST(j.key AS INTEGER) < 25;
