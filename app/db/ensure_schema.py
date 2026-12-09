"""Apply SQL that create_all cannot apply to an existing database."""

from __future__ import annotations

import logging
from pathlib import Path

from sqlalchemy import inspect, text
from sqlalchemy.engine import Engine

logger = logging.getLogger(__name__)

_MIGRATIONS = Path(__file__).resolve().parents[2] / "migrations"
FINDER_PROFILE_MIGRATION = "005_drop_finder_profile.sql"
IMPORTANCE_SCORE_MIGRATION = "006_job_importance_score.sql"
JOB_EVENTS_MIGRATION = "007_job_events.sql"
IMAP_FETCH_FAILURES_MIGRATION = "008_imap_fetch_failures.sql"
REVIEW_CANDIDATES_MIGRATION = "009_review_candidates.sql"

_SQLITE_JOB_EVENTS = """
CREATE TABLE job_events (
    id INTEGER PRIMARY KEY,
    application_id INTEGER NOT NULL REFERENCES applications(id) ON DELETE CASCADE,
    event_type VARCHAR(32) NOT NULL CHECK (
        event_type IN (
            'interview',
            'assessment',
            'application_due',
            'task_due',
            'other'
        )
    ),
    start_or_due TIMESTAMP NOT NULL,
    end_at TIMESTAMP,
    duration_minutes INTEGER CHECK (duration_minutes IS NULL OR duration_minutes > 0),
    notes TEXT,
    link_url VARCHAR(2000),
    created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    source VARCHAR(16) NOT NULL CHECK (source IN ('manual', 'mcp')),
    CONSTRAINT uq_job_event_job_type_start UNIQUE (application_id, event_type, start_or_due)
)
"""


def _statements(script: str) -> list[str]:
    lines = [line for line in script.splitlines() if not line.strip().startswith("--")]
    return [part.strip() for part in "\n".join(lines).split(";") if part.strip()]


def apply_drop_finder_profile(engine: Engine) -> None:
    """Run migrations/005_drop_finder_profile.sql.

    create_all does not add columns to a table that already exists. Production
    still has the phase-34 job_suggestions table, so the finder list filter on
    dismissed raises ``column job_suggestions.dismissed does not exist`` and
    GET /api/v1/finder/suggestions returns 500.

    Postgres runs the migration file. SQLite tests use the same change without
    ``ADD COLUMN IF NOT EXISTS``, which SQLite rejects.
    """
    script = (_MIGRATIONS / FINDER_PROFILE_MIGRATION).read_text()
    if engine.dialect.name == "postgresql":
        statements = _statements(script)
    else:
        statements = _sqlite_statements(engine, script)
    if not statements:
        return
    with engine.begin() as connection:
        for statement in statements:
            connection.execute(text(statement))
    logger.info("Applied %s", FINDER_PROFILE_MIGRATION)


def _sqlite_statements(engine: Engine, script: str) -> list[str]:
    inspector = inspect(engine)
    tables = set(inspector.get_table_names())
    statements: list[str] = []
    if "qualification_profiles" in tables:
        statements.append("DROP TABLE qualification_profiles")
    if "job_suggestions" not in tables:
        return statements
    columns = {column["name"] for column in inspector.get_columns("job_suggestions")}
    if "dismissed" in columns:
        return statements
    alter = next(
        (statement for statement in _statements(script) if statement.upper().startswith("ALTER")),
        None,
    )
    if alter is None:
        return statements
    # SQLite parses `IF NOT EXISTS` on CREATE TABLE, not on ADD COLUMN.
    statements.append(alter.replace("IF NOT EXISTS ", "", 1))
    return statements


def apply_job_importance_score(engine: Engine) -> None:
    """Run migrations/006_job_importance_score.sql.

    create_all does not add columns to a table that already exists. An existing
    job_suggestions table has no importance_score until this migration runs.
    Null means the suggestion has not been scored. 0 is a real low score.

    Postgres runs the migration file. SQLite tests use the same change without
    ``ADD COLUMN IF NOT EXISTS``, which SQLite rejects.
    """
    script = (_MIGRATIONS / IMPORTANCE_SCORE_MIGRATION).read_text()
    if engine.dialect.name == "postgresql":
        statements = _statements(script)
    else:
        statements = _sqlite_importance_statements(engine, script)
    if not statements:
        return
    with engine.begin() as connection:
        for statement in statements:
            connection.execute(text(statement))
    logger.info("Applied %s", IMPORTANCE_SCORE_MIGRATION)


