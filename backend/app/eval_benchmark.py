"""Automated Retrieval, Reranking & Temporal Memory Evaluation Harness for Memory Zone.

Answers the engineering question whenever switching Embedder, Reranker, or LLM models:
  "Did latest-fact temporal accuracy, multi-repo vector isolation, and code retrieval MRR/Recall
   improve or regress — and at what latency?"

Modes:
  1. ``python -m app.eval_benchmark --mode offline``
     Deterministic offline benchmark (zero network, zero API tokens, < 1s). Used in CI and
     ``python -m app.test_eval`` to pin retrieval/reranking/temporal invariants.
  2. ``python -m app.eval_benchmark --mode live --neo4j-uri bolt://127.0.0.1:7687 --output out.json``
     Benchmarks a disposable Neo4j 5.26+ instance using the active ``EMBEDDER_MODEL`` and
     ``RERANKER_MODEL`` (for example ``nvidia/Nemotron-3.5-Rerank-8B-BF16``).
  3. ``python -m app.eval_benchmark --compare before.json after.json``
     Prints a Markdown delta table comparing two saved benchmark runs.
"""

from __future__ import annotations

import argparse
import asyncio
import datetime
import json
import math
import os
import re
import statistics
import time
from types import SimpleNamespace
from typing import Any

os.environ.setdefault("NEO4J_PASSWORD", "x")
os.environ.setdefault("ADMIN_PASSWORD", "x")
os.environ.setdefault("JWT_SECRET_KEY", "e" * 32)

from app.config import settings  # noqa: E402
from app.models.database import init_db  # noqa: E402
from app.routes.memory import _assemble_context, _gather_code_context  # noqa: E402
from app.services import code_ast, code_graph, code_index, reranker  # noqa: E402

# ── Golden Benchmark Corpus ───────────────────────────────────────────────────────────────

GOLDEN_CODE_FILES: list[dict[str, str]] = [
    {
        "rel_path": "docs/architecture_notes.go",
        "content": (
            "package docs\n"
            "// Architecture overview note:\n"
            "// SaveOnboarding persists API keys, VerifyBearerKey checks tokens,\n"
            "// RetryWithJitter handles HTTP 429s, and AcquireFlockRename writes files.\n"
            "const OverviewNote = \"see internal packages for actual implementations\"\n"
        ),
    },
    {
        "rel_path": "internal/config/onboard.go",
        "content": (
            "package config\n\n"
            "import \"os\"\n\n"
            "func SaveOnboarding(homeDir string, apiKey string) error {\n"
            "\tenvPath := homeDir + \"/.env\"\n"
            "\treturn upsertDotEnvSecret(envPath, apiKey)\n"
            "}\n\n"
            "func upsertDotEnvSecret(path string, secret string) error {\n"
            "\treturn os.WriteFile(path, []byte(secret), 0600)\n"
            "}\n"
        ),
    },
    {
        "rel_path": "cmd/kode/onboard_cli.go",
        "content": (
            "package main\n\n"
            "import \"acme/kode/internal/config\"\n\n"
            "func runInteractiveOnboarding(home string, key string) error {\n"
            "\treturn config.SaveOnboarding(home, key)\n"
            "}\n"
        ),
    },
    {
        "rel_path": "internal/auth/bearer.go",
        "content": (
            "package auth\n\n"
            "import \"crypto/subtle\"\n\n"
            "func VerifyBearerKey(header string, expectedHash []byte) bool {\n"
            "\treturn subtle.ConstantTimeCompare([]byte(header), expectedHash) == 1\n"
            "}\n\n"
            "func EvictExpiredKeyCache(nowUnix int64, ttlSeconds int64) int {\n"
            "\treturn int(nowUnix / ttlSeconds)\n"
            "}\n"
        ),
    },
    {
        "rel_path": "internal/httpclient/retry.go",
        "content": (
            "package httpclient\n\n"
            "func RetryWithJitter(attempt int, baseMs int) int {\n"
            "\tbackoff := baseMs * (1 << attempt)\n"
            "\treturn backoff + (attempt * 17)\n"
            "}\n"
        ),
    },
    {
        "rel_path": "internal/tools/atomic_write.go",
        "content": (
            "package tools\n\n"
            "func AcquireFlockRename(tmpPath string, dstPath string) error {\n"
            "\t_ = tmpPath\n"
            "\t_ = dstPath\n"
            "\treturn nil\n"
            "}\n"
        ),
    },
    {
        "rel_path": "internal/memory/store.go",
        "content": (
            "package memory\n\n"
            "type GraphStore interface {\n"
            "\tUpsertFact(subject string, fact string) error\n"
            "\tQueryActiveFacts(topic string) ([]string, error)\n"
            "}\n\n"
            "type SQLiteGraphStore struct {\n"
            "\tdbPath string\n"
            "}\n\n"
            "func (s *SQLiteGraphStore) UpsertFact(subject string, fact string) error {\n"
            "\treturn nil\n"
            "}\n\n"
            "func (s *SQLiteGraphStore) QueryActiveFacts(topic string) ([]string, error) {\n"
            "\treturn nil, nil\n"
            "}\n"
        ),
    },
]

