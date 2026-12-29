"""Code Graph traversal (:CALLS, :IMPORTS_FILE) and query-time Memory <-> Code cross-linking.

All structural code edges stay strictly scoped to ``(repo_key, tree_id)``. Cross-links between
code symbols/files and Graphiti temporal facts are resolved dynamically at read time against the
project's ``group_ids`` (``project_id == repo_key``) so file edits never leave broken edges.
"""

from __future__ import annotations

import asyncio
import logging
import posixpath
import re
from typing import Any

from app.groups import project_of, resolve_group_ids
from app.services import code_index

logger = logging.getLogger(__name__)

MAX_INSPECT_LIMIT = 12
MAX_NEIGHBOR_LIMIT = 25
MAX_GRAPH_NODES = 400

_EXACT_DEFINITIONS_CYPHER = """
MATCH (c:CodeChunk {repo_key: $repo_key, tree_id: $tree_id})
WHERE (c.symbol_name = $symbol OR c.rel_path = $symbol)
  AND ($prefix = '' OR c.rel_path = $prefix OR c.rel_path STARTS WITH $prefix + '/')
RETURN c.chunk_id AS chunk_id, c.rel_path AS rel_path, c.language AS language,
       c.chunk_index AS chunk_index, c.symbol_name AS symbol_name, c.symbol_kind AS symbol_kind,
       c.receiver AS receiver, c.signature AS signature,
       c.start_line AS start_line, c.end_line AS end_line, c.content AS content
ORDER BY CASE WHEN c.symbol_name = $symbol THEN 0 ELSE 1 END, c.rel_path ASC, c.start_line ASC
LIMIT $limit
"""

_FUZZY_DEFINITIONS_CYPHER = """
MATCH (c:CodeChunk {repo_key: $repo_key, tree_id: $tree_id})
WHERE c.rel_path IS NOT NULL
  AND ($prefix = '' OR c.rel_path = $prefix OR c.rel_path STARTS WITH $prefix + '/')
  AND (
    (c.symbol_name IS NOT NULL AND toLower(c.symbol_name) CONTAINS $needle)
    OR toLower(c.rel_path) ENDS WITH $needle
  )
RETURN c.chunk_id AS chunk_id, c.rel_path AS rel_path, c.language AS language,
       c.chunk_index AS chunk_index, c.symbol_name AS symbol_name, c.symbol_kind AS symbol_kind,
       c.receiver AS receiver, c.signature AS signature,
       c.start_line AS start_line, c.end_line AS end_line, c.content AS content
ORDER BY CASE WHEN toLower(c.symbol_name) = $needle THEN 0 ELSE 1 END,
         c.rel_path ASC, c.start_line ASC
LIMIT $limit
"""

_CALLERS_CYPHER = """
MATCH (caller:CodeChunk {repo_key: $repo_key, tree_id: $tree_id})-[r:CALLS]->(target:CodeChunk {repo_key: $repo_key, tree_id: $tree_id})
WHERE target.chunk_id IN $chunk_ids AND caller.chunk_id <> target.chunk_id
RETURN DISTINCT caller.chunk_id AS chunk_id, caller.rel_path AS rel_path,
       caller.symbol_name AS symbol_name, caller.symbol_kind AS symbol_kind,
       caller.receiver AS receiver, caller.signature AS signature,
       caller.start_line AS start_line, caller.end_line AS end_line,
       r.symbol AS called_symbol
ORDER BY caller.rel_path ASC, caller.start_line ASC
LIMIT $limit
"""

_CALLEES_CYPHER = """
MATCH (source:CodeChunk {repo_key: $repo_key, tree_id: $tree_id})-[r:CALLS]->(callee:CodeChunk {repo_key: $repo_key, tree_id: $tree_id})
WHERE source.chunk_id IN $chunk_ids AND callee.chunk_id <> source.chunk_id
RETURN DISTINCT callee.chunk_id AS chunk_id, callee.rel_path AS rel_path,
       callee.symbol_name AS symbol_name, callee.symbol_kind AS symbol_kind,
       callee.receiver AS receiver, callee.signature AS signature,
       callee.start_line AS start_line, callee.end_line AS end_line,
       r.symbol AS called_symbol
ORDER BY callee.rel_path ASC, callee.start_line ASC
LIMIT $limit
"""

