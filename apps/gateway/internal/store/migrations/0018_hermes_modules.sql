-- Per-profile Nyxholm module access scopes (JSON array of grouped scope IDs).
ALTER TABLE hermes_profiles ADD COLUMN modules_json TEXT NOT NULL DEFAULT '[]';
