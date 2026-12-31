"""POST /facts and the search over its facts against a real Neo4j 5.26+. Skipped unless
MZ_NEO4J_TEST_URI is set.

    MZ_NEO4J_TEST_URI=bolt://localhost:7688 MZ_NEO4J_TEST_PASSWORD=... python -m app.test_facts_neo4j

Runs the app in process with graphiti's real driver, an embedder that hashes words, and an LLM
client that fails the test when it is called. Everything it writes belongs to projects with a
random id, and is removed at the end.
"""

import asyncio
import hashlib
import math
import os
import sys
import tempfile
import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

URI = os.environ.get("MZ_NEO4J_TEST_URI", "")
if not URI:
    print("test_facts_neo4j: skipped (set MZ_NEO4J_TEST_URI to run against a disposable Neo4j)")
    sys.exit(0)

os.environ.setdefault("NEO4J_PASSWORD", "x")
os.environ.setdefault("ADMIN_PASSWORD", "x")
os.environ.setdefault("JWT_SECRET_KEY", "t" * 32)
os.environ["DATABASE_URL"] = f"sqlite:///{os.path.join(tempfile.mkdtemp(), 'facts.db')}"
# graphiti reports to its makers from the constructor unless told not to.
os.environ["GRAPHITI_TELEMETRY_ENABLED"] = "false"

import httpx  # noqa: E402
from graphiti_core import Graphiti  # noqa: E402
from graphiti_core.cross_encoder.client import CrossEncoderClient  # noqa: E402
from graphiti_core.embedder.client import EmbedderClient  # noqa: E402
from graphiti_core.llm_client.client import LLMClient  # noqa: E402
from graphiti_core.nodes import EpisodeType, EpisodicNode  # noqa: E402

from app.auth import hash_api_key  # noqa: E402
from app.groups import register_group  # noqa: E402
from app.main import api, seed_defaults  # noqa: E402
from app.models.database import DBAPIKey, DBIngestionJob, DBProject, SessionLocal, init_db  # noqa: E402
from app.routes import memory as memory_routes  # noqa: E402
from app.services import code_graph  # noqa: E402
from app.services.facts import episode_id  # noqa: E402
from app.services.memory_service import ingest_and_auto_process, load_progress  # noqa: E402
from app.services.search_words import create_folded_indexes, patch_word_search  # noqa: E402

P1, P2 = (f"facts-{uuid.uuid4().hex[:12]}" for _ in range(2))
DIM = 64
T1 = "2026-01-01T00:00:00+00:00"
T2 = "2026-03-01T10:00:00.123456+00:00"
T3 = "2026-05-01T00:00:00+00:00"


class Embedder(EmbedderClient):
    down = False
    meanwhile = None  # what happens once while it works

    def __init__(self) -> None:
        self.requests: list[list[str]] = []

    def vector(self, text):
        v = [0.0] * DIM
        for word in text.lower().split():
            v[int(hashlib.sha256(word.encode()).hexdigest(), 16) % DIM] += 1.0
        norm = math.sqrt(sum(x * x for x in v)) or 1.0
        return [x / norm for x in v]

    async def create(self, input_data):
        return (await self.create_batch(input_data))[0]

    async def create_batch(self, input_data_list):
        if self.down:
            raise ConnectionError("embedder is away")
        self.requests.append(list(input_data_list))
        if self.meanwhile:
            happens, self.meanwhile = self.meanwhile, None
            await happens()
        return [self.vector(t) for t in input_data_list]


class NoLLM(LLMClient):
    async def _generate_response(self, *a, **k):
        raise AssertionError("the LLM was called")


class NoReranker(CrossEncoderClient):
    async def rank(self, *a, **k):
        raise AssertionError("the reranker was called")


def fact(subject, relation, obj, sentence, valid_at=T1, **kw):
    return {"id": str(uuid.uuid4()), "subject": subject, "relation": relation, "object": obj,
            "fact": sentence, "valid_at": valid_at, "invalid_at": None, **kw}


