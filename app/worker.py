"""
Standalone worker entry point — runs the email pipeline and exits.

Usage
-----
Local:      python -m app.worker
Docker:     docker run --rm --env-file /etc/tracker.env <IMAGE> python -m app.worker
Cron:       0 7,12,17,20 * * 1-5
            docker run --rm --env-file /etc/tracker.env <IMAGE> python -m app.worker

Configuration is entirely env-based (no CLI flags). Required vars: DATABASE_URL,
EMAIL_USER, EMAIL_PASS. Optional worker knobs: EMAIL_LIMIT, IMAP_SERVER,
IMAP_TIMEOUT_SECONDS, MAX_EMAILS_PER_RUN, STALE_RUN_TTL_MINUTES, LLM_PROVIDER,
GROQ_API_KEY. See app/config.py for defaults.

API-triggered runs pass worker_run_id for a row already created as 'queued'; the worker
claims it (queued → running) before IMAP/LLM work begins. Cron/manual runs insert a
queued row then claim it in-process. Stale queued/running rows are reconciled at startup
via WorkerRunRepository.

Exit codes
----------
EXIT_OK          (0)  — pipeline completed (even if 0 emails processed)
EXIT_NO_SLOT     (2)  — another run is active; this invocation is a no-op (cron-safe)
EXIT_CONFIG      (3)  — fatal configuration error before any IMAP/DB work
EXIT_PIPELINE    (1)  — unexpected pipeline failure; WorkerRun row marked 'failed'
"""
import logging
import sys
from datetime import UTC, datetime, timedelta

from app.config import get_settings
from app.db import models
from app.db.database import SessionLocal, engine
from app.db.ensure_schema import apply_imap_fetch_failures, apply_pending_title_duplicates
from app.db.repositories.analysis_repo import AnalysisRepository
from app.db.repositories.application_repo import ApplicationRepository, as_naive_utc
from app.db.repositories.company_repo import CompanyRepository
from app.db.repositories.email_repo import EmailRepository
from app.db.repositories.imap_fetch_failure_repo import ImapFetchFailureRepository
from app.db.repositories.worker_run_repo import WorkerRunRepository
from app.email_client.client import get_latest_uid, get_uid_received_date
from app.llm.base import EmailClassification
from app.llm.factory import build_classifier
from app.services.application_matcher import (
    UNKNOWN_COMPANY,
    UNKNOWN_POSITION,
    apply_link_review,
    link_application_email,
)
from app.services.email_service import EmailProcessor
from app.services.name_normalization import normalize_company, normalize_title
from app.services.worker_runtime import get_effective_max_emails

# ---------------------------------------------------------------------------
# Exit codes — documented in module docstring above.
# ---------------------------------------------------------------------------
EXIT_OK = 0
EXIT_PIPELINE = 1
EXIT_NO_SLOT = 2
EXIT_CONFIG = 3
UID_STALE_DAYS = 30
# Widths from app.db.models. Postgres rejects a longer value, the run exits
# before last_processed_uid moves, and every later check dies on that same row.
_MESSAGE_ID_MAX = 512
_SENDER_MAX = 255
_SUBJECT_MAX = 1000
_COMPANY_MAX = 255
_POSITION_MAX = 500
_STAGE_MAX = 50
_MODEL_MAX = 100
_MISSING_SENDER = "(unknown sender)"

logger = logging.getLogger(__name__)


def _fit_column(value: str | None, limit: int, *, default: str | None = None) -> str | None:
    """Strip and clip text to a column width. Blank becomes ``default``."""
    text = (value or "").strip()
    if not text:
        return default
    return text[:limit]


def _same_saved_role(company_name: str, position_name: str, application) -> bool:
    """True when this email names the same employer and strict title."""
    company = getattr(application, "company", None)
    stored_company = getattr(company, "name", None) if company is not None else None
    if normalize_company(company_name) != normalize_company(stored_company):
        return False
    email_title = normalize_title(position_name)
    saved_title = normalize_title(getattr(application, "position", None))
    if not email_title or not saved_title:
        return False
    return email_title == saved_title


def _parked_for(application, parked: list[dict]) -> list[dict]:
    return [
        item
        for item in parked
        if _same_saved_role(item["company_name"], item["position_name"], application)
    ]


