import imaplib
import importlib
from datetime import UTC, datetime
from email.message import EmailMessage
from types import SimpleNamespace

from app.email_client import client
from app.email_client.application_signals import infer_stage, judge_email
from app.services.email_service import EmailData, EmailProcessor


class _FakeMail:
    def __init__(self, raw_by_uid: dict[bytes, bytes]) -> None:
        self._raw_by_uid = raw_by_uid

    def uid(self, command, *args):  # noqa: ANN001
        if command == "search":
            return "OK", [b" ".join(self._raw_by_uid.keys())]
        if command == "fetch":
            uid = args[0]
            raw = self._raw_by_uid[uid]
            return "OK", [(b"RFC822", raw)]
        raise AssertionError(f"Unexpected IMAP command: {command}")

    def close(self) -> None:
        return None

    def logout(self) -> None:
        return None


def _build_email_bytes(
    *,
    message_id: str | None,
    subject: str | None = None,
    sender: str | None = None,
    date: str | None = None,
    body: str | None = None,
) -> bytes:
    msg = EmailMessage()
    if message_id is not None:
        msg["Message-ID"] = message_id
    if subject is not None:
        msg["Subject"] = subject
    if sender is not None:
        msg["From"] = sender
    if date is not None:
        msg["Date"] = date
    if body is not None:
        msg.set_content(body)
    return msg.as_bytes()


def _install_idle_failure_repo(monkeypatch, worker_module):
    class _IdleImapFetchFailures:
        def __init__(self, session):  # noqa: ANN001
            return None

        def deferred_uids(self, cursor_uid: int) -> list[int]:
            return []

        def note_timeout(self, uid: int, attempted_at):  # noqa: ANN001
            return SimpleNamespace(
                uid=int(uid),
                attempt_count=1,
                existed_before=False,
                just_gave_up=False,
                last_attempt_at=attempted_at,
            )

        def resolve(self, uid: int) -> None:
            return None

    monkeypatch.setattr(
        worker_module,
        "ImapFetchFailureRepository",
        _IdleImapFetchFailures,
    )


def test_normalize_keeps_forwarded_and_dashed_job_text():
    forwarded = (
        "FYI\n\n-----Original Message-----\n"
        "Thank you for applying. We received your application."
    )
    dashed = "Follow-up -- your interview is confirmed for March 3 at 2pm."
    unsub_first = "Unsubscribe from alerts.\nYour interview is confirmed for March 3."
    signed = "We received your application.\n--\nJane Recruiter\nAcme"

    assert "received your application" in client._normalize_body_text(forwarded).lower()
    assert "interview is confirmed" in client._normalize_body_text(dashed).lower()
    assert "interview is confirmed" in client._normalize_body_text(unsub_first).lower()
    signed_text = client._normalize_body_text(signed)
    assert "received your application" in signed_text.lower()
    assert "Jane Recruiter" not in signed_text


def test_extract_body_keeps_html_forward_of_a_confirmation():
    msg = EmailMessage()
    msg["Subject"] = "Fwd: Acme"
    msg.set_content("plain fallback")
    msg.add_alternative(
        "<html><body>"
        "<p>-----Original Message-----</p>"
        "<p>Thank you for applying. We received your application.</p>"
        "</body></html>",
        subtype="html",
    )
    body = client._extract_body(msg)
    assert "received your application" in body.lower()


def test_fetch_recent_emails_skips_when_message_id_missing(monkeypatch, caplog):
    import logging
    raw_with_id = _build_email_bytes(message_id="<id-1@example.test>")
    raw_missing_id = _build_email_bytes(message_id=None)
    fake_mail = _FakeMail({b"1": raw_with_id, b"2": raw_missing_id})
    monkeypatch.setattr(client, "_connect_to_inbox", lambda: fake_mail)

    failed: list[int] = []
    with caplog.at_level(logging.WARNING):
        searched: list[int] = []
        results = client.fetch_recent_emails(
            limit=10, failed_uids=failed, searched_uids=searched
        )

    assert len(results) == 1
    assert results[0]["message_id"] == "<id-1@example.test>"
    assert searched == [1, 2]
    assert failed == []
    assert "missing required Message-ID header" in caplog.text


def test_fetch_recent_emails_includes_soft_required_nullable_keys(monkeypatch):
    raw_with_only_message_id = _build_email_bytes(message_id="<id-2@example.test>")
    fake_mail = _FakeMail({b"1": raw_with_only_message_id})
    monkeypatch.setattr(client, "_connect_to_inbox", lambda: fake_mail)

    results = client.fetch_recent_emails(limit=1)

    assert len(results) == 1
    parsed = results[0]
    assert parsed["message_id"] == "<id-2@example.test>"
    for key in ("subject", "sender", "received_date", "body_text", "raw_headers"):
        assert key in parsed
    assert parsed["subject"] is None
    assert parsed["sender"] is None
    assert parsed["received_date"] is None
    assert parsed["body_text"] is None
    assert isinstance(parsed["raw_headers"], dict)


