"""
Phase 6 worker tests — exit codes, fast-fail config validation, early-exit paths.

All DB and IMAP interactions are mocked. Tests focus on:
- _validate_config() rejects bad LLM_PROVIDER / missing GROQ_API_KEY
- run() returns EXIT_CONFIG on bad config or DB failure
- run() returns EXIT_NO_SLOT when no WorkerRun slot is available
- run() returns EXIT_OK on a clean (empty) pipeline run
- run() returns EXIT_PIPELINE on unexpected exception and marks run failed
"""
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.db.models import ImapFetchFailure
from app.db.repositories.imap_fetch_failure_repo import ImapFetchFailureRepository
from app.services.worker_runtime import clear_max_emails_override, set_max_emails_override
from app.worker import (
    _MISSING_SENDER,
    EXIT_CONFIG,
    EXIT_NO_SLOT,
    EXIT_OK,
    EXIT_PIPELINE,
    _cursor_recorded_recently,
    _resolve_uid_cursor,
    _validate_config,
    run,
)


def setup_function():
    clear_max_emails_override()

# ---------------------------------------------------------------------------
# _validate_config unit tests
# ---------------------------------------------------------------------------

def _make_settings(**overrides):
    settings = MagicMock()
    settings.llm_provider = "ollama"
    settings.groq_api_key = None
    for k, v in overrides.items():
        setattr(settings, k, v)
    return settings


def test_validate_config_ollama_ok():
    assert _validate_config(_make_settings(llm_provider="ollama")) is None


def test_validate_config_groq_with_key_ok():
    assert _validate_config(_make_settings(llm_provider="groq", groq_api_key="sk-abc")) is None


def test_validate_config_invalid_provider():
    error = _validate_config(_make_settings(llm_provider="openai"))
    assert error is not None
    assert "LLM_PROVIDER" in error


def test_validate_config_groq_missing_key():
    error = _validate_config(_make_settings(llm_provider="groq", groq_api_key=None))
    assert error is not None
    assert "GROQ_API_KEY" in error


def test_validate_config_groq_empty_key():
    error = _validate_config(_make_settings(llm_provider="groq", groq_api_key=""))
    assert error is not None


@patch("app.worker.get_uid_received_date")
@patch("app.worker.get_latest_uid")
def test_resolve_uid_cursor_keeps_recent_uid(mock_latest_uid, mock_uid_date):
    recent = datetime.now(UTC) - timedelta(days=7)
    mock_uid_date.return_value = recent

    resolved = _resolve_uid_cursor(123, imap_timeout_seconds=30)

    assert resolved == 123
    mock_uid_date.assert_called_once_with(123, timeout=30)
    mock_latest_uid.assert_not_called()


@patch("app.worker.get_uid_received_date")
@patch("app.worker.get_latest_uid")
def test_resolve_uid_cursor_resets_when_tracked_uid_is_stale(mock_latest_uid, mock_uid_date):
    stale = datetime.now(UTC) - timedelta(days=45)
    mock_uid_date.return_value = stale
    mock_latest_uid.return_value = 999

    resolved = _resolve_uid_cursor(123, imap_timeout_seconds=30)

    assert resolved == 999
    mock_uid_date.assert_called_once_with(123, timeout=30)
    mock_latest_uid.assert_called_once_with(timeout=30)


def test_cursor_recorded_recently_ignores_an_old_message_date():
    """The saved message can be old on the same day the cursor was written."""
    assert _cursor_recorded_recently(datetime.now(UTC)) is True
    assert _cursor_recorded_recently(datetime.now(UTC) - timedelta(days=45)) is False
    # Naive timestamps from SQLite are UTC wall time.
    assert _cursor_recorded_recently(datetime.now(UTC).replace(tzinfo=None)) is True
    assert _cursor_recorded_recently(None) is False


@patch("app.worker.get_latest_uid")
@patch("app.worker.get_uid_received_date")
@patch("app.worker.get_settings")
def test_recent_cursor_is_kept_when_saved_message_date_is_old(
    mock_gs, mock_uid_date, mock_latest_uid
):
    """An old Date on a UID saved today must not skip mail that arrives next."""
    infra = _patch_worker_infra()
    mock_gs.return_value = infra["settings"]
    latest = SimpleNamespace(last_processed_uid=105, finished_at=datetime.now(UTC))
    infra["run_repo"].get_latest_processed_run.return_value = latest
    mock_uid_date.return_value = datetime.now(UTC) - timedelta(days=45)
    mock_latest_uid.return_value = 999

    with patch("app.worker.models"), \
         patch("app.worker.SessionLocal", return_value=infra["session"]), \
         patch("app.worker.WorkerRunRepository", return_value=infra["run_repo"]), \
         patch("app.worker.EmailRepository"), \
         patch("app.worker.CompanyRepository"), \
         patch("app.worker.ApplicationRepository"), \
         patch("app.worker.AnalysisRepository"), \
         patch("app.worker.build_classifier"), \
         patch("app.worker.EmailProcessor", return_value=infra["processor"]):
        result = run()

    assert result == EXIT_OK
    infra["processor"].fetch_emails.assert_called_once_with(
        50,
        since_uid=106,
        from_date=None,
        to_date=None,
    )
    mock_uid_date.assert_not_called()
    mock_latest_uid.assert_not_called()


