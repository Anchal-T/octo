CREATE TABLE github.app_check_run (
    run_id TEXT PRIMARY KEY,
    stage TEXT NOT NULL,
    github_run TEXT,
    result_json TEXT,
    updated_at TEXT NOT NULL
);