_IMPLEMENTS_CYPHER = """
MATCH (source:CodeChunk {repo_key: $repo_key, tree_id: $tree_id})-[r:IMPLEMENTS]->(iface:CodeChunk {repo_key: $repo_key, tree_id: $tree_id})
WHERE source.chunk_id IN $chunk_ids AND iface.chunk_id <> source.chunk_id
RETURN DISTINCT iface.chunk_id AS chunk_id, iface.rel_path AS rel_path,
       iface.symbol_name AS symbol_name, iface.symbol_kind AS symbol_kind,
       iface.signature AS signature, iface.start_line AS start_line,
       iface.end_line AS end_line, r.interface AS interface_name
ORDER BY iface.rel_path ASC, iface.start_line ASC
LIMIT $limit
"""

_IMPLEMENTED_BY_CYPHER = """
MATCH (impl:CodeChunk {repo_key: $repo_key, tree_id: $tree_id})-[r:IMPLEMENTS]->(target:CodeChunk {repo_key: $repo_key, tree_id: $tree_id})
WHERE target.chunk_id IN $chunk_ids AND impl.chunk_id <> target.chunk_id
RETURN DISTINCT impl.chunk_id AS chunk_id, impl.rel_path AS rel_path,
       impl.symbol_name AS symbol_name, impl.symbol_kind AS symbol_kind,
       impl.signature AS signature, impl.start_line AS start_line,
       impl.end_line AS end_line, r.interface AS interface_name
ORDER BY impl.rel_path ASC, impl.start_line ASC
LIMIT $limit
"""

_BATCH_NEIGHBORS_CYPHER = """
UNWIND $chunk_ids AS cid
MATCH (c:CodeChunk {repo_key: $repo_key, tree_id: $tree_id, chunk_id: cid})
OPTIONAL MATCH (caller:CodeChunk {repo_key: $repo_key, tree_id: $tree_id})-[:CALLS]->(c)
OPTIONAL MATCH (c)-[:CALLS]->(callee:CodeChunk {repo_key: $repo_key, tree_id: $tree_id})
RETURN cid AS chunk_id,
       c.signature AS signature,
       c.receiver AS receiver,
       collect(DISTINCT CASE WHEN caller IS NOT NULL THEN {
         rel_path: caller.rel_path, symbol_name: caller.symbol_name,
         signature: caller.signature, start_line: caller.start_line
       } END) AS callers,
       collect(DISTINCT CASE WHEN callee IS NOT NULL THEN {
         rel_path: callee.rel_path, symbol_name: callee.symbol_name,
         signature: callee.signature, start_line: callee.start_line
       } END) AS callees
"""

_SYMBOLS_BY_NAMES_CYPHER = """
UNWIND $names AS sym
MATCH (c:CodeChunk {repo_key: $repo_key, tree_id: $tree_id, symbol_name: sym})
RETURN c.chunk_id AS chunk_id, c.rel_path AS rel_path, c.symbol_name AS symbol_name,
       c.symbol_kind AS symbol_kind, c.receiver AS receiver, c.signature AS signature,
       c.start_line AS start_line, c.end_line AS end_line, c.content AS content
ORDER BY c.rel_path ASC, c.start_line ASC
LIMIT $limit
"""

# $paths are the files of the definitions and, for Go, the rest of their packages. The two directions
# are asked apart, and what $defs import themselves comes first: in a large package the imports of
# its other files filled the answer, and it said that nothing imports the package.
_IMPORTS_CYPHER = """
MATCH (src:CodeChunk {repo_key: $repo_key, tree_id: $tree_id})-[:IMPORTS_FILE]->(dst:CodeChunk {repo_key: $repo_key, tree_id: $tree_id})
WHERE src.is_file_anchor = true AND dst.is_file_anchor = true
  AND src.rel_path IN $paths AND NOT dst.rel_path IN $paths
RETURN dst.rel_path AS rel_path, min(CASE WHEN src.rel_path IN $defs THEN 0 ELSE 1 END) AS away
ORDER BY away ASC, rel_path ASC
LIMIT $limit
"""

_IMPORTED_BY_CYPHER = """
MATCH (src:CodeChunk {repo_key: $repo_key, tree_id: $tree_id})-[:IMPORTS_FILE]->(dst:CodeChunk {repo_key: $repo_key, tree_id: $tree_id})
WHERE src.is_file_anchor = true AND dst.is_file_anchor = true
  AND dst.rel_path IN $paths AND NOT src.rel_path IN $paths
RETURN DISTINCT src.rel_path AS rel_path
ORDER BY rel_path ASC
LIMIT $limit
"""

