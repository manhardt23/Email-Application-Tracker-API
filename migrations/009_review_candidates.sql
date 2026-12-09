-- Phase 60: an ambiguous email stores the application and suggestion ids
-- a person can choose. Null when the email is not waiting on a choice.
ALTER TABLE email_analyses
    ADD COLUMN IF NOT EXISTS review_candidates TEXT;