@patch("app.worker.get_latest_uid")
@patch("app.worker.get_uid_received_date")
@patch("app.worker.get_settings")
def test_cursor_recorded_over_30_days_ago_still_resets(
    mock_gs, mock_uid_date, mock_latest_uid
):
    infra = _patch_worker_infra()
    mock_gs.return_value = infra["settings"]
    latest = SimpleNamespace(
        last_processed_uid=105,
        finished_at=datetime.now(UTC) - timedelta(days=45),
    )
    infra["run_repo"].get_latest_processed_run.return_value = latest
    mock_uid_date.return_value = datetime.now(UTC) - timedelta(days=45)
    mock_latest_uid.return_value = 999

    with patch("app.worker.models"), \
         patch("app.worker.SessionLocal", return_value=infra["session"]), \
         patch("app.worker.WorkerRunRepository", return_value=infra["run_repo"]), \
         patch("app.worker.EmailRepository"), \
         patch("app.worker.CompanyRepository"), \
         patch("app.worker.ApplicationRepository"), \
         patch("app.worker.AnalysisRepository"), \
         patch("app.worker.build_classifier"), \
         patch("app.worker.EmailProcessor", return_value=infra["processor"]):
        result = run()

    assert result == EXIT_OK
    infra["processor"].fetch_emails.assert_called_once_with(
        50,
        since_uid=1000,
        from_date=None,
        to_date=None,
    )
    mock_latest_uid.assert_called_once_with(timeout=30)


@patch("app.worker.get_uid_received_date")
@patch("app.worker.get_latest_uid")
def test_resolve_uid_cursor_resets_when_tracked_uid_missing(mock_latest_uid, mock_uid_date):
    mock_uid_date.return_value = None
    mock_latest_uid.return_value = 888

    resolved = _resolve_uid_cursor(123, imap_timeout_seconds=30)

    assert resolved == 888
    mock_uid_date.assert_called_once_with(123, timeout=30)
    mock_latest_uid.assert_called_once_with(timeout=30)


# ---------------------------------------------------------------------------
# run() exit code tests
# All tests patch get_settings + DB machinery so nothing real is touched.
# ---------------------------------------------------------------------------

def _good_settings():
    s = MagicMock()
    s.llm_provider = "ollama"
    s.groq_api_key = None
    s.email_limit = 10
    s.max_emails_per_run = 50
    s.stale_run_ttl_minutes = 1440
    s.imap_timeout_seconds = 30
    s.safe_summary.return_value = "provider=ollama imap_server=imap.test"
    return s


@patch("app.worker.get_settings")
def test_run_returns_exit_config_on_bad_provider(mock_gs):
    s = _good_settings()
    s.llm_provider = "invalid"
    mock_gs.return_value = s
    assert run() == EXIT_CONFIG


@patch("app.worker.get_settings")
def test_run_returns_exit_config_when_settings_raise(mock_gs):
    mock_gs.side_effect = RuntimeError("env var missing")
    assert run() == EXIT_CONFIG


@patch("app.worker.get_settings")
def test_run_returns_exit_config_on_db_failure(mock_gs):
    mock_gs.return_value = _good_settings()
    with patch("app.worker.models") as mock_models:
        mock_models.Base.metadata.create_all.side_effect = Exception("DB down")
        assert run() == EXIT_CONFIG


def _patch_worker_infra(settings=None, *, worker_run=None, create_run=True):
    """Return a dict of patches for a minimal passing run() invocation."""
    if settings is None:
        settings = _good_settings()

    mock_run_obj = MagicMock()
    mock_run_obj.id = 42
    mock_run_obj.last_processed_uid = 55

    mock_run_repo = MagicMock()
    mock_run_repo.reconcile_stale_worker_runs.return_value = None
    mock_run_repo.get_latest_run.return_value = None
    mock_run_repo.get_latest_processed_run.return_value = None
    mock_run_repo.get_latest_processed_uid.return_value = 0
    if create_run:
        mock_run_repo.try_create_queued_run.return_value = mock_run_obj
        mock_run_repo.claim_if_queued.return_value = mock_run_obj
    else:
        mock_run_repo.try_create_queued_run.return_value = None

    mock_session = MagicMock()

    mock_processor = MagicMock()
    mock_processor.email_list = []
    mock_processor.application_emails = []
    mock_processor.get_high_confidence.return_value = []
    mock_processor.get_needs_review.return_value = []

    return {
        "settings": settings,
        "run_repo": mock_run_repo,
        "session": mock_session,
        "processor": mock_processor,
        "run_obj": mock_run_obj,
    }


@patch("app.worker.get_settings")
def test_run_returns_exit_no_slot_when_no_run_available(mock_gs):
    infra = _patch_worker_infra(create_run=False)
    mock_gs.return_value = infra["settings"]

    with patch("app.worker.models"), \
         patch("app.worker.SessionLocal", return_value=infra["session"]), \
         patch("app.worker.WorkerRunRepository", return_value=infra["run_repo"]):
        result = run()

    assert result == EXIT_NO_SLOT


@patch("app.worker.get_settings")
def test_run_returns_exit_ok_on_empty_inbox(mock_gs):
    infra = _patch_worker_infra()
    mock_gs.return_value = infra["settings"]

    with patch("app.worker.models"), \
         patch("app.worker.SessionLocal", return_value=infra["session"]), \
         patch("app.worker.WorkerRunRepository", return_value=infra["run_repo"]), \
         patch("app.worker.EmailRepository"), \
         patch("app.worker.CompanyRepository"), \
         patch("app.worker.ApplicationRepository"), \
         patch("app.worker.AnalysisRepository"), \
         patch("app.worker.build_classifier"), \
         patch("app.worker.EmailProcessor", return_value=infra["processor"]):
        result = run()

    assert result == EXIT_OK
    infra["run_repo"].complete.assert_called_once()


@patch("app.worker.get_settings")
def test_run_returns_exit_pipeline_on_unexpected_exception(mock_gs):
    infra = _patch_worker_infra()
    mock_gs.return_value = infra["settings"]

    infra["run_repo"].claim_if_queued.side_effect = RuntimeError("unexpected boom")

    with patch("app.worker.models"), \
         patch("app.worker.SessionLocal", return_value=infra["session"]), \
         patch("app.worker.WorkerRunRepository", return_value=infra["run_repo"]):
        result = run()

    assert result == EXIT_PIPELINE