# CONTAINS is only the cheap prefilter; find_related_facts keeps a fact when a needle occurs as
# a whole identifier or path in it (so "Wrap" never matches "wrappers").
_RELATED_FACTS_CYPHER = """
MATCH (src:Entity)-[e:RELATES_TO]->(dst:Entity)
WHERE e.group_id IN $group_ids
  AND src.group_id IN $group_ids
  AND dst.group_id IN $group_ids
  AND ANY(n IN $needles WHERE
    toLower(e.fact) CONTAINS n
    OR toLower(src.name) CONTAINS n
    OR toLower(dst.name) CONTAINS n
  )
RETURN DISTINCT e.uuid AS uuid, e.group_id AS group_id, e.name AS name, e.fact AS fact,
       src.name AS source_name, dst.name AS target_name,
       e.valid_at AS valid_at, e.invalid_at AS invalid_at, e.expired_at AS expired_at,
       e.created_at AS created_at
ORDER BY CASE WHEN e.expired_at IS NULL AND e.invalid_at IS NULL THEN 0 ELSE 1 END,
         e.created_at DESC
LIMIT $limit
"""

_CHECKOUT_FILE_NODES_CYPHER = """
MATCH (c:CodeChunk {repo_key: $repo_key, tree_id: $tree_id})
WHERE c.is_file_anchor = true AND c.rel_path IS NOT NULL
  AND ($prefix = '' OR c.rel_path = $prefix OR c.rel_path STARTS WITH $prefix + '/')
RETURN c.rel_path AS rel_path, c.language AS language
ORDER BY c.rel_path ASC
LIMIT $limit
"""

_CHECKOUT_FILE_IMPORTS_CYPHER = """
MATCH (src:CodeChunk {repo_key: $repo_key, tree_id: $tree_id})-[:IMPORTS_FILE]->(dst:CodeChunk {repo_key: $repo_key, tree_id: $tree_id})
WHERE src.is_file_anchor = true AND dst.is_file_anchor = true
  AND src.rel_path IN $paths AND dst.rel_path IN $paths
RETURN DISTINCT src.rel_path AS source, dst.rel_path AS target
"""

_CHECKOUT_CROSS_FILE_CALLS_CYPHER = """
MATCH (src:CodeChunk {repo_key: $repo_key, tree_id: $tree_id})-[:CALLS]->(dst:CodeChunk {repo_key: $repo_key, tree_id: $tree_id})
WHERE src.rel_path <> dst.rel_path
  AND src.rel_path IN $paths AND dst.rel_path IN $paths
RETURN src.rel_path AS source, dst.rel_path AS target, count(*) AS weight
"""

_CHECKOUT_SYMBOL_EDGES_CYPHER = """
MATCH (src:CodeChunk {repo_key: $repo_key, tree_id: $tree_id})-[r:CALLS|IMPLEMENTS]->(dst:CodeChunk {repo_key: $repo_key, tree_id: $tree_id})
WHERE src.rel_path IS NOT NULL AND dst.rel_path IS NOT NULL AND src.chunk_id <> dst.chunk_id
  AND ($prefix = ''
       OR src.rel_path = $prefix OR src.rel_path STARTS WITH $prefix + '/'
       OR dst.rel_path = $prefix OR dst.rel_path STARTS WITH $prefix + '/')
RETURN src.chunk_id AS src_id, src.rel_path AS src_path, src.symbol_name AS src_name,
       src.symbol_kind AS src_kind, src.signature AS src_sig, src.start_line AS src_line,
       dst.chunk_id AS dst_id, dst.rel_path AS dst_path, dst.symbol_name AS dst_name,
       dst.symbol_kind AS dst_kind, dst.signature AS dst_sig, dst.start_line AS dst_line,
       type(r) AS rel_type, coalesce(r.symbol, r.interface, type(r)) AS symbol
LIMIT $edge_limit
"""

