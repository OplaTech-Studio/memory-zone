"""A community rebuild against a real Neo4j 5.26+. Skipped unless MZ_NEO4J_TEST_URI is set.

    MZ_NEO4J_TEST_URI=bolt://localhost:7688 MZ_NEO4J_TEST_PASSWORD=... python -m app.test_communities_neo4j

Two projects with random ids, removed at the end. The model is a stand-in that gives no names,
the embedder refuses an empty text as providers do.
"""

import asyncio
import os
import sys
import uuid

URI = os.environ.get("MZ_NEO4J_TEST_URI", "")
if not URI:
    print("test_communities_neo4j: skipped (set MZ_NEO4J_TEST_URI to run against a disposable Neo4j)")
    sys.exit(0)

os.environ.setdefault("NEO4J_PASSWORD", "x")
os.environ.setdefault("ADMIN_PASSWORD", "x")
os.environ.setdefault("JWT_SECRET_KEY", "t" * 32)
os.environ["GRAPHITI_TELEMETRY_ENABLED"] = "false"

from types import SimpleNamespace  # noqa: E402

from graphiti_core.driver.neo4j_driver import Neo4jDriver  # noqa: E402

from app.services.communities import rebuild_communities  # noqa: E402
from app.services.graphiti_service import patch_label_propagation  # noqa: E402

P1, P2 = (f"communities-{uuid.uuid4().hex[:12]}" for _ in range(2))


class Model:
    fail = False

    async def generate_response(self, messages, **kw):
        if self.fail:
            raise RuntimeError("the provider is away")
        return {"summary": "what they have in common", "description": ""}


class Embedder:
    async def create(self, input_data):
        assert all(text.strip() for text in input_data), "providers refuse an empty text"
        return [0.1] * 8


async def main() -> None:
    patch_label_propagation()
    driver = Neo4jDriver(URI, "neo4j", os.environ.get("MZ_NEO4J_TEST_PASSWORD", ""))
    model = Model()
    graphiti = SimpleNamespace(driver=driver, llm_client=model, embedder=Embedder())

    async def communities(group: str) -> dict[str, tuple[str, int]]:
        records, _, _ = await driver.execute_query(
            "MATCH (c:Community {group_id: $g}) OPTIONAL MATCH (c)-[:HAS_MEMBER]->(n:Entity) "
            "RETURN c.uuid AS uuid, c.name AS name, count(n) AS members", g=group)
        return {r["uuid"]: (r["name"], r["members"]) for r in records}

    try:
        for group in (P1, P2):
            await driver.execute_query(
                """
                UNWIND ['Checkout', 'Stripe', 'Refund', 'Alone'] AS name
                CREATE (:Entity {uuid: $g + name, name: name, group_id: $g, summary: '',
                                 labels: ['Entity'], created_at: datetime()})
                WITH count(*) AS _
                UNWIND [['Checkout', 'Stripe'], ['Stripe', 'Refund'], ['Refund', 'Checkout']] AS pair
                MATCH (a:Entity {uuid: $g + pair[0]}), (b:Entity {uuid: $g + pair[1]})
                CREATE (a)-[:RELATES_TO {uuid: $g + pair[0] + pair[1], group_id: $g,
                        fact: pair[0] + ' works with ' + pair[1]}]->(b)
                """, g=group)
        assert await rebuild_communities(graphiti, [P1]) == 1
        assert await rebuild_communities(graphiti, [P2]) == 1
        first, other = await communities(P1), await communities(P2)
        assert [m for _, m in first.values()] == [3] and all(n for n, _ in first.values()), first
        print("1 OK  three related entities make one community with a name, the fourth stays out")

        assert await rebuild_communities(graphiti, [P1]) == 1
        second = await communities(P1)
        assert len(second) == 1 and not second.keys() & first.keys(), second
        assert await communities(P2) == other, "another project lost its communities"
        print("2 OK  a second rebuild replaces those of its project and no others")

        model.fail = True
        try:
            await rebuild_communities(graphiti, [P1])
        except RuntimeError:
            pass
        else:
            raise AssertionError("the failure of the model was swallowed")
        assert await communities(P1) == second
        print("3 OK  a rebuild that fails leaves what was there")
    finally:
        await driver.execute_query("MATCH (n) WHERE n.group_id IN $g DETACH DELETE n", g=[P1, P2])
        await driver.close()
    print("test_communities_neo4j: OK")


if __name__ == "__main__":
    asyncio.run(main())
