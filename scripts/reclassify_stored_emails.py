"""Reclassify stored emails that are obvious non-job mail.

The default is a dry run. It prints counts and does not write.
``--apply`` updates those rows. Linked emails are left alone.
No sender, subject, or body is printed.

Usage
-----
    python -m scripts.reclassify_stored_emails --dry-run
    python -m scripts.reclassify_stored_emails --apply

``DATABASE_URL`` is read from the environment (or ``.env`` via app settings).
Run this against a local database or a copy. Do not point it at production
until the dry-run counts have been reviewed.
"""

from __future__ import annotations

import argparse
import sys

from sqlalchemy.orm import Session

from app.services.review_reclass import reclassify_session

_COUNT_KEYS = (
    "emails",
    "unchanged",
    "linked_left_alone",
    "needs_review_to_not_relevant",
    "application_to_not_relevant",
    "kept_needs_review",
)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Reclassify stored non-job emails. Prints counts only."
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--dry-run",
        action="store_true",
        help="Print counts and do not write. This is the default.",
    )
    mode.add_argument(
        "--apply",
        action="store_true",
        help="Update matching rows. Still prints counts only.",
    )
    return parser.parse_args(argv)


def print_counts(counts: dict[str, int], *, dry_run: bool) -> None:
    for key in _COUNT_KEYS:
        print(f"{key}: {counts[key]}")
    print(f"dry_run: {str(dry_run).lower()}")


def run(session: Session, *, apply: bool) -> dict[str, int]:
    counts = reclassify_session(session, apply=apply)
    if apply:
        session.commit()
    else:
        session.rollback()
    return counts


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    apply = bool(args.apply)

    from app.config import get_settings
    from app.db.database import SessionLocal

    get_settings()
    session = SessionLocal()
    try:
        counts = run(session, apply=apply)
    finally:
        session.close()
    print_counts(counts, dry_run=not apply)
    return 0


if __name__ == "__main__":
    sys.exit(main())