_CHECKOUT_SYMBOL_NODES_CYPHER = """
MATCH (c:CodeChunk {repo_key: $repo_key, tree_id: $tree_id})
WHERE c.rel_path IS NOT NULL AND c.symbol_name IS NOT NULL AND c.symbol_name <> ''
  AND ($prefix = '' OR c.rel_path = $prefix OR c.rel_path STARTS WITH $prefix + '/')
RETURN c.chunk_id AS chunk_id, c.rel_path AS rel_path, c.symbol_name AS symbol_name,
       c.symbol_kind AS symbol_kind, c.signature AS signature, c.start_line AS start_line
ORDER BY c.rel_path ASC, c.start_line ASC
LIMIT $limit
"""


def _iso(v: Any) -> str | None:
    if v is None:
        return None
    return v.isoformat() if hasattr(v, "isoformat") else str(v)


def _format_neighbor_ref(row: dict[str, Any]) -> str:
    rel = row.get("rel_path") or ""
    line = int(row.get("start_line") or 1)
    sym = (row.get("symbol_name") or "").strip()
    sig = (row.get("signature") or "").strip()
    label = sig or sym or "<top-level>"
    return f"{rel}:{line} ({label})"


def extract_code_identifiers(texts: list[str], max_items: int = 6) -> list[str]:
    """Extract likely code identifiers (CamelCase, snake_case, or filenames) from entity names."""
    out: list[str] = []
    seen: set[str] = set()
    for text in texts:
        for tok in re.findall(r"[A-Za-z_][A-Za-z0-9_./-]{2,80}", text or ""):
            base = tok.rsplit("/", 1)[-1]
            is_code_like = (
                "_" in base
                or "." in base
                or (any(c.isupper() for c in base[1:]) and any(c.islower() for c in base))
            )
            clean = base.split(".", 1)[0] if "." in base and not base.endswith((".go", ".py", ".ts", ".tsx", ".rs", ".js")) else base
            if is_code_like and len(clean) >= 3 and clean not in seen:
                seen.add(clean)
                out.append(clean)
                if len(out) >= max_items:
                    return out
    return out


# Characters that continue an identifier or a path: a needle must not touch one on either side.
_WORD = r"A-Za-z0-9_"


def _needle_pattern(needle: str) -> re.Pattern[str]:
    """Whole-identifier match. A bare identifier (``Wrap``) is case-sensitive, as code is; a
    qualified one (``sandbox.Wrap``, ``internal/sandbox``, ``seatbelt_darwin.go``) is not."""
    qualified = any(ch in needle for ch in "./")
    before = rf"(?<![{_WORD}.-])" if qualified else rf"(?<![{_WORD}])"
    return re.compile(before + re.escape(needle) + rf"(?![{_WORD}/-])",
                      re.IGNORECASE if qualified else 0)


def code_needles(symbol_name: str, rel_path: str = "", receiver: str = "") -> list[str]:
    """Names a memory fact may use for a symbol: its bare name, its qualified forms (Go package
    or module ``pkg.Name``, ``Type.method``) and its file. kode labels Go members
    ``*Type.method``; the bare name is the part after the dot."""
    name = (symbol_name or "").strip().lstrip("*&")
    bare = name.rsplit(".", 1)[-1]
    out = [bare, name] if name else []
    if receiver:
        out.append(f"{receiver}.{bare}")
    if rel_path:
        stem = posixpath.basename(rel_path).rsplit(".", 1)[0]
        pkg = posixpath.basename(posixpath.dirname(rel_path)) if rel_path.endswith(".go") else stem
        if bare and pkg:
            out.append(f"{pkg}.{bare}")
        out += [rel_path, posixpath.basename(rel_path)]
    return list(dict.fromkeys(n for n in out if len(n) >= 3))


