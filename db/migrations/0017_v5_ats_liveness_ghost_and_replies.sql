-- v5: Native multi-ATS liveness lifecycle (last_seen_at / closed_at),
-- structural ghost-job & posting-reality metadata, and idempotent post-apply recruiter reply ledger.

ALTER TABLE jobs
    ADD COLUMN IF NOT EXISTS last_seen_at TIMESTAMPTZ DEFAULT NOW(),
    ADD COLUMN IF NOT EXISTS closed_at TIMESTAMPTZ,
    ADD COLUMN IF NOT EXISTS closed_reason VARCHAR(64),
    ADD COLUMN IF NOT EXISTS ghost_signal VARCHAR(32),
    ADD COLUMN IF NOT EXISTS source_metadata JSONB;

CREATE INDEX IF NOT EXISTS idx_jobs_open_source_company
    ON jobs (source_ats, LOWER(company))
    WHERE closed_at IS NULL;

CREATE TABLE IF NOT EXISTS recruiter_reply_emails (
    message_id TEXT PRIMARY KEY,
    job_id INTEGER REFERENCES jobs(id) ON DELETE SET NULL,
    company TEXT,
    sender TEXT,
    subject TEXT,
    classification VARCHAR(32) NOT NULL,
    received_at TIMESTAMPTZ,
    processed_at TIMESTAMPTZ DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_recruiter_reply_emails_job_id
    ON recruiter_reply_emails (job_id);
