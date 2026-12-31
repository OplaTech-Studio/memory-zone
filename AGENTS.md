# Memory Zone

Self-hosted memory service for coding agents: a Graphiti temporal knowledge graph on Neo4j, a per-checkout code index, an MCP endpoint and a Next.js dashboard, all served by one FastAPI process. Python 3.11 backend, Next.js 16 static frontend, Neo4j 5.26+.

User-facing documentation lives in `README.md`. Frontend-specific rules (metric provenance, Knowledge Base labels, upload errors) live in `frontend/AGENTS.md`; read it before touching the dashboard.

## Commands

```sh
# Neo4j only (Bolt on localhost:7687)
docker compose up -d neo4j

# Backend on :8080; reads .env from the repository root. Its data is in backend/data, or where an
# earlier start from another directory has put it: the log names the database.
cd backend
uv venv && uv pip install -r requirements.txt
.venv/bin/python run.py

# Frontend dev server on :3000
cd frontend
npm ci
NEXT_PUBLIC_API_BASE=http://localhost:8080 npm run dev

# Full stack as shipped
docker compose up -d --build
```

## Tests

All backend suites and frontend checks run offline: no Neo4j, no LLM, no network. Run them before calling a change done.

```sh
cd backend
for t in contract groups logging bleed flush graph kb queue episode_split mcp_delete mcp_facts mcp_code clustering feed concurrency code code_graph code_kode reranker hooks eval search_words search_meaning returning work preflight misuse lookahead; do
  .venv/bin/python -m app.test_$t || exit 1
done

cd frontend
npx tsc --noEmit --noUnusedLocals --noUnusedParameters
for f in src/lib/*.check.ts; do node --experimental-strip-types "$f" || exit 1; done
```

`app.test_code_neo4j`, `app.test_facts_neo4j` and `app.test_search_quality` are the integration tests. They skip themselves unless `MZ_NEO4J_TEST_URI` is set. Point them only at a disposable Neo4j 5.26+: the first one recreates the server-wide `code_chunk_vec` index with its own dimension, the last one the full-text indexes.

```sh
export MZ_NEO4J_TEST_URI=bolt://localhost:7688 MZ_NEO4J_TEST_PASSWORD=...
.venv/bin/python -m app.test_code_neo4j
.venv/bin/python -m app.test_facts_neo4j
```

`app.test_search_quality` measures how often a search finds the fact that answers a question, on invented facts and without a model, or with a real embedder when `MZ_QUALITY_EMBEDDER_URL` and `MZ_QUALITY_EMBEDDER_MODEL` are set. Run it before and after a change to the search (`--output before.json`, then `--compare before.json`). Do not look at single results of its held-out questions while you work on the search, and do not tune to them.

`app.test_contract` asks the real app, over HTTP, for the status codes and fields that clients such as `kode` act on. A change that breaks it breaks them.

Each suite is a plain module with a docstring that states what it pins. Add new checks the same way (`backend/app/test_<topic>.py`, `frontend/src/lib/<name>.check.ts`) and add the suite name to the loop above.

## Layout

```text
Dockerfile               Multi-stage: Next.js static export, then the Python 3.11 runtime
docker-compose.yml       app (:8080) and neo4j (ports bound to 127.0.0.1)
.env.example             Every setting, with comments
assets/                  README screenshots and diagrams (SVG sources next to the PNGs)
backend/
  run.py                 Entry point: one uvicorn process (API, MCP, workers, static UI)
  mcp_server.py          The MCP tools; each calls the REST API over loopback
  app/
    main.py              FastAPI app, /mcp dispatch, static files, lifespan
    mcp_app.py           Stateless MCP wrapper and Bearer key guard
    config.py            All settings (pydantic-settings); no hardcoded secrets
    worker.py            Ingestion workers: threads, serial per project, parallel across
    mz_auto_hook.py      Zero-dep Python 3 stdlib Git & Claude Code auto-hook runner
    eval_benchmark.py    Offline & live Neo4j retrieval, reranking, and temporal eval harness
    models/              SQLAlchemy schema (SQLite, WAL) and Pydantic models
    routes/              memory, projects, graph, code, hooks, api_keys, auth, health
    services/            graphiti, memory, code_index, code_ast, code_graph, reranker, search_words, search_meaning, kb, queue, lookahead, fact_log
frontend/src/
  app/                   App Router shell and design tokens
  components/            Dashboard views
  hooks/                 Data hooks
  lib/                   API client and helpers, each with a *.check.ts
```

## Rules

### Process model

