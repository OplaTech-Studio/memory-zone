import asyncio
import copy
import hashlib
import json
import logging
import unicodedata
from bisect import bisect_right
from datetime import datetime, timedelta, timezone
from functools import partial
from uuid import uuid4
from weakref import WeakValueDictionary

import anyio.to_thread
from fastapi import APIRouter, Depends, File, Form, HTTPException, UploadFile
from graphiti_core import Graphiti
from graphiti_core.search.search import search as graphiti_search
from graphiti_core.search.search_config import SearchConfig, SearchResults
from graphiti_core.search.search_config_recipes import (
    COMBINED_HYBRID_SEARCH_RRF,
    EDGE_HYBRID_SEARCH_RRF,
)
from graphiti_core.search.search_filters import (
    ComparisonOperator,
    DateFilter,
    SearchFilters,
)
from graphiti_core.prompts.prompt_helpers import to_prompt_json
from sqlalchemy import func
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, defer

from app.auth import verify_caller
from app.config import settings
from app.dependencies import get_db, get_graphiti, require_project
from app.groups import enforce_scope, memory_group_id, resolve_group_ids, scope_error
from app.models.database import (
    DBIngestionJob,
    DBKbDocument,
    DBKbDocumentChunk,
    DBQueueItem,
    DBUser,
    SessionLocal,
    utcnow,
)
from app.models.schemas import (
    AddMessageRequest,
    KbDiffRequest,
    KbEditRequest,
    RetrieveContextRequest,
    SearchRequest,
)
from app.routes.code import BodyLimitRoute
from app.services import code_graph, code_index, reranker
from app.services.kb import (
    DOC_SAGA_PREFIX,
    SWEEP_PREFIX,
    chunk,
    parse_document,
    saga_for,
    slugify,
    slugify_ascii,
    sweep_saga,
    without_accents,
)
from app.services.queue import INGEST, KB_DELETE, is_queued, publish, publish_once
from app.services.search_words import is_sure

logger = logging.getLogger(__name__)

router = APIRouter(tags=["Memory"], route_class=BodyLimitRoute)

# What the form of an upload may have beside the file: its other fields, and the lines between them.
FORM_BYTES = 64 * 1024


def _record_retrieval(project_id: str, token_estimate: int) -> None:
    """Accumulate this project's real retrieval size, for /admin/metrics' savings estimate.

    Blocking DB call — dispatched to a worker thread by the caller, since get_context runs on
    the event loop.
    """
    from app.models.database import DBRetrievalStats, SessionLocal

    db = SessionLocal()
    try:
        # Added up by the database: agents ask at the same time, and a sum made here loses theirs.
        tokens = max(0, token_estimate)
        row = db.query(DBRetrievalStats).filter(DBRetrievalStats.project_id == project_id)
        more = {
            "calls": DBRetrievalStats.calls + 1,
            "total_tokens": DBRetrievalStats.total_tokens + tokens,
        }
        if not row.update(more, synchronize_session=False):
            try:
                db.add(DBRetrievalStats(project_id=project_id, calls=1, total_tokens=tokens))
                db.flush()
            except IntegrityError:  # another call made the first row in between
                db.rollback()
                row.update(more, synchronize_session=False)
        db.commit()
    except Exception:
        logger.exception("Failed to record retrieval size for project %s", project_id)
    finally:
        db.close()


def _parse_bounds(
    start_date: str | None, end_date: str | None
) -> tuple[datetime | None, datetime | None]:
    """Parse the ISO range into (lower, upper), dropping anything unparseable.

    Naive input is read as UTC. Graph timestamps come back timezone-aware, and comparing the
    two kinds raises TypeError — a 500 on a request whose only sin was ``2026-03-01``.
    """
    parsed: list[datetime | None] = []
    for raw in (start_date, end_date):
        if not raw:
            parsed.append(None)
            continue
        try:
            dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        except ValueError:
            logger.warning("Ignoring invalid date filter: %s", raw)
            parsed.append(None)
            continue
        parsed.append(dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc))
    return parsed[0], parsed[1]


def _build_search_filter(start_date: str | None, end_date: str | None) -> SearchFilters | None:
    """Build a SearchFilters constraining ``valid_at`` to the given ISO date range, or None.

    Only edges are actually constrained by this — see ``_apply_date_scope``.
    """
    lo, hi = _parse_bounds(start_date, end_date)
    date_filters = [
        DateFilter(date=dt, comparison_operator=op)
        for dt, op in (
            (lo, ComparisonOperator.greater_than_equal),
            (hi, ComparisonOperator.less_than_equal),
        )
        if dt is not None
    ]
    return SearchFilters(valid_at=[date_filters]) if date_filters else None


def _only_current(search_filter: SearchFilters | None) -> SearchFilters:
    """Narrow a filter to facts that are true now: not expired, and no end date in the past."""
    out = search_filter or SearchFilters()
    out.expired_at = [[DateFilter(comparison_operator=ComparisonOperator.is_null)]]
    out.invalid_at = [
        [DateFilter(comparison_operator=ComparisonOperator.is_null)],
        [DateFilter(date=datetime.now(timezone.utc),
                    comparison_operator=ComparisonOperator.greater_than)],
    ]
    return out


async def _search_graph(
    graphiti: Graphiti, query: str, group_ids: list[str], recipe: SearchConfig, limit: int,
    search_filter: SearchFilters | None,
) -> tuple[SearchResults, list[float] | None]:
    """Search by words and by meaning. Returns the results and the vector of the question.

    Without the embedder there is no vector, and the words alone decide. The question is embedded
    here and not by graphiti, which ends the search when that fails, and whose caller needs the
    vector for the scores.
    """
    config = copy.deepcopy(recipe)
    config.limit = limit
    text = query.replace("\n", " ")[:code_index.MAX_EMBED_INPUT_CHARS]
    vector = None
    if text.strip():
        try:
            vector = await asyncio.wait_for(
                graphiti.embedder.create(input_data=[text]),
                timeout=code_index.QUESTION_EMBED_SECONDS,
            ) or None
            if vector is None:
                raise ValueError("it answered with an empty vector")
        except Exception as e:
            logger.warning("Searching by words only, the embedder is away: %s: %s",
                           type(e).__name__, e)
            _words_only(config)
    ask = partial(graphiti_search, graphiti.clients, query, group_ids, config,
                  search_filter or SearchFilters())
    try:
        return await ask(query_vector=vector), vector
    except Exception as e:
        if vector is None:
            raise
        # Neo4j refuses to compare vectors of two sizes, which is what is left after another
        # embedding model was set: the words still find what they can.
        logger.warning("The search by meaning failed, searching by words only: %s: %s",
                       type(e).__name__, e)
        _words_only(config)
        return await ask(query_vector=None), None


def _words_only(config: SearchConfig) -> None:
    # graphiti compares communities by vector whatever their configuration says.
    config.community_config = None
    for part in (config.edge_config, config.node_config):
        if part is not None:
            part.search_methods = [m for m in part.search_methods if m.value != "cosine_similarity"]


# Neo4j maps the cosine from -1..1 to 0..1; search_memory maps it back.
_EDGE_DETAILS = """
MATCH (n:Entity)-[e:RELATES_TO]->(m:Entity)
WHERE e.uuid IN $uuids
RETURN e.uuid AS uuid, n.name AS source, m.name AS target,
       vector.similarity.cosine(e.fact_embedding, $vector) AS similarity
"""


async def _edge_details(graphiti, edges: list, vector: list[float] | None) -> dict[str, dict]:
    """The names of both ends and the score of each edge. graphiti returns neither: an edge
    carries only the uuids of its ends, and its search only a rank."""
    if not edges:
        return {}
    res = await graphiti.driver.execute_query(
        _EDGE_DETAILS, uuids=[e.uuid for e in edges], vector=vector
    )
    return {
        r["uuid"]: {
            "source": r["source"],
            "target": r["target"],
            "score": (
                None if r["similarity"] is None
                else round(min(1.0, max(0.0, 2 * r["similarity"] - 1)), 4)
            ),
        }
        for r in res.records
    }


_AUTHOR_PREFIX = "Added by developer: "


async def _fact_authors(graphiti, edges: list, project_id: str) -> dict[str, list[str]]:
    """Map each edge uuid to the people whose messages the fact was extracted from.

    An edge stores the uuids of the episodes it came from, and every episode this service
    ingests records its writer in ``source_description`` (see memory_service). So authorship of
    a fact is already in the graph — it has simply never been shown anywhere except the
    per-edge lineage endpoint, which you have to already know a uuid to call.

    One batched lookup for every episode across every edge, not one per edge: this runs on the
    read path that agents call constantly, and a query per fact would put N round trips on the
    event loop for a single request.

    Scoped like lineage is, and for the same reason: the uuid list lives on the edge, so it is
    only as trustworthy as whatever wrote it. An episode that resolves outside this project is
    dropped rather than attributed.
    """
    wanted = {uuid for e in edges for uuid in (getattr(e, "episodes", None) or [])}
    if not wanted:
        return {}
    episodes = enforce_scope(
        await graphiti.nodes.episode.get_by_uuids(list(wanted)), project_id, "fact attribution"
    )
    by_uuid: dict[str, str] = {}
    for ep in episodes:
        desc = getattr(ep, "source_description", "") or ""
        # Fall back to the raw description rather than dropping the row: an episode written by
        # an older version of this service, or injected by hand, still came from someone.
        by_uuid[ep.uuid] = desc[len(_AUTHOR_PREFIX):] if desc.startswith(_AUTHOR_PREFIX) else desc
    out: dict[str, list[str]] = {}
    for e in edges:
        names = sorted({by_uuid[u] for u in (getattr(e, "episodes", None) or []) if u in by_uuid})
        if names:
            out[e.uuid] = names
    return out