async def main() -> None:
    init_db()
    db = SessionLocal()
    seed_defaults(db)
    db.add_all([DBProject(id=P1, name=P1), DBProject(id=P2, name=P2),
                DBAPIKey(hashed_key=hash_api_key("k"), prefix="k", name="k", user_id=1)])
    db.commit()
    db.close()

    emb = Embedder()
    g = Graphiti(URI, os.environ.get("MZ_NEO4J_TEST_USER", "neo4j"),
                 os.environ.get("MZ_NEO4J_TEST_PASSWORD", ""),
                 llm_client=NoLLM(None), embedder=emb, cross_encoder=NoReranker())
    patch_word_search()
    await g.build_indices_and_constraints()
    await create_folded_indexes(g.driver)
    await create_folded_indexes(g.driver)  # the second start of a server finds them
    api.state.graphiti = g
    client = httpx.AsyncClient(transport=httpx.ASGITransport(app=api), base_url="http://t",
                               headers={"Authorization": "Bearer k"})

    async def store(*facts, project=P1, status=200):
        r = await client.post("/facts", json={"project_id": project, "facts": list(facts)})
        assert r.status_code == status, (r.status_code, r.text)
        return [f["state"] for f in r.json()["facts"]] if status == 200 else r.json()

    async def snapshot(project=P1):
        r = await client.get(f"/projects/{project}/facts/snapshot")
        return {f["uuid"]: f for f in r.json()["facts"]}

    async def feed(after=0):
        return (await client.get(f"/projects/{P1}/facts/feed?after={after}")).json()

    async def count(query, **kw):
        return (await g.driver.execute_query(query, **kw)).records[0][0]

    try:
        stripe = fact("Checkout", "uses", "Stripe", "Checkout charges cards through Stripe",
                      session_id="session-1", source="kode")
        retry = fact(" checkout ", "retries", "Payment calls", "checkout retries payment calls twice")
        assert await store(stripe, retry) == ["stored", "stored"]
        assert len(emb.requests) == 1, "the batch was embedded in more than one request"
        snap = await snapshot()
        assert set(snap) == {stripe["id"], retry["id"]}, "the edge does not carry the client's id"
        got = snap[stripe["id"]]
        assert (got["source"], got["name"], got["target"], got["fact"], got["valid_at"]) == (
            "Checkout", "uses", "Stripe", stripe["fact"], T1), got
        assert got["invalid_at"] is None and got["expired_at"] is None
        assert snap[retry["id"]]["source_uuid"] == got["source_uuid"], "entity made twice"
        assert await count("MATCH (n:Entity {group_id: $g}) WHERE n.name_embedding IS NOT NULL "
                           "RETURN count(n)", g=P1) == 3
        print("1 OK  triples become edges with the client's ids, one entity per name, one request")

        lineage = (await client.get(f"/edges/{stripe['id']}/lineage")).json()
        assert [e["content"] for e in lineage["episodes"]] == [stripe["fact"]], lineage
        assert "kode" in lineage["episodes"][0]["name"]
        sagas = (await client.get(f"/projects/{P1}/sagas")).json()["sagas"]
        assert [(s["name"], s["episodes_linked"]) for s in sagas] == [("session-1", 1)], sagas
        print("2 OK  each fact has an episode, and its session is a thread")

        body = await feed()
        assert {(c["op"], c["uuid"]) for c in body["changes"]} == {
            ("upsert", stripe["id"]), ("upsert", retry["id"])}
        emb.requests.clear()
        assert await store(stripe, retry) == ["unchanged", "unchanged"]
        # The client sends again what it got no answer for, so the machines are told again too.
        again = (await feed(body["next_after"]))["changes"]
        assert not emb.requests and {c["uuid"] for c in again} == {stripe["id"], retry["id"]}
        print("3 OK  the same batch again changes nothing and embeds nothing, and is told again")

        reworded = {**stripe, "fact": "Checkout charges every card through Stripe"}
        assert await store(reworded) == ["updated"]
        ended = {**reworded, "invalid_at": T2}
        emb.requests.clear()
        assert await store(ended) == ["updated"] and not emb.requests
        got = (await snapshot())[stripe["id"]]
        assert got["fact"] == reworded["fact"] and got["invalid_at"] == T2 and got["expired_at"]
        assert await store(reworded) == ["unchanged"], "a missing end date revived the fact"
        assert (await snapshot())[stripe["id"]]["invalid_at"] == T2
        moved = {**retry, "object": "Refunds"}
        assert await store(moved) == ["updated"]
        assert (await snapshot())[retry["id"]]["target"] == "Refunds"
        assert await count("MATCH ()-[e:RELATES_TO {uuid: $u}]->() RETURN count(e)",
                           u=retry["id"]) == 1
        assert await count("MATCH (:Episodic)-[m:MENTIONS]->"
                           "(n {name: 'Payment calls', group_id: $g}) RETURN count(m)", g=P1) == 0
        print("4 OK  text, end date and endpoints can be updated; no end date revives nothing")

        adyen = fact("checkout", "uses", "Adyen", "Checkout charges cards through Adyen", T3)
        paypal = fact("checkout", "offers", "PayPal", "Checkout offers PayPal", T1)
        await store(paypal)
        await store(fact("other", "is", "elsewhere", "Another project's fact"), project=P2)
        foreign = next(iter(await snapshot(P2)))
        before = (await feed())["next_after"]
        adyen["supersedes"] = [paypal["id"], stripe["id"], foreign, "no-such-id"]
        assert await store(adyen) == ["stored"]
        snap = await snapshot()
        assert snap[paypal["id"]]["invalid_at"] == T3 and snap[paypal["id"]]["expired_at"]
        assert snap[stripe["id"]]["invalid_at"] == T2, "a fact that had ended was ended again"
        assert (await snapshot(P2))[foreign]["expired_at"] is None, "reached into another project"
        ended = {adyen["id"], paypal["id"], stripe["id"]}
        assert {c["uuid"] for c in (await feed(before))["changes"]} == ended
        # The server died before it wrote that down, so the client sends the fact again.
        before = (await feed())["next_after"]
        assert await store(adyen) == ["unchanged"]
        assert {c["uuid"] for c in (await feed(before))["changes"]} == ended
        assert (await snapshot())[paypal["id"]]["invalid_at"] == T3
        print("5 OK  supersedes ends facts of this project only, and the feed says so")

        await store({**adyen, "id": foreign}, project=P1, status=409)
        emb.down = True
        lost = fact("a", "b", "c", "never stored")
        body = await store(lost, {**adyen, "fact": "changed"}, status=503)
        assert "embedder is away" in body["detail"], body
        snap = await snapshot()
        assert lost["id"] not in snap and snap[adyen["id"]]["fact"] == adyen["fact"]
        assert await store({**adyen, "invalid_at": "2199-01-01T00:00:00Z"}) == ["updated"]
        assert (await snapshot())[adyen["id"]]["expired_at"] is None, "a future end is not the end"
        emb.down = False
        print("6 OK  409 for another project's id; 503 stores nothing; ending needs no embedder")

        async def search(query, **kw):
            r = await client.post("/memory/search", json={"project_id": P1, "query": query, **kw})
            assert r.status_code == 200, r.text
            return r.json()

        def cosine(a, b):
            return sum(x * y for x, y in zip(emb.vector(a), emb.vector(b)))

        # The full-text index follows the write within moments, not at once.
        for _ in range(20):
            found = await g.driver.execute_query(
                "CALL db.index.fulltext.queryRelationships('edge_name_and_fact', 'adyen') "
                "YIELD relationship RETURN count(*) AS n")
            if found.records[0]["n"]:
                break
            await asyncio.sleep(0.5)

        question = "Checkout charges cards"
        for kind, key in (("edges", "raw_edges"), ("hybrid", "edges")):
            emb.requests.clear()
            hits = {e["uuid"]: e for e in (await search(question, search_type=kind))[key]}
            assert len(emb.requests) == 1, "the question was embedded more than once"
            assert {stripe["id"], adyen["id"]} <= set(hits), "the default leaves out history"
            hit = hits[adyen["id"]]
            assert (hit["source"], hit["name"], hit["target"], hit["fact"], hit["valid_at"][:10]) == (
                "Checkout", "uses", "Adyen", adyen["fact"], T3[:10]), hit
            assert abs(hit["score"] - cosine(question, adyen["fact"])) < 0.001, hit["score"]
            now_true = {e["uuid"] for e in
                        (await search(question, search_type=kind, current_only=True))[key]}
            assert adyen["id"] in now_true and not now_true & {stripe["id"], paypal["id"]}, now_true
        assert (await search("weather", min_score=0.5))["raw_edges"] == []
        near = await search(question, min_score=0.5)
        assert near["raw_edges"] and all(e["score"] >= 0.5 for e in near["raw_edges"])
        assert near["context"] == [e["fact"] for e in near["raw_edges"]]
        assert (await search("  "))["raw_edges"] == []
        await g.driver.execute_query(
            "MATCH ()-[e:RELATES_TO {uuid: $u}]->() REMOVE e.fact_embedding", u=adyen["id"])
        hits = {e["uuid"]: e for e in (await search("adyen"))["raw_edges"]}
        assert hits[adyen["id"]]["score"] is None
        assert adyen["id"] not in {
            e["uuid"] for e in (await search("adyen", min_score=0))["raw_edges"]}
        print("7 OK  search returns names, dates and the cosine; current_only and min_score filter")

        related = await code_graph.find_related_facts(g, P1, ["Adyen"])
        assert adyen["id"] in {f["uuid"] for f in related}, related
        print("8 OK  the facts linked to a code symbol include them")

        # By words alone, over every kind of thing, in a project with an agent's own group.
        reviewer = f"{P1}__reviewer"
        register_group(P1, reviewer)
        await store(fact("Hàng đợi", "is", "fix_queue", "Hàng đợi lỗi nằm trong fix_queue"))
        await g.driver.execute_query(
            "CREATE (:Community {uuid: randomUUID(), group_id: $g, name: 'Hàng đợi và worker', "
            "summary: '', created_at: datetime(), name_embedding: $v}), "
            "(:Episodic {uuid: randomUUID(), group_id: $r, name: 'x', source: 'text', "
            "source_description: 'Added by developer: lan', content: 'Hàng đợi của reviewer', "
            "created_at: datetime(), valid_at: datetime(), entity_edges: []})",
            g=P1, r=reviewer, v=emb.vector("khác hẳn"))
        await asyncio.sleep(1)
        emb.down = True
        for question in ("hang doi", "hàng đợi"):
            body = await search(question, search_type="hybrid", current_only=True)
            assert body["words_only"] is True
            assert [e["target"] for e in body["edges"]] == ["fix_queue"], body["edges"]
            assert [n["name"] for n in body["nodes"]] == ["Hàng đợi"], body["nodes"]
            assert "embedding" not in str(body["nodes"][0]["attributes"]), "sent along for nothing"
            assert {e["group_id"] for e in body["episodes"]} == {P1, reviewer}, body["episodes"]
        r = await client.post("/memory/context", json={"project_id": P1, "query": "fixQueue"})
        assert r.status_code == 200 and "Hàng đợi lỗi" in r.json()["context"], r.text
        assert (await search("elsewhere"))["raw_edges"] == [], "found in another project"
        begun = {"project_id": P1, "query": "zzz", "recent": 1, "include_code": False}
        r = await client.post("/memory/context", json=begun)
        assert "Hàng đợi lỗi" in r.json()["context"], "not the newest fact at the start of a session"
        # What a conversation gave later does not push a stored fact out.
        await g.driver.execute_query(
            "MATCH (a:Entity {group_id: $g}) WITH a LIMIT 1 UNWIND range(1, 5) AS n "
            "CREATE (a)-[:RELATES_TO {uuid: 'talk-' + n, group_id: $g, name: 'X', fact: 'talk ' + n, episodes: [], "
            "created_at: datetime() + duration({seconds: n}), valid_at: datetime(), fact_embedding: $v}]->(a)",
            g=P1, v=emb.vector("talk"))
        newest = await memory_routes._newest_facts(g, [P1], 50)
        talk = [n for n, e in enumerate(newest) if e.uuid.startswith("talk-")]
        assert talk == list(range(len(newest) - 5, len(newest))) and talk[0] > 0, [e.fact for e in newest]
        assert newest[talk[0]].fact == "talk 5" and not any(e.expired_at for e in newest), newest
        stored = [e.created_at for e in newest[:talk[0]]]
        assert stored == sorted(stored, reverse=True), stored
        assert len(await memory_routes._newest_facts(g, [P1], 1)) == 1
        await g.driver.execute_query("MATCH ()-[e:RELATES_TO]->() WHERE e.uuid STARTS WITH 'talk-' DELETE e")
        emb.down = False
        body = await search("hang doi", search_type="hybrid")
        assert [c["name"] for c in body["communities"]] == ["Hàng đợi và worker"], body["communities"]
        print("9 OK  words find facts, entities, episodes and communities in all groups")

        for question in (
            'a AND NOT (b OR c) [1 TO 5] {x} "open ^2 ~3 *? \\', "/etc/passwd: x:0:0 && || !", "...", "___",
            '{"a.b":[1,2.5,"x_y"],"c-d":null}', "数据库 用 什么", "🙂 ?", "x" * 40_000, "x_" * 9_000,
            " ".join(f"a{n}.{n}.b.{n}.c.{n}.d" for n in range(2_000)),
            " ".join(f"some_{n}_long.name{n}OfThing_{n}" for n in range(2_000)),
            " ".join(f"từ{n} khác{n}" for n in range(5_000)),
        ):
            await search(question, search_type="hybrid")
        print("10 OK  no question is an error, whatever was pasted into it")

        # Two messages say the same, a third fact is only of the first. What the summaries of the
        # entities say goes with the facts.
        a, b, c = (str(uuid.uuid4()) for _ in range(3))
        shared, alone, rewritten = (str(uuid.uuid4()) for _ in range(3))
        first, second = (str(uuid.uuid4()) for _ in range(2))
        await g.driver.execute_query(
            "CREATE (a:Entity {uuid: $a, group_id: $g, name: 'Shop', labels: [], created_at: datetime(), "
            "  name_embedding: $v, summary: 'Shop runs on Go\nShop deploys on AWS'}), "
            "(b:Entity {uuid: $b, group_id: $g, name: 'Go', labels: [], created_at: datetime(), "
            "  name_embedding: $v, summary: 'Shop runs on Go'}), "
            "(c:Entity {uuid: $c, group_id: $g, name: 'AWS', labels: [], created_at: datetime(), "
            "  name_embedding: $v, summary: 'What the model made of the deployment'}), "
            "(e1:Episodic {uuid: $first, group_id: $g, name: '1', source: 'text', source_description: '', "
            "  content: 'x', created_at: datetime(), valid_at: datetime(), entity_edges: [$shared, $alone]}), "
            "(e2:Episodic {uuid: $second, group_id: $g, name: '2', source: 'text', source_description: '', "
            "  content: 'x', created_at: datetime(), valid_at: datetime(), entity_edges: [$shared]}), "
            "(e3:Episodic {uuid: randomUUID(), group_id: $g, name: '3', source: 'text', source_description: '', "
            "  content: 'x', created_at: datetime(), valid_at: datetime(), entity_edges: [$rewritten]}), "
            "(a)-[:RELATES_TO {uuid: $shared, group_id: $g, name: 'RUNS_ON', fact: 'Shop runs on Go', "
            "  episodes: [$first, $second, 'gone long ago'], created_at: datetime(), valid_at: datetime(), fact_embedding: $v}]->(b), "
            "(a)-[:RELATES_TO {uuid: $alone, group_id: $g, name: 'DEPLOYS_ON', fact: 'Shop deploys on AWS', "
            "  episodes: [$first], created_at: datetime(), valid_at: datetime(), fact_embedding: $v}]->(c), "
            "(a)-[:RELATES_TO {uuid: $rewritten, group_id: $g, name: 'PAYS', fact: 'Shop pays AWS monthly', "
            "  episodes: [], created_at: datetime(), valid_at: datetime(), fact_embedding: $v}]->(c) "
            "WITH a, b, c, e1, e2, e3 UNWIND [[e1, a], [e1, b], [e1, c], [e2, a], [e2, b], [e3, a], [e3, c]] AS m "
            "WITH m[0] AS e, m[1] AS n CREATE (e)-[:MENTIONS {uuid: randomUUID(), group_id: $g, created_at: datetime()}]->(n)",
            a=a, b=b, c=c, g=P1, v=emb.vector("shop"), first=first, second=second, shared=shared, alone=alone,
            rewritten=rewritten)

        async def graph() -> tuple[set[str], dict[str, str]]:
            edges = await g.driver.execute_query(
                "MATCH (:Entity {uuid: $a})-[e:RELATES_TO]->() RETURN e.uuid AS u", a=a)
            nodes = await g.driver.execute_query(
                "MATCH (n:Entity) WHERE n.uuid IN $u RETURN n.name AS n, n.summary AS s", u=[a, b, c])
            return {r["u"] for r in edges.records}, {r["n"]: r["s"] for r in nodes.records}

        r = await client.delete(f"/episodes/{first}")
        assert r.status_code == 200, r.text
        facts, says = await graph()
        assert facts == {shared, rewritten}, "a fact that another message says too went with the episode"
        assert says == {"Shop": "Shop runs on Go", "Go": "Shop runs on Go", "AWS": "Shop pays AWS monthly"}, says
        r = await client.post(f"/edges/{shared}/invalidate", json={})
        assert r.status_code == 200, r.text
        assert (await graph())[1] == {"Shop": "", "Go": "", "AWS": "Shop pays AWS monthly"}, await graph()
        r = await client.delete(f"/episodes/{second}")
        assert r.status_code == 200 and (await graph())[0] == {rewritten}, "the last one that said it is gone"
        r = await client.delete(f"/edges/{rewritten}")
        assert r.status_code == 200 and (await graph())[1].get("AWS", "") == "", await graph()
        # A fact that was never in a summary takes nothing from it.
        told = await store(fact("Ledger", "rounds", "half even", "The ledger rounds half to even"))
        ledger = (await g.driver.execute_query(
            "MATCH (n:Entity {group_id: $g, name: 'Ledger'}) SET n.summary = 'Written by hand' RETURN n.uuid AS u", g=P1)).records[0]["u"]
        edge_id = (await g.driver.execute_query(
            "MATCH (:Entity {uuid: $u})-[e:RELATES_TO]->() RETURN e.uuid AS u", u=ledger)).records[0]["u"]
        assert (await client.delete(f"/edges/{edge_id}")).status_code == 200, told
        by_hand = await g.driver.execute_query("MATCH (n:Entity {uuid: $u}) RETURN n.summary AS s", u=ledger)
        assert by_hand.records[0]["s"] == "Written by hand", by_hand.records
        print("11 OK  a fact goes when nothing says it any more, and is told no longer")

        # A session and a source that come after the fact.
        async def origin(f) -> tuple[str, list[str]]:
            r = await g.driver.execute_query(
                "MATCH (e:Episodic {uuid: $u}) OPTIONAL MATCH (s:Saga)-[:HAS_EPISODE]->(e) "
                "RETURN e.name AS name, collect(s.name) AS sessions", u=episode_id(f["id"]))
            return r.records[0]["name"], sorted(r.records[0]["sessions"])

        late = fact("Ledger", "keeps", "cents", "The ledger keeps whole cents", source="kode")
        await store(late)
        emb.requests.clear()
        assert await store({**late, "session_id": "session-9"}) == ["updated"]
        assert await store({**late, "session_id": "session-9"}) == ["unchanged"]
        assert await origin(late) == ("Fact from kode (by admin)", ["session-9"]), await origin(late)
        assert await store({**late, "session_id": "session-9", "source": "mcp"}) == ["updated"]
        assert await origin(late) == ("Fact from mcp (by admin)", ["session-9"]), await origin(late)
        assert await store({**late, "source": None}) == ["unchanged"] and not emb.requests
        print("12 OK  a session or a source that comes after the fact is taken")

        # A community of two entities tells what the model made of them, until a fact is deleted.
        keeps = await g.driver.execute_query(
            "MATCH (a:Entity)-[e:RELATES_TO {uuid: $u}]->(b:Entity) "
            "CREATE (c:Community {uuid: randomUUID(), group_id: $g, name: 'Money', summary: 'In cents', "
            "created_at: datetime(), name_embedding: $v}), "
            "(c)-[:HAS_MEMBER {uuid: randomUUID(), group_id: $g, created_at: datetime()}]->(a), "
            "(c)-[:HAS_MEMBER {uuid: randomUUID(), group_id: $g, created_at: datetime()}]->(b), "
            "(:Community {uuid: randomUUID(), group_id: $g, name: 'Beside', summary: 'Stays', "
            "created_at: datetime(), name_embedding: $v}) RETURN c.uuid AS u",
            u=late["id"], g=P1, v=emb.vector("money"))
        assert len(keeps.records) == 1

        async def told_by_communities() -> dict[str, str]:
            r = await client.get(f"/projects/{P1}/communities")
            assert r.status_code == 200, r.text
            return {c["name"]: c["summary"] for c in r.json()["communities"] if c["name"] in ("Money", "Beside")}

        r = await client.post(f"/edges/{late['id']}/invalidate", json={})
        assert r.status_code == 200 and (await told_by_communities())["Money"] == "In cents"
        r = await client.delete(f"/episodes/{episode_id(late['id'])}")
        assert r.status_code == 200, r.text
        assert await told_by_communities() == {"Money": "", "Beside": "Stays"}, await told_by_communities()
        print("13 OK  a community does not go on telling a fact that was deleted")

        history = [(await client.get(f"/projects/{P1}/changes?limit=1&offset={n}")).json() for n in range(3)]
        assert [c["uuid"] for h in history for c in h["changes"]] == [paypal["id"], stripe["id"]], history
        assert [(h["total"], h["has_more"]) for h in history] == [(2, True), (2, False), (2, False)], history
        print("14 OK  the history of a project can be read page by page")

        now = datetime.now(timezone.utc)
        planned = fact("Ledger", "closes on", "Friday", "The ledger closes on Friday",
                       invalid_at=(now + timedelta(days=1)).isoformat())
        await store(planned)

        async def last_ended() -> dict:
            return (await client.get(f"/projects/{P1}/changes?limit=1")).json()["changes"][0]

        assert (await last_ended())["uuid"] != planned["id"], "it holds until tomorrow"
        # Tomorrow, as the server sees it.
        await g.driver.execute_query(
            "MATCH ()-[e:RELATES_TO {uuid: $u}]->() SET e.invalid_at = $at", u=planned["id"], at=now)
        ended = await last_ended()
        assert ended["uuid"] == planned["id"] and ended["superseded_at"] == ended["invalid_at"], ended
        # A client whose clock is ahead has ended a fact, and somebody ends it once more.
        ahead = fact("Ledger", "opens on", "Monday", "The ledger opens on Monday",
                     invalid_at=(now + timedelta(minutes=2)).isoformat())
        await store(ahead)
        r = await client.post(f"/edges/{ahead['id']}/invalidate", json={})
        assert r.status_code == 200, r.text
        assert (await snapshot())[ahead["id"]]["invalid_at"] == ahead["invalid_at"], "its end was moved"
        print("15 OK  a planned end is in the history when it has come, and an end stays where it is")

        one, other = "Hóa đơn điện tử", "Hoá đơn điện tử"
        await store(fact(one, "has", "a number", "Hóa đơn điện tử có mã số"))
        await store(fact(other, "has", "a date", "Hoá đơn điện tử có ngày lập"))
        assert await count("MATCH (n:Entity {group_id: $g}) WHERE n.name IN $n RETURN count(n)",
                           g=P1, n=[one, other]) == 1, "one invoice in two spellings became two"

        async def delete_ledger() -> None:
            found = await g.driver.execute_query(
                "MATCH (n:Entity {group_id: $g, name: 'Ledger'}) RETURN n.uuid AS u", g=P1)
            assert (await client.delete(f"/entities/{found.records[0]['u']}")).status_code == 200

        emb.meanwhile = delete_ledger
        kept = fact("Ledger", "is written in", "Go", "The ledger is written in Go")
        assert await store(kept) == ["stored"]
        assert (await snapshot()).get(kept["id"], {}).get("source") == "Ledger", (
            "a fact was called stored that is not there")
        print("16 OK  one entity for both spellings, and one that is deleted meanwhile is made again")

        # The server was killed when the graph had the message and the ledger did not yet.
        text, job = "The ledger is archived in S3", str(uuid.uuid4())
        sent = datetime.fromisoformat(datetime.now(timezone.utc).isoformat())
        await EpisodicNode(
            name="Message from admin", group_id=P1, source=EpisodeType.message, content=text,
            source_description="Added by developer: admin", created_at=now, valid_at=sent,
            entity_edges=[kept["id"]],
        ).save(g.driver)
        with SessionLocal.begin() as db:
            db.add(DBIngestionJob(id=job, status="running", attempts=2, group_id=P1))
        before = (await feed())["next_after"]

        async def ingest(message, started_before=True):
            await ingest_and_auto_process(
                g, P1, None, message, "chat", "admin", None, sent, job, started_before=started_before)

        await ingest(text)
        assert load_progress(job) == (1, [kept["id"]]), load_progress(job)
        assert await count("MATCH (e:Episodic {group_id: $g, content: $c}) RETURN count(e)", g=P1, c=text) == 1
        assert await count("MATCH (:Saga {name: 'chat', group_id: $g})-[:HAS_EPISODE]->(e:Episodic {content: $c}) "
                           "RETURN count(e)", g=P1, c=text) == 1
        assert [c["uuid"] for c in (await feed(before))["changes"]] == [kept["id"]]
        with SessionLocal.begin() as db:
            db.query(DBIngestionJob).filter_by(id=job).update({"parts_done": 0})
        try:
            await ingest("The ledger is archived in S3, twice")
            raise SystemExit("another message was taken for the one that is there")
        except AssertionError as e:
            assert "the LLM was called" in str(e), e
        print("17 OK  a message that a killed server had stored is not stored again")

        # A message contradicts what the model has told of an entity in its own words.
        rows = await g.driver.execute_query(
            "MATCH (a:Entity)-[e:RELATES_TO {uuid: $u}]->(b:Entity) SET a.summary = 'A ledger, in Golang', "
            "b.summary = 'What the ledger is made of', e.episodes = ['an earlier message'] RETURN a.uuid AS a", u=kept["id"])
        await store(fact("Ledger", "is written in", "Rust", "The ledger is written in Rust"))

        async def add_episode(**_kw):
            await g.driver.execute_query(
                "MATCH ()-[e:RELATES_TO {uuid: $u}]->() SET e.invalid_at = $t, e.expired_at = $t",
                u=kept["id"], t=datetime.now(timezone.utc))
            return SimpleNamespace(
                episode=SimpleNamespace(uuid="this message"),
                edges=await g.edges.entity.get_by_uuids([kept["id"]]))

        g.add_episode = add_episode
        try:
            await ingest("We moved the ledger to Rust", started_before=False)
        finally:
            del g.add_episode
        told = await count("MATCH (n:Entity {uuid: $u}) RETURN n.summary", u=rows.records[0]["a"])
        assert told == "The ledger is written in Rust", told
        print("18 OK  what a message contradicts is told no longer")
    finally:
        await g.driver.execute_query(
            "MATCH (n) WHERE n.group_id STARTS WITH $g OR n.group_id = $h DETACH DELETE n",
            g=P1, h=P2)
        await client.aclose()
        await g.close()
    print("test_facts_neo4j: OK")


if __name__ == "__main__":
    asyncio.run(main())
