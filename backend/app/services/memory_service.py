"""Background task logic for memory ingestion and auto-processing."""

import asyncio
import logging
from datetime import datetime, timezone

from graphiti_core import Graphiti
from graphiti_core.nodes import EpisodeType

from app.config import settings
from app.groups import project_of, register_group
from app.services.fact_log import alog_edges
from app.services.graphiti_service import job_token_usage
from app.services.kb import chunk, doc_id_of, is_doc_saga

logger = logging.getLogger(__name__)


def _add_project_tokens(project_id: str, input_delta: int, output_delta: int) -> None:
    """Accumulate a project's token spend in its own DB session (safe from a background task)."""
    if input_delta <= 0 and output_delta <= 0:
        return
    from app.models.database import DBProjectTokenUsage, SessionLocal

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
) -> None:
    """Ingest a conversation message, extracting entities/edges into the graph.

    Runs Graphiti entity/edge extraction and chains the episode into a saga (used here as the
    conversation thread). Community clustering and saga *summarisation* stay manual
    (``POST /projects/{id}/communities/build`` and ``/sagas/run``).

    ponytail: not passing ``update_communities=True`` — that path is broken in this graphiti
    build (returns a malformed AddEpisodeResults). The manual /communities/build endpoint works.

    ``previous_episode_uuids=[]`` disables graphiti's own context window, and that is the fix
    for facts bleeding between unrelated memories — see the comment at the call site.

    Updates the ``ingestion_jobs`` row (if ``job_id`` given) to ``done``/``failed`` so callers
    can poll ``GET /memory/jobs/{id}``. Intended to be scheduled via ``BackgroundTasks.add_task``.
    """
    try:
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
            [body] if len(body) <= settings.max_episode_chars
            else chunk(body, episode_name, settings.max_episode_chars)
        )
        if len(parts) > 1:
            logger.info(
                "Episode split into %d parts (%d chars, limit %d)",
                len(parts), len(body), settings.max_episode_chars,
                extra={"job_id": job_id, "group_id": group_id},
            )
        episode_time = reference_time or datetime.now(timezone.utc)
        project_id = project_of(group_id)
        await asyncio.to_thread(register_group, project_id, group_id)
        # Usage is counted per job through a context variable that the instrumented OpenAI
        # client adds to. Every task graphiti spawns inherits this context, so the count is
        # this job's alone even while other projects' jobs run concurrently on the same loop.
        usage = [0, 0]
        usage_token = job_token_usage.set(usage)
        touched: list[str] = []
        try:
            for index, part in enumerate(parts, start=1):
                result = await graphiti.add_episode(
                    # agent_id is optional; without one the episode is simply attributed to the
                    # user, rather than reading "Message from None".
                    name=(
                        episode_name if len(parts) == 1
                        else f"{episode_name} (part {index}/{len(parts)})"
                    ),
                    episode_body=part,
                    source=EpisodeType.text if doc else EpisodeType.message,
                    source_description=source_description,
                    reference_time=episode_time,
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
                # resolved + invalidated edges: everything this episode added or retired.
                touched.extend(e.uuid for e in result.edges)
        finally:
            job_token_usage.reset(usage_token)
            # Logged even when a later part failed: the parts before it are in the graph.
            await alog_edges(project_id, touched)
        _add_project_tokens(project_id, usage[0], usage[1])
        _set_job_status(job_id, "done")
        logger.info("Ingestion done", extra={"job_id": job_id, "group_id": group_id})
    except Exception as e:
        logger.exception(
            "Background ingestion failed", extra={"job_id": job_id, "group_id": group_id}
        )
        _set_job_status(job_id, "failed", str(e))
        # Re-raise so the worker sees the failure. Swallowing it here meant the worker's job
        # task returned normally, the job counted as successful, and the queue row — the only
        # copy of the caller's message — was deleted rather than dead-lettered. Every
        # ingestion error therefore destroyed the thing it failed to ingest, which is exactly
        # what dead-lettering exists to prevent. The status written just above is not
        # redundant: it is what GET /memory/jobs/{id} answers if this ever runs outside the
        # worker.
        raise
