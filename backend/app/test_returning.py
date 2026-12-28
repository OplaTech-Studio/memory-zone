"""Self-check for a fact that ended and is said again.
Run with: python -m app.test_returning

Pins ``patch_facts_that_return``: graphiti must not take the new fact for the old one that is
over, or what is true again stays ended. No Neo4j; the model is a stand-in that calls every
candidate a duplicate and says that whatever else there is contradicts it.
"""

import asyncio
import os
from datetime import datetime, timezone

os.environ.setdefault("NEO4J_PASSWORD", "x")
os.environ.setdefault("ADMIN_PASSWORD", "x")
os.environ.setdefault("JWT_SECRET_KEY", "t" * 32)

from graphiti_core.edges import EntityEdge  # noqa: E402
from graphiti_core.nodes import EpisodeType, EpisodicNode  # noqa: E402
from graphiti_core.utils.maintenance import edge_operations  # noqa: E402

from app.services.graphiti_service import patch_facts_that_return  # noqa: E402


def at(month: int) -> datetime:
    return datetime(2026, month, 1, tzinfo=timezone.utc)


def edge(uuid: str, fact: str, valid: int, ended: int | None = None, target: str = "hetzner") -> EntityEdge:
    return EntityEdge(uuid=uuid, group_id="g", source_node_uuid="shop", target_node_uuid=target, name="DEPLOYS_ON",
                      fact=fact, created_at=at(valid), valid_at=at(valid), episodes=[f"ep-{uuid}"],
                      invalid_at=at(ended) if ended else None, expired_at=at(ended) if ended else None)


class Model:
    since = until = None

    async def generate_response(self, messages, **kw):
        if kw["prompt_name"] == "dedupe_edges.resolve_edge":
            return {"duplicate_facts": [0], "contradicted_facts": [1]}
        return {"valid_at": self.since, "invalid_at": self.until}


async def said(month: int, old: EntityEdge, fact: str) -> tuple[EntityEdge, list[EntityEdge]]:
    """What becomes of ``fact``, said in ``month``, with ``old`` and AWS in the graph."""
    episode = EpisodicNode(uuid="now", name="n", group_id="g", source=EpisodeType.message, source_description="",
                           content=fact, created_at=at(month), valid_at=at(month))
    new = edge("new", fact, month)
    if Model.until:
        new.valid_at = None  # then the model is asked for the dates
    aws = edge("aws", "The shop deploys on AWS", 3, target="aws")
    result, ended, _ = await edge_operations.resolve_extracted_edge(Model(), new, [old], [aws], episode)
    return result, ended


async def main() -> None:
    patch_facts_that_return()
    patch_facts_that_return()  # each worker thread builds its own Graphiti

    for fact in ("The shop deploys on Hetzner", "The shop is back on Hetzner"):
        result, _ = await said(6, edge("old", "The shop deploys on Hetzner", 1, ended=3), fact)
        assert result.uuid == "new" and result.expired_at is None, f"{fact!r} was taken for the one that is over"
    print("ok: a fact that ended and is said again is true again")

    result, _ = await said(2, edge("old", "The shop deploys on Hetzner", 1, ended=3), "The shop deploys on Hetzner")
    assert result.uuid == "old", "a message from before the end, read late, brought the fact back"
    result, _ = await said(6, edge("old", "The shop deploys on Hetzner", 1), "The shop deploys on Hetzner")
    assert result.uuid == "old" and "now" in result.episodes, "a fact that holds was stored twice"
    Model.until = "2026-03-01T00:00:00Z"
    result, _ = await said(6, edge("old", "The shop deploys on Hetzner", 1, ended=3), "Until March the shop ran on Hetzner")
    assert result.uuid == "old", "each document that tells of the past adds a copy of it"
    print("ok: a late message, a fact that holds and a tale of the past find the old one")

    Model.since, Model.until = "2026-06-01T00:00:00Z", "2026-06-02T00:00:00Z"
    result, _ = await said(7, edge("old", "Payments were down", 3, ended=4), "Payments were down")
    assert result.uuid == "new", "what happened a second time is taken for the first"
    print("ok: a second event in the same words is one of its own")
    print("test_returning: OK")


if __name__ == "__main__":
    asyncio.run(main())
