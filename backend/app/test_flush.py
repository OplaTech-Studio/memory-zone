"""Self-check for flushing a project's memory. Run with: python -m app.test_flush

``DELETE /projects/{id}/memory`` and ``DELETE /projects/{id}`` share ``_flush_project_graph``,
so the graph sweep is written once. What this pins is the difference between them and the two
ways the sweep can be silently wrong:

1. Flush keeps what delete removes. The project row, its members and its API keys survive —
   that is the entire point of having the endpoint instead of "delete and recreate". So do
   ``project_token_usage`` and ``retrieval_stats``: they record money already spent and reads
   already served, and that history stays true after the memory is gone.

2. The Cypher must match ``pid`` *and* ``pid__*``. Agent subgroups are separate group ids, so
   a sweep that matches only the bare id leaves every agent's memory behind while answering
   200 — and the leftovers still carry the project id, so nothing downstream flags them.

3. Work already queued must not refill the graph. With the queue on Kafka there are no rows to
   delete and no claim to inspect, so the flush stamps ``memory_flushed_at`` and the consumer
   drops anything produced before it (see _is_stale in app/worker.py). If that stamp is not
   written, every message still on the topic replays into the graph that was just cleared —
   silently, and looking exactly like memory that was never wiped.

Stubs graphiti and uses SQLite, so it needs no Postgres, Neo4j or LLM.
"""

import asyncio
import os
import tempfile

os.environ.setdefault("NEO4J_PASSWORD", "x")
os.environ.setdefault("ADMIN_PASSWORD", "x")
os.environ.setdefault("JWT_SECRET_KEY", "t" * 32)
os.environ["DATABASE_URL"] = f"sqlite:///{os.path.join(tempfile.mkdtemp(), 'flush.db')}"

from fastapi import HTTPException  # noqa: E402

from app.models.database import Base, SessionLocal, engine  # noqa: E402
from app.models.database import (  # noqa: E402
    DBIngestionJob,
    DBProject,
    DBProjectTokenUsage,
    DBRetrievalStats,
    DBUser,
)
from app.routes.projects import delete_project, flush_project_memory  # noqa: E402

PID = "proj-a"
OTHER = "proj-b"


class _FakeDriver:
    """Records the Cypher parameters, reports two deleted nodes."""

    def __init__(self) -> None:
        self.calls: list[dict] = []

    async def execute_query(self, query, **params):
        self.calls.append({"query": query, **params})

        class _R:
            records = [{"ls": ["Entity"]}, {"ls": ["Episodic"]}]

        return _R()


class _FakeGraphiti:
    def __init__(self) -> None:
        self.driver = _FakeDriver()


def _seed(db):
    """Two projects' worth of rows, so a sweep that over-matches is visible too."""
    for table in (DBIngestionJob, DBProjectTokenUsage, DBRetrievalStats):
        db.query(table).delete()
    db.query(DBProject).delete()
    db.commit()

    for pid in (PID, OTHER):
        db.add(DBProject(id=pid, name=pid))
    db.flush()
    db.add(DBIngestionJob(id="j1", group_id=PID, status="failed"))
    db.add(DBIngestionJob(id="ja", group_id=f"{PID}__agent1", status="done"))
    db.add(DBIngestionJob(id="j3", group_id=OTHER, status="done"))
    db.add(DBProjectTokenUsage(project_id=PID, input_tokens=10, output_tokens=5))
    db.add(DBRetrievalStats(project_id=PID, calls=1, total_tokens=100))
    db.commit()


def _admin(db) -> DBUser:
    user = db.query(DBUser).filter(DBUser.username == "flushadmin").first()
    if user is None:
        user = DBUser(username="flushadmin", hashed_password="x", role="admin")
        db.add(user)
        db.commit()
    return user


def main() -> None:
    Base.metadata.create_all(bind=engine)
    db = SessionLocal()
    user = _admin(db)

    # 1. confirm must repeat the id, or nothing happens at all.
    _seed(db)
    g = _FakeGraphiti()
    try:
        asyncio.run(flush_project_memory(PID, confirm="wrong", graphiti=g, caller=user, db=db))
        raise AssertionError("mismatched confirm was accepted")
    except HTTPException as e:
        assert e.status_code == 400, e.status_code
    assert not g.driver.calls, "graph was touched despite a bad confirm"
    assert db.query(DBProject).filter(DBProject.id == PID).first().memory_flushed_at is None

    # 2. the flush stamps the project, which is the only thing that stops queued work from
    #    replaying into the cleared graph. There is nothing to delete and no claim to check.
    # 3. the happy path: graph gone, project stamped, everything else kept.
    _seed(db)
    g = _FakeGraphiti()
    out = asyncio.run(flush_project_memory(PID, confirm=PID, graphiti=g, caller=user, db=db))
    assert out["status"] == "success", out
    assert out["deleted"]["graph_nodes"] == {"Entity": 1, "Episodic": 1}, out

    call = g.driver.calls[0]
    assert call["pid"] == PID and call["prefix"] == f"{PID}__", call
    assert "STARTS WITH $prefix" in call["query"], "agent subgroups would survive the sweep"

    assert {j.group_id for j in db.query(DBIngestionJob)} == {OTHER}, "agent job rows survived"

    # The stamp, and only on this project. Without it the consumer has no way to tell work
    # queued before the flush from work queued after it.
    flushed = db.query(DBProject).filter(DBProject.id == PID).first().memory_flushed_at
    assert flushed is not None, "flush did not stamp memory_flushed_at; queued work will replay"
    assert db.query(DBProject).filter(DBProject.id == OTHER).first().memory_flushed_at is None

    # The point of flush: the project and its ledgers stay.
    assert db.query(DBProject).filter(DBProject.id == PID).first() is not None
    assert db.query(DBProjectTokenUsage).filter(DBProjectTokenUsage.project_id == PID).count() == 1
    assert db.query(DBRetrievalStats).filter(DBRetrievalStats.project_id == PID).count() == 1

    # 4. delete_project still removes what flush keeps.
    _seed(db)
    g = _FakeGraphiti()
    out = asyncio.run(delete_project(PID, confirm=PID, graphiti=g, admin_user=user, db=db))
    assert out["deleted"]["rows"]["projects"] == 1, out
    assert db.query(DBProject).filter(DBProject.id == PID).first() is None
    assert db.query(DBProjectTokenUsage).filter(DBProjectTokenUsage.project_id == PID).count() == 0
    assert db.query(DBRetrievalStats).filter(DBRetrievalStats.project_id == PID).count() == 0
    assert db.query(DBProject).filter(DBProject.id == OTHER).first() is not None

    db.close()
    print("test_flush: OK")


if __name__ == "__main__":
    main()
