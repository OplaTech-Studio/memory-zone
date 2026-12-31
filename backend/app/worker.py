"""Background workers that drain the job queue (app/services/queue.py).

Started from the API lifespan, one thread per topic, each with its **own event loop and its own
Graphiti instance**. A thread rather than a task on the API loop because a community rebuild
runs graphiti's label propagation — synchronous Python — for minutes; on the API loop it would
freeze the dashboard for that long. In a thread the interpreter still switches back to the API
every few milliseconds. Ingest gets its own thread so it never waits behind a rebuild.

A job's queue row is deleted only after the job reached a conclusion (done or failed), so a
crash or restart mid-job runs it again on the next start. ``_claim`` bounds that: ``attempts``
lives in the ``ingestion_jobs`` ledger and is incremented before the work, so a job that kills
the process is abandoned after ``MAX_ATTEMPTS`` tries.

A failed attempt leaves the row in the queue with a time before which it is not tried again.
A provider that answers "rate limit" or "quota used up", or that is away, costs the job no
attempt: it waits, for up to ``QUOTA_PATIENCE``, and ``_QuotaGate`` holds the other LLM jobs back
meanwhile.
"""

import asyncio
import datetime
import hashlib
import itertools
import logging
import threading
import time

import httpx
import openai
from graphiti_core.llm_client.errors import RateLimitError
from neo4j.exceptions import ServiceUnavailable, SessionExpired

from app.config import settings
from app.models.database import (
    DBIngestionJob,
    DBKbDocument,
    DBProject,
    SessionLocal,
    utcnow,
)
from app.services.fact_log import alog_edges, episode_edge_candidates
from app.services.forgetting import remove_episode
from app.services.graphiti_service import init_graphiti
from app.services.kb import doc_id_of, is_doc_saga, sweep_saga
from app.services.lookahead import Lookahead
from app.services.memory_service import episodes_of, ingest_and_auto_process, load_progress
from app.services.queue import (
    COMMUNITIES,
    INGEST,
    KB_DELETE,
    delete_item,
    has_row,
    next_item,
    postpone,
    release_waiting,
    upcoming,
    wake,
)

logger = logging.getLogger(__name__)

MAX_ATTEMPTS = 3
TERMINAL = ("done", "failed")
WAITING_FOR_QUOTA = "waiting for quota"
WAITING_FOR_MODEL = "waiting for the model"
WAITING = (WAITING_FOR_QUOTA, WAITING_FOR_MODEL)

# Seconds before the second and the third attempt.
RETRY_PAUSES = (60, 300)
# While the provider refuses for quota: the first pause, doubled each time up to the longest.
QUOTA_PAUSE_SECONDS = 60
QUOTA_PAUSE_MAX_SECONDS = 3600
QUOTA_PATIENCE = datetime.timedelta(days=14)
# Before the queue is read again after the database refused.
RESTART_PAUSE_SECONDS = 5

_shutdown = threading.Event()


# ── The ledger: idempotency, attempt counting, and the answer to GET /memory/jobs ────────


def _claim(payload: dict) -> tuple[bool | None, int]:
    """Record that the worker is starting the job. Returns (should_run, attempts).

    ``should_run`` is False when the ledger already holds a terminal row — the job finished but
    the process died before its queue row was deleted. Running it again would duplicate the
    episode and its LLM bill. It is None when the ledger could not be written.

    ``payload["started_before"]`` says whether an earlier attempt may have left something in the
    graph. The number of attempts does not: one that waited for the provider is not counted.
    """
    queued = payload.get("produced_at")  # in UTC
    db = SessionLocal()
    try:
        job = db.query(DBIngestionJob).filter(DBIngestionJob.id == payload["job_id"]).first()
        payload["started_before"] = job is not None
        if job is None:
            db.add(
                DBIngestionJob(
                    id=payload["job_id"],
                    status="running",
                    attempts=1,
                    group_id=payload["project_id"],
                    # A kb_delete sweep is maintenance on the saga, not one of the document's N
                    # chunk jobs; recording the doc saga here would count as a finished chunk in
                    # GET /kb/documents while the actual chunk ingest is still running. It has a
                    # name of its own, so that a removal that failed is seen and tried again.
                    saga=(
                        sweep_saga(doc_id_of(payload.get("saga")) or "")
                        if payload.get("kind") == KB_DELETE else payload.get("saga")
                    ),
                    # Not before it was queued, also when the clock was set back since: a document
                    # counts the jobs that were started after its last upload.
                    created_at=max(utcnow(), queued.replace(tzinfo=None)) if queued else utcnow(),
                )
            )
            db.commit()
            return True, 1
        if job.status in TERMINAL:
            return False, job.attempts
        job.attempts += 1
        if job.saga is None and payload.get("kind") == KB_DELETE:  # started by an older version
            job.saga = sweep_saga(doc_id_of(payload.get("saga")) or "")
        job.status, job.error = "running", None
        db.commit()
        return True, job.attempts
    except Exception:
        db.rollback()
        logger.exception("Failed to claim job in the ledger", extra={"job_id": payload["job_id"]})
        return None, 0
    finally:
        db.close()