def _render_context(
    facts: list, entities: list, episodes: list, code: list | None = None
) -> str:
    """The block itself. Section names and order match what callers' prompts already expect.

    ``<CODE_CONTEXT>`` is appended only when ``code`` is non-empty so projects without a synced
    code index receive the exact byte-for-byte block they always did.
    """
    code_section = ""
    if code:
        code_section = f"\n    <CODE_CONTEXT>\n            {to_prompt_json(code)}\n    </CODE_CONTEXT>"
    return f"""
    FACTS and ENTITIES represent relevant context to the current conversation.

    These are the most relevant facts and their valid and invalid dates. Facts are considered
    valid between their valid_at and invalid_at dates. Facts with an invalid_at date of
    "Present" are considered valid. contributed_by names the teammates whose messages the fact
    was extracted from.
    <FACTS>
            {to_prompt_json(facts)}
    </FACTS>
    <ENTITIES>
            {to_prompt_json(entities)}
    </ENTITIES>
    <EPISODES>
            {to_prompt_json(episodes)}
    </EPISODES>{code_section}
"""


def _estimate_tokens(text: str) -> int:
    """Token estimate without a tokenizer, erring high so a ``max_tokens`` budget holds.

    ASCII text runs about four characters per token in every common tokenizer. Characters
    outside ASCII do not: a Vietnamese syllable with its diacritics, or a CJK character, is
    commonly one token or more on its own. Counting them at 1/4 (the previous estimate) made a
    Vietnamese context block come out far larger than the budget it was cut to. Here each
    non-ASCII character counts as a whole token and ASCII as a quarter; English estimates are
    unchanged, and other scripts are overestimated rather than under.
    """
    ascii_chars = len(text.encode("ascii", "ignore"))
    return (ascii_chars + 3) // 4 + len(text) - ascii_chars


def _assemble_context(
    results,
    authors: dict[str, list[str]],
    max_tokens: int | None,
    code_items: list[dict] | None = None,
) -> tuple[str, dict]:
    """Build the block an agent injects, bounded to ``max_tokens``. Returns (block, report).

    Replaces graphiti's ``search_results_to_context_string``, which emits facts as
    ``{fact, valid_at, invalid_at}`` — nowhere to put an author, and all-or-nothing about size.

    Two things it adds, and both need per-item control, which is why the helper had to be
    replaced rather than wrapped:

    *Attribution.* Facts carry ``contributed_by``; entities deliberately do not. A fact comes
    from specific episodes, while an entity summary is synthesised across everything that ever
    mentioned it, so crediting one person for it would be a guess dressed as provenance.
    Episodes already carry their own author in ``source_description``.

    *A bound.* ``num_results`` caps how many items come back, not how long they are, and
    ``<EPISODES>`` prints the ingested message verbatim — so one long ``add_memory`` call made
    every later read of that project expensive, with no way for a caller to know in advance what
    injecting memory would cost them. A count is not a budget.

    Dropped tail-first, and by section in the order episodes, entities, facts. Search already
    ranked each list, so the tail is the least relevant. Episodes go first because they are the
    bulkiest and the most redundant — facts are extracted *from* them — and facts go last
    because they are the highest value per token and the only section carrying dates and
    authorship.

    Whole items are dropped, never truncated mid-content: half a sentence of someone's memory
    presented as context is worse than its absence, and a model cannot tell it was cut. So a
    single episode larger than the whole budget costs every episode, which is the right trade.

    The final string is measured, not predicted: how many items of a section fit is searched by
    halves, over rendered blocks. Adding up estimates of the items would make the bound
    approximate, and an approximate cap is not a guarantee anyone can build on. Dropping them one
    by one took five seconds for 200 long messages, in which the server answered nobody.

    No COMMUNITIES section — excluded upstream (see get_context), because a cluster summary
    cannot be attributed to any single subject.
    """
    facts = [
        {
            "fact": e.fact,
            "valid_at": str(e.valid_at),
            "invalid_at": str(e.invalid_at or "Present"),
            # A reader — human or model — can see the answer came from a teammate, which is
            # what makes writing memory feel worth doing.
            "contributed_by": authors.get(e.uuid, []),
        }
        for e in results.edges
    ]
    entities = [{"entity_name": n.name, "summary": n.summary} for n in results.nodes]
    episodes = [
        {"source_description": ep.source_description, "content": ep.content}
        for ep in results.episodes
    ]
    code = list(code_items or [])
    has_code = bool(code)
    offered = {"facts": len(facts), "entities": len(entities), "episodes": len(episodes)}
    if has_code:
        offered["code"] = len(code)

    if not max_tokens or max_tokens <= 0:
        block = _render_context(facts, entities, episodes, code)
        return block, {
            "max_tokens": None, "truncated": False, "dropped": {},
            "kept": dict(offered), "offered": offered,
        }

    # Drop order: bulkiest raw episodes first, then code chunks, then entities, facts last.
    sections: dict[str, list] = {"facts": facts, "entities": entities, "episodes": episodes}
    drop_order: tuple[str, ...] = ("episodes", "entities", "facts")
    if has_code:
        sections["code"] = code
        drop_order = ("episodes", "code", "entities", "facts")

    for name in drop_order:
        items = sections[name]

        def tokens(kept: int) -> int:
            return _estimate_tokens(_render_context(**{"code": code, **sections, name: items[:kept]}))

        if tokens(len(items)) <= max_tokens:
            break
        fitting = bisect_right(range(len(items)), max_tokens, key=tokens)  # of 0, 1, 2, ... items
        del items[max(0, fitting - 1):]
    kept = {"facts": len(facts), "entities": len(entities), "episodes": len(episodes)}
    if has_code:
        kept["code"] = len(code)
    dropped = {k: offered[k] - kept[k] for k in offered if offered[k] != kept[k]}

    if not any(kept.values()):
        # Either way the block is returned empty rather than as a well-formed shell: the wrapper
        # — preamble plus tags plus empty arrays — costs about 110 tokens on its own, and
        # charging a caller for those to be told nothing is worse than answering nothing. An
        # empty string costs zero and reads correctly at the call site (`if context:`).
        #
        # But the two reasons for it are different claims and must not be conflated. Nothing
        # offered means the search simply found nothing — an ordinary, common answer that is
        # neither a warning nor something a bigger budget would fix. Items offered and none kept
        # means the budget was too small to fit even one, which IS worth saying, because
        # otherwise a caller cannot tell "this project has no memory yet" from "your cap hid all
        # of it". Reporting the first as the second told every reader of an empty project to go
        # and raise their budget, and logged a warning on each read for good measure.
        too_small = any(offered.values())
        if too_small:
            logger.warning(
                "Context budget %d left no room for any of %d matching item(s) (the empty block "
                "alone costs ~%d); returning nothing. Raise max_tokens or CONTEXT_MAX_TOKENS.",
                max_tokens, sum(offered.values()), _estimate_tokens(_render_context([], [], [])),
            )
        return "", {
            "max_tokens": max_tokens, "truncated": too_small, "dropped": dropped,
            "kept": kept, "offered": offered, "budget_too_small": too_small,
        }

    block = _render_context(facts, entities, episodes, code)
    return block, {
        "max_tokens": max_tokens,
        "truncated": bool(dropped),
        "dropped": dropped,
        "kept": kept,
        "offered": offered,
        "budget_too_small": False,
    }


def _apply_date_scope(results, start_date: str | None, end_date: str | None) -> bool:
    """Make a date-range request mean the same thing for every result type. Returns whether
    a range was applied.

    Graphiti honours ``SearchFilters.valid_at`` on edges only. Its node filter builder handles
    labels and nothing else, its episode search names the parameter ``_search_filter`` and
    never reads it, and community search is not passed a filter at all. So a request for one
    month returned that month's facts alongside entities and episodes from any time — and in
    /memory/context all of it is assembled into one block with no dates attached, so the caller
    cannot see which rows honoured the range. Worse than a wrong answer: a confidently
    mistimed one, on the very axis this service exists to get right.

    Episodes carry ``valid_at``, so they are filtered here. Entities do not have a validity
    interval at all — only ``created_at``, which is when the graph first heard of them, not
    when anything about them was true — so a range cannot be honoured for them and they are
    dropped rather than silently passed through as current. A dated question is a question
    about facts; ``<FACTS>`` is the section that can answer it.
    """
    lo, hi = _parse_bounds(start_date, end_date)
    if lo is None and hi is None:
        return False

    def in_range(dt: datetime | None) -> bool:
        if dt is None:
            return False
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return (lo is None or dt >= lo) and (hi is None or dt <= hi)

    results.episodes = [ep for ep in results.episodes if in_range(getattr(ep, "valid_at", None))]
    results.nodes = []
    results.communities = []  # they have no time of their own either
    return True


