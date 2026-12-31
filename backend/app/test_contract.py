"""The answers clients rely on, asked of the real app. Run with: python -m app.test_contract

kode and other clients decide by status code and field name whether to send something again, to
give up on it, or to start over. This pins those answers for projects, messages, jobs, facts,
search and the fact mirror, through HTTP and with authentication.

The graph is a small in-memory stand-in for graphiti: it knows the queries of app/services/facts
by name and keeps nodes and edges in dicts. That those queries do on Neo4j what the stand-in does
is what app.test_facts_neo4j checks.
"""

import asyncio
import json
import math
import os
import tempfile
import uuid
from contextlib import asynccontextmanager
from datetime import datetime
from types import SimpleNamespace

os.environ.setdefault("NEO4J_PASSWORD", "x")
os.environ.setdefault("ADMIN_PASSWORD", "x")
os.environ.setdefault("JWT_SECRET_KEY", "t" * 32)
os.environ["RERANKER_MODEL"] = "a-reranker"
os.environ["DATABASE_URL"] = f"sqlite:///{os.path.join(tempfile.mkdtemp(), 'contract.db')}"

import httpx  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from graphiti_core.errors import EdgeNotFoundError  # noqa: E402
from graphiti_core.search.search_config import SearchResults  # noqa: E402
from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware  # noqa: E402

import mcp_server  # noqa: E402
from app.auth import create_access_token, hash_api_key, password_mark  # noqa: E402
from app.config import settings  # noqa: E402
from app.main import api, seed_defaults  # noqa: E402
from app.models.database import (  # noqa: E402
    DBAPIKey, DBIngestionJob, DBProject, DBUser, SessionLocal, init_db,
)
from app.routes import memory as memory_routes  # noqa: E402
from app.services import facts as facts_service, forgetting  # noqa: E402

T1, T2 = "2026-01-01T00:00:00+00:00", "2026-03-01T00:00:00+00:00"
AUTH = {"Authorization": "Bearer good-key"}


