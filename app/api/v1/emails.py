import json
from datetime import UTC, datetime
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel
from sqlalchemy.orm import Session, joinedload
from starlette.requests import Request

from app.auth.dependencies import AdminUser, CurrentUser, ReaderUser, get_db
from app.db.models import Email, EmailAnalysis
from app.db.repositories.analysis_repo import AnalysisRepository
from app.db.repositories.application_repo import ApplicationRepository
from app.db.repositories.company_repo import CompanyRepository
from app.email_client.application_signals import infer_stage, stage_rank
from app.llm.base import EmailClassification
from app.llm.normalization import canonicalize_stage
from app.middleware.rate_limit import EXPENSIVE_LIMIT, limiter
from app.services.application_matcher import (
    UNKNOWN_COMPANY,
    UNKNOWN_POSITION,
    apply_link_review,
    link_application_email,
)

router = APIRouter()


DbDep = Annotated[Session, Depends(get_db)]
DEFAULT_STAGE = "applied"
_SPECIFIC_PROMOTE_STAGES = {"rejected", "interview", "offer", "assessment", "other"}


class EmailPromoteRequest(BaseModel):
    company_name: str | None = None
    position: str | None = None
    stage: str | None = None


class EmailLinkRequest(BaseModel):
    application_id: int


def _requested_promote_stage(body: EmailPromoteRequest) -> str | None:
    if "stage" not in body.model_fields_set:
        return None
    raw = (body.stage or "").strip()
    if not raw:
        return None
    return canonicalize_stage(raw) or raw[:50]


def _promote_stage(email: Email, analysis: EmailAnalysis | None, body: EmailPromoteRequest) -> str:
    """Pick the stage a promoted email should record.

    The emails list does not include the body, and the promote form defaults
    to ``applied``. A real rejection, interview, assessment, or offer in the
    subject or body replaces that default. An explicit other stage still wins.
    """
    requested = _requested_promote_stage(body)
    if requested in _SPECIFIC_PROMOTE_STAGES:
        return requested
    text_stage = infer_stage(email.subject, email.body)
    if text_stage in _SPECIFIC_PROMOTE_STAGES:
        return text_stage
    if requested:
        return requested
    detected = canonicalize_stage(analysis.detected_stage) if analysis else None
    if detected:
        return detected
    if text_stage:
        return text_stage
    return DEFAULT_STAGE


def _as_utc_naive(value: datetime) -> datetime:
    if value.tzinfo is None or value.tzinfo.utcoffset(value) is None:
        return value
    return value.astimezone(UTC).replace(tzinfo=None)


def _received_is_newer(received: datetime | None, last_updated: datetime | None) -> bool:
    """True when this email is strictly after the application's last update.

    A missing timestamp does not block the update. An older email does,
    including an older rejection.
    """
    if received is None or last_updated is None:
        return True
    return _as_utc_naive(received) > _as_utc_naive(last_updated)


def _merge_promoted_stage(
    *,
    current: str | None,
    chosen: str,
    created: bool,
    specific_request: bool,
    email_received: datetime | None = None,
    last_updated: datetime | None = None,
) -> str:
    """Don't walk an existing application backwards, or overwrite it from an older email."""
    if created or specific_request:
        return chosen
    current_stage = canonicalize_stage(current) or (current or DEFAULT_STAGE)
    if not _received_is_newer(email_received, last_updated):
        return current_stage
    if chosen == "rejected" or stage_rank(chosen) >= stage_rank(current_stage):
        return chosen
    return current_stage


def _review_candidates(analysis: EmailAnalysis | None) -> dict | None:
    if analysis is None:
        return None
    raw = analysis.review_candidates
    if not raw:
        return None
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    application_ids = data.get("application_ids") or []
    suggestion_ids = data.get("suggestion_ids") or []
    if not application_ids and not suggestion_ids:
        return None
    return {
        "application_ids": [int(item) for item in application_ids],
        "suggestion_ids": [int(item) for item in suggestion_ids],
    }


