"""Seed the demo schema and reload it once a day.

Company names, subjects, and addresses are invented samples
(Northwind, Contoso, Fabrikam). Nothing here is a real application.
"""

from __future__ import annotations

import asyncio
import logging
import threading
from datetime import UTC, datetime, timedelta

from sqlalchemy import text
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session, sessionmaker

from app.db.demo_schema import DemoSchemaError, bind_demo_schema, session_uses_demo_schema
from app.db.models import Application, Company, Email, EmailAnalysis, JobEvent, JobSuggestion
from app.services.job_events import NEW_YORK

logger = logging.getLogger(__name__)

RESET_AFTER = timedelta(hours=24)
_LOCK = threading.Lock()
_ADVISORY_LOCK_KEY = 54054

# Obvious sample catalog. Senders and apply links use the reserved .example domain.
APPLICATIONS = (
    {
        "company": "Northwind Traders",
        "domain": "northwind.example",
        "position": "Operations Analyst",
        "stage": "interview",
        "days_ago": 6,
        "notes": "Sample pipeline row for the public demo.",
    },
    {
        "company": "Contoso Ltd",
        "domain": "contoso.example",
        "position": "Software Engineer",
        "stage": "applied",
        "days_ago": 2,
        "notes": "Sample application. Not a real employer.",
    },
    {
        "company": "Fabrikam Inc",
        "domain": "fabrikam.example",
        "position": "Product Manager",
        "stage": "offer",
        "days_ago": 20,
        "notes": "Sample offer. Invented for the demo.",
    },
)

EMAILS = (
    {
        "message_id": "sample-northwind-interview",
        "uid": "sample-uid-1",
        "sender": "recruiting@northwind.example",
        "subject": "Sample: Northwind Traders interview time",
        "body": "This is sample text for the public demo. It is not a real message.",
        "company": "Northwind Traders",
        "position": "Operations Analyst",
        "stage": "interview",
        "is_application": True,
        "days_ago": 5,
    },
    {
        "message_id": "sample-contoso-received",
        "uid": "sample-uid-2",
        "sender": "jobs@contoso.example",
        "subject": "Sample: Contoso Ltd application received",
        "body": "This is sample text for the public demo. It is not a real message.",
        "company": "Contoso Ltd",
        "position": "Software Engineer",
        "stage": "applied",
        "is_application": True,
        "days_ago": 2,
    },
    {
        "message_id": "sample-fabrikam-offer",
        "uid": "sample-uid-3",
        "sender": "talent@fabrikam.example",
        "subject": "Sample: Fabrikam Inc offer letter",
        "body": "This is sample text for the public demo. It is not a real message.",
        "company": "Fabrikam Inc",
        "position": "Product Manager",
        "stage": "offer",
        "is_application": True,
        "days_ago": 1,
    },
    {
        "message_id": "sample-adventure-bulletin",
        "uid": "sample-uid-4",
        "sender": "news@adventure-works.example",
        "subject": "Sample: Adventure Works weekly bulletin",
        "body": "This is sample text for the public demo. It is not a real message.",
        "company": None,
        "position": None,
        "stage": None,
        "is_application": False,
        "days_ago": 3,
    },
)

