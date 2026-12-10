"""Needs review is filtered on the server, with candidate cards."""

import json
from datetime import UTC, datetime

from app.db.models import Application, Company, Email, EmailAnalysis, JobSuggestion


def _email(
    session,
    *,
    sender,
    subject,
    uid,
    needs_review=False,
    is_application=True,
    stage="applied",
    received=None,
    application_id=None,
    review_candidates=None,
):
    email = Email(
        message_id=uid,
        uid=uid,
        sender=sender,
        subject=subject,
        body="Fictional sample. Not a real message.",
        received_date=received or datetime(2026, 12, 1, tzinfo=UTC),
    )
    session.add(email)
    session.flush()
    session.add(
        EmailAnalysis(
            email_id=email.id,
            is_application=is_application,
            detected_company="Northwind Traders",
            detected_position="Analyst",
            detected_stage=stage,
            confidence="medium" if not needs_review else "low",
            needs_review=needs_review,
            application_id=application_id,
            review_candidates=review_candidates,
            model_used="test",
        )
    )
    session.flush()
    return email


def _application(session, company_name, position, applied):
    company = session.query(Company).filter(Company.name == company_name).first()
    if company is None:
        company = Company(name=company_name)
        session.add(company)
        session.flush()
    application = Application(
        company_id=company.id,
        position=position,
        stage="applied",
        applied_date=applied,
    )
    session.add(application)
    session.flush()
    return application


def test_needs_review_count_covers_every_page(client, db):
    for index in range(6):
        _email(
            db,
            sender=f"person{index}@example",
            subject=f"Note {index}",
            uid=f"note-{index}",
            needs_review=False,
            is_application=False,
            stage=None,
            received=datetime(2026, 11, 1, index, tzinfo=UTC),
        )
    for index in range(4):
        _email(
            db,
            sender=f"recruiting{index}@northwind.example",
            subject=f"Interview follow-up {index}",
            uid=f"review-{index}",
            needs_review=True,
            is_application=True,
            stage="interview",
            received=datetime(2026, 12, 2, index, tzinfo=UTC),
        )
    db.commit()

    first = client.get("/api/v1/emails", params={"classification": "Needs review", "limit": 2})
    assert first.status_code == 200
    body = first.json()
    assert body["total"] == 4
    assert len(body["items"]) == 2
    assert all(item["needs_review"] is True for item in body["items"])

    second = client.get(
        "/api/v1/emails",
        params={"classification": "Needs review", "limit": 2, "offset": 2},
    )
    assert second.json()["total"] == 4
    assert len(second.json()["items"]) == 2
    assert {item["id"] for item in body["items"]}.isdisjoint(
        {item["id"] for item in second.json()["items"]}
    )

    everything = client.get("/api/v1/emails", params={"limit": 50})
    assert everything.json()["total"] == 10
    assert len(everything.json()["items"]) == 10


def test_classification_filters_do_not_hide_other_mail_from_all(client, db):
    _email(
        db,
        sender="talent@fabrikam.example",
        subject="Application received",
        uid="ack",
        stage="applied",
    )
    _email(
        db,
        sender="talent@fabrikam.example",
        subject="Offer letter",
        uid="offer",
        stage="offer",
        received=datetime(2026, 12, 2, tzinfo=UTC),
    )
    _email(
        db,
        sender="talent@fabrikam.example",
        subject="Update",
        uid="reject",
        stage="rejected",
        received=datetime(2026, 12, 3, tzinfo=UTC),
    )
    _email(
        db,
        sender="talent@fabrikam.example",
        subject="Phone screen",
        uid="interview",
        stage="Phone screen",
        received=datetime(2026, 12, 4, tzinfo=UTC),
    )
    _email(
        db,
        sender="deals@shop.example",
        subject="Shop now",
        uid="promo",
        is_application=False,
        needs_review=False,
        stage=None,
    )
    db.commit()

    def total(label):
        response = client.get("/api/v1/emails", params={"classification": label})
        assert response.status_code == 200
        return response.json()["total"]

    assert total("Acknowledgement") == 1
    assert total("Offer") == 1
    assert total("Rejection") == 1
    assert total("Interview invite") == 1
    assert total("Not relevant") == 1
    assert client.get("/api/v1/emails").json()["total"] == 5
    unknown = client.get("/api/v1/emails", params={"classification": "nope"})
    assert unknown.status_code == 422


