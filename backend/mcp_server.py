"""MCP Server for Zep Context Lake — uses centralised app.config for settings."""

import re
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from uuid import uuid4

import httpx
from fastmcp import FastMCP
from fastmcp.exceptions import ToolError
from fastmcp.server.dependencies import get_http_headers, get_http_request
from fastmcp.server.middleware import Middleware
from fastmcp.skills.provider import SkillsDirectoryProvider

from app.config import settings
from app.services.kb import _split_oversized

# Read all config from centralised settings
ZEP_API_URL = settings.zep_api_url or f"http://127.0.0.1:{settings.port}"
# No fallback to default_admin_key: silently borrowing the platform admin key would give a
# misconfigured stdio client unrestricted cross-tenant access. Unset means unset.
ZEP_API_KEY = settings.zep_api_key
ZEP_PROJECT_ID = settings.zep_project_id
ZEP_DEFAULT_SAGA = settings.zep_default_saga

# Read is generous because ingestion and search can be slow, but never unbounded: a hung
# backend would otherwise keep a caller waiting forever.
TIMEOUT = httpx.Timeout(60.0, connect=5.0)

# Every tool is `async def` and uses httpx rather than `def` + requests, and that is load
# bearing rather than stylistic. FastMCP runs a sync tool in anyio's worker threadpool,
# whose default size is 40 — the same pool FastAPI uses for sync dependencies such as
# get_db. Because these tools call the backend over ZEP_API_URL, which loops back into this
# very process, 40 concurrent agents filled the pool with threads all blocked on a loopback
# request that itself needed a thread to be served. Nothing crashed and nothing logged; the
# server simply stopped responding. Measured with 45 concurrent sessions: sync tools gave
# 5 of 45 calls succeeding and unrelated user requests timing out, async tools gave 45 of 45
# with none. An async tool awaits on the event loop and holds no thread at all.

# Clients put this in front of the model (Claude Code and Codex both do), and it is the only place
# that says when to reach for which tool. Claude Code cuts it at 2 KB.
INSTRUCTIONS = """\
Long-term memory and code index of this project, shared by every agent and machine that works on it.

- Before a task, call get_context with what you are about to do. It returns the known facts, \
decisions and matching code in one bounded block.
- When you learn something a later session would have to find out again (a decision and its reason, \
a constraint, a gotcha, what the user wants), call remember_fact, one fact per call. It can be \
found at once.
- add_memory is for prose that holds several facts. An LLM takes it apart later, which can take \
minutes, or days when the server's LLM quota is used up.
- When a fact has changed, call remember_fact with replaces=[its uuid]; search_memory shows uuids. \
Delete only what was never true.
- To find code, call list_code_repos once for the repo_key, then search_code or \
inspect_code_symbol. The index holds the last sync, so read a file before you change it.
- Never store passwords, keys or tokens.
- run_sagas and build_communities are maintenance: only when the user asks.
"""

mcp = FastMCP("Agent Memory", instructions=INSTRUCTIONS)
# Workflows over several tools, served by the MCP Skills extension. Claude Code offers them as
# /<server>:<skill>. A client without it still has the tools and the instructions above.
mcp.add_provider(SkillsDirectoryProvider(Path(__file__).parent / "skills"))

# What a tool does to the data. Clients ask the user before a call that is not marked as reading,
# and plan modes allow only calls that are.
READS = {"readOnlyHint": True, "openWorldHint": False}
WRITES = {"readOnlyHint": False, "destructiveHint": False, "openWorldHint": False}
DELETES = {"readOnlyHint": False, "destructiveHint": True, "openWorldHint": False}


def _in_http_context() -> bool:
    """True when running as the mounted SSE bridge (a live HTTP request is in scope),
    False for the local stdio subprocess (Claude Desktop/Cursor spawning this script)."""
    try:
        get_http_request()
        return True
    except RuntimeError:
        return False


