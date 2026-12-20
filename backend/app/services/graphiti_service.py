"""Graphiti engine lifecycle — initialisation and teardown."""

import contextvars
import logging
import os
import threading
import time

import httpx

from graphiti_core import Graphiti
from graphiti_core.cross_encoder import OpenAIRerankerClient
from graphiti_core.embedder import OpenAIEmbedder, OpenAIEmbedderConfig
from graphiti_core.llm_client import LLMConfig
from graphiti_core.llm_client.openai_generic_client import OpenAIGenericClient
from openai import AsyncOpenAI

from app.config import settings

logger = logging.getLogger(__name__)

# Result of the startup endpoint check, surfaced on the admin-only /admin/metrics. Module
# level because it is written once during lifespan and only ever read afterwards — and
# because an operator whose LLM lives on a private in-cluster address usually cannot query
# it by hand, so an HTTP read is the only way to see it without pod log access.
LAST_PREFLIGHT: list[dict] = []


# Backstop only. Label propagation converges in a handful of rounds on any real graph; a run
# that reaches this is oscillating, and stopping with an imperfect clustering beats not
# stopping at all.
_LABEL_PROPAGATION_MAX_ROUNDS = 100


def patch_label_propagation() -> None:
    """Replace graphiti's community clustering, which does not always terminate.

    graphiti 0.29.2's ``label_propagation`` builds a whole new community map from the old one
    each round and swaps it in at the end (a synchronous, Jacobi-style update). That form of
    label propagation is known to oscillate: two entities related only to each other simply
    swap labels every round, ``no_change`` is never true, and the ``while True`` never exits.
    Two nodes and one relationship are enough to reproduce it.

    The consequences went far beyond communities, because this is plain synchronous Python
    called straight from an async function. It holds the GIL, so the event loop stops: the
    worker's heartbeat cannot run and its claim goes stale, ``asyncio.wait_for`` cannot fire
    and the job deadline never applies, and nothing is logged because no coroutine gets to
    run. The row is requeued, the next worker hits the same graph, and the ingest queue stops
    for good. Every symptom traced back here.

    The fix is the standard asynchronous formulation — each node sees the labels its
    predecessors just took, rather than a frozen snapshot — which is what makes the algorithm
    settle. Tie-breaking rules are kept exactly as upstream has them, so clustering output is
    unchanged wherever upstream terminated. The round cap is a backstop, not the fix.

    Patched at the module level because ``get_community_clusters`` resolves the name as a
    module global at call time. Remove once graphiti fixes this upstream.
    """
    from collections import defaultdict

    from graphiti_core.utils.maintenance import community_operations

    def label_propagation(projection: dict) -> list[list[str]]:
        community_map = {uuid: i for i, uuid in enumerate(projection.keys())}

        for round_no in range(_LABEL_PROPAGATION_MAX_ROUNDS):
            no_change = True
            for uuid, neighbors in projection.items():
                curr_community = community_map[uuid]

                community_candidates: dict[int, int] = defaultdict(int)
                for neighbor in neighbors:
                    community_candidates[community_map[neighbor.node_uuid]] += neighbor.edge_count
                community_lst = [
                    (count, community) for community, count in community_candidates.items()
                ]
                community_lst.sort(reverse=True)
                candidate_rank, community_candidate = community_lst[0] if community_lst else (0, -1)
                if community_candidate != -1 and candidate_rank > 1:
                    new_community = community_candidate
                else:
                    new_community = max(community_candidate, curr_community)

                if new_community != curr_community:
                    no_change = False
                    # In place, unlike upstream. This is the whole fix.
                    community_map[uuid] = new_community

            if no_change:
                break
        else:
            logger.warning(
                "Community clustering hit its round cap (%d) without settling; using the "
                "clustering as it stands. %d entities.",
                _LABEL_PROPAGATION_MAX_ROUNDS, len(projection),
            )

        community_cluster_map = defaultdict(list)
        for uuid, community in community_map.items():
            community_cluster_map[community].append(uuid)
        return list(community_cluster_map.values())

    community_operations.label_propagation = label_propagation


