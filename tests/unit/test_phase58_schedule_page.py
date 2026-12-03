"""The schedule page is a reader route and renders events in America/New_York."""

from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
FRONTEND = ROOT / "frontend" / "src"


def test_schedule_route_nav_and_new_york_copy():
    app = (FRONTEND / "App.tsx").read_text()
    sidebar = (FRONTEND / "components" / "Sidebar.tsx").read_text()
    topbar = (FRONTEND / "components" / "Topbar.tsx").read_text()
    page = (FRONTEND / "pages" / "Schedule.tsx").read_text()

    schedule_route = app.split('path="schedule"', 1)[1].split('path="applications"', 1)[0]
    assert "RequireReader" in schedule_route
    assert "<Schedule />" in schedule_route
    assert "RequireAdmin" not in schedule_route

    assert '{ to: "/schedule", label: "Schedule"' in sidebar
    assert 'p.startsWith("/schedule"), label: "Schedule"' in topbar
    assert "Times are America/New_York." in page
    assert "No upcoming events." in page
    assert "to={`/applications/${event.application_id}`}" in page

    add_button = page.split("demo ? null : (", 1)[1]
    assert "Add event" in add_button
    row_actions = page.split("{demo ? null : (", 1)[1]
    assert "Edit" in row_actions
    assert "Delete" in row_actions