def _check_scope(project_id: str, agent_id: str | None) -> None:
    """Reject ids Graphiti will refuse, with a message that names the offending field.

    Covers projects created before this was validated at creation time — those ids cannot be
    repaired, so the useful thing is to say so plainly instead of raising a 500 from inside
    graphiti's search on every call.
    """
    for value, field in ((project_id, "project_id"), (agent_id, "agent_id")):
        if value is None:
            continue
        if problem := scope_error(value, field):
            raise HTTPException(status_code=400, detail=problem)


@router.post("/memory/add")
async def add_memory(
    req: AddMessageRequest,
    api_user: DBUser = Depends(verify_caller),
):
    """Queue an episode for ingestion. Returns immediately with a job id to poll.

    Writes only the queue row; the worker writes the job's ledger row when it starts, so
    ``GET /memory/jobs/{id}`` reads "queued, but no row" as "not started yet". 404 for a
    project that does not exist: the worker would drop the job, and nobody would hear of it.

    A ``job_id`` that the project has used already is the same message sent again: nothing is
    queued, and ``state`` says how it is. The ``job_id`` to poll is the one in the answer, which
    is another one when some other project has used that of the request.
    """
    _check_scope(req.project_id, req.agent_id)
    if (req.session_id or req.saga or "").startswith((DOC_SAGA_PREFIX, SWEEP_PREFIX)):
        # The worker would take the message for a part of that document, and drop it.
        raise HTTPException(
            status_code=400,
            detail=(
                f"session_id must not start with {DOC_SAGA_PREFIX!r} or {SWEEP_PREFIX!r}, "
                "which are for documents"
            ),
        )
    await asyncio.to_thread(require_project, req.project_id)

    reference_time = None
    if req.timestamp:
        try:
            reference_time = datetime.fromisoformat(req.timestamp.replace("Z", "+00:00"))
        except ValueError:
            logger.warning("Ignoring invalid timestamp: %s", req.timestamp)

    job_id, state = await publish_once(
        {
            "job_id": str(req.job_id or uuid4()),
            "kind": INGEST,
            "project_id": req.project_id,
            "agent_id": req.agent_id,
            "message": req.message,
            "saga": req.session_id or req.saga,  # session thread wins; falls back to saga
            "role": req.role,
            "reference_time": reference_time,
            "username": api_user.username,
        }
    )
    if state is not None:
        # Not queued again, whatever the state: a failed job already used its attempts,
        # and a caller that wants it re-run sends a new id.
        return {
            "status": "success", "message": "Job already exists",
            "job_id": job_id, "state": state,
        }
    return {
        "status": "success",
        "message": "Queued for ingestion",
        "job_id": job_id,
    }


@router.get("/memory/jobs/{job_id}")
def get_ingestion_job(
    job_id: str,
    api_user: DBUser = Depends(verify_caller),
    db: Session = Depends(get_db),
):
    """Poll the status of a queued ingestion.

    ``state`` is ``pending``, ``running``, ``retrying`` (an attempt failed, the next one comes
    after a pause), ``waiting for quota`` (the model provider refuses at the moment),
    ``waiting for the model`` (it, the embedder or Neo4j is away), ``done``
    or ``failed``. ``error`` says why in the three states after a failure. 404 when the server
    knows nothing of the job: it was never queued here, its project was flushed, or its document
    was deleted before the job ran.

    Once the job is finished, ``edges`` lists the uuids of the facts it created or changed. An
    empty list means that nothing in the message was kept as a fact; null means that this was
    not recorded (removals, community rebuilds and jobs older than this field).
    """
    # Read before the ledger: a job that finishes between the two reads is then still found.
    queued = is_queued(job_id)
    job = db.query(DBIngestionJob).filter(DBIngestionJob.id == job_id).first()
    if job is None:
        # The worker writes the row when it starts the job, so a queued job may have none yet.
        if not queued:
            raise HTTPException(status_code=404, detail=f"No job {job_id!r}")
        return {
            "status": "success",
            "job": {
                "id": job_id, "state": "pending", "error": None, "created_at": None,
                "edges": None,
            },
        }
    return {
        "status": "success",
        "job": {
            "id": job.id,
            "state": job.status,
            "error": job.error,
            "created_at": job.created_at.isoformat() if job.created_at else None,
            "edges": (
                json.loads(job.edges)
                if job.edges is not None and job.status in ("done", "failed") else None
            ),
        },
    }


@router.post("/memory/search")
async def search_memory(
    req: SearchRequest,
    graphiti: Graphiti = Depends(get_graphiti),
    api_user: DBUser = Depends(verify_caller),
):
    """Search project memories by words and by meaning (API key or signed-in session).

    The facts are in ``raw_edges`` (``search_type: "edges"``, the default) or ``edges``
    (``"hybrid"``), best first. Each has its ``uuid``, ``source`` and ``target`` (entity names),
    ``name`` (the relation), ``fact`` (the sentence), ``valid_at``, ``invalid_at``,
    ``expired_at`` and ``score``: the cosine similarity of the question and the sentence, 0 to
    1, or null for a fact without an embedding.

    Facts that are no longer true are included unless ``current_only`` is set. ``min_score``
    leaves out facts below it and facts without a score. No LLM is called; the optional
    reranker is, except with ``current_only``.

    The facts come best first, by words and meaning together (``best_first: true``): the order
    says more than ``score``, which knows the meaning only. ``sure`` is true for one
    fact at most, the best one when it is about the question beyond doubt: a client that shows
    what nobody asked for shows this one or none.

    While the embedder is away, the words of the question alone find facts, their ``score`` is
    null and the answer has ``words_only: true``; with ``min_score`` it is a 503.
    """
    _check_scope(req.project_id, req.agent_id)
    try:
        search_filter = _build_search_filter(req.start_date, req.end_date)
        if req.current_only:
            search_filter = _only_current(search_filter)
        # Same resolution as the list endpoints: one agent's subgroup, or the whole
        # project (all subgroups + legacy) when no agent_id is given.
        group_ids = await resolve_group_ids(req.project_id, req.agent_id)

        hybrid = req.search_type == "hybrid"
        results, vector = await _search_graph(
            graphiti, req.query, group_ids,
            COMBINED_HYBRID_SEARCH_RRF if hybrid else EDGE_HYBRID_SEARCH_RRF,
            req.num_results, search_filter,
        )
        # Said only when it is so. Without it, "nothing found" would read like "not in memory".
        words_only = {"words_only": True} if vector is None and req.query.strip() else {}
        if words_only and req.min_score is not None:
            raise HTTPException(
                status_code=503, detail="the embedder is away, and min_score needs its scores"
            )
        scope = lambda items, kind: enforce_scope(  # noqa: E731
            items, req.project_id, f"/memory/search {kind}"
        )
        scoped_edges = scope(results.edges, "edges")
        details = await _edge_details(graphiti, scoped_edges, vector)
        # An edge without details was deleted between the two queries.
        scoped_edges = [e for e in scoped_edges if e.uuid in details]
        found = scoped_edges
        if req.min_score is not None:
            scoped_edges = [
                e for e in scoped_edges
                if (score := details[e.uuid]["score"]) is not None and score >= req.min_score
            ]
        if not req.current_only:
            scoped_edges = await reranker.rerank_memory_edges(req.query, scoped_edges)
        # Only the first can be, in the order that is answered: a second one was wrong too often
        # to be worth its tokens. Those left out count for how far it is ahead.
        kept = {e.uuid for e in scoped_edges}
        sure = is_sure(req.query, [
            (f"{e.name} {e.fact}", details[e.uuid]["score"])
            for e in [*scoped_edges, *(f for f in found if f.uuid not in kept)]
        ]) and bool(scoped_edges)
        for n, e in enumerate(scoped_edges):
            details[e.uuid]["sure"] = sure and n == 0

        if hybrid:
            date_scoped = _apply_date_scope(results, req.start_date, req.end_date)
            authors = await _fact_authors(graphiti, scoped_edges, req.project_id)
            return {
                "status": "success",
                **words_only,
                "best_first": True,
                "search_type": "hybrid",
                # Entities are omitted entirely under a date range rather than returned
                # unfiltered — they have no validity interval to filter on.
                "date_scoped": date_scoped,
                # Edge uuid -> the teammates whose messages each fact came from.
                "contributors": authors,
                "edges": [
                    {
                        **e.model_dump(), **details[e.uuid],
                        "contributed_by": authors.get(e.uuid, []),
                    }
                    for e in scoped_edges
                ],
                "nodes": [n.model_dump() for n in scope(results.nodes, "nodes")],
                "episodes": [ep.model_dump() for ep in scope(results.episodes, "episodes")],
                "communities": [
                    c.model_dump() for c in scope(results.communities, "communities")
                ],
            }
        else:
            return {
                "status": "success",
                **words_only,
                # Before this was here, the order was worth less than the scores.
                "best_first": True,
                "search_type": "edges",
                "context": [e.fact for e in scoped_edges],
                "raw_edges": [{**e.model_dump(), **details[e.uuid]} for e in scoped_edges],
            }
    except HTTPException:
        raise
    except Exception:
        logger.exception("Memory search failed")
        raise HTTPException(status_code=500, detail="internal error")