def _finish(
    job_id: str, status: str, error: str | None = None, *, never_ran_in: str | None = None
) -> None:
    """Write the terminal state. Never overwrites a row that is already terminal, so a handler
    that recorded something more specific (e.g. "no communities found") keeps it.

    A job that has no row was cleared with its project while it ran, and stays forgotten: a row
    written now would refuse the message when it is sent again. ``never_ran_in`` is the project of
    a job that ends before it was started, which has no row for that reason."""
    db = SessionLocal()
    try:
        job = db.query(DBIngestionJob).filter(DBIngestionJob.id == job_id).first()
        if job is None:
            if never_ran_in is None:
                return
            db.add(DBIngestionJob(
                id=job_id, status=status, error=error, attempts=1, group_id=never_ran_in,
            ))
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


def _keep_open(job_id: str, status: str, error: str, *, count_attempt: bool = True) -> None:
    """Record why the last attempt failed on a job that will be tried again."""
    db = SessionLocal()
    try:
        job = db.query(DBIngestionJob).filter(DBIngestionJob.id == job_id).first()
        if job is not None:
            job.status, job.error = status, error
            if not count_attempt:
                job.attempts -= 1
            db.commit()
    except Exception:
        db.rollback()
        logger.exception("Failed to record a waiting job", extra={"job_id": job_id})
    finally:
        db.close()


CLEARED = "the memory of the project was cleared after this was queued"


def _is_stale(payload: dict) -> str | None:
    """Why this job must not be applied, or None to go ahead.

    The project was flushed after the job was queued (applying it would refill the graph that
    was just cleared), or the project no longer exists (the episode would land in the graph of
    whoever next creates a project with that id), or the job is a chunk of a document that was
    replaced or deleted while it waited (its removal has run already and would not run again).

    None of it goes by the time, as a clock can be set back: a message sent after a flush then
    looked older than it. A flush takes the rows of the project with it, and a chunk carries the
    version it belongs to. Only the jobs of older versions (no ``by_row``) go by the time.
    """
    produced_at, by_row = payload.get("produced_at"), payload.get("by_row")
    db = SessionLocal()
    try:
        if "queue_id" in payload and not has_row(payload["queue_id"]):
            return CLEARED
        project = db.query(DBProject).filter(DBProject.id == payload["project_id"]).first()
        if project is None:
            return "project no longer exists"
        if produced_at is None:
            return None
        # Naive UTC on the column, aware on the payload. Compare in one frame.
        if produced_at.tzinfo is not None:
            produced_at = produced_at.astimezone(datetime.timezone.utc).replace(tzinfo=None)
        flushed = project.memory_flushed_at
        if not by_row and flushed is not None and produced_at < flushed:
            return f"project memory was flushed at {flushed.isoformat()}, after this was queued"
        if not by_row and project.created_at is not None and produced_at < project.created_at:
            return "the project was deleted after this was queued; this is a new one with its id"
        saga = payload.get("saga")
        if payload.get("kind") == INGEST and saga and is_doc_saga(saga):
            doc = db.get(DBKbDocument, (payload["project_id"], doc_id_of(saga)))
            version = doc and (doc.updated_at or doc.created_at)
            if doc is None or (produced_at != version if by_row else produced_at < version):
                return "the document was replaced or deleted after this was queued"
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
    """Rebuild a project's communities. The existing ones stay until the new ones are there."""
    global _worked_at
    from app.groups import resolve_group_ids
    from app.services.communities import rebuild_communities

    job_id = payload["job_id"]
    gids = await resolve_group_ids(payload["project_id"], payload["agent_id"])
    count = await rebuild_communities(graphiti, gids)
    if count:
        _worked_at = utcnow()  # each of them asked the model and the embedder
        await asyncio.to_thread(_finish, job_id, "done")
        logger.info("Built %d communities", count, extra={"job_id": job_id})
    else:
        await asyncio.to_thread(
            _finish, job_id, "done",
            "clustering found no communities — the graph has no clear clusters yet",
        )
        logger.warning("Community rebuild produced 0 clusters", extra={"job_id": job_id})


