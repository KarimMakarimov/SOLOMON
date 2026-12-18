-- Roadmap 6.5: cache of extracted web pages and search results (never raw pages).
-- Rows expire; expired rows are ignored and pruned by the cache itself.
CREATE TABLE web_cache (
    key        TEXT PRIMARY KEY,
    value      JSONB NOT NULL,
    stored_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    expires_at TIMESTAMPTZ NOT NULL
);
CREATE INDEX web_cache_expires_at ON web_cache (expires_at);
