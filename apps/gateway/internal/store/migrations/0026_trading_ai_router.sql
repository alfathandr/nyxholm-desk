-- Multi-role Trading AI model router (singleton JSON config). When no row exists the legacy
-- single trading_ai_config is used for every task role.
CREATE TABLE IF NOT EXISTS trading_ai_router (
    id          BIGINT PRIMARY KEY CHECK (id = 1),
    config_json TEXT    NOT NULL,
    revision    BIGINT NOT NULL DEFAULT 0,
    updated_at  BIGINT NOT NULL DEFAULT 0
);

-- Per-model health / quota state used by the router to skip paused or unavailable models.
CREATE TABLE IF NOT EXISTS trading_ai_model_status (
    model              TEXT PRIMARY KEY,
    status             TEXT    NOT NULL DEFAULT 'READY' CHECK (status IN ('READY','QUOTA_PAUSED','UNAVAILABLE')),
    paused_until       BIGINT NOT NULL DEFAULT 0,
    last_error         TEXT    NOT NULL DEFAULT '',
    last_latency_ms    BIGINT NOT NULL DEFAULT 0,
    calls_total        BIGINT NOT NULL DEFAULT 0,
    failures_total     BIGINT NOT NULL DEFAULT 0,
    last_used_at       BIGINT NOT NULL DEFAULT 0,
    role_counters_json TEXT    NOT NULL DEFAULT '{}',
    -- What kind of error the last failure was (quota, config, network, ...) and when the model last succeeded or failed.
    last_error_kind    TEXT    NOT NULL DEFAULT '',
    last_ok_at         BIGINT NOT NULL DEFAULT 0,
    last_fail_at       BIGINT NOT NULL DEFAULT 0,
    updated_at         BIGINT NOT NULL DEFAULT 0
);