GOLDEN_CODE_QUERIES: list[dict[str, str]] = [
    {
        "query": "SaveOnboarding API keys storage",
        "expected_path": "internal/config/onboard.go",
        "expected_symbol": "SaveOnboarding",
    },
    {
        "query": "write secret dotenv file with 0600 permissions",
        "expected_path": "internal/config/onboard.go",
        "expected_symbol": "upsertDotEnvSecret",
    },
    {
        "query": "VerifyBearerKey constant time token comparison",
        "expected_path": "internal/auth/bearer.go",
        "expected_symbol": "VerifyBearerKey",
    },
    {
        "query": "EvictExpiredKeyCache key TTL cleanup",
        "expected_path": "internal/auth/bearer.go",
        "expected_symbol": "EvictExpiredKeyCache",
    },
    {
        "query": "RetryWithJitter exponential HTTP backoff",
        "expected_path": "internal/httpclient/retry.go",
        "expected_symbol": "RetryWithJitter",
    },
    {
        "query": "AcquireFlockRename atomic temp file replacement",
        "expected_path": "internal/tools/atomic_write.go",
        "expected_symbol": "AcquireFlockRename",
    },
    {
        "query": "GraphStore interface UpsertFact QueryActiveFacts",
        "expected_path": "internal/memory/store.go",
        "expected_symbol": "GraphStore",
    },
    {
        "query": "runInteractiveOnboarding CLI wizard entrypoint",
        "expected_path": "cmd/kode/onboard_cli.go",
        "expected_symbol": "runInteractiveOnboarding",
    },
]

GOLDEN_TEMPORAL_CASES: list[dict[str, str]] = [
    {
        "topic": "API key storage location",
        "query": "Where does SaveOnboarding store user API keys and with what permissions?",
        "entity": "SaveOnboarding",
        "expected_caller": "runInteractiveOnboarding",
        "stale_fact": "SaveOnboarding previously stored API keys directly inside ~/.kode/config.yaml.",
        "active_fact": "SaveOnboarding writes API keys exclusively to ~/.kode/.env with 0600 permissions.",
    },
    {
        "topic": "Bearer key cache TTL",
        "query": "How long does VerifyBearerKey cache validated API keys in MCP guard?",
        "entity": "VerifyBearerKey",
        "expected_caller": "",
        "stale_fact": "VerifyBearerKey cached API keys indefinitely in process memory until restart.",
        "active_fact": "VerifyBearerKey caches API key lookups for 60 seconds (MCP_KEY_CACHE_SECONDS).",
    },
    {
        "topic": "HTTP retry policy",
        "query": "How many retries and backoff strategy does RetryWithJitter apply on HTTP 429?",
        "entity": "RetryWithJitter",
        "expected_caller": "",
        "stale_fact": "RetryWithJitter retried failed LLM requests 5 times with fixed 10s sleep.",
        "active_fact": "RetryWithJitter retries once with exponential jittered backoff to bound tail latency.",
    },
    {
        "topic": "Workspace atomic writes",
        "query": "How does AcquireFlockRename prevent concurrent multi-agent file corruption?",
        "entity": "AcquireFlockRename",
        "expected_caller": "",
        "stale_fact": "AcquireFlockRename truncated target files in place without cross-process locking.",
        "active_fact": "AcquireFlockRename writes a temp file and renames under cross-process syscall.Flock.",
    },
]


# ── Metric Helpers ────────────────────────────────────────────────────────────────────────

def _dcg_at_k(relevances: list[int], k: int) -> float:
    return sum(
        rel / math.log2(idx + 2.0)
        for idx, rel in enumerate(relevances[:k])
        if rel > 0
    )


def score_ranking(hits: list[dict[str, Any]], expected_path: str, expected_symbol: str, k: int = 5) -> dict[str, float]:
    rels: list[int] = []
    first_rank = 0
    for idx, h in enumerate(hits[:k], start=1):
        matched = (
            h.get("rel_path") == expected_path
            and (not expected_symbol or h.get("symbol_name") == expected_symbol)
        )
        rels.append(1 if matched else 0)
        if matched and first_rank == 0:
            first_rank = idx

    ideal = _dcg_at_k([1], k)
    ndcg = (_dcg_at_k(rels, k) / ideal) if ideal > 0 else 0.0
    return {
        "recall_at_1": 1.0 if first_rank == 1 else 0.0,
        "recall_at_3": 1.0 if 1 <= first_rank <= 3 else 0.0,
        "mrr_at_5": (1.0 / first_rank) if 1 <= first_rank <= k else 0.0,
        "ndcg_at_5": ndcg,
    }


def _aggregate_query_scores(rows: list[dict[str, float]], latencies_ms: list[float]) -> dict[str, float]:
    if not rows:
        return {}
    sorted_lat = sorted(latencies_ms)
    p50 = statistics.median(sorted_lat) if sorted_lat else 0.0
    p95_idx = min(len(sorted_lat) - 1, max(0, math.ceil(0.95 * len(sorted_lat)) - 1))
    p95 = sorted_lat[p95_idx] if sorted_lat else 0.0
    return {
        "queries": len(rows),
        "recall_at_1": round(sum(r["recall_at_1"] for r in rows) / len(rows), 4),
        "recall_at_3": round(sum(r["recall_at_3"] for r in rows) / len(rows), 4),
        "mrr_at_5": round(sum(r["mrr_at_5"] for r in rows) / len(rows), 4),
        "ndcg_at_5": round(sum(r["ndcg_at_5"] for r in rows) / len(rows), 4),
        "latency_p50_ms": round(p50, 2),
        "latency_p95_ms": round(p95, 2),
    }


