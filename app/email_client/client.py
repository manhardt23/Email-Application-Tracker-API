import email
import imaplib
import logging
import re
import socket
import time
from datetime import UTC, datetime, timedelta
from email.header import decode_header
from email.utils import parsedate_to_datetime
from typing import Any

from bs4 import BeautifulSoup

from app.config import get_settings
from app.email_client.application_signals import (
    _keyword_hits,
    combined_text,
    infer_stage_from_text,
)

logger = logging.getLogger(__name__)

# Meeting links are the interview signal when the visible text only says
# "this link". Classification runs on the stored body, so these hosts have
# to survive URL cleanup. Other links stay stripped.
_MEETING_URL_RE = re.compile(
    r"(?:https?://|www\.)(?:[\w-]+\.)*"
    r"(?:zoom\.us|zoom\.com|meet\.google\.com|"
    r"teams\.microsoft\.com|teams\.live\.com|webex\.com)"
    r"(?:/[^\s]*)?",
    re.IGNORECASE,
)

# Errors that are worth retrying once (network blip, server reset, timeout).
# imaplib.IMAP4.abort is raised on broken connections; OSError/socket.timeout
# cover TCP-level failures. imaplib.IMAP4.error is a permanent protocol error
# (bad credentials, mailbox not found) — do NOT retry those.
_TRANSIENT_IMAP_ERRORS = (imaplib.IMAP4.abort, OSError, socket.timeout, TimeoutError)

# Single retry with a short back-off — keeps cron jobs fast while surviving
# transient server resets (Comcast IMAP is occasionally flaky).
_CONNECT_RETRY_DELAY_SECONDS = 2
_CONNECT_MAX_ATTEMPTS = 2


def _connect_to_inbox(timeout: int | None = None):
    settings = get_settings()
    imap_timeout = timeout if timeout is not None else getattr(settings, "imap_timeout_seconds", 30)
    mail = imaplib.IMAP4_SSL(settings.imap_server, timeout=imap_timeout)
    try:
        mail.login(settings.email_user, settings.email_pass)
        mail.select("inbox")
    except Exception:
        _close_mail(mail)
        raise
    return mail


def fetch_recent_emails(
    limit: int,
    since_uid: int = 1,
    failed_uids: list[int] | None = None,
    searched_uids: list[int] | None = None,
) -> list[dict]:
    """Fetch up to *limit* emails with UID >= *since_uid*.

    The window is the oldest matching UIDs, returned newest-first. The worker
    stores the highest UID it saw and resumes after it, so a newer slice would
    leave the rest of this search unprocessed and then jump the cursor past it.
    A fetch that did not return the message is appended to *failed_uids* so
    that UID is retried instead of being skipped for good. *searched_uids*
    receives every UID in that window, including messages the parser skipped.

    Retries the connect+search phase once on transient network errors. Per-message
    fetch errors are logged and skipped without aborting the whole run (no log spam).
    """
    mail = None

    for attempt in range(1, _CONNECT_MAX_ATTEMPTS + 1):
        try:
            mail = _connect_to_inbox()
            start_uid = max(1, since_uid)
            status, data = mail.uid("search", None, f"UID {start_uid}:*")
            if status != "OK":
                _close_mail(mail)
                mail = None
                raise RuntimeError(f"IMAP search failed: {status}")
            break
        except _TRANSIENT_IMAP_ERRORS as exc:
            _close_mail(mail)
            mail = None
            if attempt < _CONNECT_MAX_ATTEMPTS:
                logger.warning(
                    "Transient IMAP error on attempt %d/%d: %s — retrying in %ds",
                    attempt,
                    _CONNECT_MAX_ATTEMPTS,
                    exc,
                    _CONNECT_RETRY_DELAY_SECONDS,
                )
                time.sleep(_CONNECT_RETRY_DELAY_SECONDS)
            else:
                logger.error(
                    "IMAP connection failed after %d attempts: %s", _CONNECT_MAX_ATTEMPTS, exc
                )
                raise
        except imaplib.IMAP4.error as exc:
            # Permanent error (auth failure, bad mailbox) — fail fast, no retry.
            logger.error("Permanent IMAP error: %s", exc)
            _close_mail(mail)
            raise

    try:
        if not data or not data[0]:
            logger.info("No emails found in inbox")
            return []

        mail_uids = data[0].split()
        # Oldest window, still newest-first inside it. mail_uids[-limit:] is the
        # newest mail, and the worker cursor would then skip every UID before it.
        window_uids = mail_uids[:limit]
        recent_uids = list(reversed(window_uids))
        _record_searched_uids(searched_uids, window_uids)
        logger.debug(
            "IMAP search returned %d UIDs from start_uid=%d; processing %d",
            len(mail_uids),
            start_uid,
            len(recent_uids),
        )

        return _parse_uids(mail, recent_uids, failed_uids)
    finally:
        _close_mail(mail)


