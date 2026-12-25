-- Cloudflare R2 object browser (CF-05): S3 API keys per Cloudflare token entry, sealed with the KEK.
CREATE TABLE cf_r2_keys (
  cf_id         TEXT PRIMARY KEY,
  access_key_id TEXT NOT NULL,
  enc_secret    BLOB NOT NULL,
  created_at    INTEGER NOT NULL
);
