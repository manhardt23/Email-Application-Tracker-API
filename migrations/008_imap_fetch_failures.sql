-- UIDs whose IMAP fetch timed out on an incremental check.
-- attempt_count is how many checks have timed out. last_attempt_at is when
-- the latest one did. The cursor stays in front of a UID until a later check
-- times out on it again. After that the worker retries the UID outside the
-- per-run window until the message is saved or attempt_count reaches 5.
-- create_all does not ALTER an existing database, so startup runs this file
-- and creates the table when it is missing.
CREATE TABLE IF NOT EXISTS imap_fetch_failures (
    uid INTEGER PRIMARY KEY,
    attempt_count INTEGER NOT NULL,
    last_attempt_at TIMESTAMPTZ NOT NULL,
    CONSTRAINT ck_imap_fetch_failures_attempt_count CHECK (attempt_count >= 1)
);
