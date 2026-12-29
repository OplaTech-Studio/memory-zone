"""Remote code index for kode: :CodeChunk nodes in Neo4j, a per-checkout manifest in SQLite.

Data is keyed by ``(repo_key, tree_id)``: ``repo_key`` is the kode project id of the repo and
``tree_id`` a random id kode creates once per checkout, so two machines or branches of one repo
never overwrite each other. Nodes use the partition properties ``repo_key``/``tree_id`` (never
``group_id``), so Graphiti's flushes, deletes and community clustering never touch code.

Embeddings are not cached separately: before calling the embedder, a sync looks for any existing
:CodeChunk with the same ``(embedding_model, embedding_dim, content_sha256)`` (indexed on
``content_sha256``) and copies its vector, so identical chunks in other checkouts are never
embedded twice and deleting chunks is the only cleanup there is.

Concurrency (one process): a per-pair asyncio lock serialises syncs of the same checkout;
embedding and Neo4j work happen first, then the manifest is written in one short SQLite
transaction on a worker thread, so no SQLite write lock is ever held across an await and the
event loop never waits on SQLite. The root hash, file count and pending-embedding count of a pair
are cached in ``code_trees`` and recomputed only when a sync changed the manifest.
"""

from __future__ import annotations

import asyncio
import contextlib
import fnmatch
import hashlib
import logging
import posixpath
import re
import time
import unicodedata
from collections.abc import Iterator
from typing import Any

from sqlalchemy import and_, delete, func, not_, select, update
from sqlalchemy.dialects.sqlite import insert as sqlite_insert

from app.config import settings
from app.models.database import (
    DBCodeFile, DBCodeTree, DBProject, DBSchemaMark, SessionLocal, utcnow,
)
from app.services import code_ast, reranker
from app.services.search_words import has_tone_marks

logger = logging.getLogger(__name__)

RRF_K = 60.0
# RRF weight of the vector channel. Slightly above bm25 (1.0) so a chunk ranked equally by both
# channels' lists is ordered by semantic match first, and a top vector hit beats a top keyword
# hit whose only evidence is a shared identifier. Small enough that a chunk found by both
# channels always outranks one found by a single channel at the same rank.
VECTOR_RRF_WEIGHT = 1.15
MAX_EMBED_INPUT_CHARS = 8192
EMBED_BATCH_SIZE = 64
EMBED_TIMEOUT_SECONDS = 60.0
# One question takes a second or two. When it takes longer than this it is not waited for: an
# agent at the start of a turn is better off with what the words alone find.
QUESTION_EMBED_SECONDS = 10.0
EMBED_BATCH_MIN = 4
# How many chunks are embedded at once. An embedder on a small machine answers one batch
# after the other, so a full set of batches can outlast the timeout, and the same sync would
# fail for ever: a timeout halves it, and quick answers bring it back.
_embed_batch = EMBED_BATCH_SIZE
MAX_SEARCH_LIMIT = 20
MAX_PATH_BYTES = 1024
# Rows per Neo4j write transaction, and paths per IN list / UNWIND (SQLite allows 32766 bound
# parameters; Neo4j transactions stay small enough to keep heap use flat).
NEO4J_ROWS_PER_TX = 1000
PATHS_PER_STATEMENT = 500
DELETE_BATCH = 5000

VECTOR_INDEX = "code_chunk_vec"
FULLTEXT_INDEX = "code_chunk_fts"
FOLDED_INDEX = "code_chunk_fts_folded"
_LEGACY_MARK = "code_chunks_tree_id"

# Lower-cased base names never accepted into the index. kode's own list is a superset, so a
# file rejected here is only ever one kode was not supposed to send.
SECRET_NAME_PATTERNS = (
    ".env", ".env.*", ".envrc", ".env-sample", ".env_local", ".environment",
    "credentials", "credentials.*", ".git-credentials",
    "*.pem", "*.key", "id_rsa*", "id_ed25519*", "*.p12", "*.pfx", "*.jks", "*.keystore",
    "*.tfstate*", "*.tfvars", ".pgpass", ".htpasswd", ".netrc", ".npmrc", ".pypirc",
    "kubeconfig", "secrets.*", "*.secret", "*.secrets",
)

# Schema statements, idempotent. The chunk_id uniqueness constraint is the duplicate guard
# (composite node keys are Enterprise-only; a single-property UNIQUE constraint works in
# Community). code_chunk_tree serves every per-checkout lookup: equality on all three properties
# for one file, equality on repo_key/tree_id plus ``rel_path IS NOT NULL`` for a whole checkout.
_SCHEMA = (
    "CREATE CONSTRAINT code_chunk_id IF NOT EXISTS FOR (c:CodeChunk) REQUIRE c.chunk_id IS UNIQUE",
    "CREATE INDEX code_chunk_tree IF NOT EXISTS FOR (c:CodeChunk) ON (c.repo_key, c.tree_id, c.rel_path)",
    "CREATE INDEX code_chunk_sym IF NOT EXISTS FOR (c:CodeChunk) ON (c.repo_key, c.tree_id, c.symbol_name)",
    "CREATE INDEX code_chunk_sha IF NOT EXISTS FOR (c:CodeChunk) ON (c.content_sha256)",
    f"CREATE FULLTEXT INDEX {FULLTEXT_INDEX} IF NOT EXISTS "
    "FOR (c:CodeChunk) ON EACH [c.rel_path, c.symbol_name, c.content]",
    # For a comment in Vietnamese that is asked for without its tone marks. The properties stand
    # in another order: over the same ones Neo4j takes it for the index above and makes none. It
    # fills an existing database in the background; nobody waits for it, see search_code.
    f"CREATE FULLTEXT INDEX {FOLDED_INDEX} IF NOT EXISTS "
    "FOR (c:CodeChunk) ON EACH [c.content, c.symbol_name, c.rel_path] "
    "OPTIONS {indexConfig: {`fulltext.analyzer`: 'standard-folding'}}",
    # Indexes of the first version that no query uses any more.
    "DROP INDEX code_chunk_repo_path IF EXISTS",
    "DROP INDEX code_chunk_model_sha IF EXISTS",
)

MAX_CALLEES_PER_SYMBOL = 4
# Bump when the derivation of :CALLS/:IMPLEMENTS changes: every checkout built by an older one
# rebuilds its graph from stored chunks on its next changing sync (or POST .../relink).
# 1: bare-name :CALLS. 2: import-aware :CALLS, kode member labels matched, Go method sets.
# 4: Go :IMPLEMENTS and :IMPORTS_FILE of unchanged files go when they do not hold any more.
GRAPH_VERSION = 4
SCOPED_VECTOR_MAX_CHUNKS = 20_000
_TRIVIAL_GO_1METHOD_IFACES: frozenset[str] = frozenset({"Error", "String", "Close"})

_FILE_ANCHORS_CYPHER = """
MATCH (c:CodeChunk {repo_key: $repo_key, tree_id: $tree_id})
WHERE c.is_file_anchor = true AND c.rel_path IS NOT NULL
RETURN c.rel_path AS rel_path, c.imports AS imports, c.import_bindings AS bindings
"""

# USING INDEX SEEK pins the per-symbol lookups to code_chunk_sym seeks. Without it the planner
# may cache a plan (made while the label was small) that scans the whole code_chunk_sym index,
# every repository's chunks, once per (caller, symbol): 24M rows for one 50-file batch of a
# 9k-chunk repository, growing with every repository in the graph. Every per-row lookup in a
# write below carries the same hint.
_RELINK_EXPLICIT_IMPLEMENTS_CYPHER = """
MATCH (impl:CodeChunk {repo_key: $repo_key, tree_id: $tree_id})
WHERE impl.rel_path IS NOT NULL
  AND impl.implements IS NOT NULL AND size(impl.implements) > 0
  AND (impl.rel_path IN $changed_paths
       OR ANY(sym IN impl.implements WHERE sym IN $touched_symbols))
UNWIND impl.implements AS iface_sym
MATCH (iface:CodeChunk {repo_key: $repo_key, tree_id: $tree_id, symbol_name: iface_sym})
USING INDEX SEEK iface:CodeChunk(repo_key, tree_id, symbol_name)
WHERE iface.chunk_id <> impl.chunk_id
  AND iface.symbol_kind IN ['interface', 'trait', 'class', 'type']
  AND (impl.rel_path IN $changed_paths OR iface.rel_path IN $changed_paths)
MERGE (impl)-[:IMPLEMENTS {interface: iface_sym}]->(iface)
"""

# Every named chunk of a checkout, without content: the symbol table that :CALLS and Go
# :IMPLEMENTS resolve against (one code_chunk_tree seek per relink).
# ponytail: O(chunks of the checkout) per sync batch, ~0.1 s at 10k chunks; past ~100k, load
# only the names the batch's callers and touched symbols need.
_SYMBOL_TABLE_CYPHER = """
MATCH (c:CodeChunk {repo_key: $repo_key, tree_id: $tree_id})
WHERE c.rel_path IS NOT NULL AND c.symbol_name IS NOT NULL AND c.symbol_name <> ''
RETURN c.chunk_id AS chunk_id, c.rel_path AS rel_path, c.language AS language,
       c.symbol_name AS symbol_name, c.symbol_kind AS symbol_kind, c.receiver AS receiver,
       c.start_line AS start_line,
       CASE WHEN c.symbol_kind = 'interface' THEN c.interface_methods ELSE [] END AS methods
"""