# ── Deterministic Semantic Feature-Hashing Embedder (Offline Mode) ────────────────────────

class SemanticHashEmbedder:
    """Deterministic 32-dim feature-hashing embedder so offline evals spend 0 API tokens."""

    def __init__(self, dim: int = 32) -> None:
        self.dim = dim

    def embed_one(self, text: str) -> list[float]:
        vec = [0.0] * self.dim
        _, subs = reranker.split_code_tokens(text)
        for tok in subs:
            h = hash_u32(tok)
            slot = h % self.dim
            sign = 1.0 if ((h >> 8) & 1) == 0 else -1.0
            vec[slot] += sign
        norm = math.sqrt(sum(v * v for v in vec)) or 1.0
        return [round(v / norm, 6) for v in vec]

    async def create_batch(self, inputs: list[str]) -> list[list[float]]:
        return [self.embed_one(s) for s in inputs]


def hash_u32(s: str) -> int:
    acc = 2166136261
    for b in s.encode("utf-8"):
        acc ^= b
        acc = (acc * 16777619) & 0xFFFFFFFF
    return acc


def _cosine(a: list[float], b: list[float]) -> float:
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    if not na or not nb or len(a) != len(b):
        return 0.0
    return sum(x * y for x, y in zip(a, b)) / (na * nb)


# ── In-Memory Graph Driver for Offline Benchmark ─────────────────────────────────────────

def fake_code_graph_query(
    nodes: list[dict[str, Any]], edges: set[tuple[str, str, str, str]], q: str, p: dict[str, Any]
) -> list[dict[str, Any]] | None:
    """In-memory answers to code_index's relink and graph-rebuild queries, shared by the offline
    drivers. ``edges`` holds (src_chunk_id, type, dst_chunk_id, symbol) and is updated in place.
    Returns None for any other query."""
    rk, tid = p.get("repo_key"), p.get("tree_id")

    def tree() -> list[dict[str, Any]]:
        return [n for n in nodes
                if n.get("repo_key") == rk and n.get("tree_id") == tid and n.get("rel_path")]

    if "c.import_bindings AS bindings" in q:
        return [{"rel_path": n["rel_path"], "imports": n.get("imports") or [],
                 "bindings": n.get("import_bindings") or []}
                for n in tree() if n.get("is_file_anchor")]
    if "CASE WHEN c.symbol_kind = 'interface'" in q:
        return [{**{k: n.get(k) for k in ("chunk_id", "rel_path", "language", "symbol_name",
                                          "symbol_kind", "receiver", "start_line")},
                 "methods": (n.get("interface_methods") or [])
                 if n.get("symbol_kind") == "interface" else []}
                for n in tree() if n.get("symbol_name")]
    if "size(coalesce(c.calls, [])) > 0" in q:
        changed, touched = set(p["changed_paths"]), set(p["touched_symbols"])
        return [{k: n.get(k) for k in ("chunk_id", "rel_path", "language", "receiver", "calls")}
                for n in tree() if n.get("calls") and (
                    p["all"] or n["rel_path"] in changed
                    or any(s.rsplit(".", 1)[-1] in touched for s in n["calls"]))]
    if m := re.search(r"MATCH \(c\)-\[r:(CALLS|IMPLEMENTS)\]->\(\) DELETE r", q):
        ids = set(p["ids"])
        edges.difference_update({e for e in edges if e[1] == m[1] and e[0] in ids})
        return []
    if "RETURN DISTINCT src.rel_path AS src, dst.rel_path AS dst" in q or (
        "MATCH (src)-[r:IMPORTS_FILE]->(dst:CodeChunk)" in q
    ):
        paths = {n["chunk_id"]: n["rel_path"] for n in tree()}
        there = {e: {"src": paths[e[0]], "dst": paths[e[2]]} for e in edges
                 if e[1] == "IMPORTS_FILE" and e[0] in paths}
        if "DELETE r" not in q:
            return list(there.values())
        edges.difference_update({e for e, ends in there.items() if ends in p["edges"]})
        return []
    if "MERGE (caller)-[:CALLS {symbol: edge.symbol}]->(callee)" in q:
        ids = {n["chunk_id"] for n in tree()}
        edges.update((e["src"], "CALLS", e["dst"], e["symbol"]) for e in p["edges"]
                     if e["src"] in ids and e["dst"] in ids)
        return []
    if "c.is_file_anchor AS is_file_anchor" in q:
        paths = set(p["paths"])
        return [dict(n) for n in tree() if n["rel_path"] in paths]
    if "SET c += row" in q:
        by_id = {n["chunk_id"]: n for n in tree()}
        for row in p["rows"]:
            by_id[row["chunk_id"]].update(row)
        return []
    if "-[r:CALLS|IMPLEMENTS]->()" in q:
        ids = {n["chunk_id"] for n in tree()}
        doomed = [e for e in edges if e[1] in ("CALLS", "IMPLEMENTS") and e[0] in ids][: p["batch"]]
        edges.difference_update(doomed)
        return [{"n": len(doomed)}]
    return None


