CREATE TABLE fix_specs (
    id INTEGER PRIMARY KEY,
    source TEXT NOT NULL,
    key TEXT NOT NULL,
    revision TEXT NOT NULL,
    run_id TEXT NOT NULL,
    repo TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN (
        'pending', 'invalid', 'approved', 'rejected', 'superseded',
        'expired', 'building', 'built', 'failed', 'opened', 'withdrawn'
    )),
    spec_json TEXT NOT NULL,
    reasons_json TEXT NOT NULL DEFAULT '[]',
    decided_by TEXT,
    decided_at TEXT,
    reason TEXT,
    build_run_id TEXT,
    outbox_id INTEGER REFERENCES outbox (id),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX fix_specs_ticket_idx ON fix_specs (source, key, status);
CREATE INDEX fix_specs_outbox_idx ON fix_specs (outbox_id);

CREATE TABLE fix_approvals (
    id INTEGER PRIMARY KEY,
    outbox_id INTEGER NOT NULL UNIQUE REFERENCES outbox (id),
    approver TEXT NOT NULL,
    created_at TEXT NOT NULL
);

-- An approver's withdrawal of a spec that could not go on (from any blocking status but
-- opened): who, when, why (optional), and the status it left.
CREATE TABLE fix_withdrawals (
    spec_id INTEGER PRIMARY KEY REFERENCES fix_specs (id),
    from_status TEXT NOT NULL,
    approver TEXT NOT NULL,
    reason TEXT,
    created_at TEXT NOT NULL
);

-- A job deferred until a time (a refusal that cannot succeed sooner); NULL: claimable now.
ALTER TABLE jobs ADD COLUMN not_before TEXT;