# Chunks whose outgoing :CALLS a relink rebuilds: those of changed files, and those elsewhere
# calling a name a changed file defines (``last(split(...))`` is the called name of ``pkg.F``).
_CALLERS_CYPHER = """
MATCH (c:CodeChunk {repo_key: $repo_key, tree_id: $tree_id})
WHERE c.rel_path IS NOT NULL AND size(coalesce(c.calls, [])) > 0
  AND ($all OR c.rel_path IN $changed_paths
       OR ANY(s IN c.calls WHERE last(split(s, '.')) IN $touched_symbols))
RETURN c.chunk_id AS chunk_id, c.rel_path AS rel_path, c.language AS language,
       c.receiver AS receiver, c.calls AS calls
"""

_DROP_CALLS_CYPHER = """
UNWIND $ids AS id
MATCH (c:CodeChunk {repo_key: $repo_key, tree_id: $tree_id, chunk_id: id})
USING INDEX SEEK c:CodeChunk(chunk_id)
MATCH (c)-[r:CALLS]->()
DELETE r
"""

_RELINK_CALLS_CYPHER = """
UNWIND $edges AS edge
MATCH (caller:CodeChunk {repo_key: $repo_key, tree_id: $tree_id, chunk_id: edge.src})
USING INDEX SEEK caller:CodeChunk(chunk_id)
MATCH (callee:CodeChunk {repo_key: $repo_key, tree_id: $tree_id, chunk_id: edge.dst})
USING INDEX SEEK callee:CodeChunk(chunk_id)
MERGE (caller)-[:CALLS {symbol: edge.symbol}]->(callee)
"""

_RELINK_GO_IMPLEMENTS_CYPHER = """
UNWIND $edges AS edge
MATCH (impl:CodeChunk {repo_key: $repo_key, tree_id: $tree_id, chunk_id: edge.impl_id})
USING INDEX SEEK impl:CodeChunk(chunk_id)
MATCH (iface:CodeChunk {repo_key: $repo_key, tree_id: $tree_id, chunk_id: edge.iface_id})
USING INDEX SEEK iface:CodeChunk(chunk_id)
MERGE (impl)-[:IMPLEMENTS {interface: edge.iface_name}]->(iface)
"""

# From the types of a package whose methods changed, which can stand in another file than the type.
_DROP_IMPLEMENTS_CYPHER = _DROP_CALLS_CYPHER.replace(":CALLS", ":IMPLEMENTS")

_IMPORT_EDGES_CYPHER = """
MATCH (src:CodeChunk {repo_key: $repo_key, tree_id: $tree_id})-[:IMPORTS_FILE]->(dst:CodeChunk)
WHERE src.rel_path IS NOT NULL
RETURN DISTINCT src.rel_path AS src, dst.rel_path AS dst
"""

_DROP_IMPORTS_CYPHER = """
UNWIND $edges AS edge
MATCH (src:CodeChunk {repo_key: $repo_key, tree_id: $tree_id, rel_path: edge.src})
USING INDEX SEEK src:CodeChunk(repo_key, tree_id, rel_path)
MATCH (src)-[r:IMPORTS_FILE]->(dst:CodeChunk)
WHERE dst.rel_path = edge.dst
DELETE r
"""

_RELINK_IMPORTS_CYPHER = """
UNWIND $edges AS edge
MATCH (src:CodeChunk {repo_key: $repo_key, tree_id: $tree_id, rel_path: edge.src})
USING INDEX SEEK src:CodeChunk(repo_key, tree_id, rel_path)
WHERE src.is_file_anchor = true
MATCH (dst:CodeChunk {repo_key: $repo_key, tree_id: $tree_id, rel_path: edge.dst})
USING INDEX SEEK dst:CodeChunk(repo_key, tree_id, rel_path)
WHERE dst.is_file_anchor = true
MERGE (src)-[:IMPORTS_FILE]->(dst)
"""

# A full rebuild reads the stored chunks of a few files at a time and re-derives their graph
# metadata from the stored content, then drops the checkout's symbol edges in batches.
_STORED_CHUNKS_CYPHER = """
UNWIND $paths AS p
MATCH (c:CodeChunk {repo_key: $repo_key, tree_id: $tree_id, rel_path: p})
USING INDEX SEEK c:CodeChunk(repo_key, tree_id, rel_path)
RETURN c.chunk_id AS chunk_id, c.rel_path AS rel_path, c.language AS language,
       c.chunk_index AS chunk_index, c.symbol_name AS symbol_name, c.symbol_kind AS symbol_kind,
       c.start_line AS start_line, c.end_line AS end_line, c.content AS content,
       c.is_file_anchor AS is_file_anchor, c.imports AS imports
"""

_SET_GRAPH_FIELDS_CYPHER = """
UNWIND $rows AS row
MATCH (c:CodeChunk {repo_key: $repo_key, tree_id: $tree_id, chunk_id: row.chunk_id})
USING INDEX SEEK c:CodeChunk(chunk_id)
SET c += row
"""

_DROP_SYMBOL_EDGES_CYPHER = """
MATCH (c:CodeChunk {repo_key: $repo_key, tree_id: $tree_id})-[r:CALLS|IMPLEMENTS]->()
WHERE c.rel_path IS NOT NULL
WITH r LIMIT $batch
DELETE r
RETURN count(*) AS n
"""

_REUSE_CYPHER = """
UNWIND $shas AS sha
CALL (sha) {
  MATCH (c:CodeChunk {content_sha256: sha})
  USING INDEX SEEK c:CodeChunk(content_sha256)
  WHERE c.embedding_model = $model AND ($dim = 0 OR c.embedding_dim = $dim)
    AND c.embedding IS NOT NULL
  RETURN c.embedding AS embedding
  LIMIT 1
}
RETURN sha, embedding
"""

# One transaction: drop the old chunks of every listed file, then create the new ones.
_WRITE_CYPHER = """
CALL () {
  UNWIND $paths AS p
  MATCH (c:CodeChunk {repo_key: $repo_key, tree_id: $tree_id, rel_path: p})
  USING INDEX SEEK c:CodeChunk(repo_key, tree_id, rel_path)
  DETACH DELETE c
}
UNWIND $rows AS row
CREATE (c:CodeChunk)
SET c = row
"""

_ANY_CHUNK_CYPHER = """
MATCH (c:CodeChunk {repo_key: $repo_key, tree_id: $tree_id})
WHERE c.rel_path IS NOT NULL
RETURN c.chunk_index AS chunk_index
LIMIT 1
"""

_DELETE_TREE_CYPHER = """
MATCH (c:CodeChunk {repo_key: $repo_key, tree_id: $tree_id})
WHERE c.rel_path IS NOT NULL
WITH c LIMIT $batch
DETACH DELETE c
RETURN count(*) AS n
"""

_DELETE_REPO_CYPHER = """
MATCH (c:CodeChunk {repo_key: $repo_key})
WHERE c.tree_id IS NOT NULL AND c.rel_path IS NOT NULL
WITH c LIMIT $batch
DETACH DELETE c
RETURN count(*) AS n
"""

_DELETE_LEGACY_CYPHER = """
MATCH (c:CodeChunk)
WHERE c.tree_id IS NULL
WITH c LIMIT $batch
DETACH DELETE c
RETURN count(*) AS n
"""

_FULLTEXT_CYPHER = """
CALL db.index.fulltext.queryNodes($index, $q) YIELD node AS c, score
WHERE c.repo_key = $repo_key AND c.tree_id = $tree_id
  AND ($prefix = '' OR c.rel_path = $prefix OR c.rel_path STARTS WITH $prefix + '/')
RETURN c.rel_path AS rel_path, c.chunk_index AS chunk_index,
       c.symbol_name AS symbol_name, c.symbol_kind AS symbol_kind,
       c.signature AS signature,
       c.start_line AS start_line, c.end_line AS end_line,
       c.content AS content, score
LIMIT $limit
"""

# queryNodes cannot filter inside the index, so it oversamples and the WHERE keeps this
# checkout's chunks. When other repositories crowd out the global top-k, search_code falls back
# to _SCOPED_VECTOR_CYPHER below, which seeks only (repo_key, tree_id) via code_chunk_tree and
# computes exact cosine similarity with 100% recall for checkouts up to SCOPED_VECTOR_MAX_CHUNKS.
_VECTOR_CYPHER = f"""
CALL db.index.vector.queryNodes('{VECTOR_INDEX}', $k, $qvec) YIELD node AS c, score
WHERE c.repo_key = $repo_key AND c.tree_id = $tree_id AND c.embedding_model = $model
  AND ($prefix = '' OR c.rel_path = $prefix OR c.rel_path STARTS WITH $prefix + '/')
RETURN c.rel_path AS rel_path, c.chunk_index AS chunk_index,
       c.symbol_name AS symbol_name, c.symbol_kind AS symbol_kind,
       c.signature AS signature,
       c.start_line AS start_line, c.end_line AS end_line,
       c.content AS content, score
LIMIT $limit
"""

_SCOPED_VECTOR_CYPHER = """
MATCH (c:CodeChunk {repo_key: $repo_key, tree_id: $tree_id})
WHERE c.rel_path IS NOT NULL
  AND c.embedding IS NOT NULL
  AND c.embedding_model = $model
  AND size(c.embedding) = size($qvec)
  AND ($prefix = '' OR c.rel_path = $prefix OR c.rel_path STARTS WITH $prefix + '/')
WITH c, vector.similarity.cosine(c.embedding, $qvec) AS score
ORDER BY score DESC, c.rel_path ASC, c.start_line ASC
LIMIT $limit
RETURN c.rel_path AS rel_path, c.chunk_index AS chunk_index,
       c.symbol_name AS symbol_name, c.symbol_kind AS symbol_kind,
       c.signature AS signature,
       c.start_line AS start_line, c.end_line AS end_line,
       c.content AS content, score
"""