def flatten_email(email: Email) -> dict:
    a: EmailAnalysis | None = email.analysis
    return {
        "id": email.id,
        "message_id": email.message_id,
        "uid": email.uid,
        "sender": email.sender,
        "subject": email.subject,
        "received_date": email.received_date,
        "created_at": email.created_at,
        "is_application": a.is_application if a else None,
        "detected_company": a.detected_company if a else None,
        "detected_position": a.detected_position if a else None,
        "detected_stage": a.detected_stage if a else None,
        "confidence": a.confidence if a else None,
        "needs_review": a.needs_review if a else None,
        "application_id": a.application_id if a else None,
        "review_candidates": _review_candidates(a),
    }


@router.get("")
@limiter.limit(EXPENSIVE_LIMIT)
def list_emails(
    request: Request,
    db: DbDep,
    _user: ReaderUser,
    limit: int = Query(100, ge=1, le=1000),
    offset: int = Query(0, ge=0),
):
    total = db.query(Email).count()
    emails = (
        db.query(Email)
        .options(joinedload(Email.analysis))
        .order_by(Email.received_date.desc(), Email.id.desc())
        .limit(limit)
        .offset(offset)
        .all()
    )
    return {
        "items": [flatten_email(e) for e in emails],
        "total": total,
        "limit": limit,
        "offset": offset,
    }


@router.get("/review")
@limiter.limit(EXPENSIVE_LIMIT)
def list_emails_for_review(
    request: Request,
    db: DbDep,
    _user: CurrentUser,
    limit: int = Query(100, ge=1, le=1000),
    offset: int = Query(0, ge=0),
):
    analyses = (
        db.query(EmailAnalysis)
        .filter(EmailAnalysis.needs_review == True)  # noqa: E712
        .options(joinedload(EmailAnalysis.email))
        .order_by(EmailAnalysis.id.asc())
        .limit(limit)
        .offset(offset)
        .all()
    )
    return [flatten_email(a.email) for a in analyses]


@router.post("/{email_id}/promote")
def promote_email_to_application(
    email_id: int,
    body: EmailPromoteRequest,
    db: DbDep,
    _user: AdminUser,
):
    email = (
        db.query(Email)
        .options(joinedload(Email.analysis))
        .filter(Email.id == email_id)
        .first()
    )
    if email is None:
        raise HTTPException(status_code=404, detail="Email not found")

    analysis = email.analysis

    company_name = (
        (body.company_name or "").strip()
        or ((analysis.detected_company if analysis else "") or "").strip()
        or UNKNOWN_COMPANY
    )
    position_name = (
        (body.position or "").strip()
        or ((analysis.detected_position if analysis else "") or "").strip()
        or UNKNOWN_POSITION
    )
    stage_value = _promote_stage(email, analysis, body)

    company_repo = CompanyRepository(db)
    app_repo = ApplicationRepository(db)
    analysis_repo = AnalysisRepository(db)

    result = link_application_email(
        company_repo,
        app_repo,
        company_name,
        position_name,
        stage=stage_value,
        received=email.received_date,
    )
    application = result.application
    created = result.created

    if application is not None and stage_value:
        current_stage = application.stage
        previous_updated = application.last_updated
        merged = _merge_promoted_stage(
            current=current_stage,
            chosen=stage_value,
            created=created,
            specific_request=_requested_promote_stage(body) in _SPECIFIC_PROMOTE_STAGES,
            email_received=email.received_date,
            last_updated=previous_updated,
        )
        application.stage = merged
        # Assign last_updated ourselves. The column onupdate otherwise stamps
        # wall-clock now whenever the stage changes, and every real email is
        # then "older" than that stamp, so the next promotion cannot advance.
        if created:
            application.last_updated = _as_utc_naive(email.received_date)
        elif merged != current_stage:
            if _received_is_newer(email.received_date, previous_updated):
                application.last_updated = _as_utc_naive(email.received_date)
            elif previous_updated is not None:
                application.last_updated = _as_utc_naive(previous_updated)

    if analysis is None:
        classification = EmailClassification(
            is_application=True,
            company=company_name,
            position=position_name,
            stage=stage_value,
            confidence="low",
        )
        analysis = analysis_repo.create(
            email_id=email.id,
            classification=classification,
            model_used="manual_promotion",
            worker_run_id=None,
        )
    else:
        analysis.is_application = True
        if not analysis.detected_company:
            analysis.detected_company = company_name
        if not analysis.detected_position:
            analysis.detected_position = position_name
        detected_now = canonicalize_stage(analysis.detected_stage)
        if not analysis.detected_stage or (
            detected_now in {None, "applied", "other"} and stage_value not in {"applied", "other"}
        ):
            analysis.detected_stage = stage_value

    apply_link_review(analysis, result)
    if application is not None:
        analysis_repo.link_to_application(analysis, application.id)
    db.commit()
    if application is not None:
        db.refresh(application)
        stored_company = (
            application.company.name if application.company is not None else company_name
        )
        stored_position = application.position
        stored_stage = application.stage
        application_id = application.id
    else:
        stored_company = company_name
        stored_position = position_name
        stored_stage = stage_value
        application_id = None
    return {
        "email_id": email.id,
        "application_id": application_id,
        "created": created,
        "company_name": stored_company,
        "position": stored_position,
        "stage": stored_stage,
        "needs_review": result.needs_review,
        "review_candidates": result.candidates_payload(),
    }


