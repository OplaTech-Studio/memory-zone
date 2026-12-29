"""Shared FastAPI dependencies used across routes."""

import json
import re
from collections.abc import Generator
from typing import Any

from fastapi import HTTPException, Request
from fastapi.responses import JSONResponse
from graphiti_core import Graphiti
from sqlalchemy.orm import Session

from app.models.database import DBProject, SessionLocal


# Half of a character: what is left when a program cuts a text in the middle of an emoji, or reads
# a file name that is not in UTF-8. JSON can say it, but UTF-8, SQLite and the models cannot.
_HALF = re.compile("[\ud800-\udfff]")
# Where a body may have one: escaped, as bytes, or in UTF-16, which has zero bytes.
_HALF_IN_BODY = re.compile(rb"\\u[dD][89a-fA-F]|\xed[\xa0-\xbf]|\x00")
# The code index names each path that it refuses as it came, and never makes another one of it.
_AS_IT_CAME = {"rel_path", "deleted_paths"}


def whole_letters(text: str) -> str:
    return _HALF.sub("\ufffd", text)


def _mended(said: Any) -> Any:
    if isinstance(said, str):
        return whole_letters(said)
    if isinstance(said, list):
        return [_mended(v) for v in said]
    if isinstance(said, dict):
        return {whole_letters(k): v if k in _AS_IT_CAME else _mended(v) for k, v in said.items()}
    return said


class WholeTextRequest(Request):
    """A request whose JSON has no half of a character in it: it cost the whole request."""

    async def json(self) -> Any:
        raw = await self.body()
        said = await super().json()
        return _mended(said) if _HALF_IN_BODY.search(raw) else said


class AnyTextResponse(JSONResponse):
    """JSON that can name a path with half of a character in it, which has to be escaped."""

    def render(self, content: Any) -> bytes:
        try:
            return super().render(content)
        except UnicodeEncodeError:
            return json.dumps(content, allow_nan=False, separators=(",", ":")).encode()


def get_graphiti(request: Request) -> Graphiti:
    """Retrieve the Graphiti singleton stored in app.state during lifespan."""
    graphiti: Graphiti | None = getattr(request.app.state, "graphiti", None)
    if graphiti is None:
        raise HTTPException(
            status_code=503,
            detail="Graphiti engine is not initialized yet.",
        )
    return graphiti


def require_project(project_id: str) -> None:
    """404 unless the project exists. Sync; async callers go through ``asyncio.to_thread``."""
    db = SessionLocal()
    try:
        if db.get(DBProject, project_id) is None:
            raise HTTPException(
                status_code=404, detail=f"Project with ID '{project_id}' not found"
            )
    finally:
        db.close()


def get_db() -> Generator[Session, Any, None]:
    """Yield a SQLAlchemy session and ensure it is closed after the request."""
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()
