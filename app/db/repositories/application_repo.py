from datetime import UTC, datetime

from sqlalchemy import func, or_
from sqlalchemy.orm import joinedload
from sqlalchemy.orm.attributes import set_committed_value

from app.db.models import Application, Company, EmailAnalysis, JobEvent
from app.db.repositories.base import BaseRepository
from app.email_client.application_signals import reopens_rejected, stage_rank
from app.llm.normalization import canonicalize_stage


def as_naive_utc(value: datetime) -> datetime:
    """UTC wall time without tzinfo, so aware and naive timestamps compare equal."""
    if value.tzinfo is None or value.tzinfo.utcoffset(value) is None:
        return value
    return value.astimezone(UTC).replace(tzinfo=None)


def _with_company(query):
    return query.options(joinedload(Application.company))


class ApplicationRepository(BaseRepository):
    def get_all(self) -> list[Application]:
        return _with_company(self.session.query(Application)).all()

    def get_by_id(self, application_id: int) -> Application | None:
        return (
            _with_company(self.session.query(Application))
            .filter(Application.id == application_id)
            .first()
        )

    def get_by_stage(self, stage: str) -> list[Application]:
        return (
            _with_company(self.session.query(Application))
            .filter(Application.stage == stage)
            .all()
        )

    def search(
        self,
        stage: str | None = None,
        q: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> tuple[list[Application], int]:
        """Filter by stage and/or a search term (company name or position),
        returning a page of results plus the total match count for pagination.
        Uses ``.has()`` for the company match so it does not collide with the
        joinedload of the same relationship."""
        filters = []
        if stage:
            filters.append(Application.stage == stage)
        term = (q or "").strip()
        if term:
            like = f"%{term.lower()}%"
            filters.append(
                or_(
                    Application.company.has(func.lower(Company.name).like(like)),
                    func.lower(Application.position).like(like),
                )
            )
        total = self.session.query(Application).filter(*filters).count()
        items = (
            _with_company(self.session.query(Application).filter(*filters))
            .order_by(Application.applied_date.desc(), Application.id.desc())
            .limit(limit)
            .offset(offset)
            .all()
        )
        return items, total

    def find_by_company_and_position(self, company_id: int, position: str) -> Application | None:
        return (
            self.session.query(Application)
            .filter(
                Application.company_id == company_id,
                func.lower(Application.position) == position.lower(),
            )
            .first()
        )

    def find_or_create(self, company_id: int, position: str) -> Application:
        application = self.find_by_company_and_position(company_id, position)
        if not application:
            application = Application(company_id=company_id, position=position, stage="applied")
            self.session.add(application)
            self.session.flush()
        return application

    def delete(self, application: Application) -> None:
        """Clear ``application_id`` on linked analyses, then delete the application.

        Emails and their analyses stay in the inbox. The analyses relationship
        cascades deletes, so the collection is detached after the unlink.

        Job events have no meaning without the job. They are deleted here, and
        the foreign key also uses ON DELETE CASCADE for a raw SQL delete.
        """
        (
            self.session.query(EmailAnalysis)
            .filter(EmailAnalysis.application_id == application.id)
            .update({EmailAnalysis.application_id: None}, synchronize_session="fetch")
        )
        (
            self.session.query(JobEvent)
            .filter(JobEvent.application_id == application.id)
            .delete(synchronize_session="fetch")
        )
        self.session.flush()
        set_committed_value(application, "analyses", [])
        set_committed_value(application, "events", [])
        self.session.delete(application)
        self.session.flush()

    def update_stage(
        self,
        application: Application,
        new_stage: str | None,
        date: datetime | None,
        *,
        subject: str | None = None,
        body: str | None = None,
        date_missing: bool = False,
    ) -> None:
        if not new_stage or date is None:
            return
        date_naive = as_naive_utc(date)
        last_updated_naive = as_naive_utc(application.last_updated)
        if date_naive <= last_updated_naive:
            return
        # A newer "applied" must not walk an interview or offer backwards.
        # A newer rejection still wins: it outranks every other stage.
        # Only a later strong confirmation with a real date may leave rejected.
        current = canonicalize_stage(application.stage) or application.stage
        chosen = canonicalize_stage(new_stage) or new_stage
        current_key = str(current).lower()
        reopen = (
            current_key == "rejected"
            and not date_missing
            and reopens_rejected(chosen, subject, body)
        )
        if chosen != "rejected" and stage_rank(chosen) < stage_rank(current) and not reopen:
            return
        application.stage = new_stage
        application.last_updated = date_naive
