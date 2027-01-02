-- One row per finished backup, written by deploy/scripts/cadangkan.sh. The health page of the admin shows the latest.
CREATE TABLE backups (
  finished_at BIGINT PRIMARY KEY,
  bytes       BIGINT NOT NULL
);