def get_headers() -> dict:
    """Bearer header to call the backend with.

    Over SSE, forward the connecting client's own Authorization header untouched — the
    backend's verify_api_key/check_project_access enforce that key's real access, so this
    layer never needs (or gets) elevated privileges of its own. Over stdio, use the
    env-configured key for local single-user use.

    Both paths fail loudly rather than falling back: an empty header would surface as a
    confusing 401 from the backend, and a missing stdio key must never silently become
    the platform admin key.
    """
    if _in_http_context():
        auth = get_http_headers(include_all=True).get("authorization", "")
        if not auth.strip():
            raise ToolError(
                "Missing Authorization header. Connect with 'Authorization: Bearer <your Zep API key>'."
            )
        return {"Authorization": auth, "Content-Type": "application/json"}
    if not ZEP_API_KEY:
        raise ToolError(
            "ZEP_API_KEY is not configured. Set it in the environment for stdio use "
            "(it is intentionally not defaulted to DEFAULT_ADMIN_KEY)."
        )
    return {
        "Authorization": f"Bearer {ZEP_API_KEY}",
        "Content-Type": "application/json",
    }


def _time_of(answer: httpx.Response) -> datetime:
    """When the server gave this answer, by its own clock. Over stdio this runs on the machine of
    the agent, whose clock may be wrong, and what is true "now" is up to the server."""
    try:
        return parsedate_to_datetime(answer.headers["date"]).astimezone(timezone.utc)
    except (KeyError, ValueError):
        return datetime.now(timezone.utc)


async def _server_now(client: httpx.AsyncClient) -> datetime:
    if not _in_http_context():
        try:
            return _time_of(await client.get(f"{ZEP_API_URL}/healthz"))
        except Exception:
            pass  # the call this is for says what is wrong
    return datetime.now(timezone.utc)


def _resolve_project_id() -> str:
    """Project to operate on: the connecting client's X-Zep-Project-Id header over SSE,
    else the env-configured project for local stdio use.

    Over SSE the header is required — falling back to the env-configured project would
    quietly aim a client at someone else's tenant and surface as an opaque 403.
    """
    if _in_http_context():
        project_id = get_http_headers(include_all=True).get("x-zep-project-id", "").strip()
        if not project_id:
            raise ToolError(
                "Missing X-Zep-Project-Id header. Send the project this connection should "
                "operate on; one connection maps to one project."
            )
        # It goes into addresses: "p1/../../projects/p2" worked on another project.
        if not re.fullmatch(r"[A-Za-z0-9_-]+", project_id):
            raise ToolError(f"X-Zep-Project-Id is not the id of a project: {project_id!r}")
        return project_id
    if not ZEP_PROJECT_ID:
        raise ToolError("ZEP_PROJECT_ID is not configured.")
    return ZEP_PROJECT_ID



def _reject_project_id(project_id: str | None) -> None:
    """Turn a passed project_id into a clear error instead of an opaque schema rejection.

    The tool descriptions talk about "the project", and X-Zep-Project-Id sits in the client's
    own MCP config, so an agent reasonably infers project_id is an argument. It is not — the
    project comes from the connection header. Without this parameter FastMCP answered any
    such call with INVALID_PARAMS, surfacing in clients as a bare "Invalid request
    parameters" that suggests a broken server rather than one extra argument.

    Rejecting rather than ignoring is deliberate: silently dropping it would let an agent
    believe it wrote to the project it named while the write landed in the header's project.
    """
    if project_id is not None:
        raise ToolError(
            "Do not pass project_id — the project is fixed by the X-Zep-Project-Id header on "
            "this connection, and one connection serves exactly one project. Retry without it. "
            f"This connection is bound to project {_resolve_project_id()!r}."
        )


class _NoProjectArgument(Middleware):
    """The same answer from every tool, also from those that do not list the argument: a new one
    in their schema would have clients that pin the tools ask their user again."""

    async def on_call_tool(self, context, call_next):
        args = context.message.arguments or {}
        if "project_id" in args:
            _reject_project_id(args["project_id"])
            del args["project_id"]  # null says nothing
        return await call_next(context)


mcp.add_middleware(_NoProjectArgument())


