"""Self-check for the fact mirror (snapshot + feed), the group registry and the token
estimate. Run with: python -m app.test_feed

Pins what a mirroring client (kode) relies on:

1. The feed returns changes in commit order, reports the *current* state of each edge
   (upsert, or delete once it is gone), collapses repeated rows for one edge to the last, and
   carries a project reset in sequence.
2. Paging by ``after`` never skips or repeats a row.
3. The snapshot's ``feed_after`` is taken before it reads, so nothing written during a
   snapshot is lost.
4. Project-wide reads see every registered agent subgroup without scanning the graph, and
   the one-time backfill registers groups written before the registry existed.
5. Token estimates do not undercount non-ASCII text.
6. Snapshot and feed name the database they come from, the same one every time, and a new
   database has another name.
7. A mirror that has read further than a restored backup is told to start over, also when facts
   were stored after the restore. One that is not further is not, however often the service starts.
8. The context is cut to its budget in a few steps, to the same items as one step at a time.
9. An entity is the same one in both ways to place a Vietnamese tone mark.

Stubs graphiti; needs no Neo4j or LLM.
"""

import asyncio
import os
import sqlite3
import tempfile
from datetime import datetime, timezone
from types import SimpleNamespace

os.environ.setdefault("NEO4J_PASSWORD", "x")
os.environ.setdefault("ADMIN_PASSWORD", "x")
os.environ.setdefault("JWT_SECRET_KEY", "t" * 32)
os.environ["DATABASE_URL"] = f"sqlite:///{os.path.join(tempfile.mkdtemp(), 'feed.db')}"

from app import groups  # noqa: E402
from app.models.database import (  # noqa: E402
    Base, DBFactChange, DBProject, DBSchemaMark, DBUser, SessionLocal, engine, init_db, instance_id,
)
from app.routes import projects as proj  # noqa: E402
from app.routes import memory as memory_routes  # noqa: E402
from app.routes.memory import _estimate_tokens  # noqa: E402
from app.services import fact_log, facts  # noqa: E402

PID = "kode-repo"
NOW = datetime(2026, 12, 15, tzinfo=timezone.utc)


def _node(uuid, group=PID):
    return SimpleNamespace(uuid=uuid, group_id=group, name=uuid.upper())


def _edge(uuid, src, tgt, group=PID, **kw):
    return SimpleNamespace(
        uuid=uuid, group_id=group, name="RELATES", fact=f"fact {uuid}",
        source_node_uuid=src, target_node_uuid=tgt, episodes=["ep1"],
        created_at=NOW, valid_at=NOW, invalid_at=kw.get("invalid_at"),
        expired_at=kw.get("expired_at"),
    )


class _FakeGraphiti:
    def __init__(self, nodes, edges):
        self.node_map = {n.uuid: n for n in nodes}
        self.edge_map = {e.uuid: e for e in edges}
        outer = self

        class _Edges:
            class entity:
                @staticmethod
                async def get_by_uuids(uuids):
                    return [outer.edge_map[u] for u in uuids if u in outer.edge_map]

                @staticmethod
                async def get_by_group_ids(gids, limit=None, uuid_cursor=None):
                    rows = sorted(
                        (e for e in outer.edge_map.values() if e.group_id in gids),
                        key=lambda e: e.uuid, reverse=True,
                    )
                    if uuid_cursor is not None:
                        rows = [e for e in rows if e.uuid < uuid_cursor]
                    return rows[:limit]

        class _Nodes:
            class entity:
                @staticmethod
                async def get_by_uuids(uuids):
                    return [outer.node_map[u] for u in uuids if u in outer.node_map]

        self.edges, self.nodes = _Edges(), _Nodes()


def _fresh():
    Base.metadata.drop_all(bind=engine)
    Base.metadata.create_all(bind=engine)
    db = SessionLocal()
    user = DBUser(username="alice", hashed_password="x", role="admin")
    db.add_all([user, DBProject(id=PID, name="kode")])
    db.commit()
    db.close()
    return user


def _feed(g, user, after=0, limit=500):
    return asyncio.run(
        proj.get_fact_feed(project_id=PID, after=after, limit=limit, graphiti=g, api_user=user)
    )


