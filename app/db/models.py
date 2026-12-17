from datetime import UTC, datetime

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    Column,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    false,
    func,
    literal_column,
    text,
)
from sqlalchemy.orm import relationship

from app.db.database import Base

# Folded titles that are not a job name. More than one row per company may use
# one of these. Every other stored title stays unique per company.
_MISSING_POSITION_LIST = (
    "'', 'n a', 'na', 'none', 'pending', 'pending title', 'tbd', "
    "'unknown', 'unknown position'"
)
# Same fold as the Postgres ``title_is_missing`` clause: case and punctuation.
REAL_POSITION_POSTGRES = (
    "btrim(regexp_replace(lower(coalesce(position, '')), '[^a-z0-9]+', ' ', 'g')) "
    f"NOT IN ({_MISSING_POSITION_LIST})"
)
# SQLite has no regexp_replace. ``N/A`` stays punctuated, so it is listed too.
REAL_POSITION_SQLITE = (
    f"lower(trim(position)) NOT IN ({_MISSING_POSITION_LIST}, 'n/a')"
)

# NOTE: Phase 2 will replace this schema with normalized tables
# (emails + email_analyses + worker_runs). These models are preserved
# for Phase 1 to keep the app fully functional during restructuring.


class Company(Base):
    __tablename__ = "companies"

    id = Column(Integer, primary_key=True)
    name = Column(String(255), unique=True, nullable=False, index=True)
    domain = Column(String(255))
    created_at = Column(
        DateTime(timezone=True),
        server_default=func.now(),
        default=lambda: datetime.now(UTC),
        nullable=False,
    )

    applications = relationship(
        "Application",
        back_populates="company",
        cascade="all, delete-orphan",
    )

    def __repr__(self) -> str:
        return f"<Company(id={self.id}, name='{self.name}')>"


class Application(Base):
    __tablename__ = "applications"

    id = Column(Integer, primary_key=True)
    company_id = Column(Integer, ForeignKey("companies.id"), nullable=False, index=True)
    position = Column(String(500), nullable=False)
    stage = Column(String(50), server_default="applied", default="applied", nullable=False)
    applied_date = Column(
        DateTime(timezone=True),
        server_default=func.now(),
        default=lambda: datetime.now(UTC),
        nullable=False,
    )
    last_updated = Column(
        DateTime(timezone=True),
        server_default=func.now(),
        default=lambda: datetime.now(UTC),
        onupdate=lambda: datetime.now(UTC),
        nullable=False,
    )
    notes = Column(Text)

    company = relationship("Company", back_populates="applications")
    analyses = relationship(
        "EmailAnalysis",
        back_populates="application",
        cascade="all, delete-orphan",
    )
    # Events have no meaning without this job. Deleting the application
    # removes them (ORM cascade and ON DELETE CASCADE).
    events = relationship(
        "JobEvent",
        back_populates="application",
        cascade="all, delete-orphan",
    )

    __table_args__ = (
        Index(
            "uq_company_real_position",
            "company_id",
            "position",
            unique=True,
            sqlite_where=text(REAL_POSITION_SQLITE),
            postgresql_where=text(REAL_POSITION_POSTGRES),
        ),
    )

    def __repr__(self) -> str:
        return f"<Application(id={self.id}, position='{self.position}', stage='{self.stage}')>"