async def find_related_facts(
    graphiti: Any,
    project_id: str,
    needles: list[str],
    limit: int = 8,
) -> list[dict[str, Any]]:
    """Query Graphiti's Neo4j RELATES_TO edges for active or historical facts mentioning any needle
    as a whole identifier or path. Facts naming a qualified needle (``sandbox.Wrap``, a file
    path) rank above facts naming only the bare one.

    Costs zero LLM/embedder tokens and enforces ``project_of(group_id) == project_id``.
    """
    clean = list(dict.fromkeys(n.strip() for n in needles if n and len(n.strip()) >= 3))[:24]
    if not clean or getattr(graphiti, "driver", None) is None:
        return []
    bounded = max(1, min(int(limit), 20))
    try:
        group_ids = await resolve_group_ids(project_id, None)
        res = await graphiti.driver.execute_query(
            _RELATED_FACTS_CYPHER,
            group_ids=group_ids,
            needles=sorted({n.lower() for n in clean}),
            # The prefilter also admits substring hits ("wrappers"); oversample so the ones that
            # survive the whole-word check still fill the answer.
            limit=bounded * 5,
        )
    except Exception:
        logger.warning("Related memory facts lookup failed for %s", project_id, exc_info=True)
        return []

    patterns = [(_needle_pattern(n), any(ch in n for ch in "./")) for n in clean]
    ranked: list[tuple[bool, bool, int, dict[str, Any]]] = []
    for pos, rec in enumerate(res.records):
        gid = rec.get("group_id") or ""
        if project_of(gid) != project_id:
            continue
        hay = "\n".join((rec.get("fact") or "", rec.get("source_name") or "",
                         rec.get("target_name") or ""))
        hits = [qualified for pat, qualified in patterns if pat.search(hay)]
        if not hits:
            continue
        expired = _iso(rec.get("expired_at"))
        invalid = _iso(rec.get("invalid_at"))
        ranked.append((expired is not None or invalid is not None, not any(hits), pos, {
            "uuid": rec.get("uuid") or "",
            "name": rec.get("name") or "",
            "fact": rec.get("fact") or "",
            "source": rec.get("source_name") or "",
            "target": rec.get("target_name") or "",
            "valid_at": _iso(rec.get("valid_at")),
            "invalid_at": invalid,
            "expired_at": expired,
            "active": expired is None and invalid is None,
        }))
    # Active facts first, then facts naming a qualified needle, then newest first.
    ranked.sort(key=lambda t: t[:3])
    return [t[3] for t in ranked[:bounded]]