# Times are wall-clock America/New_York, stored timezone-aware.
EVENTS = (
    {
        "company": "Northwind Traders",
        "position": "Operations Analyst",
        "event_type": "interview",
        "days_ahead": 3,
        "hour": 14,
        "duration_minutes": 45,
        "notes": "Sample interview for the public demo.",
        "link": "https://meet.northwind.example/sample-interview",
    },
    {
        "company": "Contoso Ltd",
        "position": "Software Engineer",
        "event_type": "assessment",
        "days_ahead": 5,
        "hour": 10,
        "duration_minutes": 90,
        "notes": "Sample assessment. Not a real employer.",
        "link": "https://assess.contoso.example/sample",
    },
    {
        "company": "Fabrikam Inc",
        "position": "Product Manager",
        "event_type": "application_due",
        "days_ahead": 7,
        "hour": 17,
        "duration_minutes": None,
        "notes": "Sample application due date.",
        "link": None,
    },
    {
        "company": "Northwind Traders",
        "position": "Operations Analyst",
        "event_type": "task_due",
        "days_ahead": 1,
        "hour": 9,
        "duration_minutes": None,
        "notes": "Sample task due for the public demo.",
        "link": "https://tasks.northwind.example/sample-task",
    },
    {
        "company": "Fabrikam Inc",
        "position": "Product Manager",
        "event_type": "other",
        "days_ahead": 4,
        "hour": 11,
        "duration_minutes": 30,
        "notes": "Sample follow-up for the public demo.",
        "link": "https://notes.fabrikam.example/sample-follow-up",
    },
)

SUGGESTIONS = (
    {
        "title": "Data Analyst",
        "company": "Adventure Works",
        "pay": "$110,000 sample",
        "requirements_summary": "Sample requirements for a demo listing.",
        "apply_url": "https://jobs.adventure-works.example/roles/data-analyst",
        "importance_score": 82,
    },
    {
        "title": "Support Engineer",
        "company": "Litware",
        "pay": None,
        "requirements_summary": "Sample requirements for a demo listing.",
        "apply_url": "https://careers.litware.example/roles/support-engineer",
        "importance_score": 41,
    },
    {
        "title": "Warehouse Coordinator",
        "company": "Wide World Importers",
        "pay": "$28/hour sample",
        "requirements_summary": "Sample requirements for a demo listing.",
        "apply_url": "https://jobs.wide-world.example/roles/warehouse-coordinator",
        "importance_score": 18,
    },
)


def _truncate(session: Session) -> None:
    dialect = session.get_bind().dialect.name
    if dialect == "postgresql":
        session.execute(
            text(
                "TRUNCATE TABLE "
                "demo.email_analyses, demo.emails, demo.job_events, demo.applications, "
                "demo.job_suggestions, demo.companies, demo.worker_runs "
                "RESTART IDENTITY CASCADE"
            )
        )
        return
    for table in (
        "email_analyses",
        "emails",
        "job_events",
        "applications",
        "job_suggestions",
        "companies",
        "worker_runs",
    ):
        session.execute(text(f"DELETE FROM demo.{table}"))


def _load_seed(session: Session, now: datetime) -> None:
    companies: dict[str, Company] = {}
    applications: dict[tuple[str, str], Application] = {}
    for row in APPLICATIONS:
        company = Company(name=row["company"], domain=row["domain"])
        session.add(company)
        session.flush()
        companies[row["company"]] = company
        application = Application(
            company_id=company.id,
            position=row["position"],
            stage=row["stage"],
            notes=row["notes"],
            applied_date=now - timedelta(days=row["days_ago"]),
            last_updated=now - timedelta(days=max(row["days_ago"] - 1, 0)),
        )
        session.add(application)
        session.flush()
        applications[(row["company"], row["position"])] = application

    for row in EVENTS:
        application = applications[(row["company"], row["position"])]
        local_day = (now.astimezone(NEW_YORK) + timedelta(days=row["days_ahead"])).replace(
            hour=row["hour"],
            minute=0,
            second=0,
            microsecond=0,
        )
        start_at = local_day if local_day.tzinfo is not None else local_day.replace(tzinfo=NEW_YORK)
        duration = row["duration_minutes"]
        end_at = start_at + timedelta(minutes=duration) if duration else None
        session.add(
            JobEvent(
                application_id=application.id,
                event_type=row["event_type"],
                start_or_due=start_at,
                end_at=end_at,
                duration_minutes=duration,
                notes=row["notes"],
                link_url=row["link"],
                source="manual",
            )
        )
    session.flush()

    for row in EMAILS:
        email = Email(
            message_id=row["message_id"],
            uid=row["uid"],
            sender=row["sender"],
            subject=row["subject"],
            body=row["body"],
            received_date=now - timedelta(days=row["days_ago"]),
        )
        session.add(email)
        session.flush()
        application = None
        if row["company"] and row["position"]:
            application = applications[(row["company"], row["position"])]
        session.add(
            EmailAnalysis(
                email_id=email.id,
                application_id=application.id if application is not None else None,
                is_application=row["is_application"],
                detected_company=row["company"],
                detected_position=row["position"],
                detected_stage=row["stage"],
                confidence="high" if row["is_application"] else "low",
                needs_review=False,
                model_used="sample",
            )
        )

    for row in SUGGESTIONS:
        session.add(
            JobSuggestion(
                title=row["title"],
                company_name=row["company"],
                pay=row["pay"],
                requirements_summary=row["requirements_summary"],
                apply_url=row["apply_url"],
                importance_score=row["importance_score"],
                dismissed=False,
            )
        )
    session.flush()


