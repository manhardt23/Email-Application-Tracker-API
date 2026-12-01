"""Phase 56 — login and /demo open the app on the demo session."""

from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient

from app.demo.entry import render_demo_entry
from app.main import create_app

ROOT = Path(__file__).resolve().parents[2]
FRONTEND = ROOT / "frontend" / "src"


def _text(relative: str) -> str:
    return (FRONTEND / relative).read_text()


def test_login_page_has_try_the_demo():
    login = _text("pages/Login.tsx")
    assert "Try the demo" in login
    assert "useStartDemo" in login
    assert 'navigate("/", { replace: true })' in login


def test_demo_route_is_noindex_and_opens_the_app():
    app = _text("App.tsx")
    entry = _text("pages/DemoEntry.tsx")
    assert 'path="/demo"' in app
    assert "DemoEntry" in app
    assert 'content = "noindex, nofollow"' in entry or 'content="noindex, nofollow"' in entry
    assert 'navigate("/", { replace: true })' in entry
    assert "useStartDemo" in entry


def test_read_pages_allow_demo_and_jobs_stay_admin():
    app = _text("App.tsx")
    guards = _text("components/guards.tsx")
    assert "RequireReader" in app
    assert app.count("<RequireReader>") == 5
    assert "<RequireAdmin>" in app
    assert "JobsAdmin" in app
    assert "isDemoSession()" in guards
    sidebar = _text("components/Sidebar.tsx")
    assert "isDemoSession()" in sidebar


def test_demo_hides_writes():
    emails = _text("pages/Emails.tsx")
    demo_branch, writes = emails.split("{demo ? (", 1)[1].split(") : e.application_id", 1)
    assert "Promote" not in demo_branch
    assert "Unlink" not in demo_branch
    assert "Promote <ArrowRight" in writes
    assert "/> Link" in writes

    finder = _text("pages/JobFinder.tsx")
    hidden_finder = finder.split("{demo ? null : (", 1)[1]
    assert "Find jobs" in hidden_finder
    assert "Dismiss" in hidden_finder

    detail = _text("pages/ApplicationDetail.tsx")
    hidden_detail = detail.split("{demo ? null : (", 1)[1]
    assert "Delete" in hidden_detail
    assert "Save changes" in hidden_detail

    jobs = _text("pages/JobsAdmin.tsx")
    hidden_jobs = jobs.split("{demo ? null : (", 1)[1]
    assert "Run check" in hidden_jobs
    assert "Check for new email" in hidden_jobs


def test_demo_response_sends_noindex_header(tmp_path):
    missing = render_demo_entry(tmp_path / "missing.html")
    assert missing.status_code == 404
    assert missing.headers["x-robots-tag"] == "noindex, nofollow"
    assert 'name="robots" content="noindex, nofollow"' in missing.body.decode()

    index = tmp_path / "index.html"
    index.write_text(
        "<!doctype html><head><title>Application Tracker</title></head><body>ok</body>"
    )
    found = render_demo_entry(index)
    assert found.status_code == 200
    assert found.headers["x-robots-tag"] == "noindex, nofollow"
    body = found.body.decode()
    assert 'name="robots" content="noindex, nofollow"' in body
    assert "<title>Application Tracker</title>" in body

    app = create_app()
    with TestClient(app) as client:
        response = client.get("/demo")
    assert response.status_code == 404
    assert response.headers["x-robots-tag"] == "noindex, nofollow"
    assert "noindex" in response.text