async def inspect_symbol(
    graphiti: Any,
    repo_key: str,
    tree_id: str,
    symbol: str,
    path_prefix: str = "",
    include_memory: bool = True,
    limit: int = 6,
) -> dict[str, Any]:
    """Locate symbol/file definitions and traverse 1-hop callers, callees, imports, and facts."""
    clean_sym = (symbol or "").strip()
    if not clean_sym:
        raise ValueError("symbol must not be empty")
    prefix = (path_prefix or "").strip().rstrip("/")
    if prefix and (problem := code_index.path_problem(prefix)):
        raise ValueError(f"invalid path_prefix: {problem}")

    bounded = max(1, min(int(limit), MAX_INSPECT_LIMIT))
    driver = graphiti.driver
    await code_index.init_code_indexes(driver)

    res = await driver.execute_query(
        _EXACT_DEFINITIONS_CYPHER,
        repo_key=repo_key,
        tree_id=tree_id,
        symbol=clean_sym,
        prefix=prefix,
        limit=bounded,
    )
    defs = [dict(r) for r in res.records]
    if not defs:
        res = await driver.execute_query(
            _FUZZY_DEFINITIONS_CYPHER,
            repo_key=repo_key,
            tree_id=tree_id,
            needle=clean_sym.lower(),
            prefix=prefix,
            limit=bounded,
        )
        defs = [dict(r) for r in res.records]

    if not defs:
        related = (
            await find_related_facts(graphiti, repo_key, [clean_sym], limit=6)
            if include_memory else []
        )
        return {
            "repo_key": repo_key,
            "tree_id": tree_id,
            "query": clean_sym,
            "definitions": [],
            "callers": [],
            "callees": [],
            "implements": [],
            "implemented_by": [],
            "imports": [],
            "imported_by": [],
            "related_facts": related,
        }

    chunk_ids = [d["chunk_id"] for d in defs]
    def_paths = sorted({d["rel_path"] for d in defs})
    lookup_paths = set(def_paths)
    go_dirs = {
        posixpath.dirname(p)
        for p in def_paths
        if p.endswith(".go") and posixpath.dirname(p)
    }
    if go_dirs:
        lookup_paths |= {
            p for p in await asyncio.to_thread(code_index.paths_in, repo_key, tree_id, go_dirs)
            if p.endswith(".go") and not p.endswith("_test.go")
        }

    callers_res = await driver.execute_query(
        _CALLERS_CYPHER,
        repo_key=repo_key,
        tree_id=tree_id,
        chunk_ids=chunk_ids,
        limit=MAX_NEIGHBOR_LIMIT,
    )
    callees_res = await driver.execute_query(
        _CALLEES_CYPHER,
        repo_key=repo_key,
        tree_id=tree_id,
        chunk_ids=chunk_ids,
        limit=MAX_NEIGHBOR_LIMIT,
    )
    impls_res = await driver.execute_query(
        _IMPLEMENTS_CYPHER,
        repo_key=repo_key,
        tree_id=tree_id,
        chunk_ids=chunk_ids,
        limit=MAX_NEIGHBOR_LIMIT,
    )
    impl_by_res = await driver.execute_query(
        _IMPLEMENTED_BY_CYPHER,
        repo_key=repo_key,
        tree_id=tree_id,
        chunk_ids=chunk_ids,
        limit=MAX_NEIGHBOR_LIMIT,
    )
    files = {
        "repo_key": repo_key, "tree_id": tree_id, "paths": sorted(lookup_paths),
        "limit": MAX_NEIGHBOR_LIMIT * 2,
    }
    imports_res = await driver.execute_query(_IMPORTS_CYPHER, defs=def_paths, **files)
    imported_by_res = await driver.execute_query(_IMPORTED_BY_CYPHER, **files)
    imports = sorted(r["rel_path"] for r in imports_res.records)
    imported_by = sorted(r["rel_path"] for r in imported_by_res.records)

    related_facts: list[dict[str, Any]] = []
    if include_memory:
        needles = [clean_sym]
        for d in defs:
            needles += code_needles(d.get("symbol_name") or "", d["rel_path"],
                                    d.get("receiver") or "")
        related_facts = await find_related_facts(graphiti, repo_key, needles, limit=8)

    return {
        "repo_key": repo_key,
        "tree_id": tree_id,
        "query": clean_sym,
        "definitions": [
            {
                "chunk_id": d["chunk_id"],
                "rel_path": d["rel_path"],
                "language": d.get("language") or "",
                "symbol_name": d.get("symbol_name") or "",
                "symbol_kind": d.get("symbol_kind") or "",
                "receiver": d.get("receiver") or "",
                "signature": d.get("signature") or "",
                "start_line": int(d.get("start_line") or 1),
                "end_line": int(d.get("end_line") or 1),
                "content": d.get("content") or "",
            }
            for d in defs
        ],
        "callers": [
            {
                "rel_path": r["rel_path"],
                "symbol_name": r.get("symbol_name") or "",
                "symbol_kind": r.get("symbol_kind") or "",
                "receiver": r.get("receiver") or "",
                "signature": r.get("signature") or "",
                "start_line": int(r.get("start_line") or 1),
                "end_line": int(r.get("end_line") or 1),
                "called_symbol": r.get("called_symbol") or "",
            }
            for r in callers_res.records
        ],
        "callees": [
            {
                "rel_path": r["rel_path"],
                "symbol_name": r.get("symbol_name") or "",
                "symbol_kind": r.get("symbol_kind") or "",
                "receiver": r.get("receiver") or "",
                "signature": r.get("signature") or "",
                "start_line": int(r.get("start_line") or 1),
                "end_line": int(r.get("end_line") or 1),
                "called_symbol": r.get("called_symbol") or "",
            }
            for r in callees_res.records
        ],
        "implements": [
            {
                "rel_path": r["rel_path"],
                "symbol_name": r.get("symbol_name") or "",
                "symbol_kind": r.get("symbol_kind") or "",
                "signature": r.get("signature") or "",
                "start_line": int(r.get("start_line") or 1),
                "end_line": int(r.get("end_line") or 1),
            }
            for r in impls_res.records
        ],
        "implemented_by": [
            {
                "rel_path": r["rel_path"],
                "symbol_name": r.get("symbol_name") or "",
                "symbol_kind": r.get("symbol_kind") or "",
                "signature": r.get("signature") or "",
                "start_line": int(r.get("start_line") or 1),
                "end_line": int(r.get("end_line") or 1),
            }
            for r in impl_by_res.records
        ],
        "imports": imports,
        "imported_by": imported_by,
        "related_facts": related_facts,
    }


