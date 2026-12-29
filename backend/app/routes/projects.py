import asyncio
import logging
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from uuid import uuid4

from fastapi import APIRouter, Depends, HTTPException, Query, Response, status
from graphiti_core import Graphiti
from sqlalchemy.orm import Session

from app.auth import get_current_user, verify_caller
from app.config import settings
from app.dependencies import get_db, get_graphiti
from app.groups import SEP, enforce_scope, forget_groups, resolve_group_ids, scope_error
from app.models.database import (
    DBFactChange,
    DBIngestionJob,
    DBKbDocument,
    DBKbDocumentChunk,
    DBProject,
    DBProjectTokenUsage,
    DBQueueItem,
    DBRetrievalStats,
    DBUser,
    end_before,
    instance_id,
    utcnow,
)
from app.models.schemas import ProjectCreate, ProjectCreated, ProjectResponse, ProjectUpdate
from app.routes.code import BodyLimitRoute
from app.services import code_index
from app.services.communities import communities_of
from app.services.fact_log import hydrate_edges, latest_seq, log_reset, read_changes
from app.services.queue import COMMUNITIES, publish
from app.services.work import forget_items

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/projects", tags=["Projects"], route_class=BodyLimitRoute)


def _project_response(p: DBProject) -> ProjectResponse:
    return ProjectResponse(id=p.id, name=p.name, created_at=p.created_at.isoformat())


def _created_response(p: DBProject) -> ProjectCreated:
    return ProjectCreated(**_project_response(p).model_dump(), instance=instance_id())


@router.post("", response_model=ProjectCreated, status_code=status.HTTP_201_CREATED)
def create_project(
    req: ProjectCreate,
    response: Response,
    db: Session = Depends(get_db),
    _: DBUser = Depends(verify_caller),
):
    """Create a project, or return the one already there (200) — so an agent provisioning its
    own project can retry safely. Accepts an API key as well as the session JWT.

    ``instance`` is a random id of this server's database, made once. ``features`` names what
    the server can do beyond its first version, so a client need not probe for it."""
    # The id becomes a Graphiti group_id and the primary key, so reject anything Graphiti will
    # refuse later: a bad id cannot be renamed afterwards.
    if problem := scope_error(req.id, "project_id"):
        raise HTTPException(status_code=400, detail=problem)
    existing = db.query(DBProject).filter(DBProject.id == req.id).first()
    if existing:
        response.status_code = status.HTTP_200_OK
        return _created_response(existing)
    if req.id.endswith("_"):
        # "qc_" with the agent "x" and "qc" with the agent "_x" would be one group of the graph.
        raise HTTPException(status_code=400, detail="project_id must not end with '_'")

    project = DBProject(id=req.id, name=req.name or req.id)
    db.add(project)
    db.commit()
    db.refresh(project)
    return _created_response(project)


@router.get("", response_model=list[ProjectResponse])
def list_projects(
    db: Session = Depends(get_db),
    _: DBUser = Depends(verify_caller),
):
    """List every project, newest first."""
    return [
        _project_response(p)
        for p in db.query(DBProject).order_by(DBProject.created_at.desc()).all()
    ]


@router.put("/{project_id}", response_model=ProjectResponse)
def rename_project(
    project_id: str,
    req: ProjectUpdate,
    db: Session = Depends(get_db),
    _: DBUser = Depends(get_current_user),
):
    """Rename a project. The id is fixed — it is the graph's group id."""
    project = db.query(DBProject).filter(DBProject.id == project_id).first()
    if not project:
        raise HTTPException(status_code=404, detail=f"Project with ID '{project_id}' not found")
    if not req.name.strip():
        raise HTTPException(status_code=400, detail="name must not be empty")
    project.name = req.name.strip()
    db.commit()
    return _project_response(project)