async def _delete_doc(graphiti, payload: dict) -> None:
    """Remove every episode of one knowledge-base document, plus what only they produced.

    The chunks of the version that replaces it wait until this is done, see ``next_item``. Those
    of a removal queued by an older version of the service did not, so there what is newer than
    ``cutoff``, the time of the upload in reference_time, is spared.
    ``remove_episode`` rather than a DETACH DELETE over the saga, so entities and edges that only
    the document produced go with it instead of lingering orphaned in search results.
    """
    from app.groups import memory_group_id

    job_id = payload["job_id"]
    saga = payload["saga"]
    group_id = memory_group_id(payload["project_id"], payload["agent_id"])
    cutoff = None if payload.get("by_row") else payload.get("reference_time")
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
            candidates = await episode_edge_candidates(graphiti, uuid)
            touched.extend(candidates)
            # Before it as well: the next attempt after a crash does not find what has gone, and
            # a mirror would keep it.
            await alog_edges(payload["project_id"], candidates)
            await remove_episode(graphiti, uuid, candidates)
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
    await ingest_and_auto_process(
        graphiti, **_message(payload), job_id=payload["job_id"],
        started_before=payload.get("started_before", False),
    )


def _message(payload: dict) -> dict:
    from app.groups import memory_group_id

    return dict(
        group_id=memory_group_id(payload["project_id"], payload["agent_id"]),
        agent_id=payload["agent_id"],
        message=payload["message"],
        saga_name=payload["saga"],
        username=payload["username"],
        role=payload["role"],
        # When it was sent, not when it is ingested: a job can wait for days.
        reference_time=payload.get("reference_time") or payload.get("produced_at"),
    )


# ── Failures ────────────────────────────────────────────────────────────────────────────


def _causes(exc: BaseException) -> list[BaseException]:
    """``exc`` and what is behind it, the first cause last."""
    chain: list[BaseException] = []
    cur: BaseException | None = exc
    while cur is not None and cur not in chain:
        chain.append(cur)
        cur = cur.__cause__ or (None if cur.__suppress_context__ else cur.__context__)
    return chain


def _quota_error(exc: BaseException) -> BaseException | None:
    """The provider's own "rate limit" or "quota used up" answer behind ``exc``, or None.

    graphiti replaces it with a RateLimitError of a fixed text and keeps the original as the
    cause, so the last match in the chain is the one that carries the provider's message. 402
    is what some providers answer when the balance is spent.
    """
    found = [
        e for e in _causes(exc)
        if isinstance(e, RateLimitError) or getattr(e, "status_code", None) in (402, 429)
    ]
    return found[-1] if found else None


def _away_error(exc: BaseException) -> BaseException | None:
    """What says that the model, the embedder or Neo4j cannot be reached, refuses the key or does
    not know the model (404), or None. A server that was off for an hour, a key that ran out or a
    wrong name in the settings must not cost the messages of that time. A timeout of a request that was under way and a 400 are not among them: they are
    mostly the fault of the message. So can the others be, see ``_own_fault``."""
    for e in _causes(exc):
        if isinstance(e, openai.APITimeoutError):
            continue  # an APIConnectionError too; a server that is away has a ConnectTimeout behind it
        status = getattr(e, "status_code", None)
        if status in (401, 403, 404) or isinstance(status, int) and status >= 500 or isinstance(e, (
            ConnectionError, httpx.ConnectError, httpx.ConnectTimeout, openai.APIConnectionError,
            ServiceUnavailable, SessionExpired,
        )):
            return e
    return None


