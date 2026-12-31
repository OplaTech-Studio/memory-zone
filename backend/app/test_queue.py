"""Self-check for the SQLite job queue and the worker's job handling.
Run with: python -m app.test_queue

Pins: FIFO per topic, a failing job is tried again after a pause while the jobs behind it go
ahead, up to MAX_ATTEMPTS, a job already finished is not run twice, and a job queued before a
flush, or for a document replaced since, is dropped. A provider that answers "quota used up"
costs a job no attempt: it waits with growing pauses for up to 14 days, and the worker sends one
probe instead of one request per waiting job. So does one that is away. A long message that runs
out of time goes on with its next part, and a database that refuses once does not end the worker.
A server that is killed at any moment neither loses a message nor stores it twice, and a job id
belongs to the project that sent it: one that another project has used hides no message.
What came first is told by the rows and never by the clock, which can be set back; only jobs that an
older version has queued go by their times. The workers share one time to stop in.
No Neo4j, no LLM; graphiti's add_episode is faked, the ingestion around it is real.
"""

import asyncio
import datetime
import json
import os
import sqlite3
import tempfile
import threading
import time
import unicodedata
import uuid
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

os.environ.setdefault("NEO4J_PASSWORD", "x")
os.environ.setdefault("ADMIN_PASSWORD", "x")
os.environ.setdefault("JWT_SECRET_KEY", "t" * 32)
os.environ["INGEST_LOOKAHEAD"] = "0"  # has a suite of its own, app.test_lookahead
os.environ["DATABASE_URL"] = f"sqlite:///{os.path.join(tempfile.mkdtemp(), 'queue.db')}"

import httpx  # noqa: E402
import openai  # noqa: E402
from graphiti_core.errors import NodeNotFoundError  # noqa: E402
from graphiti_core.llm_client.errors import RateLimitError  # noqa: E402

from sqlalchemy import event  # noqa: E402

from app import worker  # noqa: E402
from app.config import settings  # noqa: E402
from app.models.database import (  # noqa: E402
    Base, DBIngestionJob, DBKbDocument, DBKbDocumentChunk, DBProject, DBQueueItem, DBUser,
    SessionLocal, engine, init_db, utcnow,
)
from app.models.schemas import AddMessageRequest  # noqa: E402
from app.routes import memory as memory_routes  # noqa: E402
from app.routes.projects import flush_project_memory  # noqa: E402
from app.services import communities, fact_log, memory_service, queue  # noqa: E402
from app.services.queue import (  # noqa: E402
    COMMUNITIES, INGEST, KB_DELETE, delete_item, next_item, postpone, publish,
)

REAL_RUN_JOB = worker._run_job
QUOTA_TEXT = "Weekly quota used up, resets on Monday"


def _fresh():
    worker._worked_at = None
    Base.metadata.drop_all(bind=engine)
    Base.metadata.create_all(bind=engine)
    db = SessionLocal()
    db.add(DBProject(id="p", name="P", created_at=datetime.datetime(2025, 1, 1)))
    db.commit()
    db.close()


def _job(job_id, kind=INGEST, **kw):
    return {"job_id": job_id, "kind": kind, "project_id": "p", "agent_id": None,
            "message": "m", "saga": None, "username": "admin", "role": None, **kw}


def _older(payload):
    """Queue a job as the version before did, which had only the times to go by."""
    now = datetime.datetime.now(datetime.timezone.utc).isoformat()
    queue.enqueue({"attempts": 0, "produced_at": now, **payload})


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
        if outcome in ("retrying", *worker.WAITING):
            postpone(item_id, payload)
        else:
            delete_item(item_id)
    return ran


class _ProviderRefusal(Exception):
    """What the OpenAI SDK raises for an HTTP error status."""

    def __init__(self, text, status_code=429):
        super().__init__(f"Error code: {status_code} - {text}")
        self.status_code = status_code


async def _no_records(*_, **__):
    return SimpleNamespace(records=[])


class _Graphiti:
    """add_episode that raises the errors it is given, one per call, and then works."""

    driver = SimpleNamespace(execute_query=_no_records)

    def __init__(self, *errors):
        self.errors = list(errors)
        self.bodies: list[str] = []
        self.times: list[datetime.datetime] = []

    async def add_episode(self, **kw):
        self.bodies.append(kw["episode_body"])
        self.times.append(kw["reference_time"])
        error = self.errors.pop(0) if self.errors else None
        if isinstance(error, _ProviderRefusal) and error.status_code in (402, 429):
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
    g = _Graphiti(ValueError("no JSON in the answer"))
    assert _drain(INGEST, g) == ["hiccup"]
    assert _status("hiccup") == ("retrying", 1) and "no JSON" in _error("hiccup")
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


