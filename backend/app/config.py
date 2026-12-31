"""Centralized configuration via Pydantic Settings.

Every value comes from environment variables, or a ``.env`` file (repo root or working dir).
"""

import logging
import os
from pathlib import Path

from pydantic import ConfigDict, Field, field_validator
from pydantic_settings import BaseSettings

_MIN_JWT_SECRET_LEN = 32
_BACKEND = Path(__file__).resolve().parents[1]


def _ours(name: str) -> str:
    """Where this installation has ``name``, whatever directory it is started from. What is in the
    current one stays in use, as an earlier version has made it there."""
    places = (Path(name), _BACKEND / name, _BACKEND.parent / name)
    return str(next((p for p in places if p.exists()), _BACKEND / name))


class Settings(BaseSettings):
    """Application settings populated from environment variables."""

    # ── Storage ───────────────────────────────────────────────────────────
    # Metadata (projects, API keys, KB index, job queue). SQLite is enough for one user; the
    # docker image points this at a file on the data volume.
    database_url: str = Field(default_factory=lambda: f"sqlite:///{_ours('data/memory-zone.db')}")

    # The temporal knowledge graph. Neo4j must be 5.26+ (graphiti uses vector.similarity.*).
    neo4j_uri: str = "bolt://localhost:7687"
    neo4j_user: str = "neo4j"
    neo4j_password: str

    # ── LLM & embedder (any OpenAI-compatible endpoint) ───────────────────
    # OPENAI_BASE_URL / OPENAI_API_KEY are the shared defaults; LLM_* and EMBEDDER_* override
    # them per component when the two live on different hosts.
    openai_api_key: str = ""
    openai_base_url: str = ""
    llm_base_url: str = ""
    llm_api_key: str = ""
    llm_model: str = ""
    embedder_base_url: str = ""
    embedder_api_key: str = ""
    embedder_model: str = ""
    # The most numbers a vector may have. 0 = what graphiti takes, 1024.
    embedding_dim: int = 0
    # Embedding requests one POST /code/sync keeps in flight (64 chunks each). A 50-file batch
    # is ~1,000 chunks: run one at a time, a 2-3 s embedder round trip adds up to most of a minute.
    code_embed_concurrency: int = 8
    # Optional cross-encoder reranker (/v1/rerank — NanoGPT nvidia/Nemotron-3.5-Rerank-8B-BF16,
    # Cohere, Jina, vLLM, or local TEI). Empty model disables external HTTP calls and uses the
    # zero-token AST structural reranker only.
    reranker_base_url: str = ""
    reranker_api_key: str = ""
    reranker_model: str = ""
    reranker_timeout_seconds: float = 8.0
    reranker_top_k: int = 20

    def _endpoint(self, base_url: str, api_key: str) -> tuple[str | None, str]:
        """Resolve one component's (base_url, api_key), falling back to the shared values.

        Empty strings are normalised: the OpenAI SDK keeps ``base_url=""`` verbatim (and then
        reaches nothing) and raises on an empty api_key. ``None`` restores the SDK default, and
        "EMPTY" is the vLLM convention for an endpoint that requires no auth.
        """
        return (base_url or self.openai_base_url) or None, (api_key or self.openai_api_key) or "EMPTY"

    @property
    def llm_endpoint(self) -> tuple[str | None, str]:
        return self._endpoint(self.llm_base_url, self.llm_api_key)

    @property
    def embedder_endpoint(self) -> tuple[str | None, str]:
        return self._endpoint(self.embedder_base_url, self.embedder_api_key)

    @property
    def reranker_endpoint(self) -> tuple[str | None, str]:
        base, key = self._endpoint(self.reranker_base_url, self.reranker_api_key)
        if not base:
            return None, key
        clean = base.rstrip("/")
        url = clean if clean.endswith("/rerank") else f"{clean}/rerank"
        return url, key

    # ── The single account ────────────────────────────────────────────────
    # The env is the source of truth: the password hash is re-synced from it on every start.
    admin_username: str = "admin"
    admin_password: str
    # Optional: an API key to seed at first start, so an agent can connect before the UI is used.
    default_admin_key: str = ""

    jwt_secret_key: str
    # Failed sign-ins per (client ip, username) per window before 429. 0 disables the limiter.
    login_max_attempts: int = 10
    # Whose X-Forwarded-For and -Proto count: by default a proxy on this machine or in a private
    # network. With "*" a client writes its own address there.
    forwarded_allow_ips: str = "127.0.0.1,::1,10.0.0.0/8,172.16.0.0/12,192.168.0.0/16,fc00::/7"
    login_window_seconds: int = 300

    @field_validator("jwt_secret_key")
    @classmethod
    def _warn_on_weak_secret(cls, v: str) -> str:
        """Shout about a forgeable JWT secret, but still boot. An empty key makes every token
        signed with a value the whole world knows."""
        v = (v or "").strip()
        if len(v) < _MIN_JWT_SECRET_LEN:
            logging.getLogger(__name__).error(
                "JWT_SECRET_KEY is %s (need >= %d chars) — anyone can forge a session. Fix "
                'with: python -c "import secrets; print(secrets.token_urlsafe(32))"',
                "empty" if not v else f"only {len(v)} characters", _MIN_JWT_SECRET_LEN,
            )
        return v

    # ── Retrieval & knowledge base ────────────────────────────────────────
    # Ceiling on the assembled /memory/context block, in estimated tokens. 0 removes it.
    context_max_tokens: int = 16000
    # Most chunks one KB upload may produce — each chunk is one serial LLM ingestion job.
    kb_max_chunks: int = 2000
    kb_max_upload_bytes: int = 20_000_000
    kb_xlsx_max_rows: int = 500
    # Decompressed-size ceiling for zip-based formats (docx/pptx/xlsx) — a zip bomb guard.
    kb_zip_max_uncompressed_bytes: int = 100_000_000

    # ── LLM call shape ────────────────────────────────────────────────────
    llm_timeout_seconds: float = 180.0
    llm_connect_timeout_seconds: float = 5.0
    # The SDK retries a failed call twice by default, which multiplies the wait above.
    llm_max_retries: int = 1
    # Output budget reserved on every call. Context arithmetic, not a quality knob: vLLM
    # rejects prompt + max_tokens over the window, and graphiti's default 16384 hands half of a
    # 32k window to output extraction never uses. Raise only if replies get cut off.
    llm_max_output_tokens: int = 4096
    # An episode longer than this is split before ingestion, so one pasted log cannot produce a
    # prompt over the model window.
    max_episode_chars: int = 6000  # 0 = never split
    # One tiny call at startup proving the endpoint accepts json_schema structured output —
    # otherwise a mismatch surfaces only as failed ingestion jobs.
    structured_output_probe_enabled: bool = True
    # graphiti reports to posthog on startup unless disabled; init_graphiti copies this into
    # os.environ, since pydantic-settings does not export .env lines there.
    graphiti_telemetry_enabled: bool = False

    # ── Workers (app/worker.py) ───────────────────────────────────────────
    heartbeat_seconds: float = 30.0
    job_timeout_seconds: float = 600.0
    # A rebuild costs ~one LLM call per entity, so it gets a much larger ceiling.
    community_job_timeout_seconds: float = 1800.0
    # Kill switch: graphiti deletes a project's communities before rebuilding them.
    communities_enabled: bool = True
    # graphiti's own concurrency cap on LLM calls within one episode.
    graphiti_semaphore_limit: int = 10
    # Ingest jobs of different projects that may run at once. Jobs of one project always run
    # one at a time, in order. Each job makes many LLM calls, so raise this only as far as the
    # LLM endpoint's rate limit allows.
    ingest_concurrency: int = 2
    # How many of the next messages are rehearsed while one is stored (services/lookahead.py), all
    # projects together. Each asks the LLM several questions at a time, like a job. 0 turns it off.
    ingest_lookahead: int = 4

    # ── Server ────────────────────────────────────────────────────────────
    host: str = "0.0.0.0"
    port: int = 8080
    debug: bool = False
    # Only needed when the frontend runs on its own dev server (npm run dev).
    cors_origins: str = "*"

    @property
    def cors_origins_list(self) -> list[str]:
        return [x.strip() for x in self.cors_origins.split(",") if x.strip()]

    graceful_shutdown_seconds: int = 10
    # How long the MCP guard trusts an API-key lookup. A revoked key keeps working this long.
    mcp_key_cache_seconds: int = 60
    # Where the built frontend lives. Served at / when the directory exists.
    static_dir: str = Field(default_factory=lambda: _ours("static"))

    log_level: str = "INFO"
    log_json: bool = False

    # ── MCP tools ─────────────────────────────────────────────────────────
    # The MCP tools call this service's REST API. Mounted in-process, that is a loopback.
    # Empty: this service itself, at PORT.
    zep_api_url: str = ""
    # Only for running mcp_server.py over stdio; over HTTP the client's own key is forwarded.
    zep_api_key: str = ""
    zep_project_id: str = "demo-project"
    zep_default_saga: str = "default_saga"

    # ../.env so `cd backend && python run.py` picks up the same file docker compose uses.
    model_config = ConfigDict(env_file=("../.env", ".env"), env_file_encoding="utf-8", extra="ignore")


settings = Settings()

# Started from another directory than backend/, "../.env" is a file of whatever lies around this
# installation. It still counts, as somebody may have put the settings there, but not in silence.
_around = Path("../.env").resolve()
if _around.is_file() and _around.parent not in (_BACKEND, _BACKEND.parent):
    logging.getLogger(__name__).warning(
        "%s lies outside of this installation. Settings that are neither in the environment nor in "
        "its own .env are taken from there.", _around)

# graphiti reads both from os.environ at import time.
os.environ.setdefault("SEMAPHORE_LIMIT", str(settings.graphiti_semaphore_limit))
if settings.embedding_dim:
    os.environ.setdefault("EMBEDDING_DIM", str(settings.embedding_dim))