class _HeaderMail:
    """IMAP stub whose fetch returns a Date header payload, or no message."""

    def __init__(self, payload: bytes | None) -> None:
        self._payload = payload

    def uid(self, command, *args):  # noqa: ANN001
        assert command == "fetch"
        if self._payload is None:
            return "OK", [None]
        header = b"42 (BODY[HEADER.FIELDS (DATE)] {1}"
        return "OK", [(header, self._payload), b")"]

    def close(self) -> None:
        return None

    def logout(self) -> None:
        return None


def test_get_uid_received_date_parses_rfc_date(monkeypatch):
    payload = b"Date: Tue, 26 Nov 2026 11:00:00 +0000\r\n\r\n"
    monkeypatch.setattr(client, "_connect_to_inbox", lambda timeout=None: _HeaderMail(payload))

    parsed = client.get_uid_received_date(42, timeout=5)

    assert parsed == datetime(2026, 11, 26, 11, 0, tzinfo=UTC)


def test_get_uid_received_date_keeps_cursor_when_date_is_iso(monkeypatch):
    """ISO-8601 is a real Date header parsedate cannot read. Do not raise or reset."""
    payload = b"Date: 2026-11-26T16:00:00Z\r\n\r\n"
    monkeypatch.setattr(client, "_connect_to_inbox", lambda timeout=None: _HeaderMail(payload))
    before = datetime.now(UTC)

    parsed = client.get_uid_received_date(42, timeout=5)

    after = datetime.now(UTC)
    assert parsed is not None
    assert before <= parsed <= after


def test_get_uid_received_date_keeps_cursor_when_date_missing(monkeypatch):
    payload = b"Subject: interview\r\n\r\n"
    monkeypatch.setattr(client, "_connect_to_inbox", lambda timeout=None: _HeaderMail(payload))
    before = datetime.now(UTC)

    parsed = client.get_uid_received_date(42, timeout=5)

    after = datetime.now(UTC)
    assert parsed is not None
    assert before <= parsed <= after


def test_get_uid_received_date_none_when_uid_missing(monkeypatch):
    monkeypatch.setattr(client, "_connect_to_inbox", lambda timeout=None: _HeaderMail(None))

    assert client.get_uid_received_date(42, timeout=5) is None


def test_worker_logs_duplicate_message_id_skip(monkeypatch, caplog):
    import logging

    import app.config as app_config

    monkeypatch.setattr(
        app_config,
        "get_settings",
        lambda: SimpleNamespace(
            database_url="sqlite:///:memory:",
            llm_provider="ollama",
            email_limit=1,
        ),
    )
    worker_module = importlib.import_module("app.worker")
    worker_module = importlib.reload(worker_module)

    class _FakeWorkerRun:
        def __init__(self) -> None:
            self.id = 1
            self.status = "queued"
            self.last_processed_uid = 0

    class _FakeWorkerRunRepository:
        def __init__(self, session):  # noqa: ANN001
            self._run = _FakeWorkerRun()

        def get_latest_run(self):  # noqa: ANN001
            return self._run

        def get_latest_processed_run(self):
            if self._run.last_processed_uid is None:
                return None
            return self._run

        def get_latest_processed_uid(self) -> int:
            run = self.get_latest_processed_run()
            if run is None or run.last_processed_uid is None:
                return 0
            return int(run.last_processed_uid)

        def reconcile_stale_worker_runs(self, max_age_minutes=1440) -> None:
            return None

        def get_by_id(self, run_id):  # noqa: ANN001
            return self._run

        def try_create_queued_run(self):  # noqa: ANN001
            return self._run

        def claim_if_queued(self, run_id):  # noqa: ANN001
            if self._run.status == "queued":
                self._run.status = "running"
                return self._run
            return None

        def complete(self, run, emails_fetched, applications_found, emails_saved):  # noqa: ANN001
            pass

        def fail(self, run, error_message):  # noqa: ANN001
            pass

    class _FakeSession:
        def commit(self) -> None:
            return None

        def rollback(self) -> None:
            return None

        def close(self) -> None:
            return None

    class _FakeEmailRepository:
        def __init__(self, session):  # noqa: ANN001
            self.session = session

        def exists(self, message_id, uid):  # noqa: ANN001
            return True  # simulate duplicate

        def create(  # noqa: ANN001
            self,
            message_id: str | None,
            uid: str,
            sender: str,
            subject: str,
            body: str,
            received_date: datetime,
        ):
            raise AssertionError("Duplicate should skip create")

    class _FakeCompanyRepository:
        def __init__(self, session):  # noqa: ANN001
            self.session = session

    class _FakeApplicationRepository:
        def __init__(self, session):  # noqa: ANN001
            self.session = session

    class _FakeAnalysisRepository:
        def __init__(self, session):  # noqa: ANN001
            self.session = session

    class _FakeProcessor:
        def __init__(self, classifier):  # noqa: ANN001
            self.classifier = classifier
            self.email_list = [
                EmailData(
                    message_id="<dup@example.test>",
                    uid="uid-123",
                    sender="sender@example.test",
                    subject="subject",
                    date=None,
                    body="text",
                )
            ]
            self.application_emails = self.email_list

        def fetch_emails(  # noqa: ANN001
            self, limit, since_uid=1, from_date=None, to_date=None
        ):
            return self.email_list

        def analyze_emails(self):
            return self.application_emails

        def get_high_confidence(self):
            return []

        def get_needs_review(self):
            return []

    def _fake_settings():
        return SimpleNamespace(
            llm_provider="ollama", groq_api_key=None,
            email_limit=1, imap_timeout_seconds=30,
            max_emails_per_run=50, stale_run_ttl_minutes=1440,
            safe_summary=lambda: "test"
        )

    monkeypatch.setattr(worker_module, "get_settings", _fake_settings)
    monkeypatch.setattr(worker_module.models.Base.metadata, "create_all", lambda bind: None)
    monkeypatch.setattr(worker_module, "build_classifier", lambda settings: object())
    monkeypatch.setattr(worker_module, "EmailProcessor", _FakeProcessor)
    monkeypatch.setattr(worker_module, "SessionLocal", lambda: _FakeSession())
    monkeypatch.setattr(worker_module, "WorkerRunRepository", _FakeWorkerRunRepository)
    _install_idle_failure_repo(monkeypatch, worker_module)
    monkeypatch.setattr(worker_module, "EmailRepository", _FakeEmailRepository)
    monkeypatch.setattr(worker_module, "CompanyRepository", _FakeCompanyRepository)
    monkeypatch.setattr(worker_module, "ApplicationRepository", _FakeApplicationRepository)
    monkeypatch.setattr(worker_module, "AnalysisRepository", _FakeAnalysisRepository)

    with caplog.at_level(logging.DEBUG):
        worker_module.run()

    assert "skipping as duplicate" in caplog.text.lower()