@mcp.tool(annotations=WRITES)
async def add_memory(
    message: str,
    agent_id: str | None = None,
    session: str | None = None,
    role: str | None = None,
    saga: str | None = None,
    project_id: str | None = None,
) -> str:
    """
    Queue prose that holds several facts for the project's long-term memory graph.

    An LLM takes it apart in the background, so it cannot be found right away. For a single
    fact use remember_fact, which stores it at once and costs no LLM call.

    Use this for knowledge that outlives the current session and that a future session — or
    a teammate's agent — would otherwise have to rediscover:
      - architecture and design decisions, and the reasoning behind them
      - conventions, invariants and constraints that are not obvious from the code
      - operational gotchas: startup ordering, prerequisites, footguns
      - incidents and their causes ("auto-commit lost messages in March")
      - something that changed, and why (the graph keeps the old fact as history)

    Do NOT record transient detail: the current diff, a passing test run, a file you just
    read, or anything already stated plainly in the code. Writing costs an LLM extraction
    pass, so the value comes from facts that get read back many times.

    Write one self-contained fact per call, in full sentences, naming the subject explicitly
    ("<component> must start before <other> because ...") rather than relying on the
    surrounding conversation for context — the graph stores it without that context.

    Pass `session` to group related calls into a thread and `role` to preserve who said what.

    `agent_id` is optional and usually best left unset — the fact then belongs to the project
    as a whole, which is what a read with no agent_id finds. Set it only to deliberately
    partition memory (for example per repository), and then keep the value consistent, since
    a read narrowed to a different value returns nothing rather than an error.
    """
    _reject_project_id(project_id)
    payload = {
        "project_id": _resolve_project_id(),
        "agent_id": agent_id,
        "message": message,
        "session_id": session,
        "role": role,
        "saga": saga or ZEP_DEFAULT_SAGA,
    }
    headers = get_headers()  # outside the try: a config/auth ToolError must not read as "Failed:"
    try:
        async with httpx.AsyncClient(timeout=TIMEOUT) as client:
            r = await client.post(f"{ZEP_API_URL}/memory/add", json=payload, headers=headers)
        if r.status_code == 200:
            return f"Success: {r.json().get('message')}"
        return f"Error [{r.status_code}]: {r.text}"
    except Exception as e:
        return f"Failed: {e}"


@mcp.tool(annotations=WRITES)
async def remember_fact(
    subject: str,
    relation: str,
    object: str,
    fact: str | None = None,
    replaces: list[str] | None = None,
    project_id: str | None = None,
) -> str:
    """
    Store one fact in the project's long-term memory. It can be found at once; no LLM is called.

    Use it for what outlives this session and would otherwise be found out again: decisions and
    their reasons, conventions, constraints, gotchas, causes of incidents, what the user wants.
    Not for the current diff, a test run, or what the code says plainly.

    `subject` and `object` name things ("payments service", "PostgreSQL 16"); a name used before
    joins the same entity. `relation` is a short verb ("uses", "must_start_before"). `fact` is the
    whole sentence with the reason, which is what a search reads and shows; without it the three
    parts are put together.

    When this fact takes the place of older ones, pass their uuids from search_memory in
    `replaces`: they end now and stay as history.
    """
    _reject_project_id(project_id)
    fact_id = str(uuid4())
    payload: dict = {
        "project_id": _resolve_project_id(),
        "facts": [{
            "id": fact_id,
            "subject": subject,
            "relation": relation,
            "object": object,
            "fact": (fact or "").strip() or f"{subject} {relation.replace('_', ' ')} {object}",
            "supersedes": replaces or [],
            "source": "mcp",
        }],
    }
    headers = get_headers()
    try:
        async with httpx.AsyncClient(timeout=TIMEOUT) as client:
            # A time to come would leave the facts it replaces true until then.
            payload["facts"][0]["valid_at"] = (await _server_now(client)).isoformat()
            r = await client.post(f"{ZEP_API_URL}/facts", json=payload, headers=headers)
        if r.status_code == 200:
            return f"Stored as [{fact_id}]. It can be found now."
        if r.status_code == 503:
            return "Not stored: the server's embedder does not answer. Try again later."
        return f"Not stored. Error [{r.status_code}]: {r.text}"
    except Exception as e:
        return f"Not stored: {e}"


def _dated(edge: dict, now: datetime) -> str:
    """The sentence of a fact, with its dates when it is no longer true."""
    fact = edge.get("fact") or ""
    ends = [
        d for d in (edge.get("invalid_at"), edge.get("expired_at"))
        if d and datetime.fromisoformat(d) <= now
    ]
    if not ends:
        return fact
    since = f"true since {edge['valid_at'][:10]}, " if edge.get("valid_at") else ""
    return f"{fact} ({since}no longer true since {ends[0][:10]})"


# Added to an answer that was found without the embedder.
WORDS_ONLY = (
    " (Search by meaning is not available right now: only what shares a word with the query was "
    "found. Try other words before concluding that memory has nothing.)"
)