@patch("app.worker.get_settings")
def test_run_api_triggered_returns_exit_no_slot_when_run_not_claimable(mock_gs):
    """When worker_run_id is passed but claim fails, return EXIT_NO_SLOT."""
    infra = _patch_worker_infra()
    mock_gs.return_value = infra["settings"]

    infra["run_repo"].get_by_id.return_value = infra["run_obj"]
    infra["run_repo"].claim_if_queued.return_value = None

    with patch("app.worker.models"), \
         patch("app.worker.SessionLocal", return_value=infra["session"]), \
         patch("app.worker.WorkerRunRepository", return_value=infra["run_repo"]):
        result = run(worker_run_id=42)

    assert result == EXIT_NO_SLOT


@patch("app.worker.get_settings")
def test_run_api_triggered_returns_exit_pipeline_when_run_not_found(mock_gs):
    """When worker_run_id is passed but the row is missing, return EXIT_PIPELINE."""
    infra = _patch_worker_infra()
    mock_gs.return_value = infra["settings"]

    infra["run_repo"].get_by_id.return_value = None

    with patch("app.worker.models"), \
         patch("app.worker.SessionLocal", return_value=infra["session"]), \
         patch("app.worker.WorkerRunRepository", return_value=infra["run_repo"]):
        result = run(worker_run_id=99)

    assert result == EXIT_PIPELINE


@patch("app.worker.get_settings")
def test_run_uses_runtime_email_limit_override(mock_gs):
    infra = _patch_worker_infra()
    mock_gs.return_value = infra["settings"]
    infra["run_repo"].get_latest_run.return_value = None
    set_max_emails_override(7)

    with patch("app.worker.models"), \
         patch("app.worker.SessionLocal", return_value=infra["session"]), \
         patch("app.worker.WorkerRunRepository", return_value=infra["run_repo"]), \
         patch("app.worker.EmailRepository"), \
         patch("app.worker.CompanyRepository"), \
         patch("app.worker.ApplicationRepository"), \
         patch("app.worker.AnalysisRepository"), \
         patch("app.worker.build_classifier"), \
         patch("app.worker.EmailProcessor", return_value=infra["processor"]):
        result = run()

    assert result == EXIT_OK
    infra["processor"].fetch_emails.assert_called_once_with(
        7,
        since_uid=1,
        from_date=None,
        to_date=None,
    )


@patch("app.worker.get_settings")
def test_api_email_limit_endpoint_flows_through_to_worker(mock_gs):
    """End-to-end: POST /jobs/email-limit sets override, then run() uses it."""
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from app.api.v1 import jobs as jobs_module
    from app.api.v1.router import api_router
    from app.auth import dependencies as auth_deps
    from app.db.models import User

    _admin = User(id=1, username="admin", password_hash="x", role="admin")
    app = FastAPI()
    app.include_router(api_router, prefix="/api/v1")
    app.dependency_overrides[auth_deps.get_current_user] = lambda: _admin
    app.dependency_overrides[auth_deps.require_admin] = lambda: _admin
    app.dependency_overrides[jobs_module.get_db] = lambda: None
    client = TestClient(app)

    resp = client.post("/api/v1/jobs/email-limit", json={"max_emails_per_run": 15})
    assert resp.status_code == 200
    assert resp.json()["max_emails_per_run"] == 15

    infra = _patch_worker_infra()
    mock_gs.return_value = infra["settings"]
    infra["run_repo"].get_latest_run.return_value = None

    with patch("app.worker.models"), \
         patch("app.worker.SessionLocal", return_value=infra["session"]), \
         patch("app.worker.WorkerRunRepository", return_value=infra["run_repo"]), \
         patch("app.worker.EmailRepository"), \
         patch("app.worker.CompanyRepository"), \
         patch("app.worker.ApplicationRepository"), \
         patch("app.worker.AnalysisRepository"), \
         patch("app.worker.build_classifier"), \
         patch("app.worker.EmailProcessor", return_value=infra["processor"]):
        result = run()

    assert result == EXIT_OK
    infra["processor"].fetch_emails.assert_called_once_with(
        15,
        since_uid=1,
        from_date=None,
        to_date=None,
    )


@patch("app.worker.get_settings")
def test_backfill_run_uses_date_window_and_does_not_advance_cursor(mock_gs):
    infra = _patch_worker_infra()
    mock_gs.return_value = infra["settings"]
    latest = SimpleNamespace(last_processed_uid=321, finished_at=datetime.now(UTC))
    infra["run_repo"].get_latest_processed_run.return_value = latest
    from_date = datetime(2026, 1, 1, tzinfo=UTC)
    to_date = datetime(2026, 1, 31, tzinfo=UTC)

    with patch("app.worker.models"), \
         patch("app.worker.SessionLocal", return_value=infra["session"]), \
         patch("app.worker.WorkerRunRepository", return_value=infra["run_repo"]), \
         patch("app.worker.EmailRepository"), \
         patch("app.worker.CompanyRepository"), \
         patch("app.worker.ApplicationRepository"), \
         patch("app.worker.AnalysisRepository"), \
         patch("app.worker.build_classifier"), \
         patch("app.worker.EmailProcessor", return_value=infra["processor"]):
        result = run(backfill_from=from_date, backfill_to=to_date, backfill_max_emails=22)

    assert result == EXIT_OK
    infra["processor"].fetch_emails.assert_called_once_with(
        22,
        since_uid=1,
        from_date=from_date,
        to_date=to_date,
    )
    assert infra["run_obj"].last_processed_uid == 55


