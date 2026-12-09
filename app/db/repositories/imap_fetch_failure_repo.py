"""Timeouts for one inbox UID, and the deferred retries that follow them."""

from dataclasses import dataclass
from datetime import datetime

from app.db.models import ImapFetchFailure
from app.db.repositories.base import BaseRepository

# A UID that still times out on the fifth attempt is not fetched again.
MAX_FETCH_ATTEMPTS = 5


@dataclass(frozen=True)
class TimeoutNote:
    """One recorded timeout for a UID."""

    uid: int
    attempt_count: int
    last_attempt_at: datetime
    existed_before: bool
    just_gave_up: bool


class ImapFetchFailureRepository(BaseRepository):
    def deferred_uids(self, cursor_uid: int) -> list[int]:
        """UIDs already behind the cursor that still get a retry.

        The per-run window starts at ``cursor_uid + 1``, so these are fetched
        on their own and cannot pin that window.
        """
        rows = (
            self.session.query(ImapFetchFailure)
            .filter(
                ImapFetchFailure.uid <= cursor_uid,
                ImapFetchFailure.attempt_count >= 2,
                ImapFetchFailure.attempt_count < MAX_FETCH_ATTEMPTS,
            )
            .order_by(ImapFetchFailure.uid.asc())
            .all()
        )
        return [int(row.uid) for row in rows]

    def note_timeout(self, uid: int, attempted_at: datetime) -> TimeoutNote:
        """Record one timeout. The fifth one is the last."""
        row = self.session.get(ImapFetchFailure, uid)
        if row is not None and row.attempt_count >= MAX_FETCH_ATTEMPTS:
            return TimeoutNote(
                uid=uid,
                attempt_count=row.attempt_count,
                last_attempt_at=row.last_attempt_at,
                existed_before=True,
                just_gave_up=False,
            )
        existed_before = row is not None
        if row is None:
            row = ImapFetchFailure(
                uid=uid,
                attempt_count=1,
                last_attempt_at=attempted_at,
            )
            self.session.add(row)
        else:
            row.attempt_count += 1
            row.last_attempt_at = attempted_at
        just_gave_up = row.attempt_count >= MAX_FETCH_ATTEMPTS
        self.session.flush()
        return TimeoutNote(
            uid=uid,
            attempt_count=row.attempt_count,
            last_attempt_at=row.last_attempt_at,
            existed_before=existed_before,
            just_gave_up=just_gave_up,
        )

    def resolve(self, uid: int) -> None:
        """Drop the row once the message is stored, including as a duplicate."""
        row = self.session.get(ImapFetchFailure, uid)
        if row is not None:
            self.session.delete(row)
