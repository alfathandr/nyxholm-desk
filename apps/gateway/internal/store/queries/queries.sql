-- name: GetKV :one
SELECT value FROM kv WHERE key = $1;

-- name: SetKV :exec
INSERT INTO kv (key, value, updated_at) VALUES ($1, $2, $3)
ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at;

-- name: CreatePasskey :exec
INSERT INTO passkeys (id, credential_id, credential, label, prf, created_at) VALUES ($1, $2, $3, $4, $5, $6);

-- name: ListPasskeys :many
SELECT * FROM passkeys ORDER BY created_at;

-- name: GetPasskey :one
SELECT * FROM passkeys WHERE id = $1;

-- name: GetPasskeyByCredentialID :one
SELECT * FROM passkeys WHERE credential_id = $1;

-- name: CountPasskeys :one
SELECT COUNT(*) FROM passkeys;

-- name: UpdatePasskeyCredential :exec
UPDATE passkeys SET credential = $1, last_used_at = $2 WHERE id = $3;

-- name: DeletePasskey :execrows
DELETE FROM passkeys WHERE id = $1;

-- name: CreateSession :exec
INSERT INTO sessions (id, family_id, refresh_hash, device_label, ip, country, passkey_id, created_at, last_seen_at, expires_at)
VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10);

-- name: GetSession :one
SELECT * FROM sessions WHERE id = $1;

-- name: GetSessionByRefreshHash :one
SELECT * FROM sessions WHERE refresh_hash = $1;

-- name: ListActiveSessions :many
SELECT * FROM sessions WHERE revoked_at IS NULL AND expires_at > $1 ORDER BY last_seen_at DESC;

-- name: RotateSessionRefresh :execrows
-- Zero rows: another request rotated this token first.
UPDATE sessions SET refresh_hash = sqlc.arg(refresh_hash), last_seen_at = sqlc.arg(last_seen_at), expires_at = sqlc.arg(expires_at), ip = sqlc.arg(ip)
WHERE id = sqlc.arg(id) AND refresh_hash = sqlc.arg(old_hash);

-- name: TouchSession :exec
UPDATE sessions SET last_seen_at = $1 WHERE id = $2;

-- name: RevokeSession :execrows
UPDATE sessions SET revoked_at = $1 WHERE id = $2 AND revoked_at IS NULL;

-- name: RevokeFamily :exec
UPDATE sessions SET revoked_at = $1 WHERE family_id = $2 AND revoked_at IS NULL;

-- name: RevokeAllSessions :exec
UPDATE sessions SET revoked_at = $1 WHERE revoked_at IS NULL;

-- name: RevokeAllSessionsExcept :exec
UPDATE sessions SET revoked_at = $1 WHERE revoked_at IS NULL AND id <> $2;

-- name: InsertUsedRefresh :exec
INSERT INTO used_refresh (hash, session_id, family_id, used_at) VALUES ($1, $2, $3, $4) ON CONFLICT DO NOTHING;

-- name: GetUsedRefresh :one
SELECT * FROM used_refresh WHERE hash = $1;

-- name: PruneUsedRefresh :exec
DELETE FROM used_refresh WHERE used_at < $1;

-- name: GetLoginAttempt :one
SELECT * FROM login_attempts WHERE key = $1;

-- name: UpsertLoginAttempt :exec
INSERT INTO login_attempts (key, failures, locked_until, updated_at) VALUES ($1, $2, $3, $4)
ON CONFLICT(key) DO UPDATE SET failures = excluded.failures, locked_until = excluded.locked_until, updated_at = excluded.updated_at;

-- name: ClearLoginAttempt :exec
DELETE FROM login_attempts WHERE key = $1;

-- name: InsertAudit :exec
INSERT INTO audit (id, at, action, outcome, actor, ip, detail) VALUES ($1, $2, $3, $4, $5, $6, $7);

-- name: ListAudit :many
SELECT * FROM audit
WHERE (CAST(sqlc.arg(cursor_at) AS BIGINT) = 0 OR at < sqlc.arg(cursor_at) OR (at = sqlc.arg(cursor_at) AND id < sqlc.arg(cursor_id)))
  AND (CAST(sqlc.arg(action) AS TEXT) = '' OR action = CAST(sqlc.arg(action) AS TEXT))
ORDER BY at DESC, id DESC
LIMIT CAST(sqlc.arg(page_limit) AS BIGINT);
