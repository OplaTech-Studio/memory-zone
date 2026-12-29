import asyncio
import hashlib
import logging
from datetime import datetime, timezone
from uuid import uuid4

from fastapi import APIRouter, Depends, HTTPException
from graphiti_core import Graphiti
from graphiti_core.edges import EntityEdge
from graphiti_core.errors import EdgeNotFoundError
from graphiti_core.nodes import EntityNode, EpisodicNode

from app.auth import verify_caller
from app.dependencies import get_graphiti, require_project
from app.groups import enforce_scope, memory_group_id, project_of, register_group, scope_error
from app.models.database import DBKbDocumentChunk, DBUser, SessionLocal, instance_id
from app.models.schemas import (
    InjectEdgeRequest,
    InjectEntityRequest,
    InvalidateEdgeRequest,
    StoreFactsRequest,
)
from app.routes.code import BodyLimitRoute
from app.services.fact_log import alog_edges, entity_edge_uuids, episode_edge_candidates
from app.services.forgetting import delete_facts, forget_ended, remove_episode
from app.services.facts import EmbedderUnavailable, ForeignFact, store_facts
from app.services.kb import DOC_SAGA_PREFIX, SWEEP_PREFIX

logger = logging.getLogger(__name__)

router = APIRouter(tags=["Graph"], route_class=BodyLimitRoute)


async def _get_edge(graphiti: Graphiti, edge_uuid: str) -> EntityEdge:
    """The edge, or a 404. graphiti raises for a missing edge instead of returning None."""
    try:
        return await graphiti.edges.entity.get_by_uuid(edge_uuid)
    except EdgeNotFoundError:
        raise HTTPException(status_code=404, detail="Relationship not found")


async def _check_target(project_id: str, agent_id: str | None) -> None:
    """404 for a project that is not there: what is written for it would belong to whoever creates
    a project with that id later, and nothing could remove it before."""
    if agent_id and (problem := scope_error(agent_id, "agent_id")):
        raise HTTPException(status_code=400, detail=problem)
    await asyncio.to_thread(require_project, project_id)


# ── Manual Injection ─────────────────────────────────────────────────────


@router.post("/entities/add")
async def inject_entity(
    req: InjectEntityRequest,
    graphiti: Graphiti = Depends(get_graphiti),
    api_user: DBUser = Depends(verify_caller),
):
    """Manually add an entity node (API key or signed-in session)."""
    await _check_target(req.project_id, req.agent_id)
    try:
        group_id = memory_group_id(req.project_id, req.agent_id)
        await asyncio.to_thread(register_group, req.project_id, group_id)
        entity = EntityNode(
            uuid=str(uuid4()),
            name=req.name,
            summary=req.summary,
            group_id=group_id,
            labels=req.labels,
            created_at=datetime.now(timezone.utc),
        )
        await entity.generate_name_embedding(graphiti.embedder)
        await entity.save(graphiti.driver)
        return {"status": "success", "entity": entity.model_dump()}
    except Exception:
        logger.exception("Graph operation failed")
        raise HTTPException(status_code=500, detail="internal error")


