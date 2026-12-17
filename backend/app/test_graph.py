"""Self-check for the graph payload. Run with: python -m app.test_graph

``GET /projects/{id}/memories`` feeds both dashboard graph views, and the one thing it owes
them is **internal consistency**: every edge it returns must have both endpoints in the
entities it returns. Nothing enforces that automatically, and the way it broke is worth keeping
in a test because neither renderer reports it.

One ``limit`` sliced both lists independently, and the lists are different lengths. A project
with 505 entities and 894 edges returned entities 0-199 and edges 0-199 — and those edges name
endpoints drawn from all 505, so most named a node the caller never got. Measured on real
production data at that ratio, **70% of the returned edges pointed at a missing node**.

Then the two views failed in opposite directions, which is why it survived:

- **2D (React Flow)** silently declines to draw an edge whose endpoints it does not have. The
  view looked correct while hiding most of the project's relations — the worse failure, because
  nobody goes looking.
- **3D (d3-force)** throws ``node not found`` on the simulation's first tick, asynchronously,
  outside the caller's try/catch. The animation loop died with every node still at the origin,
  so a 505-node project rendered as a single sphere.

Stubs graphiti; needs no Neo4j, Postgres or LLM.
"""

import asyncio
import os
import tempfile

os.environ.setdefault("NEO4J_PASSWORD", "x")
os.environ.setdefault("ADMIN_PASSWORD", "x")
os.environ.setdefault("JWT_SECRET_KEY", "t" * 32)
os.environ["DATABASE_URL"] = f"sqlite:///{os.path.join(tempfile.mkdtemp(), 'graph.db')}"

from app.models.database import (  # noqa: E402
    Base,
    DBProject,
    DBUser,
    SessionLocal,
    engine,
)
from app.routes import projects as proj  # noqa: E402

PID = "big"


class _Node:
    """The three fields the endpoint reads off a graphiti EntityNode."""

    def __init__(self, uuid: str) -> None:
        self.uuid = uuid
        self.group_id = PID
        self.name = uuid

    def model_dump(self):
        return {"uuid": self.uuid, "name": self.name, "group_id": self.group_id}


class _Edge:
    def __init__(self, uuid: str, source: str, target: str) -> None:
        self.uuid = uuid
        self.group_id = PID
        self.source_node_uuid = source
        self.target_node_uuid = target

    def model_dump(self):
        return {
            "uuid": self.uuid,
            "group_id": self.group_id,
            "source_node_uuid": self.source_node_uuid,
            "target_node_uuid": self.target_node_uuid,
        }


class _FakeGraphiti:
    """Returns a graph shaped like the project that exposed this: many nodes, more edges."""

    def __init__(self, nodes, edges) -> None:
        self._nodes, self._edges = nodes, edges

        outer = self

        def page(items, limit, cursor):
            # graphiti's keyset: ORDER BY uuid DESC, rows strictly below the cursor.
            rows = sorted(items, key=lambda x: x.uuid, reverse=True)
            if cursor is not None:
                rows = [r for r in rows if r.uuid < cursor]
            return rows[:limit] if limit is not None else rows

        class _Nodes:
            class entity:
                @staticmethod
                async def get_by_group_ids(_gids, limit=None, uuid_cursor=None):
                    return page(outer._nodes, limit, uuid_cursor)

                @staticmethod
                async def get_by_uuids(uuids):
                    return [n for n in outer._nodes if n.uuid in set(uuids)]

        class _Edges:
            class entity:
                @staticmethod
                async def get_by_group_ids(_gids, limit=None, uuid_cursor=None):
                    return page(outer._edges, limit, uuid_cursor)

        class _Result:
            # The totals query.
            records = [{"entities": len(nodes), "edges": len(edges)}]

        class _Driver:
            @staticmethod
            async def execute_query(*_a, **_kw):
                return _Result()

        self.nodes, self.edges, self.driver = _Nodes(), _Edges(), _Driver()


def _fresh():
    Base.metadata.drop_all(bind=engine)
    Base.metadata.create_all(bind=engine)
    db = SessionLocal()
    user = DBUser(username="alice", hashed_password="x", role="admin")
    project = DBProject(id=PID, name="Big")
    db.add_all([user, project])
    db.commit()
    db.close()
    return user