async def verify_structured_output(llm_client, model: str) -> dict:
    """Prove the LLM endpoint accepts json_schema. Reports; never changes the mode.

    It used to downgrade to json_object on rejection, and that was worse than the problem. In
    json_object mode nothing enforces the shape — the schema is pasted into the prompt — and
    Qwen3-Coder answers by echoing the schema back, so EdgeDuplicate fails validation and every
    episode dead-letters anyway, now with a pydantic error instead of an endpoint error. The
    mode is hardcoded to json_schema in ``init_graphiti``; if an endpoint rejects it, that
    endpoint is the wrong endpoint for this service and the log below says so.

    This exists because the failure it catches is invisible until the first write and then reads
    like someone else's bug. graphiti requests ``json_schema`` without ``"strict": true``; an
    endpoint that applies OpenAI's strict rules anyway rejects it with

        Invalid schema for response_format 'ExtractedEntities':
        'additionalProperties' is required to be supplied and to be false

    which names a graphiti model, so it looks like a graphiti fault rather than a mode that this
    deployment must not use. Meanwhile /health reports ok, preflight reports ok, the API accepts
    writes and answers 200, and every episode dead-letters in the worker — a different process,
    whose logs the developers here do not have. Observed in production: two writes accepted, both
    lost, nothing anywhere saying why.

    What matters is the LLM endpoint, not the embedder: a deployment that moves its LLM to an
    OpenAI-style gateway while still serving embeddings from vLLM can still say "we use vLLM"
    and be wrong about the only endpoint this probe is asking about.

    Never raises: a probe that cannot reach the endpoint must not stop the service from booting.
    """
    from pydantic import BaseModel

    class _Probe(BaseModel):
        ok: bool

    configured = getattr(llm_client, "structured_output_mode", None)
    result: dict = {"component": "structured_output", "configured_mode": configured}

    if not settings.structured_output_probe_enabled:
        result.update(ok=None, problem="probe disabled by STRUCTURED_OUTPUT_PROBE_ENABLED=false")
        LAST_PREFLIGHT.append(result)
        return result

    # Mirror what graphiti sends in json_schema mode rather than calling its private builder,
    # so this keeps testing the right thing across graphiti versions.
    response_format = {
        "type": "json_schema",
        "json_schema": {"name": _Probe.__name__, "schema": _Probe.model_json_schema()},
    }
    try:
        await llm_client.client.chat.completions.create(
            model=model,
            messages=[{"role": "user", "content": 'Reply with {"ok": true}'}],
            response_format=response_format,
            max_tokens=16,
        )
    except Exception as e:
        text = str(e)
        rejected = any(
            marker in text
            for marker in ("additionalProperties", "response_format", "json_schema", "Invalid schema")
        )
        if not rejected:
            # Something else is wrong — a bad key, an unreachable host. preflight() reports on
            # those; do not silently change the mode because of an unrelated failure.
            logger.warning(
                "Structured-output probe failed for a reason unrelated to the response format "
                "(%s: %s) — preflight() reports on those. json_schema is unproven, not refuted.",
                type(e).__name__, text[:200],
            )
            result.update(ok=False, problem=f"probe failed: {type(e).__name__}: {text[:200]}")
            LAST_PREFLIGHT.append(result)
            return result

        logger.error(
            "LLM endpoint REJECTS json_schema structured output. Every ingestion will "
            "dead-letter with an error naming a graphiti model rather than this endpoint. "
            "json_schema is not optional here: it is what makes the endpoint enforce the "
            "extraction schema by constrained decoding, and the falling back to json_object "
            "that used to happen here just moved the failure to pydantic. Point LLM_BASE_URL "
            "at a vLLM endpoint. Endpoint said: %s",
            text[:300],
        )
        result.update(
            ok=False,
            problem="endpoint rejects json_schema, which this service requires; "
                    "point LLM_BASE_URL at a vLLM endpoint",
        )
        LAST_PREFLIGHT.append(result)
        return result

    logger.info("Structured-output probe OK: %s accepts json_schema", model)
    result["ok"] = True
    LAST_PREFLIGHT.append(result)
    return result