class FakeGraph:
    """The part of graphiti the routes under test use."""

    def __init__(self):
        self.node_map, self.edge_map, self.episode_map = {}, {}, {}
        self.embedded, self.embedder_down, self.writes = 0, False, 0
        self.invalidated = []
        self.sessions: dict[str, set[str]] = {}  # episode -> the threads it is in

        async def find(store, uuids):
            return [store[u].model_copy(deep=True) for u in uuids if u in store]

        async def get_edge(uuid):
            if uuid not in self.edge_map:
                raise EdgeNotFoundError(uuid)
            return self.edge_map[uuid]

        async def by_group(gids, limit=None, cursor=None):
            rows = sorted((e for e in self.edge_map.values() if e.group_id in gids),
                          key=lambda e: e.uuid, reverse=True)
            return [e for e in rows if not cursor or e.uuid < cursor][:limit]

        def saver(store):
            async def save_bulk(items, tx=None):
                assert tx is not None, "written outside the transaction"
                self.writes += 1
                store.update({i.uuid: i for i in items})
            return save_bulk

        async def delete(uuids):
            for u in uuids:
                self.edge_map.pop(u)

        self.edges = SimpleNamespace(
            entity=SimpleNamespace(
                get_by_uuid=get_edge, get_by_uuids=lambda u: find(self.edge_map, u),
                get_by_group_ids=by_group, save_bulk=saver(self.edge_map), delete_by_uuids=delete,
            ),
            episodic=SimpleNamespace(save_bulk=saver({})),
        )
        self.nodes = SimpleNamespace(
            entity=SimpleNamespace(
                get_by_uuids=lambda u: find(self.node_map, u), save_bulk=saver(self.node_map)),
            episode=SimpleNamespace(
                get_by_uuids=lambda u: find(self.episode_map, u), save_bulk=saver(self.episode_map)),
        )
        self.driver = SimpleNamespace(execute_query=self.execute_query, transaction=self.transaction)
        self.embedder = SimpleNamespace(create=self.create, create_batch=self.create_batch)
        self.clients = None

    async def create(self, input_data):
        return (await self.create_batch(input_data))[0]

    async def create_batch(self, texts):
        if self.embedder_down:
            raise ConnectionError("embedder is away")
        self.embedded += 1
        return [[float(w in t.lower()) for w in ("stripe", "adyen", "card")] + [1.0] for t in texts]

    async def execute_query(self, query, **kw):
        if query == facts_service._FIND_ENTITIES:
            rows = [{"uuid": n.uuid, "name": n.name} for n in self.node_map.values()
                    if n.group_id in kw["gids"] and n.name.strip().lower() in kw["names"]]
        elif query == memory_routes._EDGE_DETAILS:
            def similarity(a, b):
                cos = sum(x * y for x, y in zip(a, b)) / math.hypot(*a) / math.hypot(*b)
                return (1 + cos) / 2
            rows = [{
                "uuid": u,
                "source": self.node_map[self.edge_map[u].source_node_uuid].name,
                "target": self.node_map[self.edge_map[u].target_node_uuid].name,
                "similarity": (similarity(self.edge_map[u].fact_embedding, kw["vector"])
                               if kw["vector"] else None),
            } for u in kw["uuids"]]
        elif "SET e.invalid_at = $ended" in query:
            edge = self.edge_map[kw["uuid"]]
            edge.invalid_at, edge.expired_at = kw["ended"], kw["learned"]
            self.invalidated.append(kw["reason"])
            rows = []
        elif query in (memory_routes._NEWEST_STORED, memory_routes._NEWEST_FACTS):
            holds = [e for e in self.edge_map.values() if e.group_id in kw["group_ids"] and not e.expired_at
                     and not (e.invalid_at and e.invalid_at <= kw["now"])]
            rows = [{"uuid": e.uuid} for e in sorted(holds, key=lambda e: e.created_at, reverse=True)[:kw["limit"]]]
        elif query is forgetting._ENDS:
            rows = []  # the entities here have no summaries
        elif query is facts_service._ORIGINS:
            rows = [{"uuid": u, "name": self.episode_map[u].name, "sessions": sorted(self.sessions.get(u, ()))}
                    for u in kw["episodes"] if u in self.episode_map]
        elif "e.expired_at >= $since" in query:
            ended = sorted((e for e in self.edge_map.values() if e.group_id in kw["gids"]
                            and e.expired_at and e.expired_at >= kw["since"]),
                           key=lambda e: (-e.expired_at.timestamp(), e.uuid))
            rows = [{"total": len(ended)}] if "count(e)" in query else [
                {"uuid": e.uuid, "fact": e.fact, "group_id": e.group_id, "valid_at": e.valid_at,
                 "invalid_at": e.invalid_at, "expired_at": e.expired_at, "source": "", "target": ""}
                for e in ended[kw["offset"]:][:kw["limit"]]
            ]
        else:
            raise AssertionError(f"unexpected query: {query}")
        return SimpleNamespace(records=rows)

    @asynccontextmanager
    async def transaction(self):
        yield SimpleNamespace(run=self.run)

    async def run(self, query, rows, **kw):
        self.writes += 1
        found = []
        for row in rows:
            edge = self.edge_map.get(row.get("uuid"))
            if query == facts_service._LINK_SESSIONS:
                self.sessions.setdefault(row["episode"], set()).add(row["session"])
            elif query == facts_service._UPDATE_EDGES:
                self.edge_map[row["uuid"]] = edge.model_copy(update=row["props"])
            elif query == facts_service._EXPIRE_SUPERSEDED:
                if edge and edge.group_id in kw["gids"] and edge.expired_at is None:
                    edge.invalid_at, edge.expired_at = row["at"], kw["now"]
                    found.append({"uuid": row["uuid"]})

        async def data():
            return found
        return SimpleNamespace(data=data)


G = FakeGraph()
client = TestClient(api, headers=AUTH)