@patch("app.worker.get_settings")
def test_run_applies_stage_when_email_date_missing(mock_gs):
    """A rejection with no Date header still moves the application off 'applied'."""
    infra = _patch_worker_infra()
    mock_gs.return_value = infra["settings"]
    email = SimpleNamespace(
        uid="10",
        message_id="<reject@example.com>",
        date=None,
        sender="hr@acme.com",
        subject="We regret to inform you",
        body="We will not be moving forward with your application.",
        is_application=True,
        company="Acme",
        position="Engineer",
        stage="rejected",
        confidence="high",
    )
    infra["processor"].email_list = [email]
    infra["processor"].application_emails = [email]

    email_repo = MagicMock()
    email_repo.exists.return_value = False
    email_repo.create.return_value = SimpleNamespace(id=7)
    # A rejection does not create a row. It updates the application it matches.
    application = SimpleNamespace(
        id=3,
        position="Engineer",
        stage="applied",
        notes=None,
        applied_date=datetime(2020, 1, 1),
        last_updated=datetime(2020, 1, 1),
        company=SimpleNamespace(name="Acme", id=9),
    )
    app_repo = MagicMock()
    app_repo.get_all.return_value = [application]
    app_repo.find_by_company_and_position.return_value = None
    app_repo.find_or_create.return_value = application
    company_repo = MagicMock()
    company_repo.session.query.return_value.all.return_value = []
    company_repo.find_or_create.return_value = SimpleNamespace(id=9)
    analysis_repo = MagicMock()
    analysis_repo.create.return_value = SimpleNamespace(needs_review=False)

    with patch("app.worker.models"), \
         patch("app.worker.SessionLocal", return_value=infra["session"]), \
         patch("app.worker.WorkerRunRepository", return_value=infra["run_repo"]), \
         patch("app.worker.EmailRepository", return_value=email_repo), \
         patch("app.worker.CompanyRepository", return_value=company_repo), \
         patch("app.worker.ApplicationRepository", return_value=app_repo), \
         patch("app.worker.AnalysisRepository", return_value=analysis_repo), \
         patch("app.worker.build_classifier"), \
         patch("app.worker.EmailProcessor", return_value=infra["processor"]):
        result = run()

    assert result == EXIT_OK
    application, stage, when = app_repo.update_stage.call_args[0]
    assert stage == "rejected"
    assert when is not None
    assert application.id == 3


@patch("app.worker.get_settings")
def test_run_saves_email_when_sender_missing_or_fields_exceed_columns(mock_gs):
    """A missing From or an overlong field must not abort the check.

    emails.sender is NOT NULL and several columns are length-limited, including
    message_id at 512. Postgres rejects the insert, the cursor never advances,
    and every later check dies on that same message. The duplicate lookup has
    to use the clipped id so the retry finds the row that was stored.
    """
    infra = _patch_worker_infra()
    mock_gs.return_value = infra["settings"]
    long_message_id = "<" + ("m" * 600) + "@example.com>"
    email = SimpleNamespace(
        uid="11",
        message_id=long_message_id,
        date=datetime(2026, 11, 26, tzinfo=UTC),
        sender=None,
        subject="S" * 1200,
        body="body",
        is_application=True,
        company="C" * 300,
        position="P" * 600,
        stage="applied",
        confidence="high",
    )
    infra["processor"].email_list = [email]
    infra["processor"].application_emails = [email]

    email_repo = MagicMock()
    email_repo.exists.return_value = False
    email_repo.create.return_value = SimpleNamespace(id=8)
    application = SimpleNamespace(id=4)
    app_repo = MagicMock()
    app_repo.get_all.return_value = []
    app_repo.find_by_company_and_position.return_value = None
    app_repo.find_or_create.return_value = application
    company_repo = MagicMock()
    company_repo.session.query.return_value.all.return_value = []
    company_repo.find_or_create.return_value = SimpleNamespace(id=9)
    analysis_repo = MagicMock()
    analysis_repo.create.return_value = SimpleNamespace(needs_review=False)

    with patch("app.worker.models"), \
         patch("app.worker.SessionLocal", return_value=infra["session"]), \
         patch("app.worker.WorkerRunRepository", return_value=infra["run_repo"]), \
         patch("app.worker.EmailRepository", return_value=email_repo), \
         patch("app.worker.CompanyRepository", return_value=company_repo), \
         patch("app.worker.ApplicationRepository", return_value=app_repo), \
         patch("app.worker.AnalysisRepository", return_value=analysis_repo), \
         patch("app.worker.build_classifier"), \
         patch("app.worker.EmailProcessor", return_value=infra["processor"]):
        result = run()

    assert result == EXIT_OK
    saved = email_repo.create.call_args.kwargs
    assert saved["sender"] == _MISSING_SENDER
    assert saved["subject"] == "S" * 1000
    assert len(long_message_id) > 512
    assert saved["message_id"] == long_message_id[:512]
    assert email_repo.exists.call_args.args[0] == saved["message_id"]
    classification = analysis_repo.create.call_args.kwargs["classification"]
    assert classification.company == "C" * 255
    assert classification.position == "P" * 500
    assert app_repo.find_or_create.call_args.args[1] == "P" * 500


