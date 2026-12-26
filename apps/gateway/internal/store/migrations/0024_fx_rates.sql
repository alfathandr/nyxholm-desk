-- Cached FX rates (USD base) used to show IDR equivalents next to trading account balances.
CREATE TABLE IF NOT EXISTS fx_rates (
  base       TEXT NOT NULL,
  quote      TEXT NOT NULL,
  rate       DOUBLE PRECISION NOT NULL,
  source     TEXT NOT NULL,
  updated_at BIGINT NOT NULL,
  PRIMARY KEY (base, quote)
);