class SearchUnavailable(Exception):
    """Every search channel that was attempted failed; the caller should fall back to local."""


# ── Process state ─────────────────────────────────────────────────────────────────────────
# Single process by design (see README). _vector_dim is the dimension code_chunk_vec was created
# with; _embed_dim the dimension the embedder last returned (0 = not seen yet), see ask_vector_size.
_indexes_ready = False
_vector_dim = 0
_embed_dim = 0
_folded_filled = False
_locks: dict[tuple[str, str], list] = {}


@contextlib.asynccontextmanager
async def _pair_lock(repo_key: str, tree_id: str):
    """Serialise work on one checkout. Entries are removed once nobody holds or waits."""
    key = (repo_key, tree_id)
    entry = _locks.setdefault(key, [asyncio.Lock(), 0])
    entry[1] += 1
    try:
        async with entry[0]:
            yield
    finally:
        entry[1] -= 1
        if entry[1] == 0:
            _locks.pop(key, None)


def _batched(items: list, size: int) -> Iterator[list]:
    for i in range(0, len(items), size):
        yield items[i : i + size]


# ── Validation ────────────────────────────────────────────────────────────────────────────

def path_problem(rel_path: str) -> str | None:
    """Why ``rel_path`` is not an acceptable repository path, or None. Never rewrites it."""
    if not rel_path:
        return "empty path"
    try:
        size = len(rel_path.encode("utf-8"))
    except UnicodeEncodeError:
        return "invalid UTF-8"
    if size > MAX_PATH_BYTES:
        return f"path longer than {MAX_PATH_BYTES} bytes"
    if rel_path.startswith("/"):
        return "absolute path"
    if "\\" in rel_path:
        return "backslash in path"
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in rel_path):
        return "control character in path"
    if rel_path != rel_path.strip(" "):
        return "leading or trailing space"
    if ".." in rel_path.split("/"):
        return "'..' segment"
    return None


def is_secret_path(rel_path: str) -> bool:
    base = rel_path.rsplit("/", 1)[-1].lower()
    return any(fnmatch.fnmatchcase(base, pat) for pat in SECRET_NAME_PATTERNS)


def upload_problem(rel_path: str) -> str | None:
    """path_problem plus what only a new file is refused for: why a file may not be indexed. One
    that was indexed under such a name before can still be deleted, or it would stay for ever."""
    if problem := path_problem(rel_path):
        return problem
    if re.match(r"[A-Za-z]:/", rel_path):  # C:/x, on Windows
        return "absolute path"
    if any("\x80" <= ch <= "\x9f" for ch in rel_path):
        return "control character in path"
    return "secret file name" if is_secret_path(rel_path) else None


def compute_root_hash(files: dict[str, str]) -> str:
    """Canonical SHA-256 over sorted (rel_path, sha256) pairs; matches kode Go client byte-for-byte."""
    if not files:
        return ""
    h = hashlib.sha256()
    for rel_path in sorted(files.keys()):
        h.update(rel_path.encode("utf-8"))
        h.update(b"\x00")
        h.update(files[rel_path].encode("utf-8"))
        h.update(b"\n")
    return h.hexdigest()


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _spec(graphiti: Any) -> tuple[str, int]:
    """(model, dim) every chunk should be embedded with; model "" = no embedder configured."""
    if getattr(graphiti, "embedder", None) is None:
        return "", 0
    return (settings.embedder_model or "").strip(), _embed_dim


def _is_current(chunk_count: int, emb_model: str, emb_dim: int, spec: tuple[str, int]) -> bool:
    model, dim = spec
    if chunk_count == 0 or not model:
        return True
    return emb_model == model and (dim == 0 or emb_dim == dim)


# ── Neo4j schema ──────────────────────────────────────────────────────────────────────────

async def init_code_indexes(driver: Any) -> bool:
    """Create the :CodeChunk schema. On failure it is retried by the next sync or search."""
    global _indexes_ready, _vector_dim, _embed_dim
    if _indexes_ready:
        return True
    try:
        for q in _SCHEMA:
            await driver.execute_query(q)
        res = await driver.execute_query(
            f"SHOW INDEXES YIELD name, options WHERE name = '{VECTOR_INDEX}' RETURN options"
        )
        for rec in res.records:
            dims = ((rec["options"] or {}).get("indexConfig") or {}).get("vector.dimensions")
            if dims:
                _vector_dim = int(dims)
                _embed_dim = _embed_dim or _vector_dim
        if not await asyncio.to_thread(_has_mark, _LEGACY_MARK):
            # Chunks of the first version carry no tree_id and no manifest row any more.
            while (await _delete_loop(driver, _DELETE_LEGACY_CYPHER)) > 0:
                pass
            await asyncio.to_thread(_set_mark, _LEGACY_MARK)
    except Exception:
        logger.warning("Neo4j code index schema not ready; will retry on next use", exc_info=True)
        return False
    _indexes_ready = True
    return True


async def _can_ask_folded(driver: Any) -> bool:
    """Whether Neo4j has filled the folded index. It lets a search in one that it is still filling
    wait for up to 30 seconds, which in an existing database would be every search for a while."""
    global _folded_filled
    if not _folded_filled:
        try:
            res = await driver.execute_query(
                f"SHOW FULLTEXT INDEXES YIELD name, state WHERE name = '{FOLDED_INDEX}' RETURN state")
            _folded_filled = any(r["state"] == "ONLINE" for r in res.records)
        except Exception as e:
            logger.warning("The state of %s is not known: %s: %s", FOLDED_INDEX, type(e).__name__, e)
    return _folded_filled


async def ask_vector_size(graphiti: Any) -> int:
    """Learn at the start how many numbers the embedder answers with now. The index only knows how
    many they were: after EMBEDDING_DIM was changed, every checkout went on reporting in sync. The
    setting does not know it either, as many models answer with fewer, and going by it would have
    kode send all its code again after each start. An embedder that is away tells with its first
    vector. Returns the size, 0 while it is not known."""
    global _embed_dim
    if not _spec(graphiti)[0]:
        return 0
    try:
        vecs = await asyncio.wait_for(
            graphiti.embedder.create_batch(["ready?"]), timeout=QUESTION_EMBED_SECONDS)
        _embed_dim = len(vecs[0]) or _embed_dim
    except Exception as e:
        logger.warning("The embedder did not say how long its vectors are: %s: %s", type(e).__name__, e)
    return _embed_dim


async def _ensure_vector_index(driver: Any, dim: int) -> None:
    """Make code_chunk_vec match ``dim``. A dimension change drops and recreates it: chunks of
    the old dimension are then stale (see _is_current) and kode pushes them again."""
    global _vector_dim, _embed_dim
    _embed_dim = dim
    if dim == _vector_dim:
        return
    if _vector_dim:
        logger.warning(
            "Embedding dimension changed from %d to %d; recreating %s. Existing code chunks "
            "report as not embedded until kode pushes them again.", _vector_dim, dim, VECTOR_INDEX,
        )
        await driver.execute_query(f"DROP INDEX {VECTOR_INDEX} IF EXISTS")
    # dim is an int computed here, never client input; schema OPTIONS take literals.
    await driver.execute_query(
        f"CREATE VECTOR INDEX {VECTOR_INDEX} IF NOT EXISTS FOR (c:CodeChunk) ON c.embedding "
        f"OPTIONS {{indexConfig: {{`vector.dimensions`: {int(dim)}, "
        "`vector.similarity_function`: 'cosine'}}"
    )
    _vector_dim = dim


async def _delete_loop(driver: Any, query: str, **params: Any) -> int:
    """Run a ``... LIMIT $batch DETACH DELETE ... RETURN count(*) AS n`` query until it deletes
    nothing; returns the total. Each round is its own bounded transaction."""
    total = 0
    while True:
        res = await driver.execute_query(query, batch=DELETE_BATCH, **params)
        n = int(res.records[0].get("n") or 0) if res.records else 0
        total += n
        if n < DELETE_BATCH:
            return total


# ── SQLite (always called through asyncio.to_thread) ──────────────────────────────────────

def _has_mark(name: str) -> bool:
    with SessionLocal() as s:
        return s.get(DBSchemaMark, name) is not None


def _set_mark(name: str) -> None:
    with SessionLocal.begin() as s:
        s.merge(DBSchemaMark(name=name))


def _pair(repo_key: str, tree_id: str):
    return and_(DBCodeFile.repo_key == repo_key, DBCodeFile.tree_id == tree_id)


def _empty_state() -> dict[str, Any]:
    return {"root_hash": "", "file_count": 0, "chunk_total": 0, "pending_files": 0}


def _state_of(t: DBCodeTree | None) -> dict[str, Any]:
    if t is None:
        return _empty_state()
    return {"root_hash": t.root_hash, "file_count": t.file_count,
            "chunk_total": t.chunk_total, "pending_files": t.pending_files}


def _load_rows(repo_key: str, tree_id: str, paths: list[str]) -> dict[str, tuple]:
    if not paths:
        return {}
    with SessionLocal() as s:
        rows = s.execute(
            select(DBCodeFile.rel_path, DBCodeFile.sha256, DBCodeFile.chunk_count,
                   DBCodeFile.embedding_model, DBCodeFile.embedding_dim)
            .where(_pair(repo_key, tree_id), DBCodeFile.rel_path.in_(paths))
        ).all()
    return {r[0]: tuple(r[1:]) for r in rows}