class OfflineEvalDriver:
    """Faithful in-memory executor for code_index & code_graph Cypher queries."""

    def __init__(self) -> None:
        self.nodes: list[dict[str, Any]] = []
        self.edges: set[tuple[str, str, str, str]] = set()
        self.vector_dims = 32

    def _by_id(self) -> dict[str, dict[str, Any]]:
        return {n["chunk_id"]: n for n in self.nodes if "chunk_id" in n}

    async def execute_query(self, query: str, **p: Any):
        q = " ".join(query.split())
        if q.startswith(("CREATE ", "DROP INDEX", "SHOW INDEXES")):
            if "vector.dimensions" in q:
                m = re.search(r"`vector\.dimensions`:\s*(\d+)", q)
                if m:
                    self.vector_dims = int(m.group(1))
            return SimpleNamespace(records=[])

        rows = fake_code_graph_query(self.nodes, self.edges, q, p)
        if rows is not None:
            return SimpleNamespace(records=rows)

        if "UNWIND $shas AS sha" in q:
            out = []
            for sha in p["shas"]:
                hit = next(
                    (n["embedding"] for n in self.nodes
                     if n.get("content_sha256") == sha and n.get("embedding") is not None),
                    None,
                )
                out.append({"sha": sha, "embedding": hit})
            return SimpleNamespace(records=out)

        if q.startswith("CALL () { UNWIND $paths"):
            rk, tid, drop = p["repo_key"], p["tree_id"], set(p["paths"])
            doomed = {
                n["chunk_id"] for n in self.nodes
                if n.get("repo_key") == rk and n.get("tree_id") == tid and n.get("rel_path") in drop
            }
            self.nodes = [n for n in self.nodes if n.get("chunk_id") not in doomed]
            self.edges = {e for e in self.edges if e[0] not in doomed and e[2] not in doomed}
            self.nodes.extend(dict(r) for r in p["rows"])
            return SimpleNamespace(records=[])

        if "MERGE (src)-[:IMPORTS_FILE]->(dst)" in q:
            rk, tid = p["repo_key"], p["tree_id"]
            anchors = {
                n["rel_path"]: n["chunk_id"] for n in self.nodes
                if n.get("repo_key") == rk and n.get("tree_id") == tid and n.get("is_file_anchor")
            }
            for e in p["edges"]:
                s_id, d_id = anchors.get(e["src"]), anchors.get(e["dst"])
                if s_id and d_id:
                    self.edges.add((s_id, "IMPORTS_FILE", d_id, ""))
            return SimpleNamespace(records=[])

        if "MERGE (impl)-[:IMPLEMENTS" in q:
            rk, tid = p["repo_key"], p["tree_id"]
            if "edges" in p:
                for edge in p["edges"]:
                    self.edges.add((edge["impl_id"], "IMPLEMENTS", edge["iface_id"], edge["iface_name"]))
            else:
                tree_nodes = [n for n in self.nodes if n.get("repo_key") == rk and n.get("tree_id") == tid]
                for impl in tree_nodes:
                    for iface_sym in impl.get("implements") or []:
                        for iface in tree_nodes:
                            if iface.get("symbol_name") == iface_sym and iface["chunk_id"] != impl["chunk_id"]:
                                self.edges.add((impl["chunk_id"], "IMPLEMENTS", iface["chunk_id"], iface_sym))
            return SimpleNamespace(records=[])

        if "RETURN c.chunk_index AS chunk_index LIMIT 1" in q:
            rk, tid = p["repo_key"], p["tree_id"]
            hits = [n for n in self.nodes if n.get("repo_key") == rk and n.get("tree_id") == tid]
            return SimpleNamespace(records=[{"chunk_index": hits[0]["chunk_index"]}] if hits else [])

        if "db.index.fulltext.queryNodes" in q:
            rk, tid, pref = p["repo_key"], p["tree_id"], p["prefix"]
            tokens = [t.strip().lower() for t in p["q"].split(" OR ") if t.strip()]
            scored = []
            for n in self.nodes:
                if n.get("repo_key") != rk or n.get("tree_id") != tid:
                    continue
                if pref and not (n["rel_path"] == pref or n["rel_path"].startswith(pref + "/")):
                    continue
                hay = f"{n['rel_path']} {n.get('symbol_name', '')} {n['content']}".lower()
                s = sum(1.0 for t in tokens if t in hay)
                if s > 0:
                    scored.append((s, n))
            scored.sort(key=lambda item: (-item[0], item[1]["rel_path"], item[1]["start_line"]))
            return SimpleNamespace(records=[{**n, "score": s} for s, n in scored[: p["limit"]]])

        if "db.index.vector.queryNodes" in q:
            rk, tid, pref, model = p["repo_key"], p["tree_id"], p["prefix"], p["model"]
            all_vecs = [n for n in self.nodes if n.get("embedding") is not None]
            all_vecs.sort(key=lambda n: -_cosine(n["embedding"], p["qvec"]))
            post_filtered = [
                {**n, "score": _cosine(n["embedding"], p["qvec"])}
                for n in all_vecs[: p["k"]]
                if n.get("repo_key") == rk and n.get("tree_id") == tid
                and n.get("embedding_model") == model
                and (not pref or n["rel_path"] == pref or n["rel_path"].startswith(pref + "/"))
            ]
            return SimpleNamespace(records=post_filtered[: p["limit"]])

        if "vector.similarity.cosine" in q:
            rk, tid, pref, model = p["repo_key"], p["tree_id"], p["prefix"], p["model"]
            scoped = [
                {**n, "score": _cosine(n["embedding"], p["qvec"])}
                for n in self.nodes
                if n.get("repo_key") == rk and n.get("tree_id") == tid
                and n.get("embedding") is not None and n.get("embedding_model") == model
                and len(n["embedding"]) == len(p["qvec"])
                and (not pref or n["rel_path"] == pref or n["rel_path"].startswith(pref + "/"))
            ]
            scoped.sort(key=lambda r: (-r["score"], r["rel_path"], r["start_line"]))
            return SimpleNamespace(records=scoped[: p["limit"]])

        if "UNWIND $names AS sym" in q:
            rk, tid, names = p["repo_key"], p["tree_id"], set(p["names"])
            hits = [
                n for n in self.nodes
                if n.get("repo_key") == rk and n.get("tree_id") == tid and n.get("symbol_name") in names
            ]
            hits.sort(key=lambda n: (n["rel_path"], n["start_line"]))
            return SimpleNamespace(records=hits[: p["limit"]])

        if "UNWIND $chunk_ids AS cid" in q:
            rk, tid = p["repo_key"], p["tree_id"]
            by_id = self._by_id()
            out = []
            for cid in p["chunk_ids"]:
                node = by_id.get(cid)
                if not node or node.get("repo_key") != rk or node.get("tree_id") != tid:
                    continue
                callers = [
                    {
                        "rel_path": by_id[s]["rel_path"],
                        "symbol_name": by_id[s].get("symbol_name"),
                        "signature": by_id[s].get("signature"),
                        "start_line": by_id[s].get("start_line"),
                    }
                    for s, k, d, _ in self.edges
                    if k == "CALLS" and d == cid and s in by_id
                ]
                callees = [
                    {
                        "rel_path": by_id[d]["rel_path"],
                        "symbol_name": by_id[d].get("symbol_name"),
                        "signature": by_id[d].get("signature"),
                        "start_line": by_id[d].get("start_line"),
                    }
                    for s, k, d, _ in self.edges
                    if k == "CALLS" and s == cid and d in by_id
                ]
                out.append({
                    "chunk_id": cid,
                    "signature": node.get("signature") or "",
                    "receiver": node.get("receiver") or "",
                    "callers": callers,
                    "callees": callees,
                })
            return SimpleNamespace(records=out)

        if "MATCH (c:CodeChunk" in q and "DETACH DELETE c" in q:
            rk = p.get("repo_key")
            tid = p.get("tree_id")
            before = len(self.nodes)
            self.nodes = [
                n for n in self.nodes
                if not (n.get("repo_key") == rk and (tid is None or n.get("tree_id") == tid))
            ]
            removed = before - len(self.nodes)
            return SimpleNamespace(records=[{"n": removed}] if removed else [])

        raise AssertionError(f"Unhandled query in OfflineEvalDriver: {q}")