@mcp.tool(annotations=READS)
async def search_memory(
    query: str,
    agent_id: str | None = None,
    search_type: str = "hybrid",
    num_results: int = 10,
    include_expired: bool = False,
    project_id: str | None = None,
) -> str:
    """
    Retrieve relevant long-term memories and facts from the graph based on a semantic query.
    Use 'hybrid' to retrieve nodes (entities), edges (relationships), and communities.
    Use 'edges' to retrieve plain relational facts only.
    Hybrid results show each row's uuid in brackets — that is what delete_entity and
    delete_fact take.

    Facts that are no longer true are left out. Pass `include_expired=True` to see the history
    as well, for example to learn what something was before it changed; such a fact is shown
    with the dates between which it was true.
    """
    _reject_project_id(project_id)
    payload = {
        "project_id": _resolve_project_id(),
        "agent_id": agent_id,
        "query": query,
        "num_results": num_results,
        "search_type": search_type,
        "current_only": not include_expired,
    }
    headers = get_headers()
    try:
        async with httpx.AsyncClient(timeout=TIMEOUT) as client:
            r = await client.post(f"{ZEP_API_URL}/memory/search", json=payload, headers=headers)
        if r.status_code == 200:
            data = r.json()
            now = _time_of(r) + timedelta(seconds=2)  # the header is made once a second
            words_only = WORDS_ONLY if data.get("words_only") else ""
            if search_type == "hybrid":
                nodes = data.get("nodes", [])
                edges = data.get("edges", [])

                result = [f"Hybrid Search Results for '{query}':{words_only}"]
                if nodes:
                    result.append("\nNodes (Entities):")
                    for n in nodes:
                        result.append(f"  - [{n.get('uuid')}] {n.get('name')}: {n.get('summary')}")
                if edges:
                    result.append("\nEdges (Relationships):")
                    for e in edges:
                        result.append(f"  - [{e.get('uuid')}] {e.get('name')}: {_dated(e, now)}")
                # Without a uuid: none of the tools takes that of a community.
                communities = data.get("communities", [])
                if communities:
                    result.append("\nCommunities:")
                    for c in communities:
                        result.append(f"  - {c.get('name')}: {c.get('summary')}")
                if not nodes and not edges and not communities:
                    result.append("  No relevant entities or relationships found.")
                return "\n".join(result)
            else:
                edges = data.get("raw_edges", [])
                if not edges:
                    return f"No relevant facts found for '{query}'.{words_only}"
                return f"Retrieved facts:{words_only}\n" + "\n".join(f"- {_dated(e, now)}" for e in edges)
        return f"Error [{r.status_code}]: {r.text}"
    except Exception as e:
        return f"Failed to query Zep API server: {e}"


