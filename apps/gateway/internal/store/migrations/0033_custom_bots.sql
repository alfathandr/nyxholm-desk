-- "custom": the user may import bots of their own (JSON). The bots themselves live with the user's engine.
ALTER TABLE bot_access DROP CONSTRAINT bot_access_bot_id_check;
ALTER TABLE bot_access ADD CONSTRAINT bot_access_bot_id_check CHECK (bot_id IN ('mm_hunter', 'trend_runner', 'custom'));