def check_away():
    """A model server that is off for hours costs no message."""
    worker._run_job = REAL_RUN_JOB
    start = datetime.datetime(2026, 1, 1)
    _fresh()
    _set_clock(start)
    asyncio.run(publish(_job("w", produced_at=start.isoformat())))
    request = httpx.Request("POST", "http://model")
    refused = openai.APIConnectionError(request=request)
    refused.__cause__ = httpx.ConnectError("Connection refused")
    g = _Graphiti(*[refused] * 6, _ProviderRefusal("invalid api key", 401))
    now = start
    for _ in range(7):
        assert _drain(INGEST, g) == ["w"]
        assert _status("w") == (worker.WAITING_FOR_MODEL, 0), _status("w")
        db = SessionLocal()
        now = db.query(DBQueueItem.not_before).scalar()
        db.close()
        _set_clock(now)
    assert now - start > datetime.timedelta(hours=1)
    assert _drain(INGEST, g) == ["w"] and _status("w") == ("done", 1)
    for away in (_ProviderRefusal("x", 503), _ProviderRefusal("x", 403), _ProviderRefusal("x", 500), ConnectionRefusedError("x")):
        assert worker._away_error(away) is away, away
    for own in (_ProviderRefusal("x", 400), openai.APITimeoutError(request), ValueError("503")):
        assert worker._away_error(own) is None, own
    print("ok: a model that is away costs no attempt, what is the message's own fault does")

    # One text that the provider refuses each time, while the others get through.
    _fresh()
    _set_clock(now := datetime.datetime(2026, 2, 1))

    class Picky(_Graphiti):
        async def add_episode(self, **kw):
            if "forbidden" in kw["episode_body"]:
                raise _ProviderRefusal("flagged", 403)
            return await super().add_episode(**kw)

    asyncio.run(publish(_job("flagged", message="forbidden", produced_at=now.isoformat())))
    g, tries = Picky(), 0
    while _status("flagged") is None or _status("flagged")[0] != "failed":
        tries += _drain(INGEST, g).count("flagged")
        assert tries < 9, "a refused message is tried for days"
        asyncio.run(publish(_job(f"good{tries}", produced_at=now.isoformat())))
        _set_clock(now := now + datetime.timedelta(minutes=1))
        assert _drain(INGEST, g)[-1] == f"good{tries}" and _status(f"good{tries}")[0] == "done"
        _set_clock(now := now + datetime.timedelta(hours=1))
    assert "flagged" in _error("flagged")
    print("ok: a message that alone is refused fails after a few attempts")

    # The embedder is away: what holds no fact never needs it, and says nothing about it.
    _fresh()

    class NoEmbedder(_Graphiti):
        async def add_episode(self, **kw):
            if "fact" in kw["episode_body"]:
                raise openai.APIConnectionError(request=request)
            return SimpleNamespace(edges=[])

    asyncio.run(publish(_job("needs", message="a fact", produced_at=now.isoformat())))
    for n in range(6):
        _drain(INGEST, NoEmbedder())
        asyncio.run(publish(_job(f"empty{n}", produced_at=now.isoformat())))
        _set_clock(now := now + datetime.timedelta(minutes=1))
        _drain(INGEST, NoEmbedder())
        _set_clock(now := now + datetime.timedelta(hours=1))
    assert _status("needs") == (worker.WAITING_FOR_MODEL, 0), _status("needs")
    queue.release_waiting()
    assert _drain(INGEST, _Graphiti()) == ["needs"] and _status("needs")[0] == "done"
    print("ok: messages without facts do not tell that the embedder is back")

    # A rebuild asks the model for each community, and nobody when it finds none.
    built = [0, 2]

    async def rebuild(*_):
        return built.pop(0)

    real, communities.rebuild_communities = communities.rebuild_communities, rebuild
    try:
        for n, counts in enumerate((False, True)):
            _fresh()
            asyncio.run(publish(_job(f"c{n}", COMMUNITIES)))
            _drain(COMMUNITIES)
            assert _status(f"c{n}")[0] == "done" and bool(worker._worked_at) is counts, n
    finally:
        communities.rebuild_communities = real
    print("ok: a rebuild that found communities tells that the model is back")


