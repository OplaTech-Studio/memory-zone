"""Smoke test of the code index against a real Neo4j 5.26+. Skipped unless MZ_NEO4J_TEST_URI is set.

    MZ_NEO4J_TEST_URI=bolt://localhost:7687 MZ_NEO4J_TEST_PASSWORD=... python -m app.test_code_neo4j

Use a DISPOSABLE database: the vector index code_chunk_vec is server-wide, and this test creates
it with MZ_NEO4J_TEST_DIM dimensions (default 8), recreating it if it has another size.

Runs the schema statements, sync (UNWIND write + embedding reuse), bm25 and vector search
(db.index.vector.queryNodes), the self-heal probe and both deletes, and EXPLAINs the lookups
whose index use cannot be checked without a server.
"""

import asyncio
import hashlib
import os
import sys
import tempfile
import unicodedata
import uuid

URI = os.environ.get("MZ_NEO4J_TEST_URI", "")
if not URI:
    print("test_code_neo4j: skipped (set MZ_NEO4J_TEST_URI to run against a disposable Neo4j)")
    sys.exit(0)

os.environ.setdefault("NEO4J_PASSWORD", "x")
os.environ.setdefault("ADMIN_PASSWORD", "x")
os.environ.setdefault("JWT_SECRET_KEY", "t" * 32)
os.environ["DATABASE_URL"] = f"sqlite:///{os.path.join(tempfile.mkdtemp(), 'code.db')}"

from types import SimpleNamespace  # noqa: E402

from graphiti_core.driver.neo4j_driver import Neo4jDriver  # noqa: E402

from app.config import settings  # noqa: E402
from app.models.database import Base, engine  # noqa: E402
from app.services import code_graph, code_index  # noqa: E402

DIM = int(os.environ.get("MZ_NEO4J_TEST_DIM", "8"))
REPO = f"smoke-{uuid.uuid4().hex[:12]}"
T1, T2 = uuid.uuid4().hex, uuid.uuid4().hex


class Embedder:
    def __init__(self) -> None:
        self.calls = 0
        self.down = False

    async def create_batch(self, texts):
        if self.down:
            raise ConnectionError("embedder is away")
        self.calls += 1
        out = []
        for t in texts:
            d = hashlib.sha256(t.lower().encode()).digest()
            v = [b / 255 for b in d[:DIM]] + [0.0] * max(0, DIM - 32)
            v[0] = 5.0 if "token" in t.lower() else 0.0
            out.append(v)
        return out


def _file(rel, content, symbol):
    return {"rel_path": rel, "sha256": hashlib.sha256(content.encode()).hexdigest(), "language": "go",
            "chunks": [{"chunk_index": 0, "symbol_name": symbol, "symbol_kind": "func",
                        "start_line": 1, "end_line": 3, "content": content}]}


def _ops(plan) -> set[str]:
    if not plan:
        return set()
    out = {plan.get("operatorType", "").split("@")[0]}
    for child in plan.get("children", []):
        out |= _ops(child)
    return out


async def _explain(driver, query, **params) -> set[str]:
    res = await driver.execute_query("EXPLAIN " + query, **params)
    return _ops(res.summary.plan)


