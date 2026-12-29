"""Self-check for the search by meaning through a vector index. Run with: python -m app.test_search_meaning

Needs no Neo4j. It pins when the index is believed, and that everything else is compared one by one
as before: while Neo4j fills it, when it fails, and when too few of its hits are of the project.
"""

import os

os.environ.setdefault("NEO4J_PASSWORD", "x")
os.environ.setdefault("ADMIN_PASSWORD", "x")
os.environ.setdefault("JWT_SECRET_KEY", "t" * 32)

import asyncio  # noqa: E402
from datetime import datetime, timezone  # noqa: E402
from types import SimpleNamespace  # noqa: E402

from graphiti_core.search import search, search_utils  # noqa: E402
from graphiti_core.search.search_filters import SearchFilters  # noqa: E402
from graphiti_core.utils.maintenance import node_operations  # noqa: E402

from app.services import search_meaning, search_words  # noqa: E402

NOW = datetime.now(timezone.utc)


def fact(n: int, score: float) -> dict:
    return {"uuid": f"f{n}", "source_node_uuid": "a", "target_node_uuid": "b", "group_id": "p", "name": "is",
            "fact": f"fact {n}", "episodes": [], "created_at": NOW, "expired_at": None, "valid_at": NOW,
            "invalid_at": None, "attributes": {"fact_embedding": None}, "score": score}


def entity(n: int, score: float) -> dict:
    return {"uuid": f"n{n}", "name": f"entity {n}", "group_id": "p", "created_at": NOW, "summary": "",
            "labels": ["Entity"], "attributes": {"name_embedding": None}, "score": score}


class Neo4j:
    """``rows`` is what the index answers, ``state`` how far it is, ``size`` of its vectors."""

    def __init__(self, rows=(), state="ONLINE", size=None):
        self.rows, self.state, self.size, self.asked, self.params = rows, state, size, [], {}

    async def execute_query(self, query, **params):
        self.asked.append(query)
        records = []
        if "RETURN state" in query:
            records = [{"state": self.state}] if self.state else []
        elif "RETURN options" in query:
            records = [{"options": {"indexConfig": {"vector.dimensions": self.size}}}] if self.size else []
        elif "db.index.vector" in query:
            self.params = params
            if isinstance(self.rows, Exception):
                raise self.rows
            records = [dict(r) for r in self.rows]
        return SimpleNamespace(records=records)


def main() -> None:
    compared = []

    async def one_by_one(_driver, _vector, *rest):
        compared.append(rest)
        return ["compared"]
    search_meaning._compare_facts = search_meaning._compare_entities = one_by_one
    search_meaning.patch_search_by_meaning()

    def facts(neo4j, limit=2, groups=("p",), source=None):
        search_meaning._filled.clear()
        compared.clear()
        found = asyncio.run(search_words.edge_similarity_search(
            neo4j, [1.0], source, None, SearchFilters(), list(groups) or None, limit, 0.6))
        return found if found == ["compared"] else [f.uuid for f in found]

    def entities(neo4j, limit=2):
        search_meaning._filled.clear()
        found = asyncio.run(node_operations.node_similarity_search(
            neo4j, [1.0], SearchFilters(), ["p"], limit, 0.6))
        return found if found == ["compared"] else [n.uuid for n in found]

    for module in (search, search_utils):
        assert module.edge_similarity_search is search_meaning._facts
        assert module.node_similarity_search is search_meaning._entities
    print("1 OK  graphiti's searches by meaning are those of this module, also for a message")

    neo4j = Neo4j([fact(1, 0.9), fact(2, 0.8)])
    assert facts(neo4j) == ["f1", "f2"] and not compared
    assert "e.group_id IN $group_ids" in neo4j.asked[-1] and neo4j.params["group_ids"] == ["p"]
    assert neo4j.params["pool"] == 2 * search_meaning.POOL and "properties(" not in neo4j.asked[-1]
    neo4j = Neo4j([entity(1, 0.9), entity(2, 0.8)])
    assert entities(neo4j) == ["n1", "n2"] and "n.group_id IN $group_ids" in neo4j.asked[-1]
    print("2 OK  the nearest ones of the project come from the index")

    assert facts(Neo4j([fact(1, 0.9)])) == ["compared"], "there may be more behind the last hit"
    assert facts(Neo4j([])) == entities(Neo4j([])) == ["compared"]
    assert facts(Neo4j([fact(1, 0.9), fact(2, 0.6)]), limit=5) == ["f1"], "what is behind is further away"
    print("3 OK  with too few hits of the project its own are compared one by one")

    assert facts(Neo4j([fact(1, 0.9), fact(2, 0.8)], state="POPULATING")) == ["compared"]
    assert facts(Neo4j(state=None)) == ["compared"], "no index"
    assert facts(Neo4j(RuntimeError("away"))) == entities(Neo4j(RuntimeError("away"))) == ["compared"]
    assert facts(Neo4j([fact(1, 0.9), fact(2, 0.8)]), source="a") == ["compared"], "between two entities"
    assert facts(Neo4j([fact(1, 0.9), fact(2, 0.8)]), groups=()) == ["compared"]
    neo4j = Neo4j([fact(1, 0.9), fact(2, 0.8)])
    facts(neo4j)
    asyncio.run(search_words.edge_similarity_search(neo4j, [1.0], None, None, SearchFilters(), ["p"], 2, 0.6))
    assert sum("RETURN state" in q for q in neo4j.asked) == 1, "asked once whether it is filled"
    print("4 OK  an index that is filled, missing or failing costs no answer")

    def create(size, old=None):
        neo4j = Neo4j(size=old)
        asyncio.run(search_meaning.create_vector_indexes(neo4j, size))
        return [q.split(" ")[0] for q in neo4j.asked if not q.startswith("SHOW")], neo4j.asked
    assert create(0) == ([], [])
    done, asked = create(1536)
    assert done == ["CREATE", "CREATE"] and all("`vector.dimensions`: 1536" in q for q in asked if q[0] == "C")
    assert create(1536, old=1536)[0] == ["CREATE", "CREATE"]
    assert create(1024, old=1536)[0] == ["DROP", "CREATE", "DROP", "CREATE"], "another embedding model"
    print("5 OK  the indexes are of the size that the embedder answers with")

    print("test_search_meaning: OK")


if __name__ == "__main__":
    main()
