CREATE TABLE reviews (
    id INTEGER PRIMARY KEY,
    outbox_id INTEGER NOT NULL REFERENCES outbox (id),
    kind TEXT NOT NULL,
    label TEXT NOT NULL CHECK (label IN ('useful', 'wrong')),
    reason TEXT,
    reviewer TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE INDEX reviews_outbox_idx ON reviews (outbox_id, id);
CREATE INDEX reviews_reviewer_idx ON reviews (reviewer, created_at);

CREATE TABLE case_snapshots (
    source TEXT NOT NULL,
    key TEXT NOT NULL,
    revision TEXT NOT NULL,
    title TEXT NOT NULL,
    excerpt TEXT NOT NULL,
    withheld TEXT,
    created_at TEXT NOT NULL,
    PRIMARY KEY (source, key, revision)
);