def check_deadline():
    """A long message goes on with the part that ran out of time, one that gets nowhere fails."""
    worker._run_job = REAL_RUN_JOB
    _fresh()
    _set_clock()
    body = "\n\n".join(f"Paragraph {i}. " + "x" * 3500 for i in range(4))
    asyncio.run(publish(_job("slow", message=body)))
    asyncio.run(publish(_job("stuck")))

    class Slow(_Graphiti):
        async def add_episode(self, **kw):
            if "x" not in kw["episode_body"]:
                await asyncio.sleep(60)
            await asyncio.sleep(0.25)
            return await super().add_episode(**kw)

    saved, settings.job_timeout_seconds = settings.job_timeout_seconds, 0.6
    try:
        g = Slow()
        ran = _drain(INGEST, g)
    finally:
        settings.job_timeout_seconds = saved
    assert _status("slow")[0] == "done" and len(set(g.bodies)) == 4, (_status("slow"), len(g.bodies))
    assert ran.count("stuck") == 1 and _status("stuck")[0] == "failed" and "timed out" in _error("stuck")
    print("ok: a long message is stored in several goes")


def check_recreated_project():
    worker._run_job = REAL_RUN_JOB
    _fresh()
    _set_clock()
    _older(_job("ghost", produced_at=datetime.datetime(2024, 12, 31).isoformat()))
    g = _Graphiti()
    _drain(INGEST, g)
    assert _status("ghost")[0] == "failed" and "deleted" in _error("ghost") and not g.bodies
    print("ok: a message of a deleted project does not come back in a new one with its id")


def check_database_hiccup():
    """The worker survives a database that refuses once, on reading and on claiming."""
    _fresh()
    _set_clock()
    ran, refuse = [], {"next": 1, "claim": 1}
    real_next, real_claim = worker.next_item, worker._claim

    def flaky_next(*args):
        if refuse["next"]:
            refuse["next"] -= 1
            raise OSError("disk I/O error")
        return real_next(*args)

    def flaky_claim(payload):
        if refuse["claim"]:
            refuse["claim"] -= 1
            return None, 0
        return real_claim(payload)

    async def fake_run(_graphiti, payload):
        ran.append(payload["job_id"])

    async def fake_init(**_kw):
        return _Graphiti()

    pauses = worker.RESTART_PAUSE_SECONDS, worker.RETRY_PAUSES
    worker.next_item, worker._claim, worker._run_job, worker.init_graphiti = flaky_next, flaky_claim, fake_run, fake_init
    worker.RESTART_PAUSE_SECONDS, worker.RETRY_PAUSES = 0.1, (0, 0)

    async def run():
        await publish(_job("kept"))
        worker._shutdown.clear()
        loop = asyncio.create_task(worker._run(INGEST))
        deadline = time.monotonic() + 15
        while not ran and time.monotonic() < deadline:
            await asyncio.sleep(0.05)
        worker._shutdown.set()
        worker.wake[INGEST].set()
        await loop

    try:
        asyncio.run(run())
    finally:
        worker.next_item, worker._claim = real_next, real_claim
        worker.RESTART_PAUSE_SECONDS, worker.RETRY_PAUSES = pauses
    assert ran == ["kept"] and _status("kept")[0] == "done", (ran, _status("kept"))
    print("ok: a database that refuses once neither ends the worker nor loses the job")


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
        _older(_job(jid, saga=f"doc__{doc}", produced_at=at.isoformat()))
    g = _Graphiti()
    _drain(INGEST, g)
    assert [_status(j)[0] for j in ("v1", "v2", "gone")] == ["failed", "done", "failed"]
    assert len(g.bodies) == 1

    # Saved again after the clock was set back: the version counts, and not which is later.
    later = db.query(DBKbDocument).one()
    later.updated_at = saved = new - datetime.timedelta(minutes=5)
    db.commit()
    db.close()
    for jid, at in (("v3", new - datetime.timedelta(minutes=1)), ("v4", saved)):
        asyncio.run(publish(_job(jid, saga="doc__spec", produced_at=at.isoformat())))
    _drain(INGEST, g)
    assert [_status(j)[0] for j in ("v3", "v4")] == ["failed", "done"]
    print("ok: a waiting chunk of a replaced or deleted document is dropped")


