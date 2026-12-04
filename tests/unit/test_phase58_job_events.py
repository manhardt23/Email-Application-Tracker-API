"""Phase 58 — job events, timezone-aware times, cascade, and the MCP tools."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client
from mcp.server.fastmcp.exceptions import ToolError
from sqlalchemy import create_engine, event, inspect, text
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.config import get_settings
from app.db.ensure_schema import JOB_EVENTS_MIGRATION, apply_job_events
from app.db.models import Application, Base, Company, JobEvent
from app.db.repositories.application_repo import ApplicationRepository
from app.main import create_app
from app.mcp import tools as mcp_tools
from app.services.job_events import EventError, add_event, list_events, remove_event, update_event

ROOT = Path(__file__).resolve().parents[2]
SECRET = "phase58-mcp-secret"
DECEMBER = "2026-12-15T14:00:00"
JULY = "2026-07-15T14:00:00"


def _company(db, name: str) -> Company:
    company = Company(name=name, domain=f"{name.split()[0].lower()}.example")
    db.add(company)
    db.commit()
    return company


def _application(db, company: Company, position: str) -> Application:
    row = Application(company_id=company.id, position=position, stage="applied")
    db.add(row)
    db.commit()
    return row


def _enable_fk(dbapi_connection, _record) -> None:
    cursor = dbapi_connection.cursor()
    cursor.execute("PRAGMA foreign_keys=ON")
    cursor.close()


def test_migration_sql_cascades_and_stores_timestamptz():
    script = (ROOT / "migrations" / JOB_EVENTS_MIGRATION).read_text()
    assert "ON DELETE CASCADE" in script
    assert "TIMESTAMPTZ" in script
    assert "interview" in script and "application_due" in script

    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    event.listen(engine, "connect", _enable_fk)
    Company.__table__.create(bind=engine)
    Application.__table__.create(bind=engine)
    assert "job_events" not in inspect(engine).get_table_names()
    apply_job_events(engine)
    apply_job_events(engine)
    created = inspect(engine).get_columns("job_events")
    assert {column["name"] for column in created} >= {
        "id",
        "application_id",
        "event_type",
        "start_or_due",
        "end_at",
        "duration_minutes",
        "notes",
        "link_url",
        "created_at",
        "updated_at",
        "source",
    }
    ddl = engine.connect().execute(
        text("SELECT sql FROM sqlite_master WHERE name = 'job_events'")
    ).scalar()
    assert "ON DELETE CASCADE" in str(ddl)

    with engine.begin() as connection:
        connection.execute(text("INSERT INTO companies (name) VALUES ('Northwind Traders')"))
        connection.execute(
            text(
                "INSERT INTO applications (company_id, position, stage) "
                "VALUES (1, 'Operations Analyst', 'applied')"
            )
        )
        connection.execute(
            text(
                "INSERT INTO job_events "
                "(application_id, event_type, start_or_due, source) "
                "VALUES (1, 'interview', '2026-12-15T19:00:00+00:00', 'manual')"
            )
        )
        connection.execute(text("DELETE FROM applications WHERE id = 1"))
        remaining = connection.execute(text("SELECT COUNT(*) FROM job_events")).scalar()
    assert remaining == 0


def test_startup_runs_the_sql_migration_without_create_all(monkeypatch):
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Company.__table__.create(bind=engine)
    Application.__table__.create(bind=engine)
    monkeypatch.setattr("app.main.engine", engine)
    monkeypatch.setattr(Base.metadata, "create_all", lambda bind=None, **kwargs: None)
    calls: list[str] = []
    real = apply_job_events

    def _spy(bound):
        calls.append(bound.dialect.name)
        return real(bound)

    monkeypatch.setattr("app.main.apply_job_events", _spy)
    with TestClient(create_app()):
        pass
    assert calls == ["sqlite"]
    assert "job_events" in inspect(engine).get_table_names()


def test_repository_delete_removes_events(db):
    company = _company(db, "Contoso Ltd")
    application = _application(db, company, "Software Engineer")
    event, created = add_event(
        db,
        application_id=application.id,
        event_type="task_due",
        start=DECEMBER,
        notes="Sample task",
        source="manual",
    )
    assert created is True
    assert db.query(JobEvent).count() == 1
    ApplicationRepository(db).delete(application)
    db.commit()
    assert db.get(JobEvent, event["id"]) is None


def test_naive_iso_is_new_york_and_offset_is_honored(db):
    company = _company(db, "Northwind Traders")
    application = _application(db, company, "Operations Analyst")
    winter, created = add_event(
        db,
        application_id=application.id,
        event_type="interview",
        start=DECEMBER,
        duration_minutes=45,
        source="manual",
    )
    assert created is True
    assert winter["start_or_due"].startswith("2026-12-15T19:00:00")
    assert winter["duration_minutes"] == 45
    assert winter["source"] == "manual"

    same_instant, created_again = add_event(
        db,
        application_id=application.id,
        event_type="interview",
        start="2026-12-15T19:00:00Z",
        source="mcp",
    )
    assert created_again is False
    assert same_instant["id"] == winter["id"]
    assert same_instant["source"] == "manual"

    offset_match, created_offset = add_event(
        db,
        application_id=application.id,
        event_type="interview",
        start="2026-12-15T14:00:00-05:00",
        source="mcp",
    )
    assert created_offset is False
    assert offset_match["id"] == winter["id"]

    summer, _created = add_event(
        db,
        application_id=application.id,
        event_type="assessment",
        start=JULY,
        source="manual",
    )
    assert summer["start_or_due"].startswith("2026-07-15T18:00:00")

    utc_afternoon, _created = add_event(
        db,
        application_id=application.id,
        event_type="assessment",
        start="2026-07-15T14:00:00+00:00",
        source="manual",
    )
    assert utc_afternoon["start_or_due"].startswith("2026-07-15T14:00:00")
    assert utc_afternoon["id"] != summer["id"]


def test_bad_job_ref_bad_time_and_ambiguous_company_do_not_guess(db):
    fabrikam = _company(db, "Fabrikam Inc")
    fabrikam_job = _application(db, fabrikam, "Product Manager")
    folded = _company(db, "fabrikam inc")
    _application(db, folded, "Product Manager")
    northwind = _company(db, "Northwind Traders")
    northwind_job = _application(db, northwind, "Operations Analyst")

    with pytest.raises(EventError, match="Application not found"):
        add_event(db, application_id=999999, event_type="interview", start=DECEMBER)
    with pytest.raises(EventError, match="No application matches"):
        add_event(
            db,
            company="Missing Co",
            title="Nobody",
            event_type="interview",
            start=DECEMBER,
        )
    with pytest.raises(EventError, match="More than one application matches"):
        add_event(
            db,
            company="Fabrikam Inc",
            title="Product Manager",
            event_type="interview",
            start=DECEMBER,
            application_id=northwind_job.id,
        )
    with pytest.raises(EventError, match="does not match"):
        add_event(
            db,
            application_id=fabrikam_job.id,
            company="Northwind Traders",
            title="Operations Analyst",
            event_type="other",
            start=DECEMBER,
        )
    with pytest.raises(EventError, match="ISO datetime"):
        add_event(
            db,
            application_id=northwind_job.id,
            event_type="interview",
            start="next Tuesday",
        )
    with pytest.raises(EventError, match="after the start"):
        add_event(
            db,
            application_id=northwind_job.id,
            event_type="interview",
            start=DECEMBER,
            end="2026-12-15T13:00:00",
        )


def test_list_filters_and_update_and_remove(db):
    company = _company(db, "Litware")
    application = _application(db, company, "Support Engineer")
    other = _application(db, company, "Data Analyst")
    add_event(
        db,
        application_id=application.id,
        event_type="interview",
        start="2030-06-02T09:00:00",
        link="https://meet.litware.example/sample",
        source="manual",
    )
    past, _created = add_event(
        db,
        application_id=application.id,
        event_type="application_due",
        start="2020-01-03T09:00:00",
        source="manual",
    )
    add_event(
        db,
        application_id=other.id,
        event_type="interview",
        start="2030-06-02T09:00:00",
        source="manual",
    )

    upcoming = list_events(db, upcoming=True)
    assert upcoming["total"] == 2
    assert {item["event_type"] for item in upcoming["items"]} == {"interview"}

    by_type = list_events(db, event_type="application_due")
    assert [item["id"] for item in by_type["items"]] == [past["id"]]

    window = list_events(
        db,
        range_start="2030-06-01T00:00:00",
        range_end="2030-06-30T23:59:59",
        company="Litware",
        title="Support Engineer",
    )
    assert window["total"] == 1
    assert window["items"][0]["title"] == "Support Engineer"
    assert window["items"][0]["link"] == "https://meet.litware.example/sample"

    updated = update_event(db, past["id"], {"notes": "Sample due date", "event_type": "task_due"})
    assert updated["notes"] == "Sample due date"
    assert updated["event_type"] == "task_due"
    remove_event(db, past["id"])
    assert list_events(db, application_id=application.id)["total"] == 1
    with pytest.raises(EventError, match="Event not found"):
        remove_event(db, past["id"])


def test_validation_errors_are_explicit(db):
    company = _company(db, "Adventure Works")
    application = _application(db, company, "Data Analyst")
    with pytest.raises(EventError, match="event_type must be one of"):
        add_event(db, application_id=application.id, event_type="coffee", start=DECEMBER)
    with pytest.raises(EventError, match="http or https"):
        add_event(
            db,
            application_id=application.id,
            event_type="other",
            start=DECEMBER,
            link="javascript:alert(1)",
        )
    with pytest.raises(EventError, match="both required"):
        add_event(db, company="Adventure Works", event_type="other", start=DECEMBER)
    with pytest.raises(EventError, match="before range_end"):
        list_events(db, range_start="2030-02-01T00:00:00", range_end="2030-01-01T00:00:00")
    created, _created = add_event(
        db,
        application_id=application.id,
        event_type="other",
        start="2031-01-04T11:00:00",
        notes="Sample note",
        link="https://notes.adventure-works.example/sample",
        end="2031-01-04T12:00:00",
        source="manual",
    )
    cleared = update_event(
        db,
        created["id"],
        {"notes": "  ", "link": "", "end": "", "duration_minutes": None},
    )
    assert cleared["notes"] is None
    assert cleared["link"] is None
    assert cleared["end_at"] is None
    with pytest.raises(EventError, match="Provide a field"):
        update_event(db, created["id"], {})
    with pytest.raises(EventError, match="do not match"):
        update_event(
            db,
            created["id"],
            {"end": "2031-01-04T15:00:00", "duration_minutes": 30},
        )


def test_http_schedule_payload_and_idempotent_create(client, db):
    company = _company(db, "Adventure Works")
    application = _application(db, company, "Data Analyst")
    created = client.post(
        "/api/v1/events",
        json={
            "application_id": application.id,
            "event_type": "interview",
            "start_or_due": "2030-12-15T14:00:00",
            "notes": "Sample interview",
            "link": "https://meet.adventure-works.example/sample",
        },
    )
    assert created.status_code == 201
    body = created.json()
    assert body["company"] == "Adventure Works"
    assert body["title"] == "Data Analyst"
    assert body["application_id"] == application.id
    assert body["source"] == "manual"
    assert body["start_or_due"].startswith("2030-12-15T19:00:00")

    again = client.post(
        "/api/v1/events",
        json={
            "application_id": application.id,
            "event_type": "interview",
            "start_or_due": "2030-12-15T19:00:00Z",
        },
    )
    assert again.status_code == 200
    assert again.json()["id"] == body["id"]

    listed = client.get("/api/v1/events", params={"upcoming": True})
    assert listed.status_code == 200
    assert listed.json()["items"][0]["company"] == "Adventure Works"

    edited = client.put(
        f"/api/v1/events/{body['id']}",
        json={"notes": "Updated sample", "event_type": "assessment"},
    )
    assert edited.status_code == 200
    assert edited.json()["notes"] == "Updated sample"
    assert edited.json()["event_type"] == "assessment"
    missing = client.post(
        "/api/v1/events",
        json={
            "application_id": 999999,
            "event_type": "interview",
            "start_or_due": "2030-12-16T14:00:00",
        },
    )
    assert missing.status_code == 404
    assert missing.json()["detail"] == "Application not found"
    removed = client.delete(f"/api/v1/events/{body['id']}")
    assert removed.status_code == 204
    assert client.get("/api/v1/events").json()["total"] == 0

    client.delete(f"/api/v1/applications/{application.id}")


@pytest.fixture()
def mcp_secret(monkeypatch):
    monkeypatch.setenv("MCP_BEARER_TOKEN", SECRET)
    get_settings.cache_clear()
    yield SECRET
    get_settings.cache_clear()


@pytest.fixture()
def memory_session(monkeypatch):
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(bind=engine)
    factory = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    monkeypatch.setattr("app.mcp.tools.session_factory", factory)
    session = factory()
    yield session
    session.close()
    Base.metadata.drop_all(bind=engine)


def test_mcp_tools_reject_a_missing_bearer(mcp_secret):
    app = create_app()
    with TestClient(app) as client:
        missing = client.post("/mcp")
    assert missing.status_code == 401
    assert missing.json()["detail"] == "Invalid or missing MCP credential"
    assert missing.headers["www-authenticate"] == "Bearer"


def test_mcp_event_tools_timezone_idempotency_and_bad_ref(mcp_secret, memory_session):
    company = Company(name="Wide World Importers", domain="wide-world.example")
    memory_session.add(company)
    memory_session.commit()
    memory_session.add(
        Application(company_id=company.id, position="Warehouse Coordinator", stage="applied")
    )
    memory_session.commit()
    memory_session.close()
    app = create_app()

    async def _call() -> dict:
        async with app.router.lifespan_context(app):
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(
                transport=transport,
                base_url="http://testserver",
                headers={"Authorization": f"Bearer {mcp_secret}"},
            ) as http:
                async with streamable_http_client(
                    "http://testserver/mcp",
                    http_client=http,
                    terminate_on_close=False,
                ) as (read, write, _session_id):
                    async with ClientSession(read, write) as session:
                        await session.initialize()
                        listed = await session.list_tools()
                        schemas = {tool.name: tool.inputSchema for tool in listed.tools}
                        for name in ("add_event", "update_event", "list_events", "remove_event"):
                            assert name in schemas

                        created = json.loads(
                            (
                                await session.call_tool(
                                    "add_event",
                                    {
                                        "event_type": "interview",
                                        "start": "2030-12-15T14:00:00",
                                        "company": "Wide World Importers",
                                        "title": "Warehouse Coordinator",
                                        "notes": "Sample interview",
                                        "link": "https://meet.wide-world.example/sample",
                                    },
                                )
                            ).content[0].text
                        )
                        again = json.loads(
                            (
                                await session.call_tool(
                                    "add_event",
                                    {
                                        "event_type": "interview",
                                        "start": "2030-12-15T19:00:00Z",
                                        "application_id": created["application_id"],
                                    },
                                )
                            ).content[0].text
                        )
                        updated = json.loads(
                            (
                                await session.call_tool(
                                    "update_event",
                                    {"event_id": created["id"], "notes": "Sample follow-up"},
                                )
                            ).content[0].text
                        )
                        found = json.loads(
                            (
                                await session.call_tool(
                                    "list_events",
                                    {
                                        "event_type": "interview",
                                        "upcoming": True,
                                        "company": "Wide World Importers",
                                        "title": "Warehouse Coordinator",
                                    },
                                )
                            ).content[0].text
                        )
                        missing = await session.call_tool(
                            "add_event",
                            {
                                "event_type": "other",
                                "start": DECEMBER,
                                "application_id": 999999,
                            },
                        )
                        bad_time = await session.call_tool(
                            "add_event",
                            {
                                "event_type": "other",
                                "start": "not-a-time",
                                "application_id": created["application_id"],
                            },
                        )
                        removed = json.loads(
                            (
                                await session.call_tool(
                                    "remove_event",
                                    {"event_id": created["id"]},
                                )
                            ).content[0].text
                        )
                        return {
                            "schemas": schemas,
                            "created": created,
                            "again": again,
                            "updated": updated,
                            "found": found,
                            "missing": missing.isError,
                            "missing_text": missing.content[0].text,
                            "bad_time": bad_time.isError,
                            "bad_time_text": bad_time.content[0].text,
                            "removed": removed,
                        }

    result = asyncio.run(_call())
    assert result["created"]["start_or_due"].startswith("2030-12-15T19:00:00")
    assert result["created"]["source"] == "mcp"
    assert result["again"]["id"] == result["created"]["id"]
    assert result["updated"]["notes"] == "Sample follow-up"
    assert result["found"]["total"] == 1
    assert result["missing"] is True
    assert "Application not found" in result["missing_text"]
    assert result["bad_time"] is True
    assert "ISO datetime" in result["bad_time_text"]
    assert result["removed"] == {"removed": True, "id": result["created"]["id"]}
    add_schema = result["schemas"]["add_event"]
    assert add_schema["properties"]["event_type"]["enum"] == [
        "interview",
        "assessment",
        "application_due",
        "task_due",
        "other",
    ]
    assert "start" in add_schema["required"]
    assert "event_type" in add_schema["required"]
    for name in ("application_id", "company", "title", "end", "duration_minutes", "notes", "link"):
        assert name in add_schema["properties"]
    assert "event_id" in result["schemas"]["update_event"]["required"]
    assert "event_id" in result["schemas"]["remove_event"]["required"]
    for name in (
        "application_id",
        "company",
        "title",
        "event_type",
        "range_start",
        "range_end",
        "upcoming",
    ):
        assert name in result["schemas"]["list_events"]["properties"]

    with pytest.raises(ToolError, match="Application not found"):
        mcp_tools.add_event(event_type="interview", start=DECEMBER, application_id=999999)


def test_schedule_page_renders_events_in_new_york():
    frontend = ROOT / "frontend" / "src"
    page = (frontend / "pages" / "Schedule.tsx").read_text()
    app = (frontend / "App.tsx").read_text()
    sidebar = (frontend / "components" / "Sidebar.tsx").read_text()
    assert 'path="schedule"' in app
    assert "<Schedule />" in app
    assert "RequireReader" in app
    assert 'to: "/schedule"' in sidebar
    assert "Schedule" in sidebar
    assert "America/New_York" in page
    assert "Upcoming" in page
    assert "Interview" in page
    assert "Assessment" in page
    assert "Application due" in page
    assert "Task due" in page
    assert "/applications/" in page
    hidden = page.split("{demo ? null : (", 1)[1]
    assert "Add event" in hidden
    assert "Edit" in page
    assert "Delete" in page
    assert "isDemoSession" in page
