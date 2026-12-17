"""Select the Postgres ``demo`` schema for one session, or fail closed.

Demo requests never read the real schema. The session qualifies every ORM
statement with ``schema_translate_map`` and, on Postgres, sets ``search_path``
to ``demo`` only. If that switch does not stick, the caller raises and the
request does not run a query.
"""

from __future__ import annotations

from sqlalchemy import event, text
from sqlalchemy.engine import Connection, Engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from app.db.database import Base
from app.db.ensure_schema import (
    FINDER_PROFILE_MIGRATION,
    IMAP_FETCH_FAILURES_MIGRATION,
    IMPORTANCE_SCORE_MIGRATION,
    JOB_EVENTS_MIGRATION,
    PENDING_TITLE_MIGRATION,
    REVIEW_CANDIDATES_MIGRATION,
    _statements,
)

DEMO_SCHEMA = "demo"


class DemoSchemaError(RuntimeError):
    """The demo schema switch did not happen."""


def search_path_is_demo_only(shown: str) -> bool:
    """True when ``SHOW search_path`` is exactly the demo schema."""
    parts = [part.strip().strip('"') for part in shown.split(",") if part.strip()]
    return parts == [DEMO_SCHEMA]


def session_uses_demo_schema(session: Session) -> bool:
    """True only when this session's open connection is bound to ``demo``."""
    try:
        connection = session.connection()
    except Exception:
        return False
    mapping = connection.get_execution_options().get("schema_translate_map") or {}
    if mapping.get(None) != DEMO_SCHEMA:
        return False
    if connection.dialect.name == "postgresql":
        shown = connection.execute(text("SHOW search_path")).scalar()
        return search_path_is_demo_only("" if shown is None else str(shown))
    return connection.dialect.name == "sqlite"


def _switch_connection(connection: Connection) -> None:
    if connection.dialect.name == "postgresql":
        connection.execute(text("SET LOCAL search_path TO demo"))
        shown = connection.execute(text("SHOW search_path")).scalar()
        if not search_path_is_demo_only("" if shown is None else str(shown)):
            raise DemoSchemaError(f"search_path is {shown!r}")
    elif connection.dialect.name != "sqlite":
        raise DemoSchemaError(f"unsupported dialect {connection.dialect.name}")

    connection.execution_options(schema_translate_map={None: DEMO_SCHEMA})
    mapping = connection.get_execution_options().get("schema_translate_map") or {}
    if mapping.get(None) != DEMO_SCHEMA:
        raise DemoSchemaError("schema switch did not happen")


def bind_demo_schema(session: Session) -> None:
    """Bind ``session`` to the demo schema for every transaction it opens.

    Raises ``DemoSchemaError`` before any application, email, or suggestion
    query when the switch does not happen.
    """
    if session.info.get("demo_bound"):
        if not session_uses_demo_schema(session):
            raise DemoSchemaError("schema switch did not happen")
        return

    def _on_begin(sess: Session, transaction, connection: Connection) -> None:  # noqa: ARG001
        _switch_connection(connection)

    event.listen(session, "after_begin", _on_begin)
    session.info["demo_bound"] = True
    session.connection()
    if not session_uses_demo_schema(session):
        raise DemoSchemaError("schema switch did not happen")


def _ensure_meta(engine: Engine) -> None:
    with engine.begin() as connection:
        connection.execute(
            text(
                "CREATE TABLE IF NOT EXISTS demo.demo_meta ("
                "id INTEGER PRIMARY KEY, "
                "seeded_at VARCHAR(40) NOT NULL)"
            )
        )


def _apply_demo_migrations(engine: Engine) -> None:
    """Apply column migrations inside ``demo`` only.

    ``create_all`` does not alter a demo schema that already exists. The
    statements are the same files used for the real schema, executed only
    after ``search_path`` is exactly ``demo``.
    """
    from pathlib import Path

    migrations = Path(__file__).resolve().parents[2] / "migrations"
    with engine.begin() as connection:
        connection.execute(text("SET LOCAL search_path TO demo"))
        shown = connection.execute(text("SHOW search_path")).scalar()
        if not search_path_is_demo_only("" if shown is None else str(shown)):
            raise DemoSchemaError(f"search_path is {shown!r}")
        for name in (
            FINDER_PROFILE_MIGRATION,
            IMPORTANCE_SCORE_MIGRATION,
            JOB_EVENTS_MIGRATION,
            IMAP_FETCH_FAILURES_MIGRATION,
            REVIEW_CANDIDATES_MIGRATION,
            PENDING_TITLE_MIGRATION,
        ):
            script = (migrations / name).read_text()
            for statement in _statements(script):
                connection.execute(text(statement))


def _ensure_sqlite(engine: Engine) -> None:
    # ``:memory:`` attach lives on one connection. A pooled file database would
    # give every checkout a different empty demo schema, so skip it. Postgres
    # is the deployment path. Tests use StaticPool.
    if not isinstance(engine.pool, StaticPool):
        return
    with engine.begin() as connection:
        names = {row[1] for row in connection.execute(text("PRAGMA database_list"))}
        if DEMO_SCHEMA not in names:
            connection.execute(text("ATTACH DATABASE ':memory:' AS demo"))
    Base.metadata.create_all(
        bind=engine.execution_options(schema_translate_map={None: DEMO_SCHEMA})
    )
    _ensure_meta(engine)


def _ensure_postgres(engine: Engine) -> None:
    with engine.begin() as connection:
        connection.execute(text("CREATE SCHEMA IF NOT EXISTS demo"))
    Base.metadata.create_all(
        bind=engine.execution_options(schema_translate_map={None: DEMO_SCHEMA})
    )
    _ensure_meta(engine)
    _apply_demo_migrations(engine)


def ensure_demo_schema(engine: Engine) -> None:
    """Create the empty ``demo`` schema when this engine can host it.

    Postgres gets a real schema. SQLite gets one only when every session
    shares a connection. Failure is the caller's problem: demo requests
    still fail closed, and this function does not touch the real tables
    except for ``CREATE SCHEMA`` / ``create_all`` under the demo name.
    """
    if engine.dialect.name == "sqlite":
        _ensure_sqlite(engine)
        return
    if engine.dialect.name == "postgresql":
        _ensure_postgres(engine)
