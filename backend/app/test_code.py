"""Self-check for the remote code index (contract v2: /code/sync, /diff, /search, DELETE).

Run with: python -m app.test_code

Needs no Neo4j or LLM: a fake driver evaluates the Cypher's own filters. It reads the equality
predicates (``{repo_key: $repo_key, ...}`` maps and ``c.x = $y`` clauses), IS [NOT] NULL checks
and the path-prefix clause out of each query text and applies only those, so dropping a
repo_key/tree_id/prefix predicate from a query makes the isolation checks below fail.
The real-Neo4j smoke test is app.test_code_neo4j (gated by MZ_NEO4J_TEST_URI).
"""

import asyncio
import hashlib
import math
import os
import re
import sqlite3
import tempfile
import threading
import time
import unicodedata
from types import SimpleNamespace

os.environ.setdefault("NEO4J_PASSWORD", "x")
os.environ.setdefault("ADMIN_PASSWORD", "x")
os.environ.setdefault("JWT_SECRET_KEY", "t" * 32)
_DB_DIR = tempfile.mkdtemp()
_DB_PATH = os.path.join(_DB_DIR, "code.db")
os.environ["DATABASE_URL"] = f"sqlite:///{_DB_PATH}"

from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from sqlalchemy import inspect, text  # noqa: E402

from app.auth import verify_caller  # noqa: E402
from app.config import settings  # noqa: E402
from app.dependencies import get_graphiti  # noqa: E402
from app.models.database import (  # noqa: E402
    Base, DBCodeFile, DBCodeTree, DBSchemaMark, DBUser, SessionLocal, engine, init_db,
)
from app.routes import code as code_routes  # noqa: E402
from app.eval_benchmark import fake_code_graph_query  # noqa: E402
from app.services import code_index  # noqa: E402
from app.services.kb import without_accents  # noqa: E402

REPO = "kode-0123456789abcdef0123456789abcdef"
OTHER_REPO = "kode-ffffffffffffffffffffffffffffffff"
T1 = "a" * 32
T2 = "b" * 32


# ── Fakes ─────────────────────────────────────────────────────────────────────────────────

class _R:
    def __init__(self, records):
        self.records = records


class FakeNeo4j:
    def __init__(self, delay: float = 0.0) -> None:
        self.nodes: list[dict] = []
        # (src_chunk_id, rel_type, dst_chunk_id, symbol_or_empty)
        self.edges: set[tuple[str, str, str, str]] = set()
        self.queries: list[str] = []
        self.delay = delay
        self.vector_dims = 0
        self.folded = "ONLINE"
        self.asked: list[str] = []  # the full-text indexes that were searched
        self.fail: set[str] = set()  # "schema", "fulltext", "vector", or the name of an index

    def _drop_edges_for(self, dead_ids: set[str]) -> None:
        if dead_ids:
            self.edges = {
                e for e in self.edges if e[0] not in dead_ids and e[2] not in dead_ids
            }

    def _filter(self, q: str, p: dict, binding: dict | None = None):
        conds: list[tuple[str, object]] = []
        m = re.search(r"\(c:CodeChunk \{([^}]*)\}\)", q)
        if m:
            for k, v in re.findall(r"(\w+): (\$?\w+)", m.group(1)):
                conds.append((k, p[v[1:]] if v.startswith("$") else binding[v]))
        for k, v in re.findall(r"c\.(\w+) = \$(\w+)", q):
            if v == "prefix" or (v == "dim" and p.get("dim") == 0 and "$dim = 0 OR" in q):
                continue
            conds.append((k, p[v]))
        nulls = re.findall(r"c\.(\w+) IS NULL", q)
        present = re.findall(r"c\.(\w+) IS NOT NULL", q)
        prefix = p.get("prefix", "")
        segment = "STARTS WITH $prefix + '/'" in q
        raw = not segment and "STARTS WITH $prefix" in q

        def ok(n: dict) -> bool:
            if any(n.get(k) != v for k, v in conds):
                return False
            if any(n.get(k) is not None for k in nulls) or any(n.get(k) is None for k in present):
                return False
            if prefix and segment:
                return n["rel_path"] == prefix or n["rel_path"].startswith(prefix + "/")
            if prefix and raw:
                return n["rel_path"].startswith(prefix)
            return True

        return ok

    async def execute_query(self, query: str, **p):
        q = " ".join(query.split())
        self.queries.append(q)
        if self.delay:
            await asyncio.sleep(self.delay)
        if q.startswith(("CREATE CONSTRAINT", "CREATE INDEX", "CREATE FULLTEXT", "DROP INDEX")):
            if "schema" in self.fail:
                raise RuntimeError("neo4j unavailable")
            if q.startswith("DROP INDEX code_chunk_vec"):
                self.vector_dims = 0
            return _R([])
        if q.startswith("CREATE VECTOR INDEX"):
            if not self.vector_dims:
                self.vector_dims = int(re.search(r"`vector.dimensions`: (\d+)", q).group(1))
            return _R([])
        if q.startswith("SHOW FULLTEXT INDEXES"):
            return _R([{"state": self.folded}])
        if q.startswith("SHOW INDEXES"):
            opts = {"indexConfig": {"vector.dimensions": self.vector_dims}}
            return _R([{"options": opts}] if self.vector_dims else [])
        rows = fake_code_graph_query(self.nodes, self.edges, q, p)
        if rows is not None:
            return _R(rows)
        if "UNWIND $shas" in q:
            out = []
            for sha in p["shas"]:
                ok = self._filter(q, p, {"sha": sha})
                hit = next((n for n in self.nodes if ok(n)), None)
                out.append({"sha": sha, "embedding": hit["embedding"] if hit else None})
            return _R(out)
        if q.startswith("CALL () {"):
            dead_ids: set[str] = set()
            for path in p["paths"]:
                ok = self._filter(q, p, {"p": path})
                for n in self.nodes:
                    if ok(n):
                        dead_ids.add(n["chunk_id"])
                self.nodes = [n for n in self.nodes if not ok(n)]
            self._drop_edges_for(dead_ids)
            await asyncio.sleep(self.delay)  # a window between delete and create
            for row in p["rows"]:
                if any(n["chunk_id"] == row["chunk_id"] for n in self.nodes):
                    raise RuntimeError("unique constraint code_chunk_id violated")
                self.nodes.append({k: v for k, v in row.items() if v is not None})
            return _R([])
        if "DETACH DELETE c RETURN count(*) AS n" in q:
            ok = self._filter(q, p)
            doomed = [n for n in self.nodes if ok(n)][: p["batch"]]
            self._drop_edges_for({n["chunk_id"] for n in doomed if "chunk_id" in n})
            self.nodes = [n for n in self.nodes if not any(n is d for d in doomed)]
            return _R([{"n": len(doomed)}])
        if "MERGE (src)-[:IMPORTS_FILE]->(dst)" in q:
            rk, tid = p["repo_key"], p["tree_id"]
            anchors = {
                n["rel_path"]: n["chunk_id"]
                for n in self.nodes
                if n.get("repo_key") == rk and n.get("tree_id") == tid and n.get("is_file_anchor") is True
            }
            for e in p["edges"]:
                s_id, d_id = anchors.get(e["src"]), anchors.get(e["dst"])
                if s_id and d_id:
                    self.edges.add((s_id, "IMPORTS_FILE", d_id, ""))
            return _R([])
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
            return _R([])
        if "RETURN c.chunk_index AS chunk_index LIMIT 1" in q:
            ok = self._filter(q, p)
            return _R([{"chunk_index": n["chunk_index"]} for n in self.nodes if ok(n)][:1])
        if "db.index.fulltext.queryNodes" in q:
            if "fulltext" in self.fail or p["index"] in self.fail:
                raise RuntimeError("fulltext down")
            self.asked.append(p["index"])
            form = without_accents if p["index"].endswith("_folded") else str
            assert not re.search(r"\b(AND|OR NOT|NOT)\b", p["q"].replace(" OR ", " ")), p["q"]
            tokens = p["q"].split(" OR ")
            scored = []
            for n in self.nodes:
                hay = form(f"{n['rel_path']} {n.get('symbol_name', '')} {n['content']}".lower())
                s = sum(1.0 for t in tokens if t in hay)
                if s:
                    scored.append((s, n))
            scored.sort(key=lambda x: -x[0])
            ok = self._filter(q, p)
            return _R([{**n, "score": s} for s, n in scored if ok(n)][: p["limit"]])
        if "db.index.vector.queryNodes" in q:
            if "vector" in self.fail:
                raise RuntimeError("vector down")
            if len(p["qvec"]) != self.vector_dims:
                raise RuntimeError("query vector dimension does not match the index")
            indexed = [n for n in self.nodes if len(n.get("embedding") or []) == self.vector_dims]
            indexed.sort(key=lambda n: -_cos(n["embedding"], p["qvec"]))
            ok = self._filter(q, p)
            return _R([{**n, "score": _cos(n["embedding"], p["qvec"])}
                       for n in indexed[: p["k"]] if ok(n)][: p["limit"]])
        if "vector.similarity.cosine" in q:
            if "vector" in self.fail:
                raise RuntimeError("vector down")
            ok = self._filter(q, p)
            scoped = [
                {**n, "score": _cos(n["embedding"], p["qvec"])}
                for n in self.nodes
                if ok(n) and len(n.get("embedding") or []) == len(p["qvec"])
            ]
            scoped.sort(key=lambda r: -r["score"])
            return _R(scoped[: p["limit"]])
        raise AssertionError(f"unexpected query: {q}")

    def chunks(self, repo_key=REPO, tree_id=T1):
        return [n for n in self.nodes if n.get("repo_key") == repo_key and n.get("tree_id") == tree_id]


