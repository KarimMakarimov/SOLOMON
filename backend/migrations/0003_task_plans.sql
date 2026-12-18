-- Task representation and Planner (roadmap 5.2): one validated plan per task
-- (versioned for later replanning), the planning outcome on the task.
-- Derived task facts (required tools and capabilities, risk, agent, budget)
-- are stored with the plan they were derived from.

CREATE TABLE task_plans (
    id UUID PRIMARY KEY,
    task_id UUID NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
    version INTEGER NOT NULL CHECK (version >= 1),
    mode TEXT NOT NULL CHECK (mode IN ('direct', 'plan', 'clarify')),
    source TEXT NOT NULL CHECK (source IN ('model', 'repaired')),
    status TEXT NOT NULL CHECK (status IN ('active', 'rejected', 'superseded')),
    body JSONB NOT NULL,
    body_sha256 TEXT NOT NULL CHECK (body_sha256 ~ '^[0-9a-f]{64}$'),
    derived JSONB NOT NULL DEFAULT '{}'::jsonb,
    validation_errors JSONB NOT NULL DEFAULT '[]'::jsonb,
    planner_ms INTEGER NOT NULL DEFAULT 0 CHECK (planner_ms >= 0),
    prompt_tokens INTEGER NOT NULL DEFAULT 0 CHECK (prompt_tokens >= 0),
    completion_tokens INTEGER NOT NULL DEFAULT 0 CHECK (completion_tokens >= 0),
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (task_id, version)
);

CREATE INDEX idx_task_plans_task ON task_plans(task_id, version);

ALTER TABLE tasks
    ADD COLUMN plan_mode TEXT CHECK (plan_mode IN ('direct', 'plan', 'clarify', 'unplanned')),
    ADD COLUMN active_plan_id UUID REFERENCES task_plans(id) ON DELETE SET NULL,
    ADD COLUMN planning_outcome TEXT;