def check_feed() -> None:
    user = _fresh()
    nodes = [_node("a"), _node("b"), _node("c")]
    g = _FakeGraphiti(nodes, [_edge("e1", "a", "b"), _edge("e2", "b", "c")])

    fact_log.log_edges(PID, ["e1", "e2"])
    fact_log.log_edges("someone-else", ["e1"])  # another project's log must not appear
    body = _feed(g, user)
    assert [(c["op"], c["uuid"]) for c in body["changes"]] == [("upsert", "e1"), ("upsert", "e2")]
    assert body["changes"][0]["fact"]["source"] == "A" and body["changes"][0]["fact"]["target"] == "B"
    cursor = body["next_after"]
    print("1 OK  new facts come back as upserts with endpoint names, scoped to the project")

    # e1 invalidated, e2 deleted, e1 logged twice: one row per edge, current state.
    g.edge_map["e1"] = _edge("e1", "a", "b", invalid_at=NOW, expired_at=NOW)
    del g.edge_map["e2"]
    fact_log.log_edges(PID, ["e1"])
    fact_log.log_edges(PID, ["e2"])
    fact_log.log_edges(PID, ["e1"])
    body = _feed(g, user, after=cursor)
    ops = [(c["op"], c["uuid"]) for c in body["changes"]]
    assert ops == [("delete", "e2"), ("upsert", "e1")], ops
    assert body["changes"][1]["fact"]["expired_at"] is not None
    print("2 OK  invalidation shows as upsert with expired_at, deletion as delete, repeats collapse")

    # A flush is a reset, in sequence with what follows it.
    db = SessionLocal()
    fact_log.log_reset(db, PID)
    db.commit()
    db.close()
    g.edge_map["e3"] = _edge("e3", "a", "c")
    fact_log.log_edges(PID, ["e3"])
    body = _feed(g, user, after=body["next_after"])
    assert [(c["op"], c["uuid"]) for c in body["changes"]] == [("reset", None), ("upsert", "e3")]
    print("3 OK  a flush arrives as reset, ordered before the facts written after it")

    # Paging by `after` covers every row exactly once.
    seen, after = [], 0
    while True:
        page = _feed(g, user, after=after, limit=2)
        seen.extend(c["seq"] for c in page["changes"])
        after = page["next_after"]
        if not page["has_more"]:
            break
    rows = fact_log.read_changes(PID, 0, 1000)
    all_rows = [seq for seq, _ in rows]
    assert sorted(u for _, u in rows if u) == ["e1", "e2", "e3"], "the log keeps one row for each fact"
    assert after == all_rows[-1], (after, all_rows)
    assert len(seen) == len(set(seen)), "a change was returned twice across pages"
    fact_log.log_edges(PID, ["e1"])  # sent again: a mirror that has read all hears of it
    assert [c["uuid"] for c in _feed(g, user, after=after)["changes"]] == ["e1"]
    after = fact_log.latest_seq(PID)
    print("4 OK  paging with next_after ends at the last row and repeats nothing")

    # An edge whose endpoint is outside the project reads as deleted, never as a leak.
    g.node_map["x"] = _node("x", group="other")
    g.edge_map["e4"] = _edge("e4", "a", "x")
    fact_log.log_edges(PID, ["e4"])
    body = _feed(g, user, after=after)
    assert [(c["op"], c["uuid"]) for c in body["changes"]] == [("delete", "e4")], body
    print("5 OK  an edge pointing outside the project is reported deleted, not served")


def check_snapshot() -> None:
    user = _fresh()
    nodes = [_node("a"), _node("b")]
    edges = [_edge(f"e{i}", "a", "b") for i in range(5)]
    g = _FakeGraphiti(nodes, edges)
    fact_log.log_edges(PID, ["e0"])
    before = fact_log.latest_seq(PID)

    first = asyncio.run(proj.get_fact_snapshot(PID, None, 2, g, user))
    assert first["feed_after"] == before, first["feed_after"]
    got = [f["uuid"] for f in first["facts"]]
    cursor = first["next_cursor"]
    # A write during the snapshot lands in the feed after feed_after.
    fact_log.log_edges(PID, ["e9"])
    while cursor:
        page = asyncio.run(proj.get_fact_snapshot(PID, cursor, 2, g, user))
        assert page["feed_after"] is None
        got += [f["uuid"] for f in page["facts"]]
        cursor = page["next_cursor"]
    assert sorted(got) == [f"e{i}" for i in range(5)], got
    later = [u for _, u in fact_log.read_changes(PID, first["feed_after"], 100)]
    assert later == ["e9"], later
    print("6 OK  snapshot pages every fact once, and feed_after catches writes made meanwhile")