async def preflight(kind: str, base_url: str | None, api_key: str, model: str) -> dict:
    """Log what an endpoint actually serves, and shout if the configured model isn't there.

    Diagnostic only — this never changes which model is used. It exists because a model-name
    mismatch is otherwise invisible until the first ingestion: the app boots, /health reports
    graphiti_initialized=true, and ~20s later a background job dies with
    "The model `X` does not exist", which reads like a routing fault rather than a config one.

    Deliberately does not raise. When the endpoint is a private in-cluster address the
    operator often cannot query it by hand, so this log is the only way to find out the
    served name (vLLM reports the HF id unless started with --served-model-name).
    """
    def record(**kw) -> dict:
        r = {"component": kind, "base_url": base_url, "configured_model": model, **kw}
        LAST_PREFLIGHT.append(r)
        return r

    if not base_url:
        logger.warning("%s: no base URL configured", kind)
        return record(ok=False, problem="no base URL configured")

    client = AsyncOpenAI(api_key=api_key, base_url=base_url)
    try:
        served = [m.id for m in (await client.models.list()).data]
    except Exception as e:
        logger.error(
            "%s PREFLIGHT FAILED: cannot reach %s/models (%s: %s). Ingestion will fail.",
            kind, base_url, type(e).__name__, e,
        )
        return record(ok=False, problem=f"unreachable: {type(e).__name__}: {e}")
    finally:
        await client.close()

    if model in served:
        logger.info("%s preflight OK: %s serves %r", kind, base_url, model)
        return record(ok=True, served_models=served)

    logger.error(
        "%s MODEL MISMATCH: %s serves %s but %s_MODEL is %r. "
        "Copy an id from that list verbatim.",
        kind, base_url, served or "no models", kind.upper(), model,
    )
    return record(
        ok=False, served_models=served,
        problem=f"{kind.upper()}_MODEL is not served here — copy an id from served_models verbatim",
    )


async def preflight_claude(client, base_url: str | None, model: str, kind: str = "LLM") -> dict:
    """Claude counterpart of ``preflight``: ask the Models API whether the model exists.

    Diagnostic only; never raises and never changes the configured model.
    """
    shown = base_url or "https://api.anthropic.com"
    r: dict = {"component": kind, "base_url": shown, "configured_model": model}
    try:
        info = await client.models.retrieve(model)
    except Exception as e:
        logger.error(
            "%s PREFLIGHT FAILED: Models API lookup of %r at %s failed (%s: %s). Check "
            "ANTHROPIC_API_KEY and LLM_MODEL; ingestion will fail.",
            kind, model, shown, type(e).__name__, str(e)[:200],
        )
        r.update(ok=False, problem=f"{type(e).__name__}: {str(e)[:200]}")
    else:
        logger.info("%s preflight OK: %s knows model %r", kind, shown, getattr(info, "id", model))
        r.update(ok=True, served_models=[getattr(info, "id", model)])
    LAST_PREFLIGHT.append(r)
    return r


async def verify_claude_structured_output(llm_client) -> dict:
    """Prove Claude accepts the structured-output request this service really sends.

    One tiny call through ``ClaudeClient._generate_response`` itself, so the request builder
    (schema transform, output_config, max_tokens) and the parser are the production ones.
    Reports only; never raises.
    """
    from graphiti_core.llm_client.config import ModelSize
    from graphiti_core.prompts.models import Message
    from pydantic import BaseModel

    class _Probe(BaseModel):
        ok: bool

    result: dict = {"component": "structured_output", "configured_mode": "anthropic_json_schema"}
    if not settings.structured_output_probe_enabled:
        result.update(ok=None, problem="probe disabled by STRUCTURED_OUTPUT_PROBE_ENABLED=false")
        LAST_PREFLIGHT.append(result)
        return result
    try:
        out = await llm_client._generate_response(
            [Message(role="user", content='Reply with {"ok": true}')], _Probe, 256, ModelSize.medium
        )
        if out.get("ok") is not True:
            raise ValueError(f"unexpected probe reply: {out!r}")
    except Exception as e:
        text = f"{type(e).__name__}: {str(e)[:300]}"
        logger.error(
            "Claude structured-output probe FAILED (%s). If this is a 400 naming output_config "
            "or the schema, ingestion will fail the same way; otherwise check the key and model.",
            text,
        )
        result.update(ok=False, problem=f"probe failed: {text}")
    else:
        logger.info("Structured-output probe OK: %s accepts output_config json_schema", llm_client.model)
        result["ok"] = True
    LAST_PREFLIGHT.append(result)
    return result


# Token usage is batched rather than written per LLM call.
#
# The previous version opened a session, read row 1, added to it and committed on *every*
# call. Graphiti makes many LLM calls per ingestion, so one ingest churned through that many
# session checkouts — and since the whole app shares one engine, a burst of ingestion
# exhausted the pool and took down every route including /auth/login. It also serialised
# every LLM call in the process behind a row lock on the same single row.
#
# Now callers only touch memory; the database is updated at most once per FLUSH_INTERVAL.
# The trade-off is that up to that much usage is lost if the process is killed outright,
# which is acceptable for a usage counter and is why the shutdown path forces a final flush.
FLUSH_INTERVAL = 5.0

