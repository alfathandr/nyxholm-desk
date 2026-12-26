-- Trading desk event log: every engine/router event is written here before any WhatsApp dispatch.
-- Retention: 180 days (daily cleanup job).
CREATE TABLE IF NOT EXISTS desk_events (
    id                 TEXT PRIMARY KEY,
    ts                 TEXT NOT NULL,
    ts_wib             TEXT NOT NULL,
    wib_date           TEXT NOT NULL,
    account_id         TEXT NOT NULL DEFAULT '',
    account_alias      TEXT NOT NULL DEFAULT '',
    account_type       TEXT NOT NULL DEFAULT '',
    instrument         TEXT NOT NULL DEFAULT '',
    category           TEXT NOT NULL,
    event              TEXT NOT NULL,
    severity           TEXT NOT NULL CHECK (severity IN ('CRITICAL','ACTIONABLE','INFO')),
    structured_payload TEXT NOT NULL DEFAULT '{}',
    rendered_message   TEXT NOT NULL DEFAULT '',
    composer           TEXT NOT NULL DEFAULT 'deterministic',
    wa_delivery_status TEXT NOT NULL DEFAULT 'not_applicable'
        CHECK (wa_delivery_status IN ('not_applicable','queued','sent','partial','failed','skipped_info','disabled')),
    wa_delivery_detail TEXT NOT NULL DEFAULT '{}',
    created_at         BIGINT NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS desk_events_account_ts ON desk_events(account_id, ts);
CREATE INDEX IF NOT EXISTS desk_events_category_ts ON desk_events(category, ts);
CREATE INDEX IF NOT EXISTS desk_events_wib_date ON desk_events(wib_date);

CREATE TABLE IF NOT EXISTS desk_event_settings (
    id               BIGINT PRIMARY KEY CHECK (id = 1),
    composer_enabled BIGINT NOT NULL DEFAULT 0,
    send_info_to_wa  BIGINT NOT NULL DEFAULT 0,
    updated_at       BIGINT NOT NULL DEFAULT 0
);
INSERT INTO desk_event_settings (id, composer_enabled, send_info_to_wa, updated_at) VALUES (1, 0, 0, 0) ON CONFLICT DO NOTHING;
