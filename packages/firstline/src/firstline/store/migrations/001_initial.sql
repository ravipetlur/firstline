CREATE TABLE jobs (
    id INTEGER PRIMARY KEY,
    source TEXT NOT NULL,
    key TEXT NOT NULL,
    revision TEXT NOT NULL,
    state TEXT NOT NULL DEFAULT 'queued'
        CHECK (state IN ('queued', 'leased', 'done', 'dead')),
    attempts INTEGER NOT NULL DEFAULT 0,
    fence INTEGER NOT NULL DEFAULT 0,
    lease_owner TEXT,
    lease_expires_at TEXT,
    last_error TEXT,
    created_at TEXT NOT NULL,
    UNIQUE (source, key, revision)
);
CREATE INDEX jobs_state_idx ON jobs (state, id);

CREATE TABLE runs (
    run_id TEXT PRIMARY KEY,
    job_id INTEGER REFERENCES jobs (id),
    lane TEXT,
    status TEXT,
    output_json TEXT,
    started_at TEXT,
    finished_at TEXT
);

CREATE TABLE ledger (
    id INTEGER PRIMARY KEY,
    run_id TEXT,
    model TEXT,
    prompt_tag TEXT,
    prompt_sha TEXT,
    essential INTEGER,
    status TEXT CHECK (status IN ('reserved', 'settled', 'released')),
    est_usd TEXT,
    actual_usd TEXT,
    input_tokens INTEGER,
    output_tokens INTEGER,
    cache_read_tokens INTEGER,
    cache_write_tokens INTEGER,
    fallback TEXT,
    created_at TEXT,
    settled_at TEXT
);

CREATE TABLE outbox (
    id INTEGER PRIMARY KEY,
    run_id TEXT,
    kind TEXT,
    source TEXT,
    key TEXT,
    mode TEXT,
    outcome TEXT,
    payload_json TEXT,
    external_id TEXT,
    created_at TEXT,
    updated_at TEXT
);

CREATE TABLE settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE audit (
    id INTEGER PRIMARY KEY,
    at TEXT NOT NULL,
    actor TEXT NOT NULL,
    event TEXT NOT NULL,
    detail_json TEXT NOT NULL
);