@patch("app.worker.get_uid_received_date")
@patch("app.worker.get_settings")
def test_run_keeps_saved_uid_when_latest_row_has_no_cursor(mock_gs, mock_uid_date):
    """A newer failed or backfill row has no cursor. Resume after the saved UID.

    Restarting at UID 1 makes the next check take the newest slice and drop
    every message between the old cursor and that slice.
    """
    infra = _patch_worker_infra()
    mock_gs.return_value = infra["settings"]
    mock_uid_date.return_value = datetime.now(UTC) - timedelta(days=1)
    infra["run_repo"].get_latest_processed_run.return_value = SimpleNamespace(
        last_processed_uid=480,
        finished_at=datetime.now(UTC),
    )
    infra["run_repo"].get_latest_run.return_value = SimpleNamespace(
        last_processed_uid=None,
        finished_at=datetime.now(UTC),
    )

    with patch("app.worker.models"), \
         patch("app.worker.SessionLocal", return_value=infra["session"]), \
         patch("app.worker.WorkerRunRepository", return_value=infra["run_repo"]), \
         patch("app.worker.EmailRepository"), \
         patch("app.worker.CompanyRepository"), \
         patch("app.worker.ApplicationRepository"), \
         patch("app.worker.AnalysisRepository"), \
         patch("app.worker.build_classifier"), \
         patch("app.worker.EmailProcessor", return_value=infra["processor"]):
        result = run()

    assert result == EXIT_OK
    infra["processor"].fetch_emails.assert_called_once_with(
        50,
        since_uid=481,
        from_date=None,
        to_date=None,
    )
    mock_uid_date.assert_not_called()


@patch("app.worker.get_latest_uid")
@patch("app.worker.get_uid_received_date")
@patch("app.worker.get_settings")
def test_newer_failed_run_does_not_refresh_a_stale_cursor(
    mock_gs, mock_uid_date, mock_latest_uid
):
    """A failure saved today must not make a 45-day-old cursor look fresh."""
    infra = _patch_worker_infra()
    mock_gs.return_value = infra["settings"]
    infra["run_repo"].get_latest_processed_run.return_value = SimpleNamespace(
        last_processed_uid=105,
        finished_at=datetime.now(UTC) - timedelta(days=45),
    )
    infra["run_repo"].get_latest_run.return_value = SimpleNamespace(
        last_processed_uid=None,
        finished_at=datetime.now(UTC),
    )
    mock_uid_date.return_value = datetime.now(UTC) - timedelta(days=45)
    mock_latest_uid.return_value = 999

    with patch("app.worker.models"), \
         patch("app.worker.SessionLocal", return_value=infra["session"]), \
         patch("app.worker.WorkerRunRepository", return_value=infra["run_repo"]), \
         patch("app.worker.EmailRepository"), \
         patch("app.worker.CompanyRepository"), \
         patch("app.worker.ApplicationRepository"), \
         patch("app.worker.AnalysisRepository"), \
         patch("app.worker.build_classifier"), \
         patch("app.worker.EmailProcessor", return_value=infra["processor"]):
        result = run()

    assert result == EXIT_OK
    infra["processor"].fetch_emails.assert_called_once_with(
        50,
        since_uid=1000,
        from_date=None,
        to_date=None,
    )
    mock_latest_uid.assert_called_once_with(timeout=30)


@patch("app.worker.get_settings")
def test_run_keeps_cursor_before_a_failed_fetch(mock_gs):
    """UID 10 is saved, UID 9 timed out. The next check must start at 9, not 11."""
    infra = _patch_worker_infra()
    mock_gs.return_value = infra["settings"]
    saved = SimpleNamespace(
        uid="10",
        message_id="<saved@example.com>",
        date=datetime(2026, 11, 30, tzinfo=UTC),
        sender="hr@acme.com",
        subject="Application received",
        body="Thank you for applying.",
        is_application=None,
        company=None,
        position=None,
        stage=None,
    )
    infra["processor"].email_list = [saved]
    infra["processor"].failed_uids = [9]

    email_repo = MagicMock()
    email_repo.exists.return_value = False
    email_repo.create.return_value = SimpleNamespace(id=7)

    with patch("app.worker.models"), \
         patch("app.worker.SessionLocal", return_value=infra["session"]), \
         patch("app.worker.WorkerRunRepository", return_value=infra["run_repo"]), \
         patch("app.worker.EmailRepository", return_value=email_repo), \
         patch("app.worker.CompanyRepository"), \
         patch("app.worker.ApplicationRepository"), \
         patch("app.worker.AnalysisRepository"), \
         patch("app.worker.build_classifier"), \
         patch("app.worker.EmailProcessor", return_value=infra["processor"]):
        result = run()

    assert result == EXIT_OK
    assert infra["run_obj"].last_processed_uid == 8
    email_repo.create.assert_called_once()


@patch("app.worker.get_settings")
def test_first_failed_fetch_is_retried_when_later_mail_is_new(mock_gs):
    """The first timeout still retries, even when the cursor already sits in front of it."""
    infra = _patch_worker_infra()
    mock_gs.return_value = infra["settings"]
    infra["run_repo"].get_latest_processed_run.return_value = SimpleNamespace(
        last_processed_uid=8,
        finished_at=datetime.now(UTC),
    )
    fresh = SimpleNamespace(
        uid="10",
        message_id="<new@example.com>",
        date=datetime(2026, 11, 30, tzinfo=UTC),
        sender="hr@acme.com",
        subject="Application received",
        body="Thank you for applying.",
        is_application=None,
        company=None,
        position=None,
        stage=None,
    )
    infra["processor"].email_list = [fresh]
    infra["processor"].failed_uids = [9]

    email_repo = MagicMock()
    email_repo.exists.return_value = False
    email_repo.create.return_value = SimpleNamespace(id=7)

    with patch("app.worker.models"), \
         patch("app.worker.SessionLocal", return_value=infra["session"]), \
         patch("app.worker.WorkerRunRepository", return_value=infra["run_repo"]), \
         patch("app.worker.EmailRepository", return_value=email_repo), \
         patch("app.worker.CompanyRepository"), \
         patch("app.worker.ApplicationRepository"), \
         patch("app.worker.AnalysisRepository"), \
         patch("app.worker.build_classifier"), \
         patch("app.worker.EmailProcessor", return_value=infra["processor"]):
        result = run()

    assert result == EXIT_OK
    assert infra["run_obj"].last_processed_uid == 8
    email_repo.create.assert_called_once()