async def _gather_code_context(
    graphiti: Graphiti,
    project_id: str,
    query: str,
    entity_names: list[str],
    tree_id: str | None,
    code_limit: int,
) -> list[dict]:
    """Retrieve hybrid RRF code hits + entity-anchored symbols + 1-hop call-graph signatures.

    Degrades silently to ``[]`` if the project has no synced checkout or code search fails,
    so ``/memory/context`` never breaks when code indexing is unused or unavailable.
    """
    try:
        resolved_tree = (tree_id or "").strip()
        if not resolved_tree:
            listing = await asyncio.to_thread(code_index.list_trees, project_id)
            repos = listing.get("repos") or []
            trees = (repos[0].get("trees") or []) if repos else []
            if not trees:
                return []
            resolved_tree = trees[0]["tree_id"]

        search_res = await code_index.search_code(
            graphiti=graphiti,
            repo_key=project_id,
            tree_id=resolved_tree,
            query=query,
            limit=code_limit,
            include_chunk_id=True,
        )
        search_hits = list(search_res.get("hits") or [])

        # Cross-link top Graphiti entity names to exact symbol definitions FIRST so they
        # survive max_tokens trimming ahead of generic keyword/vector code hits.
        ordered_hits: list[dict] = []
        seen_ids: set[str] = set()
        idents = code_graph.extract_code_identifiers(entity_names, max_items=4)
        if idents:
            anchored = await code_graph.find_symbols_by_names(
                graphiti.driver, project_id, resolved_tree, idents, limit=min(2, code_limit),
            )
            for a in anchored:
                cid = a.get("chunk_id")
                if cid and cid not in seen_ids:
                    seen_ids.add(cid)
                    ordered_hits.append({
                        "chunk_id": cid,
                        "rel_path": a["rel_path"],
                        "symbol_name": a.get("symbol_name") or "",
                        "symbol_kind": a.get("symbol_kind") or "",
                        "start_line": int(a.get("start_line") or 1),
                        "end_line": int(a.get("end_line") or 1),
                        "content": a.get("content") or "",
                    })

        for h in search_hits:
            if len(ordered_hits) >= code_limit:
                break
            cid = h.get("chunk_id")
            if cid and cid in seen_ids:
                continue
            if cid:
                seen_ids.add(cid)
            ordered_hits.append(h)

        if not ordered_hits:
            return []

        chunk_ids = [h["chunk_id"] for h in ordered_hits if h.get("chunk_id")]
        neighbors = await code_graph.batch_chunk_neighbors(
            graphiti.driver, project_id, resolved_tree, chunk_ids, max_per_side=3,
        )
        items: list[dict] = []
        for h in ordered_hits:
            nb = neighbors.get(h.get("chunk_id") or "", {})
            item: dict = {
                "rel_path": h["rel_path"],
                "lines": f"{h['start_line']}-{h['end_line']}",
            }
            sym_label = " ".join(p for p in (h.get("symbol_kind"), h.get("symbol_name")) if p)
            if sym_label:
                item["symbol"] = sym_label
            if nb.get("signature"):
                item["signature"] = nb["signature"]
            if nb.get("callers"):
                item["callers"] = nb["callers"]
            if nb.get("callees"):
                item["callees"] = nb["callees"]
            item["content"] = h["content"]
            items.append(item)
        return items
    except Exception:
        logger.warning("Code context enrichment skipped for %s", project_id, exc_info=True)
        return []


_HOLDS = "e.expired_at IS NULL AND (e.invalid_at IS NULL OR e.invalid_at > $now)"

# Those that somebody stored as a fact: each has an episode of its own, see ``store_facts``. Of
# the newest episodes only some lead to a fact that still holds, so more are looked at.
_NEWEST_STORED = f"""
MATCH (ep:Episodic) WHERE ep.group_id IN $group_ids AND ep.name STARTS WITH 'Fact from '
WITH ep ORDER BY ep.created_at DESC LIMIT 5 * $limit
UNWIND ep.entity_edges AS id
MATCH ()-[e:RELATES_TO {{uuid: id}}]->() WHERE {_HOLDS}
RETURN DISTINCT e.uuid AS uuid, e.created_at AS at ORDER BY at DESC, uuid LIMIT $limit
"""

_NEWEST_FACTS = f"""
MATCH ()-[e:RELATES_TO]->() WHERE e.group_id IN $group_ids AND {_HOLDS}
RETURN e.uuid AS uuid ORDER BY e.created_at DESC, uuid LIMIT $limit
"""


async def _newest_facts(graphiti: Graphiti, group_ids: list[str], limit: int) -> list:
    """The facts that were learned last and still hold. Those that somebody stored come first: a
    day of conversation gives dozens of facts, and a decision must not get lost behind them."""
    asked = {"group_ids": group_ids, "limit": limit, "now": datetime.now(timezone.utc)}
    order: dict[str, None] = {}
    for query in (_NEWEST_STORED, _NEWEST_FACTS):
        if len(order) < limit:
            found = await graphiti.driver.execute_query(query, **asked)
            order.update(dict.fromkeys(r["uuid"] for r in found.records))
    wanted = list(order)[:limit]
    edges = {e.uuid: e for e in await graphiti.edges.entity.get_by_uuids(wanted)} if wanted else {}
    return [edges[u] for u in wanted if u in edges]


@router.post("/memory/context")
async def get_context(
    req: RetrieveContextRequest,
    graphiti: Graphiti = Depends(get_graphiti),
    api_user: DBUser = Depends(verify_caller),
):
    """Return a single LLM-ready context block assembled from the top matches.

    This is the endpoint an agent injects directly into its prompt — one string with
    <FACTS>/<ENTITIES>/<EPISODES> sections (plus <CODE_CONTEXT> when a synced code index
    matches and ``include_code=True``), instead of raw search rows.
    """
    _check_scope(req.project_id, req.agent_id)
    try:
        group_ids = await resolve_group_ids(req.project_id, req.agent_id)
        # No communities in the assembled block. A community is a *cluster* of entities, and
        # search_results_to_context_string emits only {community_name, summary} — the member
        # list is dropped. So the reader gets one paragraph covering several entities with no
        # way to tell which attribute belongs to whom, and attributes migrate to whichever
        # entity the caller happened to ask about. Individual FACTS and ENTITIES each name
        # their own subject, so they survive assembly; a cluster summary does not.
        # /memory/search still returns communities, where they stay a labelled array the
        # caller can inspect rather than prose going straight into a prompt.
        results, vector = await _search_graph(
            graphiti, req.query, group_ids,
            COMBINED_HYBRID_SEARCH_RRF.model_copy(update={"community_config": None}),
            req.num_results, _build_search_filter(req.start_date, req.end_date),
        )
        date_scoped = _apply_date_scope(results, req.start_date, req.end_date)
        # Before assembly, not after: this endpoint returns one opaque string that goes
        # straight into an agent's prompt, so a foreign row that reaches this point is
        # unreviewable by the caller and indistinguishable from its own project's memory.
        for field in ("edges", "nodes", "episodes", "communities"):
            setattr(
                results,
                field,
                enforce_scope(getattr(results, field), req.project_id, f"/memory/context {field}"),
            )
        results.edges = await reranker.rerank_memory_edges(req.query, results.edges)
        if req.recent and not date_scoped:
            newest = enforce_scope(
                await _newest_facts(graphiti, group_ids, req.recent),
                req.project_id, "/memory/context newest",
            )
            known = {e.uuid for e in newest}
            results.edges = newest + [e for e in results.edges if e.uuid not in known]
        authors = await _fact_authors(graphiti, results.edges, req.project_id)
        # Code chunks represent a checkout snapshot rather than dated events, so date-scoped
        # historical queries stick strictly to dated <FACTS>/<EPISODES>.
        code_items = (
            await _gather_code_context(
                graphiti=graphiti,
                project_id=req.project_id,
                query=req.query,
                entity_names=[n.name for n in results.nodes],
                tree_id=req.tree_id,
                code_limit=req.code_limit,
            )
            if (req.include_code and not date_scoped)
            else []
        )
        # None means "use the configured default"; 0 means "no cap, give me everything".
        budget = settings.context_max_tokens if req.max_tokens is None else req.max_tokens
        context, budget_report = _assemble_context(results, authors, budget, code_items=code_items)
        assembled = sum(budget_report["kept"].values())
        token_estimate = _estimate_tokens(context)
        await anyio.to_thread.run_sync(_record_retrieval, req.project_id, token_estimate)
        return {
            "status": "success",
            **({"words_only": True} if vector is None and req.query.strip() else {}),
            "context": context,
            "num_results": assembled,  # actual items assembled, not just the requested cap
            "token_estimate": token_estimate,
            # What the cap was and what it cost. A caller can size its own prompt from this
            # before deciding to inject, and can tell "memory knows little about this" from
            # "memory knew more than your budget allowed" — which the block itself cannot show.
            "budget": budget_report,
            # True when a date range was applied. The block itself carries no dates outside
            # <FACTS>, so without this a caller cannot tell a range that matched little from
            # one that was never applied.
            "date_scoped": date_scoped,
            # Who contributed the facts in this block, edge uuid -> usernames. Returned
            # alongside the string so a UI can credit people without re-parsing the prompt.
            "contributors": authors,
            # What was actually searched. The context string carries no group_id — Graphiti
            # strips it during assembly — so without this a caller looking at an unexpected
            # fact has no way to tell "another project leaked in" from "this project really
            # does contain that". enforce_scope guarantees every assembled row came from one
            # of these, so listing them is enough to settle the question.
            "group_ids": group_ids,
        }
    except Exception:
        logger.exception("Context assembly failed")
        raise HTTPException(status_code=500, detail="internal error")