def check_registry() -> None:
    _fresh()

    async def resolve(agent=None):
        return await groups.resolve_group_ids(PID, agent)

    assert asyncio.run(resolve()) == [PID]
    groups.register_group(PID, f"{PID}__kode")
    groups.register_group(PID, f"{PID}__kode")  # idempotent
    groups.register_group("other", "other__x")
    assert asyncio.run(resolve()) == [PID, f"{PID}__kode"], asyncio.run(resolve())
    assert asyncio.run(resolve("kode")) == [f"{PID}__kode"]
    print("7 OK  project-wide reads see registered subgroups only, without a graph query")

    calls = []

    class _Driver:
        async def execute_query(self, query, **_kw):
            calls.append(query)
            label_rows = {
                "Entity": [{"gid": f"{PID}__old-agent"}, {"gid": PID}],
                "Episodic": [{"gid": "legacy__a"}],
            }
            label = query.split(":", 1)[1].split(")", 1)[0]
            return SimpleNamespace(records=label_rows.get(label, []))

    g = SimpleNamespace(driver=_Driver())
    asyncio.run(groups.backfill_groups(g))
    assert f"{PID}__old-agent" in asyncio.run(resolve())
    assert asyncio.run(groups.resolve_group_ids("legacy")) == ["legacy", "legacy__a"]
    db = SessionLocal()
    assert db.get(DBSchemaMark, groups.BACKFILL_MARK) is not None
    db.close()
    n = len(calls)
    asyncio.run(groups.backfill_groups(g))
    assert len(calls) == n, "the backfill ran a second time"
    print("8 OK  the one-time backfill registers pre-existing groups and never runs again")


def check_instance() -> None:
    user = _fresh()
    g = _FakeGraphiti([], [])
    first = asyncio.run(proj.get_fact_snapshot(PID, None, 2, g, user))["instance"]
    assert first and _feed(g, user)["instance"] == first == instance_id()
    _fresh()  # the database is recreated behind the same address
    assert _feed(g, user)["instance"] not in ("", None, first)
    print("10 OK  snapshot and feed carry the id of the database, and a new database has a new one")


def check_restored_backup() -> None:
    user = _fresh()
    g = _FakeGraphiti([_node("a"), _node("b")], [_edge(f"e{i}", "a", "b") for i in range(9)])
    fact_log.log_edges(PID, ["e0"])  # as a version before this one numbers it
    first = _feed(g, user)["next_after"]
    for _ in range(3):
        init_db()
        assert _feed(g, user, after=first)["next_after"] == first, "a start alone sent the mirror back"
    fact_log.log_edges(PID, ["e1"])
    behind = _feed(g, user, after=first)
    assert [c["uuid"] for c in behind["changes"]] == ["e1"] and behind["next_after"] > first
    behind = behind["next_after"]

    def copy(source: str, target: str) -> None:
        with sqlite3.connect(source) as a, sqlite3.connect(target) as b:
            a.backup(b)
        a.close(), b.close()

    live = engine.url.database
    engine.dispose()
    copy(live, live + ".backup")
    fact_log.log_edges(PID, ["e2", "e3"])
    ahead = _feed(g, user, after=behind)["next_after"]
    init_db()  # an update in between
    fact_log.log_edges(PID, ["e4"])
    further = _feed(g, user, after=ahead)["next_after"]
    engine.dispose()
    copy(live + ".backup", live)
    init_db()
    fact_log.log_edges(PID, ["e5", "e6", "e7", "e8"])
    for lost in (ahead, further):
        page = _feed(g, user, after=lost)
        assert page["next_after"] < lost, "the mirror is not told to start over"
        # One that does not know the rule still hears of all that is new.
        assert {c["uuid"] for c in page["changes"]} == {"e5", "e6", "e7", "e8"}, page
    page = _feed(g, user, after=behind)
    assert len(page["changes"]) == 4 and page["next_after"] > further, page
    fact_log.log_edges(PID, ["e1"])  # the last row of before the start goes, and its number stays good
    assert _feed(g, user, after=behind)["next_after"] > behind
    db = SessionLocal()
    assert db.query(DBFactChange).filter_by(project_id="").count() <= 2, "a row for each start"
    db.close()
    print("11 OK a mirror that was ahead of a restored backup starts over, and no other one does")