def _flush():
    """DELETE /projects/p/memory, with a graph that has nothing in it."""
    db = SessionLocal()
    try:
        asyncio.run(flush_project_memory(
            "p", confirm="p", caller=DBUser(username="admin"), db=db,
            graphiti=_Graphiti(),
        ))
    finally:
        db.close()


def check_flush_and_clock():
    """What was sent after a flush is kept, whatever the clock says, and nothing from before."""
    worker._run_job = REAL_RUN_JOB
    _fresh()
    _set_clock()
    asyncio.run(publish(_job("before")))
    _, taken = next_item(INGEST)  # by the worker, which has not looked at it yet
    _flush()
    db = SessionLocal()
    db.query(DBProject).update({
        # The clock was set back: both look as if they were still to come.
        "memory_flushed_at": utcnow() + datetime.timedelta(minutes=5),
        "created_at": utcnow() + datetime.timedelta(minutes=4),
    })
    db.commit()
    db.close()
    asyncio.run(publish(_job("after")))
    g = _Graphiti()
    assert asyncio.run(worker.handle_message(g, taken)) == "stale" and not g.bodies
    assert _drain(INGEST, g) == ["after"] and _status("after")[0] == "done", _error("after")

    # A job that was running at the flush has no row any more, and takes nobody else's at its end.
    asyncio.run(publish(_job("running")))
    item_id, payload = next_item(INGEST)
    _flush()
    asyncio.run(publish(_job("next")))
    postpone(item_id, {**payload, "not_before": utcnow()})
    delete_item(item_id)
    assert next_item(INGEST)[1]["job_id"] == "next", "a message went with a job of before the flush"

    # The same for a job that was there when the process started, which has counted none yet.
    _fresh()
    queue._last_id = 0
    asyncio.run(publish(_job("running")))
    queue._last_id = 0
    item_id, _ = next_item(INGEST)
    _flush()
    asyncio.run(publish(_job("next")))
    delete_item(item_id)
    assert next_item(INGEST)[1]["job_id"] == "next", "a message went with a job of before the start"
    print("ok: a flush drops what was sent before it and nothing after it, also when the clock is set back")


def _send(message, job_id, project="p"):
    """POST /memory/add"""
    return asyncio.run(memory_routes.add_memory(
        AddMessageRequest(project_id=project, message=message, job_id=job_id), DBUser(username="admin"),
    ))


def check_job_ids():
    """A client chooses the id, and sends it again when it hears no answer."""
    worker._run_job = REAL_RUN_JOB
    _fresh()
    _set_clock()
    db = SessionLocal()
    db.add(DBProject(id="q", name="Q"))
    db.commit()
    db.close()
    g, chosen = _Graphiti(), str(uuid.uuid4())

    assert _send("of p", chosen)["job_id"] == chosen
    other = _send("of q", chosen, "q")
    assert "state" not in other and other["job_id"] != chosen, "the id of another project hid a message"
    again = _send("of q", chosen, "q")
    assert (again["job_id"], again["state"]) == (other["job_id"], "pending"), again
    _drain(INGEST, g)
    assert g.bodies == ["of p", "of q"], g.bodies
    assert (_edges(chosen), _edges(other["job_id"])) == (["edge-1"], ["edge-2"])
    assert _send("of p", chosen)["state"] == "done"
    _flush()  # p forgets its job, and the id is free again
    again = _send("of q", chosen, "q")
    assert (again["job_id"], again["state"]) == (other["job_id"], "done"), "q sent one message and has two"
    _send("of p", chosen)
    _drain(INGEST, g)
    assert g.bodies == ["of p", "of q", "of p"], g.bodies
    print("ok: a job id belongs to the project that sent it")

    chosen = str(uuid.uuid4())
    with ThreadPoolExecutor(16) as many:
        answers = list(many.map(lambda n: _send(f"call {n}", chosen), range(16)))
    db = SessionLocal()
    assert db.query(DBQueueItem).count() == 1, "calls at the same time queued a message more than once"
    db.close()
    assert sum("state" not in a for a in answers) == 1 and {a["job_id"] for a in answers} == {chosen}
    print("ok: one message for one id, however many calls bring it at once")

    typed = unicodedata.normalize("NFD", "phiên-1")
    asked = AddMessageRequest(project_id="p", message="m", session_id=typed, saga=typed)
    assert asked.session_id == asked.saga == unicodedata.normalize("NFC", typed), (
        "a session is another one for facts than for messages")


