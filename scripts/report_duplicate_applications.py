"""List application rows that collapse to the same employer and title.

Read-only. This script does not merge, update, or delete any row.

Usage
-----
    python -m scripts.report_duplicate_applications
    python -m scripts.report_duplicate_applications --counts-only

``DATABASE_URL`` is read from the environment (or ``.env`` via app settings).
The connection runs in a read-only transaction on PostgreSQL.
"""

from __future__ import annotations

import argparse
import sys

from sqlalchemy import text
from sqlalchemy.orm import Session

from app.db.models import Application
from app.services.name_normalization import normalize_company, normalize_title


def _company_name(application: Application) -> str:
    company = application.company
    if company is None:
        return ""
    return company.name or ""


def duplicate_report(session: Session) -> dict:
    """Group applications that share a normalized employer and title.

    Strict groups match abbreviations and legal suffixes. Loose groups also
    ignore seniority and level words. A row is an extra when it is not the
    first row in its group. Nothing is written.
    """
    rows = session.query(Application).all()
    strict: dict[tuple[str, str], list[int]] = {}
    loose: dict[tuple[str, str], list[int]] = {}
    for row in rows:
        company = normalize_company(_company_name(row)) or "(missing company)"
        title = normalize_title(row.position) or "(missing title)"
        loose_title = normalize_title(row.position, loose=True) or "(missing title)"
        strict.setdefault((company, title), []).append(row.id)
        loose.setdefault((company, loose_title), []).append(row.id)

    def _groups(buckets: dict[tuple[str, str], list[int]]) -> list[dict]:
        found = []
        for (company, title), ids in sorted(buckets.items()):
            if len(ids) < 2:
                continue
            found.append(
                {
                    "company": company,
                    "title": title,
                    "count": len(ids),
                    "application_ids": sorted(ids),
                }
            )
        return found

    strict_groups = _groups(strict)
    loose_groups = _groups(loose)
    return {
        "applications": len(rows),
        "strict_duplicate_groups": len(strict_groups),
        "strict_extra_rows": sum(group["count"] - 1 for group in strict_groups),
        "loose_duplicate_groups": len(loose_groups),
        "loose_extra_rows": sum(group["count"] - 1 for group in loose_groups),
        "strict_groups": strict_groups,
        "loose_groups": loose_groups,
    }


def _print_report(report: dict, *, counts_only: bool) -> None:
    print(f"applications: {report['applications']}")
    print(f"strict_duplicate_groups: {report['strict_duplicate_groups']}")
    print(f"strict_extra_rows: {report['strict_extra_rows']}")
    print(f"loose_duplicate_groups: {report['loose_duplicate_groups']}")
    print(f"loose_extra_rows: {report['loose_extra_rows']}")
    if counts_only:
        return
    for label, groups in (
        ("strict", report["strict_groups"]),
        ("loose", report["loose_groups"]),
    ):
        for group in groups:
            ids = ",".join(str(item) for item in group["application_ids"])
            print(
                f"{label}\t{group['count']}\t{group['company']}\t{group['title']}\t{ids}"
            )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="List duplicate application groups.")
    parser.add_argument(
        "--counts-only",
        action="store_true",
        help="Print counts and omit company, title, and ids.",
    )
    args = parser.parse_args(argv)

    from app.config import get_settings
    from app.db.database import SessionLocal, engine

    # Fail before opening a session when the URL was never configured.
    get_settings()
    session = SessionLocal()
    try:
        if engine.dialect.name == "postgresql":
            session.execute(text("SET TRANSACTION READ ONLY"))
        report = duplicate_report(session)
        session.rollback()
    finally:
        session.close()
    _print_report(report, counts_only=args.counts_only)
    return 0


if __name__ == "__main__":
    sys.exit(main())
