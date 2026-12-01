from typing import Annotated

from fastapi import Depends, Header, HTTPException, status
from fastapi.security import OAuth2PasswordBearer
from jose import JWTError
from sqlalchemy.orm import Session

from app.auth.demo_session import demo_principal, is_demo_principal, token_requests_demo
from app.auth.jwt_handler import decode_access_token
from app.db.database import SessionLocal
from app.db.demo_schema import DemoSchemaError, bind_demo_schema, session_uses_demo_schema
from app.db.models import User
from app.db.repositories.user_repo import UserRepository

oauth2_scheme = OAuth2PasswordBearer(tokenUrl="/api/v1/auth/login")


def _bearer_token(authorization: Annotated[str | None, Header()] = None) -> str | None:
    if not authorization:
        return None
    scheme, _, value = authorization.partition(" ")
    if scheme.lower() != "bearer":
        return None
    token = value.strip()
    return token or None


def get_db(token: Annotated[str | None, Depends(_bearer_token)] = None):
    db = SessionLocal()
    try:
        if token_requests_demo(token):
            try:
                bind_demo_schema(db)
            except DemoSchemaError as exc:
                raise HTTPException(
                    status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                    detail="Demo data is unavailable",
                ) from exc
        yield db
    finally:
        db.close()


def get_current_user(
    token: Annotated[str, Depends(oauth2_scheme)],
    db: Annotated[Session, Depends(get_db)],
) -> User:
    credentials_exc = HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Could not validate credentials",
        headers={"WWW-Authenticate": "Bearer"},
    )
    try:
        payload = decode_access_token(token)
    except JWTError:
        raise credentials_exc

    if payload.get("demo") is True:
        if not token_requests_demo(token) or not session_uses_demo_schema(db):
            if not token_requests_demo(token):
                raise credentials_exc
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="Demo data is unavailable",
            )
        # Not loaded from the users table, and not an admin.
        return demo_principal()

    username: str | None = payload.get("sub")
    if not username:
        raise credentials_exc

    user = UserRepository(db).find_by_username(username)
    if user is None:
        raise credentials_exc
    return user


def require_admin(current_user: Annotated[User, Depends(get_current_user)]) -> User:
    if is_demo_principal(current_user):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Demo is read-only")
    if current_user.role != "admin":
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Admin access required")
    return current_user


def require_reader(current_user: Annotated[User, Depends(get_current_user)]) -> User:
    """Admin, or a demo session. A viewer and a demo session are not admins."""
    if current_user.role == "admin" and not is_demo_principal(current_user):
        return current_user
    if is_demo_principal(current_user):
        return current_user
    raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Admin access required")


CurrentUser = Annotated[User, Depends(get_current_user)]
AdminUser = Annotated[User, Depends(require_admin)]
ReaderUser = Annotated[User, Depends(require_reader)]