# [input, output] tokens of the job running in the current context, or None outside a job.
# A mutable list rather than an int so that tasks graphiti spawns — which run on copies of the
# context — add to the same counter.
job_token_usage: contextvars.ContextVar[list[int] | None] = contextvars.ContextVar(
    "job_token_usage", default=None
)
_pending = {"input": 0, "output": 0}
_pending_lock = threading.Lock()
_last_flush = 0.0


def flush_token_usage(*, force: bool = False) -> None:
    """Write accumulated token usage to the database. Cheap no-op when nothing is pending."""
    global _last_flush
    with _pending_lock:
        if not force and (time.monotonic() - _last_flush) < FLUSH_INTERVAL:
            return
        pending_in, pending_out = _pending["input"], _pending["output"]
        if not pending_in and not pending_out:
            _last_flush = time.monotonic()
            return
        _pending["input"] = _pending["output"] = 0
        _last_flush = time.monotonic()

    from app.models.database import DBTokenUsage, SessionLocal

    db = SessionLocal()
    try:
        # A single atomic UPDATE ... SET x = x + delta, not read-then-write: two concurrent
        # flushes would otherwise both read the same value and one increment would be lost.
        db.query(DBTokenUsage).filter(DBTokenUsage.id == 1).update(
            {
                DBTokenUsage.input_tokens: DBTokenUsage.input_tokens + pending_in,
                DBTokenUsage.output_tokens: DBTokenUsage.output_tokens + pending_out,
            },
            synchronize_session=False,
        )
        db.commit()
    except Exception:
        # Hand the counts back so a transient database problem defers them rather than
        # discarding them. Usage accounting must never break an LLM call that succeeded.
        with _pending_lock:
            _pending["input"] += pending_in
            _pending["output"] += pending_out
        logger.exception("Failed to persist token usage; %d tokens deferred", pending_in + pending_out)
    finally:
        db.close()



def build_openai_client(base_url: str | None, api_key: str) -> AsyncOpenAI:
    """An AsyncOpenAI client with a bounded timeout, for injecting into graphiti.

    graphiti constructs its own client and never passes a timeout, so it inherits the SDK
    default of a 600-second read timeout and two automatic retries — up to half an hour of
    waiting on one stalled generation, while the request holds a threadpool slot and a
    database connection. Because the whole service runs in a single process, a handful of
    those is enough to make unrelated endpoints such as /auth/login stop answering.
    """
    return AsyncOpenAI(
        api_key=api_key,
        base_url=base_url,
        timeout=httpx.Timeout(
            settings.llm_timeout_seconds, connect=settings.llm_connect_timeout_seconds
        ),
        max_retries=settings.llm_max_retries,
    )


def record_token_usage(llm_client, model: str, prompt_tokens: int, completion_tokens: int) -> None:
    """Count one LLM call: in-memory tracker, batched DB counter, and the running job's total.

    Shared by the OpenAI SDK wrapper below and by the Claude client, so both providers feed the
    same three sinks.
    """
    try:
        llm_client.token_tracker.record(model, prompt_tokens, completion_tokens)
    except Exception:
        logger.exception("In-memory token tracking failed")
    with _pending_lock:
        _pending["input"] += prompt_tokens
        _pending["output"] += completion_tokens
    job_usage = job_token_usage.get()
    if job_usage is not None:
        job_usage[0] += prompt_tokens
        job_usage[1] += completion_tokens
    flush_token_usage()


