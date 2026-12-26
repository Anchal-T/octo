-- Checks now have a kind, and octo remembers what people do in each app.
ALTER TABLE github.app_checks ADD COLUMN kind TEXT NOT NULL DEFAULT 'explore';
ALTER TABLE github.app_checks ADD COLUMN models_used BIGINT NOT NULL DEFAULT 0;
ALTER TABLE github.app_check_run ADD COLUMN event TEXT NOT NULL DEFAULT 'repository_dispatch';
ALTER TABLE github.app_check_run ADD COLUMN commit_sha TEXT;
ALTER TABLE github.app_check_run ADD COLUMN pull_request BIGINT;
ALTER TABLE github.app_check_run ADD COLUMN goals_json TEXT;
ALTER TABLE github.app_check_run ADD COLUMN opened_at TEXT;
CREATE TABLE github.app_journey (
    repo_id BIGINT NOT NULL,
    journey_id TEXT NOT NULL,
    position BIGINT NOT NULL,
    unsteady BIGINT NOT NULL,
    journey_json TEXT NOT NULL,
    changed_at TEXT,
    PRIMARY KEY (repo_id, journey_id)
);
CREATE TABLE github.app_journey_result (
    repo_id BIGINT NOT NULL,
    commit_sha TEXT NOT NULL,
    journey_id TEXT NOT NULL,
    outcome_json TEXT NOT NULL,
    tried_at TEXT NOT NULL,
    commit_title TEXT,
    github_run TEXT NOT NULL,
    PRIMARY KEY (repo_id, commit_sha, journey_id)
);
