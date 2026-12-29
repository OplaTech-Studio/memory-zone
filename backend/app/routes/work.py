"""Work that the machines of one user share (kode): conversations with their task lists, plans,
and summaries. Opaque to the server, which needs no LLM and no embedder for any of it."""

import json
from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Path, Query
from pydantic import BaseModel, Field

from app.auth import verify_caller
from app.dependencies import require_project
from app.models.database import (
    DBProject, DBUser, DBWorkItem, SessionLocal, end_before, instance_id,
)
from app.routes.code import BodyLimitRoute
from app.services.work import replace_item

# A note is one line of what a user wants in all of their projects, under a project of its own.
Kind = Literal["session", "plan", "summary", "note"]
ItemID = Path(..., min_length=1, max_length=128, pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
MAX_META_BYTES = 16 * 1024

router = APIRouter(prefix="/projects", tags=["Shared Work"], route_class=BodyLimitRoute)


class WorkItem(BaseModel):
    title: str = Field("", max_length=1024)
    meta: dict[str, Any] = Field(default_factory=dict)
    content: str = Field(..., min_length=1)


def _wire(row: DBWorkItem, with_content: bool) -> dict:
    return {
        "seq": row.seq, "kind": row.kind, "id": row.item_id, "title": row.title,
        "meta": json.loads(row.meta), "deleted": row.deleted, "size": len(row.content),
        "updated_at": row.updated_at.isoformat() + "Z",
        "content": row.content if with_content else None,
    }


def _find(db, project_id: str, kind: str, item_id: str) -> DBWorkItem | None:
    return db.query(DBWorkItem).filter_by(project_id=project_id, kind=kind, item_id=item_id).first()


@router.get("/{project_id}/work")
def list_work(
    project_id: str,
    after: int = Query(0, ge=0, le=2**63 - 1, description="the last seq already seen"),
    limit: int = Query(200, ge=1, le=500),
    inline: int = Query(0, ge=0, le=65536, description="send content up to this many characters"),
    _: DBUser = Depends(verify_caller),
):
    """What changed after ``after``, oldest change first. Continue with ``after=next_after`` while
    ``has_more``. As with ``/facts/feed``, start over when ``instance`` changes, or when
    ``next_after`` is below the ``after`` you sent (a database restored from a backup)."""
    require_project(project_id)
    db = SessionLocal()
    try:
        mine = db.query(DBWorkItem).filter(DBWorkItem.project_id == project_id)
        rows = mine.filter(DBWorkItem.seq > after).order_by(DBWorkItem.seq).limit(limit).all()
        restored = end_before(DBWorkItem, after)
        if restored is not None:
            next_after = restored
        elif rows:
            next_after = rows[-1].seq
        else:
            last = mine.order_by(DBWorkItem.seq.desc()).first()
            next_after = min(after, last.seq if last else 0)
        return {
            "instance": instance_id(),
            "next_after": next_after,
            "has_more": len(rows) == limit,
            "items": [_wire(r, len(r.content) <= inline) for r in rows],
        }
    finally:
        db.close()


@router.get("/{project_id}/work/{kind}/{item_id}")
def get_work(
    project_id: str, kind: Kind, item_id: str = ItemID, _: DBUser = Depends(verify_caller)
):
    db = SessionLocal()
    try:
        row = _find(db, project_id, kind, item_id)
        if row is None or row.deleted:
            raise HTTPException(status_code=404, detail="no such item")
        return _wire(row, True)
    finally:
        db.close()


@router.put("/{project_id}/work/{kind}/{item_id}")
def put_work(
    project_id: str, kind: Kind, item: WorkItem, item_id: str = ItemID,
    _: DBUser = Depends(verify_caller),
):
    """Store an item, or replace it. One machine owns an item, so the last write is right."""
    meta = json.dumps(item.meta, ensure_ascii=False)
    if len(meta.encode()) > MAX_META_BYTES:
        raise HTTPException(status_code=422, detail=f"meta over {MAX_META_BYTES} bytes")
    require_project(project_id)
    return _replace(project_id, kind, item_id, title=item.title, meta=meta, content=item.content)


@router.delete("/{project_id}/work/{kind}/{item_id}")
def delete_work(
    project_id: str, kind: Kind, item_id: str = ItemID, _: DBUser = Depends(verify_caller)
):
    """Delete an item; the other machines hear of it with their next list. One that is deleted
    already is no error. They hear also of one that is not here: it may be one of the oldest, that
    were let go, and they still have it."""
    db = SessionLocal()
    try:
        row = _find(db, project_id, kind, item_id)
        if row is not None and row.deleted or db.get(DBProject, project_id) is None:
            return {"seq": None}
    finally:
        db.close()
    return _replace(project_id, kind, item_id, deleted=True)


def _replace(project_id: str, kind: str, item_id: str, **values) -> dict:
    db = SessionLocal()
    try:
        seq = replace_item(db, project_id, kind, item_id, **values)
        db.commit()
        return {"seq": seq}
    finally:
        db.close()
