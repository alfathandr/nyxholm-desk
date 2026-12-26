CREATE TABLE remembered_sessions (
    session_id TEXT PRIMARY KEY REFERENCES sessions(id) ON DELETE CASCADE,
    expires_at BIGINT NOT NULL
);