def _attach_parked(
    application,
    parked: list[dict],
    app_repo,
    analysis_repo,
    *,
    rewind: bool,
) -> None:
    """Link earlier mail from this run that names the application just saved."""
    matched = _parked_for(application, parked)
    if rewind and matched:
        earliest = min(item["received"] for item in matched)
        application.last_updated = as_naive_utc(earliest) - timedelta(seconds=1)
        application.stage = "applied"
    for item in matched:
        analysis_repo.link_to_application(item["analysis"], application.id)
        item["analysis"].needs_review = False
        item["analysis"].review_candidates = None
        app_repo.update_stage(
            application,
            item["stage"],
            item["received"],
            subject=item.get("subject"),
            body=item.get("body"),
            date_missing=bool(item.get("date_missing")),
        )
        parked.remove(item)


def _anchor_new_application(
    application,
    parked: list[dict],
    received: datetime,
    stage: str | None,
    app_repo,
    analysis_repo,
) -> None:
    """Give earlier mail in this run a chance to record its stage first.

    A new row is stamped last_updated=now by the database. That is newer than
    every saved email, so update_stage would treat the rest of this run —
    including an earlier interview — as older and leave the creating email's
    stage in place. Replay the earlier mail, then the caller records this one.
    """
    if not _parked_for(application, parked):
        application.last_updated = as_naive_utc(received)
        if stage:
            application.stage = stage
        return
    _attach_parked(application, parked, app_repo, analysis_repo, rewind=True)


def _as_utc(value: datetime) -> datetime:
    if value.tzinfo is None or value.tzinfo.utcoffset(value) is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def _cursor_recorded_recently(recorded_at: datetime | None) -> bool:
    """True when the UID cursor was saved within UID_STALE_DAYS.

    The Date header of the saved message is not that age. A message moved
    into the inbox, or delivered late, keeps its original Date on a new UID.
    Treating that Date as a stale cursor jumps to the mailbox head and drops
    every message that arrived after it.
    """
    if not isinstance(recorded_at, datetime):
        return False
    return _as_utc(recorded_at) >= datetime.now(UTC) - timedelta(days=UID_STALE_DAYS)


def _received_at(email_data, *, missing: datetime) -> datetime:
    """UTC time of one fetched email. A missing Date header sorts as ``missing``."""
    received = email_data.date or missing
    if received.tzinfo is None or received.tzinfo.utcoffset(received) is None:
        return received.replace(tzinfo=UTC)
    return received.astimezone(UTC)


def _sort_chronologically(emails: list) -> list:
    """Oldest first, so stage updates see mailbox order.

    Incremental IMAP fetch is newest-first. ``update_stage`` ignores an email
    that is not strictly newer than ``last_updated`` and still saves it, so
    the next run treats it as a duplicate. In one check that contains both a
    February interview and a March "application viewed" (stage applied), the
    March message is processed first, moves the clock to March, and the
    interview never advances the stage.
    """
    missing = datetime.now(UTC)
    return sorted(emails, key=lambda email_data: _received_at(email_data, missing=missing))


def _resolve_uid_cursor(last_processed_uid: int, imap_timeout_seconds: int) -> int:
    """Reset tracked UID to mailbox head when the tracked email is stale/missing."""
    if last_processed_uid <= 0:
        return 0

    tracked_email_date = get_uid_received_date(last_processed_uid, timeout=imap_timeout_seconds)
    latest_uid: int | None = None

    if tracked_email_date is None:
        latest_uid = get_latest_uid(timeout=imap_timeout_seconds)
        if latest_uid is not None:
            logger.info(
                (
                    "UID cursor reset: tracked uid=%d not found/date unavailable; "
                    "jumping to latest uid=%d"
                ),
                last_processed_uid,
                latest_uid,
            )
            return latest_uid
        logger.warning(
            (
                "UID cursor check skipped: tracked uid=%d date unavailable and "
                "latest uid could not be determined"
            ),
            last_processed_uid,
        )
        return last_processed_uid

    tracked_email_date_utc = (
        tracked_email_date.replace(tzinfo=UTC)
        if tracked_email_date.tzinfo is None
        else tracked_email_date.astimezone(UTC)
    )
    stale_threshold = datetime.now(UTC) - timedelta(days=UID_STALE_DAYS)
    if tracked_email_date_utc >= stale_threshold:
        return last_processed_uid

    latest_uid = get_latest_uid(timeout=imap_timeout_seconds)
    if latest_uid is not None:
        logger.info(
            (
                "UID cursor reset: tracked uid=%d email_date=%s older than %d days; "
                "jumping to latest uid=%d"
            ),
            last_processed_uid,
            tracked_email_date_utc.isoformat(),
            UID_STALE_DAYS,
            latest_uid,
        )
        return latest_uid

    logger.warning(
        "UID cursor stale: tracked uid=%d email_date=%s but latest uid unavailable; keeping cursor",
        last_processed_uid,
        tracked_email_date_utc.isoformat(),
    )
    return last_processed_uid