def _cos(a, b):
    na, nb = math.sqrt(sum(x * x for x in a)), math.sqrt(sum(y * y for y in b))
    return sum(x * y for x, y in zip(a, b)) / (na * nb) if na and nb else 0.0


class FakeEmbedder:
    def __init__(self, dim: int = 2) -> None:
        self.calls: list[list[str]] = []
        self.dim = dim
        self.broken = False
        self.delay = 0.0

    async def create_batch(self, texts):
        self.calls.append(list(texts))
        if self.delay:
            await asyncio.sleep(self.delay)
        if self.broken:
            raise RuntimeError("embedder down")
        out = []
        for t in texts:
            low = t.lower()
            v = [1.0 if ("token" in low or "jwt" in low) else 0.1,
                 1.0 if ("cache" in low or "lru" in low) else 0.1]
            out.append((v + [0.5] * self.dim)[: self.dim])
        return out


def _graphiti(driver=None, embedder=None):
    return SimpleNamespace(driver=driver or FakeNeo4j(), embedder=embedder or FakeEmbedder())


def _sha(s: str) -> str:
    return hashlib.sha256(s.encode()).hexdigest()


def _file(rel_path: str, content: str, symbol: str = "Fn", n_chunks: int = 1) -> dict:
    return {
        "rel_path": rel_path,
        "sha256": _sha(content),
        "language": "go",
        "chunks": [
            {"chunk_index": i, "symbol_name": symbol, "symbol_kind": "func",
             "start_line": 1 + i, "end_line": 5 + i, "content": f"{content} part{i}"}
            for i in range(n_chunks)
        ],
    }


def _root(*files) -> str:
    return code_index.compute_root_hash({f["rel_path"]: f["sha256"] for f in files})


def _reset(model: str = "embed-v1") -> None:
    Base.metadata.drop_all(bind=engine)
    Base.metadata.create_all(bind=engine)
    code_index._indexes_ready = False
    code_index._vector_dim = 0
    code_index._embed_dim = 0
    code_index._folded_filled = False
    settings.embedder_model = model


def _sync(g, files, deleted=(), tree=T1, repo=REPO, root=None):
    return asyncio.run(code_index.sync_files(
        g, repo, tree, _root(*files) if root is None else root,
        [{**f, "chunks": [dict(c) for c in f["chunks"]]} for f in files], list(deleted)))


def _diff(g, files, tree=T1, repo=REPO):
    return asyncio.run(code_index.diff_manifest(
        g, repo, tree, [{"rel_path": f["rel_path"], "sha256": f["sha256"]} for f in files]))


# ── Checks ────────────────────────────────────────────────────────────────────────────────

# The table kode carries too (plan "Secret rules"): every name must be refused on both sides.
SECRET_NAMES = [
    ".env", ".env.local", ".env.production", ".envrc", ".env-sample", ".env_local",
    ".environment", "credentials.json", "credentials.go", "credentials.mjs", "credentials.yml",
    "server.pem", "tls.key", "id_rsa", "id_rsa.pub", "id_ed25519", "id_ed25519.pub",
    "cert.p12", "cert.pfx", "app.jks", "release.keystore", "terraform.tfstate",
    "terraform.tfstate.backup", "prod.tfvars", ".pgpass", ".htpasswd", ".netrc", ".npmrc",
    ".pypirc", "kubeconfig", "secrets.yaml", "secrets.json", "api.secret", "app.secrets",
    "deploy/.ENV", "config/Credentials.JSON",
]
NOT_SECRET = ["main.go", "env.go", "environment.ts", "id_utils.go", "secret.go", "keys.go",
              "docs/secrets-handling.md", "tfstate.go", "envrc.md"]


