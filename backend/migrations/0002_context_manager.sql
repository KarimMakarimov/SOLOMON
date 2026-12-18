-- Context Manager (roadmap 5.1): tasks, the execution ledger, checkpoints and
-- logical model contexts. PostgreSQL is the authoritative task state (owner
-- decision D3); the conversation (messages) stays the display history.
-- In 5.1 one user request is one task; 5.2/5.5 extend these tables.

CREATE TABLE tasks (
    id UUID PRIMARY KEY,
    conversation_id BIGINT REFERENCES conversations(id) ON DELETE SET NULL,
    goal TEXT NOT NULL,
    status TEXT NOT NULL
        CHECK (status IN ('running', 'compacting', 'restoring', 'waiting_for_approval',
                          'interrupted', 'completed', 'failed', 'cancelled')),
    active_checkpoint_id UUID,
    rounds_used INTEGER NOT NULL DEFAULT 0 CHECK (rounds_used >= 0),
    tool_calls_used INTEGER NOT NULL DEFAULT 0 CHECK (tool_calls_used >= 0),
    prompt_tokens_total BIGINT NOT NULL DEFAULT 0 CHECK (prompt_tokens_total >= 0),
    completion_tokens_total BIGINT NOT NULL DEFAULT 0 CHECK (completion_tokens_total >= 0),
    error_code TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX idx_tasks_conversation ON tasks(conversation_id, created_at);
CREATE INDEX idx_tasks_status ON tasks(status);

-- One row per tool call, written before the handler runs (idempotency).
CREATE TABLE tool_executions (
    id UUID PRIMARY KEY,
    task_id UUID NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
    call_id TEXT NOT NULL,
    round INTEGER NOT NULL CHECK (round >= 1),
    tool TEXT NOT NULL,
    arguments_sha256 CHAR(64) NOT NULL,
    arguments_preview TEXT NOT NULL,
    idempotent BOOLEAN NOT NULL,
    status TEXT NOT NULL
        CHECK (status IN ('started', 'completed', 'failed', 'unknown')),
    ok BOOLEAN,
    result JSONB,
    result_sha256 CHAR(64),
    result_truncated BOOLEAN NOT NULL DEFAULT FALSE,
    approval_id UUID,
    deduplicated_from UUID REFERENCES tool_executions(id) ON DELETE SET NULL,
    started_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    finished_at TIMESTAMPTZ
);

CREATE INDEX idx_tool_executions_task ON tool_executions(task_id, started_at);
CREATE INDEX idx_tool_executions_key ON tool_executions(task_id, tool, arguments_sha256);
CREATE INDEX idx_tool_executions_open ON tool_executions(status) WHERE status = 'started';

CREATE TABLE context_checkpoints (
    id UUID PRIMARY KEY,
    task_id UUID NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
    conversation_id BIGINT REFERENCES conversations(id) ON DELETE SET NULL,
    sequence INTEGER NOT NULL CHECK (sequence >= 1),
    version INTEGER NOT NULL,
    reason TEXT NOT NULL CHECK (reason IN ('threshold', 'handoff', 'recovery', 'shutdown')),
    source TEXT NOT NULL CHECK (source IN ('deterministic', 'deterministic+model_summary')),
    body JSONB NOT NULL,
    body_sha256 CHAR(64) NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('validated', 'active', 'superseded', 'invalid')),
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (task_id, sequence)
);

CREATE INDEX idx_context_checkpoints_conversation ON context_checkpoints(conversation_id, created_at);

ALTER TABLE tasks
    ADD CONSTRAINT tasks_active_checkpoint_fk
    FOREIGN KEY (active_checkpoint_id) REFERENCES context_checkpoints(id) ON DELETE SET NULL;

-- A logical model context: built from a checkpoint, retired at the next handoff.
-- Independent of the llama-server process (a handoff never restarts it).
CREATE TABLE context_sessions (
    id UUID PRIMARY KEY,
    task_id UUID NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
    checkpoint_id UUID REFERENCES context_checkpoints(id) ON DELETE SET NULL,
    status TEXT NOT NULL CHECK (status IN ('building', 'active', 'retired', 'failed')),
    prompt_tokens INTEGER,
    started_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    ended_at TIMESTAMPTZ
);

CREATE INDEX idx_context_sessions_task ON context_sessions(task_id, started_at);