@router.post("/edges/add")
async def inject_edge(
    req: InjectEdgeRequest,
    graphiti: Graphiti = Depends(get_graphiti),
    api_user: DBUser = Depends(verify_caller),
):
    """Manually add a relationship edge (API key or signed-in session)."""
    await _check_target(req.project_id, req.agent_id)
    try:
        # Both endpoints must live in this project. Without this the edge was created with the
        # caller's group_id between two arbitrary uuids, so anyone could wire their own graph
        # into another project's nodes — and every traversal afterwards (BFS search, lineage,
        # the edge lists on /memories) would cross the boundary while looking perfectly normal.
        # Checked before the embedding call, which costs a model round trip.
        endpoints = await graphiti.nodes.entity.get_by_uuids(
            [req.source_node_uuid, req.target_node_uuid]
        )
        found = {n.uuid: n.group_id for n in endpoints}
        for label, uuid in (("source", req.source_node_uuid), ("target", req.target_node_uuid)):
            if uuid not in found:
                raise HTTPException(
                    status_code=404, detail=f"{label}_node_uuid {uuid} does not exist"
                )
            if project_of(found[uuid]) != req.project_id:
                # Deliberately does not name the owning project — that would confirm the node
                # exists elsewhere to a caller with no rights to know.
                raise HTTPException(
                    status_code=403,
                    detail=f"{label}_node_uuid does not belong to project {req.project_id!r}",
                )

        group_id = memory_group_id(req.project_id, req.agent_id)
        await asyncio.to_thread(register_group, req.project_id, group_id)
        edge = EntityEdge(
            uuid=str(uuid4()),
            source_node_uuid=req.source_node_uuid,
            target_node_uuid=req.target_node_uuid,
            name=req.name,
            fact=req.fact,
            group_id=group_id,
            episodes=[],
            created_at=datetime.now(timezone.utc),
            valid_at=datetime.now(timezone.utc),
        )
        await edge.generate_embedding(graphiti.embedder)
        await edge.save(graphiti.driver)
        await alog_edges(req.project_id, [edge.uuid])
        return {"status": "success", "edge": edge.model_dump()}
    except HTTPException:
        # HTTPException is an Exception, so without this the 404 and 403 raised above were
        # caught below and rewritten as 500 "internal error". The refusal still held — no edge
        # was ever created — but the reason never reached the caller: a typo'd uuid and a
        # cross-project attempt both looked like a server fault, and the endpoint's whole
        # contract was invisible from outside. Same guard as get_edge_lineage below.
        raise
    except Exception:
        logger.exception("Graph operation failed")
        raise HTTPException(status_code=500, detail="internal error")


@router.post("/facts")
async def add_facts(
    req: StoreFactsRequest,
    graphiti: Graphiti = Depends(get_graphiti),
    api_user: DBUser = Depends(verify_caller),
):
    """Store 1 to 100 facts that are clean triples already (API key or signed-in session).

    No LLM is called; only the embedder is. Each fact becomes an edge whose uuid is the
    client's ``id``, between the entities named ``subject`` and ``object``, which are reused
    when the project has them (case and surrounding spaces do not matter).

    ``state`` is ``stored`` for a new fact, ``updated`` when something differed, ``unchanged``
    otherwise, so a batch can be sent again safely. ``invalid_at`` ends a fact; leaving it out
    never revives one. ``supersedes`` ends other facts of the project at this one's
    ``valid_at``.

    The batch is stored as a whole or not at all. 404: no such project. 409: an id belongs to
    another project. 503: the embedder cannot be reached or refuses; send the batch again later.
    """
    await asyncio.to_thread(require_project, req.project_id)
    if any((f.session_id or "").startswith((DOC_SAGA_PREFIX, SWEEP_PREFIX)) for f in req.facts):
        # The next upload of that document would take the fact with it.
        raise HTTPException(status_code=400, detail="session_id is the one of a document")
    try:
        states = await store_facts(graphiti, req.project_id, req.facts, api_user.username)
        return {"facts": states, "instance": await asyncio.to_thread(instance_id)}
    except ForeignFact as e:
        raise HTTPException(status_code=409, detail=str(e))
    except EmbedderUnavailable as e:
        logger.warning("Facts not stored, the embedder is unavailable: %s", e)
        raise HTTPException(status_code=503, detail=f"embedder unavailable: {e}")
    except Exception:
        logger.exception("Graph operation failed")
        raise HTTPException(status_code=500, detail="internal error")


# ── Lineage ──────────────────────────────────────────────────────────────