def _recompute(s, repo_key: str, tree_id: str, spec: tuple[str, int]) -> dict[str, Any]:
    """Rebuild the pair's cached summary from its manifest. Only after the manifest changed."""
    rows = s.execute(
        select(DBCodeFile.rel_path, DBCodeFile.sha256, DBCodeFile.chunk_count,
               DBCodeFile.embedding_model, DBCodeFile.embedding_dim)
        .where(_pair(repo_key, tree_id))
    ).all()
    if not rows:
        s.execute(delete(DBCodeTree).where(DBCodeTree.repo_key == repo_key,
                                           DBCodeTree.tree_id == tree_id))
        return _empty_state()
    state = {
        "root_hash": compute_root_hash({r[0]: r[1] for r in rows}),
        "file_count": len(rows),
        "chunk_total": sum(r[2] for r in rows),
        "pending_files": sum(1 for r in rows if not _is_current(r[2], r[3], r[4], spec)),
    }
    stmt = sqlite_insert(DBCodeTree).values(
        repo_key=repo_key, tree_id=tree_id, pending_model=spec[0], pending_dim=spec[1],
        updated_at=utcnow(), **state,
    )
    s.execute(stmt.on_conflict_do_update(
        index_elements=["repo_key", "tree_id"],
        set_={k: stmt.excluded[k] for k in (*state, "pending_model", "pending_dim", "updated_at")},
    ))
    return state


def _commit_manifest(
    repo_key: str, tree_id: str, upserts: list[dict], deletes: list[str], spec: tuple[str, int]
) -> dict[str, Any]:
    """Apply one sync to the manifest in a single short transaction. Its first statement is a
    write, so the transaction takes SQLite's write lock up front (waiting on busy_timeout)
    instead of failing a read-to-write upgrade.

    The checkout's ``graph_version`` drops to 0 in the same transaction until the relink that
    follows finishes, so a relink that fails or never ends (a restart) leaves the
    graph marked stale. ``graph_stale`` in the result: the edges were already stale or built by
    an older derivation before this sync."""
    # ponytail: SQLite dialect insert; the service ships with SQLite only.
    with SessionLocal.begin() as s:
        if upserts:
            # A code-only repository gets a project row (named after its key, the only name the
            # sync carries) so the dashboard can select it; an existing project is left alone.
            s.execute(sqlite_insert(DBProject).values(
                id=repo_key, name=repo_key, created_at=utcnow(),
            ).on_conflict_do_nothing(index_elements=["id"]))
            stmt = sqlite_insert(DBCodeFile)
            s.execute(
                stmt.on_conflict_do_update(
                    index_elements=["repo_key", "tree_id", "rel_path"],
                    set_={k: stmt.excluded[k] for k in (
                        "sha256", "language", "chunk_count", "embedding_model",
                        "embedding_dim", "updated_at")},
                ),
                upserts,
            )
        for part in _batched(deletes, PATHS_PER_STATEMENT):
            s.execute(
                delete(DBCodeFile)
                .where(_pair(repo_key, tree_id), DBCodeFile.rel_path.in_(part))
                .execution_options(synchronize_session=False)
            )
        before = s.execute(select(DBCodeTree.graph_version).where(
            DBCodeTree.repo_key == repo_key, DBCodeTree.tree_id == tree_id)).scalar()
        state = _recompute(s, repo_key, tree_id, spec)
        # A checkout without a summary row has no edges yet, so nothing of it is stale.
        state["graph_stale"] = before is not None and before < GRAPH_VERSION
        s.execute(update(DBCodeTree).where(
            DBCodeTree.repo_key == repo_key, DBCodeTree.tree_id == tree_id,
        ).values(graph_version=0))
        return state


def _set_graph_version(repo_key: str, tree_id: str, version: int) -> None:
    with SessionLocal.begin() as s:
        s.execute(update(DBCodeTree).where(
            DBCodeTree.repo_key == repo_key, DBCodeTree.tree_id == tree_id,
        ).values(graph_version=version))


def _read_state(repo_key: str, tree_id: str, spec: tuple[str, int]) -> dict[str, Any]:
    """Cached summary of a pair: one primary-key read. The pending count is recounted only when
    the embedding model or dimension changed since it was computed."""
    with SessionLocal() as s:
        t = s.get(DBCodeTree, (repo_key, tree_id))
    if t is None or (t.pending_model, t.pending_dim) == spec:
        return _state_of(t)
    model, dim = spec
    if model:
        ok = DBCodeFile.embedding_model == model
        if dim:
            ok = and_(ok, DBCodeFile.embedding_dim == dim)
        pending: Any = (
            select(func.count()).select_from(DBCodeFile)
            .where(_pair(repo_key, tree_id), DBCodeFile.chunk_count > 0, not_(ok))
            .scalar_subquery()
        )
    else:
        pending = 0
    with SessionLocal.begin() as s:
        s.execute(
            update(DBCodeTree)
            .where(DBCodeTree.repo_key == repo_key, DBCodeTree.tree_id == tree_id)
            .values(pending_files=pending, pending_model=model, pending_dim=dim)
        )
        return _state_of(s.get(DBCodeTree, (repo_key, tree_id)))


def _drop_rows(repo_key: str, tree_id: str | None) -> int:
    """Delete the manifest and summary of one checkout, or of every checkout of a repo."""
    with SessionLocal.begin() as s:
        fq = delete(DBCodeFile).where(DBCodeFile.repo_key == repo_key)
        tq = delete(DBCodeTree).where(DBCodeTree.repo_key == repo_key)
        if tree_id is not None:
            fq = fq.where(DBCodeFile.tree_id == tree_id)
            tq = tq.where(DBCodeTree.tree_id == tree_id)
        n = s.execute(fq.execution_options(synchronize_session=False)).rowcount
        s.execute(tq.execution_options(synchronize_session=False))
        return n


def _tree_ids(repo_key: str) -> list[str]:
    with SessionLocal() as s:
        return list(s.scalars(select(DBCodeTree.tree_id).where(DBCodeTree.repo_key == repo_key)))


def _load_manifest(repo_key: str, tree_id: str) -> dict[str, tuple]:
    with SessionLocal() as s:
        rows = s.execute(
            select(DBCodeFile.rel_path, DBCodeFile.sha256, DBCodeFile.chunk_count,
                   DBCodeFile.embedding_model, DBCodeFile.embedding_dim)
            .where(_pair(repo_key, tree_id))
        ).all()
    return {r[0]: tuple(r[1:]) for r in rows}


# ── Embeddings ────────────────────────────────────────────────────────────────────────────

