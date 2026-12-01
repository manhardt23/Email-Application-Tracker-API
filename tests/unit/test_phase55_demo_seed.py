"""Phase 55 — sample seed, rejected demo writes, and the daily reload."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.api.v1.router import api_router
from app.auth.demo_session import create_demo_token
from app.db.demo_schema import DemoSchemaError, bind_demo_schema, ensure_demo_schema
from app.db.models import Application, Base, Company, Email, JobSuggestion, WorkerRun
from app.demo.seed import (
    APPLICATIONS,
    EMAILS,
    SUGGESTIONS,
    demo_reset_loop,
    reset_demo_data,
)
from app.services.worker_runtime import clear_max_emails_override, get_max_emails_override

PRIVATE_COMPANY = "Private Sentinel Co"
PRIVATE_EMAIL = "private.sentinel@private.test"
PRIVATE_JOB = "Private Sentinel Jobs"
SEEDED = datetime(2026, 1, 15, 12, 0, tzinfo=UTC)


def _engine():
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(bind=engine)
    ensure_demo_schema(engine)
    return engine


def _insert_private(engine) -> None:
    session = sessionmaker(bind=engine)()
    company = Company(name=PRIVATE_COMPANY)
    session.add(company)
    session.flush()
    session.add(Application(company_id=company.id, position="Private Role", stage="applied"))
    session.add(
        Email(
            message_id="private-seed",
            uid="private-seed",
            sender=PRIVATE_EMAIL,
            subject="Private sentinel subject",
            received_date=SEEDED,
        )
    )
    session.add(
        JobSuggestion(
            title="Private Role",
            company_name=PRIVATE_JOB,
            apply_url="https://private.example/jobs",
            requirements_summary="private",
        )
    )
    session.add(WorkerRun(status="completed"))
    session.commit()
    session.close()


def _public_names(engine) -> set[str]:
    session = sessionmaker(bind=engine)()
    names = {row.name for row in session.query(Company).all()}
    session.close()
    return names


@pytest.fixture()
def seeded(monkeypatch):
    clear_max_emails_override()
    engine = _engine()
    _insert_private(engine)
    assert reset_demo_data(engine, now=SEEDED, force=True) is True
    factory = sessionmaker(bind=engine)
    monkeypatch.setattr("app.auth.dependencies.SessionLocal", factory)
    app = FastAPI()
    app.include_router(api_router, prefix="/api/v1")
    with TestClient(app) as client:
        yield client, engine
    clear_max_emails_override()
    Base.metadata.drop_all(bind=engine)


def _headers() -> dict[str, str]:
    return {"Authorization": f"Bearer {create_demo_token()}"}


def test_seed_catalog_is_invented_sample_data():
    senders = [row["sender"] for row in EMAILS]
    urls = [row["apply_url"] for row in SUGGESTIONS]
    companies = [row["company"] for row in APPLICATIONS]
    assert companies == ["Northwind Traders", "Contoso Ltd", "Fabrikam Inc"]
    assert all(sender.endswith(".example") for sender in senders)
    assert all(url.startswith("https://") and ".example/" in url for url in urls)
    blob = " ".join(
        str(value)
        for row in (*APPLICATIONS, *EMAILS, *SUGGESTIONS)
        for value in row.values()
        if isinstance(value, str)
    ).lower()
    for banned in ("jacob", "gmail", "linkedin", "manhardt", ".com", "@google"):
        assert banned not in blob


def test_demo_reads_the_sample_seed_and_not_real_rows(seeded):
    client, engine = seeded
    headers = _headers()
    applications = client.get("/api/v1/applications", headers=headers)
    emails = client.get("/api/v1/emails", headers=headers)
    suggestions = client.get("/api/v1/finder/suggestions", headers=headers)
    assert applications.status_code == emails.status_code == suggestions.status_code == 200

    body = applications.text + emails.text + suggestions.text
    for name in ("Northwind Traders", "Contoso Ltd", "Fabrikam Inc"):
        assert name in body
    assert "Sample: Northwind Traders interview time" in body
    assert "recruiting@northwind.example" in body
    assert "Adventure Works" in body
    assert "Litware" in body
    assert "Wide World Importers" in body
    for private in (PRIVATE_COMPANY, PRIVATE_EMAIL, PRIVATE_JOB):
        assert private not in body
    assert _public_names(engine) == {PRIVATE_COMPANY}


def test_demo_writes_are_rejected(seeded):
    client, engine = seeded
    headers = _headers()
    application_id = client.get("/api/v1/applications", headers=headers).json()["items"][0]["id"]
    email_id = client.get("/api/v1/emails", headers=headers).json()["items"][0]["id"]
    suggestion_id = client.get("/api/v1/finder/suggestions", headers=headers).json()[0]["id"]
    before_notes = client.get(f"/api/v1/applications/{application_id}", headers=headers).json()[
        "notes"
    ]

    calls = [
        client.put(
            f"/api/v1/applications/{application_id}",
            headers=headers,
            json={"notes": "changed by the demo"},
        ),
        client.delete(f"/api/v1/applications/{application_id}", headers=headers),
        client.post(
            f"/api/v1/emails/{email_id}/promote",
            headers=headers,
            json={"company_name": "Contoso Ltd", "position": "New Role"},
        ),
        client.post(
            f"/api/v1/emails/{email_id}/link",
            headers=headers,
            json={"application_id": application_id},
        ),
        client.post(f"/api/v1/emails/{email_id}/unlink", headers=headers),
        client.post(f"/api/v1/finder/suggestions/{suggestion_id}/dismiss", headers=headers),
        client.post(f"/api/v1/finder/suggestions/{suggestion_id}/apply", headers=headers),
        client.post("/api/v1/finder/search", headers=headers, json={"query": "analyst"}),
        client.post("/api/v1/jobs/email-check", headers=headers),
        client.post(
            "/api/v1/jobs/email-backfill",
            headers=headers,
            json={"from_date": "2026-01-01T00:00:00Z"},
        ),
        client.post("/api/v1/jobs/email-limit", headers=headers, json={"max_emails_per_run": 5}),
    ]
    assert [response.status_code for response in calls] == [403] * len(calls)
    assert all(response.json()["detail"] == "Demo is read-only" for response in calls)

    after = client.get(f"/api/v1/applications/{application_id}", headers=headers)
    assert after.status_code == 200
    assert after.json()["notes"] == before_notes
    suggestions = client.get("/api/v1/finder/suggestions", headers=headers).json()
    assert any(row["id"] == suggestion_id for row in suggestions)
    assert get_max_emails_override() is None
    assert _public_names(engine) == {PRIVATE_COMPANY}

    public = sessionmaker(bind=engine)()
    assert public.query(WorkerRun).count() == 1
    public.close()


def test_daily_reset_reloads_demo_and_leaves_real_rows(seeded):
    _client, engine = seeded
    session = sessionmaker(bind=engine)()
    bind_demo_schema(session)
    row = session.query(Application).filter(Application.position == "Operations Analyst").one()
    row.notes = "MUTATED BY A VISITOR"
    session.commit()
    session.close()

    assert reset_demo_data(engine, now=SEEDED + timedelta(hours=23)) is False
    session = sessionmaker(bind=engine)()
    bind_demo_schema(session)
    kept = session.query(Application).filter(Application.position == "Operations Analyst").one()
    assert kept.notes == "MUTATED BY A VISITOR"
    session.close()

    assert reset_demo_data(engine, now=SEEDED + timedelta(hours=25)) is True
    session = sessionmaker(bind=engine)()
    bind_demo_schema(session)
    restored = session.query(Application).filter(Application.position == "Operations Analyst").one()
    assert restored.notes == "Sample pipeline row for the public demo."
    assert session.query(Email).count() == len(EMAILS)
    assert session.query(JobSuggestion).count() == len(SUGGESTIONS)
    session.close()
    assert _public_names(engine) == {PRIVATE_COMPANY}


def test_reset_does_not_truncate_when_the_schema_switch_fails(monkeypatch):
    engine = _engine()
    _insert_private(engine)

    def _boom(_session):
        raise DemoSchemaError("schema switch did not happen")

    monkeypatch.setattr("app.demo.seed.bind_demo_schema", _boom)
    with pytest.raises(DemoSchemaError):
        reset_demo_data(engine, now=SEEDED, force=True)
    assert _public_names(engine) == {PRIVATE_COMPANY}
    public = sessionmaker(bind=engine)()
    assert public.query(Email).count() == 1
    assert public.query(JobSuggestion).count() == 1
    public.close()


def test_reset_loop_runs_until_stopped(monkeypatch):
    engine = _engine()
    calls: list[object] = []
    stop = asyncio.Event()

    def _fake(bound):
        calls.append(bound)
        stop.set()
        return False

    monkeypatch.setattr("app.demo.seed.reset_demo_data", _fake)
    asyncio.run(demo_reset_loop(engine, stop, interval=30))
    assert calls == [engine]
