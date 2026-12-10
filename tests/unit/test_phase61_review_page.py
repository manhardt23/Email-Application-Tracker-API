"""Review is its own page. Emails no longer hosts the queue."""

from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
FRONTEND = ROOT / "frontend" / "src"


def test_review_route_nav_badge_and_count():
    app = (FRONTEND / "App.tsx").read_text()
    sidebar = (FRONTEND / "components" / "Sidebar.tsx").read_text()
    topbar = (FRONTEND / "components" / "Topbar.tsx").read_text()
    page = (FRONTEND / "pages" / "Review.tsx").read_text()
    emails = (FRONTEND / "pages" / "Emails.tsx").read_text()
    hook = (FRONTEND / "hooks" / "useEmails.ts").read_text()

    review_route = app.split('path="review"', 1)[1].split('path="finder"', 1)[0]
    assert "RequireReader" in review_route
    assert "<Review />" in review_route

    assert '{ to: "/review", label: "Review"' in sidebar
    assert "useReviewCount" in sidebar
    assert "need review" in sidebar
    assert 'p.startsWith("/review"), label: "Review"' in topbar

    assert 'useEmails(offset, "Needs review")' in page
    assert "ReviewCandidates" in page
    assert "Nothing waiting for review." in page
    assert "Promote <ArrowRight" in page
    assert "/> Link" in page

    assert 'value: "Needs review"' not in emails
    assert "ReviewCandidates" not in emails
    assert 'to="/review"' in emails
    assert 'classification !== "all"' in hook or "classification" in hook
    assert '"/emails/review-count"' in hook