def _seeded_at(session: Session) -> datetime | None:
    row = session.execute(text("SELECT seeded_at FROM demo.demo_meta WHERE id = 1")).first()
    if row is None or not row[0]:
        return None
    seeded = datetime.fromisoformat(str(row[0]))
    if seeded.tzinfo is None:
        return seeded.replace(tzinfo=UTC)
    return seeded.astimezone(UTC)


def _write_seeded_at(session: Session, now: datetime) -> None:
    session.execute(text("DELETE FROM demo.demo_meta"))
    session.execute(
        text("INSERT INTO demo.demo_meta (id, seeded_at) VALUES (1, :seeded_at)"),
        {"seeded_at": now.astimezone(UTC).isoformat()},
    )


def reset_demo_data(
    engine: Engine,
    *,
    now: datetime | None = None,
    force: bool = False,
) -> bool:
    """Truncate the demo schema and reload the sample seed.

    Returns True when the seed was reloaded. A fresh seed is left in place.
    Raises if the session is not bound to the demo schema, and does not
    truncate in that case.
    """
    moment = now or datetime.now(UTC)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    else:
        moment = moment.astimezone(UTC)

    with _LOCK:
        session = sessionmaker(bind=engine)()
        try:
            bind_demo_schema(session)
            if not session_uses_demo_schema(session):
                raise DemoSchemaError("schema switch did not happen")
            if engine.dialect.name == "postgresql":
                # Transaction-scoped. pg_advisory_lock survives commit, and
                # Session.commit() returns that connection to the pool before
                # a later unlock can run. The unlock then checks out a
                # different connection, the lock stays on the pooled one, and
                # the next reset blocks forever.
                session.execute(
                    text("SELECT pg_advisory_xact_lock(:key)"),
                    {"key": _ADVISORY_LOCK_KEY},
                )
            seeded = _seeded_at(session)
            if not force and seeded is not None and moment - seeded < RESET_AFTER:
                return False
            _truncate(session)
            _load_seed(session, moment)
            _write_seeded_at(session, moment)
            session.commit()
            logger.info("Reloaded the demo schema seed")
            return True
        except Exception:
            session.rollback()
            raise
        finally:
            session.close()


async def demo_reset_loop(
    engine: Engine,
    stop: asyncio.Event,
    interval: float = 3600,
) -> None:
    """Reload the demo seed when it is older than a day. Check once an hour.

    The reset uses the database synchronously. Awaiting it directly would
    freeze every request on this process until the reload finished, and a
    stuck lock would freeze the API until the process restarted.
    """
    while not stop.is_set():
        try:
            await asyncio.to_thread(reset_demo_data, engine)
        except Exception:
            logger.exception("Demo reset failed. Real data was not modified.")
        try:
            await asyncio.wait_for(stop.wait(), timeout=interval)
        except TimeoutError:
            continue
