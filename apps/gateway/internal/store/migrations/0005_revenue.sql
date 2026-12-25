-- Revenue (REV-05): aggregate cache of Midtrans transactions; always re-fetchable from Midtrans.
CREATE TABLE rev_tx (
  order_id     TEXT PRIMARY KEY,
  tx_id        TEXT NOT NULL DEFAULT '',
  amount       INTEGER NOT NULL,      -- IDR, whole rupiah
  status       TEXT NOT NULL,         -- Midtrans transaction_status
  fraud        TEXT NOT NULL DEFAULT '',
  payment_type TEXT NOT NULL DEFAULT '',
  created_at   INTEGER NOT NULL,      -- transaction_time, unix seconds
  settled_at   INTEGER NOT NULL DEFAULT 0,
  updated_at   INTEGER NOT NULL
);
CREATE INDEX rev_tx_created ON rev_tx(created_at);
CREATE INDEX rev_tx_status ON rev_tx(status);

CREATE TABLE rev_kv (
  k TEXT PRIMARY KEY,
  v BLOB NOT NULL
);