def fetch_emails_by_date_range(
    limit: int,
    from_date: datetime,
    to_date: datetime | None = None,
    failed_uids: list[int] | None = None,
) -> list[dict]:
    """Fetch up to *limit* emails in [from_date, to_date], oldest first."""
    mail = None
    end_date = to_date or datetime.now(UTC)
    from_date_utc = _as_utc(from_date)
    to_date_utc = _as_utc(end_date)

    if from_date_utc > to_date_utc:
        raise ValueError("from_date must be <= to_date")

    imap_since = from_date_utc.strftime("%d-%b-%Y")
    # IMAP BEFORE is date-only and exclusive; add 1 day to include the end date.
    imap_before = (to_date_utc + timedelta(days=1)).strftime("%d-%b-%Y")

    for attempt in range(1, _CONNECT_MAX_ATTEMPTS + 1):
        try:
            mail = _connect_to_inbox()
            status, data = mail.uid(
                "search",
                None,
                f'(SINCE "{imap_since}" BEFORE "{imap_before}")',
            )
            if status != "OK":
                _close_mail(mail)
                mail = None
                raise RuntimeError(f"IMAP date-range search failed: {status}")
            break
        except _TRANSIENT_IMAP_ERRORS as exc:
            _close_mail(mail)
            mail = None
            if attempt < _CONNECT_MAX_ATTEMPTS:
                logger.warning(
                    "Transient IMAP error on attempt %d/%d: %s — retrying in %ds",
                    attempt,
                    _CONNECT_MAX_ATTEMPTS,
                    exc,
                    _CONNECT_RETRY_DELAY_SECONDS,
                )
                time.sleep(_CONNECT_RETRY_DELAY_SECONDS)
            else:
                logger.error(
                    "IMAP connection failed after %d attempts: %s",
                    _CONNECT_MAX_ATTEMPTS,
                    exc,
                )
                raise
        except imaplib.IMAP4.error as exc:
            logger.error("Permanent IMAP error: %s", exc)
            _close_mail(mail)
            raise

    try:
        if not data or not data[0]:
            logger.info("No emails found in backfill date range")
            return []

        mail_uids = data[0].split()
        target_uids = mail_uids[:limit]
        parsed = _parse_uids(mail, target_uids, failed_uids)
        filtered: list[dict] = []
        for row in parsed:
            received = row.get("received_date")
            if received is None:
                continue
            received_utc = _as_utc(received)
            if from_date_utc <= received_utc <= to_date_utc:
                filtered.append(row)
        return filtered
    finally:
        _close_mail(mail)


def fetch_specific_uids(
    uids: list[int],
    failed_uids: list[int] | None = None,
) -> list[dict]:
    """Fetch these UIDs directly, outside the per-run search window.

    A transient connection failure records every requested UID as failed and
    returns nothing, so the window that already succeeded can still be saved.
    """
    if not uids:
        return []

    mail = None
    for attempt in range(1, _CONNECT_MAX_ATTEMPTS + 1):
        try:
            mail = _connect_to_inbox()
            break
        except _TRANSIENT_IMAP_ERRORS as exc:
            _close_mail(mail)
            mail = None
            if attempt < _CONNECT_MAX_ATTEMPTS:
                logger.warning(
                    "Transient IMAP error on deferred fetch attempt %d/%d: %s — retrying in %ds",
                    attempt,
                    _CONNECT_MAX_ATTEMPTS,
                    exc,
                    _CONNECT_RETRY_DELAY_SECONDS,
                )
                time.sleep(_CONNECT_RETRY_DELAY_SECONDS)
            else:
                logger.error(
                    "IMAP connection failed for deferred uids after %d attempts: %s",
                    _CONNECT_MAX_ATTEMPTS,
                    exc,
                )
                for uid in uids:
                    _record_failed_uid(failed_uids, uid)
                return []
        except imaplib.IMAP4.error as exc:
            logger.error("Permanent IMAP error: %s", exc)
            _close_mail(mail)
            raise

    try:
        encoded = [str(uid).encode() for uid in uids]
        return _parse_uids(mail, encoded, failed_uids)
    finally:
        _close_mail(mail)


