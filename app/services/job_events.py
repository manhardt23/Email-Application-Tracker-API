"""Create, update, list, and remove events on a tracker application.

Times are stored timezone-aware in UTC. An ISO value with no offset is
America/New_York. An offset is honored. The same job, event type, and start
instant is one event: adding it again returns the row that is already stored.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from urllib.parse import urlparse
from zoneinfo import ZoneInfo

from sqlalchemy import func
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, joinedload

from app.db.models import Application, Company, JobEvent

NEW_YORK = ZoneInfo("America/New_York")

EVENT_TYPES = (
    "interview",
    "assessment",
    "application_due",
    "task_due",
    "other",
)
SOURCES = ("manual", "mcp")
_NOTES_LIMIT = 4000
_LINK_LIMIT = 2000


class EventError(Exception):
    """A job-event call the caller can correct. The message is safe to return."""

    def __init__(self, message: str, status_code: int = 422):
        super().__init__(message)
        self.status_code = status_code


def parse_event_time(value: str, field: str) -> datetime:
    """Parse an ISO datetime. No offset means America/New_York."""
    text = (value or "").strip()
    if not text:
        raise EventError(f"{field} is required")
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError as exc:
        raise EventError(f"{field} must be an ISO datetime") from exc
    if parsed.tzinfo is None or parsed.tzinfo.utcoffset(parsed) is None:
        parsed = parsed.replace(tzinfo=NEW_YORK)
    return parsed.astimezone(UTC)


def add_event(
    session: Session,
    *,
    event_type: str,
    start: str,
    application_id: int | None = None,
    company: str | None = None,
    title: str | None = None,
    end: str | None = None,
    duration_minutes: int | None = None,
    notes: str | None = None,
    link: str | None = None,
    source: str = "manual",
) -> tuple[dict, bool]:
    """Insert an event, or return the existing one for the same job, type, and start.

    The bool is True when a row was inserted.
    """
    application = resolve_application(
        session,
        application_id=application_id,
        company=company,
        title=title,
    )
    chosen_type = _event_type(event_type)
    start_at = parse_event_time(start, "start")
    end_at, duration = _align(
        start_at,
        None if end is None else parse_event_time(end, "end"),
        None if duration_minutes is None else _duration(duration_minutes),
    )
    existing = _find_same(session, application.id, chosen_type, start_at)
    if existing is not None:
        return _serialize(existing), False

    row = JobEvent(
        application_id=application.id,
        event_type=chosen_type,
        start_or_due=start_at,
        end_at=end_at,
        duration_minutes=duration,
        notes=_notes(notes),
        link_url=_link(link),
        source=_source(source),
        created_at=datetime.now(UTC),
        updated_at=datetime.now(UTC),
    )
    session.add(row)
    try:
        session.commit()
    except IntegrityError:
        session.rollback()
        existing = _find_same(session, application.id, chosen_type, start_at)
        if existing is None:
            raise
        return _serialize(existing), False
    session.refresh(row)
    return _serialize(row), True


def update_event(session: Session, event_id: int, changes: dict) -> dict:
    """Update one event. Keys in ``changes`` are the fields to write.

    An empty string clears ``end``, ``notes``, or ``link``. ``duration_minutes``
    set to None clears it. Omitted keys stay as they are.
    """
    row = _event_or_404(session, event_id)
    if not changes:
        raise EventError("Provide a field to update")

    start_at = row.start_or_due
    if "start" in changes:
        start_at = parse_event_time(changes["start"], "start")
    chosen_type = row.event_type
    if "event_type" in changes:
        chosen_type = _event_type(changes["event_type"])
    end_at = row.end_at
    if "end" in changes:
        end_text = changes["end"]
        end_at = None if end_text is None or not str(end_text).strip() else parse_event_time(
            str(end_text), "end"
        )
    duration = row.duration_minutes
    if "duration_minutes" in changes:
        raw_duration = changes["duration_minutes"]
        duration = None if raw_duration is None else _duration(raw_duration)
    end_at, duration = _align(_as_utc(start_at), _as_utc(end_at) if end_at else None, duration)

    if "notes" in changes:
        row.notes = _notes(None if changes["notes"] is None else str(changes["notes"]))
    if "link" in changes:
        row.link_url = _link(None if changes["link"] is None else str(changes["link"]))

    conflict = _find_same(session, row.application_id, chosen_type, start_at, ignore_id=row.id)
    if conflict is not None:
        raise EventError("An event already exists for that job, type, and start time")

    row.event_type = chosen_type
    row.start_or_due = _as_utc(start_at)
    row.end_at = end_at
    row.duration_minutes = duration
    row.updated_at = datetime.now(UTC)
    try:
        session.commit()
    except IntegrityError as exc:
        session.rollback()
        raise EventError("An event already exists for that job, type, and start time") from exc
    session.refresh(row)
    return _serialize(row)


def list_events(
    session: Session,
    *,
    application_id: int | None = None,
    company: str | None = None,
    title: str | None = None,
    event_type: str | None = None,
    range_start: str | None = None,
    range_end: str | None = None,
    upcoming: bool = False,
) -> dict:
    application = None
    if _has_job_ref(application_id, company, title):
        application = resolve_application(
            session,
            application_id=application_id,
            company=company,
            title=title,
        )
    chosen_type = None if event_type is None or not str(event_type).strip() else _event_type(
        event_type
    )
    start_bound = None if range_start is None else parse_event_time(range_start, "range_start")
    end_bound = None if range_end is None else parse_event_time(range_end, "range_end")
    if start_bound is not None and end_bound is not None and start_bound > end_bound:
        raise EventError("range_start must be before range_end")

    query = session.query(JobEvent).options(
        joinedload(JobEvent.application).joinedload(Application.company)
    )
    if application is not None:
        query = query.filter(JobEvent.application_id == application.id)
    if chosen_type is not None:
        query = query.filter(JobEvent.event_type == chosen_type)
    if start_bound is not None:
        query = query.filter(JobEvent.start_or_due >= start_bound)
    if end_bound is not None:
        query = query.filter(JobEvent.start_or_due <= end_bound)
    if upcoming:
        query = query.filter(JobEvent.start_or_due >= datetime.now(UTC))
    rows = query.order_by(JobEvent.start_or_due.asc(), JobEvent.id.asc()).all()
    items = [_serialize(row) for row in rows]
    return {"items": items, "total": len(items)}


def remove_event(session: Session, event_id: int) -> None:
    row = _event_or_404(session, event_id)
    session.delete(row)
    session.commit()


def resolve_application(
    session: Session,
    *,
    application_id: int | None,
    company: str | None,
    title: str | None,
) -> Application:
    """Find one application by id and/or company + title. Never guess."""
    company_text = (company or "").strip()
    title_text = (title or "").strip()
    if application_id is None and not company_text and not title_text:
        raise EventError("Provide application_id or both company and title")
    if (company_text or title_text) and (not company_text or not title_text):
        raise EventError("company and title are both required")

    named_match: Application | None = None
    if company_text and title_text:
        matches = (
            session.query(Application)
            .options(joinedload(Application.company))
            .join(Company)
            .filter(
                func.lower(Company.name) == company_text.lower(),
                func.lower(Application.position) == title_text.lower(),
            )
            .all()
        )
        if len(matches) > 1:
            raise EventError("More than one application matches that company and title")
        if len(matches) == 0:
            raise EventError("No application matches that company and title")
        named_match = matches[0]

    by_id: Application | None = None
    if application_id is not None:
        if (
            not isinstance(application_id, int)
            or isinstance(application_id, bool)
            or application_id < 1
        ):
            raise EventError("Application not found", 404)
        by_id = (
            session.query(Application)
            .options(joinedload(Application.company))
            .filter(Application.id == application_id)
            .one_or_none()
        )
        if by_id is None:
            raise EventError("Application not found", 404)

    if named_match is not None and by_id is not None and named_match.id != by_id.id:
        raise EventError("application_id does not match company and title")
    chosen = by_id if by_id is not None else named_match
    if chosen is None:
        raise EventError("Provide application_id or both company and title")
    return chosen


def _has_job_ref(application_id: int | None, company: str | None, title: str | None) -> bool:
    if application_id is not None:
        return True
    return bool((company or "").strip() or (title or "").strip())


def _event_or_404(session: Session, event_id: int) -> JobEvent:
    if not isinstance(event_id, int) or isinstance(event_id, bool) or event_id < 1:
        raise EventError("Event not found", 404)
    row = (
        session.query(JobEvent)
        .options(joinedload(JobEvent.application).joinedload(Application.company))
        .filter(JobEvent.id == event_id)
        .one_or_none()
    )
    if row is None:
        raise EventError("Event not found", 404)
    return row


def _find_same(
    session: Session,
    application_id: int,
    event_type: str,
    start_at: datetime,
    ignore_id: int | None = None,
) -> JobEvent | None:
    query = session.query(JobEvent).filter(
        JobEvent.application_id == application_id,
        JobEvent.event_type == event_type,
    )
    if ignore_id is not None:
        query = query.filter(JobEvent.id != ignore_id)
    target = _as_utc(start_at)
    for row in query.all():
        if _as_utc(row.start_or_due) == target:
            return row
    return None


def _align(
    start_at: datetime,
    end_at: datetime | None,
    duration: int | None,
) -> tuple[datetime | None, int | None]:
    start_at = _as_utc(start_at)
    if end_at is not None:
        end_at = _as_utc(end_at)
        if end_at <= start_at:
            raise EventError("end time must be after the start time")
    if duration is not None and end_at is not None:
        expected = start_at + timedelta(minutes=duration)
        if abs((expected - end_at).total_seconds()) > 60:
            raise EventError("end time and duration do not match")
    if end_at is None and duration is not None:
        end_at = start_at + timedelta(minutes=duration)
    if end_at is not None and duration is None:
        minutes = int(round((end_at - start_at).total_seconds() / 60))
        if minutes < 1:
            raise EventError("end time must be after the start time")
        duration = minutes
    return end_at, duration


def _event_type(value: str) -> str:
    if not isinstance(value, str):
        raise EventError(
            "event_type must be one of: interview, assessment, application_due, task_due, other"
        )
    chosen = value.strip()
    if chosen not in EVENT_TYPES:
        raise EventError(
            "event_type must be one of: interview, assessment, application_due, task_due, other"
        )
    return chosen


def _source(value: str) -> str:
    if value not in SOURCES:
        raise EventError("source must be manual or mcp")
    return value


def _duration(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise EventError("duration_minutes must be a positive number of minutes")
    if value < 1:
        raise EventError("duration_minutes must be a positive number of minutes")
    if value > 60 * 24 * 14:
        raise EventError("duration_minutes must be two weeks or less")
    return value


def _notes(value: str | None) -> str | None:
    if value is None:
        return None
    text = value.strip()
    if not text:
        return None
    if len(text) > _NOTES_LIMIT:
        raise EventError(f"notes must be {_NOTES_LIMIT} characters or fewer")
    return text


def _link(value: str | None) -> str | None:
    if value is None:
        return None
    text = value.strip()
    if not text:
        return None
    parsed = urlparse(text)
    if (
        len(text) > _LINK_LIMIT
        or any(character.isspace() for character in text)
        or parsed.scheme not in {"http", "https"}
        or not parsed.netloc
    ):
        raise EventError("link must be an http or https URL")
    return text


def _as_utc(value: datetime | None) -> datetime:
    if value is None:
        raise EventError("start is required")
    if value.tzinfo is None or value.tzinfo.utcoffset(value) is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def _iso(value: datetime | None) -> str | None:
    if value is None:
        return None
    return _as_utc(value).isoformat()


def _serialize(row: JobEvent) -> dict:
    application = row.application
    company = ""
    title = ""
    if application is not None:
        title = application.position
        if application.company is not None:
            company = application.company.name
    return {
        "id": row.id,
        "application_id": row.application_id,
        "company": company,
        "title": title,
        "event_type": row.event_type,
        "start_or_due": _iso(row.start_or_due),
        "end_at": _iso(row.end_at),
        "duration_minutes": row.duration_minutes,
        "notes": row.notes,
        "link": row.link_url,
        "source": row.source,
        "created_at": _iso(row.created_at),
        "updated_at": _iso(row.updated_at),
    }
