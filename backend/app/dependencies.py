"""Shared FastAPI dependencies used across routes."""

from collections.abc import Generator
from typing import Any

from fastapi import HTTPException, Request
from graphiti_core import Graphiti
from sqlalchemy.orm import Session

from app.models.database import SessionLocal


def get_graphiti(request: Request) -> Graphiti:
    """Retrieve the Graphiti singleton stored in app.state during lifespan."""
    graphiti: Graphiti | None = getattr(request.app.state, "graphiti", None)
    if graphiti is None:
        raise HTTPException(
            status_code=503,
            detail="Graphiti engine is not initialized yet.",
        )
    return graphiti


def get_db() -> Generator[Session, Any, None]:
    """Yield a SQLAlchemy session and ensure it is closed after the request."""
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()