async def batch_chunk_neighbors(
    driver: Any,
    repo_key: str,
    tree_id: str,
    chunk_ids: list[str],
    max_per_side: int = 4,
) -> dict[str, dict[str, Any]]:
    """Fetch 1-line caller/callee signatures for a list of chunk_ids in one query."""
    if not chunk_ids:
        return {}
    res = await driver.execute_query(
        _BATCH_NEIGHBORS_CYPHER,
        repo_key=repo_key,
        tree_id=tree_id,
        chunk_ids=chunk_ids,
    )
    out: dict[str, dict[str, Any]] = {}
    for rec in res.records:
        cid = rec["chunk_id"]
        callers = [c for c in (rec.get("callers") or []) if c and c.get("rel_path")]
        callees = [c for c in (rec.get("callees") or []) if c and c.get("rel_path")]
        out[cid] = {
            "signature": rec.get("signature") or "",
            "receiver": rec.get("receiver") or "",
            "callers": [_format_neighbor_ref(c) for c in callers[:max_per_side]],
            "callees": [_format_neighbor_ref(c) for c in callees[:max_per_side]],
        }
    return out


async def find_symbols_by_names(
    driver: Any,
    repo_key: str,
    tree_id: str,
    names: list[str],
    limit: int = 2,
) -> list[dict[str, Any]]:
    """Exact indexed symbol lookup used to anchor memory entities to code definitions."""
    clean = [n.strip() for n in names if n and n.strip()]
    if not clean:
        return []
    res = await driver.execute_query(
        _SYMBOLS_BY_NAMES_CYPHER,
        repo_key=repo_key,
        tree_id=tree_id,
        names=clean,
        limit=max(1, min(int(limit), 6)),
    )
    return [dict(r) for r in res.records]


# Identical graph requests in flight share one run of the queries. Building a graph costs
# seconds of Neo4j time on a large checkout, a client that gives up does not stop its queries,
# and overlapping copies of the same request each ran slower than one alone (a dashboard user
# switching modes back and forth produced exactly that). Only concurrent requests share; nothing
# is cached once the run finishes.
_inflight_graphs: dict[tuple[str, str, str, str, int], asyncio.Future[dict[str, Any]]] = {}


async def get_checkout_graph(
    driver: Any,
    repo_key: str,
    tree_id: str,
    mode: str = "files",
    path_prefix: str = "",
    limit: int = 200,
) -> dict[str, Any]:
    """Return a consistent (nodes, links) subgraph of one checkout for dashboard rendering."""
    prefix = (path_prefix or "").strip().rstrip("/")
    if prefix and (problem := code_index.path_problem(prefix)):
        raise ValueError(f"invalid path_prefix: {problem}")
    bounded = max(10, min(int(limit), MAX_GRAPH_NODES))
    mode = "symbols" if mode == "symbols" else "files"
    key = (repo_key, tree_id, mode, prefix, bounded)
    run = _inflight_graphs.get(key)
    if run is None:
        run = asyncio.ensure_future(
            _build_checkout_graph(driver, repo_key, tree_id, mode, prefix, bounded))
        _inflight_graphs[key] = run

        def _finished(done: asyncio.Future[dict[str, Any]]) -> None:
            if _inflight_graphs.get(key) is done:
                del _inflight_graphs[key]
            if not done.cancelled():
                done.exception()  # retrieved, so a run every caller abandoned logs nothing

        run.add_done_callback(_finished)
    # Shielded: one caller disconnecting must not cancel the run the others are waiting on.
    return await asyncio.shield(run)