# ── Knowledge base: documents the team uploads so memory knows the project ────────────

async def _kb_publish(
    db: Session,
    project_id: str,
    saga: str,
    username: str,
    kind: str,
    message: str | None = None,
    cutoff: datetime | None = None,
    keep_hashes: dict[str, int] | None = None,
    version: datetime | None = None,
) -> str:
    """Queue one knowledge-base job. Returns the job id. ``version`` is that of the document it
    belongs to (``_new_version``): a chunk of one that was replaced meanwhile is dropped.
    The caller commits it with the rows of the document, so that a crash does not part them.

    The queue is consumed in order, and a document's removal that is tried again does not let
    the chunks replacing it pass (``queue.next_item``), so it only removes the previous version.
    ``cutoff`` says the same for a server that is set back to an older version.
    """
    job_id = str(uuid4())
    payload = {
        "job_id": job_id,
        "kind": kind,
        "project_id": project_id,
        # Documents are always project-level, never agent-scoped: they describe the
        # project, and resolve_group_ids always includes the bare project group, so every
        # agent reading this project sees them. Scoping a document to one agent would hide
        # it from the others silently.
        "agent_id": None,
        "message": message,
        "saga": saga,
        "role": None,
        # Only a kb_delete has this, as the "delete nothing newer than" of older versions.
        "reference_time": cutoff,
        "username": username,
    }
    if version:
        payload["produced_at"] = version.replace(tzinfo=timezone.utc).isoformat()
    if keep_hashes:
        payload["keep_hashes"] = keep_hashes
    await publish(payload, db)
    return job_id


def _new_version(db: Session, project_id: str, doc_id: str) -> datetime:
    """The time that a new version of a document is known by. A job counts for it when it was
    started later, so this is later than every job of the versions before, also of those that were
    started before the clock was set back. ``worker._claim`` sees to the other side."""
    last = (
        db.query(func.max(DBIngestionJob.created_at))
        .filter(
            DBIngestionJob.group_id == project_id,
            DBIngestionJob.saga.in_([saga_for(doc_id), sweep_saga(doc_id)]),
        )
        .scalar()
    )
    return max(utcnow(), last + timedelta(microseconds=1)) if last else utcnow()


def _chunk_sha256(body: str) -> str:
    return hashlib.sha256(body.encode("utf-8")).hexdigest()


def _plan_kb_chunk_diff(
    db: Session,
    project_id: str,
    doc_id: str,
    new_chunks: list[str],
    old_chunk_total: int,
    allow_reuse: bool,
) -> tuple[list[tuple[int, str, str, str | None]], int, int, dict[str, int]]:
    """Compare ``new_chunks`` against previously completed chunks of ``(project_id, doc_id)``.

    Only chunks whose ``job_id`` reached ``status == 'done'`` in ``ingestion_jobs`` are reused,
    guaranteeing their ``:Episodic`` node and extracted facts already exist in Neo4j.
    """
    reusable_pool: dict[str, list[str]] = {}
    prev_rows: list[DBKbDocumentChunk] = []
    if allow_reuse:
        prev_rows = (
            db.query(DBKbDocumentChunk)
            .filter(
                DBKbDocumentChunk.project_id == project_id,
                DBKbDocumentChunk.doc_id == doc_id,
            )
            .order_by(DBKbDocumentChunk.chunk_index.asc())
            .all()
        )
        if prev_rows:
            prev_job_ids = [r.job_id for r in prev_rows if r.job_id]
            done_ids = {
                jid
                for (jid,) in db.query(DBIngestionJob.id)
                .filter(
                    DBIngestionJob.id.in_(prev_job_ids),
                    DBIngestionJob.status == "done",
                )
                .all()
            }
            for r in prev_rows:
                if r.job_id in done_ids:
                    reusable_pool.setdefault(r.chunk_sha256, []).append(r.job_id)

    plan: list[tuple[int, str, str, str | None]] = []
    keep_hashes: dict[str, int] = {}
    reused_count = 0
    for idx, body in enumerate(new_chunks):
        sha = _chunk_sha256(body)
        pool = reusable_pool.get(sha)
        if pool:
            reused_jid = pool.pop(0)
            reused_count += 1
            keep_hashes[sha] = keep_hashes.get(sha, 0) + 1
            plan.append((idx, body, sha, reused_jid))
        else:
            plan.append((idx, body, sha, None))

    baseline = len(prev_rows) if prev_rows else old_chunk_total
    removed_count = max(0, baseline - reused_count)
    return plan, reused_count, removed_count, keep_hashes


def _save_kb_chunk_manifest(
    db: Session,
    project_id: str,
    doc_id: str,
    entries: list[tuple[int, str, str]],
) -> None:
    db.query(DBKbDocumentChunk).filter(
        DBKbDocumentChunk.project_id == project_id,
        DBKbDocumentChunk.doc_id == doc_id,
    ).delete(synchronize_session=False)
    for idx, sha, job_id in entries:
        db.add(
            DBKbDocumentChunk(
                project_id=project_id,
                doc_id=doc_id,
                chunk_index=idx,
                chunk_sha256=sha,
                job_id=job_id,
            )
        )
    db.commit()


# The job ids of a version are known when its jobs are queued, and the next version is compared
# with them: two that are taken in at once would each keep parts that the other one removes.
_turns: WeakValueDictionary[tuple[str, str], asyncio.Lock] = WeakValueDictionary()


def _turn(project_id: str, doc_id: str) -> asyncio.Lock:
    return _turns.setdefault((project_id, doc_id), asyncio.Lock())


async def _my_turn(project_id: str, doc_id: str, _: DBUser = Depends(verify_caller)):
    """A dependency: one change of a document at a time, and only for who may change it."""
    async with _turn(project_id, doc_id):
        yield


def _same_path(a: str | None, b: str | None) -> bool:
    """A Mac writes the accents of a file name apart from their letters, others do not."""
    return unicodedata.normalize("NFC", a or "") == unicodedata.normalize("NFC", b or "")


def _doc_id_for(path: str, stored: dict[str, str | None]) -> str:
    """The id of the document at ``path``. One that is stored already keeps the id it has, also
    one from before letters kept their base: the file replaces it, and is no second document."""
    slug = slugify(path)
    apart = f"{slug}-{hashlib.sha256(unicodedata.normalize('NFC', path).encode()).hexdigest()[:8]}"
    old = [slugify_ascii(unicodedata.normalize(form, path)) for form in ("NFC", "NFD")]
    for known in (slug, apart, *old):
        if known and stored.get(known) and _same_path(stored[known], path):
            return known
    # "café" and "cafe", or "Hà Nội" and "Ha-Noi", are two names that only this id takes for one.
    other = stored.get(slug)
    if other and (
        without_accents(other) == without_accents(path)
        or slugify_ascii(unicodedata.normalize("NFC", other)) != old[0]
    ):
        return apart
    return slug


def _chunk_or_refuse(text: str, title: str) -> list[str]:
    """Split a document, or refuse it with the reason. Shared by upload and edit.

    Both limits are about the worker, not the disk. Every chunk is one LLM extraction pass, and
    a project's jobs run one at a time, so an oversized document holds up every later memory
    of its project (and one of the few ingest slots) for hours. It is refused whole rather
    than half-accepted — half of a handbook in memory, with no sign which half, is worse than
    none of it.
    """
    chunks = chunk(text, title)
    if not chunks:
        raise HTTPException(status_code=400, detail="No text found in this document")
    if len(chunks) > settings.kb_max_chunks:
        raise HTTPException(
            status_code=413,
            detail=(
                f"This document splits into {len(chunks)} chunks, over the limit of "
                f"{settings.kb_max_chunks}. Each chunk costs one LLM extraction pass, and "
                "a project's jobs run one at a time, so a document this size would block "
                "this project's memory for hours. Split it into smaller documents."
            ),
        )
    return chunks


async def _republish(
    db: Session,
    project_id: str,
    saga: str,
    username: str,
    chunks: list[str],
    cutoff,
    keep_hashes: dict[str, int] | None = None,
):
    """Remove a document's obsolete episodes, then queue the new chunks. Returns the job ids."""
    await _kb_publish(
        db, project_id, saga, username, kind=KB_DELETE, cutoff=cutoff, keep_hashes=keep_hashes,
        version=cutoff,
    )
    return [
        await _kb_publish(db, project_id, saga, username, kind=INGEST, message=body, version=cutoff)
        for body in chunks
    ]


class _UploadRoute(BodyLimitRoute):
    """The whole file is on the disk before the handler runs, so what is too large has to be
    refused on its way in."""

    def limit(self) -> tuple[int, str]:
        most = settings.kb_max_upload_bytes
        return most + FORM_BYTES, f"File is larger than the {most} byte limit"


