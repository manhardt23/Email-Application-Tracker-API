"""Phase 54 — a demo session reads the demo schema and nothing real.

The demo token is not an admin token and it is not the MCP bearer.
"""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.dialects import postgresql
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.api.v1.router import api_router
from app.auth.demo_session import create_demo_token, token_requests_demo
from app.auth.hashing import hash_password
from app.auth.jwt_handler import create_access_token
from app.config import Settings, get_settings
from app.db.demo_schema import (
    DemoSchemaError,
    bind_demo_schema,
    ensure_demo_schema,
    search_path_is_demo_only,
)
from app.db.models import Application, Base, Company, Email, EmailAnalysis, JobSuggestion, User
from app.db.repositories.user_repo import UserRepository
from app.main import create_app
from app.mcp.auth import credential_is_valid

PRIVATE_COMPANY = "Private Sentinel Co"
PRIVATE_EMAIL = "private.sentinel@private.test"
PRIVATE_SUBJECT = "Private sentinel subject"
PRIVATE_JOB = "Private Sentinel Jobs"
DEMO_COMPANY = "Northwind Traders"
DEMO_EMAIL = "recruiting@northwind.example"
DEMO_SUBJECT = "Sample: Northwind Traders interview"
DEMO_JOB = "Fabrikam Inc"
MCP_SECRET = "phase54-mcp-secret"

_SETTINGS_FIELDS = {
    "email_user",
    "email_pass",
    "imap_server",
    "email_limit",
    "imap_timeout_seconds",
    "max_emails_per_run",
    "stale_run_ttl_minutes",
    "database_url",
    "llm_provider",
    "groq_api_key",
    "groq_model",
    "xai_api_key",
    "xai_model",
    "xai_base_url",
    "jwt_secret",
    "jwt_algorithm",
    "jwt_expiry_minutes",
    "mcp_bearer_token",
    "rate_limit_enabled",
    "rate_limit_login",
    "rate_limit_public",
    "rate_limit_global",
    "rate_limit_expensive",
}


def _engine():
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(bind=engine)
    ensure_demo_schema(engine)
    return engine


def _seed(engine) -> None:
    factory = sessionmaker(bind=engine)
    public = factory()
    company = Company(name=PRIVATE_COMPANY)
    public.add(company)
    public.flush()
    application = Application(company_id=company.id, position="Private Role", stage="applied")
    public.add(application)
    public.flush()
    email = Email(
        message_id="private-1",
        uid="private-uid",
        sender=PRIVATE_EMAIL,
        subject=PRIVATE_SUBJECT,
        received_date=datetime.now(UTC),
    )
    public.add(email)
    public.flush()
    public.add(
        EmailAnalysis(
            email_id=email.id,
            application_id=application.id,
            is_application=True,
            detected_company=PRIVATE_COMPANY,
            detected_position="Private Role",
            detected_stage="applied",
        )
    )
    public.add(
        JobSuggestion(
            title="Private Role",
            company_name=PRIVATE_JOB,
            apply_url="https://private.example/jobs",
            requirements_summary="private",
        )
    )
    UserRepository(public).create("admin", hash_password("apass"), "admin")
    public.commit()
    public.close()

    demo = factory()
    bind_demo_schema(demo)
    demo_company = Company(name=DEMO_COMPANY)
    demo.add(demo_company)
    demo.flush()
    demo_application = Application(
        company_id=demo_company.id, position="Operations Analyst", stage="interview"
    )
    demo.add(demo_application)
    demo.flush()
    demo_email = Email(
        message_id="demo-1",
        uid="demo-uid",
        sender=DEMO_EMAIL,
        subject=DEMO_SUBJECT,
        received_date=datetime.now(UTC),
    )
    demo.add(demo_email)
    demo.flush()
    demo.add(
        EmailAnalysis(
            email_id=demo_email.id,
            application_id=demo_application.id,
            is_application=True,
            detected_company=DEMO_COMPANY,
            detected_position="Operations Analyst",
            detected_stage="interview",
        )
    )
    demo.add(
        JobSuggestion(
            title="Data Analyst",
            company_name=DEMO_JOB,
            apply_url="https://jobs.fabrikam.example/roles/data-analyst",
            requirements_summary="Sample requirements",
            importance_score=80,
        )
    )
    demo.commit()
    demo.close()


@pytest.fixture()
def demo_client(monkeypatch):
    engine = _engine()
    _seed(engine)
    factory = sessionmaker(bind=engine)
    monkeypatch.setattr("app.auth.dependencies.SessionLocal", factory)
    app = FastAPI()
    app.include_router(api_router, prefix="/api/v1")
    with TestClient(app) as client:
        yield client, engine
    Base.metadata.drop_all(bind=engine)


def _auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def test_demo_adds_no_secret_setting():
    assert set(Settings.model_fields) == _SETTINGS_FIELDS


def test_search_path_must_be_demo_only():
    assert search_path_is_demo_only("demo")
    assert search_path_is_demo_only('"demo"')
    assert not search_path_is_demo_only("public")
    assert not search_path_is_demo_only("demo, public")
    assert not search_path_is_demo_only('"$user", public')


def test_postgres_statements_are_qualified_with_the_demo_schema():
    compiled = str(
        select(Company.name).compile(
            dialect=postgresql.dialect(),
            schema_translate_map={None: "demo"},
            render_schema_translate=True,
        )
    )
    assert "demo" in compiled
    assert "companies" in compiled
    unqualified = str(select(Company.name).compile(dialect=postgresql.dialect()))
    assert "demo" not in unqualified


