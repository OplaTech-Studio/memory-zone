"""Background workers that drain the job queue (app/services/queue.py).

Started from the API lifespan, one thread per topic, each with its **own event loop and its own
Graphiti instance**. A thread rather than a task on the API loop because a community rebuild
runs graphiti's label propagation — synchronous Python — for minutes; on the API loop it would
freeze the dashboard for that long. In a thread the interpreter still switches back to the API
every few milliseconds. Ingest gets its own thread so it never waits behind a rebuild.

A job's queue row is deleted only after the job reached a conclusion (done, failed, or
re-queued for another attempt), so a crash or restart mid-job runs it again on the next start.
``_claim`` bounds that: ``attempts`` lives in the ``ingestion_jobs`` ledger and is incremented
before the work, so a job that kills the process is abandoned after ``MAX_ATTEMPTS`` tries.
"""

import asyncio
import datetime
import hashlib
import logging
import threading
import time

from app.config import settings
from app.models.database import DBIngestionJob, DBProject, SessionLocal
from app.services.fact_log import alog_edges, episode_edge_candidates
from app.services.graphiti_service import init_graphiti
from app.services.memory_service import ingest_and_auto_process
from app.services.queue import (
    COMMUNITIES,
    INGEST,
    KB_DELETE,
    delete_item,
    enqueue,
    next_item,
    wake,
)

logger = logging.getLogger(__name__)

MAX_ATTEMPTS = 3
TERMINAL = ("done", "failed")

_shutdown = threading.Event()


# ── The ledger: idempotency, attempt counting, and the answer to GET /memory/jobs ────────


def _claim(payload: dict) -> tuple[bool, int]:
    """Record that the worker is starting the job. Returns (should_run, attempts).

    ``should_run`` is False when the ledger already holds a terminal row — the job finished but
    the process died before its queue row was deleted. Running it again would duplicate the
    episode and its LLM bill.
    """
    db = SessionLocal()
    try:
        job = db.query(DBIngestionJob).filter(DBIngestionJob.id == payload["job_id"]).first()
        if job is None:
            db.add(
                DBIngestionJob(
                    id=payload["job_id"],
                    status="running",
                    attempts=1,
                    group_id=payload["project_id"],
                    # A kb_delete sweep is maintenance on the saga, not one of the document's N
                    # chunk jobs; recording the doc saga here would count as a finished chunk in
                    # GET /kb/documents while the actual chunk ingest is still running.
                    saga=None if payload.get("kind") == KB_DELETE else payload.get("saga"),
                )
            )
            db.commit()
            return True, 1
        if job.status in TERMINAL:
            return False, job.attempts
        job.attempts += 1
        job.status = "running"
        db.commit()
        return True, job.attempts
    except Exception:
        db.rollback()
        logger.exception("Failed to claim job in the ledger", extra={"job_id": payload["job_id"]})
        return False, 0
    finally:
        db.close()


def _finish(job_id: str, status: str, error: str | None = None) -> None:
    """Write the terminal state. Never overwrites a row that is already terminal, so a handler
    that recorded something more specific (e.g. "no communities found") keeps it."""
    db = SessionLocal()
    try:
        job = db.query(DBIngestionJob).filter(DBIngestionJob.id == job_id).first()
        if job is None:
            db.add(DBIngestionJob(id=job_id, status=status, error=error, attempts=1))
        elif job.status in TERMINAL:
            return
        else:
            job.status, job.error = status, error
        db.commit()
    except Exception:
        db.rollback()
        logger.exception("Failed to record job outcome", extra={"job_id": job_id})
    finally:
        db.close()