def test_fetch_recent_emails_happy_path_full_parse(monkeypatch):
    raw = _build_email_bytes(
        message_id="<full-1@example.test>",
        subject="Offer Update",
        sender="jobs@example.test",
        date="Mon, 01 Jan 2024 10:30:00 +0000",
        body="Thanks for applying.",
    )
    fake_mail = _FakeMail({b"1": raw})
    monkeypatch.setattr(client, "_connect_to_inbox", lambda: fake_mail)

    results = client.fetch_recent_emails(limit=1)

    assert len(results) == 1
    parsed = results[0]
    assert parsed["message_id"] == "<full-1@example.test>"
    assert parsed["subject"] == "Offer Update"
    assert parsed["sender"] == "jobs@example.test"
    assert parsed["received_date"] is not None
    assert parsed["body_text"] == "Thanks for applying."
    assert parsed["raw_headers"]["Message-ID"] == "<full-1@example.test>"


def test_fetch_recent_emails_multiple_valid_emails(monkeypatch):
    raw_by_uid: dict[bytes, bytes] = {}
    expected_ids: set[str] = set()
    for idx in range(1, 6):
        message_id = f"<valid-{idx}@example.test>"
        expected_ids.add(message_id)
        raw_by_uid[str(idx).encode()] = _build_email_bytes(
            message_id=message_id,
            subject=f"Subject {idx}",
            sender=f"sender{idx}@example.test",
            body=f"Body {idx}",
        )

    fake_mail = _FakeMail(raw_by_uid)
    monkeypatch.setattr(client, "_connect_to_inbox", lambda: fake_mail)

    results = client.fetch_recent_emails(limit=10)

    assert len(results) == 5
    returned_ids = {item["message_id"] for item in results}
    assert returned_ids == expected_ids


def test_fetch_recent_emails_respects_limit(monkeypatch):
    raw_by_uid: dict[bytes, bytes] = {}
    for idx in range(1, 6):
        raw_by_uid[str(idx).encode()] = _build_email_bytes(
            message_id=f"<limit-{idx}@example.test>",
            subject=f"Limit {idx}",
            sender=f"limit{idx}@example.test",
            body=f"Body {idx}",
        )

    fake_mail = _FakeMail(raw_by_uid)
    monkeypatch.setattr(client, "_connect_to_inbox", lambda: fake_mail)

    results = client.fetch_recent_emails(limit=3)

    assert len(results) == 3


def test_fetch_recent_emails_keeps_oldest_uid_window(monkeypatch):
    """A short run must not skip the oldest unprocessed UIDs.

    The worker records the highest UID it fetched and resumes after that.
    Selecting the newest slice would drop every older message in the gap.
    """
    raw_by_uid: dict[bytes, bytes] = {}
    for idx in range(1, 6):
        raw_by_uid[str(idx).encode()] = _build_email_bytes(
            message_id=f"<window-{idx}@example.test>",
            subject=f"Window {idx}",
            sender=f"window{idx}@example.test",
            body=f"Body {idx}",
        )

    fake_mail = _FakeMail(raw_by_uid)
    monkeypatch.setattr(client, "_connect_to_inbox", lambda: fake_mail)

    results = client.fetch_recent_emails(limit=3, since_uid=1)

    assert [item["uid"] for item in results] == ["3", "2", "1"]
    assert [item["message_id"] for item in results] == [
        "<window-3@example.test>",
        "<window-2@example.test>",
        "<window-1@example.test>",
    ]