@mcp.tool(annotations=READS)
async def get_context(
    query: str,
    agent_id: str | None = None,
    num_results: int = 10,
    max_tokens: int | None = None,
    include_code: bool = True,
    tree_id: str | None = None,
    project_id: str | None = None,
) -> str:
    """
    Get what the project already knows about a topic, as one ready-to-read block.

    Facts, entities, episodes, and (when `include_code=True` and the project has a synced code
    index) matching AST code chunks with 1-hop caller/callee signatures come back pre-assembled
    into a single string — prefer this over search_memory whenever the goal is to understand
    something rather than to inspect individual graph rows.

    Worth calling before working on an unfamiliar service, before changing shared code, and
    whenever a "why is it done this way" question comes up. Cheap: the block is bounded, so
    it costs far less than re-reading the files it summarises.

    Leave `agent_id` unset to read everything in the project — the safe default, and what
    you almost always want. Setting it narrows the search to that one agent's subgroup, and
    a value that does not match the one used at write time returns nothing at all rather
    than an error, which reads like an empty memory.

    `max_tokens` caps how large the returned block may be. Leave it unset for the server's
    default, raise it when you are working on something hard and have room in your context, or
    pass 0 for no cap at all. If the block was shortened to fit, the reply ends with a line
    saying exactly what was held back and what to pass to get it — that line is for you to act
    on, not to relay: if the withheld items matter for the task, call this tool again with a
    larger `max_tokens`.
    """
    _reject_project_id(project_id)
    payload: dict = {
        "project_id": _resolve_project_id(),
        "agent_id": agent_id,
        "query": query,
        "num_results": num_results,
        "search_type": "hybrid",
        "include_code": include_code,
    }
    # Omitted rather than sent as null, so the server applies its configured default.
    if max_tokens is not None:
        payload["max_tokens"] = max_tokens
    if tree_id and tree_id.strip():
        payload["tree_id"] = tree_id.strip()
    headers = get_headers()
    try:
        async with httpx.AsyncClient(timeout=TIMEOUT) as client:
            r = await client.post(f"{ZEP_API_URL}/memory/context", json=payload, headers=headers)
        if r.status_code != 200:
            return f"Error [{r.status_code}]: {r.text}"
        body = r.json()
        context = body.get("context") or ""
        budget = body.get("budget") or {}
        words_only = WORDS_ONLY if body.get("words_only") else ""

        # Truncation has to reach the model, not just the HTTP response. This tool used to
        # return the block and nothing else, so an agent asking a hard question could be handed
        # a shortened answer with no way to know it was shortened — the failure is invisible
        # exactly when it matters most, and the model cannot ask for more because it does not
        # know there is more. A strong model on a hard task will happily spend a larger budget;
        # it just has to be told one is available.
        if budget.get("budget_too_small"):
            offered = sum((budget.get("offered") or {}).values())
            return (
                f"No context returned: max_tokens={budget.get('max_tokens')} was too small to "
                f"fit even one item, and the block's own formatting costs about 110 tokens. "
                f"Memory does hold {offered} relevant item(s) for '{query}'. Call this tool "
                f"again with a larger max_tokens (or 0 for no cap) to see them."
            )
        if not context:
            return f"No relevant context found for '{query}'.{words_only}"
        if budget.get("truncated"):
            # This line costs roughly 40 tokens and sits OUTSIDE the server's budget, so an
            # agent that asked for N gets N plus about 40 — but only on the calls where
            # something was actually withheld. Stated plainly rather than hidden: the exact
            # guarantee is that the *block* fits the budget. Spending 40 tokens to let a model
            # recover thousands it did not know were missing is the right trade, and the
            # alternative is the silent truncation this whole branch exists to end.
            dropped = budget.get("dropped") or {}
            held = ", ".join(f"{n} {k}" for k, n in dropped.items() if n)
            context += (
                f"\n\n[Shortened to fit max_tokens={budget.get('max_tokens')}: "
                f"{held} withheld. If that might matter here, call get_context again with a "
                f"larger max_tokens, or 0 for no cap.]"
            )
        return context + (f"\n\n{words_only.strip()}" if words_only else "")
    except Exception as e:
        return f"Failed to fetch context: {e}"


async def _delete(path: str, what: str) -> str:
    """DELETE a graph row on the backend; it checks the key may touch the row's project."""
    # An id goes into the address: "x/../../projects/p/memory?confirm=p" cleared a project.
    if not re.fullmatch(r"/[a-z]+/[A-Za-z0-9_-]+", path):
        return f"Not found: that is not the uuid of a {what}. Nothing was deleted."
    headers = get_headers()
    try:
        async with httpx.AsyncClient(timeout=TIMEOUT) as client:
            r = await client.delete(f"{ZEP_API_URL}{path}", headers=headers)
        if r.status_code == 200:
            return f"Success: {r.json().get('message')}"
        if r.status_code == 404:
            return f"Not found: no {what} with that uuid (already deleted, or a wrong uuid)."
        return f"Error [{r.status_code}]: {r.text}"
    except Exception as e:
        return f"Failed to delete {what}: {e}"


@mcp.tool(annotations=DELETES)
async def delete_entity(entity_uuid: str) -> str:
    """
    Permanently delete one entity (graph node) and every fact attached to it.

    For cleaning up junk or wrongly extracted entities. Irreversible — there is no undo and
    no backup. Get the uuid from search_memory with search_type='hybrid' (shown in brackets)
    and confirm it is the right entity before deleting; never guess a uuid.
    """
    return await _delete(f"/entities/{entity_uuid}", "entity")


@mcp.tool(annotations=DELETES)
async def delete_fact(fact_uuid: str) -> str:
    """
    Permanently delete one fact (relationship edge between two entities).

    Use this for facts that are junk or were never true. If a fact WAS true but has since
    changed, do not delete it — store the new one with remember_fact and this uuid in
    `replaces`, which keeps the old fact as history. Irreversible. Get the uuid from search_memory with
    search_type='hybrid' (the bracketed uuid under "Edges").
    """
    return await _delete(f"/edges/{fact_uuid}", "fact")


