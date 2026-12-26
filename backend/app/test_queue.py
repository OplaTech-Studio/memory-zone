"""Self-check for the SQLite job queue and the worker's job handling.
Run with: python -m app.test_queue

Pins: FIFO per topic, a failing job is tried again after a pause while the jobs behind it go
ahead, up to MAX_ATTEMPTS, a job already finished is not run twice, and a job queued before a
flush, or for a document replaced since, is dropped. A provider that answers "quota used up"
costs a job no attempt: it waits with growing pauses for up to 14 days, and the worker sends one
probe instead of one request per waiting job.
No Neo4j, no LLM; graphiti's add_episode is faked, the ingestion around it is real.
"""

import asyncio
import datetime
import json
import os
import tempfile
import time
from types import SimpleNamespace

os.environ.setdefault("NEO4J_PASSWORD", "x")
os.environ.setdefault("ADMIN_PASSWORD", "x")
os.environ.setdefault("JWT_SECRET_KEY", "t" * 32)
os.environ["DATABASE_URL"] = f"sqlite:///{os.path.join(tempfile.mkdtemp(), 'queue.db')}"

from graphiti_core.llm_client.errors import RateLimitError  # noqa: E402

from app import worker  # noqa: E402
from app.config import settings  # noqa: E402
from app.models.database import (  # noqa: E402
    Base, DBIngestionJob, DBKbDocument, DBProject, DBQueueItem, SessionLocal, engine, utcnow,
)
from app.services import queue  # noqa: E402
from app.services.queue import (  # noqa: E402
    COMMUNITIES, INGEST, KB_DELETE, delete_item, next_item, postpone, publish,
)

REAL_RUN_JOB = worker._run_job
QUOTA_TEXT = "Weekly quota used up, resets on Monday"


def _fresh():
    Base.metadata.drop_all(bind=engine)
    Base.metadata.create_all(bind=engine)
    db = SessionLocal()
    db.add(DBProject(id="p", name="P"))
    db.commit()
    db.close()


def _job(job_id, kind=INGEST, **kw):
    return {"job_id": job_id, "kind": kind, "project_id": "p", "agent_id": None,
            "message": "m", "saga": None, "username": "admin", "role": None, **kw}


def _set_clock(now=None):
    """Freeze the worker's and the queue's clock, or let it run again."""
    worker.utcnow = queue.utcnow = (lambda: now) if now else utcnow


def _status(job_id):
    db = SessionLocal()
    try:
        job = db.query(DBIngestionJob).filter(DBIngestionJob.id == job_id).first()
        return job and (job.status, job.attempts)
    finally:
        db.close()


def _edges(job_id):
    db = SessionLocal()
    try:
        return json.loads(db.get(DBIngestionJob, job_id).edges)
    finally:
        db.close()


def _error(job_id):
    db = SessionLocal()
    try:
        return db.get(DBIngestionJob, job_id).error
    finally:
        db.close()


def _drain(topic, graphiti=None):
    """Run the worker loop body until no job is due. Returns job ids in run order."""
    ran = []
    while (item := next_item(topic)) is not None:
        item_id, payload = item
        ran.append(payload["job_id"])
        outcome = asyncio.run(worker.handle_message(graphiti, payload))
        if outcome in ("retrying", worker.WAITING_FOR_QUOTA):
            postpone(item_id, payload)
        else:
            delete_item(item_id)
    return ran


class _ProviderRefusal(Exception):
    """What the OpenAI SDK raises for an HTTP error status."""

    def __init__(self, text, status_code=429):
        super().__init__(f"Error code: {status_code} - {text}")
        self.status_code = status_code


class _Graphiti:
    """add_episode that raises the errors it is given, one per call, and then works."""

    def __init__(self, *errors):
        self.errors = list(errors)
        self.bodies: list[str] = []
        self.times: list[datetime.datetime] = []

    async def add_episode(self, **kw):
        self.bodies.append(kw["episode_body"])
        self.times.append(kw["reference_time"])
        error = self.errors.pop(0) if self.errors else None
        if isinstance(error, _ProviderRefusal):
            # The way graphiti's client wraps it: a fixed text, the original as the cause.
            raise RateLimitError from error
        if error:
            raise error
        return SimpleNamespace(edges=[SimpleNamespace(uuid=f"edge-{len(self.bodies)}")])

    async def close(self):
        pass