def _parse_uid(value) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _uid_list(values) -> list[int]:
    if not isinstance(values, list):
        return []
    parsed: list[int] = []
    for value in values:
        uid = _parse_uid(value)
        if uid is not None:
            parsed.append(uid)
    return parsed


def _uids_in(emails) -> list[int]:
    if not isinstance(emails, list):
        return []
    parsed: list[int] = []
    for email in emails:
        uid = _parse_uid(getattr(email, "uid", None))
        if uid is not None:
            parsed.append(uid)
    return parsed


def _record_timeouts(failure_repo, uids: list[int], attempted_at: datetime, run_id: int | None):
    """Store each timeout. Log once when a UID reaches the attempt cap."""
    notes = []
    for uid in uids:
        note = failure_repo.note_timeout(uid, attempted_at)
        notes.append(note)
        if note.just_gave_up:
            logger.warning(
                "run_id=%s giving up on IMAP uid=%s after %d failed attempts",
                run_id,
                note.uid,
                note.attempt_count,
            )
    return notes


def _validate_config(settings) -> str | None:
    """Return an error message if config is fatally invalid, else None."""
    valid_providers = ("groq", "ollama")
    provider = (settings.llm_provider or "").strip().lower()
    if provider not in valid_providers:
        return (
            f"Invalid LLM_PROVIDER={settings.llm_provider!r}. "
            f"Expected one of: {valid_providers}. Set the env var and retry."
        )
    if provider == "groq" and not settings.groq_api_key:
        return (
            "LLM_PROVIDER=groq but GROQ_API_KEY is not set. "
            "Provide the key or switch to LLM_PROVIDER=ollama."
        )
    return None