def _is_stale(payload: dict) -> str | None:
    """Why this job must not be applied, or None to go ahead.

    The project was flushed after the job was queued (applying it would refill the graph that
    was just cleared), or the project no longer exists (the episode would land in the graph of
    whoever next creates a project with that id).
    """
    produced_at = payload.get("produced_at")
    db = SessionLocal()
    try:
        project = db.query(DBProject).filter(DBProject.id == payload["project_id"]).first()
        if project is None:
            return "project no longer exists"
        flushed = project.memory_flushed_at
        if flushed is None or produced_at is None:
            return None
        # Naive UTC on the column, aware on the payload. Compare in one frame.
        if produced_at.tzinfo is not None:
            produced_at = produced_at.astimezone(datetime.timezone.utc).replace(tzinfo=None)
        if produced_at < flushed:
            return f"project memory was flushed at {flushed.isoformat()}, after this was queued"
        return None
    except Exception:
        logger.exception("Staleness check failed", extra={"job_id": payload["job_id"]})
        return None
    finally:
        db.close()


async def _report_while_working(job_id: str, job: asyncio.Task) -> None:
    """Log where a long-running job is suspended, every heartbeat_seconds."""
    while True:
        await asyncio.sleep(settings.heartbeat_seconds)
        frames = job.get_stack(limit=4)
        logger.info(
            "Still working",
            extra={
                "job_id": job_id,
                "at": " < ".join(
                    f"{f.f_code.co_filename.rsplit('/', 1)[-1]}:{f.f_lineno}:{f.f_code.co_name}"
                    for f in frames
                ) or "no stack",
            },
        )


# ── Job kinds ───────────────────────────────────────────────────────────────────────────


async def _build_communities(graphiti, payload: dict) -> None:
    """Rebuild a project's communities. graphiti removes the existing ones first, so a failure
    leaves none — the recorded status is how a caller tells that from "found nothing"."""
    from app.groups import resolve_group_ids

    job_id = payload["job_id"]
    gids = await resolve_group_ids(payload["project_id"], payload["agent_id"])
    nodes, _edges = await graphiti.build_communities(gids)
    if nodes:
        await asyncio.to_thread(_finish, job_id, "done")
        logger.info("Built %d communities", len(nodes), extra={"job_id": job_id})
    else:
        await asyncio.to_thread(
            _finish, job_id, "done",
            "clustering found no communities — the graph has no clear clusters yet",
        )
        logger.warning("Community rebuild produced 0 clusters", extra={"job_id": job_id})


async def _delete_doc(graphiti, payload: dict) -> None:
    """Remove every episode of one knowledge-base document, plus what only they produced.

    Bounded by ``cutoff`` (the upload instant, carried in reference_time): a retried removal can
    run after the chunks of the re-upload that replaced it, and must not delete those.
    ``remove_episode`` rather than a DETACH DELETE over the saga, so entities and edges the
    document produced go with it instead of lingering orphaned in search results.
    """
    from app.groups import memory_group_id

    job_id = payload["job_id"]
    saga = payload["saga"]
    group_id = memory_group_id(payload["project_id"], payload["agent_id"])
    cutoff = payload.get("reference_time")
    if cutoff is not None and cutoff.tzinfo is None:
        cutoff = cutoff.replace(tzinfo=datetime.timezone.utc)
    keep_hashes: dict[str, int] = {
        str(k): int(v)
        for k, v in (payload.get("keep_hashes") or {}).items()
        if k and int(v) > 0
    }

    if keep_hashes:
        found = await graphiti.driver.execute_query(
            "MATCH (s:Saga {name: $saga, group_id: $g})-[:HAS_EPISODE]->(e:Episodic) "
            + ("WHERE e.created_at < $cutoff " if cutoff is not None else "")
            + "RETURN e.uuid AS uuid, e.content AS content ORDER BY e.created_at DESC",
            saga=saga,
            g=group_id,
            cutoff=cutoff,
        )
        uuids = []
        spared = 0
        for r in found.records:
            body_sha = hashlib.sha256((r.get("content") or "").encode("utf-8")).hexdigest()
            if keep_hashes.get(body_sha, 0) > 0:
                keep_hashes[body_sha] -= 1
                spared += 1
            else:
                uuids.append(r["uuid"])
    else:
        found = await graphiti.driver.execute_query(
            "MATCH (s:Saga {name: $saga, group_id: $g})-[:HAS_EPISODE]->(e:Episodic) "
            + ("WHERE e.created_at < $cutoff " if cutoff is not None else "")
            + "RETURN e.uuid AS uuid",
            saga=saga,
            g=group_id,
            cutoff=cutoff,
        )
        uuids = [r["uuid"] for r in found.records]
        spared = 0

    touched: list[str] = []
    try:
        for uuid in uuids:
            touched.extend(await episode_edge_candidates(graphiti, uuid))
            await graphiti.remove_episode(uuid)
    finally:
        await alog_edges(payload["project_id"], touched)
    # Drop the saga only if nothing is left on it — a re-upload may be writing new chunks.
    await graphiti.driver.execute_query(
        "MATCH (s:Saga {name: $saga, group_id: $g}) "
        "WHERE NOT (s)-[:HAS_EPISODE]->(:Episodic) DETACH DELETE s",
        saga=saga,
        g=group_id,
    )
    await asyncio.to_thread(_finish, job_id, "done")
    logger.info(
        "Removed %d document episode(s) (spared %d unchanged)", len(uuids), spared,
        extra={"job_id": job_id, "saga": saga, "group_id": group_id},
    )