async def upload_document(
    project_id: str = Form(...),
    file: UploadFile = File(...),
    doc_id: str | None = Form(None),
    title: str | None = Form(None),
    # Re-extract even when the bytes are unchanged. The escape hatch for the one case the
    # hash cannot see: the chunker or the extraction prompt changed, so the same file should
    # now produce different facts.
    force: bool = Form(False),
    api_user: DBUser = Depends(verify_caller),
    db: Session = Depends(get_db),
):
    """Upload a document (.md, .txt, .pdf, .docx, .pptx, .xlsx) into a project's memory.

    Everything that talks to Neo4j or the LLM happens in the worker, including removing a
    previous version.

    Re-uploading the same ``doc_id`` replaces it. That is not tidiness: without the removal the
    graph holds both versions, the old one keeps asserting what the document used to say, and
    nothing anywhere reports a contradiction. The removal is queued *before* the new chunks,
    which wait for it, also when it has to be tried again.

    404 for a project that does not exist, as in ``/memory/add``: the worker would drop every
    chunk.
    """
    _check_scope(project_id, None)
    await asyncio.to_thread(require_project, project_id)

    filename = unicodedata.normalize("NFC", file.filename or "document")
    title = unicodedata.normalize("NFC", (title or "").strip())
    chosen = (doc_id or "").strip()

    def id_now() -> str:
        found = chosen or _doc_id_for(filename, {
            i: name for i, name in db.query(DBKbDocument.doc_id, DBKbDocument.filename)
            .filter(DBKbDocument.project_id == project_id)
        })
        db.commit()  # gives the connection back: a dozen uploads that wait would hold all there are
        if problem := scope_error(found, "doc_id"):
            raise HTTPException(status_code=400, detail=problem)
        return found

    doc_id = id_now()

    data = file.file.read(settings.kb_max_upload_bytes + 1)
    if len(data) > settings.kb_max_upload_bytes:
        raise HTTPException(
            status_code=413,
            detail=f"File is larger than the {settings.kb_max_upload_bytes} byte limit",
        )
    if not data:
        raise HTTPException(status_code=400, detail="File is empty")

    while True:
        async with _turn(project_id, doc_id):
            # While this one waited, "Hà Nội.md" may have taken the id that "Ha-Noi.md" would get.
            if (now := id_now()) == doc_id:
                return await _take_in(
                    db, project_id, doc_id, bool(chosen), filename, data, title, force, api_user.username
                )
        doc_id = now


router.add_api_route(
    "/kb/documents", upload_document, methods=["POST"], route_class_override=_UploadRoute
)


async def _take_in(
    db: Session, project_id: str, doc_id: str, chosen: bool, filename: str, data: bytes,
    title: str, force: bool, username: str,
) -> dict:
    """Store an uploaded file and queue its chunks. ``chosen``: the caller named the document."""
    digest = hashlib.sha256(data).hexdigest()
    existing = (
        db.query(DBKbDocument)
        .filter(DBKbDocument.project_id == project_id, DBKbDocument.doc_id == doc_id)
        .first()
    )

    # Looked up *before* parsing, so an unchanged file costs neither a PDF parse nor a chunk
    # pass. That matters at folder scale: re-uploading fifty documents to change two should
    # cost two, and the parse of the other forty-eight is pure waste.
    if existing is not None:
        # Two different paths can slugify to one doc_id — "agent-memory/README.md" and
        # "agent/memory/README.md" both become "agent-memory-README", because slugify maps
        # "/" to the same character a folder name may already contain. Without this check the
        # second upload is byte-for-byte the request that means *replace the first*: it
        # succeeds, answers 200, and one of the two documents is gone. Refusing is the only
        # honest option — the ids collided, and neither file is wrong.
        # An id the caller chose says which document it is, also when the file has a new name.
        if not chosen and existing.filename and not _same_path(existing.filename, filename):
            raise HTTPException(
                status_code=409,
                detail=(
                    f"Two different paths produce the same document id {doc_id!r}: "
                    f"{existing.filename!r} is already stored and {filename!r} would replace "
                    "it. Rename one of them, or pass an explicit doc_id."
                ),
            )
        # Identical bytes are only a reason to skip if the previous attempt actually worked.
        # It did not, for a whole afternoon of ingests: a chunk that dead-lettered left the
        # document indexed, with its facts missing, and re-uploading the same file — the one
        # thing anybody would try — answered 200 "unchanged" with no job ids and did nothing.
        # The team reads that as "already there". A failed row for this saga is the consumer's
        # own record that it is not, so it overrides the shortcut. Replay deletes the row it
        # requeues, so a job recovered by `python -m app.replay_dlq` leaves nothing here.
        # Scoped to the current version, exactly as list_documents does it: a re-upload keeps
        # the saga, so the previous version's failed rows are still here, and counting them
        # would disable the shortcut for this document forever — every folder upload
        # re-extracting a file that has been fine for weeks.
        unfinished = (
            db.query(DBIngestionJob.id)
            .filter(
                DBIngestionJob.group_id == project_id,
                DBIngestionJob.saga.in_([saga_for(doc_id), sweep_saga(doc_id)]),
                DBIngestionJob.status == "failed",
                DBIngestionJob.created_at >= (existing.updated_at or existing.created_at),
            )
            .count()
        )
        if unfinished:
            logger.info(
                "Re-ingesting %s despite unchanged bytes: %d chunk(s) failed last time",
                doc_id, unfinished,
            )
        # The title stands in front of every chunk, so another one is another text.
        renamed = bool(title) and existing.title != title
        if existing.source_sha256 == digest and not force and not unfinished and not renamed:
            # Identical bytes and nothing outstanding. Re-extracting would delete this
            # document's facts and rebuild exactly the same ones, one LLM pass per chunk.
            return {
                "status": "unchanged",
                "doc_id": doc_id,
                "title": existing.title,
                "chars": existing.chars,
                "chunks": existing.chunks,
                "replaced": False,
                "job_ids": [],
            }

    db.commit()
    db.expunge_all()  # it is read again below, and may be gone by then
    try:
        # In a thread: a long PDF takes many seconds, and nothing else would be answered meanwhile.
        text = await asyncio.to_thread(parse_document, filename, data)
    except ValueError as e:
        # Everything parse_document refuses is the caller's file, not a server fault — an
        # unsupported extension, or a PDF with no text layer. Saying which, in the response,
        # is the whole difference between "OCR it and try again" and a mystery.
        raise HTTPException(status_code=400, detail=str(e))

    title = title or filename
    chunks = await asyncio.to_thread(_chunk_or_refuse, text, title)
    # Its memory may have been cleared, or the project deleted, meanwhile.
    await asyncio.to_thread(require_project, project_id)
    existing = (
        db.query(DBKbDocument)
        .filter(DBKbDocument.project_id == project_id, DBKbDocument.doc_id == doc_id)
        .first()
    )

    saga = saga_for(doc_id)
    # One instant for the whole upload: it is the version that the document and its chunks carry,
    # and a chunk of another one is dropped. See _is_stale in app/worker.py.
    base = _new_version(db, project_id, doc_id)
    old_chunk_total = existing.chunks if existing else 0
    plan, reused_count, removed_count, keep_hashes = _plan_kb_chunk_diff(
        db=db,
        project_id=project_id,
        doc_id=doc_id,
        new_chunks=chunks,
        old_chunk_total=old_chunk_total,
        allow_reuse=bool(existing) and not force,
    )
    if existing:
        existing.title = title
        existing.filename = filename
        existing.text = text
        existing.chars = len(text)
        existing.chunks = len(chunks)
        existing.reused_chunks = reused_count
        existing.uploaded_by = username
        existing.source_sha256 = None  # until its jobs are queued, see below
        # Naive UTC, matching the column default. The two were mixed, and comparing an
        # aware value against a naive one raises rather than answering.
        existing.updated_at = base
    else:
        db.add(
            DBKbDocument(
                project_id=project_id,
                doc_id=doc_id,
                title=title,
                filename=filename,
                text=text,
                chars=len(text),
                chunks=len(chunks),
                reused_chunks=0,
                uploaded_by=username,
                source_sha256=None,
                created_at=base,
                updated_at=base,
            )
        )

    # Committed *before* the chunks are queued. A failure midway then leaves an index row with
    # chunks outstanding — visible, and fixed by re-uploading — rather than queued content the
    # listing cannot show and DELETE cannot remove.
    db.commit()

    chunks_to_queue = [body for _, body, _, rjid in plan if rjid is None]
    # The removal of a deleted document that failed left its facts there.
    leftover = not existing and (
        db.query(DBIngestionJob.id)
        .filter(
            DBIngestionJob.group_id == project_id,
            DBIngestionJob.saga == sweep_saga(doc_id),
            DBIngestionJob.status == "failed",
        )
        .first()
    )
    db.commit()
    if existing or leftover:
        job_ids = await _republish(
            db,
            project_id,
            saga,
            username,
            chunks_to_queue,
            base,
            keep_hashes=keep_hashes or None,
        )
    else:
        # Nothing to remove on a first upload, so no cutoff and no sweep.
        job_ids = [
            await _kb_publish(
                db, project_id, saga, username, kind=INGEST, message=body, version=base
            )
            for body in chunks_to_queue
        ]

    new_jid_iter = iter(job_ids)
    manifest_entries = [
        (idx, sha, rjid if rjid is not None else next(new_jid_iter))
        for idx, _, sha, rjid in plan
    ]
    # With the jobs and not before: a file that is known by its bytes is not taken in again, so
    # one whose jobs were never queued would stay out.
    db.query(DBKbDocument).filter(
        DBKbDocument.project_id == project_id, DBKbDocument.doc_id == doc_id
    ).update({"source_sha256": digest}, synchronize_session=False)
    _save_kb_chunk_manifest(db, project_id, doc_id, manifest_entries)

    return {
        "status": "success",
        "doc_id": doc_id,
        "title": title,
        "chars": len(text),
        "chunks": len(chunks),
        "reused_chunks": reused_count,
        "ingested_chunks": len(job_ids),
        "removed_chunks": removed_count if existing else 0,
        "replaced": bool(existing),
        "job_ids": job_ids,
    }


