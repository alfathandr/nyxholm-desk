-- Trading AI Engine configuration (singleton row id = 1): which stored Hermes profile, provider and model answer.
CREATE TABLE IF NOT EXISTS trading_ai_config (
    id                INTEGER PRIMARY KEY CHECK (id = 1),
    mode              TEXT NOT NULL DEFAULT 'hermes',
    hermes_profile_id TEXT NOT NULL DEFAULT '',
    hermes_model      TEXT NOT NULL DEFAULT '',
    hermes_provider   TEXT NOT NULL DEFAULT '',
    updated_at        INTEGER NOT NULL DEFAULT 0
);