def test_processor_keeps_uids_the_fetch_could_not_read(monkeypatch):
    def _fetch(limit, since_uid=1, failed_uids=None, searched_uids=None):  # noqa: ANN001
        assert since_uid == 5
        failed_uids.append(9)
        if searched_uids is not None:
            searched_uids.append(9)
        return []

    monkeypatch.setattr("app.services.email_service.fetch_recent_emails", _fetch)
    processor = EmailProcessor(classifier=object())

    assert processor.fetch_emails(10, since_uid=5) == []
    assert processor.failed_uids == [9]
    assert processor.searched_uids == [9]


def test_fetch_recent_emails_records_transient_fetch_failure(monkeypatch):
    """A timeout on one UID is reported so the cursor can retry it."""
    raw_by_uid = {
        str(idx).encode(): _build_email_bytes(
            message_id=f"<uid-{idx}@example.test>",
            subject=f"Subject {idx}",
            sender=f"uid{idx}@example.test",
            body=f"Body {idx}",
        )
        for idx in (1, 2, 3)
    }

    class _FlakyMail(_FakeMail):
        def uid(self, command, *args):  # noqa: ANN001
            if command == "fetch" and args[0] == b"2":
                raise TimeoutError("timed out")
            return super().uid(command, *args)

    monkeypatch.setattr(client, "_connect_to_inbox", lambda: _FlakyMail(raw_by_uid))
    failed: list[int] = []

    results = client.fetch_recent_emails(limit=10, failed_uids=failed)

    assert {item["uid"] for item in results} == {"1", "3"}
    assert failed == [2]


def test_fetch_recent_emails_permanent_fetch_error_is_retried(monkeypatch):
    """A protocol error still means the message was not read. Hold that UID."""
    raw_by_uid = {
        b"1": _build_email_bytes(
            message_id="<kept@example.test>",
            subject="Kept",
            sender="kept@example.test",
            body="Kept body",
        ),
        b"2": _build_email_bytes(
            message_id="<bad@example.test>",
            subject="Bad",
            sender="bad@example.test",
            body="Bad body",
        ),
    }

    class _PermanentErrorMail(_FakeMail):
        def uid(self, command, *args):  # noqa: ANN001
            if command == "fetch" and args[0] == b"2":
                raise imaplib.IMAP4.error("BAD command")
            return super().uid(command, *args)

    monkeypatch.setattr(client, "_connect_to_inbox", lambda: _PermanentErrorMail(raw_by_uid))
    failed: list[int] = []

    results = client.fetch_recent_emails(limit=10, failed_uids=failed)

    assert [item["uid"] for item in results] == ["1"]
    assert failed == [2]


def test_fetch_recent_emails_imap_no_is_retried(monkeypatch):
    """IMAP NO means FETCH did not return the message."""
    raw_by_uid = {
        b"1": _build_email_bytes(
            message_id="<kept@example.test>",
            subject="Kept",
            sender="kept@example.test",
            body="Kept body",
        ),
        b"2": _build_email_bytes(
            message_id="<unread@example.test>",
            subject="Unread",
            sender="unread@example.test",
            body="Unread body",
        ),
    }

    class _NoStatusMail(_FakeMail):
        def uid(self, command, *args):  # noqa: ANN001
            if command == "fetch" and args[0] == b"2":
                return "NO", None
            return super().uid(command, *args)

    monkeypatch.setattr(client, "_connect_to_inbox", lambda: _NoStatusMail(raw_by_uid))
    failed: list[int] = []
    searched: list[int] = []

    results = client.fetch_recent_emails(
        limit=10, failed_uids=failed, searched_uids=searched
    )

    assert [item["uid"] for item in results] == ["1"]
    assert failed == [2]
    assert searched == [1, 2]


def test_fetch_recent_emails_records_unexpected_parse_error(monkeypatch):
    """A parse exception is not a missing Message-ID. Keep the UID unread."""
    raw_by_uid = {
        b"1": _build_email_bytes(
            message_id="<kept@example.test>",
            subject="Kept",
            sender="kept@example.test",
            body="Kept body",
        ),
        b"2": _build_email_bytes(
            message_id="<broken@example.test>",
            subject="Broken",
            sender="broken@example.test",
            body="Broken body",
        ),
    }

    def _boom(msg):  # noqa: ANN001
        if msg.get("Message-ID") == "<broken@example.test>":
            raise ValueError("parser blew up")
        return "Kept body"

    monkeypatch.setattr(client, "_connect_to_inbox", lambda: _FakeMail(raw_by_uid))
    monkeypatch.setattr(client, "_extract_body", _boom)
    failed: list[int] = []

    results = client.fetch_recent_emails(limit=10, failed_uids=failed)

    assert [item["uid"] for item in results] == ["1"]
    assert failed == [2]


def test_fetch_recent_emails_malformed_bytes(monkeypatch):
    raw_valid = _build_email_bytes(
        message_id="<valid-after-garbage@example.test>",
        subject="Valid",
        sender="valid@example.test",
        body="This should survive.",
    )
    raw_by_uid = {
        b"1": b"not a real email",
        b"2": raw_valid,
    }
    fake_mail = _FakeMail(raw_by_uid)
    monkeypatch.setattr(client, "_connect_to_inbox", lambda: fake_mail)

    results = client.fetch_recent_emails(limit=10)

    assert len(results) == 1
    assert results[0]["message_id"] == "<valid-after-garbage@example.test>"


