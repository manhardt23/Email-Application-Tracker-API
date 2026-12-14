"""Server-side filters for the emails list.

Labels match the emails page. Needs review is every stored row with
``needs_review`` that is still unmatched: unlinked, or linked to an
application whose title is missing and whose ``review_candidates`` list
at least one application or suggestion id. A row linked to a titled
application stays out of that queue. All (no label) is unfiltered.
"""

from __future__ import annotations

from sqlalchemy import and_, case, exists, func, or_, select
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.sql.elements import ColumnElement
from sqlalchemy.types import Boolean

from app.db.models import Application, Email, EmailAnalysis
from app.services.application_matcher import title_missing_clause

LABELS = (
    "Interview invite",
    "Acknowledgement",
    "Offer",
    "Rejection",
    "Needs review",
    "Not relevant",
)


def parse_classification(value: str | None) -> str | None:
    if value is None:
        return None
    text = value.strip()
    if not text or text.lower() == "all":
        return None
    for label in LABELS:
        if text.lower() == label.lower():
            return label
    raise ValueError(text)


def search_clause(q: str | None):
    if q is None:
        return None
    text = q.strip().lower()
    if not text:
        return None
    escaped = text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    term = f"%{escaped}%"
    return or_(
        func.lower(Email.sender).like(term, escape="\\"),
        func.lower(func.coalesce(Email.subject, "")).like(term, escape="\\"),
    )


def _stage_expr():
    """Same order as the emails page ``canonicalStage``."""
    stage = func.lower(func.trim(func.coalesce(EmailAnalysis.detected_stage, "")))
    exact = stage.in_(["applied", "rejected", "interview", "offer", "assessment", "other"])
    rejected = or_(
        stage.like("%reject%"),
        stage.like("%declin%"),
        stage.like("%not selected%"),
        stage.like("%not moving forward%"),
        stage.like("%unsuccessful%"),
        stage.like("%other candidates%"),
    )
    assessment = or_(
        stage.like("%assess%"),
        stage.like("%take-home%"),
        stage.like("%take home%"),
        stage.like("%coding challenge%"),
        stage.like("%hackerrank%"),
        stage.like("%codility%"),
    )
    interview = or_(
        stage.like("%interview%"),
        stage.like("%phone screen%"),
        stage.like("%onsite%"),
        stage.like("%on-site%"),
        stage.like("%on site%"),
        stage.like("%screening%"),
    )
    applied = or_(
        stage.like("%appl%"),
        stage.like("%received%"),
        stage.like("%submitted%"),
        stage.like("%under review%"),
    )
    blank = or_(stage == "", stage.in_(["null", "none", "n/a"]))
    return case(
        (blank, None),
        (exact, stage),
        (rejected, "rejected"),
        (stage.like("%offer%"), "offer"),
        (assessment, "assessment"),
        (interview, "interview"),
        (applied, "applied"),
        else_=None,
    )


class ReviewCandidatesHaveIds(ColumnElement):
    """True when the JSON text lists at least one application or suggestion id.

    Empty objects, empty arrays, and invalid text are false. Presence of the
    column is not enough: a titled application can still have this text set.
    """

    inherit_cache = True
    type = Boolean()

    def __init__(self, column):
        super().__init__()
        self.column = column


def _id_count_sqlite(column_sql: str, key: str) -> str:
    path = f"'$.{key}'"
    return (
        "CASE WHEN json_valid("
        + column_sql
        + ") AND json_type("
        + column_sql
        + ", "
        + path
        + ") = 'array' THEN coalesce(json_array_length(json_extract("
        + column_sql
        + ", "
        + path
        + ")), 0) ELSE 0 END"
    )


def _id_count_postgres(column_sql: str, key: str) -> str:
    extracted = f"({column_sql}::json -> '{key}')"
    # The cast sits in THEN. CASE does not evaluate that branch unless
    # pg_input_is_valid is true, so invalid text does not abort the query.
    return (
        "CASE WHEN pg_input_is_valid("
        + column_sql
        + ", 'json') THEN CASE WHEN json_typeof("
        + extracted
        + ") = 'array' THEN coalesce(json_array_length("
        + extracted
        + "), 0) ELSE 0 END ELSE 0 END"
    )


@compiles(ReviewCandidatesHaveIds, "sqlite")
def _sqlite_review_ids(element, compiler, **kw):
    column_sql = compiler.process(element.column, **kw)
    return (
        "("
        + _id_count_sqlite(column_sql, "application_ids")
        + " + "
        + _id_count_sqlite(column_sql, "suggestion_ids")
        + ") > 0"
    )


@compiles(ReviewCandidatesHaveIds, "postgresql")
def _postgres_review_ids(element, compiler, **kw):
    column_sql = compiler.process(element.column, **kw)
    return (
        "("
        + _id_count_postgres(column_sql, "application_ids")
        + " + "
        + _id_count_postgres(column_sql, "suggestion_ids")
        + ") > 0"
    )


def classification_clause(label: str):
    stage = _stage_expr()
    not_review = EmailAnalysis.needs_review.is_(False)
    is_app = EmailAnalysis.is_application.is_(True)
    if label == "Needs review":
        # A title-less confirmation can be linked to a pending row and still
        # carry the choices a person has to make. Include that row only when
        # the linked title is missing and review_candidates lists at least
        # one id. A titled application stays off Review even when that
        # column is present.
        pending_with_choices = and_(
            exists(
                select(Application.id).where(
                    Application.id == EmailAnalysis.application_id,
                    title_missing_clause(Application.position),
                )
            ),
            ReviewCandidatesHaveIds(EmailAnalysis.review_candidates),
        )
        return and_(
            EmailAnalysis.needs_review.is_(True),
            or_(
                EmailAnalysis.application_id.is_(None),
                pending_with_choices,
            ),
        )
    if label == "Not relevant":
        return and_(not_review, EmailAnalysis.is_application.is_(False))
    if label == "Interview invite":
        return and_(not_review, is_app, stage.in_(["interview", "assessment"]))
    if label == "Offer":
        return and_(not_review, is_app, stage == "offer")
    if label == "Rejection":
        return and_(not_review, is_app, stage == "rejected")
    if label == "Acknowledgement":
        return and_(not_review, is_app, or_(stage.is_(None), stage.in_(["applied", "other"])))
    raise ValueError(label)
