import json
from datetime import UTC, datetime
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, model_validator
from sqlalchemy.orm import Session, contains_eager, joinedload, object_session
from sqlalchemy.orm.attributes import set_committed_value
from starlette.requests import Request

from app.auth.dependencies import AdminUser, CurrentUser, ReaderUser, get_db
from app.db.models import Application, Email, EmailAnalysis, JobEvent, JobSuggestion
from app.db.repositories.analysis_repo import AnalysisRepository
from app.db.repositories.application_repo import ApplicationRepository
from app.db.repositories.company_repo import CompanyRepository
from app.email_client.application_signals import infer_stage, reopens_rejected, stage_rank
from app.llm.base import EmailClassification
from app.llm.normalization import canonicalize_stage
from app.middleware.rate_limit import EXPENSIVE_LIMIT, limiter
from app.services.application_matcher import (
    UNKNOWN_COMPANY,
    UNKNOWN_POSITION,
    application_for_suggestion,
    apply_link_review,
    link_application_email,
    title_is_missing,
)
from app.services.email_display import stored_email_text
from app.services.email_list import classification_clause, parse_classification, search_clause

router = APIRouter()


DbDep = Annotated[Session, Depends(get_db)]
DEFAULT_STAGE = "applied"
_SPECIFIC_PROMOTE_STAGES = {"rejected", "interview", "offer", "assessment", "other"}


class EmailPromoteRequest(BaseModel):
    company_name: str | None = None
    position: str | None = None
    stage: str | None = None


class EmailLinkRequest(BaseModel):
    application_id: int | None = None
    suggestion_id: int | None = None

    @model_validator(mode="after")
    def one_target(self):
        has_application = self.application_id is not None
        has_suggestion = self.suggestion_id is not None
        if has_application == has_suggestion:
            raise ValueError("Provide application_id or suggestion_id")
        return self


class NotRelevantUndoRequest(BaseModel):
    """``is_application`` is the value from before the email was marked Not relevant."""

    is_application: bool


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
    subject: str | None = None,
    body: str | None = None,
) -> str:
    """Don't walk an existing application backwards, or overwrite it from an older email."""
    if created or specific_request:
        return chosen
    current_stage = canonicalize_stage(current) or (current or DEFAULT_STAGE)
    if email_received is None and str(current_stage).lower() == "rejected":
        return current_stage
    if not _received_is_newer(email_received, last_updated):
        return current_stage
    # Real titles stay unique, so a later confirmation reuses the rejected
    # row. Rank alone would leave that row rejected after the new cycle.
    if str(current_stage).lower() == "rejected" and reopens_rejected(chosen, subject, body):
        return chosen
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


def _candidate_card(kind: str, row_id: int, company: str, title: str, applied_date) -> dict:
    return {
        "kind": kind,
        "id": row_id,
        "company": company,
        "title": title,
        "applied_date": applied_date,
    }


def _assemble_cards(payload: dict, apps: dict, suggestions: dict) -> list[dict]:
    cards = []
    for app_id in payload["application_ids"]:
        application = apps.get(int(app_id))
        if application is None:
            continue
        company = application.company.name if application.company is not None else ""
        cards.append(
            _candidate_card(
                "application",
                application.id,
                company,
                application.position,
                application.applied_date,
            )
        )
    for suggestion_id in payload["suggestion_ids"]:
        suggestion = suggestions.get(int(suggestion_id))
        if suggestion is None:
            continue
        cards.append(
            _candidate_card(
                "suggestion",
                suggestion.id,
                suggestion.company_name,
                suggestion.title,
                None,
            )
        )
    return cards


def _load_candidate_rows(session: Session, app_ids: set[int], sug_ids: set[int]):
    apps = {}
    suggestions = {}
    if app_ids:
        rows = (
            session.query(Application)
            .options(joinedload(Application.company))
            .filter(Application.id.in_(app_ids))
            .all()
        )
        apps = {row.id: row for row in rows}
    if sug_ids:
        rows = session.query(JobSuggestion).filter(JobSuggestion.id.in_(sug_ids)).all()
        suggestions = {row.id: row for row in rows}
    return apps, suggestions


