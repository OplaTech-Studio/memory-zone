"""The ingestion queue: a table in the app database, drained by in-process worker threads.

Replaces the Kafka topics of the multi-tenant build. One process, one user — a broker would be
a second service to run for no gain. A row is the durable copy of a job and is deleted only
after the job reached a conclusion (see app/worker.py), so a restart mid-job reruns it rather
than losing it; the ``attempts`` count in ``ingestion_jobs`` bounds that loop.

Within a project, rows are consumed in insertion order and never two at a time, which keeps a
project's jobs ordered: a knowledge-base document's removal lands before the chunks replacing
it. A job that failed keeps its row and its place, but is left alone until ``not_before``; the
jobs behind it go ahead meanwhile, except the chunks of a document whose removal waits: they would
be removed with the version before. Different projects run concurrently (see INGEST_CONCURRENCY
in app/worker.py), so one project's long document does not hold up another project's memory.
"""

import asyncio
import datetime
import json
import logging
import threading

from sqlalchemy import func, select
from sqlalchemy.orm import aliased

from app.models.database import DBQueueItem, SessionLocal, utcnow

logger = logging.getLogger(__name__)

INGEST = "ingest"
COMMUNITIES = "communities"
KB_DELETE = "kb_delete"

# Set on every insert so an idle worker wakes immediately instead of on its next poll.
wake = {INGEST: threading.Event(), COMMUNITIES: threading.Event()}


def topic_for(kind: str) -> str:
    """Communities get their own worker: a rebuild can run for half an hour, and ingest jobs
    must not wait behind it. ``kb_delete`` rides with ingest so it stays ordered against the
    chunks of the same document."""
    return COMMUNITIES if kind == COMMUNITIES else INGEST


def encode(payload: dict) -> str:
    """JSON, with every datetime converted — ``postpone`` re-encodes a payload ``decode``
    already turned back into datetimes."""
    return json.dumps(
        {k: v.isoformat() if isinstance(v, datetime.datetime) else v for k, v in payload.items()}
    )


def decode(raw: str) -> dict:
    body = json.loads(raw)
    for key in ("reference_time", "produced_at", "waiting_since", "refused_at"):
        if body.get(key):
            body[key] = datetime.datetime.fromisoformat(body[key])
    return body


# SQLite gives the number of a deleted last row to the next one. A job that runs while its project
# is flushed has lost its row, and at its end would take the one of a message sent since.
_last_id = 0
_ids = threading.Lock()


def enqueue(payload: dict) -> None:
    """Append one job. Sync — callers on an event loop go through ``publish``."""
    global _last_id
    topic = topic_for(payload["kind"])
    db = SessionLocal()
    try:
        with _ids:
            _last_id = max(_last_id, db.query(func.max(DBQueueItem.id)).scalar() or 0) + 1
            item_id = _last_id
        db.add(
            DBQueueItem(
                id=item_id,
                topic=topic,
                payload=encode(payload),
                project_id=payload.get("project_id"),
                job_id=payload.get("job_id"),
                kind=payload["kind"],
                saga=payload.get("saga"),
            )
        )
        db.commit()
    finally:
        db.close()
    wake[topic].set()


async def publish(payload: dict) -> None:
    """Queue one job. Returns once the row is committed, so a 200 means the job is durable."""
    payload = dict(payload)
    payload.setdefault("attempts", 0)
    payload.setdefault("produced_at", datetime.datetime.now(datetime.timezone.utc).isoformat())
    # The jobs of older versions have it not, and only their times tell what came after them.
    payload.setdefault("by_row", True)
    await asyncio.to_thread(enqueue, payload)


def next_item(
    topic: str,
    busy_projects: frozenset[str] = frozenset(),
    running_ids: frozenset[int] = frozenset(),
    llm: bool = True,
    probe: bool = False,
) -> tuple[int, dict] | None:
    """The oldest job on ``topic`` that is due, whose project is not in ``busy_projects`` and
    that is not already running, or None. Skipping a busy project's rows, rather than taking a
    later row of it, is what keeps each project's jobs in order. A job of a document waits for a
    removal of it that was queued before, also for one that waits for its next attempt. An
    undecodable row is dropped and logged — it can never become readable, and leaving it would
    block the topic forever. The payload carries the number of its row as ``queue_id``.

    ``llm=False`` takes only jobs that make no LLM call. ``probe=True`` prefers the job that
    was not tried for the longest time, so that a job the provider refuses for its own sake is
    not the only one ever tried."""
    global _last_id
    removal = aliased(DBQueueItem)
    removal_first = select(removal.id).where(
        removal.kind == KB_DELETE, removal.saga == DBQueueItem.saga,
        removal.project_id == DBQueueItem.project_id, removal.id < DBQueueItem.id,
    ).exists()
    db = SessionLocal()
    try:
        while True:
            query = db.query(DBQueueItem).filter(
                DBQueueItem.topic == topic,
                (DBQueueItem.not_before.is_(None)) | (DBQueueItem.not_before <= utcnow()),
                ~removal_first,
            )
            if not llm:
                query = query.filter(DBQueueItem.kind == KB_DELETE)
            if busy_projects:
                query = query.filter(
                    (DBQueueItem.project_id.is_(None))
                    | (DBQueueItem.project_id.notin_(busy_projects))
                )
            if running_ids:
                query = query.filter(DBQueueItem.id.notin_(running_ids))
            if probe:
                query = query.order_by(
                    DBQueueItem.not_before.is_not(None), DBQueueItem.not_before
                )
            row = query.order_by(DBQueueItem.id).first()
            if row is None:
                return None
            with _ids:  # also a job that waited for this process to start
                _last_id = max(_last_id, row.id)
            try:
                return row.id, {**decode(row.payload), "queue_id": row.id}
            except Exception:
                logger.exception("Dropping undecodable queue row %s", row.id)
                db.delete(row)
                db.commit()
    finally:
        db.close()


def has_row(item_id: int) -> bool:
    db = SessionLocal()
    try:
        return db.get(DBQueueItem, item_id) is not None
    finally:
        db.close()


def is_queued(job_id: str) -> bool:
    db = SessionLocal()
    try:
        return (
            db.query(DBQueueItem.id).filter(DBQueueItem.job_id == job_id).first() is not None
        )
    finally:
        db.close()


def postpone(item_id: int, payload: dict) -> None:
    """Keep the job queued, untouched until ``payload["not_before"]`` (naive UTC). In place, so
    the job keeps its position and a crash can neither lose nor double it."""
    db = SessionLocal()
    try:
        db.query(DBQueueItem).filter(DBQueueItem.id == item_id).update(
            {"payload": encode(payload), "not_before": payload["not_before"]}
        )
        db.commit()
    finally:
        db.close()


def release_waiting() -> None:
    """Let the jobs that wait for a later time go ahead: whoever restarts the server has often
    just repaired what they were refused for."""
    db = SessionLocal()
    try:
        db.query(DBQueueItem).filter(DBQueueItem.not_before.is_not(None)).update({"not_before": None})
        db.commit()
    except Exception:
        db.rollback()
        logger.exception("Waiting jobs keep their pauses")
    finally:
        db.close()


def delete_item(item_id: int) -> None:
    db = SessionLocal()
    try:
        db.query(DBQueueItem).filter(DBQueueItem.id == item_id).delete()
        db.commit()
    finally:
        db.close()