@router.get("/{project_id}/memories")
async def get_memories(
    project_id: str,
    agent_id: str | None = None,
    limit: int = Query(200, ge=1, le=1000),
    cursor: str | None = Query(None, description="next_cursor from the previous page"),
    graphiti: Graphiti = Depends(get_graphiti),
    api_user: DBUser = Depends(verify_caller),
):
    """Get project memories one page at a time (API key or signed-in session). Optionally
    scope to one agent.

    The two lists must come back as a **consistent graph**: every edge returned has both of its
    endpoints in ``entities``. That is not automatic, and getting it wrong is what broke the 3D
    view on any project big enough to be worth looking at.

    One ``limit`` used to slice both lists independently, and the lists are different lengths.
    A project with 505 entities and 894 edges returned entities 0-199 and edges 0-199 — and
    those 200 edges reference endpoints drawn from all 505, so most of them named nodes the
    caller never received. Measured on real data at that ratio: **70% of the returned edges
    pointed at a missing node.**

    The two renderers then failed in opposite ways, which is why this went unnoticed. React Flow
    silently declines to draw an edge whose endpoints it does not have, so the 2D view looked
    correct while hiding most of the project's relations. d3-force, under the 3D view, *throws*
    ``node not found`` — asynchronously, on the simulation's first tick — so the animation loop
    died with every node still at the origin and the whole graph rendered as one sphere.

    So ``entities`` is the entity page **plus every endpoint the edge page names**, and can
    exceed ``limit``; ``returned_entities`` says what actually came back.

    Paging is keyset on uuid (graphiti's own ``uuid_cursor``), pushed into Neo4j: each page
    reads ``limit`` rows through the uuid index instead of loading the whole project into
    memory and slicing it. The edge and entity lists are different lengths, so ``next_cursor``
    carries a position in each (``<edge>|<entity>``, ``~`` once a list is exhausted); pass it
    back unchanged. It is null when both lists are done.
    """
    edge_at, entity_at = _parse_memories_cursor(cursor)
    try:
        gids = await resolve_group_ids(project_id, agent_id)
        raw_edges = (
            [] if edge_at == _DONE
            else await graphiti.edges.entity.get_by_group_ids(gids, limit, edge_at)
        )
        entity_page = [] if entity_at == _DONE else enforce_scope(
            await graphiti.nodes.entity.get_by_group_ids(gids, limit, entity_at),
            project_id, "/memories entities",
        )
        edges = enforce_scope(raw_edges, project_id, "/memories edges")

        nodes = {n.uuid: n for n in entity_page}
        wanted = {e.source_node_uuid for e in edges} | {e.target_node_uuid for e in edges}
        missing = sorted(wanted - nodes.keys())
        if missing:
            for n in enforce_scope(
                await graphiti.nodes.entity.get_by_uuids(missing), project_id, "/memories endpoints"
            ):
                nodes[n.uuid] = n
        # An edge whose endpoint is not in the project's graph — a node delete that failed half
        # way leaves these — cannot be rendered: it is exactly the shape that kills d3-force.
        usable = [
            e for e in edges if e.source_node_uuid in nodes and e.target_node_uuid in nodes
        ]
        if len(usable) != len(edges):
            # Loud, because this is damage to the graph rather than a paging artefact: a fact
            # exists whose subject or object is gone, and it will never render anywhere.
            logger.warning(
                "Project %s has %d edge(s) whose endpoints are missing from the graph; "
                "they cannot be rendered and were withheld",
                project_id,
                len(edges) - len(usable),
            )

        totals = await graphiti.driver.execute_query(
            """
            CALL { MATCH (n:Entity) WHERE n.group_id IN $gids RETURN count(n) AS entities }
            CALL { MATCH ()-[e:RELATES_TO]->() WHERE e.group_id IN $gids RETURN count(e) AS edges }
            RETURN entities, edges
            """,
            gids=gids,
        )
        total = totals.records[0] if totals.records else {"entities": 0, "edges": 0}
        # Each position follows its raw page, so withheld edges do not end paging early.
        edge_next = raw_edges[-1].uuid if len(raw_edges) == limit else _DONE
        entity_next = entity_page[-1].uuid if len(entity_page) == limit else _DONE
        return {
            "status": "success",
            "total_entities": total["entities"],
            "total_edges": total["edges"],
            "limit": limit,
            "next_cursor": (
                None if edge_next == entity_next == _DONE else f"{edge_next}|{entity_next}"
            ),
            "returned_entities": len(nodes),
            "entities": [n.model_dump() for n in nodes.values()],
            "edges": [e.model_dump() for e in usable],
        }
    except Exception:
        logger.exception("Project graph operation failed")
        raise HTTPException(status_code=500, detail="internal error")


_DONE = "~"


def _parse_memories_cursor(cursor: str | None) -> tuple[str | None, str | None]:
    """(edge position, entity position): None = from the start, ``_DONE`` = exhausted."""
    if not cursor:
        return None, None
    edge_at, sep, entity_at = cursor.partition("|")
    if not sep or not edge_at or not entity_at:
        raise HTTPException(status_code=400, detail="cursor is not a next_cursor value")
    return edge_at, entity_at


def _parse_episode_cursor(cursor: str | None) -> tuple[datetime, str] | None:
    """``<ISO created_at>|<uuid>`` as returned in ``next_cursor``."""
    if not cursor:
        return None
    stamp, sep, uuid = cursor.rpartition("|")
    try:
        if not sep or not uuid:
            raise ValueError(cursor)
        ts = datetime.fromisoformat(stamp)
    except ValueError:
        raise HTTPException(status_code=400, detail="cursor is not a next_cursor value")
    # Graphiti stores zoned datetimes, and Neo4j compares a zoned value with a naive one as
    # null, which would silently return an empty page.
    return (ts if ts.tzinfo else ts.replace(tzinfo=timezone.utc)), uuid