def test_search_is_applied_with_the_classification_total(client, db):
    _email(db, sender="a@northwind.example", subject="Hello", uid="s1", needs_review=True)
    _email(
        db,
        sender="b@contoso.example",
        subject="Northwind schedule",
        uid="s2",
        needs_review=True,
        received=datetime(2026, 12, 3, tzinfo=UTC),
    )
    _email(db, sender="c@contoso.example", subject="Other", uid="s3", needs_review=False)
    db.commit()

    found = client.get(
        "/api/v1/emails",
        params={"classification": "Needs review", "q": "northwind"},
    )
    assert found.status_code == 200
    assert found.json()["total"] == 2
    assert len(found.json()["items"]) == 2


def test_review_candidates_include_company_title_and_applied_date(client, db):
    older = _application(
        db, "Northwind Traders", "Operations Analyst", datetime(2026, 11, 21, tzinfo=UTC)
    )
    newer = _application(
        db, "Northwind Traders", "Logistics Coordinator", datetime(2026, 12, 3, tzinfo=UTC)
    )
    suggestion = JobSuggestion(
        title="Program Manager",
        company_name="Fabrikam Inc",
        apply_url="https://jobs.fabrikam.example/program",
        requirements_summary="Fictional suggestion.",
    )
    db.add(suggestion)
    db.flush()
    _email(
        db,
        sender="recruiting@northwind.example",
        subject="We received your application",
        uid="cards",
        needs_review=True,
        review_candidates=json.dumps(
            {"application_ids": [older.id, newer.id], "suggestion_ids": [suggestion.id]}
        ),
    )
    db.commit()

    listed = client.get("/api/v1/emails", params={"classification": "Needs review"})
    review = listed.json()["items"][0]["review_candidates"]
    assert review["application_ids"] == [older.id, newer.id]
    cards = review["candidates"]
    assert cards[0]["company"] == "Northwind Traders"
    assert cards[0]["title"] == "Operations Analyst"
    assert cards[0]["applied_date"].startswith("2026-11-21")
    assert cards[1]["title"] == "Logistics Coordinator"
    assert cards[2]["kind"] == "suggestion"
    assert cards[2]["company"] == "Fabrikam Inc"
    assert cards[2]["title"] == "Program Manager"
    assert cards[2]["applied_date"] is None


def test_linking_a_candidate_clears_needs_review(client, db):
    application = _application(
        db, "Contoso Ltd", "Software Engineer", datetime(2026, 11, 28, tzinfo=UTC)
    )
    email = _email(
        db,
        sender="jobs@contoso.example",
        subject="Your application is under review",
        uid="link-me",
        needs_review=True,
        review_candidates=json.dumps({"application_ids": [application.id], "suggestion_ids": []}),
    )
    db.commit()

    linked = client.post(f"/api/v1/emails/{email.id}/link", json={"application_id": application.id})
    assert linked.status_code == 200
    assert linked.json()["application_id"] == application.id
    assert linked.json()["needs_review"] is False
    assert linked.json()["review_candidates"] is None
    remaining = client.get("/api/v1/emails", params={"classification": "Needs review"})
    assert remaining.json()["total"] == 0
    assert client.get("/api/v1/emails").json()["total"] == 1


def test_linking_a_suggestion_candidate_creates_the_application(client, db):
    suggestion = JobSuggestion(
        title="Backend Engineer",
        company_name="Contoso Ltd",
        apply_url="https://jobs.contoso.example/backend",
        requirements_summary="Fictional suggestion.",
    )
    db.add(suggestion)
    db.flush()
    email = _email(
        db,
        sender="jobs@contoso.example",
        subject="Can you share interview times",
        uid="sug-link",
        needs_review=True,
        stage="interview",
        review_candidates=json.dumps({"application_ids": [], "suggestion_ids": [suggestion.id]}),
    )
    db.commit()

    linked = client.post(
        f"/api/v1/emails/{email.id}/link",
        json={"suggestion_id": suggestion.id},
    )
    assert linked.status_code == 200
    assert linked.json()["needs_review"] is False
    assert linked.json()["application_id"] is not None
    assert linked.json()["is_application"] is True


def test_review_count_is_the_unmatched_queue(client, db):
    _email(
        db,
        sender="news@weekly.example",
        subject="Weekly digest",
        uid="noise",
        needs_review=False,
        is_application=False,
        stage=None,
    )
    _email(
        db,
        sender="talent@northwind.example",
        subject="Interview reminder",
        uid="waiting",
        needs_review=True,
        stage="interview",
    )
    db.commit()

    counted = client.get("/api/v1/emails/review-count")
    assert counted.status_code == 200
    assert counted.json() == {"count": 1}
    listed = client.get("/api/v1/emails", params={"classification": "Needs review"})
    assert listed.json()["total"] == 1
    everything = client.get("/api/v1/emails")
    assert everything.json()["total"] == 2
