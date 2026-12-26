-- What octo did in an app during the latest check of each repo, with pictures. Written
-- once, when the check ends, and read only when its owner looks at it on a new machine.
CREATE TABLE github.app_check_event (
    run_id TEXT NOT NULL,
    repo_id BIGINT NOT NULL,
    seq BIGINT NOT NULL,
    event_json TEXT NOT NULL,
    jpeg BYTEA,
    PRIMARY KEY (run_id, seq)
);
CREATE INDEX app_check_event_repo ON github.app_check_event (repo_id);