def _mail(uid: int, message_id: str):
    return SimpleNamespace(
        uid=str(uid),
        message_id=message_id,
        date=datetime(2026, 11, 30, tzinfo=UTC),
        sender="hr@acme.com",
        subject="Application received",
        body="Thank you for applying.",
        is_application=None,
        company=None,
        position=None,
        stage=None,
    )


class _ScriptedProcessor:
    """One scripted window, plus an optional deferred fetch, per run()."""

    def __init__(self, steps):
        self.steps = steps
        self.index = 0
        self.email_list = []
        self.failed_uids = []
        self.searched_uids = []
        self.application_emails = []
        self.deferred_calls = []
        self._deferred = None

    def __call__(self, classifier):  # noqa: ANN001
        return self

    def fetch_emails(self, limit, since_uid=1, from_date=None, to_date=None):  # noqa: ANN001
        step = self.steps[self.index]
        self.index += 1
        self.email_list = list(step.get("emails", []))
        self.failed_uids = list(step.get("failed", []))
        self.searched_uids = list(step.get("searched", []))
        self._deferred = step.get("deferred")
        return self.email_list

    def fetch_deferred_uids(self, uids):
        self.deferred_calls.append(list(uids))
        deferred = self._deferred or {}
        extra = list(deferred.get("emails", []))
        self.failed_uids.extend(deferred.get("failed", []))
        self.email_list.extend(extra)
        return extra

    def analyze_emails(self):
        return []

    def get_high_confidence(self):
        return []

    def get_needs_review(self):
        return []


def _failure_db():
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    ImapFetchFailure.__table__.create(bind=engine)
    return sessionmaker(autocommit=False, autoflush=False, bind=engine)


def _open_tracked(infra, session_factory, processor, email_repo):
    return (
        patch("app.worker.models"),
        patch("app.worker.SessionLocal", session_factory),
        patch("app.worker.WorkerRunRepository", return_value=infra["run_repo"]),
        patch("app.worker.ImapFetchFailureRepository", ImapFetchFailureRepository),
        patch("app.worker.EmailRepository", return_value=email_repo),
        patch("app.worker.CompanyRepository"),
        patch("app.worker.ApplicationRepository"),
        patch("app.worker.AnalysisRepository"),
        patch("app.worker.build_classifier"),
        patch("app.worker.EmailProcessor", return_value=processor),
    )


def _arm_cursor(infra, cursor: int):
    infra["run_obj"].last_processed_uid = cursor
    infra["run_obj"].finished_at = datetime.now(UTC)
    infra["run_repo"].get_latest_processed_run.return_value = infra["run_obj"]


@patch("app.worker.get_settings")
def test_partial_outage_retries_the_message_outside_the_window(mock_gs):
    """Two partial timeouts defer the UID. A later check saves it and reads mail after it."""
    infra = _patch_worker_infra()
    mock_gs.return_value = infra["settings"]
    saved_ids: set[str] = set()

    def exists(message_id, uid):  # noqa: ANN001
        return message_id in saved_ids

    def create(**kwargs):
        saved_ids.add(kwargs["message_id"])
        return SimpleNamespace(id=len(saved_ids))

    email_repo = MagicMock()
    email_repo.exists.side_effect = exists
    email_repo.create.side_effect = create
    processor = _ScriptedProcessor(
        [
            {"emails": [_mail(10, "<ten@example.com>")], "failed": [9]},
            {
                "emails": [
                    _mail(10, "<ten@example.com>"),
                    _mail(11, "<eleven@example.com>"),
                ],
                "failed": [9],
            },
            {
                "emails": [_mail(12, "<twelve@example.com>")],
                "failed": [],
                "deferred": {"emails": [_mail(9, "<nine@example.com>")], "failed": []},
            },
        ]
    )
    session_factory = _failure_db()
    _arm_cursor(infra, 8)
    opened = _open_tracked(infra, session_factory, processor, email_repo)

    with opened[0], opened[1], opened[2], opened[3], opened[4], opened[5], opened[6], \
         opened[7], opened[8], opened[9]:
        assert run() == EXIT_OK
        assert infra["run_obj"].last_processed_uid == 8
        assert processor.deferred_calls == []
        check = session_factory()
        row = check.get(ImapFetchFailure, 9)
        assert row is not None
        assert row.attempt_count == 1
        check.close()

        assert run() == EXIT_OK
        assert infra["run_obj"].last_processed_uid == 11
        assert "<eleven@example.com>" in saved_ids
        assert "<nine@example.com>" not in saved_ids
        assert processor.deferred_calls == []
        check = session_factory()
        row = check.get(ImapFetchFailure, 9)
        assert row.attempt_count == 2
        assert row.last_attempt_at is not None
        check.close()

        assert run() == EXIT_OK

    assert infra["run_obj"].last_processed_uid == 12
    assert "<nine@example.com>" in saved_ids
    assert processor.deferred_calls == [[9]]
    check = session_factory()
    assert check.get(ImapFetchFailure, 9) is None
    check.close()


