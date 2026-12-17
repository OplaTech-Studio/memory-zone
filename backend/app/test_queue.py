"""Self-check for the SQLite job queue and the worker's job handling.
Run with: python -m app.test_queue

Pins: FIFO per topic, a failing job is retried at the back of the queue up to MAX_ATTEMPTS,
a job already finished is not run twice, and a job queued before a flush is dropped.
No graphiti, no Neo4j, no LLM.
"""

import asyncio
import datetime
import os
import tempfile

os.environ.setdefault("NEO4J_PASSWORD", "x")
os.environ.setdefault("ADMIN_PASSWORD", "x")
os.environ.setdefault("JWT_SECRET_KEY", "t" * 32)
os.environ["DATABASE_URL"] = f"sqlite:///{os.path.join(tempfile.mkdtemp(), 'queue.db')}"

from app import worker  # noqa: E402
from app.models.database import (  # noqa: E402
    Base, DBIngestionJob, DBProject, DBQueueItem, SessionLocal, engine,
)
from app.services.queue import COMMUNITIES, INGEST, delete_item, next_item, publish  # noqa: E402


def _fresh():
    Base.metadata.drop_all(bind=engine)
    Base.metadata.create_all(bind=engine)
    db = SessionLocal()
    db.add(DBProject(id="p", name="P"))
    db.commit()
    db.close()


def _job(job_id, kind=INGEST):
    return {"job_id": job_id, "kind": kind, "project_id": "p", "agent_id": None,
            "message": "m", "saga": None, "username": "admin", "role": None}


def _status(job_id):
    db = SessionLocal()
    try:
        job = db.query(DBIngestionJob).filter(DBIngestionJob.id == job_id).first()
        return job and (job.status, job.attempts)
    finally:
        db.close()


def _drain(topic):
    """Run the worker loop body until the topic is empty. Returns job ids in run order."""
    ran = []
    while (item := next_item(topic)) is not None:
        item_id, payload = item
        ran.append(payload["job_id"])
        asyncio.run(worker.handle_message(None, payload))
        delete_item(item_id)
    return ran


def main():
    calls: list[str] = []

    async def fake_run(_graphiti, payload):
        calls.append(payload["job_id"])
        if payload["job_id"].startswith("bad"):
            raise RuntimeError("boom")

    worker._run_job = fake_run

    # FIFO, and topics are separate.
    _fresh()
    for jid in ("a", "b"):
        asyncio.run(publish(_job(jid)))
    asyncio.run(publish(_job("c", COMMUNITIES)))
    assert _drain(INGEST) == ["a", "b"]
    assert _status("a") == ("done", 1) and _status("c") is None
    print("ok: FIFO per topic")

    # A failing job is retried behind the others, then marked failed.
    _fresh()
    asyncio.run(publish(_job("bad")))
    asyncio.run(publish(_job("ok")))
    assert _drain(INGEST) == ["bad", "ok", "bad", "bad"], calls
    assert _status("bad") == ("failed", worker.MAX_ATTEMPTS)
    assert SessionLocal().query(DBQueueItem).count() == 0
    print("ok: retried at the back of the queue, then failed")

    # A finished job whose row survived (crash before delete) is not run again.
    _fresh()
    calls.clear()
    asyncio.run(publish(_job("dup")))
    item_id, payload = next_item(INGEST)
    asyncio.run(worker.handle_message(None, payload))
    asyncio.run(worker.handle_message(None, payload))  # "restart" before delete_item
    assert calls == ["dup"], calls
    print("ok: a finished job is not run twice")

    # A job queued before a flush is dropped.
    _fresh()
    calls.clear()
    asyncio.run(publish(_job("old")))
    db = SessionLocal()
    db.query(DBProject).update({"memory_flushed_at": datetime.datetime.utcnow() + datetime.timedelta(seconds=1)})
    db.commit()
    db.close()
    _drain(INGEST)
    assert calls == [] and _status("old")[0] == "failed"
    print("ok: a job queued before a flush is dropped")

    print("\ntest_queue OK")


if __name__ == "__main__":
    main()