def test_fetch_recent_emails_imap_connection_failure(monkeypatch):
    def _raise_connection_error():
        raise imaplib.IMAP4.error("IMAP unavailable")

    monkeypatch.setattr(client, "_connect_to_inbox", _raise_connection_error)

    try:
        results = client.fetch_recent_emails(limit=5)
    except imaplib.IMAP4.error as exc:
        assert "IMAP unavailable" in str(exc)
    else:
        assert results == []


def test_fetch_specific_uids_reads_the_requested_message(monkeypatch):
    raw = _build_email_bytes(
        message_id="<deferred@example.test>",
        subject="Interview",
        sender="jobs@example.test",
        date="Mon, 01 Jan 2024 10:30:00 +0000",
        body="Please join us.",
    )
    monkeypatch.setattr(client, "_connect_to_inbox", lambda: _FakeMail({b"40": raw}))

    failed: list[int] = []
    results = client.fetch_specific_uids([40], failed_uids=failed)

    assert failed == []
    assert results[0]["message_id"] == "<deferred@example.test>"
    assert results[0]["uid"] == "40"


def test_fetch_specific_uids_records_a_timeout(monkeypatch):
    class _TimeoutMail:
        def uid(self, command, *args):  # noqa: ANN001
            assert command == "fetch"
            raise TimeoutError("timed out")

        def close(self) -> None:
            return None

        def logout(self) -> None:
            return None

    monkeypatch.setattr(client, "_connect_to_inbox", lambda: _TimeoutMail())
    failed: list[int] = []

    assert client.fetch_specific_uids([9], failed_uids=failed) == []
    assert failed == [9]


def test_fetch_recent_emails_empty_inbox(monkeypatch):
    fake_mail = _FakeMail({})
    monkeypatch.setattr(client, "_connect_to_inbox", lambda: fake_mail)

    results = client.fetch_recent_emails(limit=10)

    assert results == []


def test_worker_processes_new_email_successfully(monkeypatch):
    import app.config as app_config

    monkeypatch.setattr(
        app_config,
        "get_settings",
        lambda: SimpleNamespace(
            database_url="sqlite:///:memory:",
            llm_provider="ollama",
            email_limit=1,
        ),
    )
    worker_module = importlib.import_module("app.worker")
    worker_module = importlib.reload(worker_module)

    created_message_ids: list[str] = []
    created_application_positions: list[str] = []

    class _FakeWorkerRun:
        def __init__(self) -> None:
            self.id = 1
            self.status = "queued"
            self.last_processed_uid = 0

    class _FakeWorkerRunRepository:
        def __init__(self, session):  # noqa: ANN001
            self._run = _FakeWorkerRun()

        def get_latest_run(self):  # noqa: ANN001
            return self._run

        def get_latest_processed_run(self):
            if self._run.last_processed_uid is None:
                return None
            return self._run

        def get_latest_processed_uid(self) -> int:
            run = self.get_latest_processed_run()
            if run is None or run.last_processed_uid is None:
                return 0
            return int(run.last_processed_uid)

        def reconcile_stale_worker_runs(self, max_age_minutes=1440) -> None:
            return None

        def get_by_id(self, run_id):  # noqa: ANN001
            return self._run

        def try_create_queued_run(self):  # noqa: ANN001
            return self._run

        def claim_if_queued(self, run_id):  # noqa: ANN001
            if self._run.status == "queued":
                self._run.status = "running"
                return self._run
            return None

        def complete(self, run, emails_fetched, applications_found, emails_saved):  # noqa: ANN001
            pass

        def fail(self, run, error_message):  # noqa: ANN001
            pass

    class _FakeEmailRecord:
        id = 99

    class _FakeSession:
        def commit(self) -> None:
            return None

        def rollback(self) -> None:
            return None

        def close(self) -> None:
            return None

    class _FakeEmailRepository:
        def __init__(self, session):  # noqa: ANN001
            self.session = session

        def exists(self, message_id, uid):  # noqa: ANN001
            return False

        def create(  # noqa: ANN001
            self,
            message_id: str | None,
            uid: str,
            sender: str,
            subject: str,
            body: str,
            received_date: datetime,
        ):
            created_message_ids.append(message_id)
            return _FakeEmailRecord()

    class _FakeAnalysisRepository:
        def __init__(self, session):  # noqa: ANN001
            self.session = session

        def create(self, **kwargs):  # noqa: ANN001
            return SimpleNamespace(needs_review=False)

        def link_to_application(self, analysis, application_id):  # noqa: ANN001
            pass

    class _FakeCompanyRepository:
        def __init__(self, session):  # noqa: ANN001
            self.session = session

        def find_or_create(self, name):  # noqa: ANN001
            return SimpleNamespace(id=101, name=name)

    class _FakeApplicationRepository:
        def __init__(self, session):  # noqa: ANN001
            self.session = session

        def find_by_company_and_position(self, company_id, position):  # noqa: ANN001
            return None

        def find_or_create(self, company_id, position):  # noqa: ANN001
            created_application_positions.append(position)
            return SimpleNamespace(id=202)

        def update_stage(self, application, new_stage, date, **kwargs):  # noqa: ANN001
            return None

    class _FakeProcessor:
        def __init__(self, classifier):  # noqa: ANN001
            self.classifier = classifier
            email = EmailData(
                message_id="<new@example.test>",
                uid="uid-200",
                sender="sender@example.test",
                subject="subject",
                date=None,
                body="text",
            )
            # Mark as classified so analysis branch runs
            email.is_application = True
            email.confidence = "low"
            self.email_list = [email]
            self.application_emails = self.email_list

        def fetch_emails(  # noqa: ANN001
            self, limit, since_uid=1, from_date=None, to_date=None
        ):
            return self.email_list

        def analyze_emails(self):
            return self.application_emails

        def get_high_confidence(self):
            return []

        def get_needs_review(self):
            return []

    def _fake_settings():
        return SimpleNamespace(
            llm_provider="ollama", groq_api_key=None,
            email_limit=1, imap_timeout_seconds=30,
            max_emails_per_run=50, stale_run_ttl_minutes=1440,
            safe_summary=lambda: "test"
        )

    monkeypatch.setattr(worker_module, "get_settings", _fake_settings)
    monkeypatch.setattr(worker_module.models.Base.metadata, "create_all", lambda bind: None)
    monkeypatch.setattr(worker_module, "build_classifier", lambda settings: object())
    monkeypatch.setattr(worker_module, "EmailProcessor", _FakeProcessor)
    monkeypatch.setattr(worker_module, "SessionLocal", lambda: _FakeSession())
    monkeypatch.setattr(worker_module, "WorkerRunRepository", _FakeWorkerRunRepository)
    _install_idle_failure_repo(monkeypatch, worker_module)
    monkeypatch.setattr(worker_module, "EmailRepository", _FakeEmailRepository)
    monkeypatch.setattr(worker_module, "AnalysisRepository", _FakeAnalysisRepository)
    monkeypatch.setattr(worker_module, "CompanyRepository", _FakeCompanyRepository)
    monkeypatch.setattr(worker_module, "ApplicationRepository", _FakeApplicationRepository)

    worker_module.run()

    assert len(created_message_ids) == 1
    assert created_message_ids[0] == "<new@example.test>"
    # No employer and no confirmation stage: the email is saved and not turned
    # into an Unknown Company / Unknown Position application.
    assert created_application_positions == []