@router.get("/edges/{edge_uuid}/lineage")
async def get_edge_lineage(
    edge_uuid: str,
    graphiti: Graphiti = Depends(get_graphiti),
    api_user: DBUser = Depends(verify_caller),
):
    """Get episodes that supported a relationship edge (API key or signed-in session)."""
    try:
        edge = await _get_edge(graphiti, edge_uuid)

        episodes = []
        if edge.episodes:
            episodes = await graphiti.nodes.episode.get_by_uuids(edge.episodes)
            # The uuid list is stored on the edge, so it is only as trustworthy as whatever
            # wrote it. Scope the result to the edge's own project rather than returning
            # whatever the list happens to name.
            episodes = enforce_scope(episodes, project_of(edge.group_id), "edge lineage")
        # The dashboard says between whom the fact is, and an edge knows only their uuids.
        ends = await graphiti.nodes.entity.get_by_uuids([edge.source_node_uuid, edge.target_node_uuid])
        names = {n.uuid: n.name for n in ends}
        return {
            "status": "success",
            "edge": {
                **edge.model_dump(),
                "source_node_name": names.get(edge.source_node_uuid),
                "target_node_name": names.get(edge.target_node_uuid),
            },
            "episodes": [ep.model_dump() for ep in episodes],
        }
    except HTTPException:
        raise
    except Exception:
        logger.exception("Graph operation failed")
        raise HTTPException(status_code=500, detail="internal error")


# ── Invalidate ─────────────────────────────────────────────────────────────


@router.post("/edges/{edge_uuid}/invalidate")
async def invalidate_edge(
    edge_uuid: str,
    req: InvalidateEdgeRequest | None = None,
    graphiti: Graphiti = Depends(get_graphiti),
    api_user: DBUser = Depends(verify_caller),
):
    """Mark a relationship fact no longer true (temporal invalidation, not deletion).

    Sets ``invalid_at``/``expired_at`` so the fact drops out of current-state search but
    stays in the graph for historical/lineage queries (API key or signed-in session). The body
    is optional; its ``reason`` is kept on the edge and shows up in its ``attributes``.
    """
    try:
        edge = await _get_edge(graphiti, edge_uuid)

        # ponytail: direct Cypher SET of just the temporal fields. edge.save() would re-run
        # setRelationshipVectorProperty with a null fact_embedding (not hydrated by get_by_uuid)
        # and crash Neo4j — this touches only invalid_at/expired_at.
        now = datetime.now(timezone.utc)
        reason = req.reason if req else None
        # A fact that has ended keeps its dates: a second click is not when it stopped being true.
        over = edge.expired_at or edge.invalid_at and edge.invalid_at <= now
        ended = edge.invalid_at if edge.invalid_at and over else now
        learned = edge.expired_at or now
        await graphiti.driver.execute_query(
            "MATCH ()-[e:RELATES_TO {uuid: $uuid}]->() "
            "SET e.invalid_at = $ended, e.expired_at = $learned"
            + (", e.invalidation_reason = $reason" if reason else ""),
            uuid=edge_uuid,
            ended=ended,
            learned=learned,
            reason=reason,
        )
        await alog_edges(project_of(edge.group_id), [edge_uuid])
        await forget_ended(graphiti, [edge_uuid], rewrite=edge.expired_at is None)
        return {
            "status": "success",
            "message": f"Relationship {edge_uuid} invalidated",
            "edge": {
                "uuid": edge_uuid,
                "fact": edge.fact,
                "invalid_at": ended.isoformat(),
                "expired_at": learned.isoformat(),
                "reason": reason,
            },
        }
    except HTTPException:
        raise
    except Exception:
        logger.exception("Graph operation failed")
        raise HTTPException(status_code=500, detail="internal error")


# ── Delete ───────────────────────────────────────────────────────────────