def _call(graphiti, user, *, limit=200, cursor=None):
    return asyncio.run(
        proj.get_memories(
            project_id=PID, agent_id=None, limit=limit, cursor=cursor,
            graphiti=graphiti, api_user=user,
        )
    )


def demo() -> None:
    user = _fresh()

    # The real shape: 505 entities, 894 edges, wired so an edge's endpoints are spread across
    # the whole node list rather than near each other — which is what a real graph looks like
    # and what makes slicing the two lists separately produce dangling links.
    nodes = [_Node(f"n{i:04d}") for i in range(505)]
    edges = [
        _Edge(f"e{i:04d}", f"n{(i * 7) % 505:04d}", f"n{(i * 13 + 3) % 505:04d}")
        for i in range(894)
    ]
    g = _FakeGraphiti(nodes, edges)

    # ── every returned edge must be drawable ─────────────────────────────────
    body = _call(g, user)
    present = {e["uuid"] for e in body["entities"]}
    dangling = [
        e for e in body["edges"]
        if e["source_node_uuid"] not in present or e["target_node_uuid"] not in present
    ]
    assert not dangling, (
        f"{len(dangling)}/{len(body['edges'])} returned edges name a node that was not "
        "returned. d3-force throws 'node not found' on these and the 3D view collapses to a "
        "single sphere; React Flow drops them silently and the 2D view hides the relations."
    )
    print(f"1 OK  {len(body['edges'])} edges returned, every endpoint present "
          f"({body['returned_entities']} entities)")

    # ── the Fact Ledger's page must not shrink ───────────────────────────────
    # The tempting fix — keep the paged entities and drop any edge that leaves them — would
    # have cost the ledger most of its rows, silently, on exactly the projects worth reading.
    assert len(body["edges"]) == 200, len(body["edges"])
    assert body["total_edges"] == 894 and body["total_entities"] == 505
    # And it must say how many entities really came back: a caller that assumes `limit` would
    # page wrongly, since the endpoint list is what makes this exceed it.
    assert body["returned_entities"] == len(body["entities"]) > 200, body["returned_entities"]
    print("2 OK  the edge page is still exactly `limit`, and the entity count is reported")

    # ── paging still moves, and stays consistent on every page ───────────────
    seen, seen_entities = set(), set()
    cursor = None
    pages = 0
    while True:
        page = _call(g, user, cursor=cursor)
        pages += 1
        ids = {e["uuid"] for e in page["entities"]}
        assert all(
            e["source_node_uuid"] in ids and e["target_node_uuid"] in ids for e in page["edges"]
        ), f"page {pages} returned a dangling edge"
        assert not seen & {e["uuid"] for e in page["edges"]}, "an edge came back twice"
        seen |= {e["uuid"] for e in page["edges"]}
        seen_entities |= ids
        cursor = page["next_cursor"]
        if cursor is None:
            break
        assert pages < 10, "paging did not terminate"
    assert len(seen) == 894, f"paging visited {len(seen)} of 894 edges"
    assert len(seen_entities) == 505, f"paging visited {len(seen_entities)} of 505 entities"
    print(f"3 OK  {pages} pages, each internally consistent, covering every edge and entity once")

    # ── the small-project case must be untouched ─────────────────────────────
    small = _FakeGraphiti(nodes[:5], [_Edge("e0", "n0000", "n0001")])
    body = _call(small, user)
    assert len(body["entities"]) == 5 and len(body["edges"]) == 1
    print("4 OK  a project smaller than one page is returned whole, as before")

    # ── an edge naming a node that genuinely does not exist ──────────────────
    # Not hypothetical: delete_node leaves edges behind if it fails half way. Such an edge must
    # not be returned at all, or it reintroduces the crash it took this long to find.
    broken = _FakeGraphiti(nodes[:3], [_Edge("e0", "n0000", "n0001"), _Edge("e1", "n0000", "ghost")])
    body = _call(broken, user)
    present = {e["uuid"] for e in body["entities"]}
    bad = [
        e for e in body["edges"]
        if e["source_node_uuid"] not in present or e["target_node_uuid"] not in present
    ]
    assert not bad, "an edge pointing at a node that does not exist anywhere was returned"
    assert len(body["edges"]) == 1, body["edges"]
    print("5 OK  an edge whose node is gone from the graph is not returned either")

    print("\ntest_graph OK")


if __name__ == "__main__":
    demo()
