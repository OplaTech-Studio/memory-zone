"""Self-check for the community-clustering patch. Run with: python -m app.test_clustering

The property under test is termination, not clustering quality. graphiti 0.29.2's own
``label_propagation`` does not always terminate, and because it is synchronous Python called
from an async function, a run that does not terminate takes the entire event loop with it —
the ingest worker's heartbeat stops, its job deadline never fires, and the queue stops
draining. See ``patch_label_propagation`` for the full chain.

Needs graphiti_core installed; it patches graphiti's module in place.
"""

import os

os.environ.setdefault("NEO4J_PASSWORD", "x")
os.environ.setdefault("ADMIN_PASSWORD", "x")
# Long enough to pass the startup validator; a short one now refuses to boot.
os.environ.setdefault("JWT_SECRET_KEY", "t" * 32)

from graphiti_core.utils.maintenance import community_operations as co  # noqa: E402
from graphiti_core.utils.maintenance.community_operations import Neighbor  # noqa: E402

from app.services.graphiti_service import patch_label_propagation  # noqa: E402


def _n(uuid: str, edges: int = 2) -> Neighbor:
    return Neighbor(node_uuid=uuid, edge_count=edges)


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

    print("\nall checks passed")


if __name__ == "__main__":
    main()
