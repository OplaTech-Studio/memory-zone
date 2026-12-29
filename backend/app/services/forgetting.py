"""What has to go with a fact that ended or is deleted, and what must stay.

graphiti copies each new fact word for word into the summaries of its two entities, and never
takes one out again. ``get_context`` and the search show these summaries, so a fact that was
ended or deleted went on being told to agents, without a date.

graphiti's ``remove_episode`` deletes each fact that the episode was the first to say, also when
other episodes say it too.

A summary is only a copy: an error on the way to it is logged, and never undoes or hides that the
fact is gone.
"""

import logging
from collections.abc import Iterable
from datetime import datetime, timezone

from graphiti_core import Graphiti
from graphiti_core.errors import NodeNotFoundError
from graphiti_core.utils.text_utils import MAX_SUMMARY_CHARS

logger = logging.getLogger(__name__)

_ENDS = """
MATCH (a:Entity)-[e:RELATES_TO]->(b:Entity) WHERE e.uuid IN $uuids
RETURN e.uuid AS uuid, e.fact AS fact, [a.uuid, b.uuid] AS nodes, coalesce(e.episodes, []) AS episodes,
       e.expired_at IS NULL AND (e.invalid_at IS NULL OR e.invalid_at > $now) AS current,
       [(a)<-[:HAS_MEMBER]-(c:Community) | c.uuid] + [(b)<-[:HAS_MEMBER]-(c:Community) | c.uuid] AS communities
"""

# A sentence that another fact still says stays. Where the model has written the summary anew,
# the sentence of a deleted fact is not in it word for word: the facts that hold take its place,
# the newest when they are too many. A row says with "told" whether it can be in there at all.
_FORGET = """
UNWIND $rows AS row
UNWIND row.nodes AS node
WITH node, collect(DISTINCT row.fact) AS gone, collect(DISTINCT CASE WHEN row.told THEN row.fact END) AS told
MATCH (n:Entity {uuid: node}) WHERE coalesce(n.summary, '') <> ''
OPTIONAL MATCH (n)-[f:RELATES_TO]-(:Entity)
WHERE f.expired_at IS NULL AND (f.invalid_at IS NULL OR f.invalid_at > $now)
WITH n, gone, told, f ORDER BY f.valid_at DESC, f.uuid
WITH n, gone, told, collect(DISTINCT f.fact) AS holds, split(n.summary, '\\n') AS lines
WITH n, holds, lines, [l IN lines WHERE trim(l) IN holds OR NOT trim(l) IN gone] AS kept,
     any(x IN told WHERE NOT x IN holds AND NOT x IN [l IN lines | trim(l)]) AS rewritten
SET n.summary = CASE
  WHEN size(kept) < size(lines) THEN reduce(s = '', l IN kept | s + CASE s WHEN '' THEN '' ELSE '\\n' END + l)
  WHEN rewritten THEN reduce(s = '', l IN holds |
    CASE WHEN size(s) + size(l) + 1 > $most THEN s ELSE l + CASE s WHEN '' THEN '' ELSE '\\n' END + s END)
  ELSE n.summary END
"""

_KEEP_SHARED = """
MATCH (ep:Episodic {uuid: $uuid}) UNWIND ep.entity_edges AS id
MATCH (:Entity)-[e:RELATES_TO {uuid: id}]->(:Entity)
MATCH (other:Episodic) WHERE other.uuid <> $uuid AND other.uuid IN e.episodes
WITH e, collect(other.uuid) AS others
SET e.episodes = [x IN e.episodes WHERE x IN others]
"""


# The summary of its thread may tell what it said; the next run writes a new one.
_FORGET_THREAD = """
MATCH (s:Saga)-[:HAS_EPISODE]->(:Episodic {uuid: $uuid}) WHERE coalesce(s.summary, '') <> ''
SET s.summary = '', s.last_summarized_at = null
"""


# The model made it of what the members say, in its own words, so nobody knows whether it tells a
# deleted fact. The next rebuild writes a new one.
_FORGET_COMMUNITIES = "MATCH (c:Community) WHERE c.uuid IN $uuids SET c.summary = ''"


async def _facts(graphiti: Graphiti, uuids: Iterable[str]) -> dict[str, dict]:
    from app.services.facts import episode_id

    if not (uuids := sorted(set(uuids))):
        return {}
    res = await graphiti.driver.execute_query(_ENDS, uuids=uuids, now=datetime.now(timezone.utc))
    return {
        r["uuid"]: {
            "fact": r["fact"], "nodes": r["nodes"],
            # POST /facts writes to no summary, and what ended before is out of it already.
            "said": (said := any(e != episode_id(r["uuid"]) for e in r["episodes"])),
            "told": r["current"] and said,
            "communities": r["communities"],
        }
        for r in res.records
    }


async def _forget(graphiti: Graphiti, facts: Iterable[dict], deleted: bool = False) -> None:
    if not (rows := list(facts)):
        return
    try:
        if deleted and (uuids := sorted({u for f in rows for u in f["communities"]})):
            await graphiti.driver.execute_query(_FORGET_COMMUNITIES, uuids=uuids)
        await graphiti.driver.execute_query(
            _FORGET, rows=rows, now=datetime.now(timezone.utc), most=MAX_SUMMARY_CHARS * 2,
        )
    except Exception:
        logger.exception("The summaries of %d fact(s) still tell them", len(rows))


async def forget_ended(graphiti: Graphiti, edge_uuids: Iterable[str], rewrite: bool = False) -> None:
    """Take facts that have ended out of the summaries of their entities. ``rewrite`` also where
    the model said them in its own words; after an episode it has just written the summary anew."""
    try:
        ended = await _facts(graphiti, edge_uuids)
    except Exception:
        logger.exception("The summaries still tell what has ended")
        return
    await _forget(graphiti, ({**f, "told": rewrite and f["said"]} for f in ended.values()))


async def delete_facts(graphiti: Graphiti, edge_uuids: list[str]) -> None:
    """Delete facts, also from the summaries of their entities and communities."""
    facts = await _facts(graphiti, edge_uuids)
    await graphiti.edges.entity.delete_by_uuids(edge_uuids)
    await _forget(graphiti, facts.values(), deleted=True)


async def remove_episode(graphiti: Graphiti, episode_uuid: str, candidates: Iterable[str]) -> None:
    """Remove an episode with the facts that only it says. ``candidates`` are the edges that may
    go with it, see ``episode_edge_candidates``."""
    before = await _facts(graphiti, candidates)
    await graphiti.driver.execute_query(_KEEP_SHARED, uuid=episode_uuid)
    await graphiti.driver.execute_query(_FORGET_THREAD, uuid=episode_uuid)
    try:
        await graphiti.remove_episode(episode_uuid)
    except NodeNotFoundError:
        return  # somebody else removes it at the same time, and does the rest
    left = await _facts(graphiti, before)
    await _forget(graphiti, (f for u, f in before.items() if u not in left), deleted=True)
