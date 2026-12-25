"""Phase 60 — stop email linking from creating duplicate applications.

Confirmations can create. Rejections, interviews, and assessments cannot.
An unknown employer cannot. A title-less confirmation follows the 60-day
rule. The review queue is only the ambiguous leftovers.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.api.v1.emails import _merge_promoted_stage
from app.db.ensure_schema import apply_pending_title_duplicates, apply_review_candidates
from app.db.models import (
    REAL_POSITION_POSTGRES,
    Application,
    Base,
    Company,
    Email,
    EmailAnalysis,
    JobSuggestion,
)
from app.db.repositories.application_repo import ApplicationRepository, as_naive_utc
from app.db.repositories.company_repo import CompanyRepository
from app.services.application_matcher import (
    PENDING_POSITION,
    UNKNOWN_POSITION,
    link_application_email,
)
from app.services.email_service import EmailData
from app.services.name_normalization import company_is_missing, normalize_company, normalize_title
from scripts.report_duplicate_applications import duplicate_report


def test_company_and_title_keys_collapse_the_duplicate_patterns():
    assert normalize_company("Acme, Inc.") == normalize_company("Acme LLC")
    assert normalize_company("Acme Corporation") == "acme"
    assert normalize_company("Acme Co") == "acme"
    assert normalize_company("Acme Labs") == "acme labs"
    assert normalize_company("Costco") == "costco"
    assert normalize_company("Meta Platforms, Inc.") == normalize_company("Facebook")
    assert normalize_company("J.P. Morgan Chase") == "jpmorgan"
    assert company_is_missing("Greenhouse")
    assert company_is_missing("Acme via Workday") is False
    assert normalize_company("Acme via Workday") == "acme"
    assert normalize_title("Sr. Software Engineer") == normalize_title("Senior Software Engineer")
    assert normalize_title("SWE") == normalize_title("Software Engineer")
    assert normalize_title("Software Engineer", loose=True) == normalize_title(
        "Sr. Software Engineer", loose=True
    )
    assert normalize_title("Backend Engineer", loose=True) != normalize_title(
        "Software Engineer", loose=True
    )


def test_review_candidates_migration_is_idempotent_and_skips_a_missing_table():
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    apply_review_candidates(engine)
    with engine.begin() as connection:
        connection.execute(text("CREATE TABLE email_analyses (id INTEGER PRIMARY KEY)"))
    apply_review_candidates(engine)
    apply_review_candidates(engine)
    columns = {column["name"] for column in inspect(engine).get_columns("email_analyses")}
    assert "review_candidates" in columns


def _company(db, name):
    company = Company(name=name)
    db.add(company)
    db.flush()
    return company


def _application(db, company, position, **kwargs):
    application = Application(company_id=company.id, position=position, stage="applied")
    for key, value in kwargs.items():
        setattr(application, key, value)
    db.add(application)
    db.flush()
    for key, value in kwargs.items():
        setattr(application, key, value)
    return application


def _email(
    db,
    *,
    company,
    position,
    stage="applied",
    message_id,
    uid,
    received=None,
    body="Thanks",
):
    email = Email(
        message_id=message_id,
        uid=uid,
        sender="hr@example.com",
        subject="Update",
        received_date=received or datetime(2026, 6, 1, tzinfo=UTC),
        body=body,
    )
    db.add(email)
    db.flush()
    db.add(
        EmailAnalysis(
            email_id=email.id,
            is_application=True,
            detected_company=company,
            detected_position=position,
            detected_stage=stage,
            confidence="high",
            needs_review=False,
            model_used="test",
        )
    )
    db.commit()
    return email


def _promote(client, email, **extra):
    return client.post(f"/api/v1/emails/{email.id}/promote", json=extra)


def test_suffix_and_abbreviation_variants_stay_one_application(client, db):
    first = _email(
        db,
        company="Acme, Inc.",
        position="Software Engineer",
        message_id="p60-a",
        uid="6001",
        body="Thank you for applying. We received your application.",
    )
    created = _promote(client, first)
    assert created.json()["created"] is True

    for index, (company, position) in enumerate(
        (
            ("Acme LLC", "SWE"),
            ("Acme Corporation", "Sr. Software Engineer"),
            ("ACME INC", "Senior Software Engineer"),
        ),
        start=2,
    ):
        email = _email(
            db,
            company=company,
            position=position,
            stage="interview",
            message_id=f"p60-{index}",
            uid=f"600{index}",
            received=datetime(2026, 6, index, tzinfo=UTC),
            body="We would like to schedule an interview.",
        )
        linked = _promote(client, email)
        assert linked.json()["created"] is False
        assert linked.json()["application_id"] == created.json()["application_id"]
        assert linked.json()["needs_review"] is False

    db.expire_all()
    assert db.query(Application).count() == 1
    assert db.query(Company).count() == 1
    stored = db.query(Application).one()
    assert stored.company.name == "Acme, Inc."
    assert stored.position == "Software Engineer"
    assert stored.stage == "interview"


def test_rejection_interview_assessment_and_ats_do_not_create(client, db):
    before = db.query(Application).count()
    cases = (
        ("rejected", "Acme", "Engineer", "We will not be moving forward."),
        ("interview", "Beta", "Designer", "We would like to schedule an interview."),
        ("assessment", "Gamma", "Analyst", "Please complete this coding assessment."),
        ("offer", "Delta", "Manager", "We are pleased to extend an offer."),
        ("applied", "Greenhouse", "Engineer", "Thank you for applying."),
        ("applied", "Unknown Company", "Engineer", "Thank you for applying."),
    )
    for index, (stage, company, position, body) in enumerate(cases):
        email = _email(
            db,
            company=company,
            position=position,
            stage=stage,
            message_id=f"p60-nocreate-{index}",
            uid=f"610{index}",
            body=body,
        )
        resp = _promote(client, email)
        assert resp.status_code == 200
        assert resp.json()["created"] is False
        assert resp.json()["application_id"] is None
        assert resp.json()["needs_review"] is True
    assert db.query(Application).count() == before


def test_titleless_confirmation_links_one_open_app_and_reviews_several(client, db):
    company = _company(db, "Acme")
    only = _application(db, company, "Engineer")
    db.commit()
    one = _email(
        db,
        company="Acme Inc",
        position="   ",
        message_id="p60-one",
        uid="6201",
        body="Thank you for applying. We received your application.",
    )
    linked = _promote(client, one)
    assert linked.json()["created"] is False
    assert linked.json()["application_id"] == only.id
    assert linked.json()["needs_review"] is False

    other = _application(db, company, "Designer")
    db.commit()
    several = _email(
        db,
        company="Acme",
        position="",
        message_id="p60-several",
        uid="6202",
        body="Thank you for applying. We received your application.",
    )
    waiting = _promote(client, several)
    assert waiting.json()["created"] is False
    assert waiting.json()["application_id"] is None
    assert set(waiting.json()["review_candidates"]["application_ids"]) == {only.id, other.id}
    db.expire_all()
    assert db.query(Application).count() == 2


def test_titleless_confirmation_with_no_open_app_is_pending(client, db):
    company = _company(db, "Acme")
    old = _application(
        db,
        company,
        "Engineer",
        applied_date=datetime(2020, 1, 1),
        last_updated=datetime(2020, 1, 1),
    )
    db.commit()
    email = _email(
        db,
        company="Acme",
        position=None,
        message_id="p60-pending",
        uid="6203",
        received=datetime(2026, 8, 1, tzinfo=UTC),
        body="Thank you for applying. We received your application.",
    )
    created = _promote(client, email)
    assert created.json()["created"] is True
    assert created.json()["needs_review"] is False
    assert created.json()["position"] == PENDING_POSITION
    assert created.json()["application_id"] != old.id
    db.expire_all()
    assert db.get(Application, old.id).position == "Engineer"


def test_one_suggestion_fills_a_pending_title_and_several_stay_blank(client, db):
    db.add(
        JobSuggestion(
            title="Backend Engineer",
            company_name="Acme LLC",
            pay="$10",
            requirements_summary="Python",
            apply_url="https://acme.example/backend",
        )
    )
    db.commit()
    email = _email(
        db,
        company="Acme",
        position="",
        message_id="p60-suggest",
        uid="6301",
        body="Thank you for applying. We received your application.",
    )
    filled = _promote(client, email)
    assert filled.json()["created"] is True
    assert filled.json()["position"] == "Backend Engineer"
    assert filled.json()["needs_review"] is False
    db.expire_all()
    stored = db.query(Application).one()
    assert stored.position == "Backend Engineer"
    assert "https://acme.example/backend" in (stored.notes or "")

    db.add(
        JobSuggestion(
            title="Data Scientist",
            company_name="Beta",
            requirements_summary="SQL",
            apply_url="https://beta.example/data",
        )
    )
    db.add(
        JobSuggestion(
            title="Product Manager",
            company_name="Beta Inc",
            requirements_summary="Roadmaps",
            apply_url="https://beta.example/pm",
        )
    )
    db.commit()
    ambiguous = _email(
        db,
        company="Beta",
        position="",
        message_id="p60-suggest-many",
        uid="6302",
        body="Thank you for applying. We received your application.",
    )
    waiting = _promote(client, ambiguous)
    assert waiting.json()["created"] is True
    assert waiting.json()["position"] == PENDING_POSITION
    assert waiting.json()["needs_review"] is True
    assert len(waiting.json()["review_candidates"]["suggestion_ids"]) == 2
    db.expire_all()
    pending = db.query(Application).filter(Application.position == PENDING_POSITION).one()
    assert pending.position == PENDING_POSITION

    queued = client.get("/api/v1/emails", params={"classification": "Needs review"})
    assert queued.status_code == 200
    assert [item["id"] for item in queued.json()["items"]] == [ambiguous.id]
    suggestion_ids = queued.json()["items"][0]["review_candidates"]["suggestion_ids"]
    chosen = suggestion_ids[0]
    linked = client.post(
        f"/api/v1/emails/{ambiguous.id}/link",
        json={"suggestion_id": chosen},
    )
    assert linked.status_code == 200
    assert linked.json()["needs_review"] is False
    assert linked.json()["application_id"] == pending.id
    db.expire_all()
    stored = db.get(Application, pending.id)
    assert stored is not None
    assert stored.position != PENDING_POSITION
    assert stored.notes
    assert db.query(Application).filter(Application.position == PENDING_POSITION).count() == 0


def test_choosing_an_existing_title_drops_the_pending_placeholder(client, db):
    company = _company(db, "Beta")
    existing = _application(
        db,
        company,
        "Data Scientist",
        applied_date=datetime(2020, 1, 1),
        last_updated=datetime(2020, 1, 1),
    )
    suggestion = JobSuggestion(
        title="Data Scientist",
        company_name="Beta",
        requirements_summary="SQL",
        apply_url="https://beta.example/data",
    )
    other = JobSuggestion(
        title="Product Manager",
        company_name="Beta",
        requirements_summary="Roadmaps",
        apply_url="https://beta.example/pm",
    )
    db.add_all([suggestion, other])
    db.commit()
    email = _email(
        db,
        company="Beta",
        position="",
        message_id="p60-existing-title",
        uid="6303",
        body="Thank you for applying. We received your application.",
    )
    waiting = _promote(client, email)
    assert waiting.json()["created"] is True
    assert waiting.json()["position"] == PENDING_POSITION
    pending_id = waiting.json()["application_id"]
    assert pending_id != existing.id
    linked = client.post(
        f"/api/v1/emails/{email.id}/link",
        json={"suggestion_id": suggestion.id},
    )
    assert linked.status_code == 200
    assert linked.json()["application_id"] == existing.id
    assert linked.json()["needs_review"] is False
    db.expire_all()
    assert db.get(Application, pending_id) is None
    assert db.query(Application).count() == 1
    assert db.get(EmailAnalysis, db.query(EmailAnalysis).one().id).application_id == existing.id


def test_later_email_fills_the_one_pending_title(client, db):
    first = _email(
        db,
        company="Acme",
        position="",
        message_id="p60-blank",
        uid="6401",
        body="Thank you for applying. We received your application.",
    )
    created = _promote(client, first)
    assert created.json()["position"] == PENDING_POSITION
    later = _email(
        db,
        company="Acme, Inc.",
        position="Data Scientist",
        message_id="p60-later",
        uid="6402",
        received=datetime(2026, 7, 1, tzinfo=UTC),
        body="Thank you for applying. We received your application.",
    )
    filled = _promote(client, later)
    assert filled.json()["created"] is False
    assert filled.json()["application_id"] == created.json()["application_id"]
    db.expire_all()
    assert db.query(Application).count() == 1
    assert db.query(Application).one().position == "Data Scientist"


def test_filling_a_pending_title_does_not_hide_a_later_rejection(client, db):
    """Renaming Pending title must not stamp last_updated to wall-clock now.

    The column onupdate does that whenever position changes and last_updated
    is left out of the UPDATE. A rejection that arrived before the check then
    looks older than the stamp, and the job stays applied.
    """
    first = _email(
        db,
        company="Acme",
        position="",
        message_id="p60-clock-blank",
        uid="6410",
        received=datetime(2026, 1, 1, tzinfo=UTC),
        body="Thank you for applying. We received your application.",
    )
    created = _promote(client, first)
    assert created.json()["position"] == PENDING_POSITION
    named = _email(
        db,
        company="Acme",
        position="Data Scientist",
        message_id="p60-clock-title",
        uid="6411",
        received=datetime(2026, 2, 1, tzinfo=UTC),
        body="Thank you for applying. We received your application.",
    )
    filled = _promote(client, named)
    assert filled.status_code == 200
    assert filled.json()["created"] is False
    assert filled.json()["stage"] == "applied"
    db.expire_all()
    stored = db.get(Application, created.json()["application_id"])
    assert stored.position == "Data Scientist"
    assert as_naive_utc(stored.last_updated) == datetime(2026, 1, 1)

    rejection = _email(
        db,
        company="Acme",
        position="Data Scientist",
        message_id="p60-clock-reject",
        uid="6412",
        received=datetime(2026, 3, 15, tzinfo=UTC),
        body=(
            "We regret to inform you that we will not be moving forward "
            "with your application."
        ),
    )
    rejected = _promote(client, rejection)
    assert rejected.status_code == 200
    assert rejected.json()["stage"] == "rejected"
    db.expire_all()
    stored = db.get(Application, stored.id)
    assert stored.stage == "rejected"


def test_worker_title_fill_without_a_stage_still_accepts_a_rejection(db):
    company = _company(db, "Acme")
    pending = _application(
        db,
        company,
        PENDING_POSITION,
        applied_date=datetime(2026, 1, 1),
        last_updated=datetime(2026, 1, 1),
    )
    db.commit()
    repo = ApplicationRepository(db)
    result = link_application_email(
        CompanyRepository(db),
        repo,
        "Acme",
        "Data Scientist",
        stage=None,
        received=datetime(2026, 2, 1),
    )
    assert result.application.id == pending.id
    repo.update_stage(result.application, None, datetime(2026, 2, 1))
    db.commit()
    db.expire_all()
    stored = db.get(Application, pending.id)
    assert stored.position == "Data Scientist"
    assert stored.stage == "applied"
    assert as_naive_utc(stored.last_updated) == datetime(2026, 1, 1)

    repo.update_stage(stored, "rejected", datetime(2026, 3, 15))
    db.commit()
    db.expire_all()
    stored = db.get(Application, pending.id)
    assert stored.stage == "rejected"
    assert as_naive_utc(stored.last_updated) == datetime(2026, 3, 15)


def test_rejected_pending_title_does_not_swallow_a_new_confirmation(client, db):
    """A titled confirmation after a rejected blank is a new application.

    The blank stays rejected, and a newer confirmation cannot move that
    stage, so renaming it would store the new role as a rejection.
    """
    company = _company(db, "Acme")
    pending = _application(
        db,
        company,
        PENDING_POSITION,
        stage="rejected",
        applied_date=datetime(2026, 1, 1),
        last_updated=datetime(2026, 1, 2),
    )
    db.commit()
    email = _email(
        db,
        company="Acme",
        position="Data Scientist",
        message_id="p60-rejected-pending-new",
        uid="6420",
        received=datetime(2026, 6, 1, tzinfo=UTC),
        body="Thank you for applying. We received your application.",
    )
    created = _promote(client, email)
    assert created.status_code == 200
    body = created.json()
    assert body["created"] is True
    assert body["application_id"] != pending.id
    assert body["position"] == "Data Scientist"
    assert body["stage"] == "applied"
    assert body["needs_review"] is False
    db.expire_all()
    assert db.query(Application).count() == 2
    stored_pending = db.get(Application, pending.id)
    assert stored_pending.position == PENDING_POSITION
    assert stored_pending.stage == "rejected"
    new = db.get(Application, body["application_id"])
    assert new.position == "Data Scientist"
    assert new.stage == "applied"


def test_titleless_confirmation_does_not_reuse_a_rejected_pending_title(client, db):
    """A confirmation that still has no title must not join a rejected blank.

    Stage updates cannot leave rejected, so the new role would be stored as
    a rejection. Another Pending title is created instead.
    """
    company = _company(db, "Acme")
    pending = _application(
        db,
        company,
        PENDING_POSITION,
        stage="rejected",
        applied_date=datetime(2026, 1, 1),
        last_updated=datetime(2026, 1, 2),
    )
    db.commit()
    email = _email(
        db,
        company="Acme",
        position="",
        message_id="p60-rejected-pending-untitled",
        uid="6425",
        received=datetime(2026, 6, 5, tzinfo=UTC),
        body="Thank you for applying. We received your application.",
    )
    created = _promote(client, email)
    assert created.status_code == 200
    body = created.json()
    assert body["created"] is True
    assert body["application_id"] != pending.id
    assert body["needs_review"] is False
    assert body["position"] == PENDING_POSITION
    assert body["stage"] == "applied"
    db.expire_all()
    assert db.query(Application).count() == 2
    stored_pending = db.get(Application, pending.id)
    assert stored_pending.position == PENDING_POSITION
    assert stored_pending.stage == "rejected"
    new = db.get(Application, body["application_id"])
    assert new.position == PENDING_POSITION
    assert new.stage == "applied"


def test_titleless_confirmation_links_to_the_open_pending_title_in_window(client, db):
    """A later title-less confirmation joins the open blank inside 60 days."""
    company = _company(db, "Acme")
    rejected = _application(
        db,
        company,
        PENDING_POSITION,
        stage="rejected",
        applied_date=datetime(2026, 1, 1),
        last_updated=datetime(2026, 1, 2),
    )
    open_blank = _application(
        db,
        company,
        PENDING_POSITION,
        stage="applied",
        applied_date=datetime(2026, 5, 20),
        last_updated=datetime(2026, 5, 21),
    )
    db.commit()
    email = _email(
        db,
        company="Acme",
        position="",
        message_id="p60-open-pending-in-window",
        uid="6426",
        received=datetime(2026, 6, 5, tzinfo=UTC),
        body="Thank you for applying. We received your application.",
    )
    linked = _promote(client, email)
    assert linked.status_code == 200
    body = linked.json()
    assert body["created"] is False
    assert body["application_id"] == open_blank.id
    assert body["needs_review"] is False
    assert body["position"] == PENDING_POSITION
    assert body["stage"] == "applied"
    db.expire_all()
    assert db.query(Application).count() == 2
    assert db.get(Application, rejected.id).stage == "rejected"
    assert db.get(Application, open_blank.id).position == PENDING_POSITION


def test_titleless_confirmation_reuses_an_open_pending_title_outside_the_window(client, db):
    """An open Pending title is reused even when it is older than 60 days."""
    company = _company(db, "Acme")
    rejected = _application(
        db,
        company,
        PENDING_POSITION,
        stage="rejected",
        applied_date=datetime(2025, 6, 1),
        last_updated=datetime(2025, 6, 2),
    )
    open_blank = _application(
        db,
        company,
        PENDING_POSITION,
        stage="applied",
        applied_date=datetime(2026, 1, 10),
        last_updated=datetime(2026, 1, 11),
    )
    db.commit()
    email = _email(
        db,
        company="Acme",
        position="",
        message_id="p60-open-pending-outside-window",
        uid="6427",
        received=datetime(2026, 6, 5, tzinfo=UTC),
        body="Thank you for applying. We received your application.",
    )
    linked = _promote(client, email)
    assert linked.status_code == 200
    body = linked.json()
    assert body["created"] is False
    assert body["application_id"] == open_blank.id
    assert body["needs_review"] is False
    assert body["position"] == PENDING_POSITION
    assert body["stage"] == "applied"
    db.expire_all()
    assert db.query(Application).count() == 2
    stored_open = db.get(Application, open_blank.id)
    assert stored_open.position == PENDING_POSITION
    assert stored_open.stage == "applied"
    assert db.get(Application, rejected.id).stage == "rejected"


def test_titled_follow_up_reviews_both_pending_titles(client, db):
    """A named role does not pick between two Pending title rows."""
    company = _company(db, "Acme")
    rejected = _application(
        db,
        company,
        PENDING_POSITION,
        stage="rejected",
        applied_date=datetime(2026, 1, 1),
        last_updated=datetime(2026, 1, 2),
    )
    open_blank = _application(
        db,
        company,
        PENDING_POSITION,
        stage="applied",
        applied_date=datetime(2026, 5, 1),
        last_updated=datetime(2026, 5, 2),
    )
    db.commit()
    email = _email(
        db,
        company="Acme",
        position="Data Scientist",
        message_id="p60-two-pending-titles",
        uid="6428",
        received=datetime(2026, 6, 5, tzinfo=UTC),
        body="Thank you for applying. We received your application.",
    )
    waiting = _promote(client, email)
    assert waiting.status_code == 200
    body = waiting.json()
    assert body["created"] is False
    assert body["application_id"] is None
    assert body["needs_review"] is True
    assert set(body["review_candidates"]["application_ids"]) == {rejected.id, open_blank.id}
    db.expire_all()
    assert db.query(Application).count() == 2
    stored_rejected = db.get(Application, rejected.id)
    stored_open = db.get(Application, open_blank.id)
    assert stored_rejected.position == PENDING_POSITION
    assert stored_rejected.stage == "rejected"
    assert stored_open.position == PENDING_POSITION
    assert stored_open.stage == "applied"


def test_unknown_position_input_creates_a_pending_title(db):
    """The worker passes Unknown Position when the email names no job.

    That string is still a missing title, so the stored row is Pending title.
    """
    company = _company(db, "Acme")
    pending = _application(
        db,
        company,
        PENDING_POSITION,
        stage="rejected",
        applied_date=datetime(2026, 1, 1),
        last_updated=datetime(2026, 1, 2),
    )
    db.commit()
    result = link_application_email(
        CompanyRepository(db),
        ApplicationRepository(db),
        "Acme",
        UNKNOWN_POSITION,
        stage="applied",
        received=datetime(2026, 6, 5),
    )
    assert result.created is True
    assert result.needs_review is False
    assert result.application is not None
    assert result.application.id != pending.id
    assert result.application.position == PENDING_POSITION
    assert result.application.stage == "applied"
    db.expire_all()
    assert db.query(Application).count() == 2
    assert db.get(Application, pending.id).stage == "rejected"


def test_notes_edit_on_a_second_pending_title_is_not_a_conflict(client, db):
    company = _company(db, "Acme")
    _application(
        db,
        company,
        PENDING_POSITION,
        stage="rejected",
        applied_date=datetime(2026, 1, 1),
        last_updated=datetime(2026, 1, 2),
    )
    open_blank = _application(
        db,
        company,
        PENDING_POSITION,
        stage="applied",
        applied_date=datetime(2026, 5, 1),
        last_updated=datetime(2026, 5, 2),
    )
    db.commit()
    updated = client.put(
        f"/api/v1/applications/{open_blank.id}",
        json={"notes": "second role"},
    )
    assert updated.status_code == 200
    assert updated.json()["notes"] == "second role"
    assert updated.json()["position"] == PENDING_POSITION


def test_real_title_stays_unique_per_company(db):
    company = _company(db, "Acme")
    _application(db, company, "Data Scientist")
    db.commit()
    db.add(Application(company_id=company.id, position="Data Scientist", stage="applied"))
    with pytest.raises(IntegrityError):
        db.flush()
    db.rollback()


def _sqlite_engine():
    return create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )


def test_pending_title_migration_matches_the_postgres_predicate():
    script = (
        Path(__file__).resolve().parents[2] / "migrations" / "010_pending_title_duplicates.sql"
    ).read_text()
    assert REAL_POSITION_POSTGRES in script
    assert "DROP CONSTRAINT IF EXISTS unique_company_position" in script
    assert script.index("CREATE UNIQUE INDEX") < script.index("DROP CONSTRAINT")


def test_pending_title_migration_keeps_existing_duplicate_blanks():
    """Duplicate Pending title rows must not make the migration fail."""
    engine = _sqlite_engine()
    with engine.begin() as connection:
        connection.execute(
            text(
                "CREATE TABLE applications ("
                "id INTEGER PRIMARY KEY, "
                "company_id INTEGER NOT NULL, "
                "position VARCHAR(500) NOT NULL, "
                "stage VARCHAR(50) NOT NULL DEFAULT 'applied')"
            )
        )
        connection.execute(
            text(
                "INSERT INTO applications (company_id, position, stage) VALUES "
                "(1, 'Pending title', 'rejected'), "
                "(1, 'Pending title', 'rejected'), "
                "(1, 'Data Scientist', 'applied')"
            )
        )
    apply_pending_title_duplicates(engine)
    apply_pending_title_duplicates(engine)
    with engine.begin() as connection:
        connection.execute(
            text(
                "INSERT INTO applications (company_id, position, stage) "
                "VALUES (1, 'Pending title', 'applied')"
            )
        )
    with pytest.raises(IntegrityError):
        with engine.begin() as connection:
            connection.execute(
                text(
                    "INSERT INTO applications (company_id, position, stage) "
                    "VALUES (1, 'Data Scientist', 'applied')"
                )
            )


def test_pending_title_migration_replaces_the_full_unique_constraint():
    engine = _sqlite_engine()
    with engine.begin() as connection:
        connection.execute(
            text(
                "CREATE TABLE applications ("
                "id INTEGER PRIMARY KEY, "
                "company_id INTEGER NOT NULL, "
                "position VARCHAR(500) NOT NULL, "
                "stage VARCHAR(50) NOT NULL DEFAULT 'applied', "
                "CONSTRAINT unique_company_position UNIQUE (company_id, position))"
            )
        )
        connection.execute(
            text(
                "INSERT INTO applications (company_id, position, stage) VALUES "
                "(1, 'Pending title', 'rejected'), "
                "(1, 'pending title', 'applied'), "
                "(1, 'Data Scientist', 'applied')"
            )
        )
    apply_pending_title_duplicates(engine)
    uniques = {
        item["name"] for item in inspect(engine).get_unique_constraints("applications")
    }
    indexes = {item["name"] for item in inspect(engine).get_indexes("applications")}
    assert "unique_company_position" not in uniques
    assert "uq_company_real_position" in indexes
    with engine.begin() as connection:
        connection.execute(
            text(
                "INSERT INTO applications (company_id, position, stage) "
                "VALUES (1, 'Pending title', 'applied')"
            )
        )
    with pytest.raises(IntegrityError):
        with engine.begin() as connection:
            connection.execute(
                text(
                    "INSERT INTO applications (company_id, position, stage) "
                    "VALUES (1, 'Data Scientist', 'interview')"
                )
            )


def test_interview_does_not_rename_a_rejected_pending_title(client, db):
    company = _company(db, "Acme")
    pending = _application(
        db,
        company,
        PENDING_POSITION,
        stage="rejected",
        applied_date=datetime(2026, 1, 1),
        last_updated=datetime(2026, 1, 2),
    )
    db.commit()
    email = _email(
        db,
        company="Acme",
        position="Data Scientist",
        stage="interview",
        message_id="p60-rejected-pending-interview",
        uid="6421",
        received=datetime(2026, 6, 2, tzinfo=UTC),
        body="We would like to schedule an interview.",
    )
    waiting = _promote(client, email)
    assert waiting.status_code == 200
    body = waiting.json()
    assert body["created"] is False
    assert body["application_id"] is None
    assert body["needs_review"] is True
    db.expire_all()
    assert db.query(Application).count() == 1
    stored = db.get(Application, pending.id)
    assert stored.position == PENDING_POSITION
    assert stored.stage == "rejected"


def test_further_rejection_does_not_rename_a_rejected_pending_title(client, db):
    """Another rejection leaves an already-rejected Pending title unchanged.

    The email goes to review. A blank that is not yet rejected can still
    take the title from a rejection.
    """
    company = _company(db, "Acme")
    pending = _application(
        db,
        company,
        PENDING_POSITION,
        stage="rejected",
        applied_date=datetime(2026, 1, 1),
        last_updated=datetime(2026, 1, 2),
    )
    db.commit()
    email = _email(
        db,
        company="Acme",
        position="Data Scientist",
        stage="rejected",
        message_id="p60-rejected-pending-name",
        uid="6422",
        received=datetime(2026, 6, 3, tzinfo=UTC),
        body="We will not be moving forward with your application.",
    )
    waiting = _promote(client, email)
    assert waiting.status_code == 200
    body = waiting.json()
    assert body["created"] is False
    assert body["application_id"] is None
    assert body["needs_review"] is True
    assert body["review_candidates"]["application_ids"] == [pending.id]
    db.expire_all()
    assert db.query(Application).count() == 1
    stored = db.get(Application, pending.id)
    assert stored.position == PENDING_POSITION
    assert stored.stage == "rejected"


def test_rejection_can_still_name_a_blank_that_is_not_rejected(client, db):
    company = _company(db, "Acme")
    pending = _application(
        db,
        company,
        PENDING_POSITION,
        stage="applied",
        applied_date=datetime(2026, 1, 1),
        last_updated=datetime(2026, 1, 2),
    )
    db.commit()
    email = _email(
        db,
        company="Acme",
        position="Data Scientist",
        stage="rejected",
        message_id="p60-open-pending-reject",
        uid="6423",
        received=datetime(2026, 6, 3, tzinfo=UTC),
        body="We will not be moving forward with your application.",
    )
    named = _promote(client, email)
    assert named.status_code == 200
    body = named.json()
    assert body["created"] is False
    assert body["application_id"] == pending.id
    assert body["needs_review"] is False
    assert body["position"] == "Data Scientist"
    assert body["stage"] == "rejected"
    db.expire_all()
    assert db.query(Application).count() == 1
    stored = db.get(Application, pending.id)
    assert stored.position == "Data Scientist"
    assert stored.stage == "rejected"


def test_open_blank_is_not_filled_beside_a_rejected_blank(client, db):
    """A rejected blank plus an open blank is a review, not an auto-fill.

    Counting only after the rejected row is dropped would leave the open
    blank alone and rename it.
    """
    company = _company(db, "Acme")
    rejected = _application(
        db,
        company,
        PENDING_POSITION,
        stage="rejected",
        applied_date=datetime(2026, 1, 1),
        last_updated=datetime(2026, 1, 2),
    )
    open_blank = _application(
        db,
        company,
        UNKNOWN_POSITION,
        stage="applied",
        applied_date=datetime(2026, 5, 1),
        last_updated=datetime(2026, 5, 2),
    )
    db.commit()
    email = _email(
        db,
        company="Acme",
        position="Data Scientist",
        message_id="p60-mixed-blanks",
        uid="6424",
        received=datetime(2026, 6, 4, tzinfo=UTC),
        body="Thank you for applying. We received your application.",
    )
    waiting = _promote(client, email)
    assert waiting.status_code == 200
    body = waiting.json()
    assert body["created"] is False
    assert body["application_id"] is None
    assert body["needs_review"] is True
    assert set(body["review_candidates"]["application_ids"]) == {rejected.id, open_blank.id}
    db.expire_all()
    assert db.query(Application).count() == 2
    stored_rejected = db.get(Application, rejected.id)
    assert stored_rejected.position == PENDING_POSITION
    assert stored_rejected.stage == "rejected"
    stored_open = db.get(Application, open_blank.id)
    assert stored_open.position == UNKNOWN_POSITION
    assert stored_open.stage == "applied"


def test_suggestion_rename_does_not_bump_last_updated_or_freeze_stage(client, db):
    """Choosing a suggestion renames Pending title and may write notes.

    Both assignments leave last_updated out of the UPDATE unless it is
    flagged. onupdate would then stamp wall-clock now, and a rejection
    already in the inbox looks older than that stamp, so the stage stays
    applied.
    """
    data_scientist = JobSuggestion(
        title="Data Scientist",
        company_name="Gamma",
        requirements_summary="SQL",
        apply_url="https://gamma.example/data",
    )
    product = JobSuggestion(
        title="Product Manager",
        company_name="Gamma",
        requirements_summary="Roadmaps",
        apply_url="https://gamma.example/pm",
    )
    db.add_all([data_scientist, product])
    db.commit()
    email = _email(
        db,
        company="Gamma",
        position="",
        message_id="p60-suggest-clock",
        uid="6430",
        received=datetime(2026, 1, 1, tzinfo=UTC),
        body="Thank you for applying. We received your application.",
    )
    waiting = _promote(client, email)
    assert waiting.status_code == 200
    assert waiting.json()["created"] is True
    assert waiting.json()["position"] == PENDING_POSITION
    assert waiting.json()["needs_review"] is True
    assert data_scientist.id in waiting.json()["review_candidates"]["suggestion_ids"]
    application_id = waiting.json()["application_id"]

    linked = client.post(
        f"/api/v1/emails/{email.id}/link",
        json={"suggestion_id": data_scientist.id},
    )
    assert linked.status_code == 200
    assert linked.json()["needs_review"] is False
    assert linked.json()["application_id"] == application_id
    db.expire_all()
    stored = db.get(Application, application_id)
    assert stored.position == "Data Scientist"
    assert "https://gamma.example/data" in (stored.notes or "")
    assert stored.stage == "applied"
    assert as_naive_utc(stored.last_updated) == datetime(2026, 1, 1)

    rejection = _email(
        db,
        company="Gamma",
        position="Data Scientist",
        message_id="p60-suggest-reject",
        uid="6431",
        received=datetime(2026, 3, 15, tzinfo=UTC),
        body=(
            "We regret to inform you that we will not be moving forward "
            "with your application."
        ),
    )
    rejected = _promote(client, rejection)
    assert rejected.status_code == 200
    assert rejected.json()["stage"] == "rejected"
    assert rejected.json()["application_id"] == application_id
    db.expire_all()
    stored = db.get(Application, application_id)
    assert stored.stage == "rejected"
    assert as_naive_utc(stored.last_updated) == datetime(2026, 3, 15)


def test_finder_apply_url_is_reused_instead_of_a_second_row(client, db):
    company = _company(db, "Acme")
    applied = _application(
        db,
        company,
        "Data Analyst",
        notes="https://acme.example/analyst",
        applied_date=datetime(2020, 1, 1),
        last_updated=datetime(2020, 1, 1),
    )
    db.commit()
    email = _email(
        db,
        company="Acme",
        position="",
        message_id="p60-finder",
        uid="6501",
        received=datetime(2026, 8, 1, tzinfo=UTC),
        body="Thank you for applying. We received your application.",
    )
    linked = _promote(client, email)
    assert linked.json()["created"] is False
    assert linked.json()["application_id"] == applied.id
    assert linked.json()["needs_review"] is False
    db.expire_all()
    assert db.query(Application).count() == 1
    assert db.get(Application, applied.id).notes.startswith("https://acme.example/analyst")


def _memory_session():
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(bind=engine)
    return sessionmaker(bind=engine)


def _application_email(**kwargs):
    email = EmailData(
        message_id=kwargs["message_id"],
        uid=kwargs["uid"],
        sender="hr@example.com",
        subject="Update",
        date=kwargs["when"],
        body=kwargs["body"],
    )
    email.is_application = kwargs.get("is_application", True)
    email.company = kwargs.get("company")
    email.position = kwargs.get("position")
    email.stage = kwargs.get("stage")
    email.confidence = kwargs.get("confidence", "high")
    return email


def test_review_queue_stays_small_on_a_realistic_batch(monkeypatch):
    Session = _memory_session()
    seed = Session()
    acme = Company(name="Acme")
    gamma = Company(name="Gamma")
    seed.add_all([acme, gamma])
    seed.flush()
    seed.add_all(
        [
            Application(company_id=acme.id, position="Engineer", stage="applied"),
            Application(company_id=gamma.id, position="Engineer", stage="applied"),
            Application(company_id=gamma.id, position="Designer", stage="applied"),
        ]
    )
    seed.commit()
    seed.close()

    import app.worker as worker_module

    emails = [
        _application_email(
            message_id="<clear@test>",
            uid="1",
            company="Acme, Inc.",
            position="Sr. Engineer",
            stage="applied",
            when=datetime(2026, 6, 1, tzinfo=UTC),
            body="Thank you for applying.",
            confidence="low",
        ),
        _application_email(
            message_id="<reject@test>",
            uid="2",
            company="Acme",
            position="Engineer",
            stage="rejected",
            when=datetime(2026, 6, 2, tzinfo=UTC),
            body="We will not be moving forward.",
        ),
        _application_email(
            message_id="<new@test>",
            uid="3",
            company="NewCo",
            position="Analyst",
            stage="applied",
            when=datetime(2026, 6, 3, tzinfo=UTC),
            body="Thank you for applying. We received your application.",
        ),
        _application_email(
            message_id="<solo-reject@test>",
            uid="4",
            company="Solo",
            position="Manager",
            stage="rejected",
            when=datetime(2026, 6, 4, tzinfo=UTC),
            body="We will not be moving forward.",
        ),
        _application_email(
            message_id="<solo-interview@test>",
            uid="5",
            company="Solo",
            position="Manager",
            stage="interview",
            when=datetime(2026, 6, 5, tzinfo=UTC),
            body="We would like to schedule an interview.",
        ),
        _application_email(
            message_id="<solo-assessment@test>",
            uid="6",
            company="Solo",
            position="Manager",
            stage="assessment",
            when=datetime(2026, 6, 6, tzinfo=UTC),
            body="Please complete this assessment.",
        ),
        _application_email(
            message_id="<gamma@test>",
            uid="7",
            company="Gamma",
            position="",
            stage="applied",
            when=datetime(2026, 6, 7, tzinfo=UTC),
            body="Thank you for applying. We received your application.",
        ),
        _application_email(
            message_id="<ats@test>",
            uid="8",
            company="Lever",
            position="Engineer",
            stage="applied",
            when=datetime(2026, 6, 8, tzinfo=UTC),
            body="Thank you for applying.",
        ),
        _application_email(
            message_id="<news@test>",
            uid="9",
            company=None,
            position=None,
            stage=None,
            when=datetime(2026, 6, 9, tzinfo=UTC),
            body="Jobs you might like",
            is_application=False,
            confidence="low",
        ),
    ]

    def _settings():
        return SimpleNamespace(
            llm_provider="ollama",
            groq_api_key=None,
            email_limit=20,
            max_emails_per_run=50,
            stale_run_ttl_minutes=1440,
            imap_timeout_seconds=30,
            safe_summary=lambda: "test",
        )

    class _Processor:
        def __init__(self, classifier):  # noqa: ANN001
            self.email_list = list(emails)
            self.application_emails = [item for item in emails if item.is_application]

        def fetch_emails(self, limit, since_uid=1, from_date=None, to_date=None):  # noqa: ANN001
            return self.email_list

        def analyze_emails(self):
            return self.application_emails

        def get_high_confidence(self):
            return []

        def get_needs_review(self):
            return []

    monkeypatch.setattr(worker_module, "get_settings", _settings)
    monkeypatch.setattr(worker_module, "SessionLocal", Session)
    monkeypatch.setattr(worker_module.models.Base.metadata, "create_all", lambda bind: None)
    monkeypatch.setattr(
        worker_module, "build_classifier", lambda settings: SimpleNamespace(model_name="test")
    )
    monkeypatch.setattr(worker_module, "EmailProcessor", _Processor)
    monkeypatch.setattr(worker_module, "_resolve_uid_cursor", lambda last_uid, timeout: 0)
    assert worker_module.run() == 0

    check = Session()
    try:
        reviews = check.query(EmailAnalysis).filter(EmailAnalysis.needs_review.is_(True)).all()
        assert len(reviews) == 5
        assert check.query(EmailAnalysis).count() == 9
        assert check.query(Application).count() == 4
        gamma_review = next(row for row in reviews if row.detected_company == "Gamma")
        payload = json.loads(gamma_review.review_candidates)
        assert len(payload["application_ids"]) == 2
        acme = (
            check.query(EmailAnalysis)
            .filter(EmailAnalysis.detected_company == "Acme, Inc.")
            .one()
        )
        assert acme.needs_review is False
        assert acme.confidence == "low"
        assert acme.application_id is not None
    finally:
        check.close()


def test_duplicate_report_counts_groups_and_does_not_write(db):
    acme = _company(db, "Acme, Inc.")
    _application(db, acme, "Software Engineer")
    other = _company(db, "Acme LLC")
    _application(db, other, "Sr. Software Engineer")
    _application(db, other, "SWE")
    beta = _company(db, "Beta")
    _application(db, beta, "Analyst")
    db.commit()
    before = db.query(Application).count()

    report = duplicate_report(db)

    assert report["applications"] == 4
    assert report["strict_duplicate_groups"] == 1
    assert report["strict_extra_rows"] == 1
    assert report["loose_duplicate_groups"] == 1
    assert report["loose_extra_rows"] == 2
    assert db.query(Application).count() == before
    db.expire_all()
    assert db.query(Application).count() == before


def test_linker_does_not_create_outside_a_confirmation(db):
    company_repo = CompanyRepository(db)
    app_repo = ApplicationRepository(db)
    result = link_application_email(
        company_repo,
        app_repo,
        "Initech",
        "Engineer",
        stage="rejected",
        received=datetime.now(UTC) - timedelta(days=1),
    )
    assert result.application is None
    assert result.created is False
    assert result.needs_review is True
    assert db.query(Application).count() == 0


def test_newer_confirmation_reopens_a_rejected_titled_application(client, db):
    """A second application to the same unique title must leave rejected.

    Real titles cannot insert a second row. Stage rank used to keep the
    reused row rejected, so the new confirmation and a later interview
    never showed up as progress.
    """
    company = _company(db, "Acme")
    rejected = _application(
        db,
        company,
        "Software Engineer",
        stage="rejected",
        applied_date=datetime(2026, 1, 1),
        last_updated=datetime(2026, 2, 1),
    )
    db.commit()
    confirmation = _email(
        db,
        company="Acme",
        position="Software Engineer",
        message_id="p60-reapply-confirm",
        uid="6601",
        received=datetime(2026, 6, 1, tzinfo=UTC),
        body="Thank you for applying. We received your application.",
    )
    promoted = _promote(client, confirmation)
    assert promoted.status_code == 200
    body = promoted.json()
    assert body["created"] is False
    assert body["application_id"] == rejected.id
    assert body["stage"] == "applied"
    db.expire_all()
    stored = db.get(Application, rejected.id)
    assert stored.stage == "applied"
    assert as_naive_utc(stored.last_updated) == datetime(2026, 6, 1)
    assert db.query(Application).count() == 1

    interview = _email(
        db,
        company="Acme",
        position="Software Engineer",
        stage="interview",
        message_id="p60-reapply-interview",
        uid="6602",
        received=datetime(2026, 6, 10, tzinfo=UTC),
        body="We would like to schedule an interview.",
    )
    advanced = _promote(client, interview)
    assert advanced.status_code == 200
    assert advanced.json()["stage"] == "interview"
    db.expire_all()
    stored = db.get(Application, rejected.id)
    assert stored.stage == "interview"
    assert as_naive_utc(stored.last_updated) == datetime(2026, 6, 10)


def test_older_confirmation_does_not_reopen_a_rejected_application(client, db):
    company = _company(db, "Acme")
    rejected = _application(
        db,
        company,
        "Software Engineer",
        stage="rejected",
        applied_date=datetime(2026, 1, 1),
        last_updated=datetime(2026, 3, 15),
    )
    db.commit()
    confirmation = _email(
        db,
        company="Acme",
        position="Software Engineer",
        message_id="p60-reapply-older",
        uid="6603",
        received=datetime(2026, 1, 2, tzinfo=UTC),
        body="Thank you for applying. We received your application.",
    )
    promoted = _promote(client, confirmation)
    assert promoted.status_code == 200
    assert promoted.json()["stage"] == "rejected"
    db.expire_all()
    stored = db.get(Application, rejected.id)
    assert stored.stage == "rejected"
    assert as_naive_utc(stored.last_updated) == datetime(2026, 3, 15)


def test_worker_update_stage_reopens_rejected_on_a_newer_confirmation(db):
    company = _company(db, "Acme")
    rejected = _application(
        db,
        company,
        "Software Engineer",
        stage="rejected",
        applied_date=datetime(2026, 1, 1),
        last_updated=datetime(2026, 2, 1),
    )
    db.commit()
    repo = ApplicationRepository(db)
    repo.update_stage(
        rejected,
        "applied",
        datetime(2026, 6, 1, tzinfo=UTC),
        subject="Update",
        body="Thank you for applying. We received your application.",
    )
    db.commit()
    db.expire_all()
    stored = db.get(Application, rejected.id)
    assert stored.stage == "applied"
    assert as_naive_utc(stored.last_updated) == datetime(2026, 6, 1)

    repo.update_stage(stored, "interview", datetime(2026, 6, 10, tzinfo=UTC))
    db.commit()
    db.expire_all()
    stored = db.get(Application, rejected.id)
    assert stored.stage == "interview"


def _rejected_engineer(db):
    company = _company(db, "Acme")
    rejected = _application(
        db,
        company,
        "Software Engineer",
        stage="rejected",
        applied_date=datetime(2026, 1, 1),
        last_updated=datetime(2026, 2, 1),
    )
    db.commit()
    return rejected


def test_later_interview_does_not_reopen_a_rejected_application(client, db):
    rejected = _rejected_engineer(db)
    interview = _email(
        db,
        company="Acme",
        position="Software Engineer",
        stage="interview",
        message_id="p60-reapply-late-interview",
        uid="6604",
        received=datetime(2026, 2, 3, tzinfo=UTC),
        body="We would like to schedule an interview.",
    )
    promoted = _promote(client, interview)
    assert promoted.status_code == 200
    assert promoted.json()["stage"] == "rejected"
    db.expire_all()
    stored = db.get(Application, rejected.id)
    assert stored.stage == "rejected"
    assert as_naive_utc(stored.last_updated) == datetime(2026, 2, 1)


def test_status_and_thank_you_mail_does_not_reopen_a_rejected_application(client, db):
    rejected = _rejected_engineer(db)
    cases = (
        (
            "p60-reapply-survey",
            "6605",
            "Please complete this short survey about your application status.",
        ),
        (
            "p60-reapply-interest",
            "6606",
            "Thank you for your interest in the Software Engineer role.",
        ),
        (
            "p60-reapply-status",
            "6607",
            "Following up on your application. We are still reviewing.",
        ),
        ("p60-reapply-viewed", "6608", "A recruiter viewed your application."),
        (
            "p60-reapply-thanks",
            "6609",
            "Thanks for applying. We will be in touch about next steps.",
        ),
    )
    for message_id, uid, body in cases:
        email = _email(
            db,
            company="Acme",
            position="Software Engineer",
            message_id=message_id,
            uid=uid,
            received=datetime(2026, 6, 1, tzinfo=UTC),
            body=body,
        )
        promoted = _promote(client, email)
        assert promoted.status_code == 200
        assert promoted.json()["stage"] == "rejected"
    db.expire_all()
    stored = db.get(Application, rejected.id)
    assert stored.stage == "rejected"
    assert as_naive_utc(stored.last_updated) == datetime(2026, 2, 1)


def test_same_time_confirmation_does_not_reopen_a_rejected_application(client, db):
    company = _company(db, "Acme")
    rejected = _application(
        db,
        company,
        "Software Engineer",
        stage="rejected",
        applied_date=datetime(2026, 1, 1),
        last_updated=datetime(2026, 2, 1, 12, 0, 0),
    )
    db.commit()
    confirmation = _email(
        db,
        company="Acme",
        position="Software Engineer",
        message_id="p60-reapply-same-time",
        uid="6610",
        received=datetime(2026, 2, 1, 12, 0, 0, tzinfo=UTC),
        body="Thank you for applying. We received your application.",
    )
    promoted = _promote(client, confirmation)
    assert promoted.status_code == 200
    assert promoted.json()["stage"] == "rejected"
    db.expire_all()
    stored = db.get(Application, rejected.id)
    assert stored.stage == "rejected"


def test_missing_date_does_not_reopen_a_rejected_application(db):
    rejected = _rejected_engineer(db)
    repo = ApplicationRepository(db)
    repo.update_stage(
        rejected,
        "applied",
        datetime(2026, 6, 1, tzinfo=UTC),
        subject="Update",
        body="Thank you for applying. We received your application.",
        date_missing=True,
    )
    db.commit()
    db.expire_all()
    stored = db.get(Application, rejected.id)
    assert stored.stage == "rejected"
    assert as_naive_utc(stored.last_updated) == datetime(2026, 2, 1)

    merged = _merge_promoted_stage(
        current="rejected",
        chosen="applied",
        created=False,
        specific_request=False,
        email_received=None,
        last_updated=datetime(2026, 2, 1),
        subject="Update",
        body="Thank you for applying. We received your application.",
    )
    assert merged == "rejected"


def test_later_rejection_still_wins_after_a_reopen(db):
    rejected = _rejected_engineer(db)
    repo = ApplicationRepository(db)
    repo.update_stage(
        rejected,
        "applied",
        datetime(2026, 6, 1, tzinfo=UTC),
        subject="Update",
        body="We received your application.",
    )
    repo.update_stage(rejected, "rejected", datetime(2026, 7, 1, tzinfo=UTC))
    db.commit()
    db.expire_all()
    stored = db.get(Application, rejected.id)
    assert stored.stage == "rejected"
    assert as_naive_utc(stored.last_updated) == datetime(2026, 7, 1)


def test_manual_link_does_not_reopen_a_rejected_application(client, db):
    rejected = _rejected_engineer(db)
    confirmation = _email(
        db,
        company="Acme",
        position="Software Engineer",
        message_id="p60-reapply-manual-link",
        uid="6611",
        received=datetime(2026, 6, 1, tzinfo=UTC),
        body="Thank you for applying. We received your application.",
    )
    linked = client.post(
        f"/api/v1/emails/{confirmation.id}/link",
        json={"application_id": rejected.id},
    )
    assert linked.status_code == 200
    db.expire_all()
    stored = db.get(Application, rejected.id)
    assert stored.stage == "rejected"
    assert as_naive_utc(stored.last_updated) == datetime(2026, 2, 1)


def test_later_assessment_and_offer_do_not_reopen_a_rejected_application(client, db):
    rejected = _rejected_engineer(db)
    for stage, body, message_id, uid in (
        ("assessment", "Please complete this coding assessment.", "p60-reapply-assess", "6612"),
        ("offer", "We are pleased to extend an offer.", "p60-reapply-offer", "6613"),
    ):
        email = _email(
            db,
            company="Acme",
            position="Software Engineer",
            stage=stage,
            message_id=message_id,
            uid=uid,
            received=datetime(2026, 6, 1, tzinfo=UTC),
            body=body,
        )
        promoted = _promote(client, email)
        assert promoted.status_code == 200
        assert promoted.json()["stage"] == "rejected"
    db.expire_all()
    stored = db.get(Application, rejected.id)
    assert stored.stage == "rejected"
