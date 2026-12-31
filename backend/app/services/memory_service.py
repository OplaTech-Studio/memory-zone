"""Background task logic for memory ingestion and auto-processing."""

import asyncio
import json
import logging
import threading
from datetime import datetime, timezone
from types import SimpleNamespace

from graphiti_core import Graphiti
from graphiti_core.nodes import EpisodeType

from app.config import settings
from app.groups import project_of, register_group
from app.services.fact_log import alog_edges
from app.services.facts import _LINK_SESSIONS
from app.services.forgetting import forget_ended
from app.services.graphiti_service import job_token_usage
from app.services.kb import chunk, doc_id_of, is_doc_saga

logger = logging.getLogger(__name__)


# The job of a project and the rehearsals of its next ones count for it at the same time.
_counting = threading.Lock()


def _add_project_tokens(project_id: str, input_delta: int, output_delta: int) -> None:
    """Accumulate a project's token spend in its own DB session (safe from a background task)."""
    if input_delta <= 0 and output_delta <= 0:
        return
    from app.models.database import DBProjectTokenUsage, SessionLocal

    with _counting:
        db = SessionLocal()
        try:
            row = db.query(DBProjectTokenUsage).filter(
                DBProjectTokenUsage.project_id == project_id
            ).first()
            if row is None:
                row = DBProjectTokenUsage(project_id=project_id, input_tokens=0, output_tokens=0)
                db.add(row)
            row.input_tokens += max(0, input_delta)
            row.output_tokens += max(0, output_delta)
            db.commit()
        except Exception:
            logger.exception("Failed to attribute tokens to project %s", project_id)
        finally:
            db.close()


def load_progress(job_id: str | None) -> tuple[int, list[str]]:
    """How many parts of the job's message earlier attempts put into the graph, and the edges
    they created or changed."""
    from app.models.database import DBIngestionJob, SessionLocal

    db = SessionLocal()
    try:
        job = db.get(DBIngestionJob, job_id) if job_id else None
        return (job.parts_done, json.loads(job.edges or "[]")) if job else (0, [])
    finally:
        db.close()


def _save_progress(job_id: str | None, parts_done: int, edges: list[str]) -> None:
    from app.models.database import DBIngestionJob, SessionLocal

    db = SessionLocal()
    try:
        db.query(DBIngestionJob).filter(DBIngestionJob.id == job_id).update(
            {"parts_done": parts_done, "edges": json.dumps(edges)}
        )
        db.commit()
    finally:
        db.close()


def _set_job_status(job_id: str | None, status: str, error: str | None = None) -> None:
    """Update an ingestion job row in its own session (safe from a background task)."""
    if not job_id:
        return
    from app.models.database import DBIngestionJob, SessionLocal

    db = SessionLocal()
    try:
        job = db.query(DBIngestionJob).filter(DBIngestionJob.id == job_id).first()
        if job:
            job.status = status
            job.error = error
            db.commit()
    except Exception:
        logger.exception("Failed to update ingestion job %s", job_id)
    finally:
        db.close()


_LEFT_BEHIND = """
MATCH (ep:Episodic {group_id: $group_id, name: $name, content: $content}) WHERE ep.valid_at = $valid_at
RETURN ep.uuid AS uuid, ep.entity_edges AS edges LIMIT 1
"""


async def _left_behind(
    graphiti: Graphiti, saga: str, group_id: str, name: str, content: str, valid_at: datetime
) -> SimpleNamespace | None:
    """What ``add_episode`` returned to an attempt that ended before it could write that down: the
    episode is in the graph, and once more would double its facts and what the model costs."""
    found = await graphiti.driver.execute_query(
        _LEFT_BEHIND, group_id=group_id, name=name, content=content, valid_at=valid_at,
    )
    if not found.records:
        return None
    uuid, edges = found.records[0]["uuid"], found.records[0]["edges"] or []
    # graphiti does that last, and the removal of a document finds its parts by it.
    await graphiti.driver.execute_query(
        _LINK_SESSIONS, rows=[{"episode": uuid, "session": saga}], now=datetime.now(timezone.utc),
    )
    return SimpleNamespace(
        episode=SimpleNamespace(uuid=uuid),
        edges=await graphiti.edges.entity.get_by_uuids(edges) if edges else [],
    )


