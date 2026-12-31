<div align="center">

# Memory Zone

**Self-hosted long-term memory and a searchable code graph for AI coding agents.**

A temporal knowledge graph and an AST code index behind one MCP endpoint.
One application container, one Neo4j instance.

[![Python 3.11](https://img.shields.io/badge/Python-3.11-18181b?style=flat-square&labelColor=09090b&color=27272a)](backend/requirements.txt)
[![Next.js 16](https://img.shields.io/badge/Next.js-16-18181b?style=flat-square&labelColor=09090b&color=27272a)](frontend/package.json)
[![Neo4j 5.26+](https://img.shields.io/badge/Neo4j-5.26+-18181b?style=flat-square&labelColor=09090b&color=27272a)](docker-compose.yml)
[![MCP Streamable HTTP](https://img.shields.io/badge/MCP-Streamable%20HTTP-18181b?style=flat-square&labelColor=09090b&color=27272a)](backend/mcp_server.py)
[![Docker Compose](https://img.shields.io/badge/Deploy-Docker%20Compose-18181b?style=flat-square&labelColor=09090b&color=27272a)](docker-compose.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-18181b?style=flat-square&labelColor=09090b&color=27272a)](LICENSE)

[Features](#features) · [Code Index](#code-index--ast-graph) · [kode](#better-together-memory-zone--kode) · [Tour](#a-tour-of-the-dashboard) · [Quickstart](#quickstart) · [Docker Compose](#running-with-docker-compose) · [Connect an Agent](#connect-an-agent) · [Auto-hooks](#auto-hooks) · [MCP Tools](#mcp-tools) · [Client API](#client-api) · [How It Works](#how-it-works) · [Configuration](#configuration)

</div>

![Memory Zone graph explorer with the Adyen entity selected](assets/screenshots/graph.png)

Coding agents forget everything when a session ends: the decisions you made, the gotchas you hit, the shape of the codebase. Memory Zone gives them a memory that lasts. Agents write facts as they work and read back a compact, relevant context at the start of the next session, from any machine. Facts that change are kept with their history, so an agent can see what used to be true and when it stopped being true.

Next to memory sits the **Code Index**: each checkout's Tree-sitter chunks, searchable by meaning, with file-import and call graphs and a symbol inspector that shows who calls a function, what it calls, and what the project's memory says about it. Agents reach it through the same MCP endpoint; people reach it in the dashboard.

## Features

- **Code Index & AST graph.** Sync a repository's Tree-sitter chunks from `kode`, Git hooks, or directly in the browser (zero LLM tokens). Search it by meaning, walk per-checkout `:CALLS`, `:IMPORTS_FILE`, and `:IMPLEMENTS` edges, and inspect any symbol's definitions, callers, callees and linked memory facts, from the dashboard or from an agent through `search_code` and `inspect_code_symbol`. Retrieval prevents multi-repo vector starvation via scoped cosine fallback and supports two-stage reranking (AST structural boost + optional `/v1/rerank` cross-encoder such as `nvidia/Nemotron-3.5-Rerank-8B-BF16`). [See it in the tour](#code-index--ast-graph).
- **Temporal knowledge graph.** Entities, facts and episodes per project, built on [Graphiti](https://github.com/getzep/graphiti). A contradicted fact is expired with a timestamp, never silently overwritten.
- **Unified retrieval & zero-effort auto-hooks.** `get_context` merges temporal facts, entities, KB episodes, and entity-anchored AST code definitions + 1-hop caller signatures under a single `max_tokens` budget. Non-blocking Git (`post-commit`/`post-checkout`) and Claude Code (`SessionStart`/`Stop`) hooks keep memory and code synchronized automatically.
- **Works with your agent.** One MCP endpoint for Claude Code, Cursor, Codex CLI, Antigravity or any `mcp-remote` client, plus a native sync client in [kode](https://github.com/OplaTech-Studio/kode).
- **Incremental knowledge base.** Upload `.md`, `.txt`, `.pdf`, `.docx`, `.pptx` or `.xlsx` files; re-uploading or editing an existing document diffs chunks by SHA-256 so unchanged sections keep their graph episodes and spend zero LLM tokens.
- **Dashboard.** Explore the graph in 2D or 3D, browse the fact timeline, search and graph indexed code, and copy ready-made client configuration.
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

The memory screenshots below come from a demo project, `github.com/acme/storefront`: seven weeks of an agent working on a Go checkout service and twelve team documents. The Code Index screenshots come from a real repository, the public [kode](https://github.com/OplaTech-Studio/kode) source.

### Graph

Every entity the agents have learned about and how they connect, in 2D or 3D. Search for an entity to focus it: the side panel shows its summary and every fact about it, each with a link to where it comes from.

![Graph explorer in 3D showing the whole project](assets/screenshots/graph-3d.png)

### Facts

Every fact as a sentence, with the two entities it connects and the day it was saved. Filter the list, open a fact's source, mark a fact as no longer true, or delete one that was never true. The metrics above it say how each number was obtained: `counted` rows, `measured` tokens from the model API, or `estimated` sizes.

![List of facts, two of them marked as no longer true](assets/screenshots/facts.png)

**Source** shows the exact episode a fact was taken from and who sent it.

![A fact and the episode it was taken from](assets/screenshots/fact-lineage.png)

### Search

Press `⌘K` to search the project's memory. **Facts** returns the facts that fit best, **Everything** adds entities, episodes and communities, and **For the agent** shows the exact block an agent receives from `get_context`, with each fact's `valid_at` and `invalid_at` dates.

![Memory search returning facts](assets/screenshots/search.png)

![The same question under For the agent, with the block an agent receives](assets/screenshots/search-context.png)

### Episodes

The raw messages and document chunks memory was built from, newest first. Deleting an episode also removes the facts that came only from it.

![Source episodes list](assets/screenshots/episodes.png)

### Knowledge Base

Upload files or a whole folder. Each document shows whether it has reached memory, when it was updated and who uploaded it.

![Knowledge base with two folders and seven documents](assets/screenshots/knowledge-base.png)

Open a document to see its summary and every fact memory took from it, so a misread document is caught before an agent repeats it.

![A document's summary and the facts extracted from it](assets/screenshots/knowledge-base-document.png)

### Sagas

Rolling summaries of each conversation thread or document, rebuilt on demand. An agent can read a whole session's outcome in a few sentences.

![Saga summaries](assets/screenshots/sagas.png)

### Communities

Related entities clustered into topics, each with a generated summary: payments, stock, deploys and so on.

![Communities of related entities](assets/screenshots/communities.png)

### Code Index & AST Graph

Checkouts synced by `kode`, the Git hook or **Index local folder**, each indexed separately under its own tree id. The page says how current each checkout is, how many files it has, and which of them are not found by meaning yet. The embedding model, the root hash a client compares against and the ids are under **Details**. The views below use the kode repository: 1,185 files, 23,448 chunks.

![Code Index of the kode repository with two checkouts and a search for code that cuts text without breaking a character](assets/screenshots/code-overview.png)

**Search by meaning.** Ask a question in plain words. Each hit is ranked by full-text (BM25) and vector similarity fused together, and the tooltip of its title says which of the two found it. grep needs the identifier you are looking for; a semantic search works when you only know what the code does. Asking "how does the permission authorizer decide" puts the `Authorizer` struct at the top, followed by the adapter that wraps it and the options it is created with.

![Semantic code search returning the Authorizer struct for a natural-language question](assets/screenshots/code-search.png)

**File dependencies.** `:IMPORTS_FILE` and `:CALLS` edges between files, filtered by a path prefix so a package stays legible. Use it to see what a package leans on before moving or splitting files, and which files sit at the centre of it.

![File dependency graph of internal/fleet](assets/screenshots/code-graph-files.png)

**Symbol call graph.** `:CALLS` edges between functions and methods, with `:IMPLEMENTS` edges from types to the interfaces they implement. Calls resolve through the caller's imports (Go, Python, TypeScript, JavaScript): `sandbox.Wrap(...)` links only to `Wrap` in the package imported as `sandbox`, and `errors.New` links to nothing in the repository. Go types implement an interface when their methods cover its method set. Following the call paths out of an entry point is a quick way into unfamiliar code: here, `syncDisk` in `internal/lsp/disksync.go` finds the files of a language with `languageFiles` and sends the open ones that changed again with `resyncOpen`.

![Symbol call graph of internal/lsp/disksync.go with syncDisk, resyncOpen and languageFiles](assets/screenshots/code-graph-symbols.png)

**Look up a name.** Click any node, or type a symbol or file name. The panel lists every definition (kode's `sandbox.Wrap` has three, one per platform), its 1-hop callers and callees, the interfaces it implements or is implemented by, and the files it imports. Callers are the impact analysis: before changing `Wrap`'s signature you see its callers in the debug adapter, the MCP stdio launcher, the command runner, the background-process starter and the sandbox tests. Above them stand the facts from the project's memory that name the symbol or its file as a whole identifier ("privilege wrappers" does not name `Wrap`), with facts naming it qualified (`sandbox.Wrap`) or by file first, looked up when you inspect, so a decision recorded in an earlier session appears next to the code it is about.

![Details of Wrap: the facts that mention it and its callers, beside the call graph of internal/sandbox](assets/screenshots/code-inspector.png)

**Files.** Every file in the checkout with its language and the time it was updated, filterable by path or language. A file that is not found by meaning yet says so, and the tooltip of its path has the content hash and the chunk count. Use it to confirm a file reached the index and that its vectors are current.

![Files of internal/agent with their language and date](assets/screenshots/code-files.png)

### API Keys & Connect

Create a key per machine or client, then copy a ready-made configuration for kode, Claude Code, Claude Desktop, Cursor, Codex, Antigravity or the Git hook.

![API keys and client configuration](assets/screenshots/api-keys.png)

### Projects

One project per codebase or topic. Create or rename it, clear its memory, or delete it. A repository synced only through the code index gets a project named after its repo key the first time it is synced; rename it here.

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

To restore, run the same container with `tar xzf /backup/memory-zone-backup.tgz -C /` while the stack is stopped. A client that keeps a copy of the facts and was ahead of the backup notices, and reads all of them again.

**Kubernetes.** The image runs unchanged, with four constraints:

- Run exactly **one replica** with the `Recreate` strategy. Code syncs are serialized by an in-process lock, and ingestion workers are threads of that process. A second replica, or a rolling update that briefly runs two, breaks both.
- Use `GET /healthz` for liveness and `GET /health` for readiness. Put the SQLite data directory (`/app/data`) on a persistent volume, and Neo4j on its own StatefulSet.
- A stop takes up to twice `GRACEFUL_SHUTDOWN_SECONDS` (10), so the 30 seconds that Kubernetes waits are enough. Raise `terminationGracePeriodSeconds` with it.
- With a read-only root file system, mount an `emptyDir` at `/tmp`: a document over 1 MiB is kept there while it is uploaded.

## Connect an Agent

Every MCP request carries an API key and the project it works on:

| Header | Value |
|---|---|
| `Authorization` | `Bearer <api_key>` |
| `X-Zep-Project-Id` | The project for memory tools. Code search tools can query any synced repository. |

One connection serves one project, so connect in each repository. Agents that send the same project id share one memory, kode included: the dashboard shows the id of each project.

**Claude Code**, in the repository:

```sh
claude mcp add --transport http memory-zone http://localhost:8080/mcp \
  --header "Authorization: Bearer zp_live_YOUR_API_KEY" \
  --header "X-Zep-Project-Id: my-project"
```

**Codex CLI**, in `.codex/config.toml` of a trusted repository (or `~/.codex/config.toml` for all of them), with the key in the environment as `MZ_API_KEY`:

```toml
[mcp_servers.memory-zone]
url = "http://localhost:8080/mcp"
bearer_token_env_var = "MZ_API_KEY"
http_headers = { "X-Zep-Project-Id" = "my-project" }
```

**Cursor, Antigravity** (Streamable HTTP):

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

**Claude Desktop** (through `mcp-remote`):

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

For agents without a native client, `GET /hooks/mz_auto_hook.py` serves a single-file Python 3.9+ helper with no dependencies and no credentials inside. It reads `MZ_URL`, `MZ_API_KEY` and `MZ_PROJECT_ID` from the environment or from `~/.config/memory-zone/env`. A repository keeps the project given to `install-git --project-id`, whatever that file says, also in its linked worktrees. After an update of the script, run `install-git` again. Where git reads hooks from a folder that other repositories share, or that husky manages, it installs nothing and prints the line to add.

`sync-code` prints what it did: `rejected_paths` names each file that the server does not take, and the `status` is `partial` then. It ends with 1 when the server did not take the code. A linked worktree has a code index of its own, which goes with the first sync after `git worktree remove`. One that was synced by a version of the script before this stays until you delete its checkout on the **Code Index** page.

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

For Claude Code, add the session hooks to `~/.claude/settings.json`. `SessionStart` injects the newest facts that still hold, what matches the project and its code; `Stop` saves the turn after redacting secrets. Both fail open when the server is down.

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
| `search_memory` | Search the project's memory. Facts that are no longer true are left out unless `include_expired` is set, and then show their dates. |
| `remember_fact` | Save one fact or decision. It can be found at once and costs no LLM call; `replaces` ends the facts it takes the place of. |
| `add_memory` | Queue prose or a conversation turn, which the LLM takes apart into facts later |
| `delete_entity` | Remove a wrongly extracted entity |
| `delete_fact` | Remove a wrong fact. For a fact that changed, use `remember_fact` with `replaces` instead, to keep its history. |
| `run_sagas` | Compact long conversations into short summaries |
| `build_communities` | Group related entities into topics |
| `list_code_repos` | List synced repositories and checkouts |
| `search_code` | Search a synced checkout by keyword, scoped vector similarity, AST boost, and optional cross-encoder reranking |
| `inspect_code_symbol` | Inspect a symbol or file's definitions, 1-hop callers/callees, interface `:IMPLEMENTS` relations, file imports, and related temporal memory facts |

### Skills

The server also offers two workflows over these tools through the MCP [Skills extension](https://modelcontextprotocol.io/extensions/skills/overview). In Claude Code they are commands; which plans and versions have them is in [its documentation](https://code.claude.com/docs/en/mcp#use-skills-from-mcp-servers). On a Team or Enterprise plan an administrator turns them on for a server added like this one with `"disableDirectMcpSkills": false` in the managed settings; the switch for connectors on claude.ai does not reach it. A client without the extension still gets the tools and the server's instructions.

| Skill | What it does |
|---|---|
| `/memory-zone:save-session` | Goes over the session and stores what a later one would have to find out again |
| `/memory-zone:trace-code` | Finds out what a change to a function, type or file would touch |

### Code tools by example

The code tools are read-only and spend no LLM tokens. The examples below run against the kode repository from the [tour](#code-index--ast-graph); responses are shortened where marked `...`.

**`list_code_repos`** finds the `repo_key` and checkout `tree_id` the other two tools take. Checkouts are listed newest first.

```jsonc
// list_code_repos
{ "repo_key": "kode-064b9d19f25a97bcefa55d20dceef5f1" }
```

```text
Synced code index: 1 repo(s), 1 checkout(s), 300 file(s), 6553 chunk(s).

- repo_key: kode-064b9d19f25a97bcefa55d20dceef5f1 (1 checkout(s), 300 files, 6553 chunks)
  - tree_id=54f2543faa97ff54d6715b665ab238cc | files=300 chunks=6553 | model=text-embedding-3-small (1536d) | updated=2026-12-18T05:04:59.492776Z
```

**`search_code`** answers a question in plain words. Without `tree_id` it searches the newest checkout; `path_prefix` narrows it to a directory or file, and `limit` caps the hits (1 to 20).

```jsonc
// search_code
{
  "query": "how does the permission authorizer decide",
  "repo_key": "kode-064b9d19f25a97bcefa55d20dceef5f1",
  "limit": 3
}
```

```text
Code search results for 'how does the permission authorizer decide' in kode-064b9d19f25a97bcefa55d20dceef5f1 (tree_id=54f2543faa97ff54d6715b665ab238cc, indexed_files=300):

[1] internal/agent/authorizer.go:101-111 (struct Authorizer) [bm25+vector | score=0.0410]
type Authorizer struct {
    worktreeRoot     string
    ...
    session          *sessionPolicy
}

[2] internal/agent/authorizer.go:211-266 (func NewAuthorizer) [bm25+vector | score=0.0366]
func NewAuthorizer(opts AuthorizerOptions) (*Authorizer, error) {
    ...

[3] internal/agent/authorizer.go:92-100 [bm25+vector | score=0.0335]
// Authorizer enforces the session permission policy (deny -> ask -> allow),
// shell AST splitting, safe-literal validation, and per-command flag allowlists.
...
```

**`inspect_code_symbol`** shows where a symbol is defined, who calls it, what it calls, and the memory facts that mention it. Ask it before changing a function's signature.

```jsonc
// inspect_code_symbol
{ "symbol": "Wrap", "repo_key": "kode-064b9d19f25a97bcefa55d20dceef5f1" }
```

```text
Code Graph Inspection for 'Wrap' in kode-064b9d19f25a97bcefa55d20dceef5f1 (tree_id=54f2543faa97ff54d6715b665ab238cc):

Definitions (3):
[1] internal/sandbox/landlock_linux.go:31-56 — func Wrap(selfExe string, spec procgroup.Spec, policy Policy) (procgroup.Spec, error)
...
[2] internal/sandbox/sandbox_other.go:22-24 — func Wrap(_ string, _ procgroup.Spec, _ Policy) (procgroup.Spec, error)
...
[3] internal/sandbox/seatbelt_darwin.go:34-40 — func Wrap(_ string, spec procgroup.Spec, policy Policy) (procgroup.Spec, error)
...

Callers (6):
  <- internal/dap/adapter.go:156 (func wrapAdapterSpec(...) (procgroup.Spec, error))
  <- internal/mcp/stdio.go:400 (func startStdioProcess(...) (io.ReadWriteCloser, error))
  <- internal/tools/background.go:130 (func defaultBackgroundStarter(selfExe string, status sandbox.Status) BackgroundStarter)
  ...

Callees (9):
  -> internal/sandbox/sandbox.go:441 (func WrapForSeatbelt(sandboxExecPath string, spec procgroup.Spec, policy Policy) (procgroup.Spec, error))
  -> internal/sandbox/sandbox.go:465 (func withSandboxTmpDir(env []string, projectTmpDir string) ([]string, error))
  -> internal/sandbox/seatbelt_darwin.go:15 (func Detect(_ string) Status)
  ...

Related Memory Facts (2):
  - [active] kode's sandbox.Wrap runs shell commands under macOS Seatbelt on darwin
  ...
```

## Client API

For a program that keeps its own memory and shares it through this server, the way kode does. Every request carries `Authorization: Bearer <api_key>`; the full reference is the OpenAPI schema at `/openapi.json`, for a request that carries the token of `POST /auth/login` (`/docs` needs the same header, which a browser does not send by itself).

**Create the project.** `POST /projects` with `{"id": "my-project"}` creates it, or returns the one that exists. The answer also has:

- `instance`: a random id of the server's database, returned by the fact snapshot and feed as well. A feed position is only good for the database it came from. When the id changes, the data was recreated: drop your copy and read `GET /projects/{id}/facts/snapshot` again. Do the same when the feed answers a `next_after` below the position you sent: the database was restored from a backup.
- `features`: what the server can do beyond its first version. `"facts"` means that `POST /facts` exists, and `"work"` that `/projects/{id}/work` does.

**Store facts you already have.** `POST /memory/add` hands a text to the LLM, which decides what facts are in it. `POST /facts` takes 1 to 100 facts as they are. It needs the embedder but no LLM, so it works while the LLM quota is used up.

```jsonc
// POST /facts
{
  "project_id": "my-project",
  "facts": [{
    "id": "0197f3a2-6c1e-7b44-9a51-2f0d8c3e4b5a",   // your uuid; it becomes the fact's id here
    "subject": "checkout", "relation": "uses", "object": "Adyen",
    "fact": "Checkout charges cards through Adyen",
    "valid_at": "2026-03-01T00:00:00Z",
    "invalid_at": null,                              // set it to end the fact
    "supersedes": ["0197a1b0-1111-7222-8333-444455556666"],
    "session_id": "session-42", "source": "my-client" // both optional
  }]
}
// 200
{ "facts": [{ "id": "0197f3a2-6c1e-7b44-9a51-2f0d8c3e4b5a", "state": "stored" }], "instance": "..." }
```

- `state` is `stored`, `updated` or `unchanged`. Sending a batch again is safe.
- A fact ends when you send it again with `invalid_at`, or when another one lists it in `supersedes`: then at the `valid_at` of that one. Sending it without `invalid_at` never brings it back; store a new fact for that.
- A batch is stored as a whole or not at all: `404` unknown project, `409` an id belongs to another project, `422` bad input, `503` the embedder is out of reach or refuses, so send the batch again later.

**Search.** `POST /memory/search` with `{"project_id": "my-project", "query": "how do customers pay"}` returns facts in `raw_edges`, best first. Each has `uuid`, `source`, `name` (the relation), `target`, `fact`, `valid_at`, `invalid_at`, `expired_at` and `score`, the cosine similarity of the question and the sentence from 0 to 1 (null for a fact without an embedding).

A question finds facts by meaning and by its words. For the words it does not matter whether tone marks are typed (`hang doi` finds `hàng đợi`), or how a name from code is spelled (`fix queue`, `fixQueue` and `fix_queue` are the same). While the embedder is out of reach, the words alone find facts: the answer then has `words_only: true`, every `score` is null, and a request with `min_score` gets a `503`.

Each fact also has `sure`. It is `true` for one fact at most, the best one, when it has half of the question's words, or fewer when it lies as much above the middle one of the facts found in `score`. Whoever shows facts that nobody asked for, as an agent does at the start of a turn, shows that one or none: a search always finds something. A question asked in quite other words finds its fact but seldom makes it sure.

| Field | Default | Effect |
|---|---|---|
| `num_results` | `10` | Most facts to return, 1 to 200 |
| `current_only` | `false` | Leaves out facts that are no longer true. Also skips the optional reranker, so the only model call is one embedding of the question. |
| `min_score` | none | Leaves out facts below this score. Without it a search always returns the nearest facts, related or not. |

**Share work between machines.** `PUT /projects/{id}/work/{kind}/{item_id}` keeps a conversation (`session`), a plan (`plan`) the summary of a conversation (`summary`) or a line of what a user wants everywhere (`note`, in `features` as `"notes"`) as it is: `{"title": "...", "meta": {...}, "content": "..."}`, up to 8 MB. The server reads none of it, so it needs no LLM and no embedder. `GET /projects/{id}/work?after=<seq>` lists what is new since then, `GET .../work/{kind}/{item_id}` returns one with its content, and `DELETE` removes it, which the list tells the other machines, also when the server has let it go already. A project keeps its newest 200 conversations, 500 plans and 2000 summaries. Clearing the memory of a project deletes its summaries, and deleting the project deletes all of it.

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
| `INGEST_LOOKAHEAD` | | `4` | Waiting messages for which the LLM is asked while the one before is stored; `0` turns it off |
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
