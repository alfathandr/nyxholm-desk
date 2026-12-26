-- Everybody has one WhatsApp number of their own. The events of an engine go to its owner and to nobody else.
CREATE TABLE notification_settings (
  user_id    TEXT PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
  enabled    BIGINT NOT NULL DEFAULT 0,
  number     TEXT NOT NULL DEFAULT '',
  categories TEXT NOT NULL DEFAULT '[]',
  updated_at BIGINT NOT NULL
);
DROP TABLE trading_wa_recipients;
DROP TABLE trading_wa_notifications;

-- The OpenWA session that sends, chosen by the admin. Empty until then.
ALTER TABLE wa_connection ADD COLUMN session TEXT NOT NULL DEFAULT '';