def call(method, path, status, **kw):
    r = client.request(method, path, **kw)
    assert r.status_code == status, (method, path, r.status_code, r.text)
    return r.json()


def fact(sentence="checkout uses Stripe", **kw):
    return {"id": str(uuid.uuid4()), "subject": "checkout", "relation": "uses", "object": "Stripe",
            "fact": sentence, "valid_at": T1, "invalid_at": None, **kw}


def store(*facts, status=200, project="p1"):
    return call("POST", "/facts", status, json={"project_id": project, "facts": list(facts)})


def ledger(**kw):
    db = SessionLocal()
    db.add(DBIngestionJob(**kw))
    db.commit()
    db.close()


def check_projects() -> str:
    assert client.get("/projects", headers={"Authorization": "Bearer wrong"}).status_code == 401
    new = call("POST", "/projects", 201, json={"id": "p2"})
    assert new.keys() == {"id", "name", "created_at", "instance", "features"}, new
    assert new["features"] == ["facts", "work", "notes"] and new["instance"]
    again = call("POST", "/projects", 200, json={"id": "p2"})
    assert again == new
    print("ok: POST /projects names the database and the features, new project or not")
    return new["instance"]


def check_messages_and_jobs() -> None:
    call("POST", "/memory/add", 404, json={"project_id": "gone", "message": "x"})
    document = {"file": ("notes.md", b"# Notes\n\nCheckout uses Stripe.")}
    call("POST", "/kb/documents", 404, data={"project_id": "gone"}, files=document)
    assert call("GET", "/kb/documents?project_id=gone", 200)["documents"] == []
    assert call("POST", "/kb/documents", 200, data={"project_id": "p1"}, files=document)["job_ids"]
    job_id = str(uuid.uuid4())
    call("GET", f"/memory/jobs/{job_id}", 404)
    call("POST", "/memory/add", 200, json={"project_id": "p1", "message": "x", "job_id": job_id})
    job = call("GET", f"/memory/jobs/{job_id}", 200)["job"]
    assert job == {"id": job_id, "state": "pending", "error": None, "created_at": None,
                   "edges": None}, job

    ledger(id="kept", status="done", edges=json.dumps(["e1", "e2"]))
    ledger(id="nothing", status="done", edges="[]")
    ledger(id="before", status="done")
    ledger(id="waits", status="waiting for quota", error="429 weekly quota", edges='["e1"]')
    assert call("GET", "/memory/jobs/kept", 200)["job"]["edges"] == ["e1", "e2"]
    assert call("GET", "/memory/jobs/nothing", 200)["job"]["edges"] == []
    assert call("GET", "/memory/jobs/before", 200)["job"]["edges"] is None
    job = call("GET", "/memory/jobs/waits", 200)["job"]
    assert (job["state"], job["error"], job["edges"]) == (
        "waiting for quota", "429 weekly quota", None), job
    print("ok: unknown project and unknown job answer 404; a finished job lists its facts")


def check_facts(instance: str) -> dict:
    stripe, adyen = fact(), fact("checkout takes cards through Adyen", object="Adyen", valid_at=T2)
    body = store(stripe, adyen)
    assert body == {"instance": instance, "facts": [
        {"id": stripe["id"], "state": "stored"}, {"id": adyen["id"], "state": "stored"}]}, body
    assert G.embedded == 1 and len(G.node_map) == 3, "one request, one entity per name"
    assert {e.group_id for e in G.edge_map.values()} == {"p1"}

    writes = G.writes
    assert [f["state"] for f in store(stripe, adyen)["facts"]] == ["unchanged"] * 2
    assert G.writes == writes and G.embedded == 1, "an unchanged batch wrote or embedded something"
    ended = {**stripe, "invalid_at": T2}
    assert store(ended)["facts"][0]["state"] == "updated"
    assert store(stripe)["facts"][0]["state"] == "unchanged"
    assert G.edge_map[stripe["id"]].expired_at, "sending it without an end date revived the fact"

    store(fact(), status=404, project="gone")
    store({**stripe, "fact": "taken"}, status=409, project="p2")
    for bad in (
        [], [fact()] * 2, [fact() for _ in range(101)], [fact(id="7")], [fact(subject="  ")],
        [fact(id=str(uuid.uuid4()).upper())], [fact(valid_at="2026-01-01T00:00:00")],
        [fact(valid_at=None)], [fact(relation="r" * 2001)],
    ):
        store(*bad, status=422)
    G.embedder_down = True
    writes, lost = G.writes, fact("never stored")
    store(lost, status=503)
    G.embedder_down = False
    assert G.writes == writes and lost["id"] not in G.edge_map
    G.driver.transaction, working = None, G.driver.transaction
    store(lost, status=500)
    G.driver.transaction = working
    print("ok: POST /facts answers 200, 404, 409, 422 and 503 as documented")
    return {"stripe": stripe, "adyen": adyen}


