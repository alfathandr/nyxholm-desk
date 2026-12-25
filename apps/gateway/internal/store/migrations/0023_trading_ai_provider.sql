-- Persist the Hermes provider alongside the chosen model so the selected provider is not silently replaced by the profile default.
ALTER TABLE trading_ai_config ADD COLUMN hermes_provider TEXT NOT NULL DEFAULT '';