def check_retry():
    """The real ingestion under the worker: a failed attempt leaves the job open."""
    worker._run_job = REAL_RUN_JOB
    start = datetime.datetime(2026, 1, 1)
    _fresh()
    _set_clock(start)
    sent = datetime.datetime(2025, 12, 31, tzinfo=datetime.timezone.utc)
    asyncio.run(publish(_job("hiccup", produced_at=sent.isoformat())))
    g = _Graphiti(ConnectionError("no route to host"))
    assert _drain(INGEST, g) == ["hiccup"]
    assert _status("hiccup") == ("retrying", 1) and "no route to host" in _error("hiccup")
    assert _drain(INGEST, g) == [], "tried again without a pause"
    _set_clock(start + datetime.timedelta(seconds=worker.RETRY_PAUSES[0]))
    assert _drain(INGEST, g) == ["hiccup"]
    assert _status("hiccup") == ("done", 2) and _error("hiccup") is None
    assert g.times == [sent, sent], "a message that waited was dated by its last attempt"
    print("ok: a transient fault is tried again after a pause and leaves no error behind")


def check_quota():
    worker._run_job = REAL_RUN_JOB
    start = datetime.datetime(2026, 1, 1)
    _fresh()
    _set_clock(start)
    asyncio.run(publish(_job("q", produced_at=start.isoformat())))
    g = _Graphiti(*[_ProviderRefusal(QUOTA_TEXT)] * 100_000)
    now, pauses = start, []
    while True:
        assert _drain(INGEST, g) == ["q"]
        if _status("q")[0] == "failed":
            break
        assert _status("q") == (worker.WAITING_FOR_QUOTA, 0), _status("q")
        assert QUOTA_TEXT in _error("q"), "the provider's own message is lost"
        db = SessionLocal()
        due = db.query(DBQueueItem.not_before).scalar()
        db.close()
        pauses.append((due - now).total_seconds() / 60)
        now = due
        _set_clock(now)
    assert pauses[:8] == [1, 2, 4, 8, 16, 32, 60, 60] and max(pauses) == 60, pauses[:8]
    assert datetime.timedelta(days=14) <= now - start < datetime.timedelta(days=14, hours=2)
    assert QUOTA_TEXT in _error("q")
    print("ok: a used-up quota costs no attempt; pauses grow to an hour, for 14 days")

    # The embedder's refusal is not wrapped by graphiti, and an empty balance is a 402.
    for refusal in (_ProviderRefusal("slow down"), _ProviderRefusal("Insufficient Balance", 402)):
        assert worker._quota_error(refusal) is refusal
    assert worker._quota_error(_ProviderRefusal("bad request", 400)) is None
    assert worker._quota_error(ValueError("429")) is None
    print("ok: 429 and 402 count as quota, other errors do not")


def check_split_message_resumes():
    worker._run_job = REAL_RUN_JOB
    start = datetime.datetime(2026, 1, 1)
    _fresh()
    _set_clock(start)
    body = "\n\n".join(f"Paragraph {i}. " + "x" * 3500 for i in range(4))
    asyncio.run(publish(_job("long", message=body)))
    g = _Graphiti(None, None, _ProviderRefusal(QUOTA_TEXT))
    _drain(INGEST, g)
    assert _status("long")[0] == worker.WAITING_FOR_QUOTA and len(g.bodies) == 3
    _set_clock(start + datetime.timedelta(minutes=1))
    _drain(INGEST, g)
    assert _status("long")[0] == "done"
    assert _edges("long") == ["edge-1", "edge-2", "edge-4", "edge-5"], _edges("long")
    assert g.bodies[2] == g.bodies[3] and len(set(g.bodies)) == len(g.bodies) - 1, (
        "a part that was in the graph already was ingested again"
    )
    print("ok: a split message goes on with the part that failed")