def check_where_facts_come_from() -> None:
    """The session and the source of a fact can come later than the fact."""
    def told(f: dict, **kw) -> tuple:
        state = store({**f, **kw})["facts"][0]["state"]
        episode = facts_service.episode_id(f["id"])
        return state, G.episode_map[episode].name, G.sessions.get(episode, set())

    f = fact("checkout retries twice", object="Payments", source="kode")
    assert told(f) == ("stored", "Fact from kode (by admin)", set())
    embedded = G.embedded
    assert told(f, session_id="s-1") == ("updated", "Fact from kode (by admin)", {"s-1"})
    assert told(f, session_id="s-1")[0] == "unchanged"
    assert told(f, session_id="s-1", source="mcp") == ("updated", "Fact from mcp (by admin)", {"s-1"})
    # What is not said says nothing, as with the end date.
    assert told(f, source=None)[0] == "unchanged"
    assert told(f, source=None, session_id="s-2") == (
        "updated", "Fact from mcp (by admin)", {"s-1", "s-2"})
    assert G.embedded == embedded, "nothing here needs the embedder"
    G.episode_map.pop(facts_service.episode_id(f["id"]))
    assert store({**f, "session_id": "s-3"})["facts"][0]["state"] == "unchanged", (
        "an episode that somebody deleted came back")
    call("DELETE", f"/edges/{f['id']}", 200)
    print("ok: a session or a source that comes later is taken, and one that is left out stays")


def check_history() -> None:
    """GET /projects/{id}/changes can be read to its end."""
    old = [fact(f"rule {n}", object=f"Rule {n}", invalid_at=T2) for n in range(7)]
    call("POST", "/projects", 201, json={"id": "history"})
    store(*old, project="history")
    seen, offset = [], 0
    while True:
        page = call("GET", f"/projects/history/changes?limit=3&offset={offset}", 200)
        assert page["total"] == 7, page["total"]
        seen += [c["uuid"] for c in page["changes"]]
        if not page["has_more"]:
            break
        offset += 3
    assert len(seen) == 7 and set(seen) == {f["id"] for f in old}, seen
    beyond = call("GET", "/projects/history/changes?offset=50", 200)
    assert (beyond["total"], beyond["changes"], beyond["has_more"]) == (7, [], False), beyond
    print("ok: the history says how much there is, and all of it can be read")


