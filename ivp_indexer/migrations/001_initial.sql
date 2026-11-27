-- Additive, repeatable migration. Existing n8n columns are preserved.
CREATE TABLE IF NOT EXISTS ivp_rag_allowlist (
    file_name TEXT PRIMARY KEY, file_type TEXT, source_description TEXT,
    cabinet_path TEXT, download_url TEXT, active BOOLEAN NOT NULL DEFAULT TRUE,
    imported_at TIMESTAMPTZ NOT NULL DEFAULT NOW(), updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE TABLE IF NOT EXISTS ivp_rag_state (
    source_key TEXT PRIMARY KEY, source_type TEXT NOT NULL, file_name TEXT NOT NULL,
    extension TEXT, yandex_path TEXT, remote_modified TIMESTAMPTZ, remote_md5 TEXT,
    remote_size BIGINT, document_title TEXT, document_type TEXT, source_description TEXT,
    cabinet_path TEXT, download_url TEXT, ivp_id TEXT,
    qdrant_collection TEXT NOT NULL DEFAULT 'ivp_documentation', chunks_count INTEGER NOT NULL DEFAULT 0,
    last_sync_status TEXT, last_error TEXT, indexed_at TIMESTAMPTZ,
    last_seen_at TIMESTAMPTZ, last_seen_execution TEXT, is_active BOOLEAN NOT NULL DEFAULT TRUE,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(), sync_updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE TABLE IF NOT EXISTS ivp_indexer_files (
    collection TEXT NOT NULL, source_key TEXT NOT NULL, file_name TEXT NOT NULL,
    sftp_path TEXT NOT NULL, sftp_modified TIMESTAMPTZ, sftp_size BIGINT,
    content_sha256 TEXT, metadata_sha256 TEXT, active_version TEXT,
    pending_version TEXT, pending_stage TEXT, pending_data JSONB,
    status TEXT NOT NULL DEFAULT 'NEW', last_error TEXT, indexed_at TIMESTAMPTZ,
    last_attempt_at TIMESTAMPTZ, retry_count INTEGER NOT NULL DEFAULT 0,
    last_seen_at TIMESTAMPTZ, missing_since TIMESTAMPTZ,
    PRIMARY KEY(collection, source_key)
);
CREATE TABLE IF NOT EXISTS ivp_indexer_jobs (
    id UUID PRIMARY KEY, collection TEXT NOT NULL, trigger TEXT NOT NULL,
    scheduled_at TIMESTAMPTZ, options JSONB NOT NULL DEFAULT '{}',
    status TEXT NOT NULL DEFAULT 'queued'
        CHECK(status IN ('queued','running','completed','completed_with_errors','failed')),
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(), started_at TIMESTAMPTZ,
    finished_at TIMESTAMPTZ, heartbeat_at TIMESTAMPTZ, attempts INTEGER NOT NULL DEFAULT 0,
    report JSONB NOT NULL DEFAULT '{}', error TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS ivp_indexer_one_sync
    ON ivp_indexer_jobs(collection) WHERE status IN ('queued','running');
CREATE TABLE IF NOT EXISTS ivp_indexer_runs (
    id BIGSERIAL PRIMARY KEY, collection TEXT NOT NULL, trigger TEXT NOT NULL,
    requested_at TIMESTAMPTZ NOT NULL DEFAULT NOW(), scheduled_at TIMESTAMPTZ,
    outcome TEXT NOT NULL, job_id UUID REFERENCES ivp_indexer_jobs(id)
);
CREATE TABLE IF NOT EXISTS ivp_indexer_scheduler (
    collection TEXT PRIMARY KEY, cron TEXT NOT NULL, timezone TEXT NOT NULL,
    enabled BOOLEAN NOT NULL, next_run_at TIMESTAMPTZ, previous_run_at TIMESTAMPTZ,
    last_enqueued_at TIMESTAMPTZ, leader_heartbeat_at TIMESTAMPTZ,
    startup_id TEXT, updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE TABLE IF NOT EXISTS ivp_indexer_job_files (
    job_id UUID NOT NULL REFERENCES ivp_indexer_jobs(id), source_key TEXT NOT NULL,
    result JSONB NOT NULL, PRIMARY KEY(job_id,source_key)
);
