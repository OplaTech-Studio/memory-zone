"""Self-check for the community patches. Run with: python -m app.test_clustering

The first property under test is termination, not clustering quality. graphiti 0.29.2's own
``label_propagation`` does not always terminate, and because it is synchronous Python called
from an async function, a run that does not terminate takes the entire event loop with it —
the ingest worker's heartbeat stops, its job deadline never fires, and the queue stops
draining. See ``patch_label_propagation`` for the full chain.

The others are those of ``services/communities.py``: a rebuild touches its own project only, a
failed one loses nothing, and entities without a summary or a model without a name do not end it.

Needs graphiti_core installed; it patches graphiti's module in place.
"""

import asyncio
import os
from types import SimpleNamespace

os.environ.setdefault("NEO4J_PASSWORD", "x")
os.environ.setdefault("ADMIN_PASSWORD", "x")
# Long enough to pass the startup validator; a short one now refuses to boot.
os.environ.setdefault("JWT_SECRET_KEY", "t" * 32)

from graphiti_core.nodes import EntityNode  # noqa: E402
from graphiti_core.utils.maintenance import community_operations as co  # noqa: E402
from graphiti_core.utils.maintenance.community_operations import Neighbor  # noqa: E402

from app.services.communities import rebuild_communities  # noqa: E402
from app.services.graphiti_service import patch_label_propagation  # noqa: E402


def _n(uuid: str, edges: int = 2) -> Neighbor:
    return Neighbor(node_uuid=uuid, edge_count=edges)


class _Driver:
    """Records the queries. The database it stands for has the facts it is given."""

    graph_operations_interface = None
    provider = None

    def __init__(self, facts: dict[str, list[str]]) -> None:
        self.facts = facts
        self.queries: list[tuple[str, dict]] = []

    async def execute_query(self, query: str, **params):
        self.queries.append((query, params))
        if "collect(DISTINCT e.fact)" in query:
            return [{"uuid": u, "facts": f} for u, f in self.facts.items()], None, None
        return [], None, None

    def deletes(self) -> list[tuple[str, dict]]:
        return [(q, p) for q, p in self.queries if "DELETE" in q]

    def saved(self) -> int:
        return sum("Community" in q and "MERGE" in q and "HAS_MEMBER" not in q for q, _ in self.queries)


class _Model:
    """Answers like a model that was given nothing to say when a summary is empty."""

    def __init__(self, fail: bool = False, name: str = "") -> None:
        self.fail = fail
        self.name = name
        self.asked: list[str] = []

    async def generate_response(self, messages, **kw):
        if self.fail:
            raise RuntimeError("the provider is away")
        self.asked.append(str(messages[-1].content))
        return {"summary": "what they have in common", "name": self.name}


class _Embedder:
    async def create(self, input_data):
        assert all(text.strip() for text in input_data), "providers refuse an empty text"
        return [0.0]


def check_rebuild() -> None:
    def entity(name: str, summary: str = "") -> EntityNode:
        return EntityNode(name=name, group_id="mine", summary=summary)

    a, b, alone = entity("refund"), entity("Stripe", "takes the payments"), entity("size guide")
    clusters = [[a, b], [alone]]

    async def get_community_clusters(driver, group_ids):
        assert group_ids == ["mine"]
        return clusters

    upstream, co.get_community_clusters = co.get_community_clusters, get_community_clusters
    try:
        driver, model = _Driver({a.uuid: ["Refunds are allowed within 14 days.", "Refunds go through Stripe."]}), _Model()
        graphiti = SimpleNamespace(driver=driver, llm_client=model, embedder=_Embedder())
        assert asyncio.run(rebuild_communities(graphiti, ["mine"])) == 1
        (query, params), = driver.deletes()
        assert "c.group_id IN $gids AND NOT c.uuid IN $new" in query and params["gids"] == ["mine"], query
        assert len(params["new"]) == 1 and driver.saved() == 1
        assert driver.queries[-1] == (query, params), "the old ones go last"
        print("1 OK  a rebuild replaces the communities of its own project only, the old ones last")
        assert "Refunds are allowed within 14 days." in model.asked[0], model.asked[0]
        print("1 OK  an entity without a summary is described by its facts")

        sentence = "This summary describes how the shop gives money back to its customers."
        for name, want in (("Refunds and payments.", "Refunds and payments"), (sentence, "refund")):
            driver = _Driver({a.uuid: ["Refunds go through Stripe."]})
            graphiti = SimpleNamespace(driver=driver, llm_client=_Model(name=name), embedder=_Embedder())
            asyncio.run(rebuild_communities(graphiti, ["mine"]))
            names = [p["name"] for q, p in driver.queries if "Community" in q and "name" in p]
            assert names == [want], names
        print("1 OK  a community has the name of its topic, or of its main entity")

        driver, model = _Driver({}), _Model(fail=True)
        graphiti = SimpleNamespace(driver=driver, llm_client=model, embedder=_Embedder())
        try:
            asyncio.run(rebuild_communities(graphiti, ["mine"]))
        except RuntimeError:
            pass
        else:
            raise AssertionError("the failure of the model was swallowed")
        assert not driver.deletes() and not driver.saved(), driver.queries
        print("1 OK  a rebuild that fails leaves the old communities")

        clusters[:] = [[alone]]
        driver = _Driver({})
        graphiti = SimpleNamespace(driver=driver, llm_client=_Model(), embedder=_Embedder())
        assert asyncio.run(rebuild_communities(graphiti, ["mine"])) == 0
        assert driver.deletes()[0][1]["new"] == [], "what is no community any more has to go"
        print("1 OK  an entity on its own is no community")
    finally:
        co.get_community_clusters = upstream


def main() -> None:
    upstream = co.label_propagation
    patch_label_propagation()
    assert co.label_propagation is not upstream, "the patch did not take"

    # The shape that stopped production: two entities related only to each other. Upstream
    # swaps their labels every round and never reports no_change.
    pair = co.label_propagation({"A": [_n("B")], "B": [_n("A")]})
    assert [sorted(c) for c in pair] == [["A", "B"]], pair
    print("1 OK  a mutually-related pair terminates and lands in one community")

    # Clustering must still be right, not merely finite — two disjoint triangles are two
    # communities. A patch that terminated by collapsing everything would pass the check above.
    triangles: dict[str, list[Neighbor]] = {}
    for a, b, c in (("A", "B", "C"), ("X", "Y", "Z")):
        triangles[a] = [_n(b), _n(c)]
        triangles[b] = [_n(a), _n(c)]
        triangles[c] = [_n(a), _n(b)]
    got = sorted(sorted(c) for c in co.label_propagation(triangles))
    assert got == [["A", "B", "C"], ["X", "Y", "Z"]], got
    print(f"1 OK  disjoint triangles stay separate: {got}")

    # An entity with no relationships keeps a community of its own rather than being dropped.
    isolated = sorted(sorted(c) for c in co.label_propagation({"A": [], "B": [_n("C")], "C": [_n("B")]}))
    assert isolated == [["A"], ["B", "C"]], isolated
    print(f"1 OK  an unrelated entity keeps its own community: {isolated}")

    # The cap is a backstop, so it must hold even on input the algorithm cannot settle.
    # Every node points at every other with equal weight, the worst case for tie-breaking.
    uuids = [f"n{i}" for i in range(40)]
    dense = {u: [_n(v) for v in uuids if v != u] for u in uuids}
    assert co.label_propagation(dense), "the cap must still return a clustering"
    print(f"1 OK  a dense {len(uuids)}-node graph returns rather than spinning")

    check_rebuild()

    print("\nall checks passed")


if __name__ == "__main__":
    main()