def check_mirror(instance: str, facts: dict) -> None:
    fields = {"uuid", "group_id", "name", "fact", "source", "target", "source_uuid", "target_uuid",
              "episodes", "created_at", "valid_at", "invalid_at", "expired_at"}
    snap = call("GET", "/projects/p1/facts/snapshot", 200)
    assert snap["instance"] == instance and snap["feed_after"] > 0
    by_id = {f["uuid"]: f for f in snap["facts"]}
    assert by_id.keys() == {facts["stripe"]["id"], facts["adyen"]["id"]}
    assert all(f.keys() == fields for f in snap["facts"]), snap["facts"][0].keys()
    assert by_id[facts["adyen"]["id"]]["target"] == "Adyen"

    new = fact("checkout takes PayPal", object="PayPal", supersedes=[facts["adyen"]["id"], "x"])
    store(new)
    feed = call("GET", f"/projects/p1/facts/feed?after={snap['feed_after']}", 200)
    assert feed["instance"] == instance
    assert {(c["op"], c["uuid"]) for c in feed["changes"]} == {
        ("upsert", new["id"]), ("upsert", facts["adyen"]["id"])}, feed
    old = next(c["fact"] for c in feed["changes"] if c["uuid"] == facts["adyen"]["id"])
    assert datetime.fromisoformat(old["invalid_at"]) == datetime.fromisoformat(T1)
    assert old["expired_at"]
    print("ok: snapshot and feed carry the database id, and a superseded fact arrives as ended")

    # As after a server that died before it told anybody: the client sends the fact again.
    assert store(new)["facts"][0]["state"] == "unchanged"
    again = call("GET", f"/projects/p1/facts/feed?after={feed['next_after']}", 200)
    assert new["id"] in {c["uuid"] for c in again["changes"]}, again
    print("ok: a fact that is sent again is announced again")

    at = again["next_after"]
    same = call("GET", f"/projects/p1/facts/feed?after={at}", 200)
    assert same["next_after"] == at and not same["changes"], same
    ahead = call("GET", f"/projects/p1/facts/feed?after={at + 500}", 200)
    assert ahead["next_after"] == at and not ahead["changes"], ahead
    print("ok: a position beyond the log, as after a restored backup, is answered with a lower one")


def check_edges() -> None:
    call("POST", "/edges/nope/invalidate", 404)
    call("DELETE", "/edges/nope", 404)
    call("GET", "/edges/nope/lineage", 404)
    keep = fact("checkout logs in JSON", object="JSON")
    store(keep)
    first = call("POST", f"/edges/{keep['id']}/invalidate", 200)
    body = call("POST", f"/edges/{keep['id']}/invalidate", 200, json={"reason": "moved to logfmt"})
    assert body["edge"]["reason"] == "moved to logfmt" and body["edge"]["expired_at"]
    assert G.invalidated == [None, "moved to logfmt"]
    assert body["edge"]["invalid_at"] == first["edge"]["invalid_at"], "it ended when it first did"
    assert call("GET", f"/edges/{keep['id']}/lineage", 200)["episodes"][0]["content"] == keep["fact"]
    call("DELETE", f"/edges/{keep['id']}", 200)
    call("DELETE", f"/edges/{keep['id']}", 404)
    print("ok: a missing edge is 404 on every route, and an invalidation may give a reason")