def instrument_token_usage(llm_client) -> None:
    """Count tokens at the OpenAI SDK boundary rather than through graphiti's hook.

    Graphiti only records usage inside BaseOpenAIClient, and OpenAIGenericClient — which this
    app must use, because vLLM needs chat/completions rather than the Responses API — extends
    LLMClient directly and skips that layer entirely. Switching client classes therefore
    silently zeroed all accounting: token_tracker stayed empty, the per-ingest delta was always
    zero, and the dashboard showed "Project Token Usage: 0" for real traffic.

    Wrapping chat.completions.create instead means every call is counted no matter which
    graphiti client class is in play, and it survives graphiti reorganising its hierarchy.
    Usage feeds both the in-memory tracker (read by /stats for admins) and the batched
    database writer.
    """
    completions = llm_client.client.chat.completions
    original_create = completions.create

    async def create_and_count(*args, **kwargs):
        response = await original_create(*args, **kwargs)
        usage = getattr(response, "usage", None)
        if usage is None:
            # Some OpenAI-compatible servers omit usage entirely; accounting degrades to zero
            # for that call rather than breaking it.
            return response
        prompt_tokens = getattr(usage, "prompt_tokens", 0) or 0
        completion_tokens = getattr(usage, "completion_tokens", 0) or 0
        record_token_usage(
            llm_client, kwargs.get("model") or "unknown", prompt_tokens, completion_tokens
        )
        return response

    completions.create = create_and_count