# ── Benchmark Runners ─────────────────────────────────────────────────────────────────────

async def _run_code_retrieval_track(graphiti: Any, repo_key: str, tree_id: str) -> dict[str, Any]:
    await code_index.index_raw_files(
        graphiti=graphiti,
        repo_key=repo_key,
        tree_id=tree_id,
        files=GOLDEN_CODE_FILES,
        replace_all=True,
    )

    strategies: dict[str, Any] = {}

    # 1. Flat RRF baseline (temporarily bypass AST structural boost & neural reranker).
    orig_rerank_fn = reranker.rerank_code_hits

    async def _flat_passthrough(_q: str, ranked: list[dict], limit: int):
        return [dict(h) for h in ranked[:limit]], {"reranked": False, "reranker": "rrf_flat"}

    reranker.rerank_code_hits = _flat_passthrough
    try:
        flat_scores, flat_lats = [], []
        for case in GOLDEN_CODE_QUERIES:
            t0 = time.perf_counter()
            res = await code_index.search_code(graphiti, repo_key, tree_id, case["query"], limit=5)
            flat_lats.append((time.perf_counter() - t0) * 1000.0)
            flat_scores.append(score_ranking(res["hits"], case["expected_path"], case["expected_symbol"]))
        strategies["rrf_flat"] = _aggregate_query_scores(flat_scores, flat_lats)
    finally:
        reranker.rerank_code_hits = orig_rerank_fn

    # 2. RRF + AST Structural Reranker (0 external tokens).
    saved_model = settings.reranker_model
    settings.reranker_model = ""
    try:
        ast_scores, ast_lats = [], []
        for case in GOLDEN_CODE_QUERIES:
            t0 = time.perf_counter()
            res = await code_index.search_code(graphiti, repo_key, tree_id, case["query"], limit=5)
            ast_lats.append((time.perf_counter() - t0) * 1000.0)
            ast_scores.append(score_ranking(res["hits"], case["expected_path"], case["expected_symbol"]))
        strategies["rrf_plus_ast"] = _aggregate_query_scores(ast_scores, ast_lats)
    finally:
        settings.reranker_model = saved_model

    # 3. RRF + Configured Neural Cross-Encoder (e.g. nvidia/Nemotron-3.5-Rerank-8B-BF16), if set.
    if (settings.reranker_model or "").strip():
        ce_scores, ce_lats = [], []
        for case in GOLDEN_CODE_QUERIES:
            t0 = time.perf_counter()
            res = await code_index.search_code(graphiti, repo_key, tree_id, case["query"], limit=5)
            ce_lats.append((time.perf_counter() - t0) * 1000.0)
            ce_scores.append(score_ranking(res["hits"], case["expected_path"], case["expected_symbol"]))
        strategies[f"rrf_plus_neural ({settings.reranker_model})"] = _aggregate_query_scores(
            ce_scores, ce_lats
        )

    return strategies