- Run exactly one server process. Syncs of a checkout are serialized by an in-process `asyncio.Lock` per `(repo_key, tree_id)`, and the ingestion workers are threads of the same process. A second uvicorn worker or replica breaks both.
- Keep every MCP tool `async def` over `httpx.AsyncClient`. Synchronous tools calling the API over loopback exhaust anyio's thread pool once several agents call at once, and calls start timing out.
- The MCP layer has no privileges of its own. `mcp_app.py` validates the Bearer key and forwards the caller's `Authorization` header unchanged to the REST API, so a tool can never do more than the caller's key allows. Key lookups are cached for `MCP_KEY_CACHE_SECONDS` (default 60), so a revoked key keeps working for up to that long.
- `POST /auth/logout` ends the session whose token it is sent with, and no other. The row that says so is in `schema_marks`, next to those of revoked default keys.
- Failed sign-ins are limited per address and name, and over all addresses together, as a client behind a gateway may write its own address. Over the second limit an address that somebody has signed in from before is not slowed down, and all others together may try once in three seconds. Never refuse it outright: anybody could lock the only account then.
- Every router that takes a body has `route_class=BodyLimitRoute`: a body is read before the key is checked, so it needs a limit. The class also replaces half characters (lone surrogates) in the JSON, which no route can store. A path of the code index keeps them, to be named in `rejected_paths`.
- A stop has about 20 seconds: `GRACEFUL_SHUTDOWN_SECONDS` for open connections and once more for all workers together. Kubernetes kills after 30, so nothing that waits may be added per worker.

### Memory

- Memory is partitioned by `group_id`; code by `(repo_key, tree_id)`. Never write a mutation query that crosses them: flushing a project's memory must leave its code chunks alone, and deleting a checkout must leave facts alone. Cross-links between facts and code symbols/files are resolved dynamically at read time (`repo_key == project_id`).
- Jobs of one project run one at a time, in order; different projects run in parallel up to `INGEST_CONCURRENCY`. `app.test_concurrency` pins this.
- While a job is stored, the next messages of its project are rehearsed (`services/lookahead.py`, up to `INGEST_LOOKAHEAD` at once): the same `add_episode` on a copy that saves nothing, for the model's answers alone. The rule above stays true, as only the real run writes, and an answer is used only for exactly the question that was asked. What a message says is always asked ahead; how it compares with the graph only while enough of these answers are used. A rehearsal must never write, never touch the ledger or the queue, and never cost its job an attempt. There is none while the provider refuses. `app.test_lookahead` pins this.
- What came first is told by the rows and never by a clock, which can be set back. A flush takes the queued rows of its project along, and the worker drops a job whose row is gone. A chunk carries the version of its document, and waits while a removal of that document is queued before it. That version (`kb_documents.updated_at`) is a time only in form: it is later than every job of the versions before, and no job is recorded as started before it was queued, so the jobs from it on are those of this version. Only jobs without `by_row`, queued by an older version, go by their times.
- The process may be killed at any line. The queue rows of a document are committed together with the document's own rows (`publish(payload, db)`), and an attempt that is not the first asks the graph whether the one before it had stored the episode (`memory_service._left_behind`). `app.test_queue` pins both.
- A `job_id` belongs to the project that sent it. When another project has used the same one, the job gets an id made of both, and the answer names it (`queue.enqueue_once`). A flush forgets its jobs for good: nothing writes a ledger row for a job whose row is gone.
- A failed job stays queued and is tried again after a pause, three attempts in all; the jobs behind it go ahead meanwhile, except the chunks that wait for a removal. A provider answering 429 or 402 costs no attempt: the job reads `waiting for quota`. Neither does one that is away or refuses the key (connection refused, 401, 403, 5xx): the job reads `waiting for the model`, unless another job got through since, which makes it the fault of the message. In both cases one probe at a time is sent with pauses growing to an hour, and the job is given up after 14 days. Only the worker may write a terminal state, because it refuses to run a job that has one. `app.test_queue` pins this.
- `POST /facts` must never call the LLM, and calls the embedder before its first write, so a refused batch leaves nothing behind. The edge's uuid is the client's id. A fact sent without an end date never revives one that has ended.
- Contradicted facts are expired (`expired_at`), not deleted. `delete_fact` is for facts that were never true. A deleted fact also empties the summaries of the communities of its entities, which only a rebuild writes again.
- Every graph write that adds, invalidates or removes a `RELATES_TO` edge appends to the fact change log after it commits. `GET /projects/{id}/facts/feed` serves that log to mirrors such as `kode`, which must never miss a change. Each start goes on with numbers that no database before has given (`number_anew`), so a client that has read further than a restored backup is told to start over. The log of shared work does the same.
- Searches by words go through `services/search_words.py`, which takes the place of graphiti's four full-text searches at the start. Each full-text index has a `_folded` one beside it that ignores tone marks; the start creates it when it is missing.
- Searches by meaning go through `services/search_meaning.py`: a vector index over all facts and one over all entities, asked for 20 times what is wanted, as they know no projects. Where a project has too few among the hits, and while an index is filled or missing, its facts are compared one by one as graphiti does. The start creates the indexes for the size of the embedder's vectors and does not wait for them.
- `sure` marks at most one fact of an answer, the one a client may show unasked (`search_words.is_sure`). A wrong one there costs more than a missing one, so weigh a change of the rule with the "unasked" rows of `app.test_search_quality`, and with more than one embedding model.
- A search must answer without the embedder: by words alone, with `words_only: true` in the answer.
- `get_context` must never shorten its answer silently. When it drops items to fit `max_tokens` it appends `[Shortened to fit max_tokens=...: N facts withheld]` so the agent can ask again with a larger budget.

### Code index

