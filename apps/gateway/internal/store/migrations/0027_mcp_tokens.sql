-- Trading MCP access tokens. Only the SHA-256 of the full token is stored; the plaintext is shown once at creation.
CREATE TABLE IF NOT EXISTS mcp_tokens (
    id                  TEXT PRIMARY KEY,
    name                TEXT    NOT NULL,
    prefix              TEXT    NOT NULL,
    token_hash          TEXT    NOT NULL UNIQUE,
    scope               TEXT    NOT NULL CHECK (scope IN ('read_only','read_backtest_proposals')),
    created_at          INTEGER NOT NULL,
    last_used_at        INTEGER NOT NULL DEFAULT 0,
    last_used_ip_masked TEXT    NOT NULL DEFAULT '',
    revoked_at          INTEGER NOT NULL DEFAULT 0,
    call_count          INTEGER NOT NULL DEFAULT 0
);

-- Recent MCP calls (the application keeps the last 500 rows).
CREATE TABLE IF NOT EXISTS mcp_call_log (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    token_id   TEXT    NOT NULL,
    ts         INTEGER NOT NULL,
    method     TEXT    NOT NULL DEFAULT '',
    tool       TEXT    NOT NULL DEFAULT '',
    status     INTEGER NOT NULL DEFAULT 0,
    latency_ms INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_mcp_call_log_ts ON mcp_call_log (ts DESC);
