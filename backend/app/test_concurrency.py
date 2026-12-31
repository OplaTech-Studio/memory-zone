"""Self-check for concurrent ingestion. Run with: python -m app.test_concurrency

Pins:

1. Jobs of different projects run at the same time; jobs of one project never overlap and
   run in the order they were queued.
2. Token usage is attributed to the job that spent it while other jobs run concurrently on
   the same event loop (there is no global lock to serialise them any more), and the edges
   each episode produced are logged for the fact feed.
3. A caller-chosen ``job_id`` sent twice queues the message once.
4. Upgrading a database from before the queue and the ledger had their later columns adds and
   backfills them, after copying the file aside.

No graphiti, no Neo4j, no LLM.
"""

import asyncio
import glob
import json
import os
import sqlite3
import tempfile
from datetime import datetime
from types import SimpleNamespace

os.environ.setdefault("NEO4J_PASSWORD", "x")
os.environ.setdefault("ADMIN_PASSWORD", "x")
os.environ.setdefault("JWT_SECRET_KEY", "t" * 32)
os.environ["INGEST_LOOKAHEAD"] = "0"  # has a suite of its own, app.test_lookahead
DB_PATH = os.path.join(tempfile.mkdtemp(), "concurrency.db")
os.environ["DATABASE_URL"] = f"sqlite:///{DB_PATH}"

from app import worker  # noqa: E402
from app.config import settings  # noqa: E402
from app.models import database  # noqa: E402
from app.models.database import (  # noqa: E402
    Base, DBIngestionJob, DBProject, DBQueueItem, DBUser, SessionLocal, engine,
)
from app.models.schemas import AddMessageRequest  # noqa: E402
from app.routes import memory as memory_routes  # noqa: E402
from app.services import fact_log, graphiti_service, memory_service  # noqa: E402
from app.services.queue import INGEST, publish  # noqa: E402


def _fresh(*projects):
    Base.metadata.drop_all(bind=engine)
    Base.metadata.create_all(bind=engine)
    db = SessionLocal()
    db.add_all(DBProject(id=p, name=p) for p in projects)
    db.commit()
    db.close()


def _job(job_id, project):
    return {"job_id": job_id, "kind": INGEST, "project_id": project, "agent_id": None,
            "message": "m", "saga": None, "username": "admin", "role": None}


def check_worker_scheduling() -> None:
    _fresh("p1", "p2")
    events: list[tuple[str, str]] = []

    async def fake_run(_graphiti, payload):
        events.append(("start", payload["job_id"]))
        await asyncio.sleep(0.2)
        events.append(("end", payload["job_id"]))

    class _G:
        async def close(self):
            pass

    async def fake_init(**_kw):
        return _G()

    worker._run_job = fake_run
    worker.init_graphiti = fake_init
    settings.ingest_concurrency = 2

    async def main():
        for jid, project in (("a1", "p1"), ("a2", "p1"), ("b1", "p2")):
            await publish(_job(jid, project))
        worker._shutdown.clear()
        loop_task = asyncio.create_task(worker._run(INGEST))
        for _ in range(100):
            await asyncio.sleep(0.05)
            if sum(1 for kind, _ in events if kind == "end") == 3:
                break
        worker._shutdown.set()
        worker.wake[INGEST].set()
        await loop_task

    asyncio.run(main())
    order = {e: i for i, e in enumerate(events)}
    # p2's job ran alongside p1's first job...
    assert order[("start", "b1")] < order[("end", "a1")], events
    # ...but p1's second job waited for its first, keeping the project's order.
    assert order[("end", "a1")] < order[("start", "a2")], events
    assert SessionLocal().query(DBQueueItem).count() == 0
    print("1 OK  projects run concurrently; one project's jobs run one at a time, in order")


def check_token_attribution() -> None:
    _fresh("p1", "p2")
    recorded: dict[str, tuple[int, int]] = {}
    memory_service._add_project_tokens = lambda pid, i, o: recorded.__setitem__(pid, (i, o))
    memory_service._set_job_status = lambda *a, **k: None

    spend = {"p1": (100, 10), "p2": (7, 3)}

    class _Completions:
        async def create(self, **kwargs):
            await asyncio.sleep(0.01)  # yield, so the two jobs interleave
            prompt, completion = spend[kwargs["model"]]
            return SimpleNamespace(
                usage=SimpleNamespace(prompt_tokens=prompt, completion_tokens=completion)
            )

    llm = SimpleNamespace(
        client=SimpleNamespace(chat=SimpleNamespace(completions=_Completions())),
        token_tracker=SimpleNamespace(record=lambda *a: None),
    )
    graphiti_service.instrument_token_usage(llm)

    class _FakeGraphiti:
        async def add_episode(self, **kwargs):
            project = kwargs["group_id"]
            # Several LLM calls per episode, some from child tasks as graphiti does.
            await llm.client.chat.completions.create(model=project)
            await asyncio.gather(
                llm.client.chat.completions.create(model=project),
                llm.client.chat.completions.create(model=project),
            )
            return SimpleNamespace(edges=[SimpleNamespace(uuid=f"{project}-edge")])

    async def main():
        g = _FakeGraphiti()
        await asyncio.gather(
            memory_service.ingest_and_auto_process(g, "p1", None, "x", None, "u"),
            memory_service.ingest_and_auto_process(g, "p2", None, "y", None, "u"),
        )

    asyncio.run(main())
    assert recorded == {"p1": (300, 30), "p2": (21, 9)}, recorded
    assert [u for _, u in fact_log.read_changes("p1", 0, 10)] == ["p1-edge"]
    assert [u for _, u in fact_log.read_changes("p2", 0, 10)] == ["p2-edge"]
    print("2 OK  concurrent jobs are billed their own tokens, and their edges reach the feed")