@mcp.tool(annotations=WRITES)
async def run_sagas() -> str:
    """
    Trigger saga summarization to compact multi-turn episodes into high-density state summaries.
    """
    project_id, headers = _resolve_project_id(), get_headers()
    try:
        async with httpx.AsyncClient(timeout=TIMEOUT) as client:
            r = await client.post(f"{ZEP_API_URL}/projects/{project_id}/sagas/run", headers=headers)
        if r.status_code == 200:
            sagas = r.json().get("sagas", [])
            if not sagas:
                return "No sagas found to process."
            return "\n".join([
                r.json().get("message") or f"Processed {len(sagas)} sagas.",
                *(
                    f"- {s.get('name')}: {s.get('summary')}" if s.get("summarized", True)
                    else f"- {s.get('name')}: no summary, {s.get('problem') or 'reason unknown'}"
                    for s in sagas
                ),
            ])
        return f"Error [{r.status_code}]: {r.text}"
    except Exception as e:
        return f"Failed to trigger sagas: {e}"


@mcp.tool(annotations=WRITES)
async def build_communities() -> str:
    """
    Cluster knowledge nodes and relationships into hierarchical communities to group macro topics.
    """
    project_id, headers = _resolve_project_id(), get_headers()
    try:
        async with httpx.AsyncClient(timeout=TIMEOUT) as client:
            r = await client.post(f"{ZEP_API_URL}/projects/{project_id}/communities/build", headers=headers)
        if r.status_code == 200:
            return (
                "The rebuild is queued and runs in the background; the communities there now stay "
                f"until it is done. Job id: {r.json().get('job_id')}."
            )
        return f"Error [{r.status_code}]: {r.text}"
    except Exception as e:
        return f"Failed to build communities: {e}"


MAX_CODE_HIT_CHARS = 6000


def _shortened(code: str) -> str:
    """The start of a long piece of code, up to the end of a line, or at least of a letter."""
    if len(code) <= MAX_CODE_HIT_CHARS:
        return code
    return _split_oversized(code, MAX_CODE_HIT_CHARS)[0].rstrip("\n") + "\n... [truncated]"


@mcp.tool(annotations=READS)
async def list_code_repos(repo_key: str | None = None) -> str:
    """
    List synced code repositories and checkout manifests available in the remote code index.

    Read-only. Returns each repository's `repo_key` and checkout `tree_id`s (ordered newest
    first) along with indexed file count, chunk count, pending embeddings, and embedding model.
    Call this first to discover valid `repo_key` / `tree_id` pairs before calling `search_code`.
    """
    headers = get_headers()
    params = {}
    if repo_key and repo_key.strip():
        params["repo_key"] = repo_key.strip()
    try:
        async with httpx.AsyncClient(timeout=TIMEOUT) as client:
            r = await client.get(f"{ZEP_API_URL}/code/repos", params=params, headers=headers)
        if r.status_code != 200:
            return f"Error [{r.status_code}]: {r.text}"
        data = r.json()
        repos = data.get("repos") or []
        totals = data.get("totals") or {}
        if not repos:
            if params.get("repo_key"):
                return f"No synced code index found for repo_key '{params['repo_key']}'."
            return "No synced code repositories found in the remote code index."

        lines = [
            f"Synced code index: {totals.get('repo_count', len(repos))} repo(s), "
            f"{totals.get('tree_count', 0)} checkout(s), "
            f"{totals.get('file_count', 0)} file(s), "
            f"{totals.get('chunk_total', 0)} chunk(s)."
        ]
        for repo in repos:
            lines.append(
                f"\n- repo_key: {repo.get('repo_key')} "
                f"({repo.get('tree_count', 0)} checkout(s), "
                f"{repo.get('file_count', 0)} files, {repo.get('chunk_total', 0)} chunks)"
            )
            for tree in repo.get("trees") or []:
                model = tree.get("embedding_model") or "bm25-only"
                dim = tree.get("embedding_dim") or 0
                model_str = f"{model} ({dim}d)" if dim else model
                pending = int(tree.get("pending_files") or 0)
                pending_str = f", pending={pending}" if pending else ""
                lines.append(
                    f"  - tree_id={tree.get('tree_id')} | "
                    f"files={tree.get('file_count', 0)} chunks={tree.get('chunk_total', 0)}{pending_str} | "
                    f"model={model_str} | updated={tree.get('updated_at') or 'unknown'}"
                )
        return "\n".join(lines)
    except Exception as e:
        return f"Failed to list code repositories: {e}"


