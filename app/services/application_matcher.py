"""Link an incoming application email to an existing row, or create one.

Only a confirmation (stage ``applied``) can create a row. A rejection,
interview, assessment, offer, or anything else links to an existing
application, or waits for review when it cannot. An unknown employer never
creates a row. A confirmation that names the employer but not the title
links to the one open application there from the last 60 days, creates one
pending title when there is none, or waits for review when several are open.

The job finder still calls ``match_or_create_application`` with
``company_only=False``. That path records the role the user asked to track.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from sqlalchemy import event
from sqlalchemy.engine import Engine
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm.attributes import flag_modified
from sqlalchemy.sql.elements import ColumnElement
from sqlalchemy.types import Boolean

from app.db.models import Application, Company, JobSuggestion
from app.db.repositories.application_repo import ApplicationRepository, as_naive_utc
from app.db.repositories.company_repo import CompanyRepository
from app.llm.normalization import canonicalize_stage
from app.services.name_normalization import company_is_missing, normalize_company, normalize_title

UNKNOWN_COMPANY = "Unknown Company"
UNKNOWN_POSITION = "Unknown Position"
PENDING_POSITION = "Pending title"
OPEN_WINDOW_DAYS = 60

# Other stored strings that ``title_is_missing`` still treats as blank.
# ``Pending title`` is unique per company. A rejected row keeps that name,
# and a later title-less confirmation must insert a different blank: reusing
# the rejected row stores the new role as a rejection.
_OTHER_BLANK_POSITIONS = (
    "Pending",
    UNKNOWN_POSITION,
    "TBD",
    "N/A",
    "None",
)

_MISSING_TITLES = frozenset(
    {
        "",
        "unknown",
        "unknown position",
        "pending",
        "pending title",
        "tbd",
        "n a",
        "na",
        "none",
    }
)


@dataclass
class LinkResult:
    """What to do with one application email.

    ``application`` is None when nothing was linked or created. ``created``
    is True only for a new row. ``needs_review`` is True only when a person
    has to choose. The id lists are the choices attached to that review.
    """

    application: Application | None = None
    created: bool = False
    needs_review: bool = False
    application_ids: list[int] = field(default_factory=list)
    suggestion_ids: list[int] = field(default_factory=list)

    def candidates_payload(self) -> dict | None:
        if not self.application_ids and not self.suggestion_ids:
            return None
        return {
            "application_ids": list(self.application_ids),
            "suggestion_ids": list(self.suggestion_ids),
        }

    def candidates_json(self) -> str | None:
        payload = self.candidates_payload()
        if payload is None:
            return None
        return json.dumps(payload)


def apply_link_review(analysis, result: LinkResult) -> None:
    """Store the review flag and, when there are choices, their ids."""
    analysis.needs_review = result.needs_review
    analysis.review_candidates = result.candidates_json() if result.needs_review else None


def application_for_suggestion(
    company_repo: CompanyRepository,
    app_repo: ApplicationRepository,
    suggestion: JobSuggestion,
    current: Application | None,
) -> Application:
    """The application a review suggestion should attach to.

    A pending-title row already stored for this employer is renamed when no
    saved row has this title. Choosing the suggestion then does not insert
    a second job next to the placeholder.
    """
    company_name = suggestion.company_name or ""
    title = (suggestion.title or "").strip()
    if (
        current is not None
        and title_is_missing(current.position)
        and normalize_company(_company_name(current)) == normalize_company(company_name)
        and title
        and not title_is_missing(title)
    ):
        existing = _find_link_target(app_repo, company_name, title, company_only=False)
        if existing is not None and existing.id != current.id:
            return existing
        if existing is None:
            current.position = title
            if not (current.notes or "").strip() and (suggestion.apply_url or "").strip():
                current.notes = _notes_for_suggestion(suggestion)
            # last_updated has onupdate=now(). Leaving it out of this UPDATE stamps
            # wall-clock now, and a rejection already in the inbox is then older
            # than that stamp, so the stage stays applied.
            flag_modified(current, "last_updated")
            return current
    application, _created = match_or_create_application(
        company_repo,
        app_repo,
        company_name,
        title or UNKNOWN_POSITION,
        company_only=False,
    )
    return application


def match_or_create_application(
    company_repo: CompanyRepository,
    app_repo: ApplicationRepository,
    company_name: str,
    position_name: str,
    *,
    company_only: bool = True,
) -> tuple[Application, bool]:
    """Return ``(application, created)`` for an explicit create, such as finder apply.

    Linking does not change the stored company name or title. A strict title
    match wins. ``company_only=True`` links a different title only when the
    company has a single application. The email pipeline does not use that
    fallback; it calls ``link_application_email``.
    """
    if not _uses_unknown(company_name, position_name):
        linked = _find_link_target(
            app_repo, company_name, position_name, company_only=company_only
        )
        if linked is not None:
            return linked, False

    company = _company_for_create(company_repo, company_name)
    existing = app_repo.find_by_company_and_position(company.id, position_name)
    if existing is not None:
        return existing, False
    return app_repo.find_or_create(company.id, position_name), True


def link_application_email(
    company_repo: CompanyRepository,
    app_repo: ApplicationRepository,
    company_name: str,
    position_name: str,
    *,
    stage: str | None,
    received: datetime | None = None,
) -> LinkResult:
    """Link or, for a confirmation only, create. Never creates an unknown employer."""
    if company_is_missing(company_name):
        return LinkResult(needs_review=True)

    apps = _company_apps(app_repo, company_name)
    creating = _can_create(stage)
    if not title_is_missing(position_name):
        return _link_known_title(
            company_repo,
            app_repo,
            company_name,
            position_name.strip(),
            apps,
            creating=creating,
            received=received,
        )
    return _link_missing_title(
        company_repo,
        app_repo,
        company_name,
        apps,
        creating=creating,
        received=received,
    )


def title_is_missing(value: str | None) -> bool:
    text = (value or "").strip()
    if text in {UNKNOWN_POSITION, PENDING_POSITION}:
        return True
    return normalize_title(text) in _MISSING_TITLES


def _sqlite_title_is_missing(value) -> int:
    """SQLite ``title_is_missing(position)``. Same rule as the Python helper."""
    if isinstance(value, bytes):
        value = value.decode()
    elif value is not None and not isinstance(value, str):
        value = str(value)
    return 1 if title_is_missing(value) else 0


@event.listens_for(Engine, "connect")
def _register_sqlite_title_is_missing(dbapi_connection, _connection_record) -> None:
    """Expose ``title_is_missing`` on SQLite connections used by the review filter."""
    if not type(dbapi_connection).__module__.startswith("sqlite3"):
        return
    register = getattr(dbapi_connection, "create_function", None)
    if register is None:
        return
    register("title_is_missing", 1, _sqlite_title_is_missing)


class TitleIsMissing(ColumnElement):
    """SQL ``title_is_missing`` for a position column.

    SQLite calls the registered Python function. Postgres folds case and
    punctuation with ``regexp_replace``, which matches ``normalize_label``.
    Title abbreviations do not fold into the missing-title keys.
    """

    inherit_cache = True
    type = Boolean()

    def __init__(self, column):
        super().__init__()
        self.column = column


@compiles(TitleIsMissing, "sqlite")
def _compile_sqlite_title_is_missing(element, compiler, **kw):
    column_sql = compiler.process(element.column, **kw)
    return f"title_is_missing({column_sql}) = 1"


@compiles(TitleIsMissing, "postgresql")
def _compile_postgres_title_is_missing(element, compiler, **kw):
    column_sql = compiler.process(element.column, **kw)
    folded = (
        "btrim(regexp_replace(lower(coalesce("
        + column_sql
        + ", '')), '[^a-z0-9]+', ' ', 'g'))"
    )
    keys = ", ".join("'" + key.replace("'", "''") + "'" for key in sorted(_MISSING_TITLES))
    return f"{folded} IN ({keys})"


def title_missing_clause(position):
    """SQL form of ``title_is_missing`` for a stored position column."""
    return TitleIsMissing(position)


def _can_create(stage: str | None) -> bool:
    """A confirmation or acknowledgment is stored as stage ``applied``."""
    return canonicalize_stage(stage) == "applied"


def _uses_unknown(company_name: str, position_name: str) -> bool:
    return company_is_missing(company_name) or title_is_missing(position_name)


def _company_name(application: Application) -> str:
    company = application.company
    if company is None:
        return ""
    return company.name or ""


def _rows(value) -> list:
    if isinstance(value, list):
        return value
    return []


def _oldest(applications: list[Application]) -> Application:
    return min(applications, key=lambda row: row.id)


def _ids(applications: list[Application]) -> list[int]:
    return [row.id for row in applications]


def _known_title(application: Application) -> bool:
    return not title_is_missing(application.position)


def _is_rejected(application: Application) -> bool:
    stage = canonicalize_stage(application.stage) or (application.stage or "")
    return str(stage).lower() == "rejected"


def _open_in_window(application: Application, received: datetime | None) -> bool:
    if _is_rejected(application):
        return False
    moment = received or datetime.now()
    cutoff = as_naive_utc(moment) - timedelta(days=OPEN_WINDOW_DAYS)
    for value in (application.applied_date, application.last_updated):
        if value is None:
            continue
        if as_naive_utc(value) >= cutoff:
            return True
    return False


def _company_apps(app_repo: ApplicationRepository, company_name: str) -> list[Application]:
    target = normalize_company(company_name)
    if not target:
        return []
    matched = []
    for application in _rows(app_repo.get_all()):
        if normalize_company(_company_name(application)) == target:
            matched.append(application)
    return matched


def _find_link_target(
    app_repo: ApplicationRepository,
    company_name: str,
    position_name: str,
    *,
    company_only: bool = True,
) -> Application | None:
    """Strict title match, used by finder apply. Does not create."""
    if company_is_missing(company_name) or title_is_missing(position_name):
        return None
    apps = _company_apps(app_repo, company_name)
    target = normalize_title(position_name)
    pair = [row for row in apps if _known_title(row) and normalize_title(row.position) == target]
    if pair:
        return _oldest(pair)
    if company_only and len(apps) == 1:
        return apps[0]
    return None


def _company_for_create(company_repo: CompanyRepository, company_name: str) -> Company:
    """Reuse the one company with this normalized name.

    Several company rows that collapse to the same label reuse the oldest
    so a suffix variant does not insert another company.
    """
    if company_is_missing(company_name):
        return company_repo.find_or_create(company_name or UNKNOWN_COMPANY)

    target = normalize_company(company_name)
    rows = _rows(company_repo.session.query(Company).all())
    matches = [company for company in rows if normalize_company(company.name) == target]
    if matches:
        return min(matches, key=lambda company: company.id)
    return company_repo.find_or_create(company_name)


def _create_position(
    company_repo: CompanyRepository,
    app_repo: ApplicationRepository,
    company_name: str,
    position_name: str,
) -> tuple[Application, bool]:
    company = _company_for_create(company_repo, company_name)
    existing = app_repo.find_by_company_and_position(company.id, position_name)
    if existing is not None:
        return existing, False
    return app_repo.find_or_create(company.id, position_name), True


def _create_blank_application(
    company_repo: CompanyRepository,
    app_repo: ApplicationRepository,
    company_name: str,
) -> tuple[Application | None, bool]:
    """A non-rejected blank for a title-less confirmation.

    An open ``Pending title`` is reused, including one outside the 60-day
    window. A rejected one is left as it is. The next missing-title string
    that this company does not already use is inserted instead. ``None``
    means every blank string is already taken, so the caller must not link.
    """
    application, created = _create_position(
        company_repo, app_repo, company_name, PENDING_POSITION
    )
    if not _is_rejected(application):
        return application, created
    company = _company_for_create(company_repo, company_name)
    for position in _OTHER_BLANK_POSITIONS:
        if app_repo.find_by_company_and_position(company.id, position) is not None:
            continue
        return app_repo.find_or_create(company.id, position), True
    return None, False


def _link_known_title(
    company_repo: CompanyRepository,
    app_repo: ApplicationRepository,
    company_name: str,
    position_name: str,
    apps: list[Application],
    *,
    creating: bool,
    received: datetime | None,
) -> LinkResult:
    target = normalize_title(position_name)
    strict = [row for row in apps if _known_title(row) and normalize_title(row.position) == target]
    if strict:
        return LinkResult(application=_oldest(strict), created=False, needs_review=False)

    loose_key = normalize_title(position_name, loose=True)
    loose: list[Application] = []
    if loose_key:
        loose = [
            row
            for row in apps
            if _known_title(row) and normalize_title(row.position, loose=True) == loose_key
        ]
    if len(loose) == 1:
        return LinkResult(application=loose[0], created=False, needs_review=False)
    if len(loose) > 1:
        return LinkResult(needs_review=True, application_ids=_ids(loose))

    missing = [row for row in apps if title_is_missing(row.position)]
    # Count blanks before dropping rejected ones. One rejected Pending title
    # beside an open blank is ambiguous, and filling the open row would hide
    # that choice. Every blank is a review candidate.
    if len(missing) > 1:
        return LinkResult(needs_review=True, application_ids=_ids(missing))

    fillable = [row for row in missing if not _is_rejected(row)]
    if len(fillable) == 1:
        # A later email, or the first one that names the role, fills the blank.
        # A rejection may name a blank that is not yet rejected. A further
        # rejection does not rename an already-rejected Pending title; that
        # email goes to review and the position stays as it is.
        # last_updated has onupdate=now(). Leaving it out of this UPDATE stamps
        # wall-clock now, and a rejection already in the inbox is then older
        # than that stamp, so the stage stays applied.
        fillable[0].position = position_name
        flag_modified(fillable[0], "last_updated")
        return LinkResult(application=fillable[0], created=False, needs_review=False)

    if creating:
        application, created = _create_position(
            company_repo, app_repo, company_name, position_name
        )
        return LinkResult(application=application, created=created, needs_review=False)

    candidates = [row for row in apps if _open_in_window(row, received)] or apps
    return LinkResult(needs_review=True, application_ids=_ids(candidates))


def _suggestions(company_repo: CompanyRepository, company_name: str) -> list[JobSuggestion]:
    session = getattr(company_repo, "session", None)
    if session is None:
        return []
    rows = _rows(session.query(JobSuggestion).all())
    target = normalize_company(company_name)
    found = []
    for row in rows:
        if getattr(row, "dismissed", False):
            continue
        if normalize_company(getattr(row, "company_name", None)) == target:
            found.append(row)
    return found


def _finder_application(application: Application) -> bool:
    """True when the row was recorded from the finder apply action.

    That endpoint stores the apply URL as the first line of notes.
    """
    notes = (application.notes or "").strip()
    return notes.startswith("http://") or notes.startswith("https://")


def _title_choices(
    company_repo: CompanyRepository,
    company_name: str,
    apps: list[Application],
) -> list[dict]:
    """One entry per distinct title from a saved suggestion or a finder application."""
    choices: dict[str, dict] = {}
    for suggestion in _suggestions(company_repo, company_name):
        title = (suggestion.title or "").strip()
        key = normalize_title(title)
        if not key or title_is_missing(title):
            continue
        choices.setdefault(
            key,
            {"title": title, "suggestion_id": suggestion.id, "application_id": None},
        )
    for application in apps:
        if not _finder_application(application) or not _known_title(application):
            continue
        if str(canonicalize_stage(application.stage) or application.stage).lower() == "rejected":
            continue
        key = normalize_title(application.position)
        if not key:
            continue
        current = choices.get(key)
        if current is None:
            choices[key] = {
                "title": application.position,
                "suggestion_id": None,
                "application_id": application.id,
            }
        elif current["application_id"] is None:
            current["application_id"] = application.id
    return list(choices.values())


def _notes_for_suggestion(suggestion: JobSuggestion) -> str:
    from app.services.job_finder import _posting_notes

    return _posting_notes(suggestion.apply_url, suggestion.pay)


def _link_missing_title(
    company_repo: CompanyRepository,
    app_repo: ApplicationRepository,
    company_name: str,
    apps: list[Application],
    *,
    creating: bool,
    received: datetime | None,
) -> LinkResult:
    open_apps = [row for row in apps if _open_in_window(row, received)]
    if len(open_apps) == 1:
        return LinkResult(application=open_apps[0], created=False, needs_review=False)
    if len(open_apps) > 1:
        return LinkResult(needs_review=True, application_ids=_ids(open_apps))
    if not creating:
        return LinkResult(needs_review=True, application_ids=_ids(apps))

    choices = _title_choices(company_repo, company_name, apps)
    if len(choices) == 1:
        choice = choices[0]
        if choice["application_id"] is not None:
            chosen = next((row for row in apps if row.id == choice["application_id"]), None)
            if chosen is not None:
                return LinkResult(application=chosen, created=False, needs_review=False)
        application, created = _create_position(
            company_repo, app_repo, company_name, choice["title"]
        )
        if created and choice["suggestion_id"] is not None:
            suggestion = next(
                (
                    row
                    for row in _suggestions(company_repo, company_name)
                    if row.id == choice["suggestion_id"]
                ),
                None,
            )
            if suggestion is not None:
                application.notes = _notes_for_suggestion(suggestion)
        return LinkResult(application=application, created=created, needs_review=False)

    application, created = _create_blank_application(
        company_repo, app_repo, company_name
    )
    if application is None:
        # Every blank name is already a row, and the open one is rejected.
        # Linking would keep the new confirmation rejected.
        application_ids = [
            choice["application_id"] for choice in choices if choice["application_id"]
        ]
        suggestion_ids = [
            choice["suggestion_id"] for choice in choices if choice["suggestion_id"]
        ]
        return LinkResult(
            needs_review=True,
            application_ids=application_ids,
            suggestion_ids=suggestion_ids,
        )
    if len(choices) > 1:
        application_ids = [
            choice["application_id"] for choice in choices if choice["application_id"]
        ]
        suggestion_ids = [
            choice["suggestion_id"] for choice in choices if choice["suggestion_id"]
        ]
        return LinkResult(
            application=application,
            created=created,
            needs_review=True,
            application_ids=application_ids,
            suggestion_ids=suggestion_ids,
        )
    return LinkResult(application=application, created=created, needs_review=False)
