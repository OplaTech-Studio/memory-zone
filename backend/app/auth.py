"""Authentication — the single admin account (JWT session) and API keys for agents."""

import datetime
import hashlib
from typing import Any

from fastapi import Depends, HTTPException, Security, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
import jwt
from passlib.context import CryptContext
from sqlalchemy.orm import Session, selectinload

from app.dependencies import get_db
from app.models.database import DBAPIKey, DBSchemaMark, DBUser, utcnow
from app.config import settings

# Security schemes
security = HTTPBearer()
pwd_context = CryptContext(schemes=["bcrypt"], deprecated="auto")

# JWT configuration
SECRET_KEY = settings.jwt_secret_key
ALGORITHM = "HS256"
ACCESS_TOKEN_EXPIRE_MINUTES = 1440  # 1 day


# ── Password Hashing ──────────────────────────────────────────────────

def _whole(password: str) -> str:
    """bcrypt reads 72 bytes and no more, and refuses a zero byte: of such a password all of it
    has to count."""
    raw = password.encode()
    return password if len(raw) <= 72 and b"\0" not in raw else hashlib.sha256(raw).hexdigest()


def verify_password(plain_password: str, hashed_password: str) -> bool:
    """Verify a plain text password against its bcrypt hash."""
    return pwd_context.verify(_whole(plain_password), hashed_password)


def get_password_hash(password: str) -> str:
    """Generate a bcrypt hash from a plain text password."""
    return pwd_context.hash(_whole(password))


# ── API Key Utilities ─────────────────────────────────────────────────

def hash_api_key(key: str) -> str:
    """Return the SHA-256 hex digest of a raw API key."""
    return hashlib.sha256(key.encode()).hexdigest()


# ── JWT Token Utilities ────────────────────────────────────────────────

def password_mark(user: DBUser) -> str:
    """Stands in a session for the password it was opened with, so that a new password ends it."""
    return hashlib.sha256(user.hashed_password.encode()).hexdigest()[:16]


def _ended_mark(token: str) -> str:
    """The row that says a session was signed out. Without the signature, which can be written in
    more than one way."""
    return f"ended:{hashlib.sha256(token.rpartition('.')[0].encode()).hexdigest()}"


def end_session(token: str, db: Session) -> None:
    """Refuse this token from now on; other sessions stay. Kept for as long as it would be valid."""
    over = utcnow() - datetime.timedelta(minutes=2 * ACCESS_TOKEN_EXPIRE_MINUTES)
    db.query(DBSchemaMark).filter(
        DBSchemaMark.name.startswith("ended:"), DBSchemaMark.done_at < over
    ).delete(synchronize_session=False)
    db.merge(DBSchemaMark(name=_ended_mark(token)))
    db.commit()


def create_access_token(data: dict[str, Any], expires_delta: datetime.timedelta | None = None) -> str:
    """Generate a signed JWT access token."""
    to_encode = data.copy()
    if expires_delta:
        expire = datetime.datetime.utcnow() + expires_delta
    else:
        expire = datetime.datetime.utcnow() + datetime.timedelta(minutes=ACCESS_TOKEN_EXPIRE_MINUTES)
    to_encode.update({"exp": expire})
    encoded_jwt = jwt.encode(to_encode, SECRET_KEY, algorithm=ALGORITHM)
    return encoded_jwt


# ── FastAPI Dependencies ──────────────────────────────────────────────

def get_current_user(
    credentials: HTTPAuthorizationCredentials = Security(security),
    db: Session = Depends(get_db),
) -> DBUser:
    """Validate JWT token from Authorization header and return the user.

    Sync on purpose — see login(). This runs on every authenticated request and does a
    blocking database query, so as an async dependency it blocked the event loop that often.
    """
    token = credentials.credentials
    try:
        payload = jwt.decode(token, SECRET_KEY, algorithms=[ALGORITHM])
        username: str | None = payload.get("sub")
        if username is None:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Invalid credentials: username missing from token",
            )
    except jwt.PyJWTError:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Could not validate credentials token",
        )

    user = db.query(DBUser).filter(DBUser.username == username).first()
    if user is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="User not found",
        )
    if payload.get("pw") != password_mark(user) or db.get(DBSchemaMark, _ended_mark(token)):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="This session has ended, sign in again",
        )
    # End the read transaction here rather than letting it run to the end of the request. A
    # Session holds its pooled connection from the first SELECT until commit or close, and
    # get_db only closes when the response is done — so every authenticated request pinned one
    # of the pool's connections for its whole duration, including the seconds an async handler
    # spends awaiting Neo4j and the LLM. With the pool at db_pool_size + db_max_overflow, that
    # many slow requests exhausted it and everything else, /auth/login included, queued on
    # pool_timeout and then failed. Safe to do because everything the caller needs is already
    # eager-loaded above and SessionLocal sets expire_on_commit=False; the session stays usable
    # and takes a fresh connection if a handler queries again.
    db.commit()

    return user


def verify_api_key(
    credentials: HTTPAuthorizationCredentials = Security(security),
    db: Session = Depends(get_db),
) -> DBUser:
    """Validate Bearer API key against stored hashes and return the user that owns it.

    Sync on purpose — see get_current_user().
    """
    token = credentials.credentials
    hashed_token = hash_api_key(token)

    db_key = (
        db.query(DBAPIKey)
        .options(selectinload(DBAPIKey.user))
        .filter(DBAPIKey.hashed_key == hashed_token)
        .first()
    )
    if db_key is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid Zep API Key. Unauthorized access to Context Lake.",
        )

    # End the read transaction here rather than letting it run to the end of the request. A
    # Session holds its pooled connection from the first SELECT until commit or close, and
    # get_db only closes when the response is done — so every authenticated request pinned one
    # of the pool's connections for its whole duration, including the seconds an async handler
    # spends awaiting Neo4j and the LLM. With the pool at db_pool_size + db_max_overflow, that
    # many slow requests exhausted it and everything else, /auth/login included, queued on
    # pool_timeout and then failed. Safe to do because everything the caller needs is already
    # eager-loaded above and SessionLocal sets expire_on_commit=False; the session stays usable
    # and takes a fresh connection if a handler queries again.
    db.commit()

    # Return the user who owns this API key
    if db_key.user is None:
        # Key has no owner (unassociated or system-wide key)
        # Treat as admin for backwards compatibility / internal use
        system_user = DBUser(username="system", role="admin")
        return system_user

    return db_key.user


def verify_caller(
    credentials: HTTPAuthorizationCredentials = Security(security),
    db: Session = Depends(get_db),
) -> DBUser:
    """Accept either a signed-in person's session JWT or an agent's API key.

    Both resolve to the same ``DBUser`` — the single admin account.

    Sync on purpose, like both functions it delegates to — see get_current_user().

    Order matters for cost, not for security: the JWT attempt is pure CPU, so a session is
    settled without touching the database, and only a token that is not a valid session falls
    through to the key lookup. Each branch pins its own algorithm list. Never widen that to the
    algorithm named in the token's own header — with two accepted algorithms that is the
    alg-confusion hole, where an attacker re-signs with a public key and the server agrees.
    """
    token = credentials.credentials
    try:
        jwt.decode(token, SECRET_KEY, algorithms=[ALGORITHM])
    except jwt.PyJWTError:
        # Not a valid session token. A three-part token was *meant* to be one, so report an
        # expired session rather than a bad API key — the browser and the agent read this
        # message when they are trying to work out which credential to renew.
        if token.count(".") == 2:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Could not validate credentials token",
            )
        return verify_api_key(credentials, db)
    return get_current_user(credentials, db)