def check_a_restarted_note_announces_all_of_it() -> None:
    """The process that did the first parts was killed and has logged none of their facts."""
    _fresh("p1")
    db = SessionLocal()
    db.add(DBIngestionJob(id="j1", status="processing", attempts=1, parts_done=1, edges='["first"]'))
    db.commit()
    db.close()

    class _FakeGraphiti:
        async def add_episode(self, **kwargs):
            return SimpleNamespace(edges=[SimpleNamespace(uuid=kwargs["name"].split("(")[-1])])

    note = "\n\n".join(["A paragraph of a long note. " * 40] * (settings.max_episode_chars // 500))
    asyncio.run(memory_service.ingest_and_auto_process(
        _FakeGraphiti(), "p1", None, note, None, "u", job_id="j1"))
    told = [u for _, u in fact_log.read_changes("p1", 0, 100)]
    assert told[0] == "first" and told[1].startswith("part 2/"), told
    print("5 OK  a long note that a restart cut in two announces the facts of both halves")


def check_job_id_idempotency() -> None:
    _fresh("p1")
    user = DBUser(username="admin", role="admin")
    req = AddMessageRequest(
        project_id="p1", message="hello", job_id="0b8f0d3c-6f6b-4c1e-9d1a-0c6f1d2e3f40"
    )
    first = asyncio.run(memory_routes.add_memory(req, user))
    second = asyncio.run(memory_routes.add_memory(req, user))
    assert first["job_id"] == second["job_id"] == str(req.job_id)
    assert second["state"] == "pending", second
    db = SessionLocal()
    assert db.query(DBQueueItem).count() == 1
    db.add(DBIngestionJob(id=str(req.job_id), status="done", attempts=1, group_id="p1"))
    db.commit()
    db.close()
    third = asyncio.run(memory_routes.add_memory(req, user))
    assert third["state"] == "done" and SessionLocal().query(DBQueueItem).count() == 1
    other = asyncio.run(memory_routes.add_memory(AddMessageRequest(project_id="p1", message="m"), user))
    assert other["job_id"] != str(req.job_id) and "state" not in other
    print("3 OK  a repeated job_id queues once and reports the existing job's state")


def check_queue_migration() -> None:
    Base.metadata.drop_all(bind=engine)
    engine.dispose()
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute("DROP TABLE IF EXISTS queue")
        conn.execute(
            "CREATE TABLE queue (id INTEGER PRIMARY KEY AUTOINCREMENT, topic VARCHAR NOT NULL, "
            "payload TEXT NOT NULL, created_at DATETIME)"
        )
        conn.execute(
            "INSERT INTO queue (topic, payload) VALUES (?, ?)",
            ("ingest", json.dumps({"job_id": "old-job", "project_id": "p-old", "kind": "ingest"})),
        )
        conn.execute(
            "CREATE TABLE ingestion_jobs (id VARCHAR PRIMARY KEY, status VARCHAR NOT NULL, "
            "attempts INTEGER NOT NULL, error VARCHAR, group_id VARCHAR, saga VARCHAR, "
            "created_at DATETIME)"
        )
        conn.execute("INSERT INTO ingestion_jobs (id, status, attempts) VALUES ('done-job', 'done', 1)")
    for old in glob.glob(f"{DB_PATH}.bak-*"):
        os.remove(old)

    database.init_db()
    database.init_db()  # second start: nothing left to do, no second backup

    with sqlite3.connect(DB_PATH) as conn:
        cols = {r[1] for r in conn.execute("PRAGMA table_info(queue)")}
        row = conn.execute("SELECT project_id, job_id, kind, not_before FROM queue").fetchone()
        job_cols = {r[1] for r in conn.execute("PRAGMA table_info(ingestion_jobs)")}
        job = conn.execute("SELECT id, parts_done, edges FROM ingestion_jobs").fetchone()
    assert {"project_id", "job_id", "kind", "not_before"} <= cols, cols
    assert row == ("p-old", "old-job", "ingest", None), row
    assert "parts_done" in job_cols and job == ("done-job", 0, None), (job_cols, job)
    backups = glob.glob(f"{DB_PATH}.bak-*")
    assert len(backups) == 1, backups
    with sqlite3.connect(backups[0]) as conn:
        old_cols = {r[1] for r in conn.execute("PRAGMA table_info(queue)")}
    conn.close()  # or its two side files are there until the memory is cleaned up
    assert "project_id" not in old_cols, "the backup must be the pre-migration file"
    # Two changes of one start, within a second: the file from before the first one stays.
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute("CREATE TABLE before_the_second (x)")
    size = os.path.getsize(backups[0])
    stamp, database.utcnow = database.utcnow, lambda: datetime.strptime(backups[0].rsplit("-", 1)[1], "%Y%m%d%H%M%S")
    database._backup_sqlite("a second change")
    database.utcnow = stamp
    assert glob.glob(f"{DB_PATH}.bak-*") == backups and os.path.getsize(backups[0]) == size
    with sqlite3.connect(backups[0]) as conn:
        assert not conn.execute("SELECT 1 FROM sqlite_master WHERE name = 'before_the_second'").fetchone()
    print("4 OK  old queue and ledger rows gain the new columns, after one backup of the file")


if __name__ == "__main__":
    check_worker_scheduling()
    check_token_attribution()
    check_job_id_idempotency()
    check_queue_migration()
    check_a_restarted_note_announces_all_of_it()
    print("\ntest_concurrency OK")