async def _run_scoped_vector_isolation_track(
    driver: OfflineEvalDriver | None,
) -> dict[str, Any]:
    """Simulate 1,100 chunks in giant-monorepo (> HNSW k=1000) crowding out small-service."""
    sim_driver = driver if isinstance(driver, OfflineEvalDriver) else OfflineEvalDriver()
    emb = SemanticHashEmbedder(dim=32)
    orig_emb_model = settings.embedder_model
    orig_rerank = settings.reranker_model
    settings.embedder_model = "hash-eval-32"
    settings.reranker_model = ""
    code_index._indexes_ready = False
    code_index._embed_dim = 0
    code_index._vector_dim = 0

    small_repo = "eval-small-service"
    tree_id = "b" * 32
    sim_graphiti = SimpleNamespace(driver=sim_driver, embedder=emb)
    try:
        await code_index.index_raw_files(
            graphiti=sim_graphiti,
            repo_key=small_repo,
            tree_id=tree_id,
            files=GOLDEN_CODE_FILES[1:5],
            replace_all=True,
        )
        # Inject 1,100 high-similarity distractor vectors under another repo so global top-1000
        # HNSW post-filtering returns 0 chunks for `eval-small-service`.
        q_probe = emb.embed_one("write secret dotenv file with 0600 permissions")
        for i in range(1100):
            sim_driver.nodes.append({
                "chunk_id": f"giant-monorepo/{tree_id}/pkg/f{i}.go#0",
                "repo_key": "giant-monorepo",
                "tree_id": tree_id,
                "rel_path": f"pkg/f{i}.go",
                "chunk_index": 0,
                "symbol_name": f"Distractor{i}",
                "symbol_kind": "func",
                "start_line": 1,
                "end_line": 10,
                "content": "distractor",
                "content_sha256": f"d-{i}",
                "embedding_model": "hash-eval-32",
                "embedding_dim": 32,
                "embedding": q_probe,
            })

        # Measure global HNSW k=1000 post-filter alone vs adaptive scoped cosine fallback.
        hnsw_only = await sim_driver.execute_query(
            code_index._VECTOR_CYPHER,
            k=1000,
            qvec=q_probe,
            repo_key=small_repo,
            tree_id=tree_id,
            model="hash-eval-32",
            prefix="",
            limit=5,
        )
        # Disable BM25 keyword overlap by using a query whose tokens only match semantically via
        # vector channel, or inspect vector channel rescue directly through search_code.
        rescued = await code_index.search_code(
            sim_graphiti, small_repo, tree_id, "write secret dotenv file with 0600 permissions", limit=5
        )
        vector_rescued = any("vector" in h.get("channels", []) for h in rescued["hits"])
        return {
            "distractor_chunks": 1100,
            "global_hnsw_postfilter_hits": len(hnsw_only.records),
            "scoped_cosine_rescued_vector_channel": vector_rescued,
            "top_hit_symbol": rescued["hits"][0]["symbol_name"] if rescued["hits"] else "",
            "recall_at_1": 1.0 if (rescued["hits"] and rescued["hits"][0]["symbol_name"] == "upsertDotEnvSecret") else 0.0,
        }
    finally:
        await code_index.delete_tree(sim_driver, small_repo, tree_id)
        settings.embedder_model = orig_emb_model
        settings.reranker_model = orig_rerank


