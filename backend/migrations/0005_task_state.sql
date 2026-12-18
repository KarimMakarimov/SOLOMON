-- Roadmap 5.5: the task state machine and its append-only event history.
ALTER TABLE tasks DROP CONSTRAINT tasks_status_check;
ALTER TABLE tasks ADD CONSTRAINT tasks_status_check CHECK (status IN (
    'created', 'planning', 'ready', 'running', 'waiting_for_tool', 'waiting_for_approval', 'compacting',
    'restoring', 'verifying', 'recovering', 'interrupted', 'completed', 'partially_completed', 'failed',
    'cancelled'));

CREATE TABLE task_events (
    id BIGSERIAL PRIMARY KEY,
    task_id UUID NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
    seq INTEGER NOT NULL CHECK (seq > 0),
    kind TEXT NOT NULL CHECK (kind ~ '^[a-z][a-z_]{0,39}$'),
    from_status TEXT,
    to_status TEXT,
    details JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (task_id, seq)
);

CREATE INDEX idx_task_events_task ON task_events(task_id, seq);

-- History is never rewritten; rows go only with their task.
CREATE FUNCTION task_events_append_only() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION 'task_events is append-only';
END;
$$;

CREATE TRIGGER task_events_no_update BEFORE UPDATE ON task_events
    FOR EACH ROW EXECUTE FUNCTION task_events_append_only();