def get_uid_received_date(uid: int, timeout: int | None = None) -> datetime | None:
    """Return the Date header timestamp for a specific UID.

    None means the UID is not in the mailbox. The worker treats None as a
    missing cursor and jumps to the mailbox head, which drops every message
    that arrived after that UID. A message that is present but has no Date
    header, or a Date header ``parsedate_to_datetime`` cannot read (including
    ISO-8601), is still in the mailbox. Return the current time so the cursor
    stays put instead of skipping the mail that followed it, and so a bad
    Date header does not crash the next check.
    """
    mail = _connect_to_inbox(timeout=timeout)
    try:
        status, msg_data = mail.uid("fetch", str(uid), "(BODY.PEEK[HEADER.FIELDS (DATE)])")
        if status != "OK" or not msg_data or msg_data == [None]:
            return None

        saw_message = False
        for part in msg_data:
            if not isinstance(part, tuple) or len(part) < 2:
                continue
            payload = part[1]
            if not isinstance(payload, (bytes, bytearray)):
                continue
            saw_message = True
            msg = email.message_from_bytes(payload)
            date_str = msg.get("Date")
            if not date_str:
                continue
            try:
                parsed = parsedate_to_datetime(date_str)
            except (TypeError, ValueError, OverflowError):
                logger.warning(
                    "UID %s is present but Date header %r could not be parsed; keeping cursor",
                    uid,
                    date_str,
                )
                return datetime.now(UTC)
            return parsed.replace(tzinfo=UTC) if parsed.tzinfo is None else parsed.astimezone(UTC)
        if saw_message:
            logger.info("UID %s is present but has no Date header; keeping cursor", uid)
            return datetime.now(UTC)
        return None
    finally:
        _close_mail(mail)


def get_latest_uid(timeout: int | None = None) -> int | None:
    """Return the newest UID currently available in the inbox."""
    mail = _connect_to_inbox(timeout=timeout)
    try:
        status, data = mail.uid("search", None, "UID 1:*")
        if status != "OK" or not data or not data[0]:
            return None
        raw_uid = data[0].split()[-1]
        return int(raw_uid.decode() if isinstance(raw_uid, bytes) else raw_uid)
    except ValueError:
        logger.warning("Could not parse latest inbox UID")
        return None
    finally:
        _close_mail(mail)


def _close_mail(mail) -> None:
    if not mail:
        return
    try:
        mail.close()
    except Exception as e:
        logger.warning("IMAP close() failed: %s", e)
    try:
        mail.logout()
    except Exception as e:
        logger.warning("IMAP logout() failed: %s", e)


def _extract_body(msg) -> str:
    """Extract clean text from email content using HTML-first parsing."""
    html_parts: list[str] = []
    plain_parts: list[str] = []

    if msg.is_multipart():
        for part in msg.walk():
            if part.get_content_disposition() == "attachment":
                continue
            content_type = part.get_content_type()
            if content_type not in ("text/plain", "text/html"):
                continue
            decoded_payload = _decode_payload(part)
            if not decoded_payload:
                continue
            if content_type == "text/html":
                html_parts.append(decoded_payload)
            else:
                plain_parts.append(decoded_payload)
    else:
        content_type = msg.get_content_type()
        decoded_payload = _decode_payload(msg)
        if decoded_payload:
            if content_type == "text/html":
                html_parts.append(decoded_payload)
            else:
                plain_parts.append(decoded_payload)

    # Prefer HTML when it carries the message. An image-only or stub HTML
    # part used to hide the plaintext confirmation or interview, and the
    # inbox check then stored an empty body and skipped the email.
    html_rendered = " ".join(_html_to_text(part) for part in html_parts)
    plain_rendered = " ".join(plain_parts)
    html_text = _normalize_body_text(html_rendered)
    plain_text = _normalize_body_text(plain_rendered)
    return _choose_body_text(html_text, plain_text)


