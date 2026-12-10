"""Not relevant takes an unlinked email out of review and can be undone.

Writers only, same gate as link and promote. The email stays stored.
"""

from datetime import UTC, datetime
from pathlib import Path

from fastapi.testclient import TestClient

from app.auth import dependencies as auth_deps
from app.auth.hashing import hash_password
from app.auth.jwt_handler import create_access_token
from app.db.models import Application, Company, Email, EmailAnalysis
from app.db.repositories.user_repo import UserRepository

ROOT = Path(__file__).resolve().parents[2]
FRONTEND = ROOT / "frontend" / "src"


def _company(session, name):
    company = Company(name=name, domain=f"{name.split()[0].lower()}.example")
    session.add(company)
    session.flush()
    return company


def _application(session, company, position):
    application = Application(
        company_id=company.id,
        position=position,
        stage="applied",
        applied_date=datetime(2026, 11, 2, tzinfo=UTC),
    )
    session.add(application)
    session.flush()
    return application


def _email(
    session,
    *,
    uid,
    subject,
    needs_review=True,
    is_application=True,
    application_id=None,
    candidates=None,
):
    email = Email(
        message_id=uid,
        uid=uid,
        sender="recruiting@northwind.example",
        subject=subject,
        body="Fictional sample. Not a real message.",
        received_date=datetime(2026, 12, 2, tzinfo=UTC),
    )
    session.add(email)
    session.flush()
    session.add(
        EmailAnalysis(
            email_id=email.id,
            is_application=is_application,
            detected_company="Northwind Traders",
            detected_position="Analyst",
            detected_stage="applied",
            confidence="low" if needs_review else "high",
            needs_review=needs_review,
            application_id=application_id,
            review_candidates=candidates,
            model_used="test",
        )
    )
    session.flush()
    return email


def _ids(response):
    return [item["id"] for item in response.json()["items"]]


def _live(app):
    app.dependency_overrides.pop(auth_deps.get_current_user, None)
    app.dependency_overrides.pop(auth_deps.require_admin, None)
    return TestClient(app)


def test_not_relevant_requires_a_writer(db, app):
    email = _email(db, uid="auth-review", subject="Fictional sample waiting for review")
    other = _email(db, uid="auth-other", subject="Fictional sample that stays in review")
    db.commit()
    live = _live(app)

    missing = live.post(f"/api/v1/emails/{email.id}/not-relevant")
    undo_missing = live.post(
        f"/api/v1/emails/{email.id}/not-relevant/undo",
        json={"is_application": True},
    )
    assert missing.status_code == 401
    assert undo_missing.status_code == 401

    UserRepository(db).create("viewer", hash_password("vpass"), "viewer")
    db.commit()
    viewer = {"Authorization": f"Bearer {create_access_token('viewer', 'viewer')}"}
    denied = live.post(f"/api/v1/emails/{email.id}/not-relevant", headers=viewer)
    undo_denied = live.post(
        f"/api/v1/emails/{email.id}/not-relevant/undo",
        json={"is_application": True},
        headers=viewer,
    )
    assert denied.status_code == 403
    assert denied.json()["detail"] == "Admin access required"
    assert undo_denied.status_code == 403

    UserRepository(db).create("admin", hash_password("apass"), "admin")
    db.commit()
    admin = {"Authorization": f"Bearer {create_access_token('admin', 'admin')}"}
    before = live.get("/api/v1/emails/review-count", headers=admin).json()["count"]
    marked = live.post(f"/api/v1/emails/{email.id}/not-relevant", headers=admin)
    assert marked.status_code == 200
    body = marked.json()
    assert body["needs_review"] is False
    assert body["is_application"] is False
    assert body["application_id"] is None
    assert body["previous_is_application"] is True
    after = live.get("/api/v1/emails/review-count", headers=admin).json()["count"]
    assert after == before - 1
    assert other.id in _ids(
        live.get("/api/v1/emails", params={"classification": "Needs review"}, headers=admin)
    )


def test_not_relevant_leaves_review_and_stays_on_all(client, db):
    candidates = '{"application_ids": [9], "suggestion_ids": []}'
    email = _email(
        db,
        uid="mark-review",
        subject="Fictional sample: Northwind application needs a match",
        candidates=candidates,
    )
    kept = _email(db, uid="mark-kept", subject="Fictional sample still unmatched")
    db.commit()

    before = client.get("/api/v1/emails/review-count").json()["count"]
    assert before == 2
    marked = client.post(f"/api/v1/emails/{email.id}/not-relevant")
    assert marked.status_code == 200
    assert marked.json()["previous_is_application"] is True
    assert client.get("/api/v1/emails/review-count").json()["count"] == 1

    review = client.get("/api/v1/emails", params={"classification": "Needs review"})
    assert review.json()["total"] == 1
    assert _ids(review) == [kept.id]

    not_relevant = client.get("/api/v1/emails", params={"classification": "Not relevant"})
    assert email.id in _ids(not_relevant)
    stored_row = next(item for item in not_relevant.json()["items"] if item["id"] == email.id)
    assert stored_row["needs_review"] is False
    assert stored_row["is_application"] is False
    assert stored_row["application_id"] is None

    everything = client.get("/api/v1/emails")
    assert email.id in _ids(everything)
    assert kept.id in _ids(everything)

    db.expire_all()
    stored = db.query(EmailAnalysis).filter(EmailAnalysis.email_id == email.id).one()
    assert stored.needs_review is False
    assert stored.is_application is False
    assert stored.application_id is None
    assert stored.confidence == "low"
    assert stored.review_candidates == candidates
    assert db.query(Application).count() == 0