@router.get("/{project_id}/episodes")
async def get_episodes(
    project_id: str,
    agent_id: str | None = None,
    limit: int = Query(100, ge=1, le=1000),
    cursor: str | None = Query(None, description="next_cursor from the previous page"),
    graphiti: Graphiti = Depends(get_graphiti),
    api_user: DBUser = Depends(verify_caller),
):
    """Get project episodes, newest first, one page at a time (API key or signed-in session).
    Optionally scope to one agent.

    Keyset on ``(created_at, uuid)`` in Cypher, so a page reads ``limit`` rows through the
    ``created_at`` index rather than loading every episode to sort and slice in Python.
    """
    after = _parse_episode_cursor(cursor)
    try:
        gids = await resolve_group_ids(project_id, agent_id)
        res = await graphiti.driver.execute_query(
            """
            MATCH (e:Episodic) WHERE e.group_id IN $gids
            WITH e, coalesce(e.created_at, datetime({epochMillis: 0})) AS ts
            WHERE $ts IS NULL OR ts < $ts OR (ts = $ts AND e.uuid < $uuid)
            RETURN e.uuid AS uuid, ts AS created_at
            ORDER BY ts DESC, e.uuid DESC
            LIMIT $limit
            """,
            gids=gids,
            ts=after[0] if after else None,
            uuid=after[1] if after else None,
            limit=limit,
        )
        order = [r["uuid"] for r in res.records]
        stamps = {r["uuid"]: r["created_at"] for r in res.records}
        by_uuid = {
            ep.uuid: ep
            for ep in enforce_scope(
                await graphiti.nodes.episode.get_by_uuids(order), project_id, "/episodes"
            )
        }
        page = [by_uuid[u] for u in order if u in by_uuid]
        count = await graphiti.driver.execute_query(
            "MATCH (e:Episodic) WHERE e.group_id IN $gids RETURN count(e) AS n", gids=gids
        )
        next_cursor = None
        if len(order) == limit:
            last = order[-1]
            stamp = stamps[last]
            stamp = stamp.to_native() if hasattr(stamp, "to_native") else stamp
            next_cursor = f"{stamp.isoformat()}|{last}"
        return {
            "status": "success",
            "total": count.records[0]["n"] if count.records else 0,
            "limit": limit,
            "next_cursor": next_cursor,
            "episodes": [ep.model_dump() for ep in page],
        }
    except Exception:
        logger.exception("Project graph operation failed")
        raise HTTPException(status_code=500, detail="internal error")


# ── Fact mirror: snapshot + feed ─────────────────────────────────────────


@router.get("/{project_id}/facts/snapshot")
async def get_fact_snapshot(
    project_id: str,
    cursor: str | None = Query(None, description="next_cursor from the previous page"),
    limit: int = Query(500, ge=1, le=1000),
    graphiti: Graphiti = Depends(get_graphiti),
    api_user: DBUser = Depends(verify_caller),
):
    """Every current fact of the project, paged by uuid, for a client building its mirror.

    The first page (no ``cursor``) also returns ``feed_after``: the feed position taken
    *before* reading. A client pages the snapshot to the end, then follows
    ``/facts/feed?after=<feed_after>``. Changes made while it was paging show up in the feed
    as well, which is harmless because applying a fact twice changes nothing.

    ``instance`` names the database. When it differs from the one a mirror was built from, the
    data behind this address was recreated: drop the mirror and page the snapshot again.
    """
    try:
        feed_after = await asyncio.to_thread(latest_seq, project_id) if cursor is None else None
        gids = await resolve_group_ids(project_id)
        raw = await graphiti.edges.entity.get_by_group_ids(gids, limit, cursor)
        facts = await hydrate_edges(graphiti, project_id, [e.uuid for e in raw])
        return {
            "status": "success",
            "instance": await asyncio.to_thread(instance_id),
            "feed_after": feed_after,
            "next_cursor": raw[-1].uuid if len(raw) == limit else None,
            "facts": [facts[e.uuid] for e in raw if e.uuid in facts],
        }
    except Exception:
        logger.exception("Project graph operation failed")
        raise HTTPException(status_code=500, detail="internal error")


@router.get("/{project_id}/facts/feed")
async def get_fact_feed(
    project_id: str,
    after: int = Query(0, ge=0, le=2**63 - 1, description="the last seq already applied"),
    limit: int = Query(500, ge=1, le=1000),
    graphiti: Graphiti = Depends(get_graphiti),
    api_user: DBUser = Depends(verify_caller),
):
    """Facts that changed after ``after``, in commit order (API key or signed-in session).

    Each change is ``{seq, op, uuid, fact}``:

    - ``upsert``: the fact exists; ``fact`` is its current state, including ``invalid_at`` /
      ``expired_at`` when it was invalidated.
    - ``delete``: the fact is gone.
    - ``reset``: the project's memory was flushed; drop every fact held for it before applying
      the changes that follow.

    Continue with ``after=next_after`` while ``has_more`` is true. No change is ever skipped:
    ``seq`` is assigned after the graph write commits. Start from ``/facts/snapshot``, not
    from ``after=0``, because changes made before this log existed are not in it. A position is
    only good for the database it came from: start over when ``instance`` changes, and when
    ``next_after`` is below the ``after`` you sent. That is a database restored from a backup,
    which has the same ``instance`` and lacks what came after it.
    """
    try:
        restored = await asyncio.to_thread(end_before, DBFactChange, after)
        rows = await asyncio.to_thread(read_changes, project_id, after, limit)
        # Only the last row per edge matters; earlier ones describe states already replaced.
        last_seq = {}
        for seq, uuid in rows:
            if uuid is not None:
                last_seq[uuid] = seq
        facts = await hydrate_edges(graphiti, project_id, sorted(last_seq))
        changes = []
        for seq, uuid in rows:
            if uuid is None:
                changes.append({"seq": seq, "op": "reset", "uuid": None, "fact": None})
            elif last_seq.get(uuid) == seq:
                fact = facts.get(uuid)
                changes.append(
                    {"seq": seq, "op": "upsert" if fact else "delete", "uuid": uuid, "fact": fact}
                )
        return {
            "status": "success",
            "instance": await asyncio.to_thread(instance_id),
            "next_after": (
                restored if restored is not None
                else rows[-1][0] if rows
                else min(after, await asyncio.to_thread(latest_seq, project_id))
            ),
            "has_more": len(rows) == limit,
            "changes": changes,
        }
    except Exception:
        logger.exception("Project graph operation failed")
        raise HTTPException(status_code=500, detail="internal error")


