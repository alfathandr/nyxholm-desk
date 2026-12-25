-- Planner reminders (PLAN-07): which reminders were already pushed, so each fires once.
CREATE TABLE planner_notified (
  k  TEXT PRIMARY KEY, -- event id + start + minutes
  at INTEGER NOT NULL
);
