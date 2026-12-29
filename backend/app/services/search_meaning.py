"""Search by meaning over facts and entities through a vector index, in place of graphiti's.

graphiti reads the vector of every fact and of every entity of the project and compares each with
the question, so a search takes the longer the more a project knows, and a project of some thousand
facts keeps Neo4j busy for most of a second. A vector index finds the nearest ones without that.

The index knows no projects. It is asked for more than is wanted, and what is of other projects is
left out. A small project beside large ones may have too few among them; its own are then compared
one by one as before, which is quick for a small one. So is everything while Neo4j still fills the
index, and when it has none.
"""

import logging
from collections.abc import Callable
from typing import Any, NamedTuple

from graphiti_core.driver.driver import GraphProvider
from graphiti_core.edges import get_entity_edge_from_record
from graphiti_core.nodes import get_entity_node_from_record
from graphiti_core.search import search_utils
from graphiti_core.search.search_filters import (
    edge_search_filter_query_constructor,
    node_search_filter_query_constructor,
)

from app.services import search_words
from app.services.search_words import _ENTITY_RETURNS, _FACT_RETURNS

logger = logging.getLogger(__name__)

NEO4J = GraphProvider.NEO4J
# How many hits are taken from an index for one that is wanted, as it cannot leave out other projects
# nor facts that have ended.
POOL = 20


class _Kind(NamedTuple):
    index: str
    target: str  # what the index is over
    call: str
    var: str
    returns: str
    parse: Callable[[Any, GraphProvider], Any]


_FACTS = _Kind(
    "edge_fact_vec", "()-[e:RELATES_TO]-() ON e.fact_embedding",
    "CALL db.index.vector.queryRelationships($index, $pool, $vector) YIELD relationship AS e, score "
    "WITH e, score, startNode(e) AS n, endNode(e) AS m",
    "e", _FACT_RETURNS, get_entity_edge_from_record,
)
_ENTITIES = _Kind(
    "entity_name_vec", "(n:Entity) ON n.name_embedding",
    "CALL db.index.vector.queryNodes($index, $pool, $vector) YIELD node AS n, score",
    "n", _ENTITY_RETURNS, get_entity_node_from_record,
)

_filled: set[str] = set()


async def create_vector_indexes(driver, size: int) -> None:
    """One index for facts and one for entities, for vectors of ``size`` numbers, which is what the
    embedder answers with now. 0 is not known: then there is none, or the one of before. Neo4j fills
    them in the background, and nobody waits for it."""
    if not size:
        return
    for kind in (_FACTS, _ENTITIES):
        try:
            res = await driver.execute_query(
                f"SHOW INDEXES YIELD name, options WHERE name = '{kind.index}' RETURN options")
            for r in res.records:
                if r["options"]["indexConfig"]["vector.dimensions"] != size:
                    _filled.discard(kind.index)
                    await driver.execute_query(f"DROP INDEX {kind.index} IF EXISTS")
            # The size is a number from here, never from a client; options take no parameters.
            await driver.execute_query(
                f"CREATE VECTOR INDEX {kind.index} IF NOT EXISTS FOR {kind.target} OPTIONS "
                f"{{indexConfig: {{`vector.dimensions`: {int(size)}, `vector.similarity_function`: 'cosine'}}}}")
        except Exception:
            logger.exception("No vector index %s. Searches compare one by one", kind.index)


async def _can_ask(driver, index: str) -> bool:
    """Whether Neo4j has filled the index: before that a search in it fails or waits."""
    if index not in _filled:
        res = await driver.execute_query(
            f"SHOW INDEXES YIELD name, state WHERE name = '{index}' RETURN state")
        if any(r["state"] == "ONLINE" for r in res.records):
            _filled.add(index)
    return index in _filled


async def _nearest(
    kind: _Kind, driver, vector: list[float], where: list[str], params: dict[str, Any],
    group_ids: list[str], limit: int, min_score: float,
) -> list | None:
    """The nearest ones of these groups, or None when the index cannot tell which they are."""
    try:
        if not await _can_ask(driver, kind.index):
            return None
        where = [*where, f"{kind.var}.group_id IN $group_ids"]
        res = await driver.execute_query(
            f"{kind.call} WHERE {' AND '.join(where)} "
            f"RETURN {kind.returns}, score ORDER BY score DESC LIMIT $limit",
            index=kind.index, pool=POOL * limit, vector=vector, group_ids=group_ids, limit=limit,
            routing_="r", **params,
        )
    except Exception as e:
        logger.warning("The vector index %s failed, comparing one by one: %s: %s",
                       kind.index, type(e).__name__, e)
        return None
    # The hits come nearest first, so nothing is missing before the last one. There may be more
    # behind it, unless it is too far away itself.
    if len(res.records) < limit and not (res.records and res.records[-1]["score"] <= min_score):
        return None
    return [kind.parse(r, NEO4J) for r in res.records if r["score"] > min_score]


_compare_facts, _compare_entities = search_utils.edge_similarity_search, search_utils.node_similarity_search


async def _facts(
    driver, vector, source_uuid, target_uuid, search_filter, group_ids=None,
    limit=search_utils.RELEVANT_SCHEMA_LIMIT, min_score=search_utils.DEFAULT_MIN_SCORE,
) -> list:
    if group_ids and not source_uuid and not target_uuid:
        where, params = edge_search_filter_query_constructor(search_filter, NEO4J)
        found = await _nearest(_FACTS, driver, vector, where, params, group_ids, limit, min_score)
        if found is not None:
            return found
    return await _compare_facts(
        driver, vector, source_uuid, target_uuid, search_filter, group_ids, limit, min_score)


async def _entities(
    driver, vector, search_filter, group_ids=None,
    limit=search_utils.RELEVANT_SCHEMA_LIMIT, min_score=search_utils.DEFAULT_MIN_SCORE,
) -> list:
    if group_ids:
        where, params = node_search_filter_query_constructor(search_filter, NEO4J)
        found = await _nearest(_ENTITIES, driver, vector, where, params, group_ids, limit, min_score)
        if found is not None:
            return found
    return await _compare_entities(driver, vector, search_filter, group_ids, limit, min_score)


def patch_search_by_meaning() -> None:
    """Every caller of graphiti's searches by meaning resolves them as globals of these modules. The
    last one looks for the entities that a message may mean."""
    from graphiti_core.search import search
    from graphiti_core.utils.maintenance import node_operations

    for module in (search, search_utils):
        module.edge_similarity_search = _facts
        module.node_similarity_search = _entities
    node_operations.node_similarity_search = _entities
    search_words.edge_similarity_search = _facts