def run(
    worker_run_id: int | None = None,
    backfill_from: datetime | None = None,
    backfill_to: datetime | None = None,
    backfill_max_emails: int | None = None,
) -> int:
    """Run the email pipeline. Returns an EXIT_* code."""
    logger.info("Worker starting — Job Application Email Pipeline")

    try:
        settings = get_settings()
    except Exception as exc:
        logger.critical("Failed to load settings: %s", exc)
        return EXIT_CONFIG

    config_error = _validate_config(settings)
    if config_error:
        logger.critical("Configuration error: %s", config_error)
        return EXIT_CONFIG

    logger.info("Config: %s", settings.safe_summary())

    try:
        models.Base.metadata.create_all(bind=engine)
        apply_imap_fetch_failures(engine)
        apply_pending_title_duplicates(engine)
    except Exception as exc:
        logger.critical("Cannot connect to database: %s", exc)
        return EXIT_CONFIG

    session = SessionLocal()
    worker_run = None
    run_id: int | None = None
    run_repo = WorkerRunRepository(session)
    processor = None
    try:
        run_repo.reconcile_stale_worker_runs(max_age_minutes=settings.stale_run_ttl_minutes)
        session.commit()
        # A failed check or a date-window backfill leaves last_processed_uid
        # null. That row is the newest run. Treating it as the cursor restarts
        # at UID 1, and its finished_at would make the real cursor look fresh.
        uid_run = run_repo.get_latest_processed_run()
        last_processed_uid = (
            int(uid_run.last_processed_uid)
            if uid_run is not None and uid_run.last_processed_uid is not None
            else 0
        )
        recorded_at = (
            uid_run.finished_at if uid_run is not None and last_processed_uid > 0 else None
        )
        backfill_mode = backfill_from is not None
        # Backfill is date-window driven. A cursor saved in the last 30 days
        # stays put even when the saved message's Date header is older: the
        # header is when the message was written, not when we stored the UID.
        # The date lookup still runs when that saved cursor is itself older.
        if backfill_mode or _cursor_recorded_recently(recorded_at):
            cursor_uid = last_processed_uid
        else:
            cursor_uid = _resolve_uid_cursor(
                last_processed_uid, settings.imap_timeout_seconds
            )
        since_uid = 1 if backfill_mode else cursor_uid + 1
        highest_uid = cursor_uid

        if worker_run_id is not None:
            worker_run = run_repo.get_by_id(worker_run_id)
            if worker_run is None:
                logger.error("WorkerRun id=%s not found — aborting.", worker_run_id)
                return EXIT_PIPELINE
            worker_run = run_repo.claim_if_queued(worker_run.id)
            if worker_run is None:
                logger.error(
                    "WorkerRun id=%s could not be claimed (not in queued state).", worker_run_id
                )
                return EXIT_NO_SLOT
            session.commit()
            logger.info("Claimed API-triggered WorkerRun id=%s", worker_run.id)
        else:
            worker_run = run_repo.try_create_queued_run()
            if worker_run is None:
                logger.info(
                    "No WorkerRun slot available (another job is active) — exiting gracefully."
                )
                return EXIT_NO_SLOT
            worker_run = run_repo.claim_if_queued(worker_run.id)
            if worker_run is None:
                logger.error("Could not claim newly enqueued WorkerRun — aborting.")
                return EXIT_PIPELINE
            session.commit()
            logger.info("Created and claimed cron/manual WorkerRun id=%s", worker_run.id)

        run_id = worker_run.id
        # Prefer the higher of the two config caps so MAX_EMAILS_PER_RUN
        # is not capped by legacy EMAIL_LIMIT, then apply runtime override.
        configured_limit = max(settings.max_emails_per_run, settings.email_limit)
        default_limit = get_effective_max_emails(configured_limit)
        effective_limit = backfill_max_emails if backfill_max_emails is not None else default_limit
        if backfill_mode:
            logger.info(
                "run_id=%s backfill fetching up to %d emails from_date=%s to_date=%s",
                worker_run.id,
                effective_limit,
                backfill_from.isoformat(),
                backfill_to.isoformat() if backfill_to else "now",
            )
        else:
            logger.info(
                "run_id=%s fetching up to %d emails since_uid=%d",
                worker_run.id,
                effective_limit,
                since_uid,
            )

        failure_repo = ImapFetchFailureRepository(session)
        deferred_uids = [] if backfill_mode else failure_repo.deferred_uids(cursor_uid)
        window_failed: list[int] = []
        window_uids: set[int] = set()
        classifier = build_classifier(settings)
        processor = EmailProcessor(classifier)
        processor.fetch_emails(
            effective_limit,
            since_uid=since_uid,
            from_date=backfill_from,
            to_date=backfill_to,
        )
        window_failed = _uid_list(getattr(processor, "failed_uids", None))
        # Parsed rows are not the whole window. A missing Message-ID is skipped
        # on purpose and never appears in email_list. Treating that as an empty
        # inbox holds the cursor, and a full window of skipped mail then hides
        # every later message. A FETCH that did not return the message, or an
        # unexpected parse error, stays in failed_uids so the cursor cannot
        # jump unread mail.
        searched_uids = _uid_list(getattr(processor, "searched_uids", None))
        window_uids = set(searched_uids) or set(
            _uids_in(getattr(processor, "email_list", None))
        )
        if deferred_uids:
            processor.fetch_deferred_uids(deferred_uids)
        processor.analyze_emails()
        # Newest-first fetch would let a later applied email hide an earlier
        # interview or offer in this same batch. See _sort_chronologically.
        processor.email_list = _sort_chronologically(processor.email_list)

        email_repo = EmailRepository(session)
        company_repo = CompanyRepository(session)
        app_repo = ApplicationRepository(session)
        analysis_repo = AnalysisRepository(session)

        saved = 0
        model_name = getattr(classifier, "model_name", "unknown")
        # Mail in this run that could not link yet. A later confirmation can
        # create the row; these are attached before that confirmation's stage
        # is recorded so an earlier interview is not dropped.
        parked: list[dict] = []

        for email_data in processor.email_list:
            uid_value = _parse_uid(getattr(email_data, "uid", None))
            if uid_value is None:
                logger.warning("run_id=%s invalid UID value=%r", run_id, email_data.uid)
            elif uid_value in window_uids and uid_value not in window_failed:
                highest_uid = max(highest_uid, uid_value)

            # emails.message_id is VARCHAR(512). A longer Message-ID is legal
            # (the header line limit is 998). Postgres rejects the insert, the
            # cursor never advances, and every later check dies on that same
            # message. Clip before the duplicate lookup so a retry matches the
            # value that was stored.
            email_data.message_id = _fit_column(email_data.message_id, _MESSAGE_ID_MAX)

            if email_repo.exists(email_data.message_id, email_data.uid):
                if uid_value is not None:
                    failure_repo.resolve(uid_value)
                logger.info(
                    "run_id=%s skipping as duplicate — message_id=%s uid=%s",
                    run_id,
                    email_data.message_id,
                    email_data.uid,
                )
                continue

            received = email_data.date or datetime.now(UTC)
            if email_data.date is None:
                mid = email_data.message_id or "(no Message-ID)"
                logger.warning(
                    "run_id=%s missing received_date for uid=%s message_id=%s",
                    run_id,
                    email_data.uid,
                    mid,
                )

            # A missing From is a real message (the parser keeps it). emails.sender
            # is NOT NULL, so inserting None aborts the run and the cursor never
            # advances past this UID. The same is true of a header or model string
            # longer than the column.
            email_data.sender = _fit_column(
                email_data.sender, _SENDER_MAX, default=_MISSING_SENDER
            )
            email_data.subject = _fit_column(email_data.subject, _SUBJECT_MAX)
            email_data.company = _fit_column(email_data.company, _COMPANY_MAX)
            email_data.position = _fit_column(email_data.position, _POSITION_MAX)
            email_data.stage = _fit_column(email_data.stage, _STAGE_MAX)

            email_record = email_repo.create(
                message_id=email_data.message_id,
                uid=email_data.uid,
                sender=email_data.sender,
                subject=email_data.subject,
                body=email_data.body,
                received_date=received,
            )

            # Only create an analysis row if LLM classification ran.
            if email_data.is_application is not None:
                classification = EmailClassification(
                    is_application=bool(email_data.is_application),
                    company=email_data.company,
                    position=email_data.position,
                    stage=email_data.stage,
                    confidence=email_data.confidence or "low",
                )
                analysis = analysis_repo.create(
                    email_id=email_record.id,
                    classification=classification,
                    model_used=_fit_column(str(model_name), _MODEL_MAX, default="unknown"),
                    worker_run_id=worker_run.id,
                )

                if email_data.is_application:
                    company_name = (email_data.company or "").strip() or UNKNOWN_COMPANY
                    position_name = (email_data.position or "").strip() or UNKNOWN_POSITION
                    result = link_application_email(
                        company_repo,
                        app_repo,
                        company_name,
                        position_name,
                        stage=email_data.stage,
                        received=received,
                    )
                    apply_link_review(analysis, result)
                    if result.application is None:
                        parked.append(
                            {
                                "analysis": analysis,
                                "company_name": company_name,
                                "position_name": position_name,
                                "stage": email_data.stage,
                                "received": received,
                                "subject": email_data.subject,
                                "body": email_data.body,
                                "date_missing": email_data.date is None,
                            }
                        )
                        logger.info(
                            "run_id=%s uid=%s needs review candidates=%s",
                            run_id,
                            email_data.uid,
                            len(result.application_ids),
                        )
                    else:
                        application = result.application
                        if result.created:
                            _anchor_new_application(
                                application,
                                parked,
                                received,
                                email_data.stage,
                                app_repo,
                                analysis_repo,
                            )
                        else:
                            _attach_parked(
                                application,
                                parked,
                                app_repo,
                                analysis_repo,
                                rewind=False,
                            )
                        analysis_repo.link_to_application(analysis, application.id)
                        # A missing Date header used to skip the stage write, so a
                        # rejection stayed "applied". Use the same timestamp stored
                        # on the email row.
                        app_repo.update_stage(
                            application,
                            email_data.stage,
                            received,
                            subject=email_data.subject,
                            body=email_data.body,
                            date_missing=email_data.date is None,
                        )
                else:
                    # The queue is only an ambiguous application match.
                    analysis.needs_review = False

            if uid_value is not None:
                failure_repo.resolve(uid_value)
            session.commit()
            saved += 1

        # Skipped UIDs are absent from email_list, so the save loop never sees
        # them. Count every searched UID whose fetch returned a message.
        failed_in_window = set(window_failed)
        for uid_value in window_uids:
            if uid_value not in failed_in_window:
                highest_uid = max(highest_uid, uid_value)

        emails_fetched = len(processor.email_list)
        applications_found = len(processor.application_emails)
        if not backfill_mode:
            # "Saved nothing" is not a second failure. A UID is deferred only
            # after a later run times out on a UID this table already recorded.
            # An empty search or a window where every fetch failed holds the
            # cursor. A window of skipped messages still advances it. Deferred
            # retries are recorded separately and cannot pull the cursor backward.
            attempted_at = datetime.now(UTC)
            if not window_uids:
                worker_run.last_processed_uid = cursor_uid
                if window_failed:
                    logger.warning(
                        (
                            "run_id=%s IMAP fetch failed for uid(s)=%s; "
                            "cursor stays at %d"
                        ),
                        run_id,
                        ",".join(str(uid) for uid in sorted(set(window_failed))),
                        cursor_uid,
                    )
                    _record_timeouts(failure_repo, window_failed, attempted_at, run_id)
            else:
                notes = _record_timeouts(
                    failure_repo, window_failed, attempted_at, run_id
                )
                first_time = [note.uid for note in notes if not note.existed_before]
                repeated = [note for note in notes if note.existed_before]
                if first_time:
                    proposed = max(cursor_uid, min(first_time) - 1)
                else:
                    proposed = max(cursor_uid, highest_uid)
                if proposed < cursor_uid:
                    proposed = cursor_uid
                worker_run.last_processed_uid = proposed
                if first_time:
                    logger.warning(
                        (
                            "run_id=%s IMAP fetch failed for uid(s)=%s; "
                            "cursor stays at %d so they are retried"
                        ),
                        run_id,
                        ",".join(str(uid) for uid in sorted(first_time)),
                        proposed,
                    )
                moved = [
                    note.uid
                    for note in repeated
                    if note.uid <= proposed and not note.just_gave_up
                ]
                if moved:
                    logger.warning(
                        (
                            "run_id=%s IMAP uid(s)=%s timed out again; "
                            "cursor is %d and those uids stay deferred"
                        ),
                        run_id,
                        ",".join(str(uid) for uid in sorted(moved)),
                        proposed,
                    )
            already_recorded = set(window_failed)
            deferred_failed = [
                uid
                for uid in _uid_list(getattr(processor, "failed_uids", None))
                if uid not in already_recorded
            ]
            _record_timeouts(failure_repo, deferred_failed, attempted_at, run_id)
        run_repo.complete(worker_run, emails_fetched, applications_found, saved)
        session.commit()

    except Exception as exc:
        if worker_run is not None:
            wid = run_id if run_id is not None else worker_run.id
            try:
                session.rollback()
                wr = run_repo.get_by_id(wid)
                if wr is not None:
                    run_repo.fail(wr, str(exc))
                    session.commit()
            except Exception as secondary:
                logger.error(
                    "Failed to persist WorkerRun failure state: %s",
                    secondary,
                    exc_info=True,
                )
        logger.exception("Pipeline failed: %s", exc)
        return EXIT_PIPELINE
    finally:
        session.close()

    logger.info(
        "run_id=%s completed — fetched=%s applications=%s saved=%s high_conf=%s needs_review=%s",
        run_id,
        emails_fetched,
        applications_found,
        saved,
        len(processor.get_high_confidence()),
        len(processor.get_needs_review()),
    )
    return EXIT_OK


def main() -> None:
    """Entry point for `python -m app.worker`. Exits with appropriate code."""
    from app.logging_config import configure_logging
    configure_logging()
    sys.exit(run())


if __name__ == "__main__":
    main()