@router.post("/{email_id}/link")
def link_email_to_application(
    email_id: int,
    body: EmailLinkRequest,
    db: DbDep,
    _user: AdminUser,
):
    """Attach an existing, already-classified email (correspondence, thank-you,
    automated rejection, etc.) to an existing application. Unlike ``promote``,
    this never creates an application and never touches ``is_application``,
    ``detected_*``, or the application's ``stage`` — it is purely a
    record-keeping link so the application's timeline shows every related
    email."""
    email = (
        db.query(Email)
        .options(joinedload(Email.analysis))
        .filter(Email.id == email_id)
        .first()
    )
    if email is None:
        raise HTTPException(status_code=404, detail="Email not found")

    application = ApplicationRepository(db).get_by_id(body.application_id)
    if application is None:
        raise HTTPException(status_code=404, detail="Application not found")

    analysis_repo = AnalysisRepository(db)
    analysis = email.analysis
    if analysis is None:
        classification = EmailClassification(is_application=False, confidence="manual")
        analysis = analysis_repo.create(
            email_id=email.id,
            classification=classification,
            model_used="manual_link",
            worker_run_id=None,
        )
        analysis.needs_review = False

    analysis_repo.link_to_application(analysis, application.id)
    db.commit()
    db.refresh(email)
    return flatten_email(email)


@router.post("/{email_id}/unlink")
def unlink_email_from_application(email_id: int, db: DbDep, _user: AdminUser):
    """Clear a correspondence link, correcting a mistaken ``link``/``promote``.
    Preserves the analysis's other fields — only ``application_id`` is cleared."""
    email = (
        db.query(Email)
        .options(joinedload(Email.analysis))
        .filter(Email.id == email_id)
        .first()
    )
    if email is None:
        raise HTTPException(status_code=404, detail="Email not found")
    if email.analysis is None or email.analysis.application_id is None:
        raise HTTPException(status_code=404, detail="Email is not linked to an application")

    AnalysisRepository(db).unlink_from_application(email.analysis)
    db.commit()
    db.refresh(email)
    return flatten_email(email)


@router.post("/{email_id}/dismiss")
def dismiss_email_from_review(email_id: int, db: DbDep, _user: AdminUser):
    """Clear an email's needs_review flag so it leaves the review queue."""
    email = (
        db.query(Email)
        .options(joinedload(Email.analysis))
        .filter(Email.id == email_id)
        .first()
    )
    if email is None:
        raise HTTPException(status_code=404, detail="Email not found")
    if email.analysis is None:
        raise HTTPException(status_code=404, detail="Email has no analysis to dismiss")
    email.analysis.needs_review = False
    db.commit()
    db.refresh(email)
    return flatten_email(email)
