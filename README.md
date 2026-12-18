<div align="center">

# Memory Zone

**Self-hosted long-term memory and remote code search for AI coding agents.**

A temporal knowledge graph and a hybrid code index behind one MCP endpoint.
One application container, one Neo4j instance.

[![Python 3.11](https://img.shields.io/badge/Python-3.11-18181b?style=flat-square&labelColor=09090b&color=27272a)](backend/requirements.txt)
[![Next.js 16](https://img.shields.io/badge/Next.js-16-18181b?style=flat-square&labelColor=09090b&color=27272a)](frontend/package.json)
[![Neo4j 5.26+](https://img.shields.io/badge/Neo4j-5.26+-18181b?style=flat-square&labelColor=09090b&color=27272a)](docker-compose.yml)
[![MCP Streamable HTTP](https://img.shields.io/badge/MCP-Streamable%20HTTP-18181b?style=flat-square&labelColor=09090b&color=27272a)](backend/mcp_server.py)
[![Docker Compose](https://img.shields.io/badge/Deploy-Docker%20Compose-18181b?style=flat-square&labelColor=09090b&color=27272a)](docker-compose.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-18181b?style=flat-square&labelColor=09090b&color=27272a)](LICENSE)

[Features](#features) · [kode](#better-together-memory-zone--kode) · [Tour](#a-tour-of-the-dashboard) · [Quickstart](#quickstart) · [Docker Compose](#running-with-docker-compose) · [Connect an Agent](#connect-an-agent) · [Auto-hooks](#auto-hooks) · [MCP Tools](#mcp-tools) · [How It Works](#how-it-works) · [Configuration](#configuration)

</div>

![Memory Zone graph explorer with the Adyen entity selected](assets/screenshots/graph.png)

Coding agents forget everything when a session ends: the decisions you made, the gotchas you hit, the shape of the codebase. Memory Zone gives them a memory that lasts. Agents write facts as they work and read back a compact, relevant context at the start of the next session, from any machine. Facts that change are kept with their history, so an agent can see what used to be true and when it stopped being true.

## Features

- **Temporal knowledge graph.** Entities, facts and episodes per project, built on [Graphiti](https://github.com/getzep/graphiti). A contradicted fact is expired with a timestamp, never silently overwritten.
- **Remote code search & AST code graph.** Sync a repository's Tree-sitter chunks from `kode`, Git hooks, or directly in the browser (zero LLM tokens). Builds per-checkout `:CALLS`, `:IMPORTS_FILE`, and `:IMPLEMENTS` edges, prevents multi-repo vector starvation via scoped cosine fallback, and supports two-stage reranking (AST structural boost + optional `/v1/rerank` cross-encoder such as `nvidia/Nemotron-3.5-Rerank-8B-BF16`).
- **Unified retrieval & zero-effort auto-hooks.** `get_context` merges temporal facts, entities, KB episodes, and entity-anchored AST code definitions + 1-hop caller signatures under a single `max_tokens` budget. Non-blocking Git (`post-commit`/`post-checkout`) and Claude Code (`SessionStart`/`Stop`) hooks keep memory and code synchronized automatically.
- **Works with your agent.** One MCP endpoint for Claude Code, Cursor, Codex CLI, Antigravity or any `mcp-remote` client, plus a native sync client in [kode](https://github.com/OplaTech-Studio/kode).
- **Incremental knowledge base.** Upload `.md`, `.txt`, `.pdf`, `.docx`, `.pptx` or `.xlsx` files; re-uploading or editing an existing document diffs chunks by SHA-256 so unchanged sections keep their graph episodes and spend zero LLM tokens.
- **Dashboard.** Explore the graph in 2D or 3D, browse the fact timeline, search indexed code and copy ready-made client configuration.
- **Bring your own model.** Any OpenAI-compatible endpoint: OpenAI, DeepSeek, OpenRouter, vLLM, Ollama and others.
- **Small footprint.** One app container and Neo4j. No Postgres, Kafka, Redis or separate workers.

## Better together: Memory Zone + kode

[kode](https://github.com/OplaTech-Studio/kode) is a terminal coding agent from the same team, a single Go binary. It keeps its own local memory graph and uses Memory Zone as the shared, durable copy:

- **Offline first.** kode writes to its local graph and syncs in the background, so a server outage never blocks a session.
- **Nothing missed.** kode mirrors the fact change log (`GET /projects/{id}/facts/feed`), so expired and deleted facts reach every machine, not only new ones.
- **Recall without asking.** The first message of each kode session searches local and synced memory automatically.
- **Code by meaning.** kode syncs its Tree-sitter chunks with `POST /code/sync`; its `semantic_search` then ranks through this server's hybrid index.
- **See it in the terminal.** `/memory graph` draws the project's memory as a 3D braille graph, local facts and server facts marked apart.

Install kode with `go install github.com/OplaTech-Studio/kode/cmd/kode@latest`, then see [Connect an Agent](#connect-an-agent).

## A Tour of the Dashboard

Every screenshot below comes from a demo project, `github.com/acme/storefront`: two months of an agent working on a Go checkout service, four team documents and the service's code.

### Graph

Every entity the agents have learned about and how they connect, in 2D or 3D. Search for an entity to focus it: the side panel shows its summary and every relation, each with a link to the conversation it came from.

![Graph explorer in 3D showing the whole project](assets/screenshots/graph-3d.png)

### Facts

The fact ledger lists every extracted relationship as subject, relation and object. Filter it, open a fact's source lineage, mark a fact as no longer true, or delete one that was never true. The metrics above it say how each number was obtained: `counted` rows, `measured` tokens from the model API, or `estimated` sizes.

![Fact ledger with extracted relationships](assets/screenshots/facts.png)

Source lineage traces a fact back to the exact episode it was extracted from and who sent it.

![Fact lineage showing the episode a fact came from](assets/screenshots/fact-lineage.png)

### Search

Press `⌘K` to search the project's memory. **Facts** returns matching relationships, **Hybrid** adds entities, and **Context** shows the exact block an agent receives from `get_context`, with each fact's `valid_at` and `invalid_at` dates.

![Memory search returning facts](assets/screenshots/search.png)

![Context mode showing the compiled block an agent receives](assets/screenshots/search-context.png)

### Episodes

The raw messages and document chunks memory was built from, newest first. Deleting an episode also removes the facts that came only from it.

![Source episodes list](assets/screenshots/episodes.png)

### Knowledge Base

Upload files or a whole folder. Each document shows its size, chunk count and whether it has reached memory.

![Knowledge base with four uploaded documents](assets/screenshots/knowledge-base.png)

Open a document to see its summary and every fact memory took from it, so a misread document is caught before an agent repeats it.

![A document's summary and the facts extracted from it](assets/screenshots/knowledge-base-document.png)

### Sagas

Rolling summaries of each conversation thread or document, rebuilt on demand. An agent can read a whole session's outcome in a few sentences.

![Saga summaries](assets/screenshots/sagas.png)

### Communities

Related entities clustered into topics, each with a generated summary: incidents, payments, team ownership and so on.

![Communities of related entities](assets/screenshots/communities.png)

### Code Index & AST Graph

Checkouts synced by `kode` or indexed from a local folder, with file and chunk counts, interactive file-dependency and symbol-call graphs, and the embedding model used. Search by meaning or inspect any symbol's callers, callees, imports, and related memory facts.

![Code search results for a natural-language query](assets/screenshots/code-index.png)

### API Keys & Connect

Create a key per machine or client, then copy a ready-made configuration for kode, Claude, Cursor, Codex or Antigravity.

![API keys and client configuration](assets/screenshots/api-keys.png)

### Projects

One project per codebase or topic. Create, rename, flush a project's memory or delete it. A repository synced only through the code index gets a project named after its repo key the first time it is synced; rename it here.

![Project list](assets/screenshots/projects.png)

## Quickstart

You need Docker with Compose v2, and an OpenAI-compatible endpoint that serves a chat model with JSON-schema structured output and an embedding model.

**1. Configure.**

```sh
git clone https://github.com/OplaTech-Studio/memory-zone.git && cd memory-zone
cp .env.example .env
```

Fill in `.env`:

```env
ADMIN_USERNAME=admin
ADMIN_PASSWORD=your-strong-password
# At least 32 characters: python3 -c "import secrets; print(secrets.token_urlsafe(32))"
JWT_SECRET_KEY=
NEO4J_PASSWORD=your-neo4j-password

OPENAI_BASE_URL=https://api.openai.com/v1
OPENAI_API_KEY=sk-...
LLM_MODEL=gpt-4.1-mini
EMBEDDER_MODEL=text-embedding-3-small
EMBEDDING_DIM=1536
```

> [!IMPORTANT]
> `EMBEDDING_DIM` must equal your embedding model's vector size (the default is `1024`). A mismatch raises no error; search quality just quietly drops.

**2. Start.**

```sh
docker compose up -d --build
```

**3. Sign in.** Open http://localhost:8080 and sign in with `ADMIN_USERNAME` / `ADMIN_PASSWORD`. Under **API Keys & Connect**, create a key and copy the snippet for your client.

## Running with Docker Compose

The stack has two services: `app` (UI, REST API and MCP on port `8080`) and `neo4j`. Data lives in two named volumes, `app_data` (SQLite) and `neo4j_data` (the graph), so it survives restarts and rebuilds.

| Task | Command |
|---|---|
| Start or apply `.env` changes | `docker compose up -d` |
| Check status and health | `docker compose ps` |
| Follow the app log | `docker compose logs -f app` |
| Update to the latest code | `git pull && docker compose up -d --build` |
| Restart the app only | `docker compose restart app` |
| Stop, keeping all data | `docker compose down` |
| Delete everything, data included | `docker compose down -v` |

**Change the port.** Set `HOST_PORT=9000` in `.env` and run `docker compose up -d`. The app is then at http://localhost:9000.

**Health checks.** `GET /healthz` answers as soon as the process is up. `GET /health` also checks the Neo4j connection and reports which models are configured.

**Neo4j Browser.** Neo4j's ports are published on `127.0.0.1` only. Open http://localhost:7474 and sign in as `neo4j` with `NEO4J_PASSWORD`.

**Connect an agent before opening the UI.** Set `DEFAULT_ADMIN_KEY=zp_live_...` in `.env` and the key is created on first start. This helps with scripted or headless setups.

**Back up and restore.** Stop the stack so both databases are consistent, then archive the two volumes. Compose prefixes volume names with the project directory; `docker volume ls` shows the exact names.

```sh
docker compose stop
docker run --rm -v memory-zone_app_data:/app_data -v memory-zone_neo4j_data:/neo4j_data \
  -v "$PWD":/backup alpine tar czf /backup/memory-zone-backup.tgz /app_data /neo4j_data
docker compose start
```

To restore, run the same container with `tar xzf /backup/memory-zone-backup.tgz -C /` while the stack is stopped.

**Kubernetes.** The image runs unchanged, with two constraints:

- Run exactly **one replica** with the `Recreate` strategy. Code syncs are serialized by an in-process lock, and ingestion workers are threads of that process. A second replica, or a rolling update that briefly runs two, breaks both.
- Use `GET /healthz` for liveness and `GET /health` for readiness. Put the SQLite data directory (`/app/data`) on a persistent volume, and Neo4j on its own StatefulSet.

## Connect an Agent

Every MCP request carries an API key and the project it works on:

| Header | Value |
|---|---|
| `Authorization` | `Bearer <api_key>` |
| `X-Zep-Project-Id` | The project for memory tools. Code search tools can query any synced repository. |

**Cursor, Antigravity, Codex CLI** (Streamable HTTP):

```json
{
  "mcpServers": {
    "memory-zone": {
      "url": "http://localhost:8080/mcp",
      "headers": {
        "Authorization": "Bearer zp_live_YOUR_API_KEY",
        "X-Zep-Project-Id": "my-project"
      }
    }
  }
}
```

**Claude Desktop, Claude Code** (through `mcp-remote`):

```json
{
  "mcpServers": {
    "memory-zone": {
      "command": "npx",
      "args": [
        "-y", "mcp-remote", "http://localhost:8080/mcp",
        "--header", "Authorization: Bearer zp_live_YOUR_API_KEY",
        "--header", "X-Zep-Project-Id: my-project"
      ]
    }
  }
}
```

**kode** (native sync, no MCP needed). In `~/.kode/config.yaml`:

```yaml
remote:
  mode: sync
  url: http://localhost:8080
```

Put the key in `~/.kode/.env` as `KODE_REMOTE_API_KEY=zp_live_YOUR_API_KEY`. kode picks the project from the repository, so no project header is needed. Run `/memory` inside kode to check the connection.

The dashboard's **API Keys & Connect** page generates these snippets with your key and project filled in.

## Auto-hooks

For agents without a native client, `GET /hooks/mz_auto_hook.py` serves a single-file Python 3.9+ helper with no dependencies and no credentials inside. It reads `MZ_URL`, `MZ_API_KEY` and `MZ_PROJECT_ID` from the environment or from `~/.config/memory-zone/env`.

```sh
mkdir -p ~/.config/memory-zone ~/.local/bin
cat > ~/.config/memory-zone/env <<'EOF'
MZ_URL=http://localhost:8080
MZ_API_KEY=zp_live_YOUR_API_KEY
MZ_PROJECT_ID=my-project
EOF
chmod 600 ~/.config/memory-zone/env
curl -fsSL http://localhost:8080/hooks/mz_auto_hook.py -o ~/.local/bin/mz_auto_hook.py

# Git: sync the code index and record each commit, in the background
python3 ~/.local/bin/mz_auto_hook.py install-git --project-id my-project
```

For Claude Code, add the session hooks to `~/.claude/settings.json`. `SessionStart` injects the project context; `Stop` saves the turn after redacting secrets. Both fail open when the server is down.

```json
{
  "hooks": {
    "SessionStart": [{"hooks": [{"type": "command", "command": "python3 ~/.local/bin/mz_auto_hook.py claude-session-start"}]}],
    "Stop": [{"hooks": [{"type": "command", "command": "python3 ~/.local/bin/mz_auto_hook.py claude-stop"}]}]
  }
}
```

## MCP Tools

| Tool | What the agent can do |
|---|---|
| `get_context` | Get the relevant facts, entities, episodes, and matching AST code chunks + call-graph signatures for a task, sized to a token budget |
| `search_memory` | Search the project's memory |
| `add_memory` | Save a fact, decision or conversation turn |
| `delete_entity` | Remove a wrongly extracted entity |
| `delete_fact` | Remove a wrong fact. A fact that changed should be added again instead, to keep its history. |
| `run_sagas` | Compact long conversations into short summaries |
| `build_communities` | Group related entities into topics |
| `list_code_repos` | List synced repositories and checkouts |
| `search_code` | Search a synced checkout by keyword, scoped vector similarity, AST boost, and optional cross-encoder reranking |
| `inspect_code_symbol` | Inspect a symbol or file's definitions, 1-hop callers/callees, interface `:IMPLEMENTS` relations, file imports, and related temporal memory facts |

## How It Works

Everything runs in one Python process: the REST API, the MCP endpoint, background ingestion and the dashboard. Memory and code live side by side in Neo4j under separate keys, so clearing one never touches the other.

![Memory Zone architecture: clients, app container, Neo4j and the model endpoint](assets/architecture.png)

Memory is written through a queue and extracted into the graph by the LLM; code is synced as chunks and searched with keyword and vector ranking fused together.

![Temporal memory pipeline and code index pipeline with hybrid search](assets/hybrid-pipelines.png)

## Configuration

Settings are environment variables in `.env`. [`.env.example`](.env.example) lists them with comments.

| Variable | Required | Default | Description |
|---|:---:|---|---|
| `ADMIN_PASSWORD` | yes | | Password of the dashboard account |
| `JWT_SECRET_KEY` | yes | | Session signing key, at least 32 characters |
| `NEO4J_PASSWORD` | yes | | Neo4j password |
| `OPENAI_BASE_URL`, `OPENAI_API_KEY` | yes | | Endpoint for the chat model and the embedder |
| `LLM_MODEL`, `EMBEDDER_MODEL` | yes | | Model names as the endpoint serves them |
| `EMBEDDING_DIM` | | `1024` | Vector size of `EMBEDDER_MODEL` |
| `ADMIN_USERNAME` | | `admin` | Dashboard user name |
| `LLM_BASE_URL`, `LLM_API_KEY` | | | Separate endpoint for the chat model |
| `EMBEDDER_BASE_URL`, `EMBEDDER_API_KEY` | | | Separate endpoint for the embedder |
| `RERANKER_MODEL` | | | Optional `/v1/rerank` cross-encoder (e.g. `nvidia/Nemotron-3.5-Rerank-8B-BF16`, `Qwen/Qwen3-Reranker-0.6B`); reuses `OPENAI_BASE_URL` + `OPENAI_API_KEY` unless `RERANKER_BASE_URL` / `RERANKER_API_KEY` are set |
| `INGEST_CONCURRENCY` | | `2` | Projects ingested in parallel; keep within your LLM rate limit |
| `CODE_EMBED_CONCURRENCY` | | `8` | Embedding requests (64 chunks each) one code-index sync keeps in flight; keep within your embedder rate limit |
| `DEFAULT_ADMIN_KEY` | | | API key created on first start |
| `HOST_PORT` | | `8080` | Port published on the host |

If ingestion fails, check `docker compose logs app`: at startup the app checks that the configured models exist and logs what it found.

## Evaluation Benchmark

Run the built-in retrieval, multi-repo vector isolation, and temporal supersession benchmark whenever comparing embedder or reranker models:

```sh
cd backend
# Deterministic offline check (zero network, zero tokens)
.venv/bin/python -m app.eval_benchmark --mode offline

# Live Neo4j 5.26+ comparison between two model configurations
RERANKER_MODEL="" .venv/bin/python -m app.eval_benchmark --mode live --output before.json
RERANKER_MODEL="nvidia/Nemotron-3.5-Rerank-8B-BF16" .venv/bin/python -m app.eval_benchmark --mode live --output after.json
.venv/bin/python -m app.eval_benchmark --compare before.json after.json
```

## Contributing

Development setup, tests, project layout and design rules are in [AGENTS.md](AGENTS.md).

## License

[MIT](LICENSE)