async def _run_temporal_memory_track(graphiti: Any, repo_key: str, tree_id: str) -> dict[str, Any]:
    """Evaluate temporal supersession (active vs invalidated facts) + unified code anchoring."""
    active_top1 = 0
    active_recall = 0
    stale_leaked_as_active = 0
    unified_code_linked = 0

    for idx, case in enumerate(GOLDEN_TEMPORAL_CASES):
        edges = [
            SimpleNamespace(
                uuid=f"stale-{idx}",
                fact=case["stale_fact"],
                valid_at="2026-06-01T00:00:00+00:00",
                invalid_at="2026-11-15T00:00:00+00:00",
                expired_at="2026-11-15T00:00:00+00:00",
            ),
            SimpleNamespace(
                uuid=f"active-{idx}",
                fact=case["active_fact"],
                valid_at="2026-11-15T00:00:00+00:00",
                invalid_at=None,
                expired_at=None,
            ),
        ]
        reordered = await reranker.rerank_memory_edges(case["query"], edges)
        # Ensure active facts are distinguishable and check top-1 preference when reranked,
        # or temporal validity tag integrity in assembled <FACTS>.
        nodes = [SimpleNamespace(name=case["entity"], summary=case["topic"])]
        code_items = await _gather_code_context(
            graphiti=graphiti,
            project_id=repo_key,
            query=case["query"],
            entity_names=[case["entity"]],
            tree_id=tree_id,
            code_limit=3,
        )
        results_obj = SimpleNamespace(
            edges=reordered,
            nodes=nodes,
            episodes=[],
            communities=[],
        )
        context_str, report = _assemble_context(
            results_obj, {}, 1400, code_items=code_items
        )

        # Parse <FACTS> JSON block inside context_str to verify temporal accuracy.
        m_facts = re.search(r"<FACTS>\s*(\[.*?\])\s*</FACTS>", context_str, re.DOTALL)
        parsed_facts = json.loads(m_facts.group(1)) if m_facts else []
        present_facts = [f for f in parsed_facts if f.get("invalid_at") == "Present"]
        if any(f["fact"] == case["active_fact"] for f in present_facts):
            active_recall += 1
        if present_facts and present_facts[0]["fact"] == case["active_fact"]:
            active_top1 += 1
        if any(f["fact"] == case["stale_fact"] and f.get("invalid_at") == "Present" for f in parsed_facts):
            stale_leaked_as_active += 1

        has_symbol = f"func {case['entity']}" in context_str
        has_caller = (not case["expected_caller"]) or (case["expected_caller"] in context_str)
        if report["kept"]["code"] >= 1 and has_symbol and has_caller:
            unified_code_linked += 1

    total = len(GOLDEN_TEMPORAL_CASES)
    return {
        "cases": total,
        "active_fact_precision_at_1": round(active_top1 / total, 4),
        "active_fact_recall": round(active_recall / total, 4),
        "stale_as_active_leakage_rate": round(stale_leaked_as_active / total, 4),
        "unified_code_memory_link_rate": round(unified_code_linked / total, 4),
    }


async def run_benchmark(
    mode: str = "offline",
    neo4j_uri: str = "",
    neo4j_user: str = "neo4j",
    neo4j_password: str = "",
) -> dict[str, Any]:
    """Execute all 3 evaluation tracks and return a structured JSON-serialisable report."""
    await asyncio.to_thread(init_db)
    repo_key = "eval-bench-kode"
    tree_id = "e" * 32

    if mode == "live":
        from neo4j import AsyncGraphDatabase
        from app.services.graphiti_service import init_graphiti

        if neo4j_uri:
            settings.neo4j_uri = neo4j_uri
        if neo4j_user:
            settings.neo4j_user = neo4j_user
        if neo4j_password:
            settings.neo4j_password = neo4j_password
        code_index._indexes_ready = False
        code_index._embed_dim = 0
        code_index._vector_dim = 0
        graphiti = await init_graphiti()
        try:
            code_track = await _run_code_retrieval_track(graphiti, repo_key, tree_id)
            temporal_track = await _run_temporal_memory_track(graphiti, repo_key, tree_id)
            isolation_track = await _run_scoped_vector_isolation_track(None)
        finally:
            await code_index.delete_tree(graphiti.driver, repo_key, tree_id)
            await graphiti.close()
        embed_label = settings.embedder_model or "none"
        rerank_label = settings.reranker_model or "ast_structural (0-token)"
    else:
        driver = OfflineEvalDriver()
        emb = SemanticHashEmbedder(dim=32)
        orig_emb_model = settings.embedder_model
        settings.embedder_model = "semantic-hash-32d"
        code_index._indexes_ready = False
        code_index._embed_dim = 0
        code_index._vector_dim = 0
        graphiti = SimpleNamespace(driver=driver, embedder=emb)
        try:
            code_track = await _run_code_retrieval_track(graphiti, repo_key, tree_id)
            temporal_track = await _run_temporal_memory_track(graphiti, repo_key, tree_id)
            isolation_track = await _run_scoped_vector_isolation_track(driver)
        finally:
            await code_index.delete_tree(driver, repo_key, tree_id)
            settings.embedder_model = orig_emb_model
        embed_label = "semantic-hash-32d (offline)"
        rerank_label = settings.reranker_model or "ast_structural (0-token)"

    return {
        "timestamp_utc": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        "mode": mode,
        "models": {
            "llm_model": settings.llm_model or "none",
            "embedder_model": embed_label,
            "reranker_model": rerank_label,
        },
        "tracks": {
            "code_retrieval": code_track,
            "scoped_vector_isolation": isolation_track,
            "temporal_memory": temporal_track,
        },
    }