def _decode_payload(part: Any) -> str:
    payload = part.get_payload(decode=True)
    if payload is None:
        return ""
    charset = part.get_content_charset() or "utf-8"
    return _decode_bytes(payload, charset)


def _decode_bytes(payload: bytes, charset: str | None) -> str:
    try:
        return payload.decode(charset or "utf-8", errors="ignore")
    except (LookupError, UnicodeDecodeError):
        return payload.decode("utf-8", errors="ignore")


def _job_wording_rank(text: str) -> int:
    """2 when the body has a lifecycle stage, 1 for weaker job wording, else 0."""
    normalized = combined_text(None, text)
    if not normalized:
        return 0
    if infer_stage_from_text(normalized):
        return 2
    if _keyword_hits(normalized):
        return 1
    return 0


def _choose_body_text(html_text: str, plain_text: str) -> str:
    """Keep HTML when it carries the message.

    Use plaintext when HTML is empty, or when HTML lacks the job wording
    that plaintext has. Length is not a signal: chrome can be longer than a
    confirmation, and a quoted thread can be longer than a short HTML note.
    """
    if not html_text:
        return plain_text
    if _job_wording_rank(plain_text) > _job_wording_rank(html_text):
        return plain_text
    return html_text


def _html_to_text(html: str) -> str:
    soup = BeautifulSoup(html, "html.parser")

    for tag in soup(["script", "style"]):
        tag.decompose()

    # Use line separators so list/table structures do not collapse into one token.
    text = soup.get_text(separator="\n")
    # get_text drops hrefs. An interview that says "join this link" then
    # loses the Zoom or Meet URL, and a career footer makes the inbox skip it.
    hrefs = [
        tag["href"].strip()
        for tag in soup.find_all("a", href=True)
        if isinstance(tag.get("href"), str) and tag["href"].strip()
    ]
    if hrefs:
        text = text + "\n" + "\n".join(hrefs)
    return text


def _meeting_urls(text: str) -> list[str]:
    found: list[str] = []
    for match in _MEETING_URL_RE.finditer(text or ""):
        url = match.group(0).rstrip(").,;]>\"'")
        if url and url not in found:
            found.append(url)
    return found


def _normalize_body_text(body: str) -> str:
    # Clean up noise, but keep the meeting URL the classifier looks for.
    meeting_urls = _meeting_urls(body)
    body = re.sub(r"http\S+", "", body)
    body = re.sub(r"www\.\S+", "", body)
    # Cut a signature only while the body is still lines. Collapsing whitespace
    # first made "(--|__|==).*" and "unsubscribe.*" run through the rest of the
    # message. A forwarded "-----Original Message-----", a sentence with "--",
    # or an unsubscribe line then stored an empty body, and the inbox check
    # treated a confirmation or interview as not job mail.
    kept: list[str] = []
    for line in body.splitlines():
        if line.strip() in {"--", "__", "=="}:
            break
        kept.append(re.sub(r"(?i)unsubscribe.*", "", line))
    body = " ".join(kept)
    body = re.sub(r"\s+", " ", body)
    body = body.strip()
    if meeting_urls:
        body = f"{body} {' '.join(meeting_urls)}".strip()
        # meet.google.com does not contain the words "google meet".
        if any("meet.google.com" in url.lower() for url in meeting_urls):
            if "google meet" not in body.lower():
                body = f"{body} google meet"
    return body


def _decode_subject(raw_subject: Any) -> str | None:
    if raw_subject is None:
        return None
    # decode_header splits a mixed subject into encoded and plain chunks.
    # Keeping only the first chunk dropped "Thank you for applying" after an
    # encoded employer name, and the inbox check skipped the confirmation.
    parts: list[str] = []
    for decoded, encoding in decode_header(raw_subject):
        if isinstance(decoded, bytes):
            parts.append(_decode_bytes(decoded, encoding))
        else:
            parts.append(str(decoded))
    return _optional_str("".join(parts))