@router.get("/kb/documents")
def list_documents(
    project_id: str,
    api_user: DBUser = Depends(verify_caller),
    db: Session = Depends(get_db),
):
    """List a project's documents, newest first, with how much of each is still ingesting.

    ``failed`` is exact — it counts terminal rows the worker wrote. ``pending`` is
    ``chunks - done - failed``, an inference rather than an observation: it counts both "still
    queued" and "vanished without a trace". A document whose chunks all failed still appears — silently showing nothing
    would be indistinguishable from never having uploaded it. ``waiting`` is the state of a job
    that cannot go on by itself, "waiting for quota" or "waiting for the model", and null otherwise.
    """
    docs = (
        db.query(DBKbDocument)
        .options(defer(DBKbDocument.text))  # not shown here, and the dashboard asks every few seconds
        .filter(DBKbDocument.project_id == project_id)
        .order_by(DBKbDocument.updated_at.desc())
        .all()
    )
    # One query for the whole project, not one per document. `pending` is a subtraction (chunks
    # sent minus chunks finished), not an observation. `failed` is exact.
    #
    # Filtered by group_id as well as saga. A saga is only "doc__<doc_id>", and a doc id is
    # unique inside a project rather than globally, so two projects that both uploaded a
    # "handbook" share the string — counting by saga alone reports another project's progress,
    # and its failures, as this one's.
    rows = (
        db.query(DBIngestionJob.saga, DBIngestionJob.status, DBIngestionJob.created_at)
        # By the whole name, which the index on saga finds. To look for what starts like one read
        # every job that any project ever had.
        .join(DBKbDocument, DBIngestionJob.saga.in_(
            [DOC_SAGA_PREFIX + DBKbDocument.doc_id, SWEEP_PREFIX + DBKbDocument.doc_id]
        ))
        .filter(DBKbDocument.project_id == project_id, DBIngestionJob.group_id == project_id)
        .all()
    )
    by_saga: dict[str, list] = {}
    for row in rows:
        by_saga.setdefault(row.saga, []).append(row)

    out = []
    for doc in docs:
        # Only jobs from the current version count. A re-upload keeps the same saga, so the
        # previous version's terminal rows are still here — and with a smaller new version they
        # can outnumber `chunks`, making `pending` clamp to 0 while the new chunk is still in
        # flight. That reads as "finished" at the exact moment it is least true.
        since = doc.updated_at or doc.created_at
        states = [r for r in by_saga.get(saga_for(doc.doc_id), []) if r.created_at >= since]
        done = sum(1 for r in states if r.status == "done")
        failed = sum(1 for r in states if r.status == "failed")
        sweeps = [r for r in by_saga.get(sweep_saga(doc.doc_id), []) if r.created_at >= since]
        reused = max(0, int(getattr(doc, "reused_chunks", 0) or 0))
        target_chunks = max(0, doc.chunks - reused)
        out.append(
            {
                "doc_id": doc.doc_id,
                "title": doc.title,
                "filename": doc.filename,
                "chars": doc.chars,
                "chunks": doc.chunks,
                "reused_chunks": reused,
                "uploaded_by": doc.uploaded_by,
                "created_at": doc.created_at.isoformat() if doc.created_at else None,
                "updated_at": doc.updated_at.isoformat() if doc.updated_at else None,
                "pending": max(0, target_chunks - done - failed),
                "waiting": next((r.status for r in states + sweeps if r.status.startswith("waiting")), None),
                # The removal of the version before counts too: its facts are still told.
                "failed": failed + sum(1 for r in sweeps if r.status == "failed"),
            }
        )
    return {"documents": out}


@router.post("/kb/documents/diff")
def diff_documents(
    req: KbDiffRequest,
    api_user: DBUser = Depends(verify_caller),
    db: Session = Depends(get_db),
):
    """Say, for each file the caller holds, whether uploading it would change anything.

    ``def`` rather than ``async def``: this touches the database and nothing else, so declared
    sync FastAPI runs it in the threadpool instead of blocking the event loop.

    This is the endpoint that makes re-uploading a folder cheap. Without it, dropping the same
    documentation folder twice re-extracts every file — each one a saga sweep plus one LLM
    pass per chunk — to rebuild facts identical to the ones just deleted. With it the client
    uploads only what actually differs, which for a folder people edit a file or two at a time
    is the difference between fifty extractions and two.

    Five answers, because they call for different actions and collapsing them hides the two
    that matter:

    - ``new`` — nothing stored under this id.
    - ``modified`` — stored, and the bytes differ.
    - ``unchanged`` — stored, byte-identical. Skip it; uploading achieves nothing.
    - ``edited`` — stored with no hash, so its text was either hand-edited through
      ``PUT /kb/documents/{doc_id}`` or uploaded before hashing existed. Re-uploading
      **discards** that text, so a client must ask first rather than assume.
    - ``collision`` — stored under this id but from a *different* path. Two paths slugified to
      one id; uploading would silently destroy the other document. See upload_document.

    Reports only what the caller already named. It is not a listing: ``GET /kb/documents``
    answers "what is in here", and a caller must not learn a document exists by guessing paths.
    """

    rows = {
        r.doc_id: r
        for r in db.query(DBKbDocument)
        .options(defer(DBKbDocument.text))
        .filter(DBKbDocument.project_id == req.project_id)
        .all()
    }

    stored = {doc_id: row.filename for doc_id, row in rows.items()}
    out = []
    for entry in req.files:
        doc_id = _doc_id_for(entry.path, stored)
        row = rows.get(doc_id)
        if row is None:
            status = "new"
        elif row.filename and not _same_path(row.filename, entry.path):
            status = "collision"
        elif row.source_sha256 is None:
            status = "edited"
        elif entry.sha256 is not None and row.source_sha256 == entry.sha256:
            status = "unchanged"
        else:
            # Includes entry.sha256 being None: an unknown hash is not a match. Guessing
            # "unchanged" here would drop a real update and report nothing wrong.
            status = "modified"
        out.append(
            {
                "path": entry.path,
                "doc_id": doc_id,
                "status": status,
                "title": row.title if row else None,
                "stored_path": row.filename if row else None,
                "updated_at": row.updated_at.isoformat() if row and row.updated_at else None,
                "uploaded_by": row.uploaded_by if row else None,
            }
        )
    return {"files": out}


@router.get("/kb/documents/{doc_id}")
async def get_document(
    doc_id: str,
    project_id: str,
    graphiti: Graphiti = Depends(get_graphiti),
    api_user: DBUser = Depends(verify_caller),
):
    """One document: what went in, and what the graph made of it.

    The second half is the reason this exists. The listing can say "27 chunks, finished", and
    that answers nothing a person actually wants to know after paying for 27 extraction passes:
    whether the model understood the document, or misread it and is now about to answer
    questions wrongly with the document's authority behind it. Facts are the only place that is
    visible before an agent surfaces them in someone's editor.

    Facts, not entities, and that is the same distinction ``/memory/context`` already makes: a
    fact comes from specific episodes so it can be traced to this document, while an entity
    summary is synthesised across everything that ever mentioned it, so attributing one to a
    single document would be a guess presented as provenance.

    ``text`` is the *extracted* text, not the uploaded file — the file is deliberately not kept
    (see app/services/kb.py). Re-reading a scanned table here shows what the parser saw, which
    is usually the explanation when extraction produced something strange.
    """
    _check_scope(project_id, None)

    def _load() -> DBKbDocument | None:
        # Blocking, so off the event loop: this handler is async because it awaits Neo4j below.
        db = SessionLocal()
        try:
            return (
                db.query(DBKbDocument)
                .filter(DBKbDocument.project_id == project_id, DBKbDocument.doc_id == doc_id)
                .first()
            )
        finally:
            db.close()

    doc = await anyio.to_thread.run_sync(_load)
    if doc is None:
        raise HTTPException(status_code=404, detail=f"No document '{doc_id}' in this project")

    saga, group_id = saga_for(doc_id), memory_group_id(project_id, None)
    facts: list[dict] = []
    summary = None
    try:
        found = await graphiti.driver.execute_query(
            "MATCH (s:Saga {name: $saga, group_id: $g})-[:HAS_EPISODE]->(e:Episodic) "
            "RETURN s.summary AS summary, collect(e.uuid) AS uuids",
            saga=saga,
            g=group_id,
        )
        record = found.records[0] if found.records else None
        summary = record["summary"] if record else None
        uuids = set(record["uuids"] or []) if record else set()

        if uuids:
            # Every edge in this project, then kept if it came from one of this document's
            # episodes. Reading the whole project's edges is the same thing /memories already
            # does; filtering in Cypher on an array-contains would push the scope decision into
            # a hand-written query, and enforce_scope exists precisely because hand-written
            # queries are where scoping gets lost.
            edges = enforce_scope(
                await graphiti.edges.entity.get_by_group_ids([group_id]),
                project_id,
                "/kb/documents/{doc_id} facts",
            )
            facts = [
                {
                    "uuid": e.uuid,
                    "fact": e.fact,
                    "name": e.name,
                    "valid_at": e.valid_at.isoformat() if e.valid_at else None,
                    "invalid_at": e.invalid_at.isoformat() if e.invalid_at else None,
                }
                for e in edges
                if uuids.intersection(getattr(e, "episodes", None) or [])
            ]
    except Exception:
        # The stored text is the half that always works, and it is worth more than a 500. A
        # graph that is down or an upload still in flight both land here, and both should show
        # the document rather than an error page.
        logger.exception("Could not read graph output for document %s", doc_id)

    return {
        "status": "success",
        "document": {
            "doc_id": doc.doc_id,
            "title": doc.title,
            "filename": doc.filename,
            "chars": doc.chars,
            "chunks": doc.chunks,
            "uploaded_by": doc.uploaded_by,
            "updated_at": doc.updated_at.isoformat() if doc.updated_at else None,
            # The extracted text, never the uploaded bytes.
            "text": doc.text,
        },
        # Written by POST /projects/{id}/sagas/run, which summarises every saga — and a document
        # is a saga, so that endpoint already generates a page per document. Null until it runs.
        "summary": summary,
        "facts": facts,
    }


