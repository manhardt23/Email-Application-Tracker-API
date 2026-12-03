"""MCP tool implementations. Each one opens its own DB session."""

from __future__ import annotations

from collections.abc import Callable
from contextlib import contextmanager
from datetime import datetime

from mcp.server.fastmcp.exceptions import ToolError
from sqlalchemy.orm import Session

from app.db.database import SessionLocal
from app.db.repositories.application_repo import ApplicationRepository
from app.services.job_events import (
    EventError,
)
from app.services.job_events import (
    add_event as add_event_row,
)
from app.services.job_events import (
    list_events as list_event_rows,
)
from app.services.job_events import (
    remove_event as remove_event_row,
)
from app.services.job_events import (
    update_event as update_event_row,
)
from app.services.job_finder import (
    SuggestionError,
    create_suggestion,
    list_suggestions,
    update_suggestion,
)

session_factory: Callable[[], Session] = SessionLocal


@contextmanager
def session_scope():
    db = session_factory()
    try:
        yield db
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()


def _iso(value: datetime | None) -> str | None:
    if value is None:
        return None
    return value.isoformat()


def list_applications(limit: int = 1000, offset: int = 0) -> dict:
    if limit < 1 or limit > 1000:
        raise ToolError("limit must be between 1 and 1000")
    if offset < 0:
        raise ToolError("offset must be 0 or greater")
    with session_scope() as db:
        items, total = ApplicationRepository(db).search(limit=limit, offset=offset)
        return {
            "items": [
                {
                    "id": row.id,
                    "company": row.company.name if row.company is not None else "",
                    "title": row.position,
                    "stage": row.stage,
                }
                for row in items
            ],
            "total": total,
            "limit": limit,
            "offset": offset,
        }


def get_application(application_id: int) -> dict:
    with session_scope() as db:
        row = ApplicationRepository(db).get_by_id(application_id)
        if row is None:
            raise ToolError("Application not found")
        return {
            "id": row.id,
            "company": row.company.name if row.company is not None else "",
            "title": row.position,
            "stage": row.stage,
            "notes": row.notes,
            "applied_date": _iso(row.applied_date),
            "last_updated": _iso(row.last_updated),
        }


def list_job_suggestions() -> dict:
    with session_scope() as db:
        items = list_suggestions(db)
        return {"items": items, "total": len(items)}


def create_job_suggestion(
    title: str,
    company: str,
    apply_url: str,
    pay: str | None = None,
    requirements_summary: str = "",
    importance_score: int | None = None,
) -> dict:
    with session_scope() as db:
        try:
            return create_suggestion(
                db,
                title=title,
                company=company,
                apply_url=apply_url,
                pay=pay,
                requirements_summary=requirements_summary,
                importance_score=importance_score,
            )
        except SuggestionError as exc:
            raise ToolError(str(exc)) from exc


def update_job_suggestion(
    suggestion_id: int,
    title: str | None = None,
    company: str | None = None,
    pay: str | None = None,
    requirements_summary: str | None = None,
    apply_url: str | None = None,
    importance_score: int | None = None,
) -> dict:
    changes: dict = {}
    if title is not None:
        changes["title"] = title
    if company is not None:
        changes["company"] = company
    if pay is not None:
        changes["pay"] = pay
    if requirements_summary is not None:
        changes["requirements_summary"] = requirements_summary
    if apply_url is not None:
        changes["apply_url"] = apply_url
    if importance_score is not None:
        changes["importance_score"] = importance_score
    with session_scope() as db:
        try:
            return update_suggestion(db, suggestion_id, changes)
        except SuggestionError as exc:
            raise ToolError(str(exc)) from exc


def _event_error(exc: EventError) -> ToolError:
    return ToolError(str(exc))


def add_event(
    event_type: str,
    start: str,
    application_id: int | None = None,
    company: str | None = None,
    title: str | None = None,
    end: str | None = None,
    duration_minutes: int | None = None,
    notes: str | None = None,
    link: str | None = None,
) -> dict:
    with session_scope() as db:
        try:
            event, _created = add_event_row(
                db,
                event_type=event_type,
                start=start,
                application_id=application_id,
                company=company,
                title=title,
                end=end,
                duration_minutes=duration_minutes,
                notes=notes,
                link=link,
                source="mcp",
            )
        except EventError as exc:
            raise _event_error(exc) from exc
        return event


def update_event(
    event_id: int,
    event_type: str | None = None,
    start: str | None = None,
    end: str | None = None,
    duration_minutes: int | None = None,
    notes: str | None = None,
    link: str | None = None,
) -> dict:
    changes: dict = {}
    if event_type is not None:
        changes["event_type"] = event_type
    if start is not None:
        changes["start"] = start
    if end is not None:
        changes["end"] = end
    if duration_minutes is not None:
        changes["duration_minutes"] = duration_minutes
    if notes is not None:
        changes["notes"] = notes
    if link is not None:
        changes["link"] = link
    if not changes:
        raise ToolError("Provide a field to update")
    with session_scope() as db:
        try:
            return update_event_row(db, event_id, changes)
        except EventError as exc:
            raise _event_error(exc) from exc


def list_events(
    application_id: int | None = None,
    company: str | None = None,
    title: str | None = None,
    event_type: str | None = None,
    range_start: str | None = None,
    range_end: str | None = None,
    upcoming: bool = False,
) -> dict:
    with session_scope() as db:
        try:
            return list_event_rows(
                db,
                application_id=application_id,
                company=company,
                title=title,
                event_type=event_type,
                range_start=range_start,
                range_end=range_end,
                upcoming=upcoming,
            )
        except EventError as exc:
            raise _event_error(exc) from exc


def remove_event(event_id: int) -> dict:
    with session_scope() as db:
        try:
            remove_event_row(db, event_id)
        except EventError as exc:
            raise _event_error(exc) from exc
        return {"removed": True, "id": event_id}
