-- GitHub (GH-01…GH-06): fine-grained tokens sealed with the KEK, one HMAC secret for /hooks/github, repos watched for failing workflows.
CREATE TABLE gh_tokens (
  id         TEXT PRIMARY KEY,
  label      TEXT NOT NULL,
  login      TEXT NOT NULL,
  enc_token  BLOB NOT NULL,
  created_at INTEGER NOT NULL
);
CREATE TABLE gh_secret (
  id         TEXT PRIMARY KEY CHECK (id = 'main'),
  enc_secret BLOB NOT NULL
);
CREATE TABLE gh_watch (
  token_id TEXT NOT NULL,
  repo     TEXT NOT NULL, -- owner/name
  PRIMARY KEY (token_id, repo)
);
CREATE TABLE gh_alerts (
  k  TEXT PRIMARY KEY, -- dedupe key: repo#run id
  at INTEGER NOT NULL
);