# When the model last did what a job asked.
_worked_at: datetime.datetime | None = None


def _own_fault(payload: dict) -> bool:
    """Whether another job got through since this one was last refused, so that the refusal is
    about this message: some providers answer 403 or 500 to a text they do not like."""
    refused_at = payload.get("refused_at")
    return refused_at is not None and _worked_at is not None and _worked_at > refused_at


def _error_text(exc: BaseException) -> str:
    text = f"{type(exc).__name__}: {exc}"
    cause = exc.__cause__
    return f"{text} (caused by {type(cause).__name__}: {cause})" if cause else text


def _quota_pause(times: int) -> datetime.timedelta:
    """How long to wait after the provider refused ``times`` times in a row."""
    # The exponent is capped only to keep the number small; the pause stops growing long before.
    seconds = QUOTA_PAUSE_SECONDS * 2 ** min(times - 1, 16)
    return datetime.timedelta(seconds=min(seconds, QUOTA_PAUSE_MAX_SECONDS))


class _QuotaGate:
    """Holds a topic's LLM jobs back while the provider's quota is used up, or it is away.

    All jobs share one provider, so when one is refused the others would be too, and trying
    each would only burn a request per job. After a pause one job is let through as a probe;
    the gate opens when it succeeds and closes for longer when it is refused as well.
    """

    def __init__(self) -> None:
        self.refused = 0  # times in a row
        self.closed_until = datetime.datetime.min

    @property
    def closed(self) -> bool:
        return utcnow() < self.closed_until

    def record(self, kind: str, outcome: str) -> None:
        if outcome in WAITING:
            # A job that was already running when another one closed the gate says nothing new.
            if not self.closed:
                self.refused += 1
                self.closed_until = utcnow() + _quota_pause(self.refused)
        elif outcome == "ok" and kind != KB_DELETE:
            self.refused, self.closed_until = 0, datetime.datetime.min


# ── One job ─────────────────────────────────────────────────────────────────────────────