def check_secret_names() -> None:
    for name in SECRET_NAMES:
        assert code_index.is_secret_path(name), f"{name} must be secret"
    for name in NOT_SECRET:
        assert not code_index.is_secret_path(name), f"{name} must not be secret"
    print("OK  secret-name table matches the plan's list")


VALID_PATHS = ["a.go", "dir/sub/file.go", "dir/odd name.go", "dir/ lead-in-segment.go",
               "tiếng-việt/😀.go", "a" * 1024, ".github/workflows/ci.yml", "a#b.go"]
INVALID_PATHS = ["", "/abs.go", "../x.go", "a/../b.go", "a/..", "dir\\odd.go", "a\x00b.go",
                 "a\nb.go", "a\x7fb.go", " lead.go", "trail.go ", "bad\ud800.go", "a" * 1025,
                 "é" * 513]


def check_path_rules() -> None:
    for p in VALID_PATHS:
        assert code_index.path_problem(p) is None, (p, code_index.path_problem(p))
    for p in INVALID_PATHS:
        assert code_index.path_problem(p), f"{p!r} must be rejected"
    # Refused for a new file only: one that an older version took under such a name can be deleted.
    for p in ("C:/x.py", "d:/repo/file.py", "src/n\x85el.py", "a/b\x9f.py"):
        assert code_index.upload_problem(p) and not code_index.path_problem(p), repr(p)
    assert not any(code_index.upload_problem(p) for p in VALID_PATHS + ["src/C:/x.py", "c:x.py", "a\xa0b.py"])
    print("OK  path validation table (reject, never rewrite)")


def check_root_hash_vector() -> None:
    # Fixed vector shared with kode's Go tests (non-BMP and Vietnamese included).
    got = code_index.compute_root_hash({"b.go": "2", "a.go": "1", "tiếng/😀.go": "3"})
    want = hashlib.sha256(b"a.go\x001\nb.go\x002\n" + "tiếng/😀.go".encode() + b"\x003\n").hexdigest()
    assert got == want and code_index.compute_root_hash({}) == ""
    print("OK  root hash is the canonical sorted (path NUL sha LF) SHA-256")


def check_sync_reuse_and_isolation() -> None:
    _reset()
    driver, emb = FakeNeo4j(), FakeEmbedder()
    g = _graphiti(driver, emb)
    f1 = _file("internal/auth/jwt.go", "func VerifyToken() bool { return true }", "VerifyToken")
    f2 = _file("internal/cache/lru.go", "func EvictOldest() bool { return true }", "EvictOldest")
    fz = _file("internal/authz/policy.go", "func VerifyTokenScope() {}", "VerifyTokenScope")

    res = _sync(g, [f1, f2, fz])
    assert res == {"in_sync": True, "server_root_hash": _root(f1, f2, fz), "indexed_files": 3,
                   "rejected_paths": [], "pending_embeddings": 0}, res
    assert len(emb.calls) == 1 and len(driver.chunks()) == 3
    assert driver.vector_dims == 2

    # The same batch again (kode retrying after its timeout) writes nothing and embeds nothing.
    writes = sum(q.startswith("CALL () {") for q in driver.queries)
    assert _sync(g, [f1, f2, fz])["in_sync"] is True
    assert sum(q.startswith("CALL () {") for q in driver.queries) == writes and len(emb.calls) == 1

    # A second checkout of the same repo, different content at one path: separate manifest,
    # embeddings reused from the first checkout's chunks (no embedder call for identical text).
    f1b = _file("internal/auth/jwt.go", "func VerifyToken() bool { return false }", "VerifyToken")
    res2 = _sync(g, [f1b, f2], tree=T2)
    assert res2["in_sync"] is True and res2["indexed_files"] == 2, res2
    assert len(emb.calls) == 2 and emb.calls[-1] == [c["content"] for c in f1b["chunks"]], emb.calls
    assert len(driver.chunks(tree_id=T1)) == 3, "second checkout overwrote the first"
    assert _sync(g, [f1, f2, fz])["in_sync"] is True, "first checkout's root hash changed"

    # Search sees only its own checkout, and path_prefix matches whole segments.
    hits = asyncio.run(code_index.search_code(g, REPO, T1, "verify jwt token", "internal/auth/", 5))
    paths = [h["rel_path"] for h in hits["hits"]]
    assert paths == ["internal/auth/jwt.go"], hits
    assert "return true" in hits["hits"][0]["content"], "result from the other checkout"
    assert set(hits["hits"][0]["channels"]) == {"bm25", "vector"}, hits
    assert hits["indexed_files"] == 3 and hits["server_root_hash"] == _root(f1, f2, fz)
    hits2 = asyncio.run(code_index.search_code(g, REPO, T2, "verify jwt token", "", 5))
    assert all("return false" in h["content"] for h in hits2["hits"] if "jwt" in h["rel_path"])
    assert asyncio.run(code_index.search_code(g, OTHER_REPO, T1, "verify token"))["hits"] == []

    # A changed file replaces its chunks; a shrunk file loses the extra ones.
    f2_big = _file("internal/cache/lru.go", "func EvictOldest() int", "EvictOldest", n_chunks=3)
    _sync(g, [f1, f2_big, fz])
    f2_small = _file("internal/cache/lru.go", "func EvictOldest() uint", "EvictOldest", n_chunks=1)
    _sync(g, [f1, f2_small, fz])
    lru = [n for n in driver.chunks() if n["rel_path"] == "internal/cache/lru.go"]
    assert [n["chunk_index"] for n in lru] == [0], lru
    assert len([n for n in driver.chunks(tree_id=T2) if n["rel_path"].endswith("lru.go")]) == 1

    # Deletes are scoped to the checkout too.
    res3 = _sync(g, [], deleted=["internal/authz/policy.go"], root=_root(f1, f2_small))
    assert res3["in_sync"] is True and res3["indexed_files"] == 2, res3
    assert not [n for n in driver.chunks() if "authz" in n["rel_path"]]
    print("OK  sync per (repo_key, tree_id): reuse, retry no-op, isolation, segment prefix")


