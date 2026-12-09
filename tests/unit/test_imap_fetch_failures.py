"""Startup migration for timed-out IMAP UIDs."""

from pathlib import Path

from fastapi.testclient import TestClient
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.pool import StaticPool

from app.db.ensure_schema import IMAP_FETCH_FAILURES_MIGRATION, apply_imap_fetch_failures
from app.db.models import Base
from app.main import create_app

ROOT = Path(__file__).resolve().parents[2]


def test_migration_sql_stores_uid_attempts_and_last_attempt():
    script = (ROOT / "migrations" / IMAP_FETCH_FAILURES_MIGRATION).read_text()
    assert "CREATE TABLE IF NOT EXISTS imap_fetch_failures" in script
    assert "attempt_count" in script
    assert "last_attempt_at" in script
    assert "TIMESTAMPTZ" in script

    engine = create_engine("sqlite://", poolclass=StaticPool)
    assert "imap_fetch_failures" not in inspect(engine).get_table_names()
    apply_imap_fetch_failures(engine)
    apply_imap_fetch_failures(engine)
    columns = {column["name"] for column in inspect(engine).get_columns("imap_fetch_failures")}
    assert columns == {"uid", "attempt_count", "last_attempt_at"}
    with engine.begin() as connection:
        connection.execute(
            text(
                "INSERT INTO imap_fetch_failures (uid, attempt_count, last_attempt_at) "
                "VALUES (9, 1, '2026-12-09T16:00:00+00:00')"
            )
        )
        stored = connection.execute(
            text("SELECT attempt_count FROM imap_fetch_failures WHERE uid = 9")
        ).scalar()
    assert stored == 1


def test_startup_applies_the_failure_table_without_create_all(monkeypatch):
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    monkeypatch.setattr("app.main.engine", engine)
    monkeypatch.setattr(Base.metadata, "create_all", lambda bind=None, **kwargs: None)
    calls: list[str] = []
    real = apply_imap_fetch_failures

    def _spy(bound):
        calls.append(bound.dialect.name)
        return real(bound)

    monkeypatch.setattr("app.main.apply_imap_fetch_failures", _spy)
    with TestClient(create_app()):
        pass
    assert calls == ["sqlite"]
    assert "imap_fetch_failures" in inspect(engine).get_table_names()