def test_worker_handles_zero_application_emails(monkeypatch, caplog):
    import logging

    import app.config as app_config

    monkeypatch.setattr(
        app_config,
        "get_settings",
        lambda: SimpleNamespace(
            database_url="sqlite:///:memory:",
            llm_provider="ollama",
            email_limit=1,
        ),
    )
    worker_module = importlib.import_module("app.worker")
    worker_module = importlib.reload(worker_module)

    class _FakeWorkerRun:
        def __init__(self) -> None:
            self.id = 1
            self.status = "queued"
            self.last_processed_uid = 0

    class _FakeWorkerRunRepository:
        def __init__(self, session):  # noqa: ANN001
            self._run = _FakeWorkerRun()

        def get_latest_run(self):  # noqa: ANN001
            return self._run

        def get_latest_processed_run(self):
            if self._run.last_processed_uid is None:
                return None
            return self._run

        def get_latest_processed_uid(self) -> int:
            run = self.get_latest_processed_run()
            if run is None or run.last_processed_uid is None:
                return 0
            return int(run.last_processed_uid)

        def reconcile_stale_worker_runs(self, max_age_minutes=1440) -> None:
            return None

        def try_create_queued_run(self):  # noqa: ANN001
            return self._run

        def claim_if_queued(self, run_id):  # noqa: ANN001
            if self._run.status == "queued":
                self._run.status = "running"
                return self._run
            return None

        def complete(self, run, emails_fetched, applications_found, emails_saved):  # noqa: ANN001
            pass

        def fail(self, run, error_message):  # noqa: ANN001
            pass

    class _FakeSession:
        def commit(self) -> None:
            return None

        def rollback(self) -> None:
            return None

        def close(self) -> None:
            return None

    class _FakeProcessor:
        def __init__(self, classifier):  # noqa: ANN001
            self.classifier = classifier
            self.email_list = []
            self.application_emails = []

        def fetch_emails(  # noqa: ANN001
            self, limit, since_uid=1, from_date=None, to_date=None
        ):
            return self.email_list

        def analyze_emails(self):
            return self.application_emails

        def get_high_confidence(self):
            return []

        def get_needs_review(self):
            return []

    def _fake_settings():
        return SimpleNamespace(
            llm_provider="ollama", groq_api_key=None,
            email_limit=1, imap_timeout_seconds=30,
            max_emails_per_run=50, stale_run_ttl_minutes=1440,
            safe_summary=lambda: "test"
        )

    monkeypatch.setattr(worker_module, "get_settings", _fake_settings)
    monkeypatch.setattr(worker_module.models.Base.metadata, "create_all", lambda bind: None)
    monkeypatch.setattr(worker_module, "build_classifier", lambda settings: object())
    monkeypatch.setattr(worker_module, "EmailProcessor", _FakeProcessor)
    monkeypatch.setattr(worker_module, "SessionLocal", lambda: _FakeSession())
    monkeypatch.setattr(worker_module, "WorkerRunRepository", _FakeWorkerRunRepository)
    _install_idle_failure_repo(monkeypatch, worker_module)

    with caplog.at_level(logging.INFO):
        worker_module.run()

    # Zero emails fetched — completion logged
    assert "fetched=0" in caplog.text