async def main() -> None:
    Base.metadata.create_all(bind=engine)
    settings.embedder_model = "smoke-embed"
    driver = Neo4jDriver(URI, os.environ.get("MZ_NEO4J_TEST_USER", "neo4j"),
                         os.environ.get("MZ_NEO4J_TEST_PASSWORD", ""))
    emb = Embedder()
    g = SimpleNamespace(driver=driver, embedder=emb)
    try:
        assert await code_index.init_code_indexes(driver), "schema statements failed"
        print("OK  schema: constraint, range, full-text indexes")

        f1 = _file("internal/auth/jwt.go", "func VerifyToken() bool { return true }", "VerifyToken")
        f2 = _file("internal/authz/policy.go", 'package authz\nimport "example.com/app/internal/auth"\n'
                   "func Allow() bool { return auth.VerifyToken() }", "Allow")
        root = code_index.compute_root_hash({f["rel_path"]: f["sha256"] for f in (f1, f2)})
        res = await code_index.sync_files(g, REPO, T1, root, [f1, f2], [])
        assert res["in_sync"] and res["pending_embeddings"] == 0, res
        calls = emb.calls
        f1b = _file("internal/auth/jwt.go", "func VerifyToken() bool { return true }", "VerifyToken")
        res = await code_index.sync_files(g, REPO, T2, code_index.compute_root_hash(
            {f1b["rel_path"]: f1b["sha256"]}), [f1b], [])
        assert res["in_sync"] and emb.calls == calls, "identical chunk was embedded again"
        print("OK  sync: UNWIND write, vector index created, embedding reused across checkouts")

        await driver.execute_query("CALL db.awaitIndexes(120)")
        for _ in range(20):  # full-text refresh is near-real-time, not immediate
            out = await code_index.search_code(g, REPO, T1, "VerifyToken", "internal/auth", 5)
            if out["hits"] and "bm25" in out["hits"][0]["channels"]:
                break
            await asyncio.sleep(0.5)
        hit = out["hits"][0]
        assert hit["rel_path"] == "internal/auth/jwt.go", out
        assert {"bm25", "vector"} <= set(hit["channels"]), out
        assert all(h["rel_path"].startswith("internal/auth/") for h in out["hits"]), out
        print("OK  search: bm25 + vector (queryNodes), prefix matches whole segments")

        # A comment asked for without its tone marks, with an index that comes to a database that is
        # there already, as after an update.
        t_vi = uuid.uuid4().hex
        await driver.execute_query(f"DROP INDEX {code_index.FOLDED_INDEX}")
        vi = _file("queue.go", "// hàng đợi bị kẹt khi hết hạn", "Run")
        await code_index.sync_files(g, REPO, t_vi, "", [vi], [])
        emb.down = True

        async def by_words(query: str) -> list[str]:
            for _ in range(20):
                out = await code_index.search_code(g, REPO, t_vi, query)
                if out["hits"]:
                    break
                await asyncio.sleep(0.5)
            return [h["rel_path"] for h in out["hits"]]

        code_index._folded_filled = False
        assert await by_words("run") == ["queue.go"], "nothing is found while the index is missing"
        code_index._indexes_ready = False
        assert await code_index.init_code_indexes(driver)
        res = await driver.execute_query("SHOW FULLTEXT INDEXES YIELD name WHERE name STARTS WITH 'code_chunk_fts'")
        assert len(res.records) == 2, "Neo4j took the folded index for the other one"
        await driver.execute_query("CALL db.awaitIndexes(120)")
        assert await by_words("hang doi") == await by_words("hàng đợi") == ["queue.go"]
        assert (await code_index.search_code(g, REPO, t_vi, "hãng"))["hits"] == []
        apart = _file("mac.go", unicodedata.normalize("NFD", "// đã sửa lỗi"), "Fix")
        await code_index.sync_files(g, REPO, t_vi, "", [apart], [])
        assert await by_words("sửa lỗi") == await by_words("sua loi") == ["mac.go"], "marks apart from their letters"
        emb.down = False
        await code_index.delete_tree(driver, REPO, t_vi)
        print("OK  search: a comment is found without its tone marks")

        insp = await code_graph.inspect_symbol(g, REPO, T1, "VerifyToken", include_memory=False)
        assert [c["symbol_name"] for c in insp["callers"]] == ["Allow"], insp
        cg = await code_graph.get_checkout_graph(driver, REPO, T1, mode="symbols")
        assert cg["counts"]["edge_count"] == 1, cg
        print("OK  code_graph: :CALLS edge created and traversed")

        # Verify _SCOPED_VECTOR_CYPHER uses NodeIndexSeek on code_chunk_tree (never NodeByLabelScan)
        # and executes real Neo4j 5.26 vector.similarity.cosine().
        ops = await _explain(
            driver, code_index._SCOPED_VECTOR_CYPHER,
            repo_key=REPO, tree_id=T1, model="smoke-embed", prefix="",
            qvec=[0.1] * DIM, limit=5,
        )
        print("    scoped-vector plan:", sorted(ops))
        assert any("IndexSeek" in o for o in ops) and "NodeByLabelScan" not in ops, ops
        scoped_direct = await driver.execute_query(
            code_index._SCOPED_VECTOR_CYPHER,
            repo_key=REPO, tree_id=T1, model="smoke-embed", prefix="",
            qvec=[1.0] + [0.0] * (DIM - 1), limit=5,
        )
        assert len(scoped_direct.records) == 2, scoped_direct.records

        # Verify Go implicit :IMPLEMENTS edge creation and traversal on real Neo4j 5.26.
        t3 = uuid.uuid4().hex
        await code_index.index_raw_files(
            graphiti=g,
            repo_key=REPO,
            tree_id=t3,
            files=[
                {
                    "rel_path": "internal/store/iface.go",
                    "content": "package store\ntype Store interface {\n Save(k string) error\n Load(k string) string\n}\n",
                },
                {
                    "rel_path": "internal/sqlite/store.go",
                    "content": (
                        "package sqlite\ntype SQLStore struct{}\n"
                        "func (s *SQLStore) Save(k string) error { return nil }\n"
                        "func (s *SQLStore) Load(k string) string { return k }\n"
                    ),
                },
            ],
            replace_all=True,
        )
        insp_iface = await code_graph.inspect_symbol(g, REPO, t3, "Store", include_memory=False)
        assert [x["symbol_name"] for x in insp_iface["implemented_by"]] == ["SQLStore"], insp_iface
        await code_index.delete_tree(driver, REPO, t3)
        print("OK  scoped vector cosine + :IMPLEMENTS verified on Neo4j 5.26")

        # Multi-batch sync must materialise the same edges as one batch on real Neo4j too.
        from app.test_code_graph import MULTI_BATCH, graph_edges, sync_multi_batch

        async def edges_of(t: str) -> set:
            res = await driver.execute_query(
                "MATCH (a:CodeChunk {repo_key: $r, tree_id: $t})-[e]->(b:CodeChunk) "
                "RETURN a.chunk_id AS a, type(e) AS k, coalesce(e.symbol, e.interface, '') AS s, "
                "b.chunk_id AS b", r=REPO, t=t)
            return graph_edges((r["a"], r["k"], r["b"], r["s"]) for r in res.records)

        t_one, t_many = uuid.uuid4().hex, uuid.uuid4().hex
        await sync_multi_batch(g, REPO, t_one, t_many)
        one = await edges_of(t_one)
        assert one and one == await edges_of(t_many), one ^ await edges_of(t_many)
        await code_index.delete_tree(driver, REPO, t_one)
        print(f"OK  multi-batch sync: same {len(one)} edges as one batch on Neo4j")

        # So must a type that loses a method in another file, and an import whose package has another
        # first file, once more after a sync that only deletes.
        files = {rel: src for batch in MULTI_BATCH for rel, src in batch}
        for write, gone in (
            ({"internal/sqlite/store_load.go": "package sqlite\n\nfunc Helper(k string) error { return nil }\n",
              "internal/store/a.go": "package store\n\nconst A = 1\n"}, []),
            ({}, ["internal/store/a.go"]),
        ):
            files = {rel: src for rel, src in {**files, **write}.items() if rel not in gone}
            t_new = uuid.uuid4().hex
            for t, some, less in ((t_many, write, gone), (t_new, files, [])):
                await code_index.index_raw_files(
                    g, REPO, t, [{"rel_path": r, "content": c} for r, c in some.items()], less)
            fresh, here = await edges_of(t_new), await edges_of(t_many)
            assert fresh == here != one, f"left behind: {here - fresh}, missing: {fresh - here}"
            seen = await code_graph.inspect_symbol(g, REPO, t_many, "Open", "internal/store", False)
            assert seen["imported_by"] == ["cmd/app/main.go", "internal/mem/mem.go"], seen["imported_by"]
            seen = await code_graph.inspect_symbol(g, REPO, t_many, "MemStore", "", False)
            assert seen["imports"] == [f"internal/store/{'a' if write else 'cache'}.go"], seen["imports"]
            await code_index.delete_tree(driver, REPO, t_new)
        await code_index.delete_tree(driver, REPO, t_many)
        print("OK  edges between unchanged files follow a method, a first file and a deletion on Neo4j")

        ops = await _explain(driver, code_index._DELETE_TREE_CYPHER, repo_key=REPO, tree_id=T1, batch=1)
        print("    delete-tree plan:", sorted(ops))
        assert any("IndexSeek" in o or "IndexScan" in o for o in ops), "checkout lookups scan the label"
        ops = await _explain(driver, code_index._REUSE_CYPHER, shas=["x"], model="m", dim=DIM)
        print("    reuse plan:", sorted(ops))
        assert any("IndexSeek" in o for o in ops), "embedding reuse does not use code_chunk_sha"
        ops = await _explain(driver, code_index._WRITE_CYPHER, repo_key=REPO, tree_id=T1,
                             paths=["a"], rows=[])
        print("    write plan:", sorted(ops))
        assert any("IndexSeek" in o for o in ops), "per-file delete does not use code_chunk_tree"

        # Per-row relink lookups must seek: an index scan there runs once per row over every
        # repository's chunks.
        for name in ("_RELINK_CALLS_CYPHER", "_DROP_CALLS_CYPHER", "_DROP_IMPLEMENTS_CYPHER",
                     "_DROP_IMPORTS_CYPHER",
                     "_RELINK_EXPLICIT_IMPLEMENTS_CYPHER", "_RELINK_GO_IMPLEMENTS_CYPHER",
                     "_RELINK_IMPORTS_CYPHER", "_STORED_CHUNKS_CYPHER", "_SET_GRAPH_FIELDS_CYPHER"):
            ops = await _explain(driver, getattr(code_index, name), repo_key=REPO, tree_id=T1,
                                 changed_paths=["a"], touched_symbols=["x"], edges=[], ids=["x"],
                                 paths=["a"], rows=[])
            assert not ops & {"NodeIndexScan", "NodeByLabelScan", "AllNodesScan"}, (name, ops)
        # Once per relink, one checkout: a code_chunk_tree seek, never the label.
        for name in ("_SYMBOL_TABLE_CYPHER", "_CALLERS_CYPHER", "_FILE_ANCHORS_CYPHER", "_IMPORT_EDGES_CYPHER",
                     "_DROP_SYMBOL_EDGES_CYPHER"):
            ops = await _explain(driver, getattr(code_index, name), repo_key=REPO, tree_id=T1,
                                 all=False, changed_paths=["a"], touched_symbols=["x"], batch=1)
            assert any("IndexSeek" in o for o in ops) and "NodeByLabelScan" not in ops, (name, ops)
        print("OK  relink lookups plan index seeks only")

        # Real kode chunks (excerpts, kode's labels and redaction): import-aware :CALLS, Go
        # :IMPLEMENTS, and a legacy graph rebuilt in place.
        from app.test_code_kode import check_kode_graph, sync_kode_fixture
        t_kode = uuid.uuid4().hex
        await sync_kode_fixture(g, REPO, t_kode)
        await check_kode_graph(g, REPO, t_kode)
        await driver.execute_query(
            "MATCH (c:CodeChunk {repo_key: $r, tree_id: $t})-[e:CALLS|IMPLEMENTS]->() DELETE e",
            r=REPO, t=t_kode)
        out = await code_index.relink_tree(driver, REPO, t_kode)
        assert out["relinked"], out
        await check_kode_graph(g, REPO, t_kode)
        await code_index.delete_tree(driver, REPO, t_kode)
        print("OK  kode checkout graph and relink on Neo4j")

        out = await code_index.delete_tree(driver, REPO, T1)
        assert out["deleted_chunks"] == 2 and out["deleted_files"] == 2, out
        out = await code_index.delete_repo(driver, REPO)
        assert out["deleted_chunks"] == 1, out
        res = await driver.execute_query(
            "MATCH (c:CodeChunk {repo_key: $r}) RETURN count(c) AS n", r=REPO)
        assert res.records[0]["n"] == 0
        print("OK  delete one checkout, then the repo")
    finally:
        await driver.execute_query(
            "MATCH (c:CodeChunk {repo_key: $r}) DETACH DELETE c", r=REPO)
        await driver.close()
    print("test_code_neo4j: OK")


if __name__ == "__main__":
    asyncio.run(main())