async def handle_message(graphiti, payload: dict) -> str:
    """Run one attempt of a job. Returns the outcome. Never raises: every path has already
    recorded the result. After "retrying" and those in ``WAITING`` the payload carries
    ``not_before`` and the caller postpones the row; after every other outcome it deletes it."""
    global _worked_at
    job_id, kind = payload["job_id"], payload["kind"]

    if reason := await asyncio.to_thread(_is_stale, payload):
        logger.warning("Dropping stale job: %s", reason, extra={"job_id": job_id})
        if reason != CLEARED:
            await asyncio.to_thread(
                _finish, job_id, "failed", f"dropped: {reason}", never_ran_in=payload["project_id"]
            )
        return "stale"

    if kind == COMMUNITIES and not settings.communities_enabled:
        await asyncio.to_thread(
            _finish, job_id, "failed",
            "community rebuilds are disabled (COMMUNITIES_ENABLED=false)",
            never_ran_in=payload["project_id"],
        )
        return "failed"

    should_run, attempts = await asyncio.to_thread(_claim, payload)
    if should_run is None:
        payload["not_before"] = utcnow() + datetime.timedelta(seconds=RETRY_PAUSES[0])
        return "retrying"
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
    parts_before = (await asyncio.to_thread(load_progress, job_id))[0]
    job = asyncio.create_task(_run_job(graphiti, payload))
    reporter = asyncio.create_task(_report_while_working(job_id, job))
    try:
        await asyncio.wait_for(job, deadline)
        # Written here, not left to the handler: idempotency rests on the row being terminal.
        await asyncio.to_thread(_finish, job_id, "done")
        outcome = "ok"
        # A message without a fact in it never asked the embedder. A rebuild says it itself.
        if (await asyncio.to_thread(load_progress, job_id))[1]:
            _worked_at = utcnow()
    except asyncio.TimeoutError:
        logger.error("Job exceeded its deadline", extra={"job_id": job_id, "kind": kind})
        parts = (await asyncio.to_thread(load_progress, job_id))[0]
        if parts > parts_before:
            # A long message whose parts are stored one by one: it goes on with the next part.
            payload["not_before"] = utcnow()
            await asyncio.to_thread(
                _keep_open, job_id, "retrying",
                f"stored {parts} parts in {deadline:.0f}s and goes on", count_attempt=False,
            )
            outcome = "retrying"
        else:
            # Terminal, not retried: a job that ran out of time will almost certainly do so
            # again, and each attempt costs its full deadline of LLM spend.
            await asyncio.to_thread(_finish, job_id, "failed", f"timed out after {deadline:.0f}s")
            outcome = "failed"
    except Exception as e:
        logger.exception("Job failed", extra={"job_id": job_id, "kind": kind})
        now = utcnow()
        quota = _quota_error(e)
        refusal = quota or (None if _own_fault(payload) else _away_error(e))
        payload["refused_at"] = now
        # The ledger row stays non-terminal in the first two cases, or _claim would refuse the
        # next attempt. The jobs behind this one go ahead meanwhile, so one poison job cannot
        # stall the queue.
        if refusal and now - payload.setdefault("waiting_since", now) < QUOTA_PATIENCE:
            payload["quota_waits"] = payload.get("quota_waits", 0) + 1
            payload["not_before"] = now + _quota_pause(payload["quota_waits"])
            outcome = WAITING_FOR_QUOTA if quota else WAITING_FOR_MODEL
            await asyncio.to_thread(
                _keep_open, job_id, outcome, str(quota) if quota else _error_text(e),
                count_attempt=False,
            )
        elif not refusal and attempts < MAX_ATTEMPTS:
            payload["not_before"] = now + datetime.timedelta(seconds=RETRY_PAUSES[attempts - 1])
            await asyncio.to_thread(_keep_open, job_id, "retrying", _error_text(e))
            outcome = "retrying"
        else:
            await asyncio.to_thread(_finish, job_id, "failed", _error_text(e))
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


# ── Look-ahead ──────────────────────────────────────────────────────────────────────────


def _next_episodes(
    running: list[tuple[int, dict]], projects: set[str], limit: int
) -> tuple[list[tuple[tuple[int, int], dict]], set[int]]:
    """What is stored next in ``projects``, in order and fairly between them: ``((row, part),
    episode)``, the further parts of the running messages first. And the rows that still count."""
    messages = [(i, p) for i, p in running if p["kind"] == INGEST]
    ids = frozenset(i for i, _ in running)
    lines = [upcoming(project, ids, limit) for project in sorted(projects)]
    waiting = [
        item for turn in itertools.zip_longest(*lines) for item in turn
        if item is not None and not _is_stale(item[1])
    ]
    episodes = []
    for item_id, payload in messages + waiting:
        parts = list(enumerate(episodes_of(**_message(payload))))
        if len(parts) > 1:
            # Those that are stored, and of a running message the one that is being stored.
            done = load_progress(payload["job_id"])[0] + (item_id in ids)
            parts = parts[done:]
        elif item_id in ids:
            continue
        episodes += (((item_id, part), episode) for part, episode in parts)
    return episodes, {i for i, _ in messages + waiting}


async def _look_ahead(ahead: Lookahead, running: list[tuple[int, dict]], allowed: bool) -> None:
    projects = {p["project_id"] for _, p in running if p.get("project_id")} | ahead.projects
    if not projects:
        return
    try:
        episodes, alive = await asyncio.to_thread(
            _next_episodes, running, projects, settings.ingest_lookahead * 2
        )
        ahead.prepare(episodes, alive, allowed)
    except Exception:
        # The messages themselves go on without it.
        logger.exception("Could not look ahead")


# ── The loops ───────────────────────────────────────────────────────────────────────────


def _concurrency(topic: str) -> int:
    # A community rebuild is synchronous Python for minutes at a time; a second one on the same
    # loop would only queue behind it, so that topic stays at one.
    return max(1, settings.ingest_concurrency) if topic == INGEST else 1