@patch("app.worker.get_settings")
def test_repeated_timeout_is_deferred_then_given_up_at_five(mock_gs, caplog):
    import logging

    infra = _patch_worker_infra()
    mock_gs.return_value = infra["settings"]
    email_repo = MagicMock()
    email_repo.exists.return_value = True
    email_repo.create.return_value = SimpleNamespace(id=1)
    processor = _ScriptedProcessor(
        [
            {"emails": [_mail(10, "<ten@example.com>")], "failed": [9]},
            {"emails": [_mail(11, "<eleven@example.com>")], "failed": [9]},
            {"emails": [], "failed": [], "deferred": {"failed": [9]}},
            {"emails": [], "failed": [], "deferred": {"failed": [9]}},
            {"emails": [], "failed": [], "deferred": {"failed": [9]}},
            {"emails": [], "failed": []},
        ]
    )
    session_factory = _failure_db()
    _arm_cursor(infra, 8)
    opened = _open_tracked(infra, session_factory, processor, email_repo)

    with opened[0], opened[1], opened[2], opened[3], opened[4], opened[5], opened[6], \
         opened[7], opened[8], opened[9], caplog.at_level(logging.WARNING):
        assert run() == EXIT_OK
        assert infra["run_obj"].last_processed_uid == 8
        assert run() == EXIT_OK
        assert infra["run_obj"].last_processed_uid == 11
        assert processor.deferred_calls == []
        for _ in range(3):
            assert run() == EXIT_OK
            assert infra["run_obj"].last_processed_uid == 11
        assert processor.deferred_calls == [[9], [9], [9]]
        check = session_factory()
        row = check.get(ImapFetchFailure, 9)
        assert row.attempt_count == 5
        assert row.last_attempt_at is not None
        check.close()
        assert "giving up on IMAP uid=9 after 5 failed attempts" in caplog.text

        assert run() == EXIT_OK

    assert processor.deferred_calls == [[9], [9], [9]]
    assert infra["run_obj"].last_processed_uid == 11


@patch("app.worker.get_settings")
def test_duplicate_only_window_does_not_skip_on_the_first_timeout(mock_gs):
    infra = _patch_worker_infra()
    mock_gs.return_value = infra["settings"]
    email_repo = MagicMock()
    email_repo.exists.return_value = True
    processor = _ScriptedProcessor(
        [
            {"emails": [_mail(10, "<ten@example.com>")], "failed": [9]},
            {"emails": [_mail(10, "<ten@example.com>")], "failed": [9]},
        ]
    )
    session_factory = _failure_db()
    _arm_cursor(infra, 8)
    opened = _open_tracked(infra, session_factory, processor, email_repo)

    with opened[0], opened[1], opened[2], opened[3], opened[4], opened[5], opened[6], \
         opened[7], opened[8], opened[9]:
        assert run() == EXIT_OK
        assert infra["run_obj"].last_processed_uid == 8
        check = session_factory()
        row = check.get(ImapFetchFailure, 9)
        assert row.attempt_count == 1
        assert ImapFetchFailureRepository(check).deferred_uids(8) == []
        check.close()

        assert run() == EXIT_OK

    assert infra["run_obj"].last_processed_uid == 10
    check = session_factory()
    row = check.get(ImapFetchFailure, 9)
    assert row.attempt_count == 2
    assert ImapFetchFailureRepository(check).deferred_uids(10) == [9]
    check.close()


@patch("app.worker.get_settings")
def test_backfill_does_not_record_timeouts_or_move_the_cursor(mock_gs):
    infra = _patch_worker_infra()
    mock_gs.return_value = infra["settings"]
    infra["processor"].email_list = [_mail(10, "<ten@example.com>")]
    infra["processor"].failed_uids = [9]
    email_repo = MagicMock()
    email_repo.exists.return_value = True
    session_factory = _failure_db()
    infra["run_obj"].last_processed_uid = 55
    infra["run_repo"].get_latest_processed_run.return_value = SimpleNamespace(
        last_processed_uid=30,
        finished_at=datetime.now(UTC),
    )
    opened = _open_tracked(infra, session_factory, infra["processor"], email_repo)

    with opened[0], opened[1], opened[2], opened[3], opened[4], opened[5], opened[6], \
         opened[7], opened[8], opened[9]:
        result = run(
            backfill_from=datetime(2026, 11, 1, tzinfo=UTC),
            backfill_to=datetime(2026, 11, 30, tzinfo=UTC),
        )

    assert result == EXIT_OK
    assert infra["run_obj"].last_processed_uid == 55
    check = session_factory()
    assert check.query(ImapFetchFailure).count() == 0
    check.close()


@patch("app.worker.get_settings")
def test_total_fetch_failure_holds_the_cursor(mock_gs):
    infra = _patch_worker_infra()
    mock_gs.return_value = infra["settings"]
    email_repo = MagicMock()
    processor = _ScriptedProcessor(
        [
            {"emails": [], "failed": [9, 10]},
            {"emails": [], "failed": [9, 10]},
        ]
    )
    session_factory = _failure_db()
    _arm_cursor(infra, 8)
    opened = _open_tracked(infra, session_factory, processor, email_repo)

    with opened[0], opened[1], opened[2], opened[3], opened[4], opened[5], opened[6], \
         opened[7], opened[8], opened[9]:
        assert run() == EXIT_OK
        assert infra["run_obj"].last_processed_uid == 8
        assert run() == EXIT_OK

    assert infra["run_obj"].last_processed_uid == 8
    assert processor.deferred_calls == []
    check = session_factory()
    attempts = {row.uid: row.attempt_count for row in check.query(ImapFetchFailure).all()}
    assert attempts == {9: 2, 10: 2}
    assert ImapFetchFailureRepository(check).deferred_uids(8) == []
    check.close()


@patch("app.worker.get_settings")
def test_skipped_uid_window_advances_the_cursor(mock_gs):
    """A window the parser skipped must not hide the mail after it.

    Messages without a Message-ID are dropped on purpose and never enter
    email_list. If that looks like an empty inbox, the cursor stays put and
    every later check fetches the same skipped UIDs. A confirmation sitting
    after a full skipped window is never read.
    """
    infra = _patch_worker_infra()
    mock_gs.return_value = infra["settings"]
    email_repo = MagicMock()
    processor = _ScriptedProcessor(
        [{"emails": [], "failed": [], "searched": [9, 10, 11]}]
    )
    session_factory = _failure_db()
    _arm_cursor(infra, 8)
    opened = _open_tracked(infra, session_factory, processor, email_repo)

    with opened[0], opened[1], opened[2], opened[3], opened[4], opened[5], opened[6], \
         opened[7], opened[8], opened[9]:
        assert run() == EXIT_OK

    assert infra["run_obj"].last_processed_uid == 11
    email_repo.create.assert_not_called()
    check = session_factory()
    assert check.query(ImapFetchFailure).count() == 0
    check.close()