def _forget_chunk(project_id: str, episode: EpisodicNode) -> None:
    """The part of a document that was this episode is not in memory any more: the next upload
    must send it again, and not take it for one that is there."""
    if not episode.name.startswith("Document "):  # see ingest_and_auto_process
        return
    doc_id = episode.name.removeprefix("Document ").split(" (part ")[0]
    with SessionLocal.begin() as db:
        db.query(DBKbDocumentChunk).filter(
            DBKbDocumentChunk.project_id == project_id,
            DBKbDocumentChunk.doc_id == doc_id,
            DBKbDocumentChunk.chunk_sha256 == hashlib.sha256(episode.content.encode()).hexdigest(),
        ).delete(synchronize_session=False)


@router.delete("/episodes/{episode_uuid}")
async def delete_episode(
    episode_uuid: str,
    graphiti: Graphiti = Depends(get_graphiti),
    api_user: DBUser = Depends(verify_caller),
):
    """Delete an episode with the facts that only it says (API key or signed-in session)."""
    try:
        episodes = await graphiti.nodes.episode.get_by_uuids([episode_uuid])
        if not episodes:
            raise HTTPException(status_code=404, detail="Episode not found")

        # Read before deleting: afterwards nothing says which edges went with the episode.
        touched = await episode_edge_candidates(graphiti, episode_uuid)
        try:
            await remove_episode(graphiti, episode_uuid, touched)
        finally:  # a mirror asks for each and sees what is left, also after half of it
            await alog_edges(project_of(episodes[0].group_id), touched)
        await asyncio.to_thread(_forget_chunk, project_of(episodes[0].group_id), episodes[0])
        return {
            "status": "success",
            "message": f"Episode {episode_uuid} deleted successfully",
        }
    except HTTPException:
        raise
    except Exception:
        logger.exception("Graph operation failed")
        raise HTTPException(status_code=500, detail="internal error")


@router.delete("/entities/{entity_uuid}")
async def delete_entity(
    entity_uuid: str,
    graphiti: Graphiti = Depends(get_graphiti),
    api_user: DBUser = Depends(verify_caller),
):
    """Delete an entity node (API key or signed-in session)."""
    try:
        entities = await graphiti.nodes.entity.get_by_uuids([entity_uuid])
        if not entities:
            raise HTTPException(status_code=404, detail="Entity not found")

        # ponytail: direct Cypher, not graphiti.nodes.entity.delete_by_uuids. graphiti 0.29.2
        # wraps that delete in CALL {...} IN TRANSACTIONS, which Neo4j only accepts in an
        # auto-commit transaction, and driver.execute_query always opens a managed one, so it
        # failed (500) for every uuid. One node needs no batching anyway.
        touched = await entity_edge_uuids(graphiti, entity_uuid)
        try:
            await delete_facts(graphiti, touched)  # also from the summaries of the entities beside it
            await graphiti.driver.execute_query(
                "MATCH (n:Entity {uuid: $uuid}) DETACH DELETE n", uuid=entity_uuid
            )
        finally:  # a mirror asks for each and sees what is left, also after half of it
            await alog_edges(project_of(entities[0].group_id), touched)
        return {
            "status": "success",
            "message": f"Entity {entity_uuid} deleted successfully",
        }
    except HTTPException:
        raise
    except Exception:
        logger.exception("Graph operation failed")
        raise HTTPException(status_code=500, detail="internal error")


@router.delete("/edges/{edge_uuid}")
async def delete_edge(
    edge_uuid: str,
    graphiti: Graphiti = Depends(get_graphiti),
    api_user: DBUser = Depends(verify_caller),
):
    """Delete a relationship edge (API key or signed-in session)."""
    try:
        edge = await _get_edge(graphiti, edge_uuid)

        await delete_facts(graphiti, [edge_uuid])
        await alog_edges(project_of(edge.group_id), [edge_uuid])
        return {
            "status": "success",
            "message": f"Relationship {edge_uuid} deleted successfully",
        }
    except HTTPException:
        raise
    except Exception:
        logger.exception("Graph operation failed")
        raise HTTPException(status_code=500, detail="internal error")

