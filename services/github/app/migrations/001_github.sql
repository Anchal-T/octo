-- The saved copy of schema.sql. Same columns and keys; the checks stay in SQLite,
-- which every row passes through first.
CREATE TABLE github.writer (
    only_row BOOLEAN PRIMARY KEY DEFAULT TRUE CHECK (only_row),
    epoch BIGINT NOT NULL
);
INSERT INTO github.writer (epoch) VALUES (0);

CREATE TABLE github.meta (
    repo_id BIGINT NOT NULL DEFAULT 0,
    key TEXT NOT NULL,
    value TEXT NOT NULL,
    PRIMARY KEY (repo_id, key)
);

CREATE TABLE github.issue (
    repo_id BIGINT NOT NULL DEFAULT 0,
    issue_key TEXT NOT NULL,
    number BIGINT NOT NULL,
    state TEXT NOT NULL,
    reason TEXT,
    deferred_reason TEXT,
    fingerprint TEXT NOT NULL,
    github_updated_at TEXT NOT NULL,
    created_at TEXT NOT NULL,
    start_attempts BIGINT NOT NULL DEFAULT 0,
    admitted_at TEXT,
    submitted_at TEXT,
    finished_at TEXT,
    result_status TEXT,
    attempt BIGINT NOT NULL DEFAULT 1,
    label_seen_at TEXT,
    PRIMARY KEY (repo_id, issue_key)
);

CREATE TABLE github.admission (
    repo_id BIGINT NOT NULL DEFAULT 0,
    issue_key TEXT NOT NULL,
    attempt BIGINT NOT NULL,
    admitted_at TEXT NOT NULL,
    PRIMARY KEY (repo_id, issue_key, attempt)
);

CREATE TABLE github.comment (
    repo_id BIGINT NOT NULL DEFAULT 0,
    issue_key TEXT NOT NULL,
    attempt BIGINT NOT NULL DEFAULT 1,
    kind TEXT NOT NULL,
    fingerprint TEXT NOT NULL,
    github_comment_id BIGINT NOT NULL,
    posted_at TEXT NOT NULL,
    PRIMARY KEY (repo_id, issue_key, attempt, kind, fingerprint)
);

CREATE TABLE github.pull_request (
    repo_id BIGINT NOT NULL DEFAULT 0,
    pr_number BIGINT NOT NULL,
    issue_key TEXT NOT NULL,
    attempt BIGINT NOT NULL,
    branch TEXT NOT NULL,
    base_branch TEXT NOT NULL,
    head_sha TEXT NOT NULL,
    html_url TEXT NOT NULL,
    author_login TEXT NOT NULL,
    state TEXT NOT NULL,
    review_requested_sha TEXT,
    decision TEXT NOT NULL DEFAULT 'pending',
    decided_by TEXT,
    decision_reason TEXT,
    decided_review_id BIGINT,
    decided_head_sha TEXT,
    decided_at TEXT,
    delivered_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (repo_id, pr_number)
);

CREATE TABLE github.write_log (
    repo_id BIGINT NOT NULL DEFAULT 0,
    idempotency_key TEXT NOT NULL,
    endpoint TEXT NOT NULL,
    request_sha256 TEXT NOT NULL,
    response_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (repo_id, idempotency_key)
);

CREATE TABLE github.side_effect_receipt (
    seq BIGINT PRIMARY KEY,
    repo_id BIGINT NOT NULL DEFAULT 0,
    idempotency_key TEXT NOT NULL,
    action TEXT NOT NULL,
    target TEXT NOT NULL,
    request_sha256 TEXT NOT NULL,
    outcome TEXT NOT NULL,
    response_json TEXT NOT NULL,
    decided_at TEXT NOT NULL
);

CREATE TABLE github.user_repo_connections (
    clerk_user_id TEXT PRIMARY KEY,
    installation_id BIGINT NOT NULL,
    repo_id BIGINT NOT NULL,
    repo_full_name TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE github.app_checks (
    run_id TEXT PRIMARY KEY,
    repo_id BIGINT NOT NULL,
    day TEXT NOT NULL,
    number BIGINT NOT NULL
);