def check_rejected_and_server_hash() -> None:
    _reset()
    driver, emb = FakeNeo4j(), FakeEmbedder()
    g = _graphiti(driver, emb)
    ok = _file("ok.go", "package ok")
    bad = [_file(".envrc", "export AWS_SECRET=1"), _file("dir\\odd.go", "x"),
           _file(" lead.go", "y"), _file("credentials.go", "z")]
    dup = _file("dup.go", "d", n_chunks=2)
    dup["chunks"][1]["chunk_index"] = 0
    res = _sync(g, [ok, *bad, dup], deleted=["../escape.go"], root=_root(ok))
    assert res["in_sync"] is True and res["indexed_files"] == 1, res
    assert sorted(r["rel_path"] for r in res["rejected_paths"]) == sorted(
        [".envrc", "dir\\odd.go", " lead.go", "credentials.go", "dup.go", "../escape.go"]), res
    assert all(r["reason"] for r in res["rejected_paths"])
    assert {n["rel_path"] for n in driver.nodes} == {"ok.go"}

    # The server hashes content itself: a forged content_sha256 cannot poison reuse.
    forged = _file("a.go", "AAA")
    forged["chunks"][0]["content_sha256"] = _sha("BBB part0")
    _sync(g, [ok, forged])
    node = next(n for n in driver.nodes if n["rel_path"] == "a.go")
    assert node["content_sha256"] == _sha("AAA part0"), node
    calls = len(emb.calls)
    _sync(g, [_file("b.go", "BBB")], tree=T2)
    assert len(emb.calls) == calls + 1, "BBB reused the vector of a forged hash"
    print("OK  invalid/secret/duplicate paths skipped and reported; server-computed content hash")


def check_embedding_failure_and_model_change() -> None:
    _reset()
    driver, emb = FakeNeo4j(), FakeEmbedder()
    g = _graphiti(driver, emb)
    f1, f2 = _file("a.go", "func A token"), _file("b.go", "func B cache")

    emb.broken = True
    res = _sync(g, [f1, f2])
    assert res["in_sync"] is False and res["pending_embeddings"] == 2, res
    assert res["server_root_hash"] == _root(f1, f2)
    assert _diff(g, [f1, f2])["missing_or_changed"] == ["a.go", "b.go"]

    emb.broken = False
    res = _sync(g, [f1, f2])
    assert res["in_sync"] is True and res["pending_embeddings"] == 0, res
    assert _diff(g, [f1, f2]) == {"missing_or_changed": [], "extra_on_server": [], "rejected_paths": []}

    # A timeout counts as a failure, not a hang.
    code_index.EMBED_TIMEOUT_SECONDS, saved = 0.05, code_index.EMBED_TIMEOUT_SECONDS
    emb.delay = 0.5
    try:
        res = _sync(g, [f1, f2, _file("c.go", "func C")])
        assert res["in_sync"] is False and res["pending_embeddings"] == 1, res
    finally:
        code_index.EMBED_TIMEOUT_SECONDS, emb.delay = saved, 0.0
    assert _sync(g, [], deleted=["c.go"], root=_root(f1, f2))["in_sync"] is True

    # Model change: kode's no-change sync reports stale files, diff names them, and the push
    # re-embeds them (no reuse across models).
    settings.embedder_model = "embed-v2"
    res = _sync(g, [], root=_root(f1, f2))
    assert res["in_sync"] is False and res["pending_embeddings"] == 2, res
    assert _diff(g, [f1, f2])["missing_or_changed"] == ["a.go", "b.go"]
    calls = len(emb.calls)
    assert _sync(g, [f1, f2])["in_sync"] is True
    assert len(emb.calls) == calls + 1
    assert all(n["embedding_model"] == "embed-v2" for n in driver.chunks())

    # Dimension change under the same model name: the vector index is recreated and the files
    # embedded with the old dimension report stale until pushed again.
    emb.dim = 3
    hits = asyncio.run(code_index.search_code(g, REPO, T1, "func token"))
    assert driver.vector_dims == 3, driver.vector_dims
    res = _sync(g, [], root=_root(f1, f2))
    assert res["in_sync"] is False and res["pending_embeddings"] == 2, res
    assert _sync(g, [f1, f2])["in_sync"] is True
    assert all(len(n["embedding"]) == 3 for n in driver.chunks())
    hits = asyncio.run(code_index.search_code(g, REPO, T1, "func token"))
    assert "vector" in hits["hits"][0]["channels"], hits
    print("OK  embedding failure/timeout and model or dimension change report not in sync")


def check_vector_size_after_a_restart() -> None:
    """EMBEDDING_DIM was changed and the server started again: the first diff says so. A start
    without such a change never does, also not when a model answers with fewer numbers than set."""
    _reset()
    driver, emb = FakeNeo4j(), FakeEmbedder(dim=2)
    g = _graphiti(driver, emb)
    f = _file("a.go", "func A token")
    _sync(g, [f])

    def start_again(dim: int) -> None:
        emb.dim = dim
        code_index._indexes_ready, code_index._vector_dim, code_index._embed_dim = False, 0, 0
        asyncio.run(code_index.init_code_indexes(driver))
        asyncio.run(code_index.ask_vector_size(g))

    start_again(2)
    assert _diff(g, [f])["missing_or_changed"] == [] and _sync(g, [], root=_root(f))["in_sync"] is True
    emb.broken = True
    start_again(2)
    assert _diff(g, [f])["missing_or_changed"] == [], "an embedder that is away made the code stale"
    emb.broken = False
    start_again(3)
    assert _diff(g, [f])["missing_or_changed"] == ["a.go"]
    res = _sync(g, [], root=_root(f))
    assert res["in_sync"] is False and res["pending_embeddings"] == 1, res
    assert _sync(g, [f])["in_sync"] is True and driver.vector_dims == 3
    hits = asyncio.run(code_index.search_code(g, REPO, T1, "func token"))["hits"]
    assert "vector" in hits[0]["channels"], hits
    start_again(3)
    assert _diff(g, [f])["missing_or_changed"] == []
    print("OK  another vector size is seen at the next start, and only another one")