def episodes_of(
    *,
    group_id: str,
    agent_id: str | None,
    message: str,
    saga_name: str | None,
    username: str,
    role: str | None,
    reference_time: datetime,
) -> list[dict]:
    """The arguments of ``add_episode`` for each part that a message is stored in, most times one.
    Nothing but the message goes into them, so that they can be told ahead (services/lookahead.py).
    """
    selected_saga = saga_name or "default_saga"
    # Prefix the role onto the body so message episodes preserve who said what.
    body = f"{role}: {message}" if role else message
    # A knowledge-base chunk is not a conversation turn, and the difference is not
    # cosmetic: graphiti prompts entity extraction differently for message and text, and
    # source_description is what /memory/context shows as contributed_by. A document chunk
    # credited to the person who uploaded it would read as their claim; credited to the
    # document, a reader can go and check the source. The saga carries the document id
    # because that is already how a re-upload finds the previous version.
    doc = doc_id_of(selected_saga) if is_doc_saga(selected_saga) else None
    episode_name = (
        f"Document {doc}" if doc
        else (f"Message from {agent_id} (by {username})" if agent_id
              else f"Message from {username}")
    )
    source_description = (
        f"Document: {doc} (uploaded by {username})" if doc
        else f"Added by developer: {username}"
    )
    # Split an oversized body rather than sending it whole. Extraction puts the entire
    # episode in one prompt, and vLLM refuses the request outright once prompt + reserved
    # output passes the model window ("This model's maximum context length is ...",
    # HTTP 400) — which fails the job and dead-letters the caller's message. A KB document
    # is already chunked at upload; a message arrives here unbounded, and an agent pasting
    # a log or a transcript is exactly the case that overflows.
    #
    # chunk() is the KB splitter, reused: it cuts on paragraphs rather than mid-sentence
    # and gives each part a breadcrumb, which matters more here than for a document —
    # previous_episode_uuids=[] below means each part is extracted with no sight of the
    # others, so without the breadcrumb part 3 names nothing an extractor can attach to.
    parts = (
        [body] if settings.max_episode_chars <= 0 or len(body) <= settings.max_episode_chars
        else chunk(body, episode_name, settings.max_episode_chars)
    )
    return [
        dict(
            # agent_id is optional; without one the episode is simply attributed to the
            # user, rather than reading "Message from None".
            name=(
                episode_name if len(parts) == 1
                else f"{episode_name} (part {index}/{len(parts)})"
            ),
            episode_body=part,
            source=EpisodeType.text if doc else EpisodeType.message,
            source_description=source_description,
            reference_time=reference_time,
            group_id=group_id,
            saga=selected_saga,
            # Empty, not None. None makes graphiti fetch "context": the last
            # RELEVANT_SCHEMA_LIMIT (10) episodes in this group_id — and it does *not* pass
            # the saga down to retrieve_episodes, even though that function takes one. So the
            # window is the last 10 episodes of the whole group regardless of session, topic
            # or author, and those episodes are fed to entity extraction, to node dedup, and
            # to summarize_context, whose prompt asks an LLM to summarise one entity while
            # showing it all ten. Co-occurrence then becomes attribution: a person written
            # about in one session acquired an attribute discussed in an unrelated one, and
            # the wrong summary is persisted on the node, not just returned once.
            #
            # enforce_scope cannot catch this — the poisoned node carries the correct
            # group_id. It is contamination inside the boundary, not a leak across it.
            #
            # An empty list takes the get_by_uuids branch, whose WHERE uuid IN [] matches
            # nothing, so each episode is extracted on its own. That is what this service
            # already promises callers: add_memory's own contract is one self-contained fact
            # per call, "rather than relying on the surrounding conversation for context".
            # If multi-turn threading is ever wanted, patch retrieve_episodes to honour the
            # saga instead of widening this back to None.
            previous_episode_uuids=[],
        )
        for index, part in enumerate(parts, start=1)
    ]


