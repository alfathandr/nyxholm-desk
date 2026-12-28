-- name: GetKV :one
SELECT value FROM kv WHERE key = $1;

-- name: SetKV :exec
INSERT INTO kv (key, value, updated_at) VALUES ($1, $2, $3)
ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at;

-- name: CreateUser :execrows
INSERT INTO users (id, email, name, role, password_hash, created_at, phone) VALUES ($1, $2, $3, $4, $5, $6, $7) ON CONFLICT (email) DO NOTHING;

-- name: GetUser :one
SELECT * FROM users WHERE id = $1;

-- name: GetUserByEmail :one
SELECT * FROM users WHERE email = $1;

-- name: ListUsers :many
SELECT sqlc.embed(users), CAST(COALESCE((SELECT MAX(s.last_seen_at) FROM sessions s WHERE s.user_id = users.id), 0) AS BIGINT) AS last_seen_at
FROM users ORDER BY users.role, users.created_at, users.id;

-- name: UpdateUser :exec
UPDATE users SET name = $1, disabled_at = $2 WHERE id = $3;

-- name: RetireEngine :exec
INSERT INTO removed_engines (user_id, port, schema_name)
SELECT e.user_id, e.port, 'engine_' || replace(e.user_id, '-', '') FROM engines e WHERE e.user_id = $1
UNION ALL
SELECT ae.account_id, ae.port, ae.schema_name FROM account_engines ae WHERE ae.user_id = $1
ON CONFLICT (user_id) DO NOTHING;

-- name: DeleteDeskEventsOf :exec
DELETE FROM desk_events WHERE user_id = $1;

-- name: DeleteUser :exec
DELETE FROM users WHERE id = $1;

-- name: SetUserPassword :exec
UPDATE users SET password_hash = $1 WHERE id = $2;

-- name: CountUsers :one
SELECT COUNT(*) FROM users;

-- name: SetUserPhone :exec
UPDATE users SET phone = $1 WHERE id = $2;

-- name: PutPasswordCode :exec
INSERT INTO password_codes (user_id, code_hash, expires_at) VALUES ($1, $2, $3)
ON CONFLICT (user_id) DO UPDATE SET code_hash = excluded.code_hash, expires_at = excluded.expires_at, attempts = 0;

-- name: GetPasswordCode :one
SELECT * FROM password_codes WHERE user_id = $1;

-- name: CountPasswordCodeAttempt :exec
UPDATE password_codes SET attempts = attempts + 1 WHERE user_id = $1;

-- name: DeletePasswordCode :exec
DELETE FROM password_codes WHERE user_id = $1;

-- name: ListBotAccess :many
SELECT * FROM bot_access ORDER BY user_id, bot_id;

-- name: ListUserBots :many
SELECT bot_id FROM bot_access WHERE user_id = $1 ORDER BY bot_id;

-- name: ClearUserBots :exec
DELETE FROM bot_access WHERE user_id = $1;

-- name: AddUserBot :exec
INSERT INTO bot_access (user_id, bot_id) VALUES ($1, $2) ON CONFLICT DO NOTHING;

-- name: CreateSession :exec
INSERT INTO sessions (id, user_id, family_id, refresh_hash, device_label, ip, country, created_at, last_seen_at, expires_at)
VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10);

-- name: GetLiveSession :one
-- A session counts only while it is not revoked or expired and its user is active.
SELECT sqlc.embed(sessions), sqlc.embed(users) FROM sessions JOIN users ON users.id = sessions.user_id
WHERE sessions.id = sqlc.arg(id) AND sessions.revoked_at IS NULL AND sessions.expires_at > sqlc.arg(now) AND users.disabled_at IS NULL;

-- name: GetSessionByRefreshHash :one
SELECT * FROM sessions WHERE refresh_hash = $1;

-- name: ListActiveSessions :many
SELECT * FROM sessions WHERE user_id = $1 AND revoked_at IS NULL AND expires_at > $2 ORDER BY last_seen_at DESC;

-- name: RotateSessionRefresh :execrows
-- Zero rows: another request rotated this token first or the session was revoked.
UPDATE sessions SET refresh_hash = sqlc.arg(refresh_hash), last_seen_at = sqlc.arg(last_seen_at), expires_at = sqlc.arg(expires_at), ip = sqlc.arg(ip)
WHERE id = sqlc.arg(id) AND refresh_hash = sqlc.arg(old_hash) AND revoked_at IS NULL;

-- name: TouchSession :exec
UPDATE sessions SET last_seen_at = $1 WHERE id = $2;

-- name: RevokeSession :execrows
UPDATE sessions SET revoked_at = $1 WHERE id = $2 AND user_id = $3 AND revoked_at IS NULL;

-- name: RevokeFamily :exec
UPDATE sessions SET revoked_at = $1 WHERE family_id = $2 AND revoked_at IS NULL;

-- name: RevokeUserSessions :exec
-- keep_id is the session to leave alone, or ''.
UPDATE sessions SET revoked_at = sqlc.arg(revoked_at) WHERE user_id = sqlc.arg(user_id) AND id <> sqlc.arg(keep_id) AND revoked_at IS NULL;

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

-- name: PruneLoginAttempts :exec
DELETE FROM login_attempts WHERE updated_at < $1;

-- name: InsertAudit :exec
INSERT INTO audit (id, at, action, outcome, actor, ip, detail) VALUES ($1, $2, $3, $4, $5, $6, $7);

-- name: ListAudit :many
SELECT * FROM audit
WHERE (CAST(sqlc.arg(cursor_at) AS BIGINT) = 0 OR at < sqlc.arg(cursor_at) OR (at = sqlc.arg(cursor_at) AND id < sqlc.arg(cursor_id)))
  AND (CAST(sqlc.arg(action) AS TEXT) = '' OR action = CAST(sqlc.arg(action) AS TEXT))
ORDER BY at DESC, id DESC
LIMIT CAST(sqlc.arg(page_limit) AS BIGINT);