def check_flush_forgets_the_job():
    """Sent again after a flush, a message is a new one, also when the worker had its job already."""
    worker._run_job = REAL_RUN_JOB
    _fresh()
    _set_clock()
    chosen = str(uuid.uuid4())
    _send("before", chosen)
    item_id, taken = next_item(INGEST)
    _flush()
    assert asyncio.run(worker.handle_message(_Graphiti(), taken)) == "stale"
    delete_item(item_id)
    assert _status(chosen) is None, "a cleared job is back"
    assert "state" not in _send("again", chosen), "a cleared job refuses the message"

    class Flushed(_Graphiti):
        async def add_episode(self, **kw):
            await asyncio.to_thread(_flush)
            await asyncio.to_thread(_send, "after", chosen)
            return await super().add_episode(**kw)

    item_id, taken = next_item(INGEST)
    assert asyncio.run(worker.handle_message(Flushed(), taken)) == "ok"
    delete_item(item_id)
    g = _Graphiti()
    assert _drain(INGEST, g) == [chosen] and g.bodies == ["after"], "a message sent after the flush was dropped"
    print("ok: a flush forgets a job, also one that is running")


class _Killed(BaseException):
    """kill -9: nothing catches it, and nothing after it runs."""


class _Graph(_Graphiti):
    """Keeps what add_episode stored, and may end the process right after it."""

    def __init__(self, killed_at=()):
        super().__init__()
        self.killed_at, self.stored, self.threads = set(killed_at), [], []
        self.driver = SimpleNamespace(execute_query=self.execute_query)
        self.edges = SimpleNamespace(entity=SimpleNamespace(get_by_uuids=self.get_edges))

    async def add_episode(self, **kw):
        result = await super().add_episode(**kw)
        self.stored.append({
            "uuid": f"ep-{len(self.bodies)}", "edges": [e.uuid for e in result.edges],
            "key": (kw["group_id"], kw["name"], kw["episode_body"], kw["reference_time"]),
        })
        if len(self.bodies) in self.killed_at:
            raise _Killed
        return result

    async def get_edges(self, uuids):
        return [SimpleNamespace(uuid=u) for u in uuids]

    async def execute_query(self, query, **kw):
        rows = []
        if query == memory_service._LEFT_BEHIND:
            key = (kw["group_id"], kw["name"], kw["content"], kw["valid_at"])
            rows = [e for e in self.stored if e["key"] == key]
        elif query == memory_service._LINK_SESSIONS:
            self.threads += [(r["episode"], r["session"]) for r in kw["rows"]]
        return SimpleNamespace(records=rows)


def check_killed_after_storing():
    """The graph has the episode, and nothing else knows of it."""
    worker._run_job = REAL_RUN_JOB
    body = "\n\n".join(f"Paragraph {i}. " + "x" * 3500 for i in range(4))
    for message, killed_at, episodes in (("one fact", 1, 1), (body, 3, 4)):
        _fresh()
        _set_clock()
        asyncio.run(publish(_job("k", message=message, saga="chat")))
        g = _Graph({killed_at})
        try:
            _drain(INGEST, g)
            raise AssertionError("it was not killed")
        except _Killed:
            pass
        assert _status("k") == ("running", 1) and len(g.stored) == killed_at
        assert _drain(INGEST, g) == ["k"] and _status("k") == ("done", 2)
        assert len(g.bodies) == len(set(g.bodies)) == episodes, "a message is in the graph twice"
        edges = [f"edge-{n}" for n in range(1, episodes + 1)]
        assert _edges("k") == edges, _edges("k")
        assert sorted(u for _, u in fact_log.read_changes("p", 0, 100)) == edges, "a mirror misses a fact"
        assert g.threads == [(f"ep-{killed_at}", "chat")], g.threads
    print("ok: a server that is killed stores no part of a message twice")


