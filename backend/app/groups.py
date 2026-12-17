"""Group-id partitioning for memory scoping.

A project is the RBAC tenant boundary. Within a project, memory is partitioned per agent
using a compound Graphiti ``group_id`` of the form ``"{project_id}__{agent_id}"``. Aggregate
(dashboard/admin) reads resolve every subgroup for a project so nothing is hidden, while
agent-scoped ingest/search target exactly one subgroup.

``__`` is the separator because Graphiti restricts group ids to alphanumerics, dashes and
underscores (colons are rejected). ponytail: assumes project ids don't themselves contain
``__``; forbid that at project creation if it ever becomes a real risk.
"""

import asyncio
import logging

from graphiti_core import Graphiti
from graphiti_core.errors import GroupIdValidationError
from graphiti_core.helpers import validate_group_id

logger = logging.getLogger(__name__)

SEP = "__"


def scope_error(value: str, field: str) -> str | None:
    """Return why ``value`` cannot be part of a group id, or None if it is fine.

    Both a project id and an agent id end up inside a Graphiti ``group_id``, which Graphiti
    restricts to ``[a-zA-Z0-9_-]``. Nothing used to check that: a project could be created
    with a space in its id, and then every single memory call against it failed with a 500,
    because the rejection happened deep inside search rather than at creation. The id is also
    the primary key and the group id in the graph, so a bad one cannot be renamed afterwards
    — it has to be caught here.

    Delegates the character rule to Graphiti's own validator so the two cannot drift apart.
    """
    if not value:
        return f"{field} must not be empty"
    if field == "project_id" and SEP in value:
        # project_of() splits on the first SEP, so a project id containing it would resolve
        # to the wrong tenant and defeat check_project_access. Agent ids may contain it.
        return f"{field} must not contain '{SEP}' (reserved agent-scope separator)"
    try:
        validate_group_id(value)
    except GroupIdValidationError:
        return (
            f"{field} may only contain letters, digits, dashes and underscores — "
            f"no spaces or punctuation (got {value!r})"
        )
    return None


def memory_group_id(project_id: str, agent_id: str | None) -> str:
    """Compound group id for a specific agent, or the bare project id when no agent given."""
    return f"{project_id}{SEP}{agent_id}" if agent_id else project_id


def project_of(group_id: str) -> str:
    """Extract the project (RBAC tenant) from a possibly-compound ``group_id``.

    ``"proj__agent" -> "proj"``, ``"proj" -> "proj"``. Use before ``check_project_access``
    when the id came off a graph node/edge rather than a request path.
    """
    return group_id.split(SEP, 1)[0]


def register_group(project_id: str, group_id: str) -> None:
    """Record that ``group_id`` holds (or is about to hold) data for ``project_id``.

    Called at every write that can create a group: the ingest worker and the manual
    entity/edge routes. Idempotent; sync, so async callers go through ``asyncio.to_thread``.
    """
    from sqlalchemy.exc import IntegrityError

    from app.models.database import DBProjectGroup, SessionLocal

    db = SessionLocal()
    try:
        if db.get(DBProjectGroup, (project_id, group_id)) is None:
            db.add(DBProjectGroup(project_id=project_id, group_id=group_id))
            db.commit()
    except IntegrityError:
        # Two writers registering the same new group race on the primary key; the loser's
        # row is already there, which is the only outcome that matters.
        db.rollback()
    finally:
        db.close()


def forget_groups(db, project_id: str) -> None:
    """Drop a project's registered groups (flush/delete). Caller commits."""
    from app.models.database import DBProjectGroup

    db.query(DBProjectGroup).filter(DBProjectGroup.project_id == project_id).delete()


def _registered_groups(project_id: str) -> list[str]:
    from app.models.database import DBProjectGroup, SessionLocal

    db = SessionLocal()
    try:
        rows = (
            db.query(DBProjectGroup.group_id)
            .filter(DBProjectGroup.project_id == project_id)
            .all()
        )
        return [r[0] for r in rows]
    finally:
        db.close()


async def resolve_group_ids(project_id: str, agent_id: str | None = None) -> list[str]:
    """Group ids to read from.

    - With ``agent_id``: just that agent's subgroup.
    - Without: the bare ``project_id`` (project-level writes and data from before agent
      scoping) plus every subgroup registered for the project.
    """
    if agent_id:
        return [memory_group_id(project_id, agent_id)]
    registered = await asyncio.to_thread(_registered_groups, project_id)
    return [project_id, *sorted(g for g in registered if g != project_id)]


BACKFILL_MARK = "project_groups_backfill"


async def backfill_groups(graphiti: Graphiti) -> None:
    """Fill ``project_groups`` from the graph once, for data written before the registry.

    One pass per label over the label's ``group_id`` index, recorded in ``schema_marks`` so it
    never runs again. Every group id found is registered under the project it belongs to.
    """
    from app.models.database import DBProjectGroup, DBSchemaMark, SessionLocal

    def done() -> bool:
        db = SessionLocal()
        try:
            return db.get(DBSchemaMark, BACKFILL_MARK) is not None
        finally:
            db.close()

    if await asyncio.to_thread(done):
        return
    found: set[str] = set()
    for label in ("Entity", "Episodic", "Saga", "Community"):
        res = await graphiti.driver.execute_query(
            f"MATCH (n:{label}) WHERE n.group_id IS NOT NULL RETURN DISTINCT n.group_id AS gid"
        )
        found.update(r["gid"] for r in res.records if r.get("gid"))

    def save() -> None:
        db = SessionLocal()
        try:
            have = {(r.project_id, r.group_id) for r in db.query(DBProjectGroup).all()}
            for gid in found:
                key = (project_of(gid), gid)
                if key not in have:
                    db.add(DBProjectGroup(project_id=key[0], group_id=gid))
            db.add(DBSchemaMark(name=BACKFILL_MARK))
            db.commit()
        finally:
            db.close()

    await asyncio.to_thread(save)
    logger.info("Registered %d existing group id(s) from the graph", len(found))


def enforce_scope(items: list, project_id: str, where: str) -> list:
    """Drop anything that does not belong to ``project_id``, and say so loudly.

    A post-condition, not the primary defence: every read is already scoped by the group ids
    handed to Graphiti. This exists because that scoping happens several layers down — inside
    Graphiti's search recipes, its Cypher, and its rerankers — so a leak introduced by an
    upgrade, a new search method, or a hand-written query would be invisible from here and
    would look to a caller exactly like correct results.

    A tenancy boundary that cannot be observed is not a boundary. This makes a breach
    impossible to serve and impossible to miss in the log, at the cost of one string split per
    returned row.

    Items are anything Graphiti returns that carries ``group_id`` — edges, nodes, episodes,
    communities. Anything without one is dropped too: an unscoped row cannot be shown to
    belong here, and guessing in the permissive direction is the whole failure being guarded
    against.
    """
    kept, foreign = [], []
    for item in items:
        gid = getattr(item, "group_id", None)
        if gid and project_of(gid) == project_id:
            kept.append(item)
        else:
            foreign.append(gid)
    if foreign:
        logger.error(
            "Scope leak blocked: %s returned %d row(s) outside project %r (group_ids: %s). "
            "The query was scoped, so something below this layer ignored it — investigate "
            "before assuming the filter here is sufficient.",
            where, len(foreign), project_id, sorted({str(g) for g in foreign}),
        )
    return kept
