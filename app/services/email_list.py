"""Server-side filters for the emails list.

Labels match the emails page. Needs review is every stored row with
``needs_review`` that is still unmatched: unlinked, or linked only as a
placeholder that still has review choices. A linked row with no choices
stays out of that queue. All (no label) is unfiltered.
"""

from __future__ import annotations

from sqlalchemy import and_, case, func, or_

from app.db.models import Email, EmailAnalysis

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


def classification_clause(label: str):
    stage = _stage_expr()
    not_review = EmailAnalysis.needs_review.is_(False)
    is_app = EmailAnalysis.is_application.is_(True)
    if label == "Needs review":
        # A title-less confirmation can be linked to a "Pending title" row
        # and still carry the choices the person has to make. Hiding that
        # row leaves the placeholder in place with no way to pick a title.
        return and_(
            EmailAnalysis.needs_review.is_(True),
            or_(
                EmailAnalysis.application_id.is_(None),
                EmailAnalysis.review_candidates.isnot(None),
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
