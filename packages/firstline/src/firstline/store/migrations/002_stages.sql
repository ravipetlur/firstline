-- Stage-aware jobs: one row per (source, key, revision, stage). SQLite cannot alter a
-- UNIQUE constraint, so rebuild the table. `runs.job_id` survives the
-- drop/rename (foreign keys are off during migrations and re-checked before commit).

CREATE TABLE jobs_new (
    id INTEGER PRIMARY KEY,
    source TEXT NOT NULL,
    key TEXT NOT NULL,
    revision TEXT NOT NULL,
    stage TEXT NOT NULL DEFAULT 'triage',
    state TEXT NOT NULL DEFAULT 'queued'
        CHECK (state IN ('queued', 'leased', 'done', 'dead')),
    attempts INTEGER NOT NULL DEFAULT 0,
    fence INTEGER NOT NULL DEFAULT 0,
    lease_owner TEXT,
    lease_expires_at TEXT,
    last_error TEXT,
    created_at TEXT NOT NULL,
    UNIQUE (source, key, revision, stage)
);
INSERT INTO jobs_new (id, source, key, revision, state, attempts, fence, lease_owner,
                      lease_expires_at, last_error, created_at)
    SELECT id, source, key, revision, state, attempts, fence, lease_owner,
           lease_expires_at, last_error, created_at FROM jobs;
DROP TABLE jobs;
ALTER TABLE jobs_new RENAME TO jobs;
CREATE INDEX jobs_state_idx ON jobs (state, id);

ALTER TABLE outbox ADD COLUMN stage TEXT NOT NULL DEFAULT 'triage';
