"""Reclassify stored emails under the non-job rules.

Counts only. Callers must not log sender, subject, or body.
A linked email is left alone. Nothing is deleted.
"""

from __future__ import annotations

from sqlalchemy.orm import Session, joinedload

from app.db.models import Email
from app.email_client.application_signals import is_non_job_noise


def reclassify_session(session: Session, *, apply: bool) -> dict[str, int]:
    """Count how stored rows would move. Write only when ``apply`` is true.

    ``needs_review_to_not_relevant`` is mail leaving the review queue.
    ``application_to_not_relevant`` is an unlinked false application that
    was not already in the queue. ``kept_needs_review`` is unmatched
    job-related mail. ``linked_left_alone`` is already attached to an
    application and is not changed.
    """
    counts = {
        "emails": 0,
        "unchanged": 0,
        "linked_left_alone": 0,
        "needs_review_to_not_relevant": 0,
        "application_to_not_relevant": 0,
        "kept_needs_review": 0,
    }
    rows = session.query(Email).options(joinedload(Email.analysis)).all()
    for email in rows:
        counts["emails"] += 1
        analysis = email.analysis
        if analysis is None:
            counts["unchanged"] += 1
            continue
        if analysis.application_id is not None:
            counts["linked_left_alone"] += 1
            continue
        action = _action(email.sender, email.subject, email.body, analysis)
        counts[action] += 1
        if apply and action in {
            "needs_review_to_not_relevant",
            "application_to_not_relevant",
        }:
            _mark_not_relevant(analysis)
    if apply:
        session.flush()
    return counts


def _action(sender: str, subject: str | None, body: str | None, analysis) -> str:
    noise = is_non_job_noise(sender, subject, body)
    if noise and analysis.needs_review:
        return "needs_review_to_not_relevant"
    if analysis.needs_review and not analysis.is_application:
        return "needs_review_to_not_relevant"
    if noise and analysis.is_application:
        return "application_to_not_relevant"
    if analysis.needs_review:
        return "kept_needs_review"
    return "unchanged"


def _mark_not_relevant(analysis) -> None:
    analysis.is_application = False
    analysis.needs_review = False
    analysis.confidence = "medium"
    analysis.review_candidates = None
