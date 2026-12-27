-- Engines whose user was deleted. The schema is dropped once the supervisor no longer runs the engine.
CREATE TABLE removed_engines (
  user_id TEXT PRIMARY KEY,
  port    BIGINT NOT NULL UNIQUE
);