def check_token_estimate() -> None:
    english = "The quick brown fox jumps over the lazy dog " * 10
    assert _estimate_tokens(english) == (len(english) + 3) // 4
    vietnamese = "Tiếng Việt có dấu được đếm thận trọng hơn " * 10
    old = len(vietnamese) // 4
    assert _estimate_tokens(vietnamese) > old * 1.5, (_estimate_tokens(vietnamese), old)
    assert _estimate_tokens("") == 0
    print("9 OK  English estimates unchanged, Vietnamese no longer undercounted")


def check_context_budget() -> None:
    """200 long messages took 194 renderings of the block, five seconds in which nobody was answered."""
    found = SimpleNamespace(
        edges=[SimpleNamespace(uuid=f"e{i}", fact=f"sự thật {i} " * (i % 5 + 1), valid_at=NOW, invalid_at=None)
               for i in range(9)],
        nodes=[SimpleNamespace(name=f"n{i}", summary="s" * 90 * (i % 3)) for i in range(7)],
        episodes=[SimpleNamespace(source_description="dev", content=f"{i} " + "x" * 700 * (i % 4)) for i in range(60)],
    )
    code = [{"rel_path": f"a{i}.go", "content": "y" * 300} for i in range(4)]
    render, rendered = memory_routes._render_context, []

    def one_by_one(budget: int) -> dict[str, int]:
        block, all_of_it = memory_routes._assemble_context(found, {}, 0, code)
        left = dict(all_of_it["offered"])
        lists = {"facts": [{"fact": e.fact, "valid_at": str(e.valid_at), "invalid_at": "Present", "contributed_by": []}
                           for e in found.edges],
                 "entities": [{"entity_name": n.name, "summary": n.summary} for n in found.nodes],
                 "episodes": [vars(e) for e in found.episodes], "code": list(code)}
        assert render(**lists) == block
        for name in ("episodes", "code", "entities", "facts"):
            while lists[name] and _estimate_tokens(render(**lists)) > budget:
                lists[name].pop()
                left[name] -= 1
        return left

    memory_routes._render_context = lambda *a, **kw: (rendered.append(1), render(*a, **kw))[1]
    try:
        for budget in (60, 150, 260, 500, 900, 1500, 4000, 12_000, 10**6):
            rendered.clear()
            block, report = memory_routes._assemble_context(found, {}, budget, code)
            assert report["kept"] == one_by_one(budget), (budget, report["kept"])
            assert _estimate_tokens(block) <= budget and len(rendered) < 30, len(rendered)
    finally:
        memory_routes._render_context = render
    print("11 OK  the context is cut to its budget in a few steps")


def check_names() -> None:
    for one, other in (("Hóa đơn", "Hoá đơn"), ("Thủy điện  Hòa Bình", "thuỷ điện  hoà bình "), ("Khóa", "KHOÁ")):
        assert one != other and facts._key(one) == facts._key(other), (one, other)
        assert other.strip().lower() in facts._spellings(one), "it is looked for as it may be stored"
    assert "hóa đơn thuỷ" in facts._spellings("Hóa đơn thuỷ"), "a name that has both ways in it"
    assert len({facts._key(n) for n in ("mã", "ma", "má", "của", "cua", "quá", "qua", "Café", "Cafe")}) == 9
    print("12 OK  a name is the same in both ways to place its tone marks, and no other name is")


if __name__ == "__main__":
    check_feed()
    check_snapshot()
    check_registry()
    check_token_estimate()
    check_instance()
    check_restored_backup()
    check_context_budget()
    check_names()
    print("\ntest_feed OK")