def check_search(facts: dict) -> None:
    asked, reranked, methods = [], [], []

    async def fake_search(_clients, _query, group_ids, config, search_filter, query_vector=None):
        asked.append((group_ids, config.limit, search_filter, query_vector))
        methods.append([m.value for m in config.edge_config.search_methods])
        # The database applies the filter; this stand-in knows only the one under test.
        edges = [e for e in G.edge_map.values()
                 if e.group_id in group_ids and not (search_filter.expired_at and e.expired_at)]
        return SearchResults(edges=edges[:config.limit])

    async def fake_rerank(_query, edges):
        reranked.append(len(edges))
        return edges

    memory_routes.graphiti_search = fake_search
    memory_routes.reranker.rerank_memory_edges = fake_rerank
    live = fact("checkout takes cards through Klarna", object="Klarna")
    store(live)

    def search(**kw):
        return call("POST", "/memory/search", 200,
                    json={"project_id": "p1", "query": "which card provider", **kw})

    embedded = G.embedded
    body = search()
    assert G.embedded == embedded + 1, "the question was embedded more than once"
    assert body.keys() == {"status", "best_first", "search_type", "context", "raw_edges"}, body.keys()
    assert facts["stripe"]["id"] in {e["uuid"] for e in body["raw_edges"]}, "the default changed"
    assert reranked == [len(body["raw_edges"])]
    hit = next(e for e in body["raw_edges"] if e["uuid"] == live["id"])
    assert (hit["source"], hit["name"], hit["target"], hit["fact"]) == (
        "checkout", "uses", "Klarna", live["fact"]), hit
    assert {"valid_at", "invalid_at", "expired_at"} <= hit.keys()
    assert hit["score"] == 1.0, hit["score"]
    assert not any(e["sure"] for e in body["raw_edges"]), "which card provider could be any"
    first = search(current_only=True)["raw_edges"][0]
    for kind, key in (("edges", "raw_edges"), ("hybrid", "edges")):
        named = search(query=first["fact"], search_type=kind, current_only=True)[key]
        assert [e["sure"] for e in named] == [True] + [False] * (len(named) - 1), "one at most"

    now_true = search(current_only=True, min_score=0.9, num_results=5)
    assert {e["uuid"] for e in now_true["raw_edges"]} == {live["id"]}, now_true
    assert now_true["context"] == [live["fact"]] and asked[-1][1] == 5
    assert len(reranked) == 1, "current_only must not wait for a reranker"
    hybrid = search(search_type="hybrid", current_only=True)
    assert hybrid["edges"][0]["contributed_by"] == ["admin"] and "score" in hybrid["edges"][0]
    assert hybrid["best_first"] is True, "a client that does not hear it sorts by score"
    call("POST", "/memory/search", 422, json={"project_id": "p1", "query": "x", "min_score": 2})
    print("ok: search names both ends and scores each fact; current_only and min_score filter")

    # The MCP tool, over the same routes.
    real = httpx.AsyncClient
    mcp_server.ZEP_API_KEY, mcp_server.ZEP_PROJECT_ID = "good-key", "p1"
    mcp_server.ZEP_API_URL = "http://app"
    mcp_server.httpx.AsyncClient = lambda **kw: real(transport=httpx.ASGITransport(app=api), **kw)
    try:
        for kind in ("hybrid", "edges"):
            text = asyncio.run(mcp_server.search_memory("card provider", search_type=kind))
            assert live["fact"] in text and facts["stripe"]["fact"] not in text, text
            text = asyncio.run(mcp_server.search_memory(
                "card provider", search_type=kind, include_expired=True))
            assert (f"{facts['stripe']['fact']} (true since 2026-01-01, no longer true since "
                    "2026-03-01)") in text, text
            assert live["fact"] + " (" not in text, text
    finally:
        mcp_server.httpx.AsyncClient = real
    print("ok: search_memory leaves out expired facts, or shows them with their dates")

    G.embedder_down = True
    body = search(current_only=True)
    assert body["words_only"] is True and methods[-1] == ["bm25"], (body.keys(), methods[-1])
    hit = next(e for e in body["raw_edges"] if e["uuid"] == live["id"])
    assert hit["score"] is None, "no score can be told without the embedder"
    assert search(search_type="hybrid")["words_only"] is True
    call("POST", "/memory/search", 503,
         json={"project_id": "p1", "query": "which card provider", "min_score": 0.5})
    context = call("POST", "/memory/context", 200, json={"project_id": "p1", "query": "cards"})
    assert context["words_only"] is True and live["fact"] in context["context"], context
    ask = {"project_id": "p1", "query": "nothing is like this", "recent": 50}
    begun = call("POST", "/memory/context", 200, json=ask)["context"]
    held = [e for e in G.edge_map.values() if e.group_id == "p1" and not e.expired_at]
    held = [e.fact for e in sorted(held, key=lambda e: e.created_at, reverse=True)]
    told = [f["fact"] for f in json.loads(begun.split("<FACTS>")[1].split("</FACTS>")[0])]
    assert held and told[:len(held)] == held, (held, told)
    assert len(told) == len(set(told)), told
    G.embedder_down = False
    assert methods[0] == ["bm25", "cosine_similarity"], methods[0]
    assert "words_only" not in search(), "said although the embedder works"
    print("ok: without the embedder a search goes on by words, and says so")