def check_search_without_tone_marks() -> None:
    _reset(model="")
    driver = FakeNeo4j()
    g = SimpleNamespace(driver=driver, embedder=None)
    _sync(g, [_file("queue.go", "// hàng đợi bị kẹt khi hết hạn"), _file("bao.go", "// bảo mật")])

    def found(query: str) -> list[str]:
        return [h["rel_path"] for h in asyncio.run(code_index.search_code(g, REPO, T1, query))["hits"]]

    # Neo4j fills the new index of a database that is there already. The old one answers meanwhile.
    driver.folded = "POPULATING"
    assert found("queue") == ["queue.go"] and found("hang doi") == []
    assert set(driver.asked) == {code_index.FULLTEXT_INDEX}, "Neo4j lets that search wait until it is filled"
    driver.folded = "ONLINE"
    assert found("hang doi") == found("hàng đợi") == ["queue.go"]
    assert found(unicodedata.normalize("NFD", "hàng đợi")) == ["queue.go"], "typed on a Mac"
    assert found("bao mat") == ["bao.go"] and found("báo") == [], "who types the marks means them"
    assert found("hang doi データベース") == ["queue.go"], "a letter of another script is no tone mark"
    _sync(g, [_file("mac.go", unicodedata.normalize("NFD", "// đã sửa lỗi"))])
    assert found("sửa lỗi") == found("sua loi") == ["mac.go"], "written with the marks apart"
    driver.fail = {code_index.FOLDED_INDEX}
    assert found("queue") == ["queue.go"] and found("hang doi") == []
    driver.fail = {"fulltext"}
    try:
        found("queue")
        raise AssertionError("no index answered, and it was told as no match")
    except code_index.SearchUnavailable:
        pass
    assert not any("awaitIndex" in q for q in driver.queries), "the start waits for the index"
    print("OK  a comment in Vietnamese is found without its tone marks")


def check_chunk_size() -> None:
    """A file in one long line, as bundlers write it, becomes chunks that /code/sync would take."""
    _reset(model="")
    driver = FakeNeo4j()
    g = SimpleNamespace(driver=driver, embedder=None)
    one_line = "var a='" + "đ" * 90_000 + "';"
    long_lines = "\n".join(f"var l{n}='{'x' * 30_000}';" for n in range(5))
    short = "\n".join(f"line {n}" for n in range(200))
    res = asyncio.run(code_index.index_raw_files(g, REPO, T1, [
        {"rel_path": "one.js", "content": one_line}, {"rel_path": "long.txt", "content": long_lines},
        {"rel_path": "short.txt", "content": short},
    ]))
    assert res["in_sync"] and not res["rejected_paths"], res
    chunks = {p: sorted((n for n in driver.chunks() if n["rel_path"] == p), key=lambda n: n["chunk_index"])
              for p in ("one.js", "long.txt", "short.txt")}
    assert max(len(n["content"].encode()) for n in driver.chunks()) <= 64 * 1024
    assert "".join(n["content"] for n in chunks["one.js"]) == one_line, "something was lost at a cut"
    assert "\n".join(n["content"] for n in chunks["long.txt"]) == long_lines
    assert [(n["start_line"], n["end_line"]) for n in chunks["long.txt"]] == [(1, 2), (3, 4), (5, 5)]
    assert [(n["start_line"], n["end_line"]) for n in chunks["short.txt"]] == [(1, 70), (66, 135), (131, 200)]
    print("OK  no chunk is larger than what /code/sync takes")


def check_refused_file_stays() -> None:
    """``replace_all`` drops the files that were not sent, and not one that was sent and refused."""
    _reset(model="")
    driver = FakeNeo4j()
    g = SimpleNamespace(driver=driver, embedder=None)

    def index(files: dict[str, str]) -> tuple[dict, set[str]]:
        res = asyncio.run(code_index.index_raw_files(
            g, REPO, T1, [{"rel_path": p, "content": c} for p, c in files.items()], replace_all=True))
        return res, {n["rel_path"] for n in driver.chunks()}

    index({"a.go": "package a", "big.go": "package a", "old.go": "package a"})
    # One that was taken before its name counted as a secret.
    code_index.is_secret_path, saved = lambda _: False, code_index.is_secret_path
    try:
        asyncio.run(code_index.index_raw_files(g, REPO, T1, [{"rel_path": ".env", "content": "KEY=1"}]))
    finally:
        code_index.is_secret_path = saved
    res, there = index({"a.go": "package b", "big.go": "x" * (code_index.MAX_RAW_FILE_BYTES + 1), ".env": "KEY=1"})
    assert there == {"a.go", "big.go"}, there
    assert res["in_sync"] and res["indexed_files"] == 2, res
    assert [r["rel_path"] for r in res["rejected_paths"]] == ["big.go", ".env"], res
    print("OK  a file whose new content is refused keeps what is known of it")


def check_two_at_once() -> None:
    """Another sync, or a delete, while the first one waits for the embedder."""
    from app.models.database import DBProject

    _reset()
    driver, emb = FakeNeo4j(), FakeEmbedder()
    g = _graphiti(driver, emb)
    b = _file("b.go", "func B")

    async def index(name: str, **kw) -> dict:
        return await code_index.index_raw_files(g, REPO, T1, [{"rel_path": name, "content": f"// {name}"}], **kw)

    async def race() -> list[dict]:
        await index("warm.go")
        emb.delay = 0.1
        first = asyncio.create_task(index("a.go"))
        await asyncio.sleep(0)  # it has asked for the checkout, and parses
        return await asyncio.gather(first, code_index.sync_files(g, REPO, T1, "", [b], []))

    first, _ = asyncio.run(race())
    assert first["in_sync"] is True, "the answer compares what is there with what was there before"
    assert asyncio.run(index("only.go", replace_all=True))["indexed_files"] == 1

    # The checkout of a repository that was never synced before, and is deleted meanwhile.
    async def deleted() -> dict:
        sync = asyncio.create_task(code_index.sync_files(g, OTHER_REPO, T1, _root(b), [b], []))
        while not code_index._locks:
            await asyncio.sleep(0)
        gone = await code_index.delete_repo(driver, OTHER_REPO)
        assert sync.done(), "the sync goes on after the delete was answered"
        return gone

    assert asyncio.run(deleted()) == {"deleted_chunks": 1, "deleted_files": 1}
    assert not driver.chunks(repo_key=OTHER_REPO)
    with SessionLocal() as s:
        assert s.query(DBCodeTree).filter_by(repo_key=OTHER_REPO).count() == 0
        assert s.query(DBProject).filter_by(id=OTHER_REPO).count() == 1, "that one goes with the project"
    assert not code_index._locks
    print("OK  a sync under way is counted by the one beside it, and does not outlive a delete")


def check_no_embedder_and_self_heal() -> None:
    _reset(model="")
    driver = FakeNeo4j()
    g = SimpleNamespace(driver=driver, embedder=None)
    f1 = _file("a.go", "x")
    assert _sync(g, [f1]) == {"in_sync": True, "server_root_hash": _root(f1), "indexed_files": 1,
                              "rejected_paths": [], "pending_embeddings": 0}
    # Neo4j lost the data while SQLite kept the manifest.
    driver.nodes.clear()
    res = _sync(g, [], root=_root(f1))
    assert res["in_sync"] is False and res["indexed_files"] == 0, res
    assert _diff(g, [f1])["missing_or_changed"] == ["a.go"]
    assert _sync(g, [f1])["in_sync"] is True and len(driver.chunks()) == 1
    print("OK  no embedder: root hash only; lost graph resets the manifest (self-heal)")