async def init_graphiti(*, checks: bool = True) -> Graphiti:
    """Build and return a fully initialised Graphiti instance.

    ``checks=False`` skips the endpoint preflight and index creation — for the worker threads,
    which start after the API instance has already done both.
    """
    # Must happen before Graphiti() — it fires the telemetry call from its constructor, and
    # graphiti reads os.environ directly, which pydantic-settings never populates from .env.
    os.environ["GRAPHITI_TELEMETRY_ENABLED"] = str(settings.graphiti_telemetry_enabled).lower()
    patch_label_propagation()
    # Each of the three gets its own endpoint — see Settings._endpoint. With one shared
    # gateway they all resolve to the same URL; with per-model vLLM URIs they don't.
    #
    # small_model deliberately mirrors model: graphiti's OpenAIClient builds a single
    # AsyncOpenAI from config.base_url, so model and small_model cannot sit on different
    # hosts. Serving a separate small model would need its own client.
    use_claude = settings.llm_provider == "anthropic"
    if use_claude:
        # Lazy: the OpenAI path must not depend on the anthropic package.
        from app.services.claude_llm import ClaudeClient, build_anthropic_client

        llm_base_url, llm_api_key = settings.anthropic_endpoint
        llm_config = LLMConfig(
            api_key=llm_api_key,
            base_url=llm_base_url,
            model=settings.llm_model,
            small_model=settings.llm_small_model or settings.llm_model,
            max_tokens=settings.claude_max_output_tokens,
        )
        llm_client = ClaudeClient(
            config=llm_config, client=build_anthropic_client(llm_base_url, llm_api_key)
        )
        llm_client.usage_hook = lambda model, p, c: record_token_usage(llm_client, model, p, c)
    else:
        llm_base_url, llm_api_key = settings.llm_endpoint
        llm_config = LLMConfig(
            api_key=llm_api_key,
            base_url=llm_base_url,
            model=settings.llm_model,
            small_model=settings.llm_model,
            max_tokens=settings.llm_max_output_tokens,
        )
        # OpenAIGenericClient, not OpenAIClient. The latter sends structured requests to
        # POST /v1/responses (the OpenAI Responses API), which vLLM does not serve — every
        # extraction 404s, and the message reads "The model does not exist or you do not have
        # access", pointing at the model name rather than the endpoint. The generic client uses
        # chat/completions with a json_schema response_format, which vLLM enforces via
        # constrained decoding. It also works against OpenAI proper, so there is one path.
        #
        # max_tokens is passed here as well as on the config, and both are needed: the client's
        # __init__ overwrites self.max_tokens with its own parameter (default 16384) after
        # super().__init__ has read the config, so a config-only value is discarded. See
        # settings.llm_max_output_tokens for why 16384 is the wrong number against vLLM.
        llm_client = OpenAIGenericClient(
            config=llm_config,
            # Hardcoded, not configurable: see the note in config.py where the setting used to
            # be. json_object makes this model echo the schema instead of filling it in.
            structured_output_mode="json_schema",
            client=build_openai_client(llm_base_url, llm_api_key),
            max_tokens=settings.llm_max_output_tokens,
        )
        instrument_token_usage(llm_client)

    # Embedder
    embedder_base_url, embedder_api_key = settings.embedder_endpoint
    embedder_config = OpenAIEmbedderConfig(
        api_key=embedder_api_key,
        base_url=embedder_base_url,
        embedding_model=settings.embedder_model,
    )
    embedder = OpenAIEmbedder(
        config=embedder_config, client=build_openai_client(embedder_base_url, embedder_api_key)
    )
    if use_claude and not (embedder_base_url and settings.embedder_model):
        logger.error(
            "LLM_PROVIDER=anthropic needs a SEPARATE OpenAI-compatible embedder (Anthropic has no "
            "embeddings API), but it is not fully configured. Set EMBEDDER_BASE_URL, "
            "EMBEDDER_API_KEY and EMBEDDER_MODEL. Embedding (memory writes, code index, search) "
            "will fail until then."
        )

    # Reranker — reuses llm_config. Nothing here calls it: every search recipe used by this
    # app reranks with rrf (pure maths, no LLM). But it cannot simply be dropped —
    # cross_encoder=None makes graphiti construct a bare OpenAIRerankerClient() that raises
    # "Missing credentials" when no API key is configured, so the app would fail to start.
    #
    # If a recipe is ever switched to cross_encoder reranking, note two graphiti quirks:
    # it needs logprobs support on the served model (a model without it crashes rank()),
    # and its logit_bias uses hardcoded OpenAI token ids that mean nothing to another
    # tokenizer — scores would be silently meaningless on a non-OpenAI model.
    if use_claude:
        # Built from the embedder's OpenAI-compatible endpoint, never the Claude one: the
        # reranker client speaks OpenAI chat completions.
        reranker_config = LLMConfig(
            api_key=embedder_api_key, base_url=embedder_base_url, model=settings.embedder_model
        )
        reranker = OpenAIRerankerClient(
            config=reranker_config, client=build_openai_client(embedder_base_url, embedder_api_key)
        )
    else:
        reranker = OpenAIRerankerClient(
            config=llm_config, client=build_openai_client(llm_base_url, llm_api_key)
        )

    # Graphiti instance
    graphiti = Graphiti(
        uri=settings.neo4j_uri,
        user=settings.neo4j_user,
        password=settings.neo4j_password,
        llm_client=llm_client,
        embedder=embedder,
        cross_encoder=reranker,
    )

    # Seed current database counts into in-memory tracker (using original_record to avoid double writing to DB)
    try:
        from app.models.database import DBTokenUsage, SessionLocal
        db = SessionLocal()
        try:
            db_usage = db.query(DBTokenUsage).filter(DBTokenUsage.id == 1).first()
            if db_usage and (db_usage.input_tokens > 0 or db_usage.output_tokens > 0):
                graphiti.token_tracker.record("persisted", db_usage.input_tokens, db_usage.output_tokens)
        finally:
            db.close()
    except Exception:
        logger.exception("Failed to load persisted token usage; counters start from zero")

    if not checks:
        return graphiti

    # Both of these are silent when wrong: the wrong structured-output mode fails only on the
    # first extraction, with an error naming the schema rather than the setting; and
    # EMBEDDING_DIM is read by graphiti from os.environ at import time, so a line in .env never
    # reaches it — the embedder truncates to whatever this says and a mismatch corrupts
    # similarity without raising.
    from graphiti_core.embedder.client import EMBEDDING_DIM

    if use_claude:
        logger.info(
            "LLM provider: anthropic (native Messages API, output_config json_schema) | "
            "embedding dim: %d (set EMBEDDING_DIM as a real environment variable, not in .env, "
            "if the embedder model's size differs)",
            EMBEDDING_DIM,
        )
        await preflight_claude(llm_client.client, llm_base_url, settings.llm_model, "LLM")
        if llm_config.small_model != settings.llm_model:
            await preflight_claude(
                llm_client.client, llm_base_url, llm_config.small_model, "LLM small"
            )
        await preflight("Embedder", embedder_base_url, embedder_api_key, settings.embedder_model)
        await verify_claude_structured_output(llm_client)
    else:
        logger.info(
            "LLM structured output mode: json_schema | embedding dim: %d (set EMBEDDING_DIM as a "
            "real environment variable, not in .env, if the embedder model's size differs)",
            EMBEDDING_DIM,
        )

        # Report what the configured endpoints actually serve, before anything depends on it.
        await preflight("LLM", llm_base_url, llm_api_key, settings.llm_model)
        await preflight("Embedder", embedder_base_url, embedder_api_key, settings.embedder_model)
        # Then prove the endpoint accepts the structured-output mode it is configured with. Listing
        # the served models is not enough: the model can be present and every extraction still 400
        # on the response_format, which is a failure the API surface never shows.
        await verify_structured_output(llm_client, settings.llm_model)

    await graphiti.build_indices_and_constraints()
    return graphiti
