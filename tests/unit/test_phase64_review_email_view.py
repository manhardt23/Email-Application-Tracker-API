"""Open a review email in place and show its stored text.

The signed-in reader sees their own mailbox. A demo session reads the demo
schema. Markup in a stored body is text, with scripts and remote images removed.
"""

from __future__ import annotations

import shutil
import subprocess
from datetime import UTC, datetime
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.api.v1.router import api_router
from app.auth import dependencies as auth_deps
from app.auth.demo_session import create_demo_token
from app.auth.hashing import hash_password
from app.auth.jwt_handler import create_access_token
from app.db.demo_schema import bind_demo_schema, ensure_demo_schema
from app.db.models import Base, Email, EmailAnalysis
from app.db.repositories.user_repo import UserRepository
from app.services.email_display import stored_email_text

ROOT = Path(__file__).resolve().parents[2]
FRONTEND = ROOT / "frontend" / "src"

HOSTILE = (
    "<div>Sample role update for the demo.</div>"
    '<script>alert("owned")</script>'
    '<img src="https://evil.example/pixel.png" onerror="alert(1)" />'
    '<a href="javascript:alert(2)">details</a>'
)
SNIPPET = "Stored snippet. The full letter is not kept."
PRIVATE_BODY = "Private sentinel body must stay in the real schema."
DEMO_BODY = "Sample demo body for Northwind. Not a real message."
PRIVATE_SUBJECT = "Private sentinel subject"
DEMO_SUBJECT = "Sample: Northwind Traders interview"


def _assert_safe_text(text: str) -> None:
    assert "Sample role update for the demo." in text
    assert "details" in text
    forbidden = (
        "<script",
        "<img",
        "<div",
        "<a ",
        "onerror",
        "javascript:",
        "evil.example",
        "alert",
    )
    for item in forbidden:
        assert item not in text


def test_stored_text_keeps_plain_text_and_strips_markup():
    assert stored_email_text(None) is None
    assert stored_email_text("   ") is None
    assert stored_email_text("Offer < market") == "Offer < market"
    assert stored_email_text(SNIPPET) == SNIPPET
    assert stored_email_text('<img src="https://evil.example/pixel.png" />') is None

    shown = stored_email_text(HOSTILE)
    assert shown is not None
    assert stored_email_text(HOSTILE) == shown
    _assert_safe_text(shown)

    commented = stored_email_text(
        "Visible sample. <!-- <img src='https://evil.example/c.png'> -->"
    )
    assert commented is not None
    assert "Visible sample." in commented
    assert "evil.example" not in commented
    assert "<img" not in commented

    unclosed = stored_email_text("<script>alert(1)<p>Hello from the sample</p>")
    assert unclosed is None or "alert" not in unclosed
    assert unclosed is None or "<script" not in unclosed


def _email(session, *, uid, subject, body, needs_review=True):
    email = Email(
        message_id=uid,
        uid=uid,
        sender="recruiting@northwind.example",
        subject=subject,
        body=body,
        received_date=datetime(2026, 12, 2, tzinfo=UTC),
    )
    session.add(email)
    session.flush()
    session.add(
        EmailAnalysis(
            email_id=email.id,
            is_application=True,
            detected_company="Northwind Traders",
            detected_position="Operations Analyst",
            detected_stage="applied",
            confidence="low",
            needs_review=needs_review,
            model_used="test",
        )
    )
    session.flush()
    return email


def _live(app):
    app.dependency_overrides.pop(auth_deps.get_current_user, None)
    app.dependency_overrides.pop(auth_deps.require_admin, None)
    return TestClient(app)


def test_email_view_returns_stored_text_for_the_signed_in_reader(client, db):
    email = _email(
        db,
        uid="view-1",
        subject="Sample: Northwind Traders interview time",
        body=HOSTILE,
    )
    snippet = _email(db, uid="view-2", subject="Sample: short stored note", body=SNIPPET)
    empty = _email(db, uid="view-3", subject="Sample: nothing stored", body=None)
    db.commit()

    opened = client.get(f"/api/v1/emails/{email.id}")
    assert opened.status_code == 200
    payload = opened.json()
    assert payload["id"] == email.id
    assert payload["subject"] == "Sample: Northwind Traders interview time"
    assert payload["sender"] == "recruiting@northwind.example"
    assert payload["received_date"]
    _assert_safe_text(payload["body"])

    short = client.get(f"/api/v1/emails/{snippet.id}")
    assert short.status_code == 200
    assert short.json()["body"] == SNIPPET

    missing_text = client.get(f"/api/v1/emails/{empty.id}")
    assert missing_text.status_code == 200
    assert missing_text.json()["body"] is None

    listed = client.get("/api/v1/emails", params={"classification": "Needs review"})
    assert listed.status_code == 200
    row = next(item for item in listed.json()["items"] if item["id"] == email.id)
    assert "body" not in row
    assert client.get("/api/v1/emails/review").status_code == 200
    assert client.get("/api/v1/emails/review-count").status_code == 200
    assert client.get("/api/v1/emails/9999").status_code == 404


