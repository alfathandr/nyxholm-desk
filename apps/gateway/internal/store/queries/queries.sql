-- name: GetKV :one
SELECT value FROM kv WHERE key = ?;

-- name: SetKV :exec
INSERT INTO kv (key, value, updated_at) VALUES (?, ?, ?)
ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at;

-- name: CreatePasskey :exec
INSERT INTO passkeys (id, credential_id, credential, label, prf, created_at) VALUES (?, ?, ?, ?, ?, ?);

-- name: ListPasskeys :many
SELECT * FROM passkeys ORDER BY created_at;

-- name: GetPasskey :one
SELECT * FROM passkeys WHERE id = ?;

-- name: GetPasskeyByCredentialID :one
SELECT * FROM passkeys WHERE credential_id = ?;

-- name: CountPasskeys :one
SELECT COUNT(*) FROM passkeys;

-- name: UpdatePasskeyCredential :exec
UPDATE passkeys SET credential = ?, last_used_at = ? WHERE id = ?;

-- name: DeletePasskey :execrows
DELETE FROM passkeys WHERE id = ?;

-- name: CreateSession :exec
INSERT INTO sessions (id, family_id, refresh_hash, device_label, ip, country, passkey_id, created_at, last_seen_at, expires_at)
VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?);

-- name: GetSession :one
SELECT * FROM sessions WHERE id = ?;

-- name: GetSessionByRefreshHash :one
SELECT * FROM sessions WHERE refresh_hash = ?;

-- name: ListActiveSessions :many
SELECT * FROM sessions WHERE revoked_at IS NULL AND expires_at > ? ORDER BY last_seen_at DESC;

-- name: RotateSessionRefresh :exec
UPDATE sessions SET refresh_hash = ?, last_seen_at = ?, expires_at = ?, ip = ? WHERE id = ?;

-- name: TouchSession :exec
UPDATE sessions SET last_seen_at = ? WHERE id = ?;

-- name: RevokeSession :execrows
UPDATE sessions SET revoked_at = ? WHERE id = ? AND revoked_at IS NULL;

-- name: RevokeFamily :exec
UPDATE sessions SET revoked_at = ? WHERE family_id = ? AND revoked_at IS NULL;

-- name: RevokeAllSessions :exec
UPDATE sessions SET revoked_at = ? WHERE revoked_at IS NULL;

-- name: RevokeAllSessionsExcept :exec
UPDATE sessions SET revoked_at = ? WHERE revoked_at IS NULL AND id <> ?;

-- name: InsertUsedRefresh :exec
INSERT OR IGNORE INTO used_refresh (hash, session_id, family_id, used_at) VALUES (?, ?, ?, ?);

-- name: GetUsedRefresh :one
SELECT * FROM used_refresh WHERE hash = ?;

-- name: PruneUsedRefresh :exec
DELETE FROM used_refresh WHERE used_at < ?;

-- name: GetLoginAttempt :one
SELECT * FROM login_attempts WHERE key = ?;

-- name: UpsertLoginAttempt :exec
INSERT INTO login_attempts (key, failures, locked_until, updated_at) VALUES (?, ?, ?, ?)
ON CONFLICT(key) DO UPDATE SET failures = excluded.failures, locked_until = excluded.locked_until, updated_at = excluded.updated_at;

-- name: ClearLoginAttempt :exec
DELETE FROM login_attempts WHERE key = ?;

-- name: CreateIntegration :exec
INSERT INTO integrations (id, provider, label, account, scopes, status, token_blob, escrow_blob, checked_at, created_at)
VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?);

-- name: ListIntegrations :many
SELECT * FROM integrations ORDER BY created_at;

-- name: GetIntegration :one
SELECT * FROM integrations WHERE id = ?;

-- name: UpdateIntegrationToken :exec
UPDATE integrations SET token_blob = ?, escrow_blob = ?, status = ?, checked_at = ? WHERE id = ?;

-- name: UpdateIntegrationStatus :exec
UPDATE integrations SET status = ?, checked_at = ? WHERE id = ?;

-- name: DeleteIntegration :execrows
DELETE FROM integrations WHERE id = ?;

-- name: InsertAudit :exec
INSERT INTO audit (id, at, action, outcome, actor, ip, detail) VALUES (?, ?, ?, ?, ?, ?, ?);

-- name: ListAudit :many
SELECT * FROM audit
WHERE (CAST(sqlc.arg(cursor_at) AS INTEGER) = 0 OR at < sqlc.arg(cursor_at) OR (at = sqlc.arg(cursor_at) AND id < sqlc.arg(cursor_id)))
  AND (CAST(sqlc.arg(action) AS TEXT) = '' OR action = CAST(sqlc.arg(action) AS TEXT))
ORDER BY at DESC, id DESC
LIMIT sqlc.arg(page_limit);

-- name: ListUnflushedAudit :many
SELECT * FROM audit WHERE flushed = 0 ORDER BY at, id LIMIT ?;

-- name: MarkAuditFlushed :exec
UPDATE audit SET flushed = 1 WHERE id = ?;

-- name: CreateJob :exec
INSERT INTO jobs (id, kind, run_at, payload) VALUES (?, ?, ?, ?);

-- name: ListDueJobs :many
SELECT * FROM jobs WHERE state = 'pending' AND run_at <= ? ORDER BY run_at LIMIT ?;

-- name: CompleteJob :exec
UPDATE jobs SET state = 'done' WHERE id = ?;

-- name: InsertSSHLog :exec
INSERT INTO ssh_log (id, host_id, label, address, username, method, source, started_at, ended_at, result, error, recording_key)
VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);

-- name: ListSSHLog :many
SELECT * FROM ssh_log
WHERE (CAST(sqlc.arg(cursor_at) AS INTEGER) = 0 OR started_at < sqlc.arg(cursor_at) OR (started_at = sqlc.arg(cursor_at) AND id < sqlc.arg(cursor_id)))
  AND (CAST(sqlc.arg(host_id) AS TEXT) = '' OR host_id = CAST(sqlc.arg(host_id) AS TEXT))
  AND (CAST(sqlc.arg(result) AS TEXT) = '' OR result = CAST(sqlc.arg(result) AS TEXT))
ORDER BY started_at DESC, id DESC
LIMIT sqlc.arg(page_limit);

-- name: GetSSHLog :one
SELECT * FROM ssh_log WHERE id = ?;

-- name: PruneSSHLog :execrows
DELETE FROM ssh_log WHERE started_at < ?;