def check_replaced_document():
    worker._run_job = REAL_RUN_JOB
    _fresh()
    _set_clock()
    old, new = utcnow() - datetime.timedelta(hours=1), utcnow()
    db = SessionLocal()
    db.add(DBKbDocument(project_id="p", doc_id="spec", title="t", text="x", uploaded_by="u",
                        updated_at=new - datetime.timedelta(minutes=1)))
    db.commit()
    db.close()
    for jid, doc, at in (("v1", "spec", old), ("v2", "spec", new), ("gone", "deleted", new)):
        asyncio.run(publish(_job(jid, saga=f"doc__{doc}", produced_at=at.isoformat())))
    g = _Graphiti()
    _drain(INGEST, g)
    assert [_status(j)[0] for j in ("v1", "v2", "gone")] == ["failed", "done", "failed"]
    assert len(g.bodies) == 1
    print("ok: a waiting chunk of a replaced or deleted document is dropped")


def check_one_probe():
    """The worker loop itself: 20 jobs of 4 projects, the quota used up, then back."""
    _fresh()
    _set_clock()
    db = SessionLocal()
    db.add_all(DBProject(id=f"p{n}", name="P") for n in range(4))
    db.commit()
    db.close()
    refused, ran, quota = [], [], {"left": False}

    async def fake_run(_graphiti, payload):
        if payload["kind"] == KB_DELETE:
            ran.append(payload["job_id"])
        elif not quota["left"]:
            refused.append(payload["job_id"])
            raise _ProviderRefusal(QUOTA_TEXT)
        else:
            ran.append(payload["job_id"])

    async def fake_init(**_kw):
        return _Graphiti()

    worker._run_job, worker.init_graphiti = fake_run, fake_init
    settings.ingest_concurrency = 2
    saved = worker.QUOTA_PAUSE_SECONDS
    worker.QUOTA_PAUSE_SECONDS = 2.5

    async def until(check, seconds=15):
        deadline = time.monotonic() + seconds
        while not check():
            assert time.monotonic() < deadline, (refused, ran)
            await asyncio.sleep(0.05)

    async def run():
        for n in range(20):
            await publish(_job(f"j{n}", project_id=f"p{n % 4}"))
        await publish(_job("sweep", KB_DELETE, project_id="p0", saga="doc__x"))
        worker._shutdown.clear()
        loop = asyncio.create_task(worker._run(INGEST))
        await until(lambda: "sweep" in ran)
        # The two that were started together, before anyone knew.
        assert len(refused) <= 2, refused
        await until(lambda: len(refused) > 2)
        await asyncio.sleep(0.5)
        assert len(refused) == 3, f"more than one probe: {refused}"
        assert len(set(refused)) == 3, f"the probe was a job tried before: {refused}"
        quota["left"] = True
        await until(lambda: len(ran) == 21, 30)
        worker._shutdown.set()
        worker.wake[INGEST].set()
        await loop

    try:
        asyncio.run(run())
    finally:
        worker.QUOTA_PAUSE_SECONDS = saved
    assert SessionLocal().query(DBQueueItem).count() == 0
    print("ok: one probe while the quota is used up, removals go ahead, then everything runs")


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

    # A failing job is tried again after each pause, does not hold up the others, then fails.
    _fresh()
    now = datetime.datetime(2026, 1, 1)
    _set_clock(now)
    asyncio.run(publish(_job("bad")))
    asyncio.run(publish(_job("ok")))
    assert _drain(INGEST) == ["bad", "ok"], calls
    for pause in worker.RETRY_PAUSES:
        _set_clock(now := now + datetime.timedelta(seconds=pause - 1))
        assert _drain(INGEST) == [], "tried again before its pause was over"
        _set_clock(now := now + datetime.timedelta(seconds=1))
        assert _drain(INGEST) == ["bad"]
    assert _status("bad") == ("failed", worker.MAX_ATTEMPTS)
    assert SessionLocal().query(DBQueueItem).count() == 0
    _set_clock()
    print("ok: tried again after a pause while others go ahead, then failed")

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

    check_retry()
    check_quota()
    check_split_message_resumes()
    check_replaced_document()
    check_one_probe()

    print("\ntest_queue OK")


if __name__ == "__main__":
    main()
