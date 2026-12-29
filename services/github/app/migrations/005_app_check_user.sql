-- Who asked for a check, so that a person's checks can be counted over a month.
ALTER TABLE github.app_checks ADD COLUMN clerk_user_id TEXT;