def _optional_str(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _uid_text(uid: bytes | str) -> str:
    if isinstance(uid, bytes):
        return uid.decode(errors="replace")
    return str(uid)


def _record_searched_uids(searched_uids: list[int] | None, uids: list[bytes]) -> None:
    """Remember the UID window the worker must be able to advance past."""
    if searched_uids is None:
        return
    searched_uids.clear()
    for uid in uids:
        try:
            parsed = int(_uid_text(uid))
        except ValueError:
            logger.warning("Could not record searched IMAP uid=%r", uid)
            continue
        if parsed not in searched_uids:
            searched_uids.append(parsed)


def _record_failed_uid(failed_uids: list[int] | None, uid: bytes | str) -> None:
    """Remember a UID whose FETCH did not return a readable message.

    A missing Message-ID is not recorded. That message was read and skipped
    on purpose, and retrying it would stop the cursor forever. An unexpected
    parse error is recorded so the cursor cannot jump unread mail.
    """
    if failed_uids is None:
        return
    try:
        parsed = int(_uid_text(uid))
    except ValueError:
        logger.warning("Could not record failed IMAP uid=%r", uid)
        return
    if parsed not in failed_uids:
        failed_uids.append(parsed)


def _parse_uids(
    mail,
    uids: list[bytes],
    failed_uids: list[int] | None = None,
) -> list[dict]:
    results = []
    for uid in uids:
        try:
            status, msg_data = mail.uid("fetch", uid, "(RFC822)")
        except _TRANSIENT_IMAP_ERRORS as exc:
            # A timeout or dropped connection on one message used to be logged
            # and skipped. The worker then stored the highest UID it did read,
            # so this message was never fetched again.
            logger.error(
                "Transient IMAP fetch error for uid=%s: %s",
                _uid_text(uid),
                exc,
            )
            _record_failed_uid(failed_uids, uid)
            continue
        except Exception as exc:
            logger.error("Error fetching email uid=%s: %s", _uid_text(uid), exc)
            _record_failed_uid(failed_uids, uid)
            continue

        if status != "OK" or not msg_data:
            logger.warning(
                "Failed to fetch uid=%s — IMAP status: %s",
                _uid_text(uid),
                status,
            )
            _record_failed_uid(failed_uids, uid)
            continue

        saw_payload = False
        skipped_missing_id = False
        parsed_ok = False
        try:
            for part in msg_data:
                if not isinstance(part, tuple):
                    continue
                saw_payload = True

                msg = email.message_from_bytes(part[1])
                sender = _optional_str(msg.get("From"))
                message_id = _optional_str(msg.get("Message-ID"))
                if not message_id:
                    logger.warning(
                        "Skipping uid=%s: missing required Message-ID header",
                        _uid_text(uid),
                    )
                    skipped_missing_id = True
                    continue

                email_date = None
                date_str = msg.get("Date")
                if date_str:
                    try:
                        email_date = parsedate_to_datetime(date_str)
                    except Exception as e:
                        logger.warning(
                            "Could not parse date for uid=%s: %s",
                            _uid_text(uid),
                            e,
                        )

                raw_subject = msg.get("Subject")
                subject = _decode_subject(raw_subject)

                body = _extract_body(msg)
                raw_headers = dict(msg.items())

                results.append({
                    "message_id": message_id,
                    "uid": _uid_text(uid),
                    "sender": sender,
                    "subject": subject,
                    "received_date": email_date,
                    "body_text": _optional_str(body),
                    "raw_headers": raw_headers or None,
                    # Backward-compat aliases; remove after service migration.
                    "body": body,
                    "date": email_date,
                })
                parsed_ok = True
        except Exception as e:
            logger.error("Error processing email uid=%s: %s", _uid_text(uid), e)
            _record_failed_uid(failed_uids, uid)
            continue

        if not parsed_ok and not skipped_missing_id:
            logger.warning(
                "Failed to fetch uid=%s — IMAP status: %s",
                _uid_text(uid),
                status if saw_payload else "no payload",
            )
            _record_failed_uid(failed_uids, uid)
    return results


def _as_utc(value: datetime) -> datetime:
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)
