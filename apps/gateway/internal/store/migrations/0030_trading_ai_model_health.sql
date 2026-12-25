-- Router health detail: what kind of error the last failure was (quota, config, network, ...) and
-- when the model last succeeded or failed, so the UI badge shows OK / FAILED / LIMIT / PAUSED
-- instead of only "registered".
ALTER TABLE trading_ai_model_status ADD COLUMN last_error_kind TEXT    NOT NULL DEFAULT '';
ALTER TABLE trading_ai_model_status ADD COLUMN last_ok_at      INTEGER NOT NULL DEFAULT 0;
ALTER TABLE trading_ai_model_status ADD COLUMN last_fail_at    INTEGER NOT NULL DEFAULT 0;