def _cards_for_payload(session: Session | None, payload: dict | None) -> list[dict]:
    if session is None or not payload:
        return []
    apps, suggestions = _load_candidate_rows(
        session,
        {int(item) for item in payload["application_ids"]},
        {int(item) for item in payload["suggestion_ids"]},
    )
    return _assemble_cards(payload, apps, suggestions)


def _prefetch_cards(session: Session, emails: list[Email]) -> dict[int, list[dict]]:
    payloads: dict[int, dict | None] = {}
    app_ids: set[int] = set()
    sug_ids: set[int] = set()
    for email in emails:
        payload = _review_candidates(email.analysis)
        payloads[email.id] = payload
        if not payload:
            continue
        app_ids.update(int(item) for item in payload["application_ids"])
        sug_ids.update(int(item) for item in payload["suggestion_ids"])
    apps, suggestions = _load_candidate_rows(session, app_ids, sug_ids)
    return {
        email_id: _assemble_cards(payload, apps, suggestions) if payload else []
        for email_id, payload in payloads.items()
    }


def flatten_email(email: Email, cards: list[dict] | None = None) -> dict:
    a: EmailAnalysis | None = email.analysis
    review = _review_candidates(a)
    if review is not None:
        if cards is None:
            cards = _cards_for_payload(object_session(email), review)
        review["candidates"] = cards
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
        "review_candidates": review,
    }


@router.get("")
@limiter.limit(EXPENSIVE_LIMIT)
def list_emails(
    request: Request,
    db: DbDep,
    _user: ReaderUser,
    limit: int = Query(100, ge=1, le=1000),
    offset: int = Query(0, ge=0),
    classification: str | None = Query(None),
    q: str | None = Query(None),
):
    """List every stored email, or one classification across all pages.

    ``total`` is the filtered count, not the size of the loaded page.
    ``All`` (no classification) still returns every email.
    """
    try:
        label = parse_classification(classification)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail="Unknown classification") from exc

    query = db.query(Email)
    searched = search_clause(q)
    if searched is not None:
        query = query.filter(searched)
    loading = joinedload(Email.analysis)
    if label is not None:
        query = query.join(Email.analysis).filter(classification_clause(label))
        loading = contains_eager(Email.analysis)
    total = query.count()
    emails = (
        query.options(loading)
        .order_by(Email.received_date.desc(), Email.id.desc())
        .limit(limit)
        .offset(offset)
        .all()
    )
    cards = _prefetch_cards(db, emails)
    return {
        "items": [flatten_email(e, cards.get(e.id)) for e in emails],
        "total": total,
        "limit": limit,
        "offset": offset,
    }


@router.get("/review-count")
@limiter.limit(EXPENSIVE_LIMIT)
def review_queue_count(request: Request, db: DbDep, _user: ReaderUser):
    """How many stored emails are waiting for review.

    Same rows as the review page (``classification=Needs review``).
    An unlinked row is counted. A linked row is counted only when that
    application's title is missing and ``review_candidates`` lists at
    least one application or suggestion id.
    """
    total = (
        db.query(EmailAnalysis)
        .filter(classification_clause("Needs review"))
        .count()
    )
    return {"count": total}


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


@router.get("/{email_id}")
def get_email(email_id: int, db: DbDep, _user: ReaderUser):
    """One stored email for the signed-in reader.

    The session schema is the mailbox. A demo session reads the demo schema,
    and a real login reads the real schema. ``body`` is the stored text, or
    null when none was kept. Scripts and remote images are removed.
    """
    email = (
        db.query(Email)
        .options(joinedload(Email.analysis))
        .filter(Email.id == email_id)
        .first()
    )
    if email is None:
        raise HTTPException(status_code=404, detail="Email not found")
    payload = flatten_email(email)
    payload["body"] = stored_email_text(email.body)
    return payload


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
            subject=email.subject,
            body=email.body,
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


