-- Roadmap 5.6: a task's execution budget, {"limits": {...}, "usage": {...}}, kept across resumed runs.
ALTER TABLE tasks ADD COLUMN budget JSONB;