def check_document_and_its_jobs():
    """What the queue says of a document and what the document says of itself are true together."""
    _fresh()
    _set_clock()
    user, seen = DBUser(username="admin"), []

    def look(_session=None):
        """What a server that is killed now finds at its next start."""
        db = SessionLocal()
        try:
            doc = db.query(DBKbDocument).first()
            seen.append((
                [k for (k,) in db.query(DBQueueItem.kind).order_by(DBQueueItem.id)],
                doc and bool(doc.source_sha256), db.query(DBKbDocumentChunk).count(),
            ))
        finally:
            db.close()

    db = SessionLocal()
    event.listen(SessionLocal, "after_commit", look)
    body = b"# One\n\nfirst\n\n# Two\n\nsecond"

    async def take_in(data):
        return await memory_routes._take_in(db, "p", "spec", False, "spec.md", data, "", False, "u")

    async def change(what):
        seen.clear()
        await what
        return [s for s in seen if s[0]]

    try:
        assert asyncio.run(change(take_in(body))) == [([INGEST] * 2, True, 2)], (
            "chunks are queued that the document does not know")
        db.query(DBQueueItem).delete()
        db.commit()
        changed = asyncio.run(change(take_in(body + b" and more")))
        assert changed == [([KB_DELETE, INGEST, INGEST], True, 2)], changed
        db.query(DBQueueItem).delete()
        db.commit()
        gone = asyncio.run(change(memory_routes.delete_document("spec", "p", None, user, db)))
        assert gone == [([KB_DELETE], None, 0)], (
            "the memory of a document is removed that is still listed", gone)
    finally:
        event.remove(SessionLocal, "after_commit", look)
        db.close()
    print("ok: a document and its jobs are written together")


def check_jobs_of_an_upload_hold_no_connection():
    """Large documents are queued side by side on the event loop. A connection for each until its
    commit would use up the pool, and then the whole service waits."""
    _fresh()
    held = engine.pool.checkedout()
    db = SessionLocal()
    try:
        for n in range(3):
            asyncio.run(publish(_job(f"part{n}", saga="doc__spec"), db))
        assert engine.pool.checkedout() == held, "a job that waits for its commit holds a connection"
        db.commit()
    finally:
        db.close()
    assert next_item(INGEST)[1]["job_id"] == "part0"
    print("ok: the jobs of an upload hold no connection until they are committed")


def check_removal_comes_first():
    """The chunks of a new version wait for a removal that has to be tried again, or it would take
    them too. Other jobs of the project do not."""
    _fresh()
    now = datetime.datetime(2026, 1, 1)
    _set_clock(now)
    ran, broken = [], {"sweep"}

    async def fake_run(_graphiti, payload):
        ran.append(payload["job_id"])
        if payload["job_id"] in broken:
            raise RuntimeError("the graph did not answer")

    worker._run_job = fake_run
    base = datetime.datetime(2025, 6, 1)
    db = SessionLocal()
    for doc in ("spec", "other"):
        db.add(DBKbDocument(project_id="p", doc_id=doc, title="t", text="x", uploaded_by="u", updated_at=base))
    db.commit()
    db.close()
    for jid, kind, saga in (("sweep", KB_DELETE, "doc__spec"), ("c1", INGEST, "doc__spec"),
                            ("message", INGEST, "chat"), ("o1", INGEST, "doc__other"), ("c2", INGEST, "doc__spec")):
        asyncio.run(publish(_job(jid, kind, saga=saga, produced_at=base.isoformat())))
    assert _drain(INGEST) == ["sweep", "message", "o1"], ran
    assert next_item(INGEST, probe=True) is None, "a probe let a chunk pass its removal"
    broken.clear()
    _set_clock(now + datetime.timedelta(seconds=worker.RETRY_PAUSES[0]))
    assert _drain(INGEST) == ["sweep", "c1", "c2"], ran

    # Nothing of the new version is there yet, so all that is there goes, whatever its time.
    asked = []

    async def execute_query(query, **params):
        asked.append((query, params))
        return SimpleNamespace(records=[])

    graph = SimpleNamespace(driver=SimpleNamespace(execute_query=execute_query))
    sweep = _job("s", KB_DELETE, saga="doc__spec", reference_time=base)
    for by_row, bounded in ((True, False), (None, True)):
        asked.clear()
        asyncio.run(worker._delete_doc(graph, {**sweep, "by_row": by_row}))
        assert ("created_at" in asked[0][0]) is bounded, asked[0]

    # Three parts. Somebody else removes the first meanwhile, and the server is killed at the last.
    async def three(query, **params):
        if "(e:Episodic) RETURN e.uuid" in query:
            return SimpleNamespace(records=[{"uuid": u} for u in ("a", "b", "c")])
        if "AS touching" in query:
            return SimpleNamespace(records=[{"mentioned": [f"edge-{params['u']}"], "touching": []}])
        return SimpleNamespace(records=[])

    async def remove_episode(episode):
        if episode == "a":
            raise NodeNotFoundError(episode)
        if episode == "c":
            # What the process does not get to when it is killed.
            told.extend(u for _, u in fact_log.read_changes("p", 0, 100))
            raise _Killed

    told = []
    graph = SimpleNamespace(driver=SimpleNamespace(execute_query=three), remove_episode=remove_episode)
    try:
        asyncio.run(worker._delete_doc(graph, {**sweep, "by_row": True}))
        raise AssertionError("it was not killed")
    except _Killed:
        assert sorted(told) == ["edge-a", "edge-b", "edge-c"], f"mirrors keep what is gone: {told}"
    _set_clock()
    print("ok: the chunks of a new version wait for the removal of the one before")