def check_search_failures_and_lucene() -> None:
    _reset()
    driver, emb = FakeNeo4j(), FakeEmbedder()
    g = _graphiti(driver, emb)
    _sync(g, [_file("a.go", "func token")])
    driver.fail = {"fulltext"}
    assert asyncio.run(code_index.search_code(g, REPO, T1, "token"))["hits"]
    driver.fail = {"fulltext", "vector"}
    try:
        asyncio.run(code_index.search_code(g, REPO, T1, "token"))
        raise AssertionError("expected SearchUnavailable")
    except code_index.SearchUnavailable:
        pass
    emb.broken, driver.fail = True, {"fulltext"}
    try:
        asyncio.run(code_index.search_code(g, REPO, T1, "token"))
        raise AssertionError("expected SearchUnavailable when the query embedding fails")
    except code_index.SearchUnavailable:
        pass
    assert code_index._lucene_query("Foo AND bar OR NOT baz(x) a") == "foo OR and OR bar OR or OR not OR baz"
    assert code_index._lucene_query("+-&|!(){}[]^\"~*?:\\/") == ""
    print("OK  search answers 503 only when every attempted channel failed; Lucene operators neutralised")


def check_concurrency() -> None:
    _reset()
    driver, emb = FakeNeo4j(delay=0.05), FakeEmbedder()
    emb.delay = 0.05
    g = _graphiti(driver, emb)
    files = [_file(f"f{i}.go", f"func F{i}", n_chunks=2) for i in range(5)]

    async def run():
        gaps: list[float] = []
        stop = False

        async def ticker():
            last = time.perf_counter()
            while not stop:
                await asyncio.sleep(0.01)
                now = time.perf_counter()
                gaps.append(now - last)
                last = now

        await code_index.init_code_indexes(driver)  # its schema mark is a write of its own
        tick = asyncio.create_task(ticker())

        # Another writer holds SQLite's write lock while both syncs run, past the moment they
        # commit: a commit made on the event loop would freeze it for the rest of the hold.
        def hold_lock():
            con = sqlite3.connect(_DB_PATH, timeout=30)
            con.execute("BEGIN IMMEDIATE")
            time.sleep(1.5)
            con.commit()
            con.close()

        holder = threading.Thread(target=hold_lock)
        holder.start()
        root = _root(*files)
        args = [[{**f, "chunks": [dict(c) for c in f["chunks"]]} for f in files] for _ in range(2)]
        results = await asyncio.gather(*(code_index.sync_files(g, REPO, T1, root, a, []) for a in args))
        holder.join()
        stop = True
        await tick
        return results, max(gaps)

    results, worst_gap = asyncio.run(run())
    assert all(r["in_sync"] for r in results), results
    ids = [n["chunk_id"] for n in driver.chunks()]
    assert len(ids) == 10 and len(set(ids)) == 10, f"duplicate chunks: {len(ids)}"
    assert len(emb.calls) == 1, "the second sync re-embedded what the first had stored"
    assert worst_gap < 0.2, f"event loop stalled {worst_gap:.3f}s"
    assert not code_index._locks, "pair lock entries leaked"
    print(f"OK  concurrent syncs of one checkout: no duplicates, loop gap {worst_gap * 1000:.0f} ms")


def check_index_retry_and_legacy_purge() -> None:
    _reset()
    driver = FakeNeo4j()
    driver.nodes.append({"repo_key": REPO, "rel_path": "old.go", "content": "legacy", "chunk_index": 0})
    driver.fail = {"schema"}
    assert asyncio.run(code_index.init_code_indexes(driver)) is False
    driver.fail = set()
    _sync(_graphiti(driver), [_file("a.go", "x")])
    assert code_index._indexes_ready and not [n for n in driver.nodes if "tree_id" not in n]
    with SessionLocal() as s:
        assert s.get(DBSchemaMark, code_index._LEGACY_MARK) is not None
    qs = " ".join(driver.queries)
    for name in ("code_chunk_id", "code_chunk_tree", "code_chunk_sha", "code_chunk_fts"):
        assert name in qs, name
    assert "DROP INDEX code_chunk_repo_path IF EXISTS" in qs
    print("OK  schema creation retried on next use; first-version chunks purged once")


def check_migration() -> None:
    Base.metadata.drop_all(bind=engine)
    with engine.begin() as conn:
        conn.execute(text("CREATE TABLE code_files (repo_key VARCHAR, rel_path VARCHAR, sha256 VARCHAR, "
                          "PRIMARY KEY (repo_key, rel_path))"))
        conn.execute(text("INSERT INTO code_files VALUES ('r', 'a.go', 'x')"))
        conn.execute(text("CREATE TABLE code_embeddings (embedding_model VARCHAR, content_sha256 VARCHAR, "
                          "vector_json TEXT)"))
    before = set(os.listdir(_DB_DIR))
    init_db()
    insp = inspect(engine)
    assert "code_embeddings" not in insp.get_table_names()
    assert "tree_id" in {c["name"] for c in insp.get_columns("code_files")}
    assert "code_trees" in insp.get_table_names()
    assert any(n.startswith("code.db.bak-") for n in set(os.listdir(_DB_DIR)) - before), "no backup"
    init_db()  # idempotent, no second backup
    assert len([n for n in os.listdir(_DB_DIR) if ".bak-" in n]) == 1
    print("OK  old code tables backed up, dropped and recreated per checkout")


