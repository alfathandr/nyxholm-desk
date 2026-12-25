-- Add toggle for SL/TP & Break-Even modification WhatsApp alerts (enabled by default).
ALTER TABLE trading_wa_notifications ADD COLUMN notify_sltp INTEGER NOT NULL DEFAULT 1;