@patch("app.worker.get_settings")
def test_skipped_window_still_holds_for_a_timeout(mock_gs):
    """A skipped UID may advance, but a timeout in the same window may not."""
    infra = _patch_worker_infra()
    mock_gs.return_value = infra["settings"]
    email_repo = MagicMock()
    processor = _ScriptedProcessor(
        [{"emails": [], "failed": [9], "searched": [9, 10]}]
    )
    session_factory = _failure_db()
    _arm_cursor(infra, 8)
    opened = _open_tracked(infra, session_factory, processor, email_repo)

    with opened[0], opened[1], opened[2], opened[3], opened[4], opened[5], opened[6], \
         opened[7], opened[8], opened[9]:
        assert run() == EXIT_OK

    assert infra["run_obj"].last_processed_uid == 8
    check = session_factory()
    row = check.get(ImapFetchFailure, 9)
    assert row is not None
    assert row.attempt_count == 1
    check.close()


@patch("app.worker.get_settings")
def test_unread_fetch_window_holds_the_cursor(mock_gs):
    """IMAP NO or IMAP4.error leaves the message unread, so the cursor stays."""
    infra = _patch_worker_infra()
    mock_gs.return_value = infra["settings"]
    email_repo = MagicMock()
    processor = _ScriptedProcessor(
        [{"emails": [], "failed": [9, 10], "searched": [9, 10]}]
    )
    session_factory = _failure_db()
    _arm_cursor(infra, 8)
    opened = _open_tracked(infra, session_factory, processor, email_repo)

    with opened[0], opened[1], opened[2], opened[3], opened[4], opened[5], opened[6], \
         opened[7], opened[8], opened[9]:
        assert run() == EXIT_OK

    assert infra["run_obj"].last_processed_uid == 8
    check = session_factory()
    attempts = {row.uid: row.attempt_count for row in check.query(ImapFetchFailure).all()}
    assert attempts == {9: 1, 10: 1}
    check.close()


@patch("app.worker.get_settings")
def test_parsed_uid_does_not_advance_past_an_unread_fetch(mock_gs):
    """UID 9 was saved. UID 10 was not read, so the cursor stops at 9."""
    infra = _patch_worker_infra()
    mock_gs.return_value = infra["settings"]
    email_repo = MagicMock()
    email_repo.exists.return_value = False
    email_repo.create.return_value = SimpleNamespace(id=1)
    processor = _ScriptedProcessor(
        [{"emails": [_mail(9, "<nine@example.com>")], "failed": [10], "searched": [9, 10]}]
    )
    session_factory = _failure_db()
    _arm_cursor(infra, 8)
    opened = _open_tracked(infra, session_factory, processor, email_repo)

    with opened[0], opened[1], opened[2], opened[3], opened[4], opened[5], opened[6], \
         opened[7], opened[8], opened[9]:
        assert run() == EXIT_OK

    assert infra["run_obj"].last_processed_uid == 9
    email_repo.create.assert_called_once()
    check = session_factory()
    row = check.get(ImapFetchFailure, 10)
    assert row is not None
    assert row.attempt_count == 1
    check.close()


@patch("app.worker.get_settings")
def test_empty_window_holds_the_cursor(mock_gs):
    infra = _patch_worker_infra()
    mock_gs.return_value = infra["settings"]
    email_repo = MagicMock()
    processor = _ScriptedProcessor([{"emails": [], "failed": []}])
    session_factory = _failure_db()
    _arm_cursor(infra, 15)
    opened = _open_tracked(infra, session_factory, processor, email_repo)

    with opened[0], opened[1], opened[2], opened[3], opened[4], opened[5], opened[6], \
         opened[7], opened[8], opened[9]:
        assert run() == EXIT_OK

    assert infra["run_obj"].last_processed_uid == 15
    check = session_factory()
    assert check.query(ImapFetchFailure).count() == 0
    check.close()


@patch("app.worker.get_settings")
def test_connect_failure_does_not_move_the_cursor(mock_gs):
    infra = _patch_worker_infra()
    mock_gs.return_value = infra["settings"]
    infra["processor"].fetch_emails.side_effect = RuntimeError("IMAP connection failed")
    email_repo = MagicMock()
    session_factory = _failure_db()
    _arm_cursor(infra, 40)
    opened = _open_tracked(infra, session_factory, infra["processor"], email_repo)

    with opened[0], opened[1], opened[2], opened[3], opened[4], opened[5], opened[6], \
         opened[7], opened[8], opened[9]:
        assert run() == EXIT_PIPELINE

    assert infra["run_obj"].last_processed_uid == 40
    check = session_factory()
    assert check.query(ImapFetchFailure).count() == 0
    check.close()


@patch("app.worker.get_settings")
def test_cursor_does_not_move_backward(mock_gs):
    infra = _patch_worker_infra()
    mock_gs.return_value = infra["settings"]
    email_repo = MagicMock()
    email_repo.exists.return_value = False
    email_repo.create.return_value = SimpleNamespace(id=1)
    processor = _ScriptedProcessor(
        [{"emails": [_mail(60, "<sixty@example.com>")], "failed": [9]}]
    )
    session_factory = _failure_db()
    _arm_cursor(infra, 50)
    opened = _open_tracked(infra, session_factory, processor, email_repo)

    with opened[0], opened[1], opened[2], opened[3], opened[4], opened[5], opened[6], \
         opened[7], opened[8], opened[9]:
        assert run() == EXIT_OK

    assert infra["run_obj"].last_processed_uid == 50
