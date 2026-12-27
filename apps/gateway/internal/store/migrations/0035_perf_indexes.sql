-- Indexes for high-frequency gateway auth, engine routing, public desk, and maintenance queries.
CREATE INDEX IF NOT EXISTS idx_exness_accounts_user ON exness_accounts (user_id);
CREATE INDEX IF NOT EXISTS idx_users_active_admin ON users (created_at, id) WHERE role = 'admin' AND disabled_at IS NULL;
CREATE INDEX IF NOT EXISTS idx_desk_events_ts ON desk_events (ts);
CREATE INDEX IF NOT EXISTS idx_used_refresh_used_at ON used_refresh (used_at);
CREATE INDEX IF NOT EXISTS idx_login_attempts_updated_at ON login_attempts (updated_at);