@router.put("/kb/documents/{doc_id}")
async def edit_document(
    doc_id: str,
    req: KbEditRequest,
    api_user: DBUser = Depends(verify_caller),
    db: Session = Depends(get_db),
):
    """Replace a document's text by hand and rebuild its memory from the new text.

    This exists because the alternative was re-uploading the whole file to fix one sentence,
    and the sentence is usually not in the file — it is in what the *parser* made of the file.
    A PDF whose two-column layout interleaved, a docx table that lost its header row, a slide
    whose text box arrived out of order: the source is fine and re-uploading it reproduces the
    same mistake. Until now nothing could correct that, so a wrong fact stayed wrong and an
    agent kept answering with the document's authority behind it.

    No object storage is involved, and none is needed. ``kb_documents.text`` already holds
    exactly what ``chunk()`` consumes, so editing that text and re-chunking is the whole
    operation. Keeping the original upload in S3 would buy "give me back the file I sent" —
    and after an edit that file no longer describes what is in memory, so it would be a
    misleading artefact rather than a useful one.

    ``source_sha256`` is cleared, and that is load-bearing rather than bookkeeping: it is what
    makes ``POST /kb/documents/diff`` answer ``edited`` for this path afterwards, so a later
    folder upload can warn that re-uploading the original file would discard this edit instead
    of silently doing it.
    """
    async with _turn(req.project_id, doc_id):
        return await _edit(doc_id, req, api_user, db)


async def _edit(doc_id: str, req: KbEditRequest, api_user: DBUser, db: Session) -> dict:
    _check_scope(req.project_id, None)

    row = (
        db.query(DBKbDocument)
        .filter(DBKbDocument.project_id == req.project_id, DBKbDocument.doc_id == doc_id)
        .first()
    )
    if row is None:
        raise HTTPException(status_code=404, detail=f"No document {doc_id!r} in this project")

    text = req.text.strip()
    if not text:
        # Saving an empty document would sweep every fact and queue nothing to replace them,
        # which is DELETE wearing a different name — and not what anyone means by "save".
        raise HTTPException(
            status_code=400,
            detail="The document is empty. To remove it and its facts, delete it instead.",
        )

    title = (req.title or "").strip() or row.title
    db.commit()
    chunks = await asyncio.to_thread(_chunk_or_refuse, text, title)

    base = _new_version(db, req.project_id, doc_id)
    plan, reused_count, removed_count, keep_hashes = _plan_kb_chunk_diff(
        db=db,
        project_id=req.project_id,
        doc_id=doc_id,
        new_chunks=chunks,
        old_chunk_total=row.chunks,
        allow_reuse=True,
    )
    row.title = title
    row.text = text
    row.chars = len(text)
    row.chunks = len(chunks)
    row.reused_chunks = reused_count
    row.uploaded_by = api_user.username
    row.source_sha256 = None
    row.updated_at = base
    # Committed before publishing, for the reason spelled out in upload_document: of the two
    # orphans a failure here can leave, a row whose chunks are outstanding is the one a person
    # can see in the listing and repair by saving again.
    db.commit()

    chunks_to_queue = [body for _, body, _, rjid in plan if rjid is None]
    job_ids = await _republish(
        db,
        req.project_id,
        saga_for(doc_id),
        api_user.username,
        chunks_to_queue,
        base,
        keep_hashes=keep_hashes or None,
    )
    new_jid_iter = iter(job_ids)
    manifest_entries = [
        (idx, sha, rjid if rjid is not None else next(new_jid_iter))
        for idx, _, sha, rjid in plan
    ]
    _save_kb_chunk_manifest(db, req.project_id, doc_id, manifest_entries)

    return {
        "status": "success",
        "doc_id": doc_id,
        "title": title,
        "chars": len(text),
        "chunks": len(chunks),
        "reused_chunks": reused_count,
        "ingested_chunks": len(job_ids),
        "removed_chunks": removed_count,
        "job_ids": job_ids,
    }


@router.post("/kb/documents/{doc_id}/reingest")
async def reingest_document(
    doc_id: str,
    project_id: str,
    _: None = Depends(_my_turn),
    api_user: DBUser = Depends(verify_caller),
    db: Session = Depends(get_db),
):
    """Rebuild a document's memory from the text already stored — no need for the original
    file. ``kb_documents.text`` holds exactly what ``chunk()`` consumes.

    Identical to an edit that changes nothing, with one deliberate difference: ``source_sha256``
    is **kept**. Clearing it is how an edit tells ``POST /kb/documents/diff`` to answer
    ``edited`` and warn that re-uploading the file would discard someone's correction. Nothing
    was corrected here, the bytes on disk still describe this document exactly, and a retry
    that started warning people off their own source file would be lying to them.

    ``updated_at`` is bumped, and that is load-bearing rather than cosmetic: it is the instant
    both ``list_documents`` and the unchanged-upload check measure "this version" from, so the
    failed rows this retry exists to clear stop being counted the moment it is queued.
    """
    _check_scope(project_id, None)

    row = (
        db.query(DBKbDocument)
        .filter(DBKbDocument.project_id == project_id, DBKbDocument.doc_id == doc_id)
        .first()
    )
    if row is None:
        raise HTTPException(status_code=404, detail=f"No document {doc_id!r} in this project")
    if not (row.text or "").strip():
        # Only reachable for a row written before the text column was populated. Re-chunking
        # nothing would sweep the document's facts and queue nothing to replace them.
        raise HTTPException(
            status_code=409,
            detail="This document has no stored text to rebuild from. Upload the file again.",
        )

    text, title = (unicodedata.normalize("NFC", t) for t in (row.text, row.title))
    db.commit()
    chunks = await asyncio.to_thread(_chunk_or_refuse, text, title)
    base = _new_version(db, project_id, doc_id)
    row.chunks = len(chunks)
    row.reused_chunks = 0
    row.updated_at = base
    db.commit()

    job_ids = await _republish(db, project_id, saga_for(doc_id), api_user.username, chunks, base)
    _save_kb_chunk_manifest(
        db,
        project_id,
        doc_id,
        [(idx, _chunk_sha256(body), jid) for idx, (body, jid) in enumerate(zip(chunks, job_ids))],
    )
    logger.info("Reingesting %s: %d chunk(s) queued by %s", doc_id, len(chunks), api_user.username)
    return {
        "status": "success",
        "doc_id": doc_id,
        "title": row.title,
        "chunks": len(chunks),
        "job_ids": job_ids,
    }


@router.delete("/kb/documents/{doc_id}")
async def delete_document(
    doc_id: str,
    project_id: str,
    _: None = Depends(_my_turn),
    api_user: DBUser = Depends(verify_caller),
    db: Session = Depends(get_db),
):
    """Remove a document and everything extracted from it.

    The index row goes now, the graph in the worker — so the document stops being listed
    immediately, and the episodes, plus any entity or edge that came only from them, are
    removed by ``remove_episode`` where the Neo4j round trips do not sit on a request.
    """
    doc = (
        db.query(DBKbDocument)
        .filter(DBKbDocument.project_id == project_id, DBKbDocument.doc_id == doc_id)
        .first()
    )
    if doc is None:
        raise HTTPException(status_code=404, detail=f"No document '{doc_id}' in this project")
    job_id = await _kb_publish(
        db, project_id, saga_for(doc_id), api_user.username, kind=KB_DELETE,
        cutoff=datetime.now(timezone.utc),
    )
    # The parts that still wait go too. The worker would only drop them, and until it gets there,
    # which without quota takes days, they keep the text and answer "pending".
    db.query(DBQueueItem).filter(
        DBQueueItem.project_id == project_id,
        DBQueueItem.kind == INGEST,
        DBQueueItem.saga == saga_for(doc_id),
    ).delete(synchronize_session=False)
    db.query(DBIngestionJob).filter(
        DBIngestionJob.group_id == project_id,
        DBIngestionJob.saga == saga_for(doc_id),
        DBIngestionJob.status.notin_(("done", "failed")),
    ).delete(synchronize_session=False)
    db.query(DBKbDocumentChunk).filter(
        DBKbDocumentChunk.project_id == project_id,
        DBKbDocumentChunk.doc_id == doc_id,
    ).delete(synchronize_session=False)
    db.delete(doc)
    db.commit()
    return {"status": "success", "doc_id": doc_id, "job_id": job_id}