def check_routes() -> None:
    _reset()
    driver, emb = FakeNeo4j(), FakeEmbedder()
    g = _graphiti(driver, emb)
    app = FastAPI()
    app.include_router(code_routes.router)
    app.dependency_overrides[get_graphiti] = lambda: g
    client = TestClient(app)

    body = {"repo_key": REPO, "tree_id": T1, "client_root_hash": "", "upserts": [], "deleted_paths": []}
    assert client.post("/code/sync", json=body).status_code in (401, 403), "no auth accepted"

    app.dependency_overrides[verify_caller] = lambda: DBUser(username="t", role="admin")
    for field in ("upserts", "deleted_paths"):
        r = client.post("/code/sync", json={**body, field: None})
        assert r.status_code == 422, (field, r.status_code)
    assert client.post("/code/diff", json={"repo_key": REPO, "tree_id": T1, "files": None}).status_code == 422
    assert client.post("/code/sync", json={**body, "tree_id": "A" * 32}).status_code == 422
    assert client.post("/code/sync", json={k: v for k, v in body.items() if k != "tree_id"}).status_code == 422
    assert client.post("/code/sync", json={**body, "repo_key": "bad key"}).status_code == 400

    f = _file("a.go", "func token")
    too_big = dict(f, chunks=[dict(f["chunks"][0], content="x" * (64 * 1024 + 1))])
    assert client.post("/code/sync", json={**body, "upserts": [too_big]}).status_code == 422
    long_sym = dict(f, chunks=[dict(f["chunks"][0], symbol_name="s" * 513)])
    assert client.post("/code/sync", json={**body, "upserts": [long_sym]}).status_code == 422
    assert client.post("/code/sync", json={**body, "upserts": [f] * 201}).status_code == 422
    many = dict(f, chunks=[dict(f["chunks"][0], chunk_index=i) for i in range(2001)])
    assert client.post("/code/sync", json={**body, "upserts": [many]}).status_code == 422

    huge = b'{"repo_key": "' + b"x" * (8 * 1024 * 1024) + b'"}'
    r = client.post("/code/sync", content=huge, headers={"content-type": "application/json"})
    assert r.status_code == 413, r.status_code
    r = client.post("/code/sync", content=iter([huge[:4096], huge[4096:]]),
                    headers={"content-type": "application/json"})
    assert r.status_code == 413, f"chunked body not capped: {r.status_code}"

    good = _file("internal/auth/jwt.go", "func VerifyToken token")
    r = client.post("/code/sync", json={**body, "client_root_hash": _root(good),
                                        "upserts": [good, _file(".envrc", "SECRET=1")]})
    assert r.status_code == 200, r.text
    assert set(r.json()) == {"in_sync", "server_root_hash", "indexed_files", "rejected_paths",
                             "pending_embeddings"}
    assert r.json()["in_sync"] is True and r.json()["rejected_paths"][0]["rel_path"] == ".envrc"
    r = client.post("/code/sync", json={**body, "tree_id": T2, "client_root_hash": _root(good),
                                        "upserts": [good]})
    assert r.json()["in_sync"] is True
    r = client.post("/code/diff", json={"repo_key": REPO, "tree_id": T1,
                                        "files": [{"rel_path": "x.pem", "sha256": "1"}]})
    assert r.status_code == 200 and set(r.json()) == {"missing_or_changed", "extra_on_server", "rejected_paths"}
    assert r.json()["extra_on_server"] == ["internal/auth/jwt.go"] and r.json()["rejected_paths"]

    search = {"repo_key": REPO, "tree_id": T1, "query": "verify token", "limit": 5, "path_prefix": ""}
    r = client.post("/code/search", json=search)
    assert r.status_code == 200 and r.json()["hits"], r.text
    assert client.post("/code/search", json={**search, "limit": 21}).status_code == 422
    assert client.post("/code/search", json={**search, "path_prefix": "../x"}).status_code == 400
    driver.fail = {"fulltext", "vector"}
    assert client.post("/code/search", json=search).status_code == 503
    driver.fail = set()

    # Other repo, then DELETE one checkout, then the whole repo.
    client.post("/code/sync", json={**body, "repo_key": OTHER_REPO, "upserts": [good]})
    assert client.delete(f"/code/{REPO}/{'Z' * 32}").status_code == 422
    r = client.delete(f"/code/{REPO}/{T1}")
    assert r.status_code == 200 and r.json() == {"deleted_chunks": 1, "deleted_files": 1}, r.text
    assert not driver.chunks(tree_id=T1) and driver.chunks(tree_id=T2)
    assert client.post("/code/search", json={**search, "tree_id": T2}).json()["hits"]
    r = client.delete(f"/code/{REPO}")
    assert r.status_code == 200 and r.json()["deleted_chunks"] == 1, r.text
    assert not [n for n in driver.nodes if n["repo_key"] == REPO]
    assert driver.chunks(repo_key=OTHER_REPO), "delete of one repo touched another"
    with SessionLocal() as s:
        assert s.query(DBCodeFile).filter(DBCodeFile.repo_key == REPO).count() == 0
        assert s.query(DBCodeTree).filter(DBCodeTree.repo_key == REPO).count() == 0
    print("OK  routes: auth, 422 on null/limits, 413 (declared and chunked), rejected paths, DELETE")


def check_project_delete_removes_code() -> None:
    from app.models.database import DBProject
    from app.routes.projects import delete_project

    _reset()
    driver = FakeNeo4j()
    g = _graphiti(driver)
    real = driver.execute_query

    async def execute_query(query, **p):  # the project graph sweep is test_flush's business
        if "n.group_id" in query:
            return _R([])
        return await real(query, **p)

    driver.execute_query = execute_query
    db = SessionLocal()
    db.add(DBProject(id=REPO, name="r"))
    db.commit()
    _sync(g, [_file("a.go", "x")])
    _sync(g, [_file("a.go", "x")], repo=OTHER_REPO)
    out = asyncio.run(delete_project(REPO, confirm=REPO, graphiti=g,
                                     admin_user=DBUser(username="t"), db=db))
    db.close()
    assert out["deleted"]["rows"]["code_chunks"] == 1, out
    assert not [n for n in driver.nodes if n["repo_key"] == REPO] and driver.chunks(repo_key=OTHER_REPO)
    print("OK  deleting a project removes the code index of its repo_key")


def check_code_sync_creates_project() -> None:
    from app.models.database import DBProject

    _reset()
    g = _graphiti()
    with SessionLocal.begin() as s:
        s.add(DBProject(id=REPO, name="Kode"))
    _sync(g, [_file("a.go", "x")])
    _sync(g, [_file("a.go", "x")], repo=OTHER_REPO)
    _sync(g, [], deleted=["gone.go"], repo="code-only-deletes")
    raw_repo = "raw-files-repo"
    asyncio.run(code_index.index_raw_files(g, raw_repo, T1, [{"rel_path": "m.py", "content": "x = 1\n"}]))
    with SessionLocal() as s:
        names = {p.id: p.name for p in s.query(DBProject)}
    assert names == {REPO: "Kode", OTHER_REPO: OTHER_REPO, raw_repo: raw_repo}, names
    print("OK  /code/sync and /code/index-files create a project row for a code-only repo; names kept")