async def _run_job(graphiti, payload: dict) -> None:
    kind = payload["kind"]
    if kind == COMMUNITIES:
        await _build_communities(graphiti, payload)
        return
    if kind == KB_DELETE:
        await _delete_doc(graphiti, payload)
        return
    from app.groups import memory_group_id

    await ingest_and_auto_process(
        graphiti,
        memory_group_id(payload["project_id"], payload["agent_id"]),
        payload["agent_id"],
        payload["message"],
        payload["saga"],
        payload["username"],
        payload["role"],
        payload.get("reference_time"),
        payload["job_id"],
    )


# ── One job ─────────────────────────────────────────────────────────────────────────────


async def handle_message(graphiti, payload: dict) -> str:
    """Run one job to a conclusion. Returns the outcome. Never raises: every path has already
    recorded the result or re-queued the job, so the caller deletes the row either way."""
    job_id, kind = payload["job_id"], payload["kind"]

    if reason := await asyncio.to_thread(_is_stale, payload):
        logger.warning("Dropping stale job: %s", reason, extra={"job_id": job_id})
        await asyncio.to_thread(_finish, job_id, "failed", f"dropped: {reason}")
        return "stale"

    if kind == COMMUNITIES and not settings.communities_enabled:
        await asyncio.to_thread(
            _finish, job_id, "failed",
            "community rebuilds are disabled (COMMUNITIES_ENABLED=false)",
        )
        return "failed"

    should_run, attempts = await asyncio.to_thread(_claim, payload)
    if not should_run:
        logger.info("Skipping job already finished", extra={"job_id": job_id})
        return "duplicate"

    if attempts > MAX_ATTEMPTS:
        # Reached only by a job that ended the process each time it ran.
        detail = (
            f"abandoned after {attempts - 1} attempts, each ending without a result — "
            f"usually the process being killed while running it"
        )
        logger.error("Abandoning job permanently", extra={"job_id": job_id, "kind": kind})
        await asyncio.to_thread(_finish, job_id, "failed", detail)
        return "failed"

    deadline = (
        settings.community_job_timeout_seconds if kind == COMMUNITIES
        else settings.job_timeout_seconds
    )
    logger.info(
        "Working",
        extra={
            "job_id": job_id,
            "kind": kind,
            "project_id": payload["project_id"],
            "attempt": f"{attempts}/{MAX_ATTEMPTS}",
        },
    )
    started = time.monotonic()
    job = asyncio.create_task(_run_job(graphiti, payload))
    reporter = asyncio.create_task(_report_while_working(job_id, job))
    try:
        await asyncio.wait_for(job, deadline)
        # Written here, not left to the handler: idempotency rests on the row being terminal.
        await asyncio.to_thread(_finish, job_id, "done")
        outcome = "ok"
    except asyncio.TimeoutError:
        # Terminal, not retried: a job that ran out of time will almost certainly do so again,
        # and each attempt costs its full deadline of LLM spend.
        logger.error("Job exceeded its deadline", extra={"job_id": job_id, "kind": kind})
        await asyncio.to_thread(_finish, job_id, "failed", f"timed out after {deadline:.0f}s")
        outcome = "failed"
    except Exception as e:
        logger.exception("Job failed", extra={"job_id": job_id, "kind": kind})
        if attempts < MAX_ATTEMPTS:
            # Back of the line rather than retried in place, so one poison job cannot stall the
            # queue. The ledger row stays non-terminal or _claim would refuse the retry.
            await asyncio.to_thread(enqueue, payload)
            outcome = "retrying"
        else:
            await asyncio.to_thread(_finish, job_id, "failed", f"{type(e).__name__}: {e}")
            outcome = "failed"
    finally:
        reporter.cancel()

    logger.info(
        "Finished",
        extra={
            "job_id": job_id,
            "kind": kind,
            "took_s": round(time.monotonic() - started, 1),
            "outcome": outcome,
        },
    )
    return outcome