def test_undo_restores_needs_review_and_count(client, db):
    email = _email(
        db,
        uid="undo-review",
        subject="Fictional sample to restore",
        is_application=True,
    )
    _email(db, uid="undo-other", subject="Fictional sample left in review", is_application=False)
    db.commit()
    assert client.get("/api/v1/emails/review-count").json()["count"] == 2

    marked = client.post(f"/api/v1/emails/{email.id}/not-relevant")
    assert client.get("/api/v1/emails/review-count").json()["count"] == 1

    restored = client.post(
        f"/api/v1/emails/{email.id}/not-relevant/undo",
        json={"is_application": marked.json()["previous_is_application"]},
    )
    assert restored.status_code == 200
    assert restored.json()["needs_review"] is True
    assert restored.json()["is_application"] is True
    assert restored.json()["application_id"] is None
    assert client.get("/api/v1/emails/review-count").json()["count"] == 2
    review = client.get("/api/v1/emails", params={"classification": "Needs review"})
    assert email.id in _ids(review)
    not_relevant = client.get("/api/v1/emails", params={"classification": "Not relevant"})
    assert email.id not in _ids(not_relevant)


def test_not_relevant_does_not_clear_an_existing_link(client, db):
    company = _company(db, "Contoso Ltd")
    application = _application(db, company, "Operations Analyst")
    email = _email(
        db,
        uid="linked-mark",
        subject="Fictional sample already linked",
        application_id=application.id,
    )
    db.commit()
    before = client.get("/api/v1/emails/review-count").json()["count"]

    marked = client.post(f"/api/v1/emails/{email.id}/not-relevant")
    assert marked.status_code == 200
    assert marked.json()["application_id"] == application.id
    assert marked.json()["needs_review"] is False
    assert marked.json()["is_application"] is False
    assert client.get("/api/v1/emails/review-count").json()["count"] == before

    db.expire_all()
    stored = db.query(EmailAnalysis).filter(EmailAnalysis.email_id == email.id).one()
    assert stored.application_id == application.id


def test_not_relevant_404_for_missing_email_or_analysis(client, db):
    missing = client.post("/api/v1/emails/9999/not-relevant")
    assert missing.status_code == 404
    undo_missing = client.post(
        "/api/v1/emails/9999/not-relevant/undo",
        json={"is_application": False},
    )
    assert undo_missing.status_code == 404

    email = Email(
        message_id="no-analysis",
        uid="no-analysis",
        sender="hr@example.com",
        subject="Fictional sample with no analysis",
        received_date=datetime(2026, 12, 2, tzinfo=UTC),
        body="Fictional sample. Not a real message.",
    )
    db.add(email)
    db.commit()
    db.refresh(email)
    no_analysis = client.post(f"/api/v1/emails/{email.id}/not-relevant")
    assert no_analysis.status_code == 404
    undo = client.post(
        f"/api/v1/emails/{email.id}/not-relevant/undo",
        json={"is_application": False},
    )
    assert undo.status_code == 404


def test_review_page_not_relevant_button_toasts_undo_without_confirm():
    page = (FRONTEND / "pages" / "Review.tsx").read_text()
    hook = (FRONTEND / "hooks" / "useEmails.ts").read_text()

    assert "confirm(" not in page
    assert "window.confirm" not in page
    action = page.split("flex items-center justify-end", 1)[1].split("ReviewCandidates", 1)[0]
    assert action.index("/> Link") < action.index("Promote <ArrowRight")
    assert action.index("Promote <ArrowRight") < action.index("Not relevant")
    assert "markNotRelevant(email)" in action
    assert "demo ? null" in page
    assert page.index("demo ? null") < page.index("Not relevant")

    mark = page.split("function markNotRelevant", 1)[1].split("return (", 1)[0]
    assert 'message: "Marked not relevant."' in mark
    assert 'label: "Undo"' in mark
    assert "previous_is_application" in mark
    assert "undoNotRelevant.mutate" in mark
    assert "confirm(" not in mark

    assert "export function applyReviewNotRelevant" in hook
    assert 'applyReviewNotRelevant(qc, emailId, "remove")' in hook
    assert 'mode === "remove"' in hook
    assert 'queryKey[listAt + 2] === "Needs review"' in hook
    assert 'queryKey.includes("review-count")' in hook
    assert "api.post<NotRelevantResponse>(`/emails/${emailId}/not-relevant`)" in hook
    assert "`/emails/${emailId}/not-relevant/undo`" in hook
    assert "needs_review: true" in hook
    assert "invalidateQueries({ queryKey: queryKeys.emails.all })" in hook
