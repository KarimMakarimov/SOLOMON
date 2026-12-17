-- Baseline: the live schema as of 2026-12-17 (roadmap 3.8), formerly created
-- by init_db.py, init_documents_db.py and init_approvals_db.py.
-- Names are unqualified: the runner sets search_path to the target schema.
-- A database that already has these tables is adopted, not re-created.

CREATE TABLE conversations (
    id BIGSERIAL PRIMARY KEY,
    title TEXT NOT NULL DEFAULT 'New conversation',
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE messages (
    id BIGSERIAL PRIMARY KEY,
    conversation_id BIGINT NOT NULL
        REFERENCES conversations(id) ON DELETE CASCADE,
    role TEXT NOT NULL
        CHECK (role IN ('system', 'user', 'assistant')),
    content TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX idx_messages_conversation
    ON messages(conversation_id, created_at);

-- Unused so far (TD-11); kept so the baseline equals the live schema.
CREATE TABLE memories (
    id BIGSERIAL PRIMARY KEY,
    category TEXT NOT NULL DEFAULT 'general',
    content TEXT NOT NULL,
    importance SMALLINT NOT NULL DEFAULT 3
        CHECK (importance BETWEEN 1 AND 5),
    source_conversation_id BIGINT
        REFERENCES conversations(id) ON DELETE SET NULL,
    is_active BOOLEAN NOT NULL DEFAULT TRUE,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE documents (
    document_id UUID PRIMARY KEY,
    original_filename TEXT NOT NULL,
    file_type TEXT NOT NULL
        CHECK (file_type IN ('pdf', 'docx', 'pptx', 'xlsx')),
    sha256 CHAR(64) NOT NULL,
    size_bytes BIGINT NOT NULL
        CHECK (size_bytes > 0),
    page_count INTEGER NOT NULL DEFAULT 0
        CHECK (page_count >= 0),
    unit_count INTEGER NOT NULL DEFAULT 0
        CHECK (unit_count >= 0),
    parser_version TEXT,
    processing_status TEXT NOT NULL DEFAULT 'uploaded'
        CHECK (processing_status IN ('uploaded', 'processing', 'completed', 'failed')),
    document_metadata JSONB NOT NULL DEFAULT '{}'::jsonb,
    storage JSONB NOT NULL DEFAULT '{}'::jsonb,
    content_units JSONB NOT NULL DEFAULT '[]'::jsonb,
    warnings JSONB NOT NULL DEFAULT '[]'::jsonb,
    error_message TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX idx_documents_created_at ON documents(created_at DESC);
CREATE INDEX idx_documents_sha256 ON documents(sha256);
CREATE INDEX idx_documents_status ON documents(processing_status);

CREATE TABLE approvals (
    id UUID PRIMARY KEY,
    call_id TEXT NOT NULL,
    tool TEXT NOT NULL,
    risk_level TEXT NOT NULL,
    policy_rule TEXT NOT NULL,
    arguments_preview TEXT NOT NULL,
    arguments_sha256 CHAR(64) NOT NULL,
    conversation_id BIGINT REFERENCES conversations(id) ON DELETE SET NULL,
    status TEXT NOT NULL
        CHECK (status IN ('pending', 'approved', 'denied', 'expired', 'cancelled')),
    created_at TIMESTAMPTZ NOT NULL,
    expires_at TIMESTAMPTZ NOT NULL,
    decided_at TIMESTAMPTZ
);

CREATE INDEX idx_approvals_status ON approvals(status, created_at);
