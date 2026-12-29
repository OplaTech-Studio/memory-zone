"""Rebuild the communities of one project: groups of entities that belong together.

``Graphiti.build_communities`` does not do for that:

- It begins by deleting every community of the database, whatever ``group_ids`` it was asked for.
  A rebuild in one project emptied all the others, and one that failed left none.
- It embeds the name that the model gave a community, also when that is empty. Embedding
  providers refuse an empty text, so one community without a name ended the whole rebuild.
- It asks for a sentence as the name. All of them began with "This summary describes".
- An entity without a summary tells the model nothing, and those of the facts that agents store
  themselves (``POST /facts``, no LLM involved) have none.

Here the new communities are complete before the old ones of the project go.
"""

import asyncio

from graphiti_core.nodes import CommunityNode, get_community_node_from_record
from graphiti_core.prompts.models import Message
from graphiti_core.utils.maintenance import community_operations
from pydantic import BaseModel, Field

from app.services.search_words import COMMUNITY_RETURNS

# Communities that are summarized at the same time. Each asks the model several times over, and
# providers refuse bursts.
_AT_ONCE = 3
# Facts that stand in for the summary an entity does not have.
_FACTS_PER_ENTITY = 5
# A longer name is a sentence after all.
_MAX_NAME = 60


class Topic(BaseModel):
    name: str = Field(description="The topic in two to five words, not a sentence")


async def _name_topic(llm_client, summary: str) -> str:
    answer = await llm_client.generate_response(
        [
            Message(role="system", content="You name topics for a table of contents."),
            Message(
                role="user",
                content="Name the topic of this text in two to five words, in the language of the text. "
                "Name the thing itself, such as \"Refunds and payments\". No sentence, and no words "
                f"about the text.\n\n{summary}",
            ),
        ],
        response_model=Topic,
        prompt_name="communities.name_topic",
    )
    return (answer.get("name") or "").strip().rstrip(".")


# build_community looks it up in its module when it is called.
community_operations.generate_summary_description = _name_topic


async def communities_of(driver, group_ids: list[str]) -> list[CommunityNode]:
    """All communities of the groups, newest id first, without their embeddings: graphiti fetches
    1,000 numbers with each, which nobody here reads, and unpacking them holds up every other request."""
    records, _, _ = await driver.execute_query(
        f"MATCH (c:Community) WHERE c.group_id IN $group_ids RETURN {COMMUNITY_RETURNS} ORDER BY uuid DESC",
        group_ids=group_ids, routing_="r",
    )
    return [get_community_node_from_record(r) for r in records]


async def rebuild_communities(graphiti, group_ids: list[str]) -> int:
    """Replace the communities of ``group_ids``. Returns how many there are now."""
    driver = graphiti.driver
    clusters = await community_operations.get_community_clusters(driver, group_ids)
    facts = await _facts_by_entity(driver, group_ids)
    gate = asyncio.Semaphore(_AT_ONCE)

    async def build(cluster):
        for entity in cluster:
            if not (entity.summary or "").strip():
                entity.summary = " ".join([f"{entity.name}.", *facts.get(entity.uuid, [])])
        async with gate:
            node, edges = await community_operations.build_community(graphiti.llm_client, cluster)
            if not 0 < len(node.name) <= _MAX_NAME:
                node.name = max(cluster, key=lambda e: len(facts.get(e.uuid, []))).name
            await node.generate_name_embedding(graphiti.embedder)
        return node, edges

    # An entity that is related to nothing is a cluster of its own. As a community it would say
    # what the entity says, for one more call of the model.
    tasks = [asyncio.create_task(build(c)) for c in clusters if len(c) > 1]
    try:
        built = await asyncio.gather(*tasks)
    except BaseException:
        for task in tasks:
            task.cancel()
        raise

    for node, edges in built:
        await node.save(driver)
        for edge in edges:
            await edge.save(driver)
    await driver.execute_query(
        "MATCH (c:Community) WHERE c.group_id IN $gids AND NOT c.uuid IN $new DETACH DELETE c",
        gids=group_ids, new=[node.uuid for node, _ in built],
    )
    return len(built)


async def _facts_by_entity(driver, group_ids: list[str]) -> dict[str, list[str]]:
    """The first few facts of each entity that are still true."""
    records, _, _ = await driver.execute_query(
        "MATCH (n:Entity)-[e:RELATES_TO]-(:Entity) WHERE n.group_id IN $gids "
        "AND e.invalid_at IS NULL AND e.expired_at IS NULL "
        "RETURN n.uuid AS uuid, collect(DISTINCT e.fact)[..$most] AS facts",
        gids=group_ids, most=_FACTS_PER_ENTITY,
    )
    return {r["uuid"]: r["facts"] for r in records}