def check_queue_of_the_version_before():
    """Its table has no ``saga``: the start adds it from what the jobs say, and they still run."""
    _fresh()
    _older(_job("sweep", KB_DELETE, saga="doc__spec"))
    _older(_job("old", saga="chat"))
    with engine.begin() as conn:
        conn.exec_driver_sql("DROP INDEX ix_queue_kind_saga")
        conn.exec_driver_sql("ALTER TABLE queue DROP COLUMN saga")
    init_db()
    init_db()
    path = engine.url.database
    folder, name = os.path.split(path)
    copies = [f for f in os.listdir(folder) if f.startswith(f"{name}.bak-")]
    assert len(copies) == 1, copies
    copy = sqlite3.connect(os.path.join(folder, copies[0]))
    assert copy.execute("SELECT count(*) FROM queue").fetchone() == (2,)
    copy.close()
    db = SessionLocal()
    assert [r.saga for r in db.query(DBQueueItem).order_by(DBQueueItem.id)] == ["doc__spec", "chat"]
    # Back to that version, which knows no saga, and then to this one again.
    db.query(DBQueueItem).update({"saga": None})
    db.commit()
    init_db()
    assert [r.saga for r in db.query(DBQueueItem).order_by(DBQueueItem.id)] == ["doc__spec", "chat"]
    db.close()
    ran = []

    async def fake_run(_graphiti, payload):
        ran.append(payload["job_id"])

    worker._run_job = fake_run
    _drain(INGEST)
    assert ran == ["sweep", "old"], ran
    print("ok: a queue of the version before is taken over, after a copy of the database")


def check_stopping():
    let_go = threading.Event()
    busy = [threading.Thread(target=let_go.wait, daemon=True) for _ in range(3)]
    for t in busy:
        t.start()
    saved, settings.graceful_shutdown_seconds = settings.graceful_shutdown_seconds, 1
    began = time.monotonic()
    try:
        worker.stop_workers(busy)
    finally:
        settings.graceful_shutdown_seconds = saved
        let_go.set()
    assert 0.9 < time.monotonic() - began < 1.8, f"{time.monotonic() - began:.1f}s for three workers"
    print("ok: the workers share one time to stop in")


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

    # A job queued before a flush is dropped, also one that an older version has left there.
    _fresh()
    calls.clear()
    _older(_job("old"))
    db = SessionLocal()
    db.query(DBProject).update({"memory_flushed_at": datetime.datetime.utcnow() + datetime.timedelta(seconds=1)})
    db.commit()
    db.close()
    _drain(INGEST)
    assert calls == [] and _status("old")[0] == "failed"
    print("ok: a job queued before a flush is dropped")

    check_retry()
    check_quota()
    check_away()
    check_deadline()
    check_recreated_project()
    check_database_hiccup()
    check_split_message_resumes()
    check_replaced_document()
    check_flush_and_clock()
    check_job_ids()
    check_flush_forgets_the_job()
    check_killed_after_storing()
    check_document_and_its_jobs()
    check_jobs_of_an_upload_hold_no_connection()
    check_removal_comes_first()
    check_queue_of_the_version_before()
    check_stopping()
    check_one_probe()

    print("\ntest_queue OK")


if __name__ == "__main__":
    main()
