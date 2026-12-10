"""Review queue lists and counts unmatched Needs review emails.

A linked email with no remaining choices stays on the unfiltered emails
list. A linked placeholder that still has review choices stays in the queue.
Nothing is deleted.
"""

from datetime import UTC, datetime

from app.db.models import Application, Company, Email, EmailAnalysis, JobSuggestion


def _company(session, name):
    company = Company(name=name, domain=f"{name.split()[0].lower()}.example")
    session.add(company)
    session.flush()
    return company


def _application(session, company, position):
    application = Application(
        company_id=company.id,
        position=position,
        stage="interview",
        applied_date=datetime(2026, 11, 12, tzinfo=UTC),
    )
    session.add(application)
    session.flush()
    return application


def _email(
    session,
    *,
    uid,
    sender,
    subject,
    needs_review,
    application_id=None,
    is_application=True,
    stage="applied",
    received=None,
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
            confidence="low" if needs_review else "high",
            needs_review=needs_review,
            application_id=application_id,
            model_used="test",
        )
    )
    session.flush()
    return email


def test_review_page_and_count_skip_linked_needs_review(client, db):
    company = _company(db, "Contoso Ltd")
    application = _application(db, company, "Operations Analyst")
    unlinked = _email(
        db,
        uid="unlinked-review",
        sender="recruiting@northwind.example",
        subject="Unlinked sample: Northwind application needs a match",
        needs_review=True,
        received=datetime(2026, 12, 2, tzinfo=UTC),
    )
    linked = _email(
        db,
        uid="linked-review",
        sender="talent@contoso.example",
        subject="Linked sample: Contoso interview already on an application",
        needs_review=True,
        application_id=application.id,
        stage="interview",
        received=datetime(2026, 12, 8, tzinfo=UTC),
    )
    _email(
        db,
        uid="linked-ack",
        sender="jobs@fabrikam.example",
        subject="Fabrikam application received",
        needs_review=False,
        application_id=_application(
            db, _company(db, "Fabrikam Inc"), "Program Manager"
        ).id,
        stage="applied",
        received=datetime(2026, 11, 20, tzinfo=UTC),
    )
    db.commit()

    listed = client.get("/api/v1/emails", params={"classification": "Needs review"})
    assert listed.status_code == 200
    body = listed.json()
    assert body["total"] == 1
    assert [item["id"] for item in body["items"]] == [unlinked.id]
    assert body["items"][0]["application_id"] is None
    assert body["items"][0]["needs_review"] is True

    counted = client.get("/api/v1/emails/review-count")
    assert counted.status_code == 200
    assert counted.json() == {"count": 1}

    everything = client.get("/api/v1/emails")
    assert everything.status_code == 200
    assert everything.json()["total"] == 3
    kept = {item["id"]: item for item in everything.json()["items"]}
    assert kept[linked.id]["application_id"] == application.id
    assert kept[linked.id]["needs_review"] is True
    assert kept[unlinked.id]["application_id"] is None


def test_linked_placeholder_with_choices_stays_in_the_queue(client, db):
    company = _company(db, "Northwind Traders")
    pending = _application(db, company, "Pending title")
    suggestion = JobSuggestion(
        title="Operations Analyst",
        company_name="Northwind Traders",
        apply_url="https://jobs.northwind.example/analyst",
        requirements_summary="Fictional suggestion.",
    )
    db.add(suggestion)
    db.flush()
    email = _email(
        db,
        uid="pending-choice",
        sender="talent@northwind.example",
        subject="We received your application",
        needs_review=True,
        application_id=pending.id,
        stage="applied",
        received=datetime(2026, 12, 4, tzinfo=UTC),
    )
    analysis = email.analysis
    analysis.review_candidates = (
        '{"application_ids": [], "suggestion_ids": [' + str(suggestion.id) + "]}"
    )
    db.commit()

    listed = client.get("/api/v1/emails", params={"classification": "Needs review"})
    assert listed.status_code == 200
    assert listed.json()["total"] == 1
    assert listed.json()["items"][0]["id"] == email.id
    assert listed.json()["items"][0]["application_id"] == pending.id
    assert client.get("/api/v1/emails/review-count").json() == {"count": 1}


def test_review_count_matches_unlinked_pages(client, db):
    company = _company(db, "Northwind Traders")
    application = _application(db, company, "Logistics Coordinator")
    for index in range(3):
        _email(
            db,
            uid=f"linked-{index}",
            sender=f"talent{index}@contoso.example",
            subject=f"Linked note {index}",
            needs_review=True,
            application_id=application.id,
            received=datetime(2026, 12, 9, index, tzinfo=UTC),
        )
    for index in range(2):
        _email(
            db,
            uid=f"open-{index}",
            sender=f"recruiting{index}@northwind.example",
            subject=f"Open note {index}",
            needs_review=True,
            received=datetime(2026, 12, 1, index, tzinfo=UTC),
        )
    db.commit()

    first = client.get(
        "/api/v1/emails",
        params={"classification": "Needs review", "limit": 1, "offset": 0},
    )
    second = client.get(
        "/api/v1/emails",
        params={"classification": "Needs review", "limit": 1, "offset": 1},
    )
    assert first.json()["total"] == 2
    assert second.json()["total"] == 2
    assert first.json()["items"][0]["application_id"] is None
    assert second.json()["items"][0]["application_id"] is None
    assert first.json()["items"][0]["id"] != second.json()["items"][0]["id"]
    assert client.get("/api/v1/emails/review-count").json() == {"count": 2}
    assert client.get("/api/v1/emails").json()["total"] == 5


def test_other_email_filters_are_unchanged(client, db):
    company = _company(db, "Fabrikam Inc")
    application = _application(db, company, "Program Manager")
    _email(
        db,
        uid="ack",
        sender="jobs@fabrikam.example",
        subject="Application received",
        needs_review=False,
        application_id=application.id,
        stage="applied",
    )
    _email(
        db,
        uid="still-open",
        sender="recruiting@northwind.example",
        subject="Please match this",
        needs_review=True,
    )
    _email(
        db,
        uid="linked-open",
        sender="talent@contoso.example",
        subject="Contoso interview already linked",
        needs_review=True,
        application_id=application.id,
        stage="interview",
    )
    db.commit()

    acknowledgement = client.get("/api/v1/emails", params={"classification": "Acknowledgement"})
    assert acknowledgement.json()["total"] == 1
    review = client.get("/api/v1/emails", params={"classification": "Needs review"})
    assert review.json()["total"] == 1
    assert review.json()["items"][0]["subject"] == "Please match this"
    searched = client.get(
        "/api/v1/emails",
        params={"classification": "Needs review", "q": "contoso"},
    )
    assert searched.json()["total"] == 0
    all_contoso = client.get("/api/v1/emails", params={"q": "contoso"})
    assert all_contoso.json()["total"] == 1
    assert all_contoso.json()["items"][0]["application_id"] == application.id