def format_markdown_report(report: dict[str, Any]) -> str:
    models = report["models"]
    lines = [
        f"# Memory Zone Retrieval & Temporal Eval ({report['mode']})",
        "",
        f"- **Embedder:** `{models['embedder_model']}`",
        f"- **Reranker:** `{models['reranker_model']}`",
        "",
        "## 1. Code Retrieval & Reranking",
        "",
        "| Strategy | Recall@1 | Recall@3 | MRR@5 | NDCG@5 | p50 (ms) | p95 (ms) |",
        "| :--- | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    for strat, m in report["tracks"]["code_retrieval"].items():
        lines.append(
            f"| `{strat}` | {m['recall_at_1']:.4f} | {m['recall_at_3']:.4f} | "
            f"{m['mrr_at_5']:.4f} | {m['ndcg_at_5']:.4f} | "
            f"{m['latency_p50_ms']:.2f} | {m['latency_p95_ms']:.2f} |"
        )

    iso = report["tracks"]["scoped_vector_isolation"]
    tm = report["tracks"]["temporal_memory"]
    lines.extend([
        "",
        "## 2. Multi-Repo Vector Isolation (1,100 Distractor Chunks)",
        "",
        f"- Global HNSW `k=1000` post-filter hits: `{iso['global_hnsw_postfilter_hits']}`",
        f"- Scoped Cosine fallback rescued vector channel: `{iso['scoped_cosine_rescued_vector_channel']}`",
        f"- Small-repo Recall@1: `{iso['recall_at_1']:.4f}` (`{iso['top_hit_symbol']}`)",
        "",
        "## 3. Temporal Memory Supersession & Unified Code Context",
        "",
        f"- Active-Fact Precision@1: `{tm['active_fact_precision_at_1']:.4f}`",
        f"- Active-Fact Recall: `{tm['active_fact_recall']:.4f}`",
        f"- Stale-as-Active Leakage Rate: `{tm['stale_as_active_leakage_rate']:.4f}`",
        f"- Unified Code + Memory Link Rate: `{tm['unified_code_memory_link_rate']:.4f}`",
    ])
    return "\n".join(lines)


def compare_reports(before: dict[str, Any], after: dict[str, Any]) -> str:
    def _best_code(rep: dict[str, Any]) -> tuple[str, dict[str, float]]:
        items = list(rep["tracks"]["code_retrieval"].items())
        return items[-1]

    b_name, b_code = _best_code(before)
    a_name, a_code = _best_code(after)
    b_tm = before["tracks"]["temporal_memory"]
    a_tm = after["tracks"]["temporal_memory"]

    rows = [
        ("Code Recall@1", b_code["recall_at_1"], a_code["recall_at_1"]),
        ("Code Recall@3", b_code["recall_at_3"], a_code["recall_at_3"]),
        ("Code MRR@5", b_code["mrr_at_5"], a_code["mrr_at_5"]),
        ("Code NDCG@5", b_code["ndcg_at_5"], a_code["ndcg_at_5"]),
        ("Code p50 Latency (ms)", b_code["latency_p50_ms"], a_code["latency_p50_ms"]),
        ("Active-Fact Precision@1", b_tm["active_fact_precision_at_1"], a_tm["active_fact_precision_at_1"]),
        ("Stale-Fact Leakage Rate", b_tm["stale_as_active_leakage_rate"], a_tm["stale_as_active_leakage_rate"]),
        ("Unified Code+Memory Link", b_tm["unified_code_memory_link_rate"], a_tm["unified_code_memory_link_rate"]),
    ]
    lines = [
        "# Eval Comparison Report",
        "",
        f"- **Baseline:** `{before['models']['embedder_model']}` + `{b_name}`",
        f"- **Candidate:** `{after['models']['embedder_model']}` + `{a_name}`",
        "",
        "| Metric | Baseline | Candidate | Delta |",
        "| :--- | ---: | ---: | ---: |",
    ]
    for label, bv, av in rows:
        delta = av - bv
        sign = "+" if delta > 0 else ""
        lines.append(f"| {label} | {bv:.4f} | {av:.4f} | {sign}{delta:.4f} |")
    return "\n".join(lines)


def main() -> None:
    parser = argparse.ArgumentParser(description="Memory Zone retrieval & temporal memory eval")
    parser.add_argument("--mode", choices=("offline", "live"), default="offline")
    parser.add_argument("--neo4j-uri", default="")
    parser.add_argument("--neo4j-user", default="neo4j")
    parser.add_argument("--neo4j-password", default="")
    parser.add_argument("--output", default="", help="Write JSON report to path")
    parser.add_argument("--compare", nargs=2, metavar=("BEFORE_JSON", "AFTER_JSON"))
    args = parser.parse_args()

    if args.compare:
        with open(args.compare[0], encoding="utf-8") as fh1, open(args.compare[1], encoding="utf-8") as fh2:
            b_rep = json.load(fh1)
            a_rep = json.load(fh2)
        print(compare_reports(b_rep, a_rep))
        return

    report = asyncio.run(
        run_benchmark(
            mode=args.mode,
            neo4j_uri=args.neo4j_uri,
            neo4j_user=args.neo4j_user,
            neo4j_password=args.neo4j_password,
        )
    )
    if args.output:
        with open(args.output, "w", encoding="utf-8") as fh:
            json.dump(report, fh, indent=2)
    print(format_markdown_report(report))


if __name__ == "__main__":
    main()