def test_decode_subject_keeps_plain_text_after_an_encoded_chunk():
    raw = "=?utf-8?q?Acme_Careers?= : Thank you for applying to Software Engineer"
    assert (
        client._decode_subject(raw)
        == "Acme Careers : Thank you for applying to Software Engineer"
    )


def test_fetch_keeps_confirmation_wording_after_an_encoded_subject_chunk(monkeypatch):
    raw = (
        b"From: jobs@acme.test\r\n"
        b"Subject: =?utf-8?q?Acme_Careers?= : Thank you for applying to Software Engineer\r\n"
        b"Message-ID: <mixed-subject@acme.test>\r\n"
        b"Date: Mon, 01 Jan 2024 10:30:00 +0000\r\n"
        b"\r\n"
        b"Please see the details in your candidate portal.\r\n"
    )
    fake_mail = _FakeMail({b"1": raw})
    monkeypatch.setattr(client, "_connect_to_inbox", lambda: fake_mail)

    results = client.fetch_recent_emails(limit=1)

    assert len(results) == 1
    assert results[0]["subject"] == (
        "Acme Careers : Thank you for applying to Software Engineer"
    )
    judgment = judge_email(
        results[0]["sender"],
        results[0]["subject"],
        results[0]["body"],
    )
    assert judgment.disposition == "application"
    assert judgment.stage == "applied"
    assert infer_stage(results[0]["subject"], results[0]["body"]) == "applied"


def test_decode_subject_joins_adjacent_encoded_words():
    raw = "=?utf-8?q?Acme?= =?utf-8?q?_Careers?= : Thank you for applying"
    assert client._decode_subject(raw) == "Acme Careers : Thank you for applying"
    assert client._decode_subject("=?utf-8?q?Hello?= =?utf-8?q?World?=") == "HelloWorld"


def test_decode_subject_keeps_readable_text_after_a_later_unknown_charset():
    raw = "Thank you for applying =?not-a-charset?q?Acme?="
    subject = client._decode_subject(raw)
    assert subject is not None
    assert subject.startswith("Thank you for applying")
    assert "Acme" in subject


def test_fetch_keeps_message_when_a_later_subject_charset_is_unknown(monkeypatch):
    raw = (
        b"From: jobs@acme.test\r\n"
        b"Subject: Thank you for applying =?not-a-charset?q?Acme?=\r\n"
        b"Message-ID: <later-charset@acme.test>\r\n"
        b"Date: Mon, 01 Jan 2024 10:30:00 +0000\r\n"
        b"\r\n"
        b"We received your application.\r\n"
    )
    fake_mail = _FakeMail({b"1": raw})
    monkeypatch.setattr(client, "_connect_to_inbox", lambda: fake_mail)

    results = client.fetch_recent_emails(limit=1)

    assert len(results) == 1
    assert results[0]["subject"].startswith("Thank you for applying")
    judgment = judge_email(
        results[0]["sender"],
        results[0]["subject"],
        results[0]["body"],
    )
    assert judgment.disposition == "application"
    assert judgment.stage == "applied"


def test_extract_body_keeps_plaintext_when_html_is_only_an_image():
    msg = EmailMessage()
    msg.set_content(
        "Thank you for applying to Software Engineer. We received your application."
    )
    msg.add_alternative(
        "<html><body><img src='https://cdn.example/logo.png'></body></html>",
        subtype="html",
    )

    body = client._extract_body(msg)

    assert "Thank you for applying" in body
    assert "Software Engineer" in body
    judgment = judge_email("jobs@acme.test", "Application update", body)
    assert judgment.disposition == "application"
    assert judgment.stage == "applied"


def test_extract_body_keeps_plaintext_when_html_is_only_a_browser_stub():
    msg = EmailMessage()
    msg.set_content(
        "You are invited to interview for Software Engineer at Acme. "
        "Please join the Zoom meeting."
    )
    msg.add_alternative(
        "<html><body><p>View this email in your browser</p>"
        "<img src='https://cdn.example/p.gif'></body></html>",
        subtype="html",
    )

    body = client._extract_body(msg)

    assert "invited to interview" in body
    assert "Software Engineer" in body
    judgment = judge_email("jobs@acme.test", "Interview", body)
    assert judgment.disposition == "application"
    assert judgment.stage == "interview"


def test_extract_body_still_prefers_html_when_it_has_the_message():
    msg = EmailMessage()
    msg.set_content("Short plaintext.")
    msg.add_alternative(
        "<html><body><p>Thank you for applying to Software Engineer at Acme. "
        "We received your application.</p></body></html>",
        subtype="html",
    )

    body = client._extract_body(msg)

    assert "Thank you for applying" in body
    assert "Short plaintext." not in body
    judgment = judge_email("jobs@acme.test", "Update", body)
    assert judgment.disposition == "application"
    assert judgment.stage == "applied"