async def _vectors_for(
    graphiti: Any, model: str, texts: dict[str, str]
) -> dict[str, list[float]]:
    """Vectors for content hashes: copied from existing chunks where possible, else embedded in
    batches with a timeout. A failed batch stops embedding; what is missing stays pending."""
    if not model or not texts:
        return {}
    driver = graphiti.driver
    found: dict[str, list[float]] = {}
    for part in _batched(list(texts), NEO4J_ROWS_PER_TX):
        res = await driver.execute_query(_REUSE_CYPHER, shas=part, model=model, dim=_embed_dim)
        for rec in res.records:
            if rec["embedding"]:
                found[rec["sha"]] = list(rec["embedding"])
    missing = [sha for sha in texts if sha not in found]
    # Up to CODE_EMBED_CONCURRENCY batches in flight. A failed batch stops the ones not started
    # yet; what is missing stays pending.
    sem = asyncio.Semaphore(max(1, settings.code_embed_concurrency))
    failed = False

    async def embed(part: list[str]) -> None:
        global _embed_batch
        nonlocal failed
        async with sem:
            if failed:
                return
            started = time.monotonic()
            try:
                vecs = await asyncio.wait_for(
                    graphiti.embedder.create_batch([texts[sha] for sha in part]),
                    timeout=EMBED_TIMEOUT_SECONDS,
                )
            except asyncio.TimeoutError:
                failed = True
                if len(part) > EMBED_BATCH_MIN:
                    _embed_batch = min(_embed_batch, max(EMBED_BATCH_MIN, len(part) // 2))
                logger.warning("The embedder took over %.0f s for %d chunks; the rest of this sync "
                               "stays pending, and the next one embeds %d at once",
                               EMBED_TIMEOUT_SECONDS, len(part), _embed_batch)
                return
            except Exception:
                failed = True
                logger.warning("Code chunk embedding failed; the rest of this sync stays pending",
                               exc_info=True)
                return
            if len(vecs) != len(part):
                failed = True
                logger.warning("Embedder returned %d vectors for %d inputs", len(vecs), len(part))
                return
            if time.monotonic() - started < EMBED_TIMEOUT_SECONDS / 8:
                _embed_batch = min(EMBED_BATCH_SIZE, max(_embed_batch, 2 * len(part)))
            for sha, vec in zip(part, vecs):
                if vec:
                    found[sha] = [float(x) for x in vec]

    await asyncio.gather(*(embed(part) for part in _batched(missing, _embed_batch)))
    if dim := next((len(found[sha]) for sha in missing if sha in found), 0):
        try:
            await _ensure_vector_index(driver, dim)
        except Exception:
            # Chunks are still stored with their vectors; only the vector channel of search
            # fails (503 when it is the only one) until the index exists.
            logger.warning("Could not create %s (dim %d)", VECTOR_INDEX, dim, exc_info=True)
    return found


# ── Sync / diff / search / delete ─────────────────────────────────────────────────────────

MAX_LINES = 2_000_000


def _chunk_problem(chunks: list[dict]) -> str | None:
    seen: set[int] = set()
    for c in chunks:
        if c["chunk_index"] in seen:
            return f"duplicate chunk_index {c['chunk_index']}"
        # The file is laid out line by line again, so a made-up number would take the memory.
        if max(c.get("start_line") or 1, c.get("end_line") or 1) > MAX_LINES:
            return f"a line number over {MAX_LINES}"
        seen.add(c["chunk_index"])
    return None


async def _heal_if_graph_lost(driver: Any, repo_key: str, tree_id: str, state: dict) -> dict:
    """The manifest lists chunked files but Neo4j has no chunk of the checkout (restored or wiped
    graph): forget the manifest so kode's diff re-uploads everything instead of searching an
    empty index forever. Detects a total loss only, not a partial one."""
    if state["chunk_total"] == 0:
        return state
    res = await driver.execute_query(_ANY_CHUNK_CYPHER, repo_key=repo_key, tree_id=tree_id)
    if res.records:
        return state
    logger.warning("Code index %s/%s: manifest lists %d files but Neo4j has no chunks; "
                   "resetting the manifest", repo_key, tree_id, state["file_count"])
    await asyncio.to_thread(_drop_rows, repo_key, tree_id)
    return _empty_state()


async def sync_files(
    graphiti: Any,
    repo_key: str,
    tree_id: str,
    client_root_hash: str,
    upserts: list[dict[str, Any]],
    deleted_paths: list[str],
    have_lock: bool = False,
) -> dict[str, Any]:
    """Apply file upserts and deletions for one checkout. Invalid and secret paths are skipped
    and reported in ``rejected_paths``; they never fail the batch. ``have_lock``: the caller holds
    the lock of the checkout already."""
    driver = graphiti.driver
    rejected: list[dict[str, str]] = []
    files: dict[str, dict[str, Any]] = {}
    for f in upserts:
        problem = upload_problem(f["rel_path"]) or _chunk_problem(f["chunks"])
        if problem:
            rejected.append({"rel_path": f["rel_path"], "reason": problem})
        else:
            files[f["rel_path"]] = f
    deletes: list[str] = []
    for p in dict.fromkeys(deleted_paths):
        if problem := path_problem(p):
            rejected.append({"rel_path": p, "reason": problem})
        elif p not in files:
            deletes.append(p)

    t_start = time.perf_counter()
    async with contextlib.nullcontext() if have_lock else _pair_lock(repo_key, tree_id):
        t_locked = time.perf_counter()
        await init_code_indexes(driver)
        spec = _spec(graphiti)
        existing = await asyncio.to_thread(_load_rows, repo_key, tree_id, list(files))
        todo = []
        for rel, f in files.items():
            row = existing.get(rel)
            # Same content already stored and embedded: a retried batch costs nothing.
            if row and row[0] == f["sha256"] and row[1] == len(f["chunks"]) \
                    and _is_current(row[1], row[2], row[3], spec):
                continue
            todo.append(f)

        texts: dict[str, str] = {}
        enriched_todo: list[dict[str, Any]] = []
        for f in todo:
            lang, file_imports, bindings, enriched_chunks = await asyncio.to_thread(
                code_ast.enrich_synced_file,
                f["rel_path"],
                f.get("language") or "",
                f["chunks"],
            )
            merged_imports = list(dict.fromkeys([*(f.get("imports") or []), *file_imports]))
            f_enriched = {
                **f,
                "language": lang,
                "imports": merged_imports,
                "import_bindings": bindings,
                "chunks": enriched_chunks,
            }
            for c in f_enriched["chunks"]:
                # As questions are asked: an accent apart from its letter is never found.
                c["content"] = unicodedata.normalize("NFC", c["content"])
                c["content_sha256"] = _sha256(c["content"])  # never trust the client's hash
                texts.setdefault(c["content_sha256"], c["content"][:MAX_EMBED_INPUT_CHARS])
            enriched_todo.append(f_enriched)
        t_parsed = time.perf_counter()
        vectors = await _vectors_for(graphiti, spec[0], texts)
        spec = _spec(graphiti)  # embedding may have revealed the dimension
        t_embedded = time.perf_counter()

        now = utcnow()
        manifest_rows: list[dict[str, Any]] = []
        batches: list[tuple[list[str], list[dict]]] = []
        paths: list[str] = []
        rows: list[dict[str, Any]] = []
        changed_paths: list[str] = []
        touched_symbols: set[str] = set()
        for f in enriched_todo:
            rel = f["rel_path"]
            changed_paths.append(rel)
            dims = {len(vectors[c["content_sha256"]]) for c in f["chunks"]
                    if c["content_sha256"] in vectors}
            embedded = bool(spec[0]) and len(dims) == 1 and all(
                c["content_sha256"] in vectors for c in f["chunks"])
            anchor_idx = min((c["chunk_index"] for c in f["chunks"]), default=-1)
            for c in f["chunks"]:
                if c.get("symbol_name"):
                    touched_symbols.add(c["symbol_name"])
                is_anchor = c["chunk_index"] == anchor_idx
                vec = vectors.get(c["content_sha256"])
                rows.append({
                    "chunk_id": f"{repo_key}/{tree_id}/{rel}#{c['chunk_index']}",
                    "repo_key": repo_key,
                    "tree_id": tree_id,
                    "rel_path": rel,
                    "language": f["language"],
                    "chunk_index": c["chunk_index"],
                    "symbol_name": c["symbol_name"],
                    "symbol_kind": c["symbol_kind"],
                    "receiver": c.get("receiver") or "",
                    "signature": c.get("signature") or "",
                    "calls": c.get("calls") or [],
                    "implements": c.get("implements") or [],
                    "interface_methods": c.get("interface_methods") or [],
                    "is_file_anchor": is_anchor,
                    "imports": (f.get("imports") or []) if is_anchor else [],
                    "import_bindings": (f.get("import_bindings") or []) if is_anchor else [],
                    "start_line": c["start_line"],
                    "end_line": c["end_line"],
                    "content": c["content"],
                    "content_sha256": c["content_sha256"],
                    "embedding_model": spec[0] if vec else None,
                    "embedding_dim": len(vec) if vec else None,
                    "embedding": vec,
                })
            paths.append(rel)
            manifest_rows.append({
                "repo_key": repo_key, "tree_id": tree_id, "rel_path": rel,
                "sha256": f["sha256"], "language": f["language"],
                "chunk_count": len(f["chunks"]),
                "embedding_model": spec[0] if embedded else "",
                "embedding_dim": dims.pop() if embedded else 0,
                "updated_at": now,
            })
            if len(rows) >= NEO4J_ROWS_PER_TX or len(paths) >= PATHS_PER_STATEMENT:
                batches.append((paths, rows))
                paths, rows = [], []
        if paths:
            batches.append((paths, rows))
        batches.extend((part, []) for part in _batched(deletes, PATHS_PER_STATEMENT))

        for batch_paths, batch_rows in batches:
            await driver.execute_query(
                _WRITE_CYPHER, repo_key=repo_key, tree_id=tree_id, paths=batch_paths,
                rows=batch_rows,
            )
        t_written = time.perf_counter()

        if manifest_rows or deletes:
            state = await asyncio.to_thread(
                _commit_manifest, repo_key, tree_id, manifest_rows, deletes, spec)
            t_manifest = time.perf_counter()
            # A file that is gone changes the graph too: another one is the first of its Go package now.
            changed_paths += deletes
            if state.pop("graph_stale"):
                # Edges built by an older derivation, or a relink that never finished: rebuild
                # the whole checkout's graph once from what is stored (no re-upload).
                try:
                    await _rebuild_graph(driver, repo_key, tree_id)
                except Exception:
                    logger.warning("Code graph rebuild failed for %s/%s; the next sync retries",
                                   repo_key, tree_id, exc_info=True)
            elif await _relink_graph_edges(
                driver, repo_key, tree_id, changed_paths, sorted(touched_symbols),
            ):
                await asyncio.to_thread(_set_graph_version, repo_key, tree_id, GRAPH_VERSION)
            t_end = time.perf_counter()
            logger.info(
                "code sync %s/%s: files=%d deletes=%d chunks=%d texts=%d lock_wait_ms=%d "
                "parse_ms=%d embed_ms=%d write_ms=%d manifest_ms=%d relink_ms=%d total_ms=%d",
                repo_key, tree_id, len(manifest_rows), len(deletes),
                sum(len(f["chunks"]) for f in enriched_todo), len(texts),
                (t_locked - t_start) * 1000, (t_parsed - t_locked) * 1000,
                (t_embedded - t_parsed) * 1000, (t_written - t_embedded) * 1000,
                (t_manifest - t_written) * 1000, (t_end - t_manifest) * 1000,
                (t_end - t_start) * 1000,
            )
        else:
            state = await asyncio.to_thread(_read_state, repo_key, tree_id, spec)
            state = await _heal_if_graph_lost(driver, repo_key, tree_id, state)

    return {
        "in_sync": state["root_hash"] == client_root_hash and state["pending_files"] == 0,
        "server_root_hash": state["root_hash"],
        "indexed_files": state["file_count"],
        "rejected_paths": rejected,
        "pending_embeddings": state["pending_files"],
    }


async def diff_manifest(
    graphiti: Any, repo_key: str, tree_id: str, client_files: list[dict[str, str]]
) -> dict[str, Any]:
    """Compare the client's full (rel_path, sha256) list with the checkout's manifest. Files
    stored without an embedding for the current model and dimension count as changed."""
    rejected: list[dict[str, str]] = []
    client: dict[str, str] = {}
    for entry in client_files:
        if problem := upload_problem(entry["rel_path"]):
            rejected.append({"rel_path": entry["rel_path"], "reason": problem})
        else:
            client[entry["rel_path"]] = entry["sha256"]

    async with _pair_lock(repo_key, tree_id):
        spec = _spec(graphiti)
        state = await asyncio.to_thread(_read_state, repo_key, tree_id, spec)
        await _heal_if_graph_lost(graphiti.driver, repo_key, tree_id, state)
        server = await asyncio.to_thread(_load_manifest, repo_key, tree_id)

    missing = sorted(
        rel for rel, sha in client.items()
        if (row := server.get(rel)) is None or row[0] != sha
        or not _is_current(row[1], row[2], row[3], spec)
    )
    return {
        "missing_or_changed": missing,
        "extra_on_server": sorted(rel for rel in server if rel not in client),
        "rejected_paths": rejected,
    }


def _lucene_query(query: str) -> str:
    """Word tokens joined with OR. ``\\w`` excludes every Lucene operator character, and
    lower-casing keeps AND/OR/NOT typed by the user from turning into operators."""
    words = list(dict.fromkeys(re.findall(r"\w+", unicodedata.normalize("NFC", query.lower()))))
    # A single letter says nothing beside a word, but it is all there is in a search for "x".
    tokens = [t for t in words if len(t) >= 2] or words
    return " OR ".join(tokens[:12])


async def search_code(
    graphiti: Any,
    repo_key: str,
    tree_id: str,
    query: str,
    path_prefix: str = "",
    limit: int = 8,
    include_chunk_id: bool = False,
) -> dict[str, Any]:
    """Hybrid RRF search over one checkout's chunks (full-text Lucene + vector index).

    Raises SearchUnavailable when every attempted channel failed, so the route answers 503 and
    kode falls back to its local index instead of trusting an empty result.
    """
    clean_query = query.strip()
    if not clean_query:
        raise ValueError("query must not be empty")
    limit = max(1, min(int(limit), MAX_SEARCH_LIMIT))
    prefix = path_prefix.rstrip("/")
    if prefix and (problem := path_problem(prefix)):
        raise ValueError(f"invalid path_prefix: {problem}")
    driver = graphiti.driver
    await init_code_indexes(driver)
    spec = _spec(graphiti)
    model = spec[0]
    state = await asyncio.to_thread(_read_state, repo_key, tree_id, spec)
    rerank_cap = int(settings.reranker_top_k or 20) if (settings.reranker_model or "").strip() else 0
    candidates = max(32, limit * 4, min(rerank_cap, 60))

    attempted = failed = 0
    channels: list[tuple[str, float, list[dict[str, Any]]]] = []
    lucene_q = _lucene_query(clean_query)
    if lucene_q:
        attempted += 1
        # Who types without tone marks means either; who types them does not mean "bao" for "bảo".
        # The other index stands in while Neo4j still fills the folded one, and knows the English
        # words that this one leaves out ("if", "for").
        marked = has_tone_marks(lucene_q.split())
        folded = not marked and await _can_ask_folded(driver)
        found = None
        for index in (FOLDED_INDEX, FULLTEXT_INDEX) if folded else (FULLTEXT_INDEX,):
            try:
                res = await driver.execute_query(
                    _FULLTEXT_CYPHER, index=index, q=lucene_q, repo_key=repo_key, tree_id=tree_id,
                    prefix=prefix, limit=candidates,
                )
            except Exception as e:
                logger.warning("Code full-text search in %s failed: %s: %s", index, type(e).__name__, e)
                continue
            found = [dict(r) for r in res.records]
            if found:
                break
        if found is None:
            failed += 1
        else:
            channels.append(("bm25", 1.0, found))
    if model:
        attempted += 1
        try:
            qvecs = await asyncio.wait_for(
                graphiti.embedder.create_batch([clean_query[:MAX_EMBED_INPUT_CHARS]]),
                timeout=QUESTION_EMBED_SECONDS,
            )
            qvec = [float(x) for x in qvecs[0]]
            if not qvec:  # taken for a new dimension, it would drop the index of every checkout
                raise ValueError("the embedder answered with an empty vector")
            await _ensure_vector_index(driver, len(qvec))
            res = await driver.execute_query(
                _VECTOR_CYPHER, k=min(limit * 50, 1000), qvec=qvec, repo_key=repo_key,
                tree_id=tree_id, model=model, prefix=prefix, limit=candidates,
            )
            vec_hits = [dict(r) for r in res.records]
            # Rescue multi-repo HNSW post-filter starvation via exact checkout-scoped cosine.
            expected_min = min(candidates, state["chunk_total"]) if not prefix else 1
            if (
                len(vec_hits) < expected_min
                and 0 < state["chunk_total"] <= SCOPED_VECTOR_MAX_CHUNKS
                and state["pending_files"] < max(1, state["file_count"])
            ):
                scoped_res = await driver.execute_query(
                    _SCOPED_VECTOR_CYPHER, qvec=qvec, repo_key=repo_key,
                    tree_id=tree_id, model=model, prefix=prefix, limit=candidates,
                )
                scoped_hits = [dict(r) for r in scoped_res.records]
                if len(scoped_hits) > len(vec_hits):
                    vec_hits = scoped_hits
            channels.append(("vector", VECTOR_RRF_WEIGHT, vec_hits))
        except Exception:
            failed += 1
            logger.warning("Code vector search failed", exc_info=True)
    if attempted and failed == attempted:
        raise SearchUnavailable("every search channel failed")

    fused: dict[tuple[str, int], dict[str, Any]] = {}
    for name, weight, hits in channels:
        for rank, row in enumerate(hits):
            key = (row["rel_path"], int(row["chunk_index"]))
            entry = fused.get(key)
            if entry is None:
                entry = fused[key] = {
                    "rel_path": row["rel_path"],
                    "symbol_name": row.get("symbol_name") or "",
                    "symbol_kind": row.get("symbol_kind") or "",
                    "signature": row.get("signature") or "",
                    "start_line": int(row.get("start_line") or 1),
                    "end_line": int(row.get("end_line") or 1),
                    "content": row.get("content") or "",
                    "score": 0.0,
                    "channels": [],
                }
                if include_chunk_id:
                    entry["chunk_id"] = f"{repo_key}/{tree_id}/{key[0]}#{key[1]}"
            entry["score"] += weight / (RRF_K + rank + 1.0)
            if name not in entry["channels"]:
                entry["channels"].append(name)
    ranked = sorted(fused.values(), key=lambda e: (-e["score"], e["rel_path"], e["start_line"]))
    final_hits, rerank_meta = await reranker.rerank_code_hits(clean_query, ranked, limit)
    for h in final_hits:
        h.pop("signature", None)

    return {
        "hits": final_hits,
        "indexed_files": state["file_count"],
        "server_root_hash": state["root_hash"],
        "reranked": rerank_meta["reranked"],
        "reranker": rerank_meta["reranker"],
    }


async def delete_tree(driver: Any, repo_key: str, tree_id: str) -> dict[str, int]:
    async with _pair_lock(repo_key, tree_id):
        chunks = await _delete_loop(driver, _DELETE_TREE_CYPHER, repo_key=repo_key, tree_id=tree_id)
        files = await asyncio.to_thread(_drop_rows, repo_key, tree_id)
    return {"deleted_chunks": chunks, "deleted_files": files}


async def delete_repo(driver: Any, repo_key: str) -> dict[str, int]:
    """Delete every checkout of a repo: known trees under their own lock, then a sweep for
    chunks or rows no summary row names (a sync interrupted between Neo4j and SQLite).

    A checkout whose first sync is under way has no summary row yet. Its lock is known, and waiting
    for it too is what keeps that sync from writing the index, and the project, back afterwards."""
    totals = {"deleted_chunks": 0, "deleted_files": 0}
    known = await asyncio.to_thread(_tree_ids, repo_key)
    under_way = [tree for repo, tree in _locks if repo == repo_key]
    for tree_id in dict.fromkeys([*known, *under_way]):
        for k, v in (await delete_tree(driver, repo_key, tree_id)).items():
            totals[k] += v
    totals["deleted_chunks"] += await _delete_loop(driver, _DELETE_REPO_CYPHER, repo_key=repo_key)
    totals["deleted_files"] += await asyncio.to_thread(_drop_rows, repo_key, None)
    return totals


def _iso_utc(dt: Any) -> str | None:
    if dt is None:
        return None
    s = dt.isoformat()
    return s if s.endswith("Z") or "+" in s else f"{s}Z"


def list_trees(repo_key: str | None = None) -> dict[str, Any]:
    """Return all synced code repositories and their per-checkout manifests from SQLite."""
    with SessionLocal() as db:
        stmt = select(DBCodeTree).order_by(DBCodeTree.repo_key.asc(), DBCodeTree.updated_at.desc())
        if repo_key:
            stmt = stmt.where(DBCodeTree.repo_key == repo_key)
        rows = db.execute(stmt).scalars().all()

    grouped: dict[str, dict[str, Any]] = {}
    total_files = 0
    total_chunks = 0
    total_pending = 0
    for r in rows:
        updated = _iso_utc(r.updated_at)
        tree = {
            "repo_key": r.repo_key,
            "tree_id": r.tree_id,
            "root_hash": r.root_hash or "",
            "file_count": int(r.file_count or 0),
            "chunk_total": int(r.chunk_total or 0),
            "pending_files": int(r.pending_files or 0),
            "embedding_model": r.pending_model or "",
            "embedding_dim": int(r.pending_dim or 0),
            "updated_at": updated,
        }
        repo = grouped.get(r.repo_key)
        if repo is None:
            repo = grouped[r.repo_key] = {
                "repo_key": r.repo_key,
                "tree_count": 0,
                "file_count": 0,
                "chunk_total": 0,
                "pending_files": 0,
                "updated_at": updated,
                "trees": [],
            }
        repo["trees"].append(tree)
        repo["tree_count"] += 1
        repo["file_count"] += tree["file_count"]
        repo["chunk_total"] += tree["chunk_total"]
        repo["pending_files"] += tree["pending_files"]
        if updated and (not repo["updated_at"] or updated > repo["updated_at"]):
            repo["updated_at"] = updated
        total_files += tree["file_count"]
        total_chunks += tree["chunk_total"]
        total_pending += tree["pending_files"]

    repos = sorted(
        grouped.values(),
        key=lambda item: (item["updated_at"] or "", item["repo_key"]),
        reverse=True,
    )
    return {
        "repos": repos,
        "totals": {
            "repo_count": len(repos),
            "tree_count": len(rows),
            "file_count": total_files,
            "chunk_total": total_chunks,
            "pending_files": total_pending,
        },
    }


def list_files(
    repo_key: str,
    tree_id: str,
    query: str = "",
    limit: int = 500,
    offset: int = 0,
) -> dict[str, Any]:
    """List indexed files in one checkout manifest with optional substring path/language filter."""
    clean_q = query.strip().lower()
    with SessionLocal() as db:
        tree_row = db.execute(
            select(DBCodeTree).where(DBCodeTree.repo_key == repo_key, DBCodeTree.tree_id == tree_id)
        ).scalar_one_or_none()

        conds = [DBCodeFile.repo_key == repo_key, DBCodeFile.tree_id == tree_id]
        if clean_q:
            conds.append(
                func.lower(DBCodeFile.rel_path).contains(clean_q, autoescape=True)
                | func.lower(DBCodeFile.language).contains(clean_q, autoescape=True)
            )

        total = int(db.execute(select(func.count()).select_from(DBCodeFile).where(*conds)).scalar_one() or 0)
        rows = (
            db.execute(
                select(DBCodeFile)
                .where(*conds)
                .order_by(DBCodeFile.rel_path.asc())
                .limit(limit)
                .offset(offset)
            )
            .scalars()
            .all()
        )

    return {
        "repo_key": repo_key,
        "tree_id": tree_id,
        "tree": {
            "root_hash": tree_row.root_hash if tree_row else "",
            "file_count": int(tree_row.file_count) if tree_row else 0,
            "chunk_total": int(tree_row.chunk_total) if tree_row else 0,
            "pending_files": int(tree_row.pending_files) if tree_row else 0,
            "embedding_model": tree_row.pending_model if tree_row else "",
            "embedding_dim": int(tree_row.pending_dim) if tree_row else 0,
            "updated_at": _iso_utc(tree_row.updated_at) if tree_row else None,
        },
        "total": total,
        "limit": limit,
        "offset": offset,
        "files": [
            {
                "rel_path": f.rel_path,
                "sha256": f.sha256,
                "language": f.language or "",
                "chunk_count": int(f.chunk_count or 0),
                "embedded": bool(f.embedding_model and (f.embedding_dim or 0) > 0),
                "embedding_model": f.embedding_model or "",
                "updated_at": _iso_utc(f.updated_at),
            }
            for f in rows
        ],
    }


def paths_in(repo_key: str, tree_id: str, folders: set[str]) -> list[str]:
    """Every indexed file that is directly in one of ``folders``, however many the checkout has."""
    found: list[str] = []
    with SessionLocal() as db:
        for folder in folders:
            # "0" comes behind "/": a range that the primary key answers.
            below = db.scalars(select(DBCodeFile.rel_path).where(
                _pair(repo_key, tree_id),
                DBCodeFile.rel_path > f"{folder}/", DBCodeFile.rel_path < f"{folder}0",
            ))
            found += [p for p in below if posixpath.dirname(p) == folder]
    return found


MAX_RAW_FILE_BYTES = 512 * 1024


def _trivial_iface(methods: Any) -> bool:
    """A one-method interface such as error or Stringer: almost every type satisfies it."""
    req = set(methods or [])
    return len(req) == 1 and next(iter(req)) in _TRIVIAL_GO_1METHOD_IFACES


def _go_implements_edges(
    table: list[dict[str, Any]], changed_set: set[str] | None
) -> list[dict[str, str]]:
    """Go implicit interfaces: a type implements an interface when its package's methods on it
    cover the interface's method names. ``changed_set`` None means the whole checkout; else an
    edge needs a changed side (the interface's file, or a file of the type's package)."""
    changed_dirs = None if changed_set is None else {
        posixpath.dirname(p) for p in changed_set if p.endswith(".go")}
    go_rows = sorted((r for r in table if r.get("language") == "go"),
                     key=lambda r: (r["rel_path"], r.get("start_line") or 0, r["chunk_id"]))
    ifaces = [r for r in go_rows if r.get("symbol_kind") == "interface" and r.get("methods")]
    type_chunks: dict[tuple[str, str], dict[str, Any]] = {}
    methods_by_type: dict[tuple[str, str], set[str]] = {}
    for r in go_rows:
        pkg_dir = posixpath.dirname(r["rel_path"])
        if r.get("symbol_kind") in ("struct", "type"):
            # Deterministic first-wins for duplicate type names (build-tagged files).
            type_chunks.setdefault((pkg_dir, r["symbol_name"]), r)
        elif r.get("symbol_kind") == "method" and r.get("receiver"):
            methods_by_type.setdefault((pkg_dir, code_ast.type_name(r["receiver"])), set()).add(
                code_ast.member_name(r["symbol_name"], "method"))
    edges: list[dict[str, str]] = []
    for iface in ifaces:
        req = set(iface["methods"])
        if _trivial_iface(req):
            continue
        iface_changed = changed_set is None or iface["rel_path"] in changed_set
        for (pkg_dir, _), t in type_chunks.items():
            if t["chunk_id"] == iface["chunk_id"]:
                continue
            if not (iface_changed or pkg_dir in changed_dirs or t["rel_path"] in changed_set):
                continue
            have = methods_by_type.get((pkg_dir, t["symbol_name"]))
            if have and req <= have:
                edges.append({"impl_id": t["chunk_id"], "iface_id": iface["chunk_id"],
                              "iface_name": iface["symbol_name"]})
    return edges


async def _relink_graph_edges(
    driver: Any,
    repo_key: str,
    tree_id: str,
    changed_paths: list[str],
    touched_symbols: list[str],
    full: bool = False,
) -> bool:
    """Materialise :CALLS, :IMPLEMENTS and :IMPORTS_FILE edges for ``changed_paths``, which are
    written or gone: outgoing ones, and incoming ones from untouched files whose target chunk was
    replaced by DETACH DELETE. Those between untouched files that no longer hold are dropped.
    ``full`` rebuilds every edge of the checkout (``changed_paths`` lists every file).

    :CALLS resolve in Python against the checkout's symbol table and the callers' import
    bindings (``code_ast.CallResolver``); a caller outside ``changed_paths`` that calls a name a
    changed file defines gets all its outgoing :CALLS recomputed, so batch order never changes
    the result.

    Runs inside ``_pair_lock(repo_key, tree_id)``. Returns False after logging a failure rather
    than failing ``/code/sync``, so chunk search and manifest convergence never break; the caller
    marks the checkout's graph stale so the next sync rebuilds it.
    """
    if not changed_paths:
        return True
    changed_set = set(changed_paths)
    touched = sorted({code_ast.member_name(s, "method") for s in touched_symbols if s})
    try:
        res = await driver.execute_query(_FILE_ANCHORS_CYPHER, repo_key=repo_key, tree_id=tree_id)
        anchors = {r["rel_path"]: r for r in res.records if r.get("rel_path")}
        known_paths = set(anchors)
        res = await driver.execute_query(_SYMBOL_TABLE_CYPHER, repo_key=repo_key, tree_id=tree_id)
        table = [dict(r) for r in res.records]

        # :CALLS
        res = await driver.execute_query(
            _CALLERS_CYPHER, repo_key=repo_key, tree_id=tree_id, all=full,
            changed_paths=[] if full else changed_paths, touched_symbols=[] if full else touched,
        )
        callers = [dict(r) for r in res.records]
        resolver = code_ast.CallResolver(
            table, {p: list(a.get("bindings") or []) for p, a in anchors.items()}, known_paths,
            MAX_CALLEES_PER_SYMBOL,
        )
        stale = [c["chunk_id"] for c in callers if c["rel_path"] not in changed_set]
        for part in _batched(stale, NEO4J_ROWS_PER_TX):
            await driver.execute_query(_DROP_CALLS_CYPHER, repo_key=repo_key, tree_id=tree_id,
                                       ids=part)
        call_edges = [
            {"src": c["chunk_id"], "dst": callee["chunk_id"], "symbol": ref.lstrip(".")}
            for c in callers for ref in dict.fromkeys(c["calls"] or [])
            for callee in resolver.resolve(c, ref)
        ]
        for part in _batched(call_edges, NEO4J_ROWS_PER_TX):
            await driver.execute_query(_RELINK_CALLS_CYPHER, repo_key=repo_key, tree_id=tree_id,
                                       edges=part)

        # :IMPLEMENTS, declared (TS, Python, Rust) and Go's implicit ones
        for path_batch in _batched(changed_paths, PATHS_PER_STATEMENT):
            await driver.execute_query(
                _RELINK_EXPLICIT_IMPLEMENTS_CYPHER, repo_key=repo_key, tree_id=tree_id,
                changed_paths=path_batch, touched_symbols=[] if full else touched_symbols,
            )
        if full or any(p.endswith(".go") for p in changed_paths):
            if not full:
                dirs = {posixpath.dirname(p) for p in changed_paths if p.endswith(".go")}
                types = [r["chunk_id"] for r in table if r.get("language") == "go"
                         and r.get("symbol_kind") in ("struct", "type")
                         and posixpath.dirname(r["rel_path"]) in dirs]
                for part in _batched(types, NEO4J_ROWS_PER_TX):
                    await driver.execute_query(_DROP_IMPLEMENTS_CYPHER, repo_key=repo_key,
                                               tree_id=tree_id, ids=part)
            impl_edges = _go_implements_edges(table, None if full else changed_set)
            for part in _batched(impl_edges, NEO4J_ROWS_PER_TX):
                await driver.execute_query(_RELINK_GO_IMPLEMENTS_CYPHER, repo_key=repo_key,
                                           tree_id=tree_id, edges=part)

        # :IMPORTS_FILE. All of them are compared, as a file that comes or goes also moves the
        # imports of files that did not change: that of a Go package leads to its first file.
        if len(anchors) >= 2:
            go_pkg_idx = code_ast.build_go_package_index(known_paths)
            wanted = {
                (src_path, dst_path) for src_path, a in anchors.items()
                for dst_path in code_ast.resolve_internal_imports(
                    src_path, list(a.get("imports") or []), known_paths, go_pkg_idx)
            }
            res = await driver.execute_query(_IMPORT_EDGES_CYPHER, repo_key=repo_key, tree_id=tree_id)
            there = {(r["src"], r["dst"]) for r in res.records}
            for query, pairs in ((_DROP_IMPORTS_CYPHER, there - wanted),
                                 (_RELINK_IMPORTS_CYPHER, wanted - there)):
                for part in _batched([{"src": s, "dst": d} for s, d in sorted(pairs)], NEO4J_ROWS_PER_TX):
                    await driver.execute_query(query, repo_key=repo_key, tree_id=tree_id, edges=part)
        return True
    except Exception:
        logger.warning(
            "Code graph edge relinking failed for %s/%s; chunks remain searchable and the next "
            "sync rebuilds the graph", repo_key, tree_id, exc_info=True,
        )
        return False


REBUILD_FILES_PER_BATCH = 100


def _stored_label(chunk: dict[str, Any]) -> dict[str, str]:
    """The label to re-derive a stored chunk from. A dotless ``method`` label was filled in by an
    older server for a chunk kode sent unlabelled (kode labels members ``Type.method``), at
    times from a tree broken by redacted text, so it is dropped and filled in again."""
    name, kind = chunk.get("symbol_name") or "", chunk.get("symbol_kind") or ""
    if kind == "method" and "." not in name:
        return {"symbol_name": "", "symbol_kind": ""}
    return {"symbol_name": name, "symbol_kind": kind}


async def _rederive_graph_fields(driver: Any, repo_key: str, tree_id: str, paths: list[str]) -> int:
    """Re-run the AST enrichment of a sync over the chunks stored for ``paths``, from their
    stored content, and write the derived fields back. Brings chunks stored by an older version
    (bare-name calls, kode's ``Type.method`` labels unmatched, no import bindings) up to date
    without the client uploading anything. Returns the number of chunks updated."""
    updated = 0
    for part in _batched(sorted(paths), REBUILD_FILES_PER_BATCH):
        res = await driver.execute_query(_STORED_CHUNKS_CYPHER, repo_key=repo_key,
                                         tree_id=tree_id, paths=part)
        by_file: dict[str, list[dict[str, Any]]] = {}
        for r in res.records:
            by_file.setdefault(r["rel_path"], []).append(dict(r))
        rows: list[dict[str, Any]] = []
        for rel, stored in by_file.items():
            _, imports, bindings, chunks = await asyncio.to_thread(
                code_ast.enrich_synced_file, rel, stored[0].get("language") or "",
                [{"chunk_index": c["chunk_index"], **_stored_label(c), "start_line": c["start_line"],
                  "end_line": c["end_line"], "content": c.get("content") or ""} for c in stored],
            )
            for c, src in zip(chunks, stored):
                row = {
                    "chunk_id": src["chunk_id"], "symbol_name": c["symbol_name"],
                    "symbol_kind": c["symbol_kind"], "receiver": c["receiver"],
                    "signature": c["signature"], "calls": c["calls"],
                    "implements": c["implements"], "interface_methods": c["interface_methods"],
                }
                if src.get("is_file_anchor"):
                    # Imports a client sent are kept; the parsed ones are re-derived.
                    row["imports"] = list(dict.fromkeys([*(src.get("imports") or []), *imports]))
                    row["import_bindings"] = bindings
                rows.append(row)
        for row_batch in _batched(rows, NEO4J_ROWS_PER_TX):
            await driver.execute_query(_SET_GRAPH_FIELDS_CYPHER, repo_key=repo_key,
                                       tree_id=tree_id, rows=row_batch)
        updated += len(rows)
    return updated


async def _rebuild_graph(driver: Any, repo_key: str, tree_id: str) -> dict[str, Any]:
    """Re-derive every chunk's graph fields from stored content and rebuild the checkout's
    :CALLS and :IMPLEMENTS edges, and set its :IMPORTS_FILE right. Holds no lock itself."""
    paths = sorted((await asyncio.to_thread(_load_manifest, repo_key, tree_id)).keys())
    chunks = await _rederive_graph_fields(driver, repo_key, tree_id, paths)
    dropped = await _delete_loop(driver, _DROP_SYMBOL_EDGES_CYPHER, repo_key=repo_key,
                                 tree_id=tree_id)
    ok = await _relink_graph_edges(driver, repo_key, tree_id, paths, [], full=True)
    await asyncio.to_thread(_set_graph_version, repo_key, tree_id, GRAPH_VERSION if ok else 0)
    return {"files": len(paths), "chunks": chunks, "dropped_edges": dropped, "relinked": ok}


async def relink_tree(driver: Any, repo_key: str, tree_id: str) -> dict[str, Any]:
    """Rebuild one checkout's code graph from what Neo4j already stores (no client upload, no
    embedding). Served by ``POST /code/{repo_key}/{tree_id}/relink``."""
    async with _pair_lock(repo_key, tree_id):
        await init_code_indexes(driver)
        return await _rebuild_graph(driver, repo_key, tree_id)


def _prepare_raw_files(
    files: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], dict[str, str], list[dict[str, str]]]:
    """Validate, AST-chunk, and hash raw source files on a worker thread."""
    rejected: list[dict[str, str]] = []
    upserts: list[dict[str, Any]] = []
    sha_map: dict[str, str] = {}
    seen_paths: set[str] = set()

    for entry in files:
        rel_path = entry.get("rel_path") or ""
        if rel_path in seen_paths:
            rejected.append({"rel_path": rel_path, "reason": "duplicate path in batch"})
            continue
        if problem := upload_problem(rel_path):
            rejected.append({"rel_path": rel_path, "reason": problem})
            continue
        content = entry.get("content")
        if not isinstance(content, str):
            rejected.append({"rel_path": rel_path, "reason": "missing text content"})
            continue
        raw_bytes = content.encode("utf-8", "surrogatepass")
        if len(raw_bytes) > MAX_RAW_FILE_BYTES:
            rejected.append({
                "rel_path": rel_path,
                "reason": f"file larger than {MAX_RAW_FILE_BYTES} bytes",
            })
            continue
        if "\x00" in content[:8192]:
            rejected.append({"rel_path": rel_path, "reason": "binary content"})
            continue

        seen_paths.add(rel_path)
        file_sha = hashlib.sha256(raw_bytes).hexdigest()
        parsed = code_ast.parse_file_ast(rel_path, content, entry.get("language") or "")
        upserts.append({
            "rel_path": rel_path,
            "sha256": file_sha,
            "language": parsed.language,
            "imports": parsed.imports,
            "chunks": [
                {
                    "chunk_index": c.chunk_index,
                    "symbol_name": c.symbol_name,
                    "symbol_kind": c.symbol_kind,
                    "receiver": c.receiver,
                    "signature": c.signature,
                    "calls": c.calls,
                    "implements": c.implements,
                    "interface_methods": c.interface_methods,
                    "start_line": c.start_line,
                    "end_line": c.end_line,
                    "content": c.content,
                }
                for c in parsed.chunks
            ],
        })
        sha_map[rel_path] = file_sha

    return upserts, sha_map, rejected


async def index_raw_files(
    graphiti: Any,
    repo_key: str,
    tree_id: str,
    files: list[dict[str, Any]],
    deleted_paths: list[str] | None = None,
    replace_all: bool = False,
) -> dict[str, Any]:
    """Server-side AST chunking + indexing for callers without ``kode`` CLI (Web UI, scripts).

    All of it under the lock of the checkout: a sync that got in between would be missing from what
    the answer calls in sync, and ``replace_all`` would leave its files there."""
    async with _pair_lock(repo_key, tree_id):
        upserts, batch_shas, pre_rejected = await asyncio.to_thread(_prepare_raw_files, files)
        existing = await asyncio.to_thread(_load_manifest, repo_key, tree_id)
        explicit_deletes = list(deleted_paths or [])
        if replace_all:
            # A file that was sent and refused, as it is too large now, is still there: what is known
            # of it stays. One whose name may not be indexed any more goes.
            sent = {f.get("rel_path") for f in files}
            explicit_deletes += [rel for rel in existing if rel not in sent or upload_problem(rel)]
        gone = set(explicit_deletes)
        merged_shas = {**{rel: row[0] for rel, row in existing.items() if rel not in gone}, **batch_shas}

        result = await sync_files(
            graphiti=graphiti,
            repo_key=repo_key,
            tree_id=tree_id,
            client_root_hash=compute_root_hash(merged_shas),
            upserts=upserts,
            deleted_paths=explicit_deletes,
            have_lock=True,
        )
    if pre_rejected:
        result["rejected_paths"] = [*pre_rejected, *result["rejected_paths"]]
    return result
