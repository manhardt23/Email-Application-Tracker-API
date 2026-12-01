"""A demo session is a normal JWT with a demo claim. It is not an admin token.

Issuing it uses the existing ``JWT_SECRET``. There is no second secret.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from jose import JWTError, jwt

from app.auth.jwt_handler import decode_access_token
from app.config import get_settings
from app.db.models import User

DEMO_SUBJECT = "demo"
DEMO_ROLE = "demo"


def create_demo_token() -> str:
    settings = get_settings()
    expire = datetime.now(UTC) + timedelta(minutes=settings.jwt_expiry_minutes)
    payload = {
        "sub": DEMO_SUBJECT,
        "role": DEMO_ROLE,
        "demo": True,
        "exp": expire,
    }
    return jwt.encode(payload, settings.jwt_secret, algorithm=settings.jwt_algorithm)


def token_requests_demo(token: str | None) -> bool:
    """True only for a token this app issued as a demo session."""
    if not token:
        return False
    try:
        payload = decode_access_token(token)
    except JWTError:
        return False
    return (
        payload.get("demo") is True
        and payload.get("role") == DEMO_ROLE
        and payload.get("sub") == DEMO_SUBJECT
    )


def demo_principal() -> User:
    """A request principal that is not loaded from the real ``users`` table."""
    return User(id=0, username=DEMO_SUBJECT, password_hash="!", role=DEMO_ROLE)


def is_demo_principal(user: User) -> bool:
    return user.role == DEMO_ROLE and user.username == DEMO_SUBJECT