def check_sign_in() -> None:
    """The login of the environment is the only one, and a guess costs an attempt."""
    client = TestClient(api)

    def restart(name: str, password: str) -> None:
        settings.admin_username, settings.admin_password = name, password
        db = SessionLocal()
        seed_defaults(db)
        db.close()

    def sign_in(name: str, password: str, via: TestClient = client, **headers: str):
        return via.post("/auth/login", json={"username": name, "password": password}, headers=headers)

    def works(token: str) -> bool:
        return client.get("/projects", headers={"Authorization": f"Bearer {token}"}).status_code == 200

    before = settings.admin_username, settings.admin_password
    restart("owner", "first-password")
    session = sign_in("owner", "first-password").json()["access_token"]
    assert works(session)
    restart("owner", "second-password")
    assert not works(session), "a session outlives the password it was opened with"
    # Signing out ends that session and no other, not even one that began in the same second.
    session, other = (sign_in("owner", "second-password").json()["access_token"] for _ in range(2))
    leave = client.post("/auth/logout", headers={"Authorization": f"Bearer {other}"})
    assert leave.status_code == 204, leave.text
    # The last letter of a signature can be another one that means the same.
    twins = [other[:-1] + c for c in "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_"]
    assert not any(works(t) for t in twins), "a token works after its session was signed out"
    assert works(session), "signing out ended another session"
    assert client.post("/auth/logout", headers={"Authorization": f"Bearer {other}"}).status_code == 401
    assert client.post("/auth/logout", headers=AUTH).status_code == 401, "a key is no session"
    before_ids = {"sub": "owner", "pw": password_mark(SessionLocal().query(DBUser).filter_by(username="owner").one())}
    old = create_access_token(before_ids)  # as the version before made it
    assert works(old)
    client.post("/auth/logout", headers={"Authorization": f"Bearer {old}"})
    assert not works(old) and works(session)
    print("ok: signing out ends that session on the server")
    restart("other", "third-password")
    assert sign_in("owner", "second-password").status_code == 401, "the old login still works"
    assert not works(session)
    assert call("GET", "/projects", 200), "the keys of agents stay"
    print("ok: a new login or password ends the old one, and keeps the API keys")

    # Behind a proxy, which adds the address it sees to what the client has written.
    proxied = TestClient(ProxyHeadersMiddleware(api, trusted_hosts=settings.forwarded_allow_ips), client=("10.0.0.7", 1))
    answers = [
        sign_in("other", "guess", proxied, **{"X-Forwarded-For": f"203.0.113.{n}, 198.51.100.9"}).status_code
        for n in range(settings.login_max_attempts + 1)
    ]
    assert answers[-1] == 429 and answers[0] == 401, answers
    assert sign_in("other", "third-password", proxied, **{"X-Forwarded-For": "198.51.100.10"}).status_code == 200
    behind_nat = [
        sign_in("other", "guess", proxied, **{"X-Forwarded-For": f"203.0.{n}.9"}).status_code
        for n in range(settings.login_max_attempts * 10)
    ]
    assert 429 in behind_nat, "a client behind a gateway makes up an address for each guess"
    print("ok: an address that the client makes up does not get round the limit")
    restart(*before)


def main() -> None:
    init_db()
    db = SessionLocal()
    seed_defaults(db)
    db.add_all([DBProject(id="p1", name="p1"),
                DBAPIKey(hashed_key=hash_api_key("good-key"), prefix="g", name="g", user_id=1)])
    db.commit()
    db.close()
    api.state.graphiti = G

    instance = check_projects()
    check_messages_and_jobs()
    facts = check_facts(instance)
    check_where_facts_come_from()
    check_history()
    check_mirror(instance, facts)
    check_edges()
    check_search(facts)
    check_sign_in()
    print("\ntest_contract OK")


if __name__ == "__main__":
    main()
