-- Trading WhatsApp notification configuration (singleton row id = 1).
-- Reuses the connected OpenWA instance/sessions to send position open/close alerts.
CREATE TABLE IF NOT EXISTS trading_wa_notifications (
    id           BIGINT PRIMARY KEY CHECK (id = 1),
    enabled      BIGINT NOT NULL DEFAULT 0,
    wa_session   TEXT NOT NULL DEFAULT '',
    recipients   TEXT NOT NULL DEFAULT '[]',
    notify_open  BIGINT NOT NULL DEFAULT 1,
    notify_close BIGINT NOT NULL DEFAULT 1,
    updated_at   BIGINT NOT NULL DEFAULT 0
);