async def _flush_project_graph(
    project_id: str, graphiti: Graphiti, db: Session
) -> tuple[dict[str, int], dict[str, int]]:
    """Delete a project's graph and mark it flushed. Shared by flush + delete.

    Queued work goes with its rows, and the worker drops a job that it has taken already but whose
    row is gone. ``memory_flushed_at`` does the same for rows that an older version has left there.

    What that does not cover is a job already past its staleness check when the flush lands: it
    finishes and writes into the cleared graph. The window is one job per consumer rather than
    the whole backlog, and closing it properly would need coordination this service does not
    have. Flush again if `/admin/metrics` shows work was in flight.

    Returns (graph node counts by label, deleted row counts by table).
    """
    # Graph: the bare project id plus every agent subgroup under it. Matched by the same rule
    # resolve_group_ids reads with, so nothing scoped to this project can be missed.
    prefix = f"{project_id}{SEP}"
    res = await graphiti.driver.execute_query(
        """
        MATCH (n) WHERE n.group_id = $pid OR n.group_id STARTS WITH $prefix
        WITH n, labels(n) AS ls
        DETACH DELETE n
        RETURN ls
        """,
        pid=project_id,
        prefix=prefix,
    )
    graph_deleted: dict[str, int] = {}
    for record in res.records:
        for label in record["ls"] or ["(unlabelled)"]:
            graph_deleted[label] = graph_deleted.get(label, 0) + 1

    def _delete_rows() -> dict[str, int]:
        counts = {
            # Same transaction as the rest, so a partial cleanup cannot leave the graph empty and
            # the stamp unset.
            "projects_flushed": db.query(DBProject)
            .filter(DBProject.id == project_id)
            .update(
                {"memory_flushed_at": utcnow()}, synchronize_session=False
            ),
            "ingestion_jobs": db.query(DBIngestionJob)
            .filter(
                (DBIngestionJob.group_id == project_id)
                # Escaped: LIKE takes each "_" for any character, so clearing "app" took the
                # jobs of "app-web" as well.
                | (DBIngestionJob.group_id.startswith(prefix, autoescape=True))
            )
            .delete(synchronize_session=False),
            # What stops them from refilling the graph. Left there they would also answer
            # "pending", keep the text of the messages, and refuse the same job id sent again.
            "queued": db.query(DBQueueItem)
            .filter(DBQueueItem.project_id == project_id)
            .delete(synchronize_session=False),
            # The document index goes with the graph it indexes — on flush as well as on
            # delete, which is why it belongs in the shared sweep. Its rows name episodes the
            # Cypher above just removed, so keeping them would list documents whose memory no
            # longer exists, and being trustworthy about what memory holds is the only reason
            # the table exists. Unlike the two ledgers, this is not a record of something that
            # happened; re-uploading is the way back.
            "kb_documents": db.query(DBKbDocument)
            .filter(DBKbDocument.project_id == project_id)
            .delete(synchronize_session=False),
            "summaries": forget_items(db, project_id, ("summary",)),  # they are memory
        }
        db.query(DBKbDocumentChunk).filter(
            DBKbDocumentChunk.project_id == project_id
        ).delete(synchronize_session=False)
        forget_groups(db, project_id)
        # Mirrors (kode) read this as "drop every fact you hold for the project".
        log_reset(db, project_id)
        db.commit()
        return counts

    try:
        rows = await asyncio.to_thread(_delete_rows)
    except Exception:
        # The graph is already gone at this point, so say so rather than implying nothing
        # happened — a retry is safe and is what clears the remaining rows.
        db.rollback()
        logger.exception("Project %s: graph deleted but queue rows failed", project_id)
        raise HTTPException(
            status_code=500,
            detail="Graph data was deleted but the project's queue rows were not. Retry this "
                   "call to finish; it is safe to repeat.",
        )
    return graph_deleted, rows


@router.delete("/{project_id}/memory")
async def flush_project_memory(
    project_id: str,
    confirm: str = Query(
        ...,
        description="Repeat the project id here to confirm. Irreversible; there is no backup.",
    ),
    graphiti: Graphiti = Depends(get_graphiti),
    caller: DBUser = Depends(verify_caller),
    db: Session = Depends(get_db),
):
    """Wipe a project's memory but keep the project itself.

    Same graph sweep as ``delete_project`` — every episode, entity, fact and community under
    the project id and its agent subgroups — without dropping the project row. Use it when a
    project's memory is wrong or was seeded with junk and you want to start it over rather than
    recreate it.

    ``project_token_usage`` and ``retrieval_stats`` are deliberately kept: they record money
    already spent and reads already served, and that history stays true after a flush. Shared
    conversations and plans (``/work``) are kept too; the summaries of conversations are memory.

    ``confirm`` has to repeat the id, for the same reason it does on delete: the destructive
    parameter is in the path, and there is no undo and no backup.
    """
    if confirm != project_id:
        raise HTTPException(
            status_code=400,
            detail=f"confirm must repeat the project id exactly (got {confirm!r}, "
                   f"expected {project_id!r}). Nothing was deleted.",
        )
    project = db.query(DBProject).filter(DBProject.id == project_id).first()
    if project is None:
        raise HTTPException(status_code=404, detail="Project not found")

    graph_deleted, rows = await _flush_project_graph(project_id, graphiti, db)
    logger.warning(
        "Project %r memory flushed by %r: graph %s, rows %s",
        project_id, caller.username, graph_deleted, rows,
    )
    return {
        "status": "success",
        "project_id": project_id,
        "deleted": {"graph_nodes": graph_deleted, "rows": rows},
        "note": "The project still exists — only its memory is gone.",
    }