# ── The loops ───────────────────────────────────────────────────────────────────────────


def _concurrency(topic: str) -> int:
    # A community rebuild is synchronous Python for minutes at a time; a second one on the same
    # loop would only queue behind it, so that topic stays at one.
    return max(1, settings.ingest_concurrency) if topic == INGEST else 1


async def _run(topic: str) -> None:
    """Drain ``topic`` with up to ``_concurrency(topic)`` jobs in flight, never two of the
    same project at once."""
    # The API already ran preflight and built the indices; a second pass would only repeat
    # the same LLM probe.
    graphiti = await init_graphiti(checks=False)
    limit = _concurrency(topic)
    logger.info("Worker ready: topic=%s concurrency=%d", topic, limit)
    running: dict[asyncio.Task, tuple[int, str | None]] = {}

    async def run_one(item_id: int, payload: dict) -> None:
        await handle_message(graphiti, payload)
        await asyncio.to_thread(delete_item, item_id)

    try:
        while not _shutdown.is_set():
            wake[topic].clear()
            while len(running) < limit:
                busy = frozenset(p for _, p in running.values() if p)
                ids = frozenset(i for i, _ in running.values())
                item = await asyncio.to_thread(next_item, topic, busy, ids)
                if item is None:
                    break
                item_id, payload = item
                task = asyncio.create_task(run_one(item_id, payload))
                running[task] = (item_id, payload.get("project_id"))
            if running:
                # Wake when a slot frees up, or poll for new work every 2s while all slots are
                # not yet full (an insert also sets the event, but this loop cannot await a
                # threading.Event and tasks at the same time).
                done, _ = await asyncio.wait(
                    running, timeout=2.0, return_when=asyncio.FIRST_COMPLETED
                )
                for task in done:
                    running.pop(task)
                    if task.exception() is not None:
                        logger.error(
                            "Job runner crashed", exc_info=task.exception(),
                            extra={"topic": topic},
                        )
            else:
                await asyncio.to_thread(wake[topic].wait, 2.0)
        # Shutting down: let jobs already started finish (or be abandoned with the process at
        # the join timeout; their rows survive and rerun on the next start).
        if running:
            await asyncio.wait(running)
    finally:
        await graphiti.close()


def _thread_main(topic: str) -> None:
    try:
        asyncio.run(_run(topic))
    except Exception:
        logger.exception("Worker %s died; queued jobs will wait for the next restart", topic)


def start_workers() -> list[threading.Thread]:
    _shutdown.clear()
    threads = [
        threading.Thread(target=_thread_main, args=(t,), name=f"worker-{t}", daemon=True)
        for t in (INGEST, COMMUNITIES)
    ]
    for t in threads:
        t.start()
    return threads


def stop_workers(threads: list[threading.Thread]) -> None:
    """Ask the loops to stop after their current job. A job still running at the timeout is
    abandoned with the process; its queue row survives, so it reruns on the next start."""
    _shutdown.set()
    for topic in wake:
        wake[topic].set()
    for t in threads:
        t.join(timeout=settings.graceful_shutdown_seconds)