def check_embedding_batches_run_concurrently() -> None:
    _reset()
    emb = FakeEmbedder()
    emb.delay = 0.2
    g = _graphiti(embedder=emb)
    n_batches = 2 * settings.code_embed_concurrency + 1
    f = _file("big.go", "func Big() {}", n_chunks=code_index.EMBED_BATCH_SIZE * n_batches)
    started = time.perf_counter()
    res = _sync(g, [f])
    elapsed = time.perf_counter() - started
    assert res["in_sync"] and len(emb.calls) == n_batches, (res, len(emb.calls))
    # 3 waves of CODE_EMBED_CONCURRENCY batches: neither one after another nor all at once.
    assert emb.delay * 3 <= elapsed < emb.delay * (n_batches - 1), elapsed
    print(f"OK  {n_batches} embedding batches of one sync run "
          f"{settings.code_embed_concurrency} at a time ({elapsed:.2f}s)")


def check_slow_embedder_gets_smaller_batches() -> None:
    _reset()

    class OneByOne(FakeEmbedder):
        """Embeds a chunk after the other, whoever asks, as a model on a small machine does."""

        async def create_batch(self, texts):
            self.lock = getattr(self, "lock", None) or asyncio.Lock()
            async with self.lock:
                await asyncio.sleep(0.002 * len(texts))
            return await super().create_batch(texts)

    timeout, code_index.EMBED_TIMEOUT_SECONDS = code_index.EMBED_TIMEOUT_SECONDS, 0.3
    try:
        f = _file("big.go", "func Big() {}", n_chunks=code_index.EMBED_BATCH_SIZE * 16)
        g = _graphiti(embedder=OneByOne())
        rounds = 0
        while not _sync(g, [f])["in_sync"]:
            g.embedder.lock = None  # belongs to the loop of the last sync
            rounds += 1
            assert rounds < 12, f"never done, {code_index._embed_batch} at once"
        assert rounds > 0 and code_index._embed_batch < code_index.EMBED_BATCH_SIZE, rounds
        print(f"OK  a slow embedder gets {code_index._embed_batch} chunks at once and is done "
              f"after {rounds + 1} syncs")
    finally:
        code_index.EMBED_TIMEOUT_SECONDS = timeout
        code_index._embed_batch = code_index.EMBED_BATCH_SIZE


def check_list_repos_and_files() -> None:
    _reset()
    driver, emb = FakeNeo4j(), FakeEmbedder()
    g = _graphiti(driver, emb)
    f1 = _file("cmd/kode/main.go", "func main() {}", "main")
    f2 = _file("internal/ui/onboard.go", "func RunOnboarding() {}", "RunOnboarding")
    f3 = _file("app/main.py", "def create_app(): pass", "create_app")
    f3["language"] = "python"

    _sync(g, [f1, f2], tree=T1, repo=REPO)
    _sync(g, [f1], tree=T2, repo=REPO)
    _sync(g, [f3], tree=T1, repo=OTHER_REPO)

    listing = code_index.list_trees()
    assert listing["totals"]["repo_count"] == 2, listing
    assert listing["totals"]["tree_count"] == 3, listing
    assert listing["totals"]["file_count"] == 4, listing
    assert listing["totals"]["chunk_total"] == 4, listing
    assert listing["totals"]["pending_files"] == 0, listing

    only_repo = code_index.list_trees(REPO)
    assert len(only_repo["repos"]) == 1 and only_repo["repos"][0]["tree_count"] == 2, only_repo

    files = code_index.list_files(REPO, T1, query="onboard")
    assert files["total"] == 1 and files["files"][0]["rel_path"] == "internal/ui/onboard.go", files
    assert files["files"][0]["embedded"] is True and files["tree"]["file_count"] == 2, files

    py_files = code_index.list_files(OTHER_REPO, T1, query="python")
    assert py_files["total"] == 1 and py_files["files"][0]["rel_path"] == "app/main.py", py_files
    print("OK  list_trees and list_files return exact SQLite manifest summaries and filters")


def check_scoped_vector_starvation_rescue() -> None:
    """When 1,050 chunks from another repo crowd out global HNSW top-1000, search_code falls back
    to _SCOPED_VECTOR_CYPHER and recovers 100% of the small repo's vector hits."""
    _reset()
    driver, emb = FakeNeo4j(), FakeEmbedder(dim=2)
    g = _graphiti(driver, emb)
    target = _file("internal/auth/token.go", "func ValidateSessionCookie() bool", "ValidateSessionCookie")
    assert _sync(g, [target])["in_sync"] is True

    # Crowd out k=1000 with 1,050 identical-direction vectors belonging to OTHER_REPO.
    q_vec = asyncio.run(emb.create_batch(["completely_unmatched_bm25_phrase"]))[0]
    for i in range(1050):
        driver.nodes.append({
            "chunk_id": f"{OTHER_REPO}/{T1}/noise/f{i}.go#0",
            "repo_key": OTHER_REPO,
            "tree_id": T1,
            "rel_path": f"noise/f{i}.go",
            "chunk_index": 0,
            "symbol_name": f"Noise{i}",
            "symbol_kind": "func",
            "start_line": 1,
            "end_line": 3,
            "content": "noise",
            "content_sha256": f"n-{i}",
            "embedding_model": settings.embedder_model,
            "embedding_dim": 2,
            "embedding": list(q_vec),
        })

    out = asyncio.run(code_index.search_code(g, REPO, T1, "completely_unmatched_bm25_phrase", limit=3))
    assert len(out["hits"]) == 1 and out["hits"][0]["rel_path"] == "internal/auth/token.go", out
    assert out["hits"][0]["channels"] == ["vector"], out
    print("OK  scoped cosine vector fallback rescues small repo from 1,050-chunk global HNSW dilution")


def main() -> None:
    os.environ["RERANKER_MODEL"] = ""
    settings.reranker_model = ""
    check_secret_names()
    check_path_rules()
    check_root_hash_vector()
    check_sync_reuse_and_isolation()
    check_rejected_and_server_hash()
    check_embedding_failure_and_model_change()
    check_vector_size_after_a_restart()
    check_search_without_tone_marks()
    check_chunk_size()
    check_refused_file_stays()
    check_two_at_once()
    check_no_embedder_and_self_heal()
    check_search_failures_and_lucene()
    check_concurrency()
    check_index_retry_and_legacy_purge()
    check_migration()
    check_routes()
    check_project_delete_removes_code()
    check_code_sync_creates_project()
    check_slow_embedder_gets_smaller_batches()
    check_embedding_batches_run_concurrently()
    check_list_repos_and_files()
    check_scoped_vector_starvation_rescue()
    print("test_code: OK")


if __name__ == "__main__":
    main()
