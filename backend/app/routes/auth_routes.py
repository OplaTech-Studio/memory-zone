"""Authentication endpoints — /auth/login and /auth/logout for the single admin account."""

import datetime
import functools
import hashlib
import logging
import secrets
import threading
from collections import Counter
from typing import NoReturn

from fastapi import APIRouter, Depends, HTTPException, Request, Security, status
from fastapi.security import HTTPAuthorizationCredentials
from sqlalchemy import func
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
from app.models.database import DBLoginAttempt, DBSchemaMark, DBUser, utcnow
from app.models.schemas import LoginRequest, Token
from app.routes.code import BodyLimitRoute

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/auth", tags=["Authentication"], route_class=BodyLimitRoute)

# Failed-login budget per (client ip, username), stored in the database so it survives a
# restart. Only failures are stored; a success clears the caller's rows.


# How many addresses together may use up their failures for one name. After that a guess from an
# address nobody has signed in from is looked at only once in window / (attempts * ADDRESSES).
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


def _known_mark(ip: str, username: str) -> str:
    """The row that says somebody has signed in with this name from this address."""
    return f"signed-in:{hashlib.sha256(f'{username} {ip}'.encode()).hexdigest()}"


def _refuse(ip: str, username: str, failures: int, wait: float) -> NoReturn:
    logger.warning(
        "Login rate limit hit for %r from %s (%d failures in %ds)",
        username, ip, failures, settings.login_window_seconds,
    )
    raise HTTPException(
        status_code=status.HTTP_429_TOO_MANY_REQUESTS,
        detail="Too many failed login attempts. Try again later.",
        headers={"Retry-After": str(max(int(wait) + 1, 1))},
    )


def _may_try(db: Session, ip: str, username: str, pending: int = 0) -> bool:
    """Raise 429 when this (ip, username) pair has failed too often in the window. False while
    only attempts whose password is still being looked at stand in the way."""
    most, window = settings.login_max_attempts, settings.login_window_seconds
    if most <= 0:  # 0 disables the limiter
        return True
    # Naive UTC, matching the column.
    now = utcnow()
    cutoff = now - datetime.timedelta(seconds=window)
    # Prune every bucket, not just this one — otherwise a spray across usernames grows the
    # table without bound and nothing ever cleans it up. Cheap: the table only ever holds
    # recent failures. Committed at once, as the refusals below would roll it back. One from later
    # than now was made before the clock was set back, and would count until it is that late again.
    db.query(DBLoginAttempt).filter(
        (DBLoginAttempt.created_at < cutoff) | (DBLoginAttempt.created_at > now)
    ).delete(synchronize_session=False)
    db.commit()
    of_name = db.query(func.count(), func.min(DBLoginAttempt.created_at),
                       func.max(DBLoginAttempt.created_at)).filter(DBLoginAttempt.username == username)
    failures, first, _ = of_name.filter(DBLoginAttempt.ip == ip).one()
    # Who comes from ever new addresses, or writes them itself behind a gateway, is slowed down
    # all the same. Refused outright, he kept everybody out, the right password included.
    everywhere, _, last = of_name.one()
    db.commit()  # gives the connection back, see get_current_user
    if failures >= most:
        if failures - pending < most:
            return False
        _refuse(ip, username, failures, window - (now - first).total_seconds())
    if everywhere >= most * ADDRESSES:
        wait = window / (most * ADDRESSES) - (now - last).total_seconds()
        if wait > 0 and db.get(DBSchemaMark, _known_mark(ip, username)) is None:
            _refuse(ip, username, everywhere, wait)
    return True


# ponytail: one lock in one process, as the service runs; several would need it in the database.
_attempts = threading.Condition()
_pending: Counter[tuple[str, str]] = Counter()  # whose password is being looked at


def _begin_attempt(db: Session, ip: str, username: str) -> None:
    """Count the attempt before the password is looked at, and take it back when it was right.
    Counted afterwards, attempts sent at the same time all found room below the limit. One that
    finds none waits for the answers of those before it, which may all be right."""
    with _attempts:
        if not _attempts.wait_for(
            lambda: _may_try(db, ip, username, _pending[ip, username]), timeout=30
        ):
            _refuse(ip, username, _pending[ip, username], 0)
        if settings.login_max_attempts > 0:
            db.add(DBLoginAttempt(ip=ip, username=username))
            db.commit()
        _pending[ip, username] += 1


def _end_attempt(ip: str, username: str) -> None:
    with _attempts:
        _pending[ip, username] -= 1
        if not _pending[ip, username]:
            del _pending[ip, username]
        _attempts.notify_all()


def _signed_in(db: Session, ip: str, username: str) -> None:
    """A success clears the budget, so someone who mistypes twice and then gets it right is not
    left one attempt from a lockout for the rest of the window. And it makes the address known."""
    with _attempts:  # or two at once both write the row of the address
        db.query(DBLoginAttempt).filter(
            DBLoginAttempt.ip == ip, DBLoginAttempt.username == username
        ).delete(synchronize_session=False)
        db.merge(DBSchemaMark(name=_known_mark(ip, username)))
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
        db.commit()  # gives the connection back: those that begin hold the lock and wait for one
        # A name that is not there takes as long as a wrong password, or the time tells them apart.
        right = verify_password(req.password, user.hashed_password if user else _nobody())
        # An empty ADMIN_PASSWORD is a line that nobody has filled in, and not an open door.
        right = right and user is not None and bool(req.password.strip())
        if right:
            _signed_in(db, ip, req.username)  # before those that wait look again
    finally:
        _end_attempt(ip, req.username)
    if not right:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Incorrect username or password",
        )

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