def _drop_empty_pending(db: Session, application: Application) -> None:
    """Remove a placeholder left behind after the email moves to a real job.

    A pending-title row with no emails and no scheduled events is the
    duplicate created while the title was still unknown. A row that still
    has mail or a calendar event stays.
    """
    if not title_is_missing(application.position):
        return
    db.flush()
    still_linked = (
        db.query(EmailAnalysis).filter(EmailAnalysis.application_id == application.id).count()
    )
    if still_linked:
        return
    has_events = db.query(JobEvent).filter(JobEvent.application_id == application.id).count()
    if has_events:
        return
    set_committed_value(application, "analyses", [])
    set_committed_value(application, "events", [])
    db.delete(application)
    db.flush()


@router.post("/{email_id}/link")
def link_email_to_application(
    email_id: int,
    body: EmailLinkRequest,
    db: DbDep,
    _user: AdminUser,
):
    """Attach an email to an application and clear the review queue flag.

    Unlike ``promote``, this does not touch ``is_application``, ``detected_*``,
    or the application's ``stage``. A suggestion id finds or creates the
    application for that company and title, then links the email to it.
    If the email is already on a pending-title row for that employer, the
    row is renamed instead of inserting a second application.
    """
    email = (
        db.query(Email)
        .options(joinedload(Email.analysis))
        .filter(Email.id == email_id)
        .first()
    )
    if email is None:
        raise HTTPException(status_code=404, detail="Email not found")

    app_repo = ApplicationRepository(db)
    previous = None
    if email.analysis is not None and email.analysis.application_id is not None:
        previous = app_repo.get_by_id(email.analysis.application_id)

    if body.suggestion_id is not None:
        suggestion = (
            db.query(JobSuggestion).filter(JobSuggestion.id == body.suggestion_id).first()
        )
        if suggestion is None:
            raise HTTPException(status_code=404, detail="Suggestion not found")
        application = application_for_suggestion(
            CompanyRepository(db),
            app_repo,
            suggestion,
            previous,
        )
    else:
        application = app_repo.get_by_id(body.application_id)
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
    analysis.needs_review = False
    analysis.review_candidates = None
    if previous is not None and previous.id != application.id:
        _drop_empty_pending(db, previous)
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


def _email_with_analysis(db: Session, email_id: int) -> Email:
    email = (
        db.query(Email)
        .options(joinedload(Email.analysis))
        .filter(Email.id == email_id)
        .first()
    )
    if email is None:
        raise HTTPException(status_code=404, detail="Email not found")
    if email.analysis is None:
        raise HTTPException(status_code=404, detail="Email has no analysis")
    return email


@router.post("/{email_id}/not-relevant")
def mark_email_not_relevant(email_id: int, db: DbDep, _user: AdminUser):
    """Mark an email Not relevant and take it out of the review queue.

    Sets ``needs_review`` and ``is_application`` false. Leaves
    ``application_id`` unchanged. Writers only, same as link and promote.
    """
    email = _email_with_analysis(db, email_id)
    analysis = email.analysis
    if analysis is None:
        raise HTTPException(status_code=404, detail="Email has no analysis")
    previous_is_application = bool(analysis.is_application)
    analysis.needs_review = False
    analysis.is_application = False
    db.commit()
    db.refresh(email)
    payload = flatten_email(email)
    payload["previous_is_application"] = previous_is_application
    return payload


@router.post("/{email_id}/not-relevant/undo")
def undo_email_not_relevant(
    email_id: int,
    body: NotRelevantUndoRequest,
    db: DbDep,
    _user: AdminUser,
):
    """Put an email back in Needs review.

    Restores ``is_application`` to the caller's previous value. Leaves
    ``application_id`` unchanged. Writers only, same as link and promote.
    """
    email = _email_with_analysis(db, email_id)
    analysis = email.analysis
    if analysis is None:
        raise HTTPException(status_code=404, detail="Email has no analysis")
    analysis.needs_review = True
    analysis.is_application = body.is_application
    db.commit()
    db.refresh(email)
    return flatten_email(email)
