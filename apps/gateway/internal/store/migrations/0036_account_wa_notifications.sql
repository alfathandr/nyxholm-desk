CREATE TABLE exness_notification_settings (
  account_id TEXT PRIMARY KEY REFERENCES exness_accounts(id) ON DELETE CASCADE,
  user_id    TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  enabled    BIGINT NOT NULL DEFAULT 0,
  numbers    TEXT NOT NULL DEFAULT '[]',
  categories TEXT NOT NULL DEFAULT '[]',
  updated_at BIGINT NOT NULL
);
CREATE INDEX exness_notification_settings_user_idx ON exness_notification_settings(user_id);

INSERT INTO exness_notification_settings (account_id, user_id, enabled, numbers, categories, updated_at)
SELECT a.id, a.user_id, ns.enabled,
       CASE WHEN ns.number <> '' THEN json_build_array(ns.number)::text ELSE '[]' END,
       ns.categories, ns.updated_at
FROM exness_accounts a
JOIN notification_settings ns ON ns.user_id = a.user_id
ON CONFLICT (account_id) DO NOTHING;
