"""The fact change log behind ``GET /projects/{id}/facts/feed``.

A client that mirrors a project's facts (kode keeps a local copy so it can search offline)
needs "everything that changed since I last looked" without ever missing a change. Every
graph write that can add, invalidate or remove a RELATES_TO edge appends the edge uuid here
*after* the write committed; the feed returns rows by ``seq`` and reads each edge's current
state. See DBFactChange for why a sequence and not the edges' own timestamps.
"""

import asyncio
import logging
from collections.abc import Iterable

from graphiti_core import Graphiti

from app.groups import enforce_scope
from app.models.database import DBFactChange, SessionLocal

logger = logging.getLogger(__name__)


def log_edges(project_id: str, edge_uuids: Iterable[str]) -> None:
    """Append one row per distinct edge uuid, in the place of its row before. Never raises: losing a log row must not fail a
    graph write that already committed, so a failure is logged loudly instead."""
    uuids = sorted({u for u in edge_uuids if u})
    if not uuids:
        return
    db = SessionLocal()
    try:
        rows = [DBFactChange(project_id=project_id, edge_uuid=u) for u in uuids]
        db.add_all(rows)
        db.flush()
        # After the new rows, as SQLite would give the seq of a last row again that is gone.
        first = min(r.seq for r in rows)
        for i in range(0, len(uuids), 500):
            db.query(DBFactChange).filter(
                DBFactChange.project_id == project_id, DBFactChange.seq < first,
                DBFactChange.edge_uuid.in_(uuids[i:i + 500]),
            ).delete(synchronize_session=False)
        db.commit()
    except Exception:
        db.rollback()
        logger.exception(
            "Failed to log %d fact change(s) for project %s; mirrors will not see them until "
            "their next snapshot",
            len(uuids), project_id,
        )
    finally:
        db.close()


async def alog_edges(project_id: str, edge_uuids: Iterable[str]) -> None:
    await asyncio.to_thread(log_edges, project_id, list(edge_uuids))


def log_reset(db, project_id: str) -> None:
    """Record that the project's facts were all removed. Caller commits."""
    db.add(DBFactChange(project_id=project_id, edge_uuid=None))


def latest_seq(project_id: str) -> int:
    db = SessionLocal()
    try:
        row = (
            db.query(DBFactChange.seq)
            .filter(DBFactChange.project_id == project_id)
            .order_by(DBFactChange.seq.desc())
            .first()
        )
        return row[0] if row else 0
    finally:
        db.close()


def read_changes(project_id: str, after: int, limit: int) -> list[tuple[int, str | None]]:
    db = SessionLocal()
    try:
        rows = (
            db.query(DBFactChange.seq, DBFactChange.edge_uuid)
            .filter(DBFactChange.project_id == project_id, DBFactChange.seq > after)
            .order_by(DBFactChange.seq)
            .limit(limit)
            .all()
        )
        return [(r[0], r[1]) for r in rows]
    finally:
        db.close()


async def episode_edge_candidates(graphiti: Graphiti, episode_uuid: str) -> list[str]:
    """Edges that removing this episode may delete: the ones it mentions (graphiti deletes
    those it created) and every edge on an entity it mentions (graphiti deletes entities only
    this episode mentioned, and their edges go with them). Over-reporting is harmless; the
    feed re-reads each one."""
    res = await graphiti.driver.execute_query(
        """
        MATCH (ep:Episodic {uuid: $u})
        OPTIONAL MATCH (ep)-[:MENTIONS]->(:Entity)-[e:RELATES_TO]-(:Entity)
        RETURN ep.entity_edges AS mentioned, collect(DISTINCT e.uuid) AS touching
        """,
        u=episode_uuid,
    )
    out: set[str] = set()
    for r in res.records:
        out.update(r.get("mentioned") or [])
        out.update(r.get("touching") or [])
    return sorted(out)


async def entity_edge_uuids(graphiti: Graphiti, entity_uuid: str) -> list[str]:
    res = await graphiti.driver.execute_query(
        "MATCH (:Entity {uuid: $u})-[e:RELATES_TO]-(:Entity) RETURN DISTINCT e.uuid AS uuid",
        u=entity_uuid,
    )
    return [r["uuid"] for r in res.records if r.get("uuid")]


def _iso(v):
    return v.isoformat() if hasattr(v, "isoformat") else v


async def hydrate_edges(graphiti: Graphiti, project_id: str, uuids: list[str]) -> dict[str, dict]:
    """Current state of each edge that still exists and belongs to ``project_id``, keyed by
    uuid, with the names of both endpoints."""
    if not uuids:
        return {}
    edges = enforce_scope(
        await graphiti.edges.entity.get_by_uuids(uuids), project_id, "/facts edges"
    )
    endpoint_uuids = sorted(
        {e.source_node_uuid for e in edges} | {e.target_node_uuid for e in edges}
    )
    nodes = {
        n.uuid: n
        for n in enforce_scope(
            await graphiti.nodes.entity.get_by_uuids(endpoint_uuids), project_id, "/facts nodes"
        )
    }
    out = {}
    for e in edges:
        src, tgt = nodes.get(e.source_node_uuid), nodes.get(e.target_node_uuid)
        if src is None or tgt is None:
            # An edge whose endpoint is gone or outside the project cannot be shown as a fact;
            # to a mirror it is the same as deleted.
            continue
        out[e.uuid] = {
            "uuid": e.uuid,
            "group_id": e.group_id,
            "name": e.name,
            "fact": e.fact,
            "source": src.name,
            "target": tgt.name,
            "source_uuid": src.uuid,
            "target_uuid": tgt.uuid,
            "episodes": list(e.episodes or []),
            "created_at": _iso(e.created_at),
            "valid_at": _iso(e.valid_at),
            "invalid_at": _iso(e.invalid_at),
            "expired_at": _iso(e.expired_at),
        }
    return out
