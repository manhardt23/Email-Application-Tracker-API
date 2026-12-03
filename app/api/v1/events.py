"""Job events: interviews, assessments, and due dates on a tracker application."""

from typing import Annotated, Literal, NoReturn

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from pydantic import BaseModel
from sqlalchemy.orm import Session

from app.auth.dependencies import AdminUser, ReaderUser, get_db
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

router = APIRouter()

DbDep = Annotated[Session, Depends(get_db)]

EventType = Literal["interview", "assessment", "application_due", "task_due", "other"]


class EventCreate(BaseModel):
    application_id: int
    event_type: EventType
    start_or_due: str
    end_at: str | None = None
    duration_minutes: int | None = None
    notes: str | None = None
    link: str | None = None


class EventUpdate(BaseModel):
    event_type: EventType | None = None
    start_or_due: str | None = None
    end_at: str | None = None
    duration_minutes: int | None = None
    notes: str | None = None
    link: str | None = None


def _raise(exc: EventError) -> NoReturn:
    raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc


@router.get("")
def list_events(
    db: DbDep,
    _user: ReaderUser,
    application_id: int | None = None,
    event_type: EventType | None = None,
    range_start: str | None = None,
    range_end: str | None = None,
    upcoming: bool = Query(False),
):
    try:
        return list_event_rows(
            db,
            application_id=application_id,
            event_type=event_type,
            range_start=range_start,
            range_end=range_end,
            upcoming=upcoming,
        )
    except EventError as exc:
        _raise(exc)


@router.post("")
def create_event(body: EventCreate, db: DbDep, _user: AdminUser, response: Response):
    try:
        event, created = add_event_row(
            db,
            event_type=body.event_type,
            start=body.start_or_due,
            application_id=body.application_id,
            end=body.end_at,
            duration_minutes=body.duration_minutes,
            notes=body.notes,
            link=body.link,
            source="manual",
        )
    except EventError as exc:
        _raise(exc)
    response.status_code = 201 if created else 200
    return event


@router.put("/{event_id}")
def update_event(event_id: int, body: EventUpdate, db: DbDep, _user: AdminUser):
    changes: dict = {}
    if "event_type" in body.model_fields_set and body.event_type is not None:
        changes["event_type"] = body.event_type
    if "start_or_due" in body.model_fields_set and body.start_or_due is not None:
        changes["start"] = body.start_or_due
    if "end_at" in body.model_fields_set:
        changes["end"] = body.end_at
    if "duration_minutes" in body.model_fields_set:
        changes["duration_minutes"] = body.duration_minutes
    if "notes" in body.model_fields_set:
        changes["notes"] = body.notes
    if "link" in body.model_fields_set:
        changes["link"] = body.link
    try:
        return update_event_row(db, event_id, changes)
    except EventError as exc:
        _raise(exc)


@router.delete("/{event_id}", status_code=204)
def delete_event(event_id: int, db: DbDep, _user: AdminUser):
    try:
        remove_event_row(db, event_id)
    except EventError as exc:
        _raise(exc)
    return Response(status_code=204)