async def _build_checkout_graph(
    driver: Any, repo_key: str, tree_id: str, mode: str, prefix: str, bounded: int,
) -> dict[str, Any]:
    await code_index.init_code_indexes(driver)

    if mode == "symbols":
        edge_res = await driver.execute_query(
            _CHECKOUT_SYMBOL_EDGES_CYPHER,
            repo_key=repo_key,
            tree_id=tree_id,
            prefix=prefix,
            edge_limit=bounded * 3,
        )
        nodes_by_id: dict[str, dict[str, Any]] = {}
        links_by_pair: dict[tuple[str, str, str], dict[str, Any]] = {}
        for r in edge_res.records:
            for side in ("src", "dst"):
                nid = r[f"{side}_id"]
                if nid not in nodes_by_id and len(nodes_by_id) < bounded:
                    sym = r.get(f"{side}_name") or ""
                    rel = r[f"{side}_path"]
                    line = int(r.get(f"{side}_line") or 1)
                    nodes_by_id[nid] = {
                        "id": nid,
                        "label": sym or f"{posixpath.basename(rel)}:{line}",
                        "rel_path": rel,
                        "symbol_name": sym,
                        "symbol_kind": r.get(f"{side}_kind") or "chunk",
                        "signature": r.get(f"{side}_sig") or "",
                        "start_line": line,
                    }
            if r["src_id"] in nodes_by_id and r["dst_id"] in nodes_by_id:
                is_impl = (r.get("rel_type") or "").upper() == "IMPLEMENTS"
                kind = "implements" if is_impl else "calls"
                # A call written in two ways, u.Helper() and v.Helper(), is one link that counts
                # twice, as between files below.
                link = links_by_pair.setdefault((r["src_id"], r["dst_id"], kind), {
                    "source": r["src_id"],
                    "target": r["dst_id"],
                    "kind": kind,
                    "label": r.get("symbol") or ("IMPLEMENTS" if is_impl else "CALLS"),
                    "weight": 0,
                })
                link["weight"] += 1

        if len(nodes_by_id) < bounded:
            extra_res = await driver.execute_query(
                _CHECKOUT_SYMBOL_NODES_CYPHER,
                repo_key=repo_key,
                tree_id=tree_id,
                prefix=prefix,
                limit=bounded - len(nodes_by_id),
            )
            for r in extra_res.records:
                nid = r["chunk_id"]
                if nid not in nodes_by_id:
                    nodes_by_id[nid] = {
                        "id": nid,
                        "label": r["symbol_name"],
                        "rel_path": r["rel_path"],
                        "symbol_name": r["symbol_name"],
                        "symbol_kind": r.get("symbol_kind") or "symbol",
                        "signature": r.get("signature") or "",
                        "start_line": int(r.get("start_line") or 1),
                    }

        nodes, symbol_links = list(nodes_by_id.values()), list(links_by_pair.values())
        return {
            "repo_key": repo_key,
            "tree_id": tree_id,
            "mode": "symbols",
            "nodes": nodes,
            "links": symbol_links,
            "counts": {"node_count": len(nodes), "edge_count": len(symbol_links)},
        }

    # Default mode == "files"
    f_res = await driver.execute_query(
        _CHECKOUT_FILE_NODES_CYPHER,
        repo_key=repo_key,
        tree_id=tree_id,
        prefix=prefix,
        limit=bounded,
    )
    nodes_by_path: dict[str, dict[str, Any]] = {
        r["rel_path"]: {
            "id": r["rel_path"],
            "label": posixpath.basename(r["rel_path"]),
            "rel_path": r["rel_path"],
            "language": r.get("language") or "",
            "symbol_name": "",
            "symbol_kind": "file",
            "signature": r["rel_path"],
            "start_line": 1,
        }
        for r in f_res.records
    }
    paths = list(nodes_by_path.keys())
    links: list[dict[str, Any]] = []
    seen_pairs: set[tuple[str, str, str]] = set()
    if len(paths) >= 2:
        imp_res = await driver.execute_query(
            _CHECKOUT_FILE_IMPORTS_CYPHER,
            repo_key=repo_key,
            tree_id=tree_id,
            paths=paths,
        )
        for r in imp_res.records:
            s, t = r["source"], r["target"]
            if s in nodes_by_path and t in nodes_by_path and (s, t, "imports") not in seen_pairs:
                seen_pairs.add((s, t, "imports"))
                links.append({
                    "source": s,
                    "target": t,
                    "kind": "imports",
                    "label": "IMPORTS",
                    "weight": 1,
                })
        call_res = await driver.execute_query(
            _CHECKOUT_CROSS_FILE_CALLS_CYPHER,
            repo_key=repo_key,
            tree_id=tree_id,
            paths=paths,
        )
        for r in call_res.records:
            s, t = r["source"], r["target"]
            if s in nodes_by_path and t in nodes_by_path and (s, t, "calls") not in seen_pairs:
                seen_pairs.add((s, t, "calls"))
                w = int(r.get("weight") or 1)
                links.append({
                    "source": s,
                    "target": t,
                    "kind": "calls",
                    "label": f"CALLS ({w})",
                    "weight": w,
                })

    nodes = list(nodes_by_path.values())
    return {
        "repo_key": repo_key,
        "tree_id": tree_id,
        "mode": "files",
        "nodes": nodes,
        "links": links,
        "counts": {"node_count": len(nodes), "edge_count": len(links)},
    }