class JobEvent(Base):
    """An interview, assessment, or due date on a tracker application.

    Times are timezone-aware. Callers that omit an offset mean America/New_York.
    ``source`` is ``manual`` for the dashboard and ``mcp`` for the MCP tools.
    """

    __tablename__ = "job_events"

    id = Column(Integer, primary_key=True)
    application_id = Column(
        Integer,
        ForeignKey("applications.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    event_type = Column(String(32), nullable=False)
    start_or_due = Column(DateTime(timezone=True), nullable=False, index=True)
    end_at = Column(DateTime(timezone=True), nullable=True)
    duration_minutes = Column(Integer, nullable=True)
    notes = Column(Text, nullable=True)
    link_url = Column(String(2000), nullable=True)
    created_at = Column(
        DateTime(timezone=True),
        server_default=func.now(),
        default=lambda: datetime.now(UTC),
        nullable=False,
    )
    updated_at = Column(
        DateTime(timezone=True),
        server_default=func.now(),
        default=lambda: datetime.now(UTC),
        onupdate=lambda: datetime.now(UTC),
        nullable=False,
    )
    source = Column(String(16), nullable=False)

    application = relationship("Application", back_populates="events")

    __table_args__ = (
        CheckConstraint(
            "event_type IN ('interview', 'assessment', 'application_due', 'task_due', 'other')",
            name="ck_job_events_event_type",
        ),
        CheckConstraint(
            "source IN ('manual', 'mcp')",
            name="ck_job_events_source",
        ),
        CheckConstraint(
            "duration_minutes IS NULL OR duration_minutes > 0",
            name="ck_job_events_duration",
        ),
        UniqueConstraint(
            "application_id",
            "event_type",
            "start_or_due",
            name="uq_job_event_job_type_start",
        ),
    )

    def __repr__(self) -> str:
        return (
            f"<JobEvent(id={self.id}, application_id={self.application_id}, "
            f"event_type='{self.event_type}')>"
        )


class Email(Base):
    __tablename__ = "emails"

    id = Column(Integer, primary_key=True)
    message_id = Column(String(512), unique=True, nullable=True, index=True)
    uid = Column(String(255), nullable=False, index=True)
    sender = Column(String(255), nullable=False)
    subject = Column(String(1000))
    received_date = Column(DateTime(timezone=True), nullable=False, index=True)
    body = Column(Text)
    created_at = Column(
        DateTime(timezone=True),
        server_default=func.now(),
        default=lambda: datetime.now(UTC),
        nullable=False,
    )

    analysis = relationship(
        "EmailAnalysis",
        back_populates="email",
        uselist=False,
        cascade="all, delete-orphan",
    )

    def __repr__(self) -> str:
        preview = (self.subject or "")[:30]
        return f"<Email(id={self.id}, subject='{preview}...')>"


class WorkerRun(Base):
    __tablename__ = "worker_runs"

    __table_args__ = (
        Index(
            "uq_worker_runs_single_active",
            # PostgreSQL requires an expression index on a constant to use
            # double-parens syntax: ON worker_runs ((1)) WHERE ...
            literal_column("(1)"),
            unique=True,
            sqlite_where=text("status IN ('queued', 'running')"),
            postgresql_where=text("status IN ('queued', 'running')"),
        ),
    )

    id = Column(Integer, primary_key=True)
    last_processed_uid = Column(Integer, nullable=True)
    queued_at = Column(
        DateTime(timezone=True),
        server_default=func.now(),
        default=lambda: datetime.now(UTC),
        nullable=False,
    )
    started_at = Column(DateTime(timezone=True), nullable=True)
    finished_at = Column(DateTime(timezone=True), nullable=True)
    status = Column(String(20), server_default="queued", default="queued", nullable=False)
    emails_fetched = Column(Integer, server_default="0", default=0, nullable=False)
    applications_found = Column(Integer, server_default="0", default=0, nullable=False)
    emails_saved = Column(Integer, server_default="0", default=0, nullable=False)
    error_message = Column(Text, nullable=True)

    analyses = relationship("EmailAnalysis", back_populates="worker_run")

    def __repr__(self) -> str:
        return f"<WorkerRun(id={self.id}, status='{self.status}')>"


class ImapFetchFailure(Base):
    """One inbox UID whose IMAP fetch timed out.

    ``attempt_count`` is how many checks have timed out on this UID.
    ``last_attempt_at`` is when the latest timeout was recorded. The cursor
    stays in front of the UID until a later check times out on it again.
    After that, the UID is at or below the cursor and the worker retries it
    outside the per-run window until the message is saved or the count
    reaches 5.
    """

    __tablename__ = "imap_fetch_failures"
    __table_args__ = (
        CheckConstraint(
            "attempt_count >= 1",
            name="ck_imap_fetch_failures_attempt_count",
        ),
    )

    uid = Column(Integer, primary_key=True)
    attempt_count = Column(Integer, nullable=False)
    last_attempt_at = Column(DateTime(timezone=True), nullable=False)

    def __repr__(self) -> str:
        return (
            f"<ImapFetchFailure(uid={self.uid}, attempts={self.attempt_count})>"
        )


class EmailAnalysis(Base):
    __tablename__ = "email_analyses"

    id = Column(Integer, primary_key=True)
    email_id = Column(Integer, ForeignKey("emails.id"), nullable=False, unique=True, index=True)
    worker_run_id = Column(Integer, ForeignKey("worker_runs.id"), nullable=True, index=True)
    application_id = Column(Integer, ForeignKey("applications.id"), nullable=True, index=True)
    is_application = Column(Boolean, server_default=false(), default=False, nullable=False)
    detected_company = Column(String(255))
    detected_position = Column(String(500))
    detected_stage = Column(String(50))
    confidence = Column(String(20))
    needs_review = Column(
        Boolean, server_default=false(), default=False, nullable=False, index=True
    )
    # JSON {"application_ids": [], "suggestion_ids": []} when the match is
    # ambiguous. Null when the email is not waiting on a choice.
    review_candidates = Column(Text, nullable=True)
    model_used = Column(String(100))
    created_at = Column(
        DateTime(timezone=True),
        server_default=func.now(),
        default=lambda: datetime.now(UTC),
        nullable=False,
    )

    email = relationship("Email", back_populates="analysis")
    application = relationship("Application", back_populates="analyses")
    worker_run = relationship("WorkerRun", back_populates="analyses")

    def __repr__(self) -> str:
        return (
            f"<EmailAnalysis(id={self.id}, is_application={self.is_application}, "
            f"confidence='{self.confidence}')>"
        )


class User(Base):
    __tablename__ = "users"

    id = Column(Integer, primary_key=True)
    username = Column(String(255), unique=True, nullable=False, index=True)
    password_hash = Column(String(255), nullable=False)
    role = Column(String(20), server_default="viewer", default="viewer", nullable=False)
    created_at = Column(
        DateTime(timezone=True),
        server_default=func.now(),
        default=lambda: datetime.now(UTC),
        nullable=False,
    )

    def __repr__(self) -> str:
        return f"<User(id={self.id}, username='{self.username}', role='{self.role}')>"


class JobSuggestion(Base):
    """A role returned by the job finder.

    A dismissed row stays stored so a later search does not put it back on
    the list. Dismissing one does not create an application.
    """

    __tablename__ = "job_suggestions"

    id = Column(Integer, primary_key=True)
    title = Column(String(500), nullable=False)
    company_name = Column(String(255), nullable=False, index=True)
    pay = Column(String(255), nullable=True)
    requirements_summary = Column(Text, nullable=False, default="", server_default="")
    apply_url = Column(String(2000), nullable=False)
    dismissed = Column(Boolean, server_default=false(), default=False, nullable=False)
    # Null means not scored. 0 is a real low score. The app does not calculate it.
    importance_score = Column(Integer, nullable=True)
    created_at = Column(
        DateTime(timezone=True),
        server_default=func.now(),
        default=lambda: datetime.now(UTC),
        nullable=False,
    )

    def __repr__(self) -> str:
        return f"<JobSuggestion(id={self.id}, title='{self.title}', company='{self.company_name}')>"