@router.delete("/{project_id}")
async def delete_project(
    project_id: str,
    confirm: str = Query(
        ...,
        description="Repeat the project id here to confirm. Irreversible; there is no backup.",
    ),
    graphiti: Graphiti = Depends(get_graphiti),
    admin_user: DBUser = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Delete a project and everything scoped to it. Session JWT only (not API keys), irreversible.

    Exists because deleting the database row by hand — the only option before this — leaves a
    trap. ``create_project`` checks the ``projects`` table for a clashing id and nothing else,
    while every ``group_id`` in the graph is derived purely from the id string. So a hand-deleted
    project whose id is later reused hands the new project the old one's entire graph, silently
    and with the scope checks all passing, because as far as they can tell the data does belong
    to that project id. Tidiness is the lesser reason for this endpoint.

    The graph and queue sweep is ``_flush_project_graph`` — the same one
    ``DELETE /projects/{id}/memory`` uses. What is left here is the metadata a flush keeps.

    ``confirm`` has to repeat the id. It is not ceremony: the destructive parameter is in the
    path, where a mistyped or shell-completed value is easy to submit, and there is no undo and
    no backup.
    """
    if confirm != project_id:
        raise HTTPException(
            status_code=400,
            detail=f"confirm must repeat the project id exactly (got {confirm!r}, "
                   f"expected {project_id!r}). Nothing was deleted.",
        )
    project = db.query(DBProject).filter(DBProject.id == project_id).first()
    if project is None:
        raise HTTPException(status_code=404, detail="Project not found")

    graph_deleted, rows = await _flush_project_graph(project_id, graphiti, db)

    # kode uses the project id as the code index repo_key, so the project's code chunks would
    # otherwise outlive it. Not part of a flush: code is not memory, and the project still uses it.
    try:
        code = await code_index.delete_repo(graphiti.driver, project_id)
    except Exception:
        logger.exception("Project %s: graph deleted but code index was not", project_id)
        raise HTTPException(
            status_code=500,
            detail="Graph data was deleted but the project's code index was not. Retry this "
                   "call to finish; it is safe to repeat.",
        )
    rows["code_chunks"] = code["deleted_chunks"]
    rows["code_files"] = code["deleted_files"]

    def _delete_rows() -> dict[str, int]:
        counts = {
            "project_token_usage": db.query(DBProjectTokenUsage)
            .filter(DBProjectTokenUsage.project_id == project_id)
            .delete(synchronize_session=False),
            "retrieval_stats": db.query(DBRetrievalStats)
            .filter(DBRetrievalStats.project_id == project_id)
            .delete(synchronize_session=False),
            # Someone may make a project of this name again; the machines then hear of it.
            "work_items": forget_items(db, project_id),
        }
        # What was sent while the rest was deleted, or a new project of this name would get it.
        db.query(DBQueueItem).filter(DBQueueItem.project_id == project_id).delete(
            synchronize_session=False
        )
        db.delete(project)
        counts["projects"] = 1
        db.commit()
        return counts

    try:
        rows |= await asyncio.to_thread(_delete_rows)
    except Exception:
        # The graph is already gone at this point, so say so rather than implying nothing
        # happened — a retry is safe and is what clears the remaining rows.
        db.rollback()
        logger.exception("Project %s: graph deleted but metadata rows failed", project_id)
        raise HTTPException(
            status_code=500,
            detail="Graph data was deleted but the project's metadata rows were not. Retry this "
                   "call to finish; it is safe to repeat.",
        )

    logger.warning(
        "Project %r deleted by %r: graph %s, rows %s",
        project_id, admin_user.username, graph_deleted, rows,
    )
    return {
        "status": "success",
        "project_id": project_id,
        "deleted": {"graph_nodes": graph_deleted, "rows": rows},
        "note": "The project id is now free to reuse — its graph carries none of the old data.",
    }


# ── Change history ───────────────────────────────────────────────────────


@router.get("/{project_id}/changes")
async def get_changes(
    project_id: str,
    agent_id: str | None = None,
    days: int = Query(30, ge=1, le=3650),
    limit: int = Query(100, ge=1, le=1000),
    offset: int = Query(0, ge=0, le=2**63 - 1),
    graphiti: Graphiti = Depends(get_graphiti),
    api_user: DBUser = Depends(verify_caller),
):
    """Facts this project used to believe and no longer does (API key or signed-in session).

    Reads what the graph already records and nothing else showed: ``expired_at`` is stamped
    when a fact stops being current, either by POST /edges/{uuid}/invalidate or automatically
    during ingestion, when extraction finds a new fact contradicting an old one. Both paths
    keep the old edge and mark it rather than deleting it, so the history is there — until now
    with no way to read it. Every other endpoint answers "what is true"; this one answers
    "what changed, and when did we stop believing it".

    ``valid_at``/``invalid_at`` are when the fact itself held; ``expired_at`` is when this
    system learned otherwise. Keeping them distinct is the point: "true until March" and
    "we found out in July" are different answers, and a single timestamp cannot give both.

    ``total`` counts all of them in these ``days``, not only those in this answer. While
    ``has_more`` is true the next ones come with ``offset`` raised by ``limit``.
    """
    try:
        gids = await resolve_group_ids(project_id, agent_id)
        since = datetime.now(timezone.utc) - timedelta(days=days)
        # Only superseded edges are of interest, so the WHERE does the work in Cypher rather
        # than fetching every edge and filtering in Python.
        ended = """
            MATCH (src:Entity)-[e:RELATES_TO]->(tgt:Entity)
            WHERE e.group_id IN $gids AND (e.expired_at >= $since
              // Its end was known before it came, and nothing touches a fact when it does.
              OR e.expired_at IS NULL AND e.invalid_at >= $since AND e.invalid_at <= $now)
            """
        now = datetime.now(timezone.utc)
        counted = await graphiti.driver.execute_query(
            ended + "RETURN count(e) AS total", gids=gids, since=since, now=now,
        )
        total = counted.records[0]["total"] if counted.records else 0
        res = await graphiti.driver.execute_query(
            ended + """
            RETURN e.uuid AS uuid, e.fact AS fact, e.group_id AS group_id,
                   e.valid_at AS valid_at, e.invalid_at AS invalid_at,
                   coalesce(e.expired_at, e.invalid_at) AS expired_at,
                   src.name AS source, tgt.name AS target
            ORDER BY expired_at DESC, e.uuid
            SKIP $offset LIMIT $limit
            """,
            gids=gids,
            since=since,
            now=now,
            offset=offset,
            limit=limit,
        )

        def iso(v):
            return v.isoformat() if hasattr(v, "isoformat") else v

        # Same second pass every other read gets: the query is scoped, and this proves it was.
        rows = enforce_scope(
            [SimpleNamespace(**dict(r)) for r in res.records], project_id, "/changes"
        )
        return {
            "status": "success",
            "since": since.isoformat(),
            "days": days,
            "total": total,
            "has_more": offset + len(res.records) < total,
            "group_ids": gids,
            "changes": [
                {
                    "uuid": r.uuid,
                    "fact": r.fact,
                    "source": r.source,
                    "target": r.target,
                    # When the fact held.
                    "valid_at": iso(r.valid_at),
                    "invalid_at": iso(r.invalid_at),
                    # When this system stopped treating it as current.
                    "superseded_at": iso(r.expired_at),
                }
                for r in rows
            ],
        }
    except Exception:
        logger.exception("Project graph operation failed")
        raise HTTPException(status_code=500, detail="internal error")


# ── Sagas ────────────────────────────────────────────────────────────────


@router.post("/{project_id}/sagas/run")
async def run_sagas(
    project_id: str,
    agent_id: str | None = None,
    graphiti: Graphiti = Depends(get_graphiti),
    api_user: DBUser = Depends(verify_caller),
):
    """Summarise every saga in the project (API key or signed-in session). Optionally scope to one agent.

    Reports per saga whether a summary actually resulted. The previous version answered
    "Summarized N sagas" using the number of sagas *found*, so a run that produced nothing
    still looked successful while the UI kept showing "not summarized yet" — the API and the
    UI contradicted each other and neither said why.

    graphiti.summarize_saga returns the saga untouched, logging only at INFO, when no episode
    is linked to it or when no episode is newer than the last run's watermark. Counting linked
    episodes here separates those two cases from an LLM that returned nothing.
    """
    if problem := scope_error(project_id, "project_id"):
        raise HTTPException(status_code=400, detail=problem)
    try:
        gids = await resolve_group_ids(project_id, agent_id)
        sagas = enforce_scope(
            await graphiti.nodes.saga.get_by_group_ids(gids), project_id, "/sagas/run"
        )
        results = []
        for saga in sagas:
            linked = await graphiti.driver.execute_query(
                "MATCH (:Saga {uuid: $u})-[:HAS_EPISODE]->(e:Episodic) RETURN count(e) AS c",
                u=saga.uuid,
            )
            episodes_linked = linked.records[0]["c"] if linked.records else 0
            try:
                updated = await graphiti.summarize_saga(saga.uuid)
            except Exception as e:
                logger.exception("Saga summarisation failed", extra={"saga": saga.name})
                results.append(
                    {
                        "name": saga.name,
                        "uuid": saga.uuid,
                        "episodes_linked": episodes_linked,
                        "summarized": False,
                        "problem": f"{type(e).__name__}: {e}",
                    }
                )
                continue

            # Read the summary back from Neo4j instead of trusting the returned object.
            # summarize_saga hands back the in-memory node it just wrote, so reporting from it
            # says "summarized" even when nothing is readable afterwards — which is precisely
            # what made this look fixed while the dashboard still showed nothing.
            check = await graphiti.driver.execute_query(
                "MATCH (s:Saga {uuid: $u}) RETURN s.summary AS summary", u=saga.uuid
            )
            persisted = (check.records[0].get("summary") if check.records else None) or ""
            summary = persisted.strip()
            problem = None
            if not summary and (updated.summary or "").strip():
                problem = "the summary was generated but did not persist to Neo4j"
                logger.error(
                    "Saga summary generated but not readable back: %s", saga.name
                )
            elif not summary:
                problem = (
                    "no episodes are linked to this saga, so there was nothing to summarise"
                    if episodes_linked == 0
                    else "the model returned an empty summary"
                )
                logger.warning(
                    "Saga produced no summary: %s (%d episodes linked)",
                    saga.name, episodes_linked,
                )
            results.append(
                {
                    "name": saga.name,
                    "uuid": saga.uuid,
                    "episodes_linked": episodes_linked,
                    "summarized": bool(summary),
                    "summary": updated.summary,
                    "last_summarized_at": (
                        updated.last_summarized_at.isoformat()
                        if updated.last_summarized_at
                        else None
                    ),
                    **({"problem": problem} if problem else {}),
                }
            )

        done = sum(1 for r in results if r["summarized"])
        return {
            "status": "success",
            "message": f"{done} of {len(sagas)} saga(s) have a summary.",
            "summarized": done,
            "total": len(sagas),
            "sagas": results,
        }
    except Exception:
        logger.exception("Project graph operation failed")
        raise HTTPException(status_code=500, detail="internal error")


@router.get("/{project_id}/sagas")
async def get_sagas(
    project_id: str,
    agent_id: str | None = None,
    graphiti: Graphiti = Depends(get_graphiti),
    api_user: DBUser = Depends(verify_caller),
):
    """Get project sagas (API key or signed-in session). Optionally scope to one agent.

    Each saga carries ``episodes_linked`` so "no rolling summary" can be told apart from "no
    episodes to summarise". Without it a client can only report that a summary is missing, not
    why, which is exactly the dead end the dashboard hit.
    """
    if problem := scope_error(project_id, "project_id"):
        raise HTTPException(status_code=400, detail=problem)
    try:
        gids = await resolve_group_ids(project_id, agent_id)
        # Read the saga rows with our own Cypher rather than graphiti.nodes.saga.get_by_group_ids.
        # Graphiti's Neo4j mapper (_saga_node_from_record in driver/neo4j/operations/saga_node_ops.py)
        # builds SagaNode from only uuid, name, group_id and created_at, silently dropping
        # summary and last_summarized_at even though its own RETURN clause selects them. The
        # summary is written correctly and does sit in Neo4j; every read through that mapper
        # just discards it, so the dashboard always showed "not summarized yet" no matter how
        # many times the button was pressed.
        res = await graphiti.driver.execute_query(
            """
            MATCH (s:Saga) WHERE s.group_id IN $gids
            OPTIONAL MATCH (s)-[:HAS_EPISODE]->(e:Episodic)
            RETURN s.uuid AS uuid, s.name AS name, s.group_id AS group_id,
                   s.created_at AS created_at, s.summary AS summary,
                   s.last_summarized_at AS last_summarized_at,
                   s.first_episode_uuid AS first_episode_uuid,
                   s.last_episode_uuid AS last_episode_uuid,
                   count(e) AS episodes_linked
            ORDER BY s.created_at DESC
            """,
            gids=gids,
        )
        out = []
        for r in res.records:
            summary = r.get("summary")
            out.append(
                {
                    "uuid": r["uuid"],
                    "name": r["name"],
                    "group_id": r["group_id"],
                    "created_at": str(r["created_at"]) if r.get("created_at") else None,
                    "summary": summary,
                    "summarized": bool((summary or "").strip()),
                    "last_summarized_at": (
                        str(r["last_summarized_at"]) if r.get("last_summarized_at") else None
                    ),
                    "first_episode_uuid": r.get("first_episode_uuid"),
                    "last_episode_uuid": r.get("last_episode_uuid"),
                    "episodes_linked": r["episodes_linked"],
                }
            )
        return {"status": "success", "sagas": out}
    except Exception:
        logger.exception("Project graph operation failed")
        raise HTTPException(status_code=500, detail="internal error")


# ── Communities ──────────────────────────────────────────────────────────


@router.post("/{project_id}/communities/build")
async def build_project_communities(
    project_id: str,
    agent_id: str | None = None,
    api_user: DBUser = Depends(verify_caller),
):
    """Queue a community rebuild. Returns immediately with a job id to poll.

    This used to run inline and took the whole service down with it. Community building
    summarises each cluster by repeatedly merging pairs of entity summaries through the LLM,
    which costs about one model call per entity — roughly 130 calls, or ten minutes, for a
    graph of 134 entities. Held open in an HTTP request that outlived the ingress timeout, the
    caller saw a hang while the work carried on saturating the LLM endpoint, so every other
    memory operation stalled behind it too.

    The existing communities stay until the new ones are complete, so a run that fails or is
    interrupted changes nothing (see services/communities.py).
    """
    if problem := scope_error(project_id, "project_id"):
        raise HTTPException(status_code=400, detail=problem)

    # Refuse here rather than queueing something the worker will only drop — a job that
    # accepts and then silently fails is worse than one that never accepted.
    if not settings.communities_enabled:
        raise HTTPException(
            status_code=503,
            detail=(
                "Community rebuilds are disabled (COMMUNITIES_ENABLED=false). A rebuild "
                "currently stalls the ingest worker and blocks all ingestion behind it."
            ),
        )

    # Rebuilds run one at a time on their own worker, so asking twice costs a wasted rebuild
    # rather than two rebuilds at a time.
    job_id = str(uuid4())
    await publish(
        {
            "job_id": job_id,
            "kind": COMMUNITIES,
            "project_id": project_id,
            "agent_id": agent_id,
            "message": None,
            "saga": None,
            "role": None,
            "reference_time": None,
            "username": api_user.username,
        }
    )
    return {
        "status": "success",
        "message": (
            "Community rebuild queued. Poll GET /memory/jobs/{job_id}, then read "
            "GET /projects/{id}/communities. Existing communities stay until the new ones are "
            "complete."
        ),
        "job_id": job_id,
    }


@router.get("/{project_id}/communities")
async def get_project_communities(
    project_id: str,
    agent_id: str | None = None,
    graphiti: Graphiti = Depends(get_graphiti),
    api_user: DBUser = Depends(verify_caller),
):
    """Get project communities (API key or signed-in session). Optionally scope to one agent."""
    try:
        gids = await resolve_group_ids(project_id, agent_id)
        communities = enforce_scope(
            await communities_of(graphiti.driver, gids), project_id, "/communities"
        )
        return {
            "status": "success",
            "communities": [c.model_dump() for c in communities],
        }
    except Exception:
        logger.exception("Project graph operation failed")
        raise HTTPException(status_code=500, detail="internal error")


@router.get("/{project_id}/stats")
async def get_project_stats(
    project_id: str,
    agent_id: str | None = None,
    graphiti: Graphiti = Depends(get_graphiti),
    api_user: DBUser = Depends(verify_caller),
    db: Session = Depends(get_db),
):
    """Get stats scoped to a project, or to one agent within it (API key or signed-in session).

    Token usage here is the PROJECT's own spend, not the platform total.
    """
    try:
        gids = await resolve_group_ids(project_id, agent_id)
        entity_query = "MATCH (n:Entity) WHERE n.group_id IN $gids RETURN count(n) as count"
        relationship_query = "MATCH ()-[r:RELATES_TO]->() WHERE r.group_id IN $gids RETURN count(r) as count"
        episode_query = "MATCH (e:Episodic) WHERE e.group_id IN $gids RETURN count(e) as count"
        params = {"gids": gids}

        entity_res = await graphiti.driver.execute_query(entity_query, **params)
        relationship_res = await graphiti.driver.execute_query(relationship_query, **params)
        episode_res = await graphiti.driver.execute_query(episode_query, **params)

        entity_count = entity_res.records[0]["count"] if entity_res.records else 0
        relationship_count = relationship_res.records[0]["count"] if relationship_res.records else 0
        episode_count = episode_res.records[0]["count"] if episode_res.records else 0

        # Per-project token usage (this project's own spend), not the platform total.
        # to_thread: this handler is async and psycopg2 blocks, so inline it would run on the
        # event loop. One small query, but every /stats poll from a dashboard pays it.
        def _project_tokens() -> tuple[int, int, int, int]:
            usage = (
                db.query(DBProjectTokenUsage)
                .filter(DBProjectTokenUsage.project_id == project_id)
                .first()
            )
            # Measured size of the context blocks this project has actually returned. Exposed
            # here so the dashboard has a real number for "what does reading memory cost" —
            # it previously computed a "Context Saved %" in the browser from a hardcoded 900
            # tokens per retrieval, a figure this project's own notes record as ~4,400 when
            # someone finally measured it.
            retrieval = (
                db.query(DBRetrievalStats)
                .filter(DBRetrievalStats.project_id == project_id)
                .first()
            )
            return (
                usage.input_tokens if usage else 0,
                usage.output_tokens if usage else 0,
                retrieval.calls if retrieval else 0,
                retrieval.total_tokens if retrieval else 0,
            )

        input_tokens, output_tokens, retrieval_calls, retrieval_tokens = await asyncio.to_thread(
            _project_tokens
        )

        return {
            "status": "success",
            "stats": {
                "entity_count": entity_count,
                "relationship_count": relationship_count,
                "episode_count": episode_count,
                # This project's own build spend, from the model endpoint's usage field.
                "total_tokens_used": input_tokens + output_tokens,
                "input_tokens": input_tokens,
                "output_tokens": output_tokens,
                # What reading this project's memory actually costs, and how often it is read
                # at all. calls is exact; the token figure is characters/4, because the block
                # is handed to the caller and never sent to a model from here. null per-call
                # when nothing has been read — there is no figure to give, and inventing one
                # is what the removed "Context Saved %" did.
                "retrieval_calls": retrieval_calls,
                "retrieval_tokens": retrieval_tokens,
                "retrieval_tokens_per_call": (
                    round(retrieval_tokens / retrieval_calls) if retrieval_calls else None
                ),
            },
        }
    except Exception:
        logger.exception("Project graph operation failed")
        raise HTTPException(status_code=500, detail="internal error")
