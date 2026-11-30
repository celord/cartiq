ALTER TABLE ingestion_run
    ADD COLUMN error_count integer NOT NULL DEFAULT 0,
    ADD COLUMN errors jsonb NOT NULL DEFAULT '[]';
