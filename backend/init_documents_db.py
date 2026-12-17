from database import get_connection


def create_documents_table():
    with get_connection() as connection:

        connection.execute("""
            CREATE TABLE IF NOT EXISTS documents (
                document_id UUID PRIMARY KEY,

                original_filename TEXT NOT NULL,

                file_type TEXT NOT NULL
                    CHECK (
                        file_type IN (
                            'pdf',
                            'docx',
                            'pptx',
                            'xlsx'
                        )
                    ),

                sha256 CHAR(64) NOT NULL,

                size_bytes BIGINT NOT NULL
                    CHECK (size_bytes > 0),

                page_count INTEGER NOT NULL DEFAULT 0
                    CHECK (page_count >= 0),

                unit_count INTEGER NOT NULL DEFAULT 0
                    CHECK (unit_count >= 0),

                parser_version TEXT,

                processing_status TEXT NOT NULL DEFAULT 'uploaded'
                    CHECK (
                        processing_status IN (
                            'uploaded',
                            'processing',
                            'completed',
                            'failed'
                        )
                    ),

                document_metadata JSONB NOT NULL DEFAULT '{}'::jsonb,

                storage JSONB NOT NULL DEFAULT '{}'::jsonb,

                content_units JSONB NOT NULL DEFAULT '[]'::jsonb,

                warnings JSONB NOT NULL DEFAULT '[]'::jsonb,

                error_message TEXT,

                created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),

                updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            );
        """)

        connection.execute("""
            CREATE INDEX IF NOT EXISTS idx_documents_created_at
            ON documents(created_at DESC);
        """)

        connection.execute("""
            CREATE INDEX IF NOT EXISTS idx_documents_sha256
            ON documents(sha256);
        """)

        connection.execute("""
            CREATE INDEX IF NOT EXISTS idx_documents_status
            ON documents(processing_status);
        """)

    print("SOLOMON documents table created successfully!")


if __name__ == "__main__":
    create_documents_table()