def test_extract_body_keeps_plaintext_when_html_chrome_is_longer():
    msg = EmailMessage()
    msg.set_content(
        "Thank you for applying to Software Engineer. We received your application."
    )
    msg.add_alternative(
        "<html><body>"
        "<p>View this email in your browser</p>"
        "<p>Home Jobs About Careers Contact Privacy Terms Cookie settings "
        "Manage preferences</p>"
        "<p>You are receiving this message because you created a candidate "
        "profile.</p>"
        "<img src='https://cdn.example/logo.png'>"
        "<p>Acme Talent Team | 100 Example Street | Confidentiality notice "
        "for intended recipient only</p>"
        "</body></html>",
        subtype="html",
    )

    body = client._extract_body(msg)

    assert "Thank you for applying" in body
    assert "View this email in your browser" not in body
    judgment = judge_email("jobs@acme.test", "Update", body)
    assert judgment.disposition == "application"
    assert judgment.stage == "applied"


def test_extract_body_keeps_plaintext_interview_when_html_is_tracking_copy():
    msg = EmailMessage()
    msg.set_content(
        "You are invited to interview for Software Engineer at Acme. "
        "Please join the Zoom meeting."
    )
    msg.add_alternative(
        "<html><body><p>Having trouble viewing this email? Open in browser. "
        "Click here to update your communication preferences and download "
        "our mobile app today.</p>"
        "<img src='https://track.example/open.gif' width='1' height='1'>"
        "</body></html>",
        subtype="html",
    )

    body = client._extract_body(msg)

    assert "invited to interview" in body
    assert "Having trouble viewing this email?" not in body
    judgment = judge_email("jobs@acme.test", "Interview", body)
    assert judgment.disposition == "application"
    assert judgment.stage == "interview"


def test_extract_body_keeps_shorter_html_confirmation_over_longer_plaintext_quote():
    msg = EmailMessage()
    msg.set_content(
        "Thank you for applying.\n\nOn Mon recruiter wrote:\n"
        "> Please apply to Software Engineer at Acme. We received many "
        "applications. Details follow. Details follow. Details follow. "
        "Details follow. Details follow. Details follow."
    )
    msg.add_alternative(
        "<html><body><p>Thank you for applying to Software Engineer at Acme. "
        "We received your application.</p></body></html>",
        subtype="html",
    )

    body = client._extract_body(msg)

    assert "Thank you for applying to Software Engineer at Acme" in body
    assert "Details follow" not in body
    judgment = judge_email("jobs@acme.test", "Update", body)
    assert judgment.disposition == "application"
    assert judgment.stage == "applied"


def test_extract_body_keeps_html_href_zoom_interview_with_open_position():
    """Visible text can say "this link" while the Zoom URL lives only in the href.

    URL cleanup used to drop that host. The career footer then made the inbox
    skip a real Greenhouse interview.
    """
    msg = EmailMessage()
    msg["Subject"] = "Interview"
    msg.set_content(
        "Please join this link Tuesday 2pm regarding the open position. "
        "https://zoom.us/j/555111222"
    )
    msg.add_alternative(
        "<html><body><p>Please join "
        '<a href="https://zoom.us/j/555111222">this link</a> '
        "Tuesday 2pm regarding the open position.</p></body></html>",
        subtype="html",
    )

    body = client._extract_body(msg)

    assert "zoom.us/j/555111222" in body
    judgment = judge_email("notifications@greenhouse.io", "Interview", body)
    assert judgment.disposition == "application"
    assert judgment.stage == "interview"


def test_extract_body_keeps_google_meet_href_interview_with_open_position():
    msg = EmailMessage()
    msg.add_alternative(
        "<html><body><p>Please join "
        '<a href="https://meet.google.com/abc-defg-hij">this link</a> '
        "Tuesday 2pm regarding the open position.</p></body></html>",
        subtype="html",
    )

    body = client._extract_body(msg)

    assert "meet.google.com/abc-defg-hij" in body
    assert "google meet" in body.lower()
    judgment = judge_email("notifications@greenhouse.io", "Interview", body)
    assert judgment.disposition == "application"
    assert judgment.stage == "interview"


def test_normalize_keeps_meeting_url_and_still_strips_tracking_links():
    text = client._normalize_body_text(
        "Please join https://zoom.us/j/555111222 Tuesday 2pm. "
        "https://track.example/open?id=1"
    )
    assert "zoom.us/j/555111222" in text
    assert "track.example" not in text


def test_extract_body_webinar_href_with_apply_now_stays_skipped():
    msg = EmailMessage()
    msg.add_alternative(
        "<html><body><p>You are invited to our recruiting webinar. "
        '<a href="https://zoom.us/j/999">Join this Zoom meeting</a>. '
        "Learn about the interview process. Apply now.</p></body></html>",
        subtype="html",
    )

    body = client._extract_body(msg)
    judgment = judge_email("events@acme.example", "Recruiting webinar", body)
    assert judgment.disposition == "skip"