def test_email_view_requires_the_signed_in_reader(db, app):
    email = _email(db, uid="view-auth", subject="Sample waiting for review", body=SNIPPET)
    db.commit()
    live = _live(app)

    missing = live.get(f"/api/v1/emails/{email.id}")
    assert missing.status_code == 401

    UserRepository(db).create("viewer", hash_password("vpass"), "viewer")
    db.commit()
    viewer = {"Authorization": f"Bearer {create_access_token('viewer', 'viewer')}"}
    denied = live.get(f"/api/v1/emails/{email.id}", headers=viewer)
    assert denied.status_code == 403
    assert SNIPPET not in denied.text

    UserRepository(db).create("admin", hash_password("apass"), "admin")
    db.commit()
    admin = {"Authorization": f"Bearer {create_access_token('admin', 'admin')}"}
    allowed = live.get(f"/api/v1/emails/{email.id}", headers=admin)
    assert allowed.status_code == 200
    assert allowed.json()["body"] == SNIPPET
    assert allowed.json()["subject"] == "Sample waiting for review"


def _demo_engine():
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(bind=engine)
    ensure_demo_schema(engine)
    return engine


def _seed_mailboxes(engine) -> None:
    factory = sessionmaker(bind=engine)
    public = factory()
    public.add(
        Email(
            message_id="private-1",
            uid="private-uid",
            sender="private.sentinel@private.test",
            subject=PRIVATE_SUBJECT,
            body=PRIVATE_BODY,
            received_date=datetime(2026, 12, 2, tzinfo=UTC),
        )
    )
    UserRepository(public).create("admin", hash_password("apass"), "admin")
    public.commit()
    public.close()

    demo = factory()
    bind_demo_schema(demo)
    demo.add(
        Email(
            message_id="demo-1",
            uid="demo-uid",
            sender="recruiting@northwind.example",
            subject=DEMO_SUBJECT,
            body=DEMO_BODY,
            received_date=datetime(2026, 12, 2, tzinfo=UTC),
        )
    )
    demo.commit()
    demo.close()


@pytest.fixture()
def mailboxes(monkeypatch):
    engine = _demo_engine()
    _seed_mailboxes(engine)
    factory = sessionmaker(bind=engine)
    monkeypatch.setattr("app.auth.dependencies.SessionLocal", factory)
    app = FastAPI()
    app.include_router(api_router, prefix="/api/v1")
    with TestClient(app) as test_client:
        yield test_client
    Base.metadata.drop_all(bind=engine)


def test_email_view_stays_in_the_signed_in_mailbox(mailboxes):
    demo_headers = {"Authorization": f"Bearer {create_demo_token()}"}
    admin_headers = {"Authorization": f"Bearer {create_access_token('admin', 'admin')}"}

    demo_list = mailboxes.get("/api/v1/emails", headers=demo_headers)
    admin_list = mailboxes.get("/api/v1/emails", headers=admin_headers)
    assert demo_list.status_code == 200
    assert admin_list.status_code == 200
    demo_id = next(
        item["id"] for item in demo_list.json()["items"] if item["subject"] == DEMO_SUBJECT
    )
    admin_id = next(
        item["id"] for item in admin_list.json()["items"] if item["subject"] == PRIVATE_SUBJECT
    )

    demo_open = mailboxes.get(f"/api/v1/emails/{demo_id}", headers=demo_headers)
    admin_open = mailboxes.get(f"/api/v1/emails/{admin_id}", headers=admin_headers)
    assert demo_open.status_code == 200
    assert admin_open.status_code == 200
    assert demo_open.json()["subject"] == DEMO_SUBJECT
    assert demo_open.json()["sender"] == "recruiting@northwind.example"
    assert demo_open.json()["body"] == DEMO_BODY
    assert PRIVATE_BODY not in demo_open.text
    assert PRIVATE_SUBJECT not in demo_open.text
    assert admin_open.json()["body"] == PRIVATE_BODY
    assert DEMO_BODY not in admin_open.text
    assert DEMO_SUBJECT not in admin_open.text


def test_review_page_opens_email_in_place():
    page = (FRONTEND / "pages" / "Review.tsx").read_text()
    panel = (FRONTEND / "components" / "ReviewEmailPanel.tsx").read_text()
    text = (FRONTEND / "lib" / "email-text.ts").read_text()
    hook = (FRONTEND / "hooks" / "useEmails.ts").read_text()
    app = (FRONTEND / "App.tsx").read_text()

    review_route = app.split('path="review"', 1)[1].split('path="finder"', 1)[0]
    assert "RequireReader" in review_route
    assert "<Review />" in review_route

    assert "ReviewEmailPanel" in page
    assert "toggleEmail" in page
    assert "aria-expanded" in page
    assert "stopPropagation" in page
    assert "Not relevant" in page
    assert "markNotRelevant(email)" in page
    assert "useNavigate" not in page
    assert "dangerouslySetInnerHTML" not in page

    assert 'aria-label="Close email"' in panel
    assert 'aria-label="Email message"' in panel
    assert "emailDisplayText(detail.body)" in panel
    assert "No message text is stored for this email." in panel
    assert "dangerouslySetInnerHTML" not in panel
    assert "useEmail" in panel

    assert "export function emailDisplayText" in text
    assert "script" in text
    assert "img" in text
    assert "dangerouslySetInnerHTML" not in text

    assert "export function useEmail" in hook
    assert "`/emails/${id}`" in hook


def test_frontend_display_text_strips_markup():
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is not installed")
    result = subprocess.run(
        [node, "--experimental-strip-types", "email-text.test.ts"],
        cwd=ROOT / "frontend",
        check=False,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stdout + "\n" + result.stderr
