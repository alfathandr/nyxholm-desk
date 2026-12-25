-- Trading AI Engine configuration (singleton row id = 1).
-- Allows choosing between a stored Hermes profile or a subscription AI CLI over SSH.
CREATE TABLE IF NOT EXISTS trading_ai_config (
    id                INTEGER PRIMARY KEY CHECK (id = 1),
    mode              TEXT NOT NULL DEFAULT 'hermes',
    hermes_profile_id TEXT NOT NULL DEFAULT '',
    hermes_model      TEXT NOT NULL DEFAULT '',
    cli_host_id       TEXT NOT NULL DEFAULT '',
    cli_tool          TEXT NOT NULL DEFAULT 'claude',
    cli_binary        TEXT NOT NULL DEFAULT '',
    cli_model         TEXT NOT NULL DEFAULT '',
    cli_extra_args    TEXT NOT NULL DEFAULT '',
    cli_workdir       TEXT NOT NULL DEFAULT '',
    updated_at        INTEGER NOT NULL DEFAULT 0
);
