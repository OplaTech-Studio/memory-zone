"""Authentication endpoints — /auth/login and /auth/logout for the single admin account."""

import datetime
import functools
import logging
import secrets
import threading
from collections import Counter

from fastapi import APIRouter, Depends, HTTPException, Request, Security, status
from fastapi.security import HTTPAuthorizationCredentials
from sqlalchemy.orm import Session

from app.auth import (
    create_access_token,
    end_session,
    get_current_user,
    get_password_hash,
    password_mark,
    security,
    verify_password,
)
from app.config import settings
from app.dependencies import get_db
from app.models.database import DBLoginAttempt, DBUser
from app.models.schemas import LoginRequest, Token
from app.routes.code import BodyLimitRoute

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/auth", tags=["Authentication"], route_class=BodyLimitRoute)

# Failed-login budget per (client ip, username), stored in the database so it survives a
# restart. Only failures are stored; a success clears the caller's rows.


# How many addresses together may use up their failures for one name.
ADDRESSES = 10


def _client_ip(request: Request) -> str:
    """Best-effort client address.

    Behind the TLS proxy, request.client.host is the proxy unless uvicorn is started with
    proxy_headers and a trusted forwarded-for list — run.py sets both, so this is the last
    address that no trusted proxy has, and not one that the client wrote itself. Falls back to the literal peer, which is still better than one global
    bucket: worst case the limit applies per-proxy rather than per-client, and the limiter
    degrades to coarse instead of absent.
    """
    return request.client.host if request.client else "unknown"


def _window_start() -> datetime.datetime:
    """Oldest timestamp still inside the window. Naive UTC, matching the column."""
    return datetime.datetime.utcnow() - datetime.timedelta(
        seconds=settings.login_window_seconds
    )


def _check_rate_limit(db: Session, ip: str, username: str, pending: int = 0) -> None:
    """Raise 429 when this (ip, username) pair has failed too often in the window."""
    if settings.login_max_attempts <= 0:  # 0 disables the limiter
        return
    cutoff = _window_start()
    # Prune every bucket, not just this one — otherwise a spray across usernames grows the
    # table without bound and nothing ever cleans it up. Cheap: the table only ever holds
    # recent failures.
    db.query(DBLoginAttempt).filter(DBLoginAttempt.created_at < cutoff).delete(
        synchronize_session=False
    )
    # One query for both the count and the oldest attempt, which is what Retry-After needs.
    # At most login_max_attempts rows come back by construction.
    recent = (
        db.query(DBLoginAttempt)
        .filter(
            DBLoginAttempt.ip == ip,
            DBLoginAttempt.username == username,
            DBLoginAttempt.created_at >= cutoff,
        )
        .order_by(DBLoginAttempt.created_at)
        .all()
    )
    # Who comes from ever new addresses, or writes them itself behind a gateway, is stopped later.
    if len(recent) < settings.login_max_attempts:
        everywhere = (
            db.query(DBLoginAttempt)
            .filter(DBLoginAttempt.username == username, DBLoginAttempt.created_at >= cutoff)
            .order_by(DBLoginAttempt.created_at)
            .all()
        )
        if len(everywhere) >= settings.login_max_attempts * ADDRESSES:
            recent = everywhere
    # Commit the prune whether or not this request is throttled: raising below would otherwise
    # roll it back, and the pruning would never stick on a bucket that keeps failing.
    db.commit()
    if len(recent) >= settings.login_max_attempts:
        elapsed = (datetime.datetime.utcnow() - recent[0].created_at).total_seconds()
        retry_after = int(settings.login_window_seconds - elapsed) + 1
        if len(recent) - pending < settings.login_max_attempts:
            retry_after = 1  # nobody has failed that often yet: many come at the same moment
        logger.warning(
            "Login rate limit hit for %r from %s (%d failures in %ds)",
            username, ip, len(recent), settings.login_window_seconds,
        )
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Too many failed login attempts. Try again later.",
            headers={"Retry-After": str(max(retry_after, 1))},
        )


# ponytail: one lock in one process, as the service runs; several would need it in the database.
_attempts = threading.Lock()
_pending: Counter[tuple[str, str]] = Counter()  # whose password is being looked at


def _begin_attempt(db: Session, ip: str, username: str) -> None:
    """Count the attempt before the password is looked at, and take it back when it was right.
    Counted afterwards, attempts sent at the same time all found room below the limit."""
    with _attempts:
        _check_rate_limit(db, ip, username, _pending[ip, username])
        db.add(DBLoginAttempt(ip=ip, username=username))
        db.commit()
        _pending[ip, username] += 1


def _end_attempt(ip: str, username: str) -> None:
    with _attempts:
        _pending[ip, username] -= 1
        if not _pending[ip, username]:
            del _pending[ip, username]


def _clear_failures(db: Session, ip: str, username: str) -> None:
    """A success clears the budget, so someone who mistypes twice and then gets it right is not
    left one attempt from a lockout for the rest of the window."""
    db.query(DBLoginAttempt).filter(
        DBLoginAttempt.ip == ip, DBLoginAttempt.username == username
    ).delete(synchronize_session=False)
    db.commit()


@functools.cache
def _nobody() -> str:
    return get_password_hash(secrets.token_hex())


@router.post("/login", response_model=Token)
def login(req: LoginRequest, request: Request, db: Session = Depends(get_db)):
    """Authenticate username & password, returning JWT token with role info.

    Deliberately sync, not async: verify_password runs bcrypt, which is CPU-bound by design
    and takes on the order of 100ms. In an async handler that blocks the event loop for the
    whole duration, stalling every other request in flight. Declared sync, FastAPI runs it in
    the worker threadpool instead, where blocking is what threads are for.

    Rate limited on failures only. That bcrypt cost is also the reason the limit matters twice
    over: unlimited guessing is both a credential risk and a cheap way to saturate the
    threadpool, since every attempt occupies a worker for ~100ms whether or not it succeeds.
    """
    ip = _client_ip(request)
    _begin_attempt(db, ip, req.username)

    try:
        user = db.query(DBUser).filter(DBUser.username == req.username).first()
        # A name that is not there takes as long as a wrong password, or the time tells them apart.
        right = verify_password(req.password, user.hashed_password if user else _nobody())
    finally:
        _end_attempt(ip, req.username)
    if user is None or not right:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Incorrect username or password",
        )

    _clear_failures(db, ip, req.username)

    # Issue JWT token containing username, ID, and role in claims
    token_data = {
        "sub": user.username,
        "user_id": user.id,
        "role": user.role,
        "pw": password_mark(user),
        # Two sign-ins of one second would get the same token, and end together.
        "jti": secrets.token_hex(16),
    }
    access_token = create_access_token(data=token_data)

    return Token(
        access_token=access_token,
        token_type="bearer",
        role=user.role,
        username=user.username,
    )


@router.post("/logout", status_code=status.HTTP_204_NO_CONTENT)
def logout(
    credentials: HTTPAuthorizationCredentials = Security(security),
    _: DBUser = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> None:
    """End the session whose token this is. It answers 401 from then on."""
    end_session(credentials.credentials, db)
