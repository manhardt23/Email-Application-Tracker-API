"""Dry-run reclassification counts. No email contents in the output."""

from datetime import UTC, datetime

from app.db.models import Application, Company, Email, EmailAnalysis
from app.services.review_reclass import reclassify_session
from scripts.reclassify_stored_emails import parse_args, print_counts, run

_PROMO_BODY = "Shop now. 40% off with promo code SAVE. Free shipping."
_ALERT_BODY = "Job alert: 12 new jobs near you."
_BILL_BODY = "Your student loan statement is available. Amount due is on the statement."
_INTERVIEW_BODY = "Reminder: your interview with Northwind Traders is tomorrow."
_CONFIRM_BODY = "Thank you for applying. We received your application."


def _email(session, *, sender, subject, body, **analysis):
    email = Email(
        message_id=analysis.pop("message_id"),
        uid=analysis.pop("uid"),
        sender=sender,
        subject=subject,
        body=body,
        received_date=datetime(2026, 12, 1, tzinfo=UTC),
    )
    session.add(email)
    session.flush()
    session.add(
        EmailAnalysis(
            email_id=email.id,
            is_application=analysis.get("is_application", True),
            needs_review=analysis.get("needs_review", True),
            confidence=analysis.get("confidence", "low"),
            detected_company=analysis.get("detected_company"),
            detected_position=analysis.get("detected_position"),
            detected_stage=analysis.get("detected_stage"),
            application_id=analysis.get("application_id"),
            review_candidates=analysis.get("review_candidates"),
            model_used="test",
        )
    )
    session.flush()
    return email


def test_dry_run_counts_and_does_not_write(db):
    _email(
        db,
        sender="deals@shop.example",
        subject="Weekend sale",
        body=_PROMO_BODY,
        message_id="promo",
        uid="1",
        is_application=False,
        needs_review=True,
    )
    _email(
        db,
        sender="jobs-noreply@linkedin.com",
        subject="Job alert",
        body=_ALERT_BODY,
        message_id="alert",
        uid="2",
        is_application=True,
        needs_review=True,
    )
    _email(
        db,
        sender="statements@loans.example",
        subject="Statement",
        body=_BILL_BODY,
        message_id="bill",
        uid="3",
        is_application=True,
        needs_review=False,
    )
    _email(
        db,
        sender="notifications@ashbyhq.com",
        subject="Reminder: your interview",
        body=_INTERVIEW_BODY,
        message_id="interview",
        uid="4",
        is_application=True,
        needs_review=True,
        detected_stage="interview",
        review_candidates='{"application_ids": [1], "suggestion_ids": []}',
    )
    company = Company(name="Northwind Traders")
    db.add(company)
    db.flush()
    application = Application(company_id=company.id, position="Analyst", stage="applied")
    db.add(application)
    db.flush()
    _email(
        db,
        sender="talent@northwind.example",
        subject="Application received",
        body=_CONFIRM_BODY + " Unsubscribe from this newsletter.",
        message_id="linked",
        uid="5",
        is_application=True,
        needs_review=False,
        application_id=application.id,
        detected_stage="applied",
    )
    _email(
        db,
        sender="talent@contoso.example",
        subject="We received your application",
        body=_CONFIRM_BODY,
        message_id="ack",
        uid="6",
        is_application=True,
        needs_review=False,
        detected_stage="applied",
    )
    plain = Email(
        message_id="no-analysis",
        uid="7",
        sender="person@example",
        subject="Hello",
        body="Hello there.",
        received_date=datetime(2026, 12, 1, tzinfo=UTC),
    )
    db.add(plain)
    _email(
        db,
        sender="person@example",
        subject="Notes",
        body="Here are the notes from yesterday.",
        message_id="plain-review",
        uid="8",
        is_application=False,
        needs_review=True,
    )
    db.commit()

    counts = reclassify_session(db, apply=False)
    assert counts == {
        "emails": 8,
        "unchanged": 2,
        "linked_left_alone": 1,
        "needs_review_to_not_relevant": 3,
        "application_to_not_relevant": 1,
        "kept_needs_review": 1,
    }
    db.expire_all()
    still_review = db.query(EmailAnalysis).filter(EmailAnalysis.needs_review.is_(True)).count()
    assert still_review == 4


def test_apply_moves_noise_and_keeps_the_interview(db):
    promo = _email(
        db,
        sender="deals@shop.example",
        subject="Weekend sale",
        body=_PROMO_BODY,
        message_id="promo-apply",
        uid="11",
        is_application=True,
        needs_review=True,
        review_candidates='{"application_ids": [9], "suggestion_ids": []}',
    )
    interview = _email(
        db,
        sender="noreply@webex.example",
        subject="Network Technician interview",
        body="You are invited to a Webex meeting for the Network Technician interview.",
        message_id="webex-apply",
        uid="12",
        is_application=True,
        needs_review=True,
        detected_stage="interview",
    )
    db.commit()

    counts = run(db, apply=True)
    assert counts["needs_review_to_not_relevant"] == 1
    assert counts["kept_needs_review"] == 1
    db.expire_all()
    db.refresh(promo.analysis)
    db.refresh(interview.analysis)
    assert promo.analysis.is_application is False
    assert promo.analysis.needs_review is False
    assert promo.analysis.review_candidates is None
    assert interview.analysis.needs_review is True
    assert interview.analysis.is_application is True
    assert db.query(Email).count() == 2


def test_dry_run_output_has_counts_only(capsys):
    print_counts(
        {
            "emails": 4,
            "unchanged": 1,
            "linked_left_alone": 1,
            "needs_review_to_not_relevant": 1,
            "application_to_not_relevant": 0,
            "kept_needs_review": 1,
        },
        dry_run=True,
    )
    output = capsys.readouterr().out
    assert "needs_review_to_not_relevant: 1" in output
    assert "dry_run: true" in output
    assert "subject" not in output.lower()
    assert "@" not in output


def test_parser_defaults_to_dry_run_and_apply_is_exclusive():
    assert parse_args([]).apply is False
    assert parse_args(["--dry-run"]).apply is False
    assert parse_args(["--apply"]).apply is True
