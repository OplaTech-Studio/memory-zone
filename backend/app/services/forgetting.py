"""What has to go with a fact that ended or is deleted, and what must stay.

graphiti copies each new fact word for word into the summaries of its two entities, and never
takes one out again. ``get_context`` and the search show these summaries, so a fact that was
ended or deleted went on being told to agents, without a date.

graphiti's ``remove_episode`` deletes each fact that the episode was the first to say, also when
other episodes say it too.
"""

from collections.abc import Iterable
from datetime import datetime, timezone

from graphiti_core import Graphiti
from graphiti_core.utils.text_utils import MAX_SUMMARY_CHARS

_ENDS = """
MATCH (a:Entity)-[e:RELATES_TO]->(b:Entity) WHERE e.uuid IN $uuids
RETURN e.uuid AS uuid, e.fact AS fact, [a.uuid, b.uuid] AS nodes
"""

# A sentence that another fact still says stays. Where the model has written the summary anew,
# the sentence is not in it word for word: after a deletion the facts that hold take its place.
_FORGET = """
UNWIND $rows AS row
UNWIND row.nodes AS node
WITH node, collect(DISTINCT row.fact) AS gone
MATCH (n:Entity {uuid: node}) WHERE coalesce(n.summary, '') <> ''
OPTIONAL MATCH (n)-[f:RELATES_TO]-(:Entity)
WHERE f.expired_at IS NULL AND (f.invalid_at IS NULL OR f.invalid_at > $now)
WITH n, gone, f ORDER BY f.valid_at, f.uuid
WITH n, gone, collect(DISTINCT f.fact) AS holds
WITH n, holds, split(n.summary, '\\n') AS lines,
     [l IN split(n.summary, '\\n') WHERE trim(l) IN holds OR NOT trim(l) IN gone] AS kept
WITH n, CASE WHEN size(kept) < size(lines) THEN kept WHEN $deleted THEN holds ELSE lines END AS lines
SET n.summary = left(reduce(s = '', l IN lines | s + CASE s WHEN '' THEN '' ELSE '\\n' END + l), $most)
"""

_KEEP_SHARED = """
MATCH (ep:Episodic {uuid: $uuid}) UNWIND ep.entity_edges AS id
MATCH (:Entity)-[e:RELATES_TO {uuid: id}]->(:Entity)
MATCH (other:Episodic) WHERE other.uuid <> $uuid AND other.uuid IN e.episodes
WITH e, collect(other.uuid) AS others
SET e.episodes = [x IN e.episodes WHERE x IN others]
"""


async def _facts(graphiti: Graphiti, uuids: Iterable[str]) -> dict[str, dict]:
    if not (uuids := sorted(set(uuids))):
        return {}
    res = await graphiti.driver.execute_query(_ENDS, uuids=uuids)
    return {r["uuid"]: {"fact": r["fact"], "nodes": r["nodes"]} for r in res.records}


async def _forget(graphiti: Graphiti, facts: Iterable[dict], deleted: bool) -> None:
    if rows := list(facts):
        await graphiti.driver.execute_query(
            _FORGET, rows=rows, deleted=deleted, now=datetime.now(timezone.utc),
            most=MAX_SUMMARY_CHARS * 2,
        )


async def forget_ended(graphiti: Graphiti, edge_uuids: Iterable[str]) -> None:
    """Take facts that have ended out of the summaries of their entities."""
    await _forget(graphiti, (await _facts(graphiti, edge_uuids)).values(), deleted=False)


async def delete_facts(graphiti: Graphiti, edge_uuids: list[str]) -> None:
    """Delete facts, also from the summaries of their entities."""
    facts = await _facts(graphiti, edge_uuids)
    await graphiti.edges.entity.delete_by_uuids(edge_uuids)
    await _forget(graphiti, facts.values(), deleted=True)


async def remove_episode(graphiti: Graphiti, episode_uuid: str, candidates: Iterable[str]) -> None:
    """Remove an episode with the facts that only it says. ``candidates`` are the edges that may
    go with it, see ``episode_edge_candidates``."""
    before = await _facts(graphiti, candidates)
    await graphiti.driver.execute_query(_KEEP_SHARED, uuid=episode_uuid)
    await graphiti.remove_episode(episode_uuid)
    left = await _facts(graphiti, before)
    await _forget(graphiti, (f for u, f in before.items() if u not in left), deleted=True)
