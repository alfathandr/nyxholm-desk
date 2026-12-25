-- Trading WhatsApp notification configuration (singleton row id = 1).
-- Reuses the connected OpenWA instance/sessions to send position open/close alerts.
CREATE TABLE IF NOT EXISTS trading_wa_notifications (
    id           INTEGER PRIMARY KEY CHECK (id = 1),
    enabled      INTEGER NOT NULL DEFAULT 0,
    wa_session   TEXT NOT NULL DEFAULT '',
    recipients   TEXT NOT NULL DEFAULT '[]',
    notify_open  INTEGER NOT NULL DEFAULT 1,
    notify_close INTEGER NOT NULL DEFAULT 1,
    updated_at   INTEGER NOT NULL DEFAULT 0
);