async def _run(topic: str) -> None:
    """Drain ``topic`` with up to ``_concurrency(topic)`` jobs in flight, never two of the
    same project at once, and no more than one LLM job while the quota is in doubt."""
    # The API already ran preflight and built the indices; a second pass would only repeat
    # the same LLM probe.
    graphiti = await init_graphiti(checks=False)
    limit = _concurrency(topic)
    logger.info("Worker ready: topic=%s concurrency=%d", topic, limit)
    running: dict[asyncio.Task, tuple[int, dict]] = {}
    gate = _QuotaGate()
    ahead = None
    if topic == INGEST and settings.ingest_lookahead > 0:
        ahead = Lookahead(
            graphiti, settings.ingest_lookahead,
            lambda e: _quota_error(e) is not None or _away_error(e) is not None,
        )

    async def run_one(item_id: int, payload: dict) -> str:
        outcome = await handle_message(graphiti, payload)
        if outcome in ("retrying", *WAITING):
            await asyncio.to_thread(postpone, item_id, payload)
        else:
            await asyncio.to_thread(delete_item, item_id)
        return outcome

    try:
        while not _shutdown.is_set():
            wake[topic].clear()
            while len(running) < limit:
                busy = frozenset(p["project_id"] for _, p in running.values() if p.get("project_id"))
                ids = frozenset(i for i, _ in running.values())
                probe = gate.refused > 0
                llm = not gate.closed and not (
                    probe and any(p["kind"] != KB_DELETE for _, p in running.values())
                )
                try:
                    item = await asyncio.to_thread(next_item, topic, busy, ids, llm, probe)
                except Exception:
                    # The jobs under way go on. Leaving the loop here ended ingestion until the
                    # next restart, while messages were still accepted.
                    logger.exception("Could not read the queue of topic %s", topic)
                    await asyncio.sleep(RESTART_PAUSE_SECONDS)
                    item = None
                if item is None:
                    break
                item_id, payload = item
                task = asyncio.create_task(run_one(item_id, payload))
                running[task] = (item_id, payload)
            if ahead is not None:
                await _look_ahead(ahead, list(running.values()), gate.refused == 0)
            if running:
                # Wake when a slot frees up, or poll for new work every 2s while all slots are
                # not yet full (an insert also sets the event, but this loop cannot await a
                # threading.Event and tasks at the same time).
                done, _ = await asyncio.wait(
                    running, timeout=2.0, return_when=asyncio.FIRST_COMPLETED
                )
                for task in done:
                    kind = running.pop(task)[1]["kind"]
                    if task.exception() is not None:
                        logger.error(
                            "Job runner crashed", exc_info=task.exception(),
                            extra={"topic": topic},
                        )
                    else:
                        gate.record(kind, task.result())
            else:
                await asyncio.to_thread(wake[topic].wait, 2.0)
        # Shutting down: let jobs already started finish (or be abandoned with the process at
        # the join timeout; their rows survive and rerun on the next start).
        if ahead is not None:
            ahead.stop()
        if running:
            await asyncio.wait(running)
    finally:
        if ahead is not None:
            await ahead.close()
        await graphiti.close()


def _thread_main(topic: str) -> None:
    while not _shutdown.is_set():
        try:
            asyncio.run(_run(topic))
        except Exception:
            logger.exception("Worker %s ended; it starts again in %ds", topic, RESTART_PAUSE_SECONDS)
            _shutdown.wait(RESTART_PAUSE_SECONDS)


def start_workers() -> list[threading.Thread]:
    _shutdown.clear()
    release_waiting()
    threads = [
        threading.Thread(target=_thread_main, args=(t,), name=f"worker-{t}", daemon=True)
        for t in (INGEST, COMMUNITIES)
    ]
    for t in threads:
        t.start()
    return threads


def stop_workers(threads: list[threading.Thread]) -> None:
    """Ask the loops to stop after their current job. A job still running at the timeout, which is
    one for all of them, is abandoned with the process; its queue row survives, so it reruns on the
    next start. Docker and Kubernetes end a process that takes longer than they wait."""
    _shutdown.set()
    for topic in wake:
        wake[topic].set()
    deadline = time.monotonic() + settings.graceful_shutdown_seconds
    for t in threads:
        t.join(timeout=max(0.0, deadline - time.monotonic()))