def test_demo_token_is_not_an_admin_token():
    token = create_demo_token()
    assert token_requests_demo(token) is True
    assert token_requests_demo(create_access_token("admin", "admin")) is False
    assert token_requests_demo(create_access_token("demo", "admin")) is False


def test_demo_request_reads_demo_rows_and_not_real_rows(demo_client):
    client, _engine = demo_client
    token = create_demo_token()
    headers = _auth(token)
    applications = client.get("/api/v1/applications", headers=headers)
    emails = client.get("/api/v1/emails", headers=headers)
    suggestions = client.get("/api/v1/finder/suggestions", headers=headers)
    me = client.get("/api/v1/auth/me", headers=headers)

    assert applications.status_code == 200
    assert emails.status_code == 200
    assert suggestions.status_code == 200
    assert me.status_code == 200
    assert me.json() == {"username": "demo", "role": "demo"}

    body = applications.text + emails.text + suggestions.text
    assert DEMO_COMPANY in body
    assert DEMO_EMAIL in body
    assert DEMO_SUBJECT in body
    assert DEMO_JOB in body
    for private in (PRIVATE_COMPANY, PRIVATE_EMAIL, PRIVATE_SUBJECT, PRIVATE_JOB):
        assert private not in body


def test_admin_request_still_reads_the_real_schema(demo_client):
    client, _engine = demo_client
    demo_headers = _auth(create_demo_token())
    admin_headers = _auth(create_access_token("admin", "admin"))

    first = client.get("/api/v1/applications", headers=admin_headers)
    demo = client.get("/api/v1/applications", headers=demo_headers)
    second = client.get("/api/v1/applications", headers=admin_headers)

    assert first.status_code == 200
    assert PRIVATE_COMPANY in first.text
    assert DEMO_COMPANY not in first.text
    assert DEMO_COMPANY in demo.text
    assert PRIVATE_COMPANY not in demo.text
    assert PRIVATE_COMPANY in second.text
    assert DEMO_COMPANY not in second.text


def test_demo_session_does_not_satisfy_admin_checks(demo_client):
    client, engine = demo_client
    headers = _auth(create_demo_token())
    denied = client.post("/api/v1/jobs/email-check", headers=headers)
    assert denied.status_code == 403
    assert denied.json()["detail"] == "Admin access required"

    factory = sessionmaker(bind=engine)
    public = factory()
    assert public.query(Company).filter(Company.name == PRIVATE_COMPANY).count() == 1
    assert public.query(User).filter(User.username == "admin").count() == 1
    public.close()


def test_demo_request_errors_when_the_schema_switch_does_not_happen(demo_client, monkeypatch):
    client, engine = demo_client

    def _noop(_session):
        return None

    monkeypatch.setattr("app.auth.dependencies.bind_demo_schema", _noop)
    response = client.get("/api/v1/applications", headers=_auth(create_demo_token()))
    assert response.status_code == 503
    assert response.json()["detail"] == "Demo data is unavailable"
    for private in (PRIVATE_COMPANY, PRIVATE_EMAIL, PRIVATE_SUBJECT, PRIVATE_JOB):
        assert private not in response.text

    factory = sessionmaker(bind=engine)
    public = factory()
    assert public.query(Company).filter(Company.name == PRIVATE_COMPANY).count() == 1
    public.close()


def test_schema_switch_error_does_not_read_real_rows(demo_client, monkeypatch):
    client, _engine = demo_client

    def _boom(_session):
        raise DemoSchemaError("schema switch did not happen")

    monkeypatch.setattr("app.auth.dependencies.bind_demo_schema", _boom)
    response = client.get("/api/v1/emails", headers=_auth(create_demo_token()))
    assert response.status_code == 503
    assert PRIVATE_EMAIL not in response.text
    assert PRIVATE_SUBJECT not in response.text


def test_post_demo_issues_the_session(demo_client):
    client, _engine = demo_client
    issued = client.post("/api/v1/auth/demo")
    assert issued.status_code == 200
    body = issued.json()
    assert body["token_type"] == "bearer"
    assert token_requests_demo(body["access_token"]) is True
    me = client.get("/api/v1/auth/me", headers=_auth(body["access_token"]))
    assert me.json()["role"] == "demo"


def test_demo_session_does_not_satisfy_mcp_auth(monkeypatch):
    monkeypatch.setenv("MCP_BEARER_TOKEN", MCP_SECRET)
    get_settings.cache_clear()
    demo_token = create_demo_token()
    try:
        assert credential_is_valid(None) is False
        assert credential_is_valid(f"Bearer {demo_token}") is False
        assert credential_is_valid(f"Bearer {create_access_token('admin', 'admin')}") is False
        assert credential_is_valid(f"Bearer {MCP_SECRET}") is True

        app = create_app()
        with TestClient(app) as client:
            missing = client.post("/mcp")
            presented = client.post("/mcp", headers=_auth(demo_token))
            valid = client.post("/mcp", headers=_auth(MCP_SECRET))
    finally:
        get_settings.cache_clear()

    for response in (missing, presented):
        assert response.status_code == 401
        assert response.json() == {"detail": "Invalid or missing MCP credential"}
        assert response.headers["www-authenticate"] == "Bearer"
    # A configured bearer gets past the credential check. This body is not an
    # MCP message, so the handler answers with its own error, not 401.
    assert valid.status_code != 401
    assert "Invalid or missing MCP credential" not in valid.text
