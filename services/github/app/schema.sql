-- repo_id is the numeric GitHub id. 0 is the one repository named by GITHUB_REPO,
-- whose issues are polled.
CREATE TABLE IF NOT EXISTS schema_version (
    version INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS meta (
    repo_id INTEGER NOT NULL DEFAULT 0,
    key TEXT NOT NULL,
    value TEXT NOT NULL,
    PRIMARY KEY (repo_id, key)
);

CREATE TABLE IF NOT EXISTS issue (
    repo_id INTEGER NOT NULL DEFAULT 0,
    issue_key TEXT NOT NULL,
    number INTEGER NOT NULL,
    state TEXT NOT NULL CHECK (state IN
        ('ignored','skipped','pending_start','submitted','finished','failed','cancelled')),
    reason TEXT,
    deferred_reason TEXT,
    fingerprint TEXT NOT NULL,
    github_updated_at TEXT NOT NULL,
    created_at TEXT NOT NULL,
    start_attempts INTEGER NOT NULL DEFAULT 0 CHECK (start_attempts >= 0),
    admitted_at TEXT,
    submitted_at TEXT,
    finished_at TEXT,
    result_status TEXT CHECK (result_status IN
        ('committed','quota_exhausted','throttled','approved','rejected','failed')),
    attempt INTEGER NOT NULL DEFAULT 1 CHECK (attempt BETWEEN 1 AND 99),
    label_seen_at TEXT,
    PRIMARY KEY (repo_id, issue_key),
    UNIQUE (repo_id, number)
);
CREATE INDEX IF NOT EXISTS issue_state_created ON issue(repo_id, state, created_at);
CREATE INDEX IF NOT EXISTS issue_admitted_at ON issue(repo_id, admitted_at);

CREATE TABLE IF NOT EXISTS admission (
    repo_id INTEGER NOT NULL DEFAULT 0,
    issue_key TEXT NOT NULL,
    attempt INTEGER NOT NULL,
    admitted_at TEXT NOT NULL,
    PRIMARY KEY (repo_id, issue_key, attempt),
    FOREIGN KEY (repo_id, issue_key) REFERENCES issue(repo_id, issue_key)
);
CREATE INDEX IF NOT EXISTS admission_admitted_at ON admission(repo_id, admitted_at);

CREATE TABLE IF NOT EXISTS comment (
    repo_id INTEGER NOT NULL DEFAULT 0,
    issue_key TEXT NOT NULL,
    attempt INTEGER NOT NULL DEFAULT 1,
    kind TEXT NOT NULL CHECK (kind IN ('ack','queued','skip','failure','result')),
    fingerprint TEXT NOT NULL,
    github_comment_id INTEGER NOT NULL,
    posted_at TEXT NOT NULL,
    PRIMARY KEY (repo_id, issue_key, attempt, kind, fingerprint),
    FOREIGN KEY (repo_id, issue_key) REFERENCES issue(repo_id, issue_key)
);

CREATE TABLE IF NOT EXISTS pull_request (
    repo_id INTEGER NOT NULL DEFAULT 0,
    pr_number INTEGER NOT NULL,
    issue_key TEXT NOT NULL,
    attempt INTEGER NOT NULL CHECK (attempt BETWEEN 1 AND 99),
    branch TEXT NOT NULL,
    base_branch TEXT NOT NULL,
    head_sha TEXT NOT NULL,
    html_url TEXT NOT NULL,
    author_login TEXT NOT NULL,
    state TEXT NOT NULL CHECK (state IN ('open','closed','merged')),
    review_requested_sha TEXT,
    decision TEXT NOT NULL DEFAULT 'pending' CHECK (decision IN ('pending','approved','rejected')),
    decided_by TEXT,
    decision_reason TEXT,
    decided_review_id INTEGER,
    decided_head_sha TEXT,
    decided_at TEXT,
    delivered_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (repo_id, pr_number)
);
CREATE INDEX IF NOT EXISTS pull_request_state ON pull_request(repo_id, state, pr_number);
CREATE INDEX IF NOT EXISTS pull_request_issue_attempt ON pull_request(repo_id, issue_key, attempt);

CREATE TABLE IF NOT EXISTS write_log (
    repo_id INTEGER NOT NULL DEFAULT 0,
    idempotency_key TEXT NOT NULL,
    endpoint TEXT NOT NULL,
    request_sha256 TEXT NOT NULL,
    response_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (repo_id, idempotency_key)
);

CREATE TABLE IF NOT EXISTS lease (
    name TEXT PRIMARY KEY,
    holder TEXT NOT NULL,
    expires_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS side_effect_receipt (
    seq INTEGER PRIMARY KEY,
    repo_id INTEGER NOT NULL DEFAULT 0,
    idempotency_key TEXT NOT NULL,
    action TEXT NOT NULL,
    target TEXT NOT NULL,
    request_sha256 TEXT NOT NULL,
    outcome TEXT NOT NULL,
    response_json TEXT NOT NULL,
    decided_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS side_effect_receipt_key
    ON side_effect_receipt(repo_id, idempotency_key, seq DESC);

CREATE TABLE IF NOT EXISTS user_repo_connections (
    clerk_user_id TEXT PRIMARY KEY,
    installation_id INTEGER NOT NULL,
    repo_id INTEGER NOT NULL,
    repo_full_name TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS app_checks (
    run_id TEXT PRIMARY KEY,
    repo_id INTEGER NOT NULL,
    day TEXT NOT NULL,
    number INTEGER NOT NULL,
    kind TEXT NOT NULL DEFAULT 'explore',
    models_used INTEGER NOT NULL DEFAULT 0,
    -- Who asked for it. Null for a repeat, and for checks from before this was kept.
    clerk_user_id TEXT
);
CREATE INDEX IF NOT EXISTS app_checks_repo ON app_checks(repo_id, day, number);
-- Where a check that runs on GitHub's machines has got to. No row: the workflow
-- service runs that check and knows its state.
CREATE TABLE IF NOT EXISTS app_check_run (
    run_id TEXT PRIMARY KEY,
    stage TEXT NOT NULL,
    github_run TEXT,
    result_json TEXT,
    updated_at TEXT NOT NULL,
    event TEXT NOT NULL DEFAULT 'repository_dispatch',
    commit_sha TEXT,
    pull_request INTEGER,
    goals_json TEXT,
    opened_at TEXT
);
-- What people do in each app, as octo can do it again (the AppJourney JSON). `unsteady`
-- counts repeats in a row that did not end the same way, and `changed_at` is when a repeat
-- last changed more than the commit it worked on.
CREATE TABLE IF NOT EXISTS app_journey (
    repo_id INTEGER NOT NULL,
    journey_id TEXT NOT NULL,
    position INTEGER NOT NULL,
    unsteady INTEGER NOT NULL,
    journey_json TEXT NOT NULL,
    changed_at TEXT,
    PRIMARY KEY (repo_id, journey_id)
);
-- How each went on the last commits of the default branch.
CREATE TABLE IF NOT EXISTS app_journey_result (
    repo_id INTEGER NOT NULL,
    commit_sha TEXT NOT NULL,
    journey_id TEXT NOT NULL,
    outcome_json TEXT NOT NULL,
    tried_at TEXT NOT NULL,
    commit_title TEXT,
    github_run TEXT NOT NULL,
    PRIMARY KEY (repo_id, commit_sha, journey_id)
);
-- What octo did during a repo's latest check, with pictures. Not copied row by row:
-- check_story.py saves it once, when the check ends.
CREATE TABLE IF NOT EXISTS app_check_event (
    run_id TEXT NOT NULL,
    repo_id INTEGER NOT NULL,
    seq INTEGER NOT NULL,
    event_json TEXT NOT NULL,
    jpeg BLOB,
    PRIMARY KEY (run_id, seq)
);
CREATE INDEX IF NOT EXISTS app_check_event_repo ON app_check_event(repo_id);