async def ingest_and_auto_process(
    graphiti: Graphiti,
    group_id: str,
    agent_id: str | None,
    message: str,
    saga_name: str | None,
    username: str,
    role: str | None = None,
    reference_time: datetime | None = None,
    job_id: str | None = None,
    started_before: bool = False,
) -> None:
    """Ingest a conversation message, extracting entities/edges into the graph.

    Runs Graphiti entity/edge extraction and chains the episode into a saga (used here as the
    conversation thread). Community clustering and saga *summarisation* stay manual
    (``POST /projects/{id}/communities/build`` and ``/sagas/run``).

    ponytail: not passing ``update_communities=True`` — that path is broken in this graphiti
    build (returns a malformed AddEpisodeResults). The manual /communities/build endpoint works.

    ``previous_episode_uuids=[]`` disables graphiti's own context window, and that is the fix
    for facts bleeding between unrelated memories — see the comment in ``episodes_of``.

    Updates the ``ingestion_jobs`` row (if ``job_id`` given) to ``done``. A failure is raised and
    leaves the row open: whether the job is tried again is the worker's decision, and it refuses
    a job whose row is already terminal.
    """
    try:
        episodes = episodes_of(
            group_id=group_id, agent_id=agent_id, message=message, saga_name=saga_name,
            username=username, role=role,
            reference_time=reference_time or datetime.now(timezone.utc),
        )
        if len(episodes) > 1:
            logger.info(
                "Episode split into %d parts (%d chars, limit %d)",
                len(episodes), len(message), settings.max_episode_chars,
                extra={"job_id": job_id, "group_id": group_id},
            )
        project_id = project_of(group_id)
        await asyncio.to_thread(register_group, project_id, group_id)
        # Usage is counted per job through a context variable that the instrumented OpenAI
        # client adds to. Every task graphiti spawns inherits this context, so the count is
        # this job's alone even while other projects' jobs run concurrently on the same loop.
        usage = [0, 0]
        usage_token = job_token_usage.set(usage)
        touched: list[str] = []
        already_done, edges = await asyncio.to_thread(load_progress, job_id)
        try:
            for index, episode in enumerate(episodes, start=1):
                if index <= already_done:
                    continue
                result = None
                if started_before and index == already_done + 1:
                    result = await _left_behind(
                        graphiti, episode["saga"], group_id, episode["name"],
                        episode["episode_body"], episode["reference_time"],
                    )
                result = result or await graphiti.add_episode(**episode)
                # resolved + invalidated edges: everything this episode added or retired.
                touched.extend(e.uuid for e in result.edges)
                await asyncio.to_thread(
                    _save_progress, job_id, index, list(dict.fromkeys(edges + touched))
                )
                ended = [e for e in result.edges if getattr(e, "expired_at", None)]
                # What this episode says is over was never told as true. What it contradicts was,
                # and graphiti only adds to a summary until that is long enough for the model.
                new = [e.uuid for e in ended if result.episode.uuid in e.episodes]
                await forget_ended(graphiti, new)
                await forget_ended(
                    graphiti, [e.uuid for e in ended if e.uuid not in new], rewrite=True
                )
        finally:
            job_token_usage.reset(usage_token)
            # Logged even when a later part failed: the parts before it are in the graph. So are
            # those of a process that was restarted in the middle, which logged none of them.
            await alog_edges(project_id, list(dict.fromkeys(edges + touched)))
            # The model was paid for those parts too, and for each attempt.
            _add_project_tokens(project_id, usage[0], usage[1])
        _set_job_status(job_id, "done")
        logger.info("Ingestion done", extra={"job_id": job_id, "group_id": group_id})
    except Exception:
        logger.exception(
            "Background ingestion failed", extra={"job_id": job_id, "group_id": group_id}
        )
        # Re-raise so the worker sees the failure. Swallowing it here meant the worker's job
        # task returned normally, the job counted as successful, and the queue row — the only
        # copy of the caller's message — was deleted. The ledger is not written here: a row
        # marked "failed" is terminal, so the worker would refuse the next attempt.
        raise