- Reject, per file, any path that is empty, absolute (also `C:/`), contains `..`, backslashes or control characters, has leading or trailing spaces, is invalid UTF-8, is longer than 1,024 bytes, or names a secret (`.env*`, `*.pem`, `*.key`, `id_rsa*`, `*.tfstate*`, `kubeconfig`, `secrets.*`, `.netrc`, ...). Report it in `rejected_paths`; do not fail the rest of the batch and never rewrite a path.
- Before calling the embedder, reuse the vector of any existing `:CodeChunk` with the same `(embedding_model, embedding_dim, content_sha256)`.
- `POST /code/search` returns `503` only when every channel (BM25 and vector) failed. Clients treat `503` as "fall back to the local index", so an empty `200` must mean "no match".
- The words of a search go to `code_chunk_fts_folded` when they have no tone marks, and to `code_chunk_fts` when they have some, or when the first one finds nothing or is still being filled. The start creates the folded one and does not wait for it.
- `root_hash` is SHA-256 over the sorted `rel_path \0 sha256 \n` pairs and must stay byte-identical to the Go client in `kode`.
- `:CALLS` resolve through the caller file's imports (`code_ast.CallResolver`), never by bare name across packages. A chunk stores its call references (`F`, `pkg.F`, `x.M`, `.M`) and its file anchor the import bindings; kode sends neither, so the server derives them from the chunk text, parsing a chunk alone when kode's redaction broke the whole-file parse.
- Edges are derived data. When their derivation changes, bump `code_index.GRAPH_VERSION`: each checkout whose `code_trees.graph_version` is older rebuilds its graph from the stored chunks on its next sync that changes or deletes a file, or at once through `POST /code/{repo_key}/{tree_id}/relink`. A relink that fails or is cut short leaves `graph_version` at 0, so the next changing sync rebuilds it. After every sync the `:IMPLEMENTS` and `:IMPORTS_FILE` edges are those of a fresh checkout of the same files, also between files that did not change; `app.test_code_graph` pins this.

### Code index API

| Endpoint | Purpose |
|---|---|
| `GET /code/repos` | Synced repositories and checkout manifests (optional `?repo_key=`) |
| `GET /code/{repo_key}/{tree_id}/files` | Indexed files of a checkout (`?q=&limit=&offset=`) |
| `GET /code/{repo_key}/{tree_id}/graph` | File-import (`:IMPORTS_FILE`) or symbol (`:CALLS`, `:IMPLEMENTS`) subgraph of a checkout (`?mode=files\|symbols&path_prefix=`) |
| `POST /code/index-files` | Server-side Tree-sitter AST chunking and code-graph indexing of raw source files (no `kode` CLI required). With `replace_all`, what was not sent is deleted; a file that was sent and refused keeps what is known of it |
| `POST /code/inspect` | Symbol or file definitions, 1-hop callers/callees/implements/imports, and query-time cross-linked memory facts |
| `POST /code/diff` | Compare a `(rel_path, sha256)` manifest; returns `missing_or_changed`, `extra_on_server`, `rejected_paths` |
| `POST /code/sync` | Upsert chunks and delete removed paths. Limits: 200 files per call, 2,000 chunks per file, 64 KiB per chunk, 8 MiB per body. |
| `POST /code/search` | RRF over BM25 (`code_chunk_fts`, weight 1.0) and vector (`code_chunk_vec` + scoped cosine fallback, weight 1.15), AST structural boost, optional `/v1/rerank` (`RERANKER_MODEL`) |
| `POST /code/{repo_key}/{tree_id}/relink` | Rebuild one checkout's `:CALLS`/`:IMPLEMENTS` from the chunks already stored (no upload, no embedding) |
| `DELETE /code/{repo_key}/{tree_id}` | Delete one checkout's chunks and manifest |
| `DELETE /code/{repo_key}` | Delete every checkout of a repository (also run by `DELETE /projects/{id}`). Waits for a sync that is under way, which would write it back |
| `GET /hooks/mz_auto_hook.py` | Download zero-dependency Git & Claude Code auto-hook script (contains no credentials) |

`in_sync: true` requires both a matching `root_hash` and embeddings for the active `(EMBEDDER_MODEL, EMBEDDING_DIM)`. Changing the model marks files for re-sync; changing the dimension recreates `code_chunk_vec`. The dimension is what the embedder answers with, asked for once at the start: `EMBEDDING_DIM` is only the most it may be.

The full OpenAPI schema is at `/openapi.json`, with the session token of `POST /auth/login` as a Bearer header.

### Configuration

- Every setting comes from the environment through `app/config.py`. Add new settings there and document them in `.env.example`.
- Keep the startup preflight diagnostic only: it logs whether the configured models exist and accept JSON-schema output, and never changes which model is used or stops the boot.
- A weak `JWT_SECRET_KEY` (under 32 characters) is logged as an error but does not stop the boot. Keep it that way so a misconfigured deployment is visible rather than down.

### Dependencies

- Document parsing stays pure Python, imported lazily in `services/kb.py`. Do not add parsers that need system libraries (Poppler, LibreOffice, Pillow); the image installs none.