def _sqlite_importance_statements(engine: Engine, script: str) -> list[str]:
    inspector = inspect(engine)
    if "job_suggestions" not in set(inspector.get_table_names()):
        return []
    columns = {column["name"] for column in inspector.get_columns("job_suggestions")}
    if "importance_score" in columns:
        return []
    alter = next(
        (statement for statement in _statements(script) if statement.upper().startswith("ALTER")),
        None,
    )
    if alter is None:
        return []
    # SQLite parses `IF NOT EXISTS` on CREATE TABLE, not on ADD COLUMN.
    return [alter.replace("IF NOT EXISTS ", "", 1)]


def apply_job_events(engine: Engine) -> None:
    """Run migrations/007_job_events.sql.

    create_all does not ALTER an existing database. A database that already
    has ``applications`` does not gain ``job_events``, or the ON DELETE
    CASCADE, until this migration runs. Events have no meaning without the
    job, so deleting an application removes its events.

    Postgres runs the migration file. SQLite tests use the same table without
    ``SERIAL`` or ``TIMESTAMPTZ``, which SQLite rejects.
    """
    script = (_MIGRATIONS / JOB_EVENTS_MIGRATION).read_text()
    if engine.dialect.name == "postgresql":
        statements = _statements(script)
    else:
        statements = _sqlite_job_event_statements(engine)
    if not statements:
        return
    with engine.begin() as connection:
        for statement in statements:
            connection.execute(text(statement))
    logger.info("Applied %s", JOB_EVENTS_MIGRATION)


def apply_imap_fetch_failures(engine: Engine) -> None:
    """Run migrations/008_imap_fetch_failures.sql.

    create_all does not ALTER an existing database. A database created
    before this table existed does not gain ``imap_fetch_failures`` until
    this migration runs. Each row is one inbox UID that timed out, with
    the attempt count and the time of the last attempt.
    """
    inspector = inspect(engine)
    if "imap_fetch_failures" in set(inspector.get_table_names()):
        return
    script = (_MIGRATIONS / IMAP_FETCH_FAILURES_MIGRATION).read_text()
    statements = _statements(script)
    if not statements:
        return
    with engine.begin() as connection:
        for statement in statements:
            connection.execute(text(statement))
    logger.info("Applied %s", IMAP_FETCH_FAILURES_MIGRATION)


def apply_review_candidates(engine: Engine) -> None:
    """Run migrations/009_review_candidates.sql.

    create_all does not add columns to a table that already exists. An
    ambiguous email stores the application and suggestion ids a person can
    choose. Null when the email is not waiting on a choice.

    Postgres runs the migration file. SQLite tests use the same change without
    ``ADD COLUMN IF NOT EXISTS``, which SQLite rejects. A database that does
    not have ``email_analyses`` yet is left alone.
    """
    script = (_MIGRATIONS / REVIEW_CANDIDATES_MIGRATION).read_text()
    if engine.dialect.name == "postgresql":
        statements = _statements(script)
    else:
        statements = _sqlite_review_candidate_statements(engine)
    if not statements:
        return
    with engine.begin() as connection:
        for statement in statements:
            connection.execute(text(statement))
    logger.info("Applied %s", REVIEW_CANDIDATES_MIGRATION)


def _sqlite_review_candidate_statements(engine: Engine) -> list[str]:
    inspector = inspect(engine)
    if "email_analyses" not in set(inspector.get_table_names()):
        return []
    columns = {column["name"] for column in inspector.get_columns("email_analyses")}
    if "review_candidates" in columns:
        return []
    return ["ALTER TABLE email_analyses ADD COLUMN review_candidates TEXT"]


def _sqlite_job_event_statements(engine: Engine) -> list[str]:
    inspector = inspect(engine)
    tables = set(inspector.get_table_names())
    statements: list[str] = []
    if "job_events" not in tables:
        statements.append(_SQLITE_JOB_EVENTS.strip())
    statements.append(
        "CREATE INDEX IF NOT EXISTS ix_job_events_application_id ON job_events (application_id)"
    )
    statements.append(
        "CREATE INDEX IF NOT EXISTS ix_job_events_start_or_due ON job_events (start_or_due)"
    )
    return statements