@mcp.tool(annotations=READS)
async def search_code(
    query: str,
    repo_key: str,
    tree_id: str | None = None,
    path_prefix: str = "",
    limit: int = 8,
) -> str:
    """
    Run hybrid (BM25 full-text + vector embedding RRF) semantic code search over a synced checkout.

    Read-only. Pass `repo_key` from `list_code_repos`. If `tree_id` is omitted, the most recently
    updated checkout for `repo_key` is selected automatically. Optionally restrict matches to a
    subdirectory or file via `path_prefix` (e.g. 'internal/agent') and cap hits with `limit` (1-20).
    """
    clean_query = (query or "").strip()
    clean_repo = (repo_key or "").strip()
    if not clean_query:
        raise ToolError("query must not be empty.")
    if not clean_repo:
        raise ToolError("repo_key must not be empty. Call list_code_repos to see available repos.")

    bounded_limit = max(1, min(int(limit), 20))
    resolved_tree = (tree_id or "").strip()
    extra_checkouts = 0
    headers = get_headers()

    try:
        async with httpx.AsyncClient(timeout=TIMEOUT) as client:
            if not resolved_tree:
                rr = await client.get(
                    f"{ZEP_API_URL}/code/repos",
                    params={"repo_key": clean_repo},
                    headers=headers,
                )
                if rr.status_code != 200:
                    return f"Error [{rr.status_code}]: {rr.text}"
                repos = rr.json().get("repos") or []
                trees = (repos[0].get("trees") or []) if repos else []
                if not trees:
                    return (
                        f"No synced checkouts found for repo_key '{clean_repo}'. "
                        "Call list_code_repos to inspect available repositories."
                    )
                resolved_tree = trees[0]["tree_id"]
                extra_checkouts = max(0, len(trees) - 1)

            payload = {
                "repo_key": clean_repo,
                "tree_id": resolved_tree,
                "query": clean_query,
                "path_prefix": (path_prefix or "").strip(),
                "limit": bounded_limit,
            }
            r = await client.post(f"{ZEP_API_URL}/code/search", json=payload, headers=headers)

        if r.status_code == 503:
            return "Code search unavailable: full-text and vector search backends failed."
        if r.status_code != 200:
            return f"Error [{r.status_code}]: {r.text}"

        body = r.json()
        hits = body.get("hits") or []
        indexed_files = body.get("indexed_files", 0)
        header = (
            f"Code search results for '{clean_query}' in {clean_repo} "
            f"(tree_id={resolved_tree}, indexed_files={indexed_files}"
        )
        if extra_checkouts:
            header += f", +{extra_checkouts} older checkout(s)"
        header += "):"

        if not hits:
            return f"{header}\nNo matching code chunks found."

        out = [header]
        for idx, hit in enumerate(hits, start=1):
            rel_path = hit.get("rel_path") or ""
            start_line = hit.get("start_line") or 1
            end_line = hit.get("end_line") or start_line
            sym_kind = (hit.get("symbol_kind") or "").strip()
            sym_name = (hit.get("symbol_name") or "").strip()
            symbol_label = " ".join(p for p in (sym_kind, sym_name) if p)
            channels = "+".join(hit.get("channels") or []) or "unknown"
            score = float(hit.get("score") or 0.0)
            content = _shortened(hit.get("content") or "")

            loc = f"{rel_path}:{start_line}-{end_line}"
            if symbol_label:
                loc = f"{loc} ({symbol_label})"
            out.append(f"\n[{idx}] {loc} [{channels} | score={score:.4f}]\n{content}")
        return "\n".join(out)
    except Exception as e:
        return f"Failed to search code: {e}"


@mcp.tool(annotations=READS)
async def inspect_code_symbol(
    symbol: str,
    repo_key: str,
    tree_id: str | None = None,
    path_prefix: str = "",
) -> str:
    """
    Inspect a code symbol (function, method, struct, class, type) or file path in the AST Code Graph.

    Read-only, zero LLM tokens. Returns:
      1. Exact definition location(s), signature, and code snippet
      2. Incoming 1-hop Callers (who calls this function/method)
      3. Outgoing 1-hop Callees (what functions/methods it calls)
      4. File-level Imports & Importers (:IMPORTS_FILE)
      5. Related Temporal Memory Facts (architectural decisions or past bugs mentioning it)

    If `tree_id` is omitted, the newest checkout of `repo_key` is selected automatically.
    """
    clean_sym = (symbol or "").strip()
    clean_repo = (repo_key or "").strip()
    if not clean_sym:
        raise ToolError("symbol must not be empty.")
    if not clean_repo:
        raise ToolError("repo_key must not be empty. Call list_code_repos to see available repos.")

    resolved_tree = (tree_id or "").strip()
    headers = get_headers()

    try:
        async with httpx.AsyncClient(timeout=TIMEOUT) as client:
            if not resolved_tree:
                rr = await client.get(
                    f"{ZEP_API_URL}/code/repos",
                    params={"repo_key": clean_repo},
                    headers=headers,
                )
                if rr.status_code != 200:
                    return f"Error [{rr.status_code}]: {rr.text}"
                repos = rr.json().get("repos") or []
                trees = (repos[0].get("trees") or []) if repos else []
                if not trees:
                    return (
                        f"No synced checkouts found for repo_key '{clean_repo}'. "
                        "Call list_code_repos to inspect available repositories."
                    )
                resolved_tree = trees[0]["tree_id"]

            payload = {
                "repo_key": clean_repo,
                "tree_id": resolved_tree,
                "symbol": clean_sym,
                "path_prefix": (path_prefix or "").strip(),
                "include_memory": True,
                "limit": 4,
            }
            r = await client.post(f"{ZEP_API_URL}/code/inspect", json=payload, headers=headers)

        if r.status_code != 200:
            return f"Error [{r.status_code}]: {r.text}"

        body = r.json()
        defs = body.get("definitions") or []
        callers = body.get("callers") or []
        callees = body.get("callees") or []
        implements = body.get("implements") or []
        implemented_by = body.get("implemented_by") or []
        imports = body.get("imports") or []
        imported_by = body.get("imported_by") or []
        facts = body.get("related_facts") or []

        out = [f"Code Graph Inspection for '{clean_sym}' in {clean_repo} (tree_id={resolved_tree}):"]
        if not defs:
            out.append("No matching symbol or file definitions found.")
        else:
            out.append(f"\nDefinitions ({len(defs)}):")
            for idx, d in enumerate(defs, start=1):
                loc = f"{d.get('rel_path')}:{d.get('start_line')}-{d.get('end_line')}"
                sig = d.get("signature") or d.get("symbol_name") or ""
                header = f"[{idx}] {loc}" + (f" — {sig}" if sig else "")
                snippet = _shortened(d.get("content") or "")
                out.append(f"{header}\n{snippet}")

        if implements:
            out.append(f"\nImplements ({len(implements)}):")
            for imp in implements:
                sig = imp.get("signature") or imp.get("symbol_name") or ""
                out.append(f"  => {imp.get('rel_path')}:{imp.get('start_line')} ({sig})")

        if implemented_by:
            out.append(f"\nImplemented by ({len(implemented_by)}):")
            for imp in implemented_by:
                sig = imp.get("signature") or imp.get("symbol_name") or ""
                out.append(f"  <= {imp.get('rel_path')}:{imp.get('start_line')} ({sig})")

        if callers:
            out.append(f"\nCallers ({len(callers)}):")
            for c in callers:
                sig = c.get("signature") or c.get("symbol_name") or "<top-level>"
                out.append(f"  <- {c.get('rel_path')}:{c.get('start_line')} ({sig})")

        if callees:
            out.append(f"\nCallees ({len(callees)}):")
            for c in callees:
                sig = c.get("signature") or c.get("symbol_name") or ""
                out.append(f"  -> {c.get('rel_path')}:{c.get('start_line')} ({sig})")

        if imports:
            out.append("\nImports files: " + ", ".join(imports))
        if imported_by:
            out.append("Imported by files: " + ", ".join(imported_by))

        if facts:
            out.append(f"\nRelated Memory Facts ({len(facts)}):")
            for f in facts:
                status = "active" if f.get("active", True) else f"historical (expired={f.get('expired_at') or f.get('invalid_at')})"
                out.append(f"  - [{status}] {f.get('fact')}")

        return "\n".join(out)
    except Exception as e:
        return f"Failed to inspect code symbol: {e}"


if __name__ == "__main__":
    mcp.run()
