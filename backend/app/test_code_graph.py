"""Self-check for deterministic Tree-sitter AST, Code Graph (:CALLS, :IMPORTS_FILE),
query-time Memory <-> Code cross-linking, unified /memory/context budget assembly, and one shared
query run for concurrent identical /graph requests.

Run with: python -m app.test_code_graph
"""

import asyncio
import os
import tempfile
from types import SimpleNamespace

os.environ.setdefault("NEO4J_PASSWORD", "x")
os.environ.setdefault("ADMIN_PASSWORD", "x")
os.environ.setdefault("JWT_SECRET_KEY", "t" * 32)
_DB_DIR = tempfile.mkdtemp()
os.environ["DATABASE_URL"] = f"sqlite:///{os.path.join(_DB_DIR, 'code_graph.db')}"

from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from app.auth import verify_caller  # noqa: E402
from app.config import settings  # noqa: E402
from app.dependencies import get_graphiti  # noqa: E402
from app.groups import register_group  # noqa: E402
from app.models.database import Base, DBUser, engine, init_db  # noqa: E402
from app.routes import code as code_routes  # noqa: E402
from app.routes.memory import _assemble_context, _estimate_tokens, _gather_code_context  # noqa: E402
from app.eval_benchmark import fake_code_graph_query  # noqa: E402
from app.services import code_ast, code_graph, code_index  # noqa: E402

REPO = "kode-11112222333344445555666677778888"
OTHER_REPO = "kode-99990000aaaabbbbccccddddeeeeffff"
T1 = "a" * 32
T2 = "b" * 32


class _R:
    def __init__(self, records):
        self.records = records


class GraphAwareFakeNeo4j:
    """Evaluates both code_index and code_graph Cypher queries faithfully in-memory."""

    def __init__(self) -> None:
        self.nodes: list[dict] = []
        # (src_chunk_id, rel_type, dst_chunk_id, symbol_or_empty)
        self.edges: set[tuple[str, str, str, str]] = set()
        # Graphiti memory rows: (group_id, uuid, name, fact, src_name, dst_name, expired_at)
        self.memory_facts: list[dict] = []

    def _drop_dead(self, dead_ids: set[str]) -> None:
        if dead_ids:
            self.edges = {e for e in self.edges if e[0] not in dead_ids and e[2] not in dead_ids}

    def _by_id(self) -> dict[str, dict]:
        return {n["chunk_id"]: n for n in self.nodes}

    async def execute_query(self, query: str, **p):
        q = " ".join(query.split())
        if q.startswith(("CREATE ", "DROP ", "SHOW INDEXES")):
            return _R([])

        rows = fake_code_graph_query(self.nodes, self.edges, q, p)
        if rows is not None:
            return _R(rows)

        if q.startswith("CALL () {"):
            rk, tid = p["repo_key"], p["tree_id"]
            paths = set(p["paths"])
            dead = {
                n["chunk_id"]
                for n in self.nodes
                if n.get("repo_key") == rk and n.get("tree_id") == tid and n.get("rel_path") in paths
            }
            self.nodes = [n for n in self.nodes if n["chunk_id"] not in dead]
            self._drop_dead(dead)
            for row in p["rows"]:
                self.nodes.append({k: v for k, v in row.items() if v is not None})
            return _R([])

        if "DETACH DELETE c RETURN count(*) AS n" in q:
            rk = p.get("repo_key")
            tid = p.get("tree_id")
            if rk is None:
                doomed = [n for n in self.nodes if n.get("tree_id") is None][: p["batch"]]
            elif tid is None:
                doomed = [n for n in self.nodes if n.get("repo_key") == rk][: p["batch"]]
            else:
                doomed = [
                    n for n in self.nodes if n.get("repo_key") == rk and n.get("tree_id") == tid
                ][: p["batch"]]
            dead = {n["chunk_id"] for n in doomed if "chunk_id" in n}
            self._drop_dead(dead)
            self.nodes = [n for n in self.nodes if not any(n is d for d in doomed)]
            return _R([{"n": len(doomed)}])

        if "RETURN c.chunk_index AS chunk_index LIMIT 1" in q:
            rk, tid = p["repo_key"], p["tree_id"]
            hits = [n for n in self.nodes if n.get("repo_key") == rk and n.get("tree_id") == tid]
            return _R([{"chunk_index": hits[0]["chunk_index"]}] if hits else [])

        if "MERGE (src)-[:IMPORTS_FILE]->(dst)" in q:
            rk, tid = p["repo_key"], p["tree_id"]
            anchors = {
                n["rel_path"]: n["chunk_id"]
                for n in self.nodes
                if n.get("repo_key") == rk and n.get("tree_id") == tid and n.get("is_file_anchor")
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
                changed = set(p["changed_paths"])
                touched = set(p["touched_symbols"])
                tree_nodes = [n for n in self.nodes if n.get("repo_key") == rk and n.get("tree_id") == tid]
                for impl in tree_nodes:
                    impls = impl.get("implements") or []
                    in_changed = impl["rel_path"] in changed
                    if not impls or (not in_changed and not any(s in touched for s in impls)):
                        continue
                    for iface_sym in impls:
                        for iface in tree_nodes:
                            if (
                                iface.get("symbol_name") == iface_sym
                                and iface.get("symbol_kind") in ("interface", "class", "type")
                                and iface["chunk_id"] != impl["chunk_id"]
                                and (in_changed or iface["rel_path"] in changed)
                            ):
                                self.edges.add((impl["chunk_id"], "IMPLEMENTS", iface["chunk_id"], iface_sym))
            return _R([])

        if "db.index.fulltext.queryNodes" in q:
            rk, tid, pref = p["repo_key"], p["tree_id"], p["prefix"]
            tokens = p["q"].split(" OR ")
            out = []
            for n in self.nodes:
                if n.get("repo_key") != rk or n.get("tree_id") != tid:
                    continue
                if pref and not (n["rel_path"] == pref or n["rel_path"].startswith(pref + "/")):
                    continue
                hay = f"{n['rel_path']} {n.get('symbol_name', '')} {n['content']}".lower()
                s = sum(1.0 for t in tokens if t in hay)
                if s:
                    out.append({**n, "score": s})
            out.sort(key=lambda r: -r["score"])
            return _R(out[: p["limit"]])

        # --- code_graph.py queries ---
        if "WHERE (c.symbol_name = $symbol OR c.rel_path = $symbol)" in q:
            rk, tid, sym, pref = p["repo_key"], p["tree_id"], p["symbol"], p["prefix"]
            hits = [
                n for n in self.nodes
                if n.get("repo_key") == rk and n.get("tree_id") == tid
                and (n.get("symbol_name") == sym or n.get("rel_path") == sym)
                and (not pref or n["rel_path"] == pref or n["rel_path"].startswith(pref + "/"))
            ]
            hits.sort(key=lambda n: (0 if n.get("symbol_name") == sym else 1, n["rel_path"], n["start_line"]))
            return _R(hits[: p["limit"]])

        if "toLower(c.symbol_name) CONTAINS $needle" in q:
            rk, tid, needle, pref = p["repo_key"], p["tree_id"], p["needle"], p["prefix"]
            hits = [
                n for n in self.nodes
                if n.get("repo_key") == rk and n.get("tree_id") == tid
                and (not pref or n["rel_path"] == pref or n["rel_path"].startswith(pref + "/"))
                and (needle in (n.get("symbol_name") or "").lower() or n["rel_path"].lower().endswith(needle))
            ]
            hits.sort(key=lambda n: (0 if (n.get("symbol_name") or "").lower() == needle else 1, n["rel_path"], n["start_line"]))
            return _R(hits[: p["limit"]])

        if "-[r:IMPLEMENTS]->(target:CodeChunk" in q:
            rk, tid, cids = p["repo_key"], p["tree_id"], set(p["chunk_ids"])
            by_id = self._by_id()
            rows = []
            for src_id, kind, dst_id, sym in self.edges:
                if kind == "IMPLEMENTS" and dst_id in cids and src_id != dst_id:
                    impl, target = by_id.get(src_id), by_id.get(dst_id)
                    if impl and target and impl["repo_key"] == rk and impl["tree_id"] == tid:
                        rows.append({**impl, "interface_name": sym})
            rows.sort(key=lambda r: (r["rel_path"], r["start_line"]))
            return _R(rows[: p["limit"]])

        if "-[r:IMPLEMENTS]->(iface:CodeChunk" in q:
            rk, tid, cids = p["repo_key"], p["tree_id"], set(p["chunk_ids"])
            by_id = self._by_id()
            rows = []
            for src_id, kind, dst_id, sym in self.edges:
                if kind == "IMPLEMENTS" and src_id in cids and src_id != dst_id:
                    source, iface = by_id.get(src_id), by_id.get(dst_id)
                    if source and iface and iface["repo_key"] == rk and iface["tree_id"] == tid:
                        rows.append({**iface, "interface_name": sym})
            rows.sort(key=lambda r: (r["rel_path"], r["start_line"]))
            return _R(rows[: p["limit"]])

        if "WHERE target.chunk_id IN $chunk_ids" in q:
            rk, tid, cids = p["repo_key"], p["tree_id"], set(p["chunk_ids"])
            by_id = self._by_id()
            rows = []
            for src_id, kind, dst_id, sym in self.edges:
                if kind == "CALLS" and dst_id in cids and src_id != dst_id:
                    caller, target = by_id.get(src_id), by_id.get(dst_id)
                    if caller and target and caller["repo_key"] == rk and caller["tree_id"] == tid:
                        rows.append({**caller, "called_symbol": sym})
            rows.sort(key=lambda r: (r["rel_path"], r["start_line"]))
            return _R(rows[: p["limit"]])

        if "WHERE source.chunk_id IN $chunk_ids" in q:
            rk, tid, cids = p["repo_key"], p["tree_id"], set(p["chunk_ids"])
            by_id = self._by_id()
            rows = []
            for src_id, kind, dst_id, sym in self.edges:
                if kind == "CALLS" and src_id in cids and src_id != dst_id:
                    source, callee = by_id.get(src_id), by_id.get(dst_id)
                    if source and callee and callee["repo_key"] == rk and callee["tree_id"] == tid:
                        rows.append({**callee, "called_symbol": sym})
            rows.sort(key=lambda r: (r["rel_path"], r["start_line"]))
            return _R(rows[: p["limit"]])

        outgoing = "AND src.rel_path IN $paths AND NOT dst.rel_path IN $paths" in q
        if outgoing or "AND dst.rel_path IN $paths AND NOT src.rel_path IN $paths" in q:
            rk, tid, paths = p["repo_key"], p["tree_id"], set(p["paths"])
            by_id = self._by_id()
            found: dict[str, int] = {}
            for src_id, kind, dst_id, _ in self.edges:
                if kind != "IMPORTS_FILE":
                    continue
                s, d = by_id.get(src_id), by_id.get(dst_id)
                if s and d and s["repo_key"] == rk and s["tree_id"] == tid:
                    here, there = (s["rel_path"], d["rel_path"]) if outgoing else (d["rel_path"], s["rel_path"])
                    if here in paths and there not in paths:
                        away = int(outgoing and here not in p["defs"])
                        found[there] = min(away, found.get(there, 1))
            ranked = sorted(found, key=lambda path: (found[path], path))
            return _R([{"rel_path": path} for path in ranked[: p["limit"]]])

        if "MATCH (src:Entity)-[e:RELATES_TO]->(dst:Entity)" in q:
            gids = set(p["group_ids"])
            needles = p["needles"]
            out = []
            for f in self.memory_facts:
                if f["group_id"] not in gids:
                    continue
                hay = f"{f['fact']} {f['source_name']} {f['target_name']}".lower()
                if any(nd in hay for nd in needles):
                    out.append(f)
            return _R(out[: p["limit"]])

        if "UNWIND $chunk_ids AS cid" in q:
            rk, tid = p["repo_key"], p["tree_id"]
            by_id = self._by_id()
            out = []
            for cid in p["chunk_ids"]:
                node = by_id.get(cid)
                if not node or node["repo_key"] != rk or node["tree_id"] != tid:
                    continue
                callers = [
                    {
                        "rel_path": by_id[s]["rel_path"],
                        "symbol_name": by_id[s].get("symbol_name"),
                        "signature": by_id[s].get("signature"),
                        "start_line": by_id[s].get("start_line"),
                    }
                    for s, k, d, _ in self.edges
                    if k == "CALLS" and d == cid and s in by_id and by_id[s]["tree_id"] == tid
                ]
                callees = [
                    {
                        "rel_path": by_id[d]["rel_path"],
                        "symbol_name": by_id[d].get("symbol_name"),
                        "signature": by_id[d].get("signature"),
                        "start_line": by_id[d].get("start_line"),
                    }
                    for s, k, d, _ in self.edges
                    if k == "CALLS" and s == cid and d in by_id and by_id[d]["tree_id"] == tid
                ]
                out.append({
                    "chunk_id": cid,
                    "signature": node.get("signature") or "",
                    "receiver": node.get("receiver") or "",
                    "callers": callers,
                    "callees": callees,
                })
            return _R(out)

        if "UNWIND $names AS sym" in q:
            rk, tid, names = p["repo_key"], p["tree_id"], set(p["names"])
            hits = [
                n for n in self.nodes
                if n.get("repo_key") == rk and n.get("tree_id") == tid and n.get("symbol_name") in names
            ]
            hits.sort(key=lambda n: (n["rel_path"], n["start_line"]))
            return _R(hits[: p["limit"]])

        if "RETURN c.rel_path AS rel_path, c.language AS language" in q:
            rk, tid, pref = p["repo_key"], p["tree_id"], p["prefix"]
            hits = [
                {"rel_path": n["rel_path"], "language": n.get("language") or ""}
                for n in self.nodes
                if n.get("repo_key") == rk and n.get("tree_id") == tid and n.get("is_file_anchor")
                and (not pref or n["rel_path"] == pref or n["rel_path"].startswith(pref + "/"))
            ]
            hits.sort(key=lambda r: r["rel_path"])
            return _R(hits[: p["limit"]])

        if "AND src.rel_path IN $paths AND dst.rel_path IN $paths" in q:
            rk, tid, paths = p["repo_key"], p["tree_id"], set(p["paths"])
            by_id = self._by_id()
            if "IMPORTS_FILE" in q:
                pairs = {
                    (by_id[s]["rel_path"], by_id[d]["rel_path"])
                    for s, k, d, _ in self.edges
                    if k == "IMPORTS_FILE" and s in by_id and d in by_id
                    and by_id[s]["repo_key"] == rk and by_id[s]["tree_id"] == tid
                    and by_id[s]["rel_path"] in paths and by_id[d]["rel_path"] in paths
                }
                return _R([{"source": a, "target": b} for a, b in sorted(pairs)])
            counts: dict[tuple[str, str], int] = {}
            for s, k, d, _ in self.edges:
                if k == "CALLS" and s in by_id and d in by_id:
                    sn, dn = by_id[s], by_id[d]
                    if (
                        sn["repo_key"] == rk and sn["tree_id"] == tid
                        and sn["rel_path"] != dn["rel_path"]
                        and sn["rel_path"] in paths and dn["rel_path"] in paths
                    ):
                        pair = (sn["rel_path"], dn["rel_path"])
                        counts[pair] = counts.get(pair, 0) + 1
            return _R([{"source": a, "target": b, "weight": w} for (a, b), w in counts.items()])

        if "RETURN src.chunk_id AS src_id" in q:
            rk, tid, pref = p["repo_key"], p["tree_id"], p["prefix"]
            by_id = self._by_id()
            rows = []
            for s, k, d, sym in self.edges:
                if k not in ("CALLS", "IMPLEMENTS") or s == d or s not in by_id or d not in by_id:
                    continue
                sn, dn = by_id[s], by_id[d]
                if sn["repo_key"] != rk or sn["tree_id"] != tid:
                    continue
                if pref and not (
                    sn["rel_path"] == pref or sn["rel_path"].startswith(pref + "/")
                    or dn["rel_path"] == pref or dn["rel_path"].startswith(pref + "/")
                ):
                    continue
                rows.append({
                    "src_id": s, "src_path": sn["rel_path"], "src_name": sn.get("symbol_name"),
                    "src_kind": sn.get("symbol_kind"), "src_sig": sn.get("signature"), "src_line": sn.get("start_line"),
                    "dst_id": d, "dst_path": dn["rel_path"], "dst_name": dn.get("symbol_name"),
                    "dst_kind": dn.get("symbol_kind"), "dst_sig": dn.get("signature"), "dst_line": dn.get("start_line"),
                    "rel_type": k, "symbol": sym,
                })
            return _R(rows[: p["edge_limit"]])

        if "c.symbol_name IS NOT NULL AND c.symbol_name <> ''" in q and "RETURN c.chunk_id AS chunk_id" in q:
            rk, tid, pref = p["repo_key"], p["tree_id"], p["prefix"]
            hits = [
                n for n in self.nodes
                if n.get("repo_key") == rk and n.get("tree_id") == tid and n.get("symbol_name")
                and (not pref or n["rel_path"] == pref or n["rel_path"].startswith(pref + "/"))
            ]
            hits.sort(key=lambda n: (n["rel_path"], n["start_line"]))
            return _R(hits[: p["limit"]])

        raise AssertionError(f"unhandled query in GraphAwareFakeNeo4j: {q}")


def check_ast_languages() -> None:
    # TypeScript + React TSX (including implements_clause)
    ts_src = (
        'import { fetchJson } from "./client";\n'
        "export interface Submitter { submitOrder(id: string): Promise<void>; }\n"
        "export class OrderService implements Submitter {\n"
        "  async submitOrder(id: string): Promise<void> {\n"
        "    await fetchJson(id);\n"
        "  }\n"
        "}\n"
    )
    pf_ts = code_ast.parse_file_ast("src/services/order.ts", ts_src)
    assert pf_ts.imports == ["./client"], pf_ts.imports
    assert [(s.name, s.kind, s.receiver) for s in pf_ts.symbols] == [
        ("Submitter", "interface", ""),
        ("OrderService", "class", ""),
        ("submitOrder", "method", "OrderService"),
    ], pf_ts.symbols
    order_chunk = next(c for c in pf_ts.chunks if c.symbol_name == "OrderService")
    assert "fetchJson" in order_chunk.calls, pf_ts.chunks
    assert order_chunk.implements == ["Submitter"], order_chunk.implements

    # Rust (including impl Trait for Struct)
    rs_src = (
        "use crate::storage::Store;\n\n"
        "pub trait Runner { fn execute(&self); }\n"
        "pub struct Engine;\n\n"
        "impl Runner for Engine {\n"
        "    pub fn execute(&self) {\n"
        "        open_store();\n"
        "    }\n"
        "}\n"
    )
    pf_rs = code_ast.parse_file_ast("src/engine.rs", rs_src)
    assert "crate::storage::Store" in pf_rs.imports, pf_rs.imports
    assert any(s.name == "execute" and s.receiver == "Engine" for s in pf_rs.symbols), pf_rs.symbols
    eng_chunk = next(c for c in pf_rs.chunks if c.symbol_name == "Engine")
    assert eng_chunk.implements == ["Runner"], eng_chunk.implements
    resolved = code_ast.resolve_internal_imports(
        "src/engine.rs", pf_rs.imports, {"src/engine.rs", "src/storage.rs"},
    )
    assert resolved == ["src/storage.rs"], resolved
    print("OK  Tree-sitter AST extracts symbols, receivers, imports, implements, and calls (Go/TS/Py/Rust, 0 LLM tokens)")


def check_incremental_graph_and_isolation() -> None:
    Base.metadata.create_all(bind=engine)
    init_db()
    settings.embedder_model = ""  # zero embedder / zero LLM calls
    driver = GraphAwareFakeNeo4j()
    g = SimpleNamespace(driver=driver, embedder=None)

    caller_go = (
        "package agent\n\n"
        'import "github.com/acme/kode/internal/billing"\n\n'
        "func CheckoutCart() int {\n"
        "\treturn billing.ComputeTax(100)\n"
        "}\n"
    )
    callee_v1 = (
        "package billing\n\n"
        "func ComputeTax(cents int) int {\n"
        "\treturn cents / 10\n"
        "}\n"
    )

    res = asyncio.run(code_index.index_raw_files(
        graphiti=g,
        repo_key=REPO,
        tree_id=T1,
        files=[
            {"rel_path": "internal/agent/cart.go", "content": caller_go},
            {"rel_path": "internal/billing/tax.go", "content": callee_v1},
            {"rel_path": ".env.production", "content": "SECRET=1"},
            {"rel_path": "bin/blob", "content": "abc\x00def"},
        ],
        replace_all=True,
    ))
    assert res["in_sync"] and res["indexed_files"] == 2, res
    rejected_reasons = {r["rel_path"]: r["reason"] for r in res["rejected_paths"]}
    assert ".env.production" in rejected_reasons and "bin/blob" in rejected_reasons, rejected_reasons

    # Inspect ComputeTax: must see CheckoutCart as incoming caller and cart.go as importer.
    insp1 = asyncio.run(code_graph.inspect_symbol(g, REPO, T1, "ComputeTax"))
    assert len(insp1["definitions"]) == 1 and insp1["definitions"][0]["start_line"] == 3, insp1
    assert [c["symbol_name"] for c in insp1["callers"]] == ["CheckoutCart"], insp1["callers"]
    assert insp1["imported_by"] == ["internal/agent/cart.go"], insp1["imported_by"]

    # CRITICAL INVARIANT: 1-file edit of callee ONLY (shifting ComputeTax to line 7, cart.go untouched).
    callee_v2 = (
        "package billing\n\n"
        "// Header comment added\n"
        "// Line 4\n"
        "// Line 5\n\n"
        "func ComputeTax(cents int) int {\n"
        "\treturn cents / 5\n"
        "}\n"
    )
    res2 = asyncio.run(code_index.index_raw_files(
        graphiti=g,
        repo_key=REPO,
        tree_id=T1,
        files=[{"rel_path": "internal/billing/tax.go", "content": callee_v2}],
        replace_all=False,
    ))
    assert res2["in_sync"] and res2["indexed_files"] == 2, res2

    insp2 = asyncio.run(code_graph.inspect_symbol(g, REPO, T1, "ComputeTax"))
    assert insp2["definitions"][0]["start_line"] == 7, insp2["definitions"]
    assert [c["symbol_name"] for c in insp2["callers"]] == ["CheckoutCart"], (
        f"incoming :CALLS from untouched file lost after 1-file edit: {insp2['callers']}"
    )
    assert insp2["imported_by"] == ["internal/agent/cart.go"], insp2["imported_by"]

    # Checkout isolation: T2 defines ComputeTax differently and must never gain T1's caller edge.
    asyncio.run(code_index.index_raw_files(
        graphiti=g,
        repo_key=REPO,
        tree_id=T2,
        files=[{"rel_path": "internal/billing/tax.go", "content": callee_v1}],
        replace_all=True,
    ))
    insp_t2 = asyncio.run(code_graph.inspect_symbol(g, REPO, T2, "ComputeTax"))
    assert insp_t2["callers"] == [], f"cross-checkout :CALLS leak into T2: {insp_t2['callers']}"

    # Query-time Memory <-> Code cross-link (active + historical facts, zero bleed from OTHER_REPO).
    register_group(REPO, REPO)
    register_group(OTHER_REPO, OTHER_REPO)
    driver.memory_facts.extend([
        {
            "uuid": "f-active",
            "group_id": REPO,
            "name": "TAX_ROUNDING",
            "fact": "ComputeTax uses integer division in cents to avoid float drift",
            "source_name": "ComputeTax",
            "target_name": "cents",
            "valid_at": "2026-12-01T00:00:00Z",
            "invalid_at": None,
            "expired_at": None,
            "created_at": "2026-12-01T00:00:00Z",
        },
        {
            "uuid": "f-old",
            "group_id": REPO,
            "name": "OLD_TAX",
            "fact": "tax.go previously charged 10 percent flat",
            "source_name": "tax.go",
            "target_name": "10 percent",
            "valid_at": "2026-10-01T00:00:00Z",
            "invalid_at": "2026-12-01T00:00:00Z",
            "expired_at": "2026-12-01T00:00:00Z",
            "created_at": "2026-10-01T00:00:00Z",
        },
        {
            "uuid": "f-foreign",
            "group_id": OTHER_REPO,
            "name": "LEAK",
            "fact": "ComputeTax secret from another project",
            "source_name": "ComputeTax",
            "target_name": "secret",
            "valid_at": None,
            "invalid_at": None,
            "expired_at": None,
            "created_at": "2026-12-02T00:00:00Z",
        },
    ])

    insp3 = asyncio.run(code_graph.inspect_symbol(g, REPO, T1, "ComputeTax"))
    fact_ids = [f["uuid"] for f in insp3["related_facts"]]
    assert fact_ids == ["f-active", "f-old"], insp3["related_facts"]
    assert insp3["related_facts"][0]["active"] is True
    assert insp3["related_facts"][1]["active"] is False

    # Unified _gather_code_context + _assemble_context under max_tokens
    # Query "checkout" matches CheckoutCart first in search_code, while entity_names=["ComputeTax"]
    # anchors ComputeTax — ComputeTax MUST be prioritized at index 0 so max_tokens keeps it first.
    code_items = asyncio.run(_gather_code_context(
        graphiti=g,
        project_id=REPO,
        query="checkout",
        entity_names=["ComputeTax"],
        tree_id=T1,
        code_limit=2,
    ))
    assert code_items[0].get("symbol") == "func ComputeTax" and code_items[0].get("callers"), code_items
    fewest = asyncio.run(_gather_code_context(g, REPO, "checkout", ["ComputeTax", "CheckoutCart"], T1, 1))
    assert len(fewest) == 1, "code_limit is the most there is, also of what the names lead to"

    results = SimpleNamespace(
        edges=[SimpleNamespace(uuid="e1", fact="ComputeTax rounds down", valid_at="2026-12-01", invalid_at=None)],
        nodes=[SimpleNamespace(name="ComputeTax", summary="Tax helper")],
        episodes=[SimpleNamespace(source_description="dev", content="x" * 2400)],
        communities=[],
    )
    block_full, rep_full = _assemble_context(results, {}, None, code_items=code_items)
    assert "<CODE_CONTEXT>" in block_full and "CheckoutCart" in block_full, block_full
    assert rep_full["kept"]["code"] == len(code_items), rep_full

    # Tight budget drops episodes first, then code, preserving facts!
    block_tight, rep_tight = _assemble_context(results, {}, 260, code_items=code_items)
    assert _estimate_tokens(block_tight) <= 260
    assert rep_tight["kept"]["episodes"] == 0 and rep_tight["kept"]["facts"] == 1, rep_tight

    # HTTP routes check: POST /code/index-files, POST /code/inspect, GET /code/{repo}/{tree}/graph
    app = FastAPI()
    app.include_router(code_routes.router)
    app.dependency_overrides[verify_caller] = lambda: DBUser(id=1, username="tester")
    app.dependency_overrides[get_graphiti] = lambda: g
    client = TestClient(app)

    r_graph_files = client.get(f"/code/{REPO}/{T1}/graph?mode=files")
    assert r_graph_files.status_code == 200, r_graph_files.text
    gf = r_graph_files.json()
    assert gf["counts"]["node_count"] == 2 and gf["counts"]["edge_count"] >= 1, gf

    r_graph_syms = client.get(f"/code/{REPO}/{T1}/graph?mode=symbols")
    assert r_graph_syms.status_code == 200, r_graph_syms.text
    gs = r_graph_syms.json()
    assert any(l["kind"] == "calls" for l in gs["links"]), gs

    r_insp = client.post("/code/inspect", json={"repo_key": REPO, "tree_id": T1, "symbol": "CheckoutCart"})
    assert r_insp.status_code == 200
    assert [c["symbol_name"] for c in r_insp.json()["callees"]] == ["ComputeTax"]

    # Go implicit interface :IMPLEMENTS + TS explicit :IMPLEMENTS traversal
    go_iface = (
        "package billing\n\n"
        "type TaxCalculator interface {\n"
        "\tQuote(cents int) int\n"
        "\tCurrency() string\n"
        "}\n"
    )
    go_impl = (
        "package impl\n\n"
        "type StripeTax struct{}\n\n"
        "func (s *StripeTax) Quote(cents int) int { return cents / 10 }\n"
        "func (s *StripeTax) Currency() string { return \"USD\" }\n"
    )
    asyncio.run(code_index.index_raw_files(
        graphiti=g,
        repo_key=REPO,
        tree_id=T1,
        files=[
            {"rel_path": "internal/billing/iface.go", "content": go_iface},
            {"rel_path": "internal/impl/stripe.go", "content": go_impl},
        ],
        replace_all=False,
    ))
    insp_iface = asyncio.run(code_graph.inspect_symbol(g, REPO, T1, "TaxCalculator"))
    assert [x["symbol_name"] for x in insp_iface["implemented_by"]] == ["StripeTax"], insp_iface
    insp_impl = asyncio.run(code_graph.inspect_symbol(g, REPO, T1, "StripeTax"))
    assert [x["symbol_name"] for x in insp_impl["implements"]] == ["TaxCalculator"], insp_impl
    print("OK  incremental :CALLS/:IMPORTS_FILE/:IMPLEMENTS relink, checkout isolation, memory cross-link, unified budget, routes")


# Files of one repository, pushed in batches that split Go types' methods across batches (LRU
# completes Cache through its package directory) and change an interface only after its
# implementations are stored (Store, found through its method names).
MULTI_BATCH = [
    [
        ("internal/lru/lru.go",
         "package lru\n\ntype LRU struct{}\n\nfunc (l *LRU) Get(k string) string { return k }\n"),
        ("internal/sqlite/store.go",
         "package sqlite\n\ntype SQLStore struct{}\n\n"
         "func (s *SQLStore) Save(k string) error { return Helper(k) }\n"),
        ("cmd/app/main.go",
         "package main\n\nimport (\n\t\"github.com/acme/demo/internal/sqlite\"\n"
         "\t\"github.com/acme/demo/internal/store\"\n)\n\n"
         "func main() {\n\tstore.Open()\n\tsqlite.Helper(\"x\")\n}\n"),
    ],
    [
        ("internal/store/store.go",
         "package store\n\ntype Store interface {\n\tSave(k string) error\n\tLoad(k string) string\n}\n\n"
         "func Open() Store { return nil }\n"),
        ("internal/store/cache.go",
         "package store\n\ntype Cache interface {\n\tGet(k string) string\n\tPut(k string)\n}\n"),
        ("web/src/order.ts",
         "import { Submitter, send } from './submitter';\n\n"
         "export class OrderService implements Submitter {\n  submit(): void { send(); }\n}\n"),
    ],
    [
        ("internal/sqlite/store_load.go",
         "package sqlite\n\nfunc (s *SQLStore) Load(k string) string { return k }\n\n"
         "func Helper(k string) error { return nil }\n"),
        ("internal/mem/mem.go",
         "package mem\n\nimport \"github.com/acme/demo/internal/store\"\n\n"
         "type MemStore struct{}\n\n"
         "func (m *MemStore) Save(k string) error { store.Open(); return nil }\n"
         "func (m *MemStore) Load(k string) string { return k }\n"),
        ("web/src/submitter.ts",
         "export interface Submitter {\n  submit(): void;\n}\n\nexport function send(): void {}\n"),
        ("internal/lru/lru_put.go", "package lru\n\nfunc (l *LRU) Put(k string) {}\n"),
        ("main.go", "package main\n\nfunc run() { Open() }\n\nfunc Open() {}\n"),
    ],
    [
        ("internal/store/store.go",
         "package store\n\n// Store persists values.\ntype Store interface {\n\tSave(k string) error\n"
         "\tLoad(k string) string\n}\n\nfunc Open() Store { return nil }\n"),
    ],
]


def check_links_and_siblings() -> None:
    """One link for each pair of symbols, and a Go package whole in a checkout of any size."""
    from app.models.database import DBCodeFile, SessionLocal

    driver, T1 = GraphAwareFakeNeo4j(), "e" * 32
    g = SimpleNamespace(driver=driver, embedder=None)
    asyncio.run(code_index.index_raw_files(g, REPO, T1, [
        {"rel_path": "go.mod", "content": "module acme/kode\n"},
        # The import leads to the first file of the package, and Run is in the second one.
        {"rel_path": "internal/pkg/a.go", "content": "package pkg\n\ntype Client struct{}\n"},
        {"rel_path": "internal/pkg/b.go",
         "content": "package pkg\n\nfunc (c *Client) Helper() int { return 1 }\n\nfunc Run() int { return 2 }\n"},
        {"rel_path": "app/main.go", "content": (
            'package main\n\nimport "acme/kode/internal/pkg"\n\n'
            "func Start(u *pkg.Client, v *pkg.Client) int { return u.Helper() + v.Helper() + pkg.Run() }\n")},
    ]))
    with SessionLocal.begin() as s:
        s.add_all(DBCodeFile(repo_key=REPO, tree_id=T1, rel_path=f"aaa/f{n:04}.go", sha256="0")
                  for n in range(2100))
    graph = asyncio.run(code_graph.get_checkout_graph(driver, REPO, T1, "symbols"))
    pairs = [(x["source"], x["target"], x["kind"]) for x in graph["links"]]
    assert len(pairs) == len(set(pairs)) == graph["counts"]["edge_count"], pairs
    assert sorted(x["weight"] for x in graph["links"]) == [1, 2], graph["links"]
    seen = asyncio.run(code_graph.inspect_symbol(g, REPO, T1, "Run", include_memory=False))
    assert seen["imported_by"] == ["app/main.go"], seen["imported_by"]
    assert sorted(code_index.paths_in(REPO, T1, {"internal/pkg", "internal"})) == [
        "internal/pkg/a.go", "internal/pkg/b.go"]
    print("OK  a call written twice is one link of weight 2; 2,000 files hide no importer")


def graph_edges(edges) -> set[tuple[str, str, str, str]]:
    """(src, type, symbol, dst) with the repo_key/tree_id prefix stripped from chunk ids."""
    strip = lambda cid: cid.split("/", 2)[2]  # noqa: E731
    return {(strip(a), kind, sym, strip(b)) for a, kind, b, sym in edges}


async def sync_multi_batch(g, repo_key: str, tree_one: str, tree_many: str) -> None:
    """Index MULTI_BATCH batch by batch into ``tree_many`` and its final state in one call into
    ``tree_one``."""
    final: dict[str, str] = {}
    for batch in MULTI_BATCH:
        files = [{"rel_path": rel, "content": src} for rel, src in batch]
        await code_index.index_raw_files(g, repo_key, tree_many, files)
        final.update(batch)
    await code_index.index_raw_files(
        g, repo_key, tree_one, [{"rel_path": r, "content": c} for r, c in final.items()])


def check_multi_batch_edges_match_single_batch() -> None:
    driver = GraphAwareFakeNeo4j()
    g = SimpleNamespace(driver=driver, embedder=None)
    t_one, t_many = "c" * 32, "d" * 32
    asyncio.run(sync_multi_batch(g, REPO, t_one, t_many))
    by_tree: dict[str, set] = {t_one: set(), t_many: set()}
    tree_of = {n["chunk_id"]: n["tree_id"] for n in driver.nodes}
    for e in driver.edges:
        by_tree[tree_of[e[0]]].add(e)
    one, many = graph_edges(by_tree[t_one]), graph_edges(by_tree[t_many])
    assert one == many, f"only single batch: {one - many}\nonly multi batch: {many - one}"
    impl = {(a.split("#")[0], b.split("#")[0]) for a, k, _, b in one if k == "IMPLEMENTS"}
    assert impl == {
        ("internal/lru/lru.go", "internal/store/cache.go"),
        ("internal/sqlite/store.go", "internal/store/store.go"),
        ("internal/mem/mem.go", "internal/store/store.go"),
        ("web/src/order.ts", "web/src/submitter.ts"),
    }, impl
    kinds = {k for _, k, _, _ in one}
    assert kinds == {"CALLS", "IMPLEMENTS", "IMPORTS_FILE"}, kinds
    print(f"OK  multi-batch sync yields the same {len(one)} :CALLS/:IMPLEMENTS/:IMPORTS_FILE edges as one batch")


def check_unchanged_files_follow() -> None:
    """After each sync the graph is that of a fresh checkout of the same files, also between files
    that did not change: a Go type and its methods stand in different files, and an import leads to
    the first file of a package."""
    driver, tree, n = GraphAwareFakeNeo4j(), "9" * 32, 0
    g = SimpleNamespace(driver=driver, embedder=None)
    run, stop = ("func (s *shell) Run() error { return nil }\n", "func (s *shell) Stop() error { return nil }\n")
    files = {
        "tools/iface.go": "package tools\n\ntype Tool interface {\n\tRun() error\n\tStop() error\n}\n",
        "tools/shell.go": "package tools\n\ntype shell struct{}\n",
        "tools/shell_run.go": "package tools\n\n" + run + stop,
        "cmd/main.go": 'package main\n\nimport "example.com/m/internal/d"\n\nfunc main() { d.Value() }\n',
        "internal/d/m.go": "package d\n\nfunc Value() int { return 1 }\n",
        "web/app.ts": "import { x } from './lib';\n\nexport const y = x;\n",
        "web/lib/index.ts": "export const x = 1;\n",
    }

    def edges_of(tree_id: str) -> set:
        of = {c["chunk_id"]: c["tree_id"] for c in driver.nodes}
        return graph_edges(e for e in driver.edges if of[e[0]] == tree_id)

    def sync(write: dict[str, str] = {}, gone: tuple[str, ...] = ()) -> set:  # noqa: B006 (never changed)
        nonlocal n
        n += 1
        files.update(write)
        for path in gone:
            del files[path]
        as_sent = lambda some: [{"rel_path": p, "content": c} for p, c in some.items()]  # noqa: E731
        res = asyncio.run(code_index.index_raw_files(g, REPO, tree, as_sent(write), list(gone)))
        assert res["in_sync"], res
        asyncio.run(code_index.index_raw_files(g, REPO, f"{n:032x}", as_sent(files)))
        fresh, here = edges_of(f"{n:032x}"), edges_of(tree)
        assert here == fresh, f"left behind: {here - fresh}\nmissing: {fresh - here}"
        return {(a.split("#")[0], b.split("#")[0]) for a, kind, _, b in here if kind != "CALLS"}

    implements, imports = ("tools/shell.go", "tools/iface.go"), ("cmd/main.go", "internal/d/m.go")
    assert {implements, imports, ("web/app.ts", "web/lib/index.ts")} <= sync(dict(files))
    assert implements not in sync({"tools/shell_run.go": "package tools\n\n" + run})
    assert implements in sync({"tools/shell_stop.go": "package tools\n\n" + stop})
    assert implements not in sync(gone=("tools/shell_stop.go",)), "a sync that only deletes"
    first = ("cmd/main.go", "internal/d/a.go")
    assert first in sync({"internal/d/a.go": "package d\n\nfunc Helper() int { return 2 }\n"})
    assert imports in sync(gone=("internal/d/a.go",)), "the import led to the file that is gone"
    assert ("web/app.ts", "web/lib.ts") in sync({"web/lib.ts": "export const x = 2;\n"})

    # What an older version left behind goes with the rebuild that its graph gets.
    ids = {c["rel_path"]: c["chunk_id"] for c in driver.nodes if c["tree_id"] == tree and c["is_file_anchor"]}
    driver.edges |= {(ids["cmd/main.go"], "IMPORTS_FILE", ids["web/app.ts"], ""),
                     (ids["tools/shell.go"], "IMPLEMENTS", ids["tools/iface.go"], "Tool")}
    code_index._set_graph_version(REPO, tree, 3)
    assert implements not in sync({"web/lib.ts": "export const x = 3;\n"})
    print("OK  a method, a first file or a module that comes or goes moves the edges of unchanged files")


def check_large_package() -> None:
    """The imports of the 60 other files of a Go package do not hide what the file of the definition
    imports, nor who imports the package."""
    driver, tree = GraphAwareFakeNeo4j(), "8" * 32
    g = SimpleNamespace(driver=driver, embedder=None)
    source = lambda pkg, imports, body: "\n\n".join([  # noqa: E731
        f"package {pkg}", *(f'import "example.com/m/{i}"' for i in imports), body + "\n"])
    files = {"pkg/zz.go": source("pkg", ["internal/target"], "func Target() string { return target.Name }"),
             "internal/target/target.go": source("target", [], 'const Name = "t"'),
             "zcaller/caller.go": source("zcaller", ["pkg"], "func Call() string { return pkg.Target() }")}
    for n in range(60):
        files[f"pkg/f{n:02}.go"] = source("pkg", [f"internal/d{n:02}"], f"func F{n:02}() int {{ return d{n:02}.V }}")
        files[f"internal/d{n:02}/d.go"] = source(f"d{n:02}", [], "const V = 1")
    asyncio.run(code_index.index_raw_files(
        g, REPO, tree, [{"rel_path": p, "content": c} for p, c in files.items()]))
    seen = asyncio.run(code_graph.inspect_symbol(g, REPO, tree, "Target", include_memory=False))
    assert seen["imported_by"] == ["zcaller/caller.go"], seen["imported_by"]
    assert "internal/target/target.go" in seen["imports"] and len(seen["imports"]) == 50, seen["imports"]
    print("OK  a large package hides neither its importers nor what the definition imports")


class _SlowCountingDriver:
    """Answers every graph query with no rows after a delay, counting the queries it ran."""

    def __init__(self, fail: bool = False) -> None:
        self.queries = 0
        self.fail = fail

    async def execute_query(self, query: str, **_p):
        self.queries += 1
        await asyncio.sleep(0.05)
        if self.fail:
            raise RuntimeError("neo4j down")
        return _R([])


def check_concurrent_graph_requests_share_one_run() -> None:
    """Concurrent identical /graph requests run the queries once; different ones and later ones
    run their own; a caller that gives up does not cancel the run others wait on; an error
    reaches every waiter."""
    code_index._indexes_ready = True  # schema setup is not what this counts

    async def scenario() -> None:
        d = _SlowCountingDriver()
        same = [code_graph.get_checkout_graph(d, REPO, T1, "files", "internal/", 200) for _ in range(5)]
        results = await asyncio.gather(*same)
        per_run = d.queries
        assert per_run == 1, f"files graph of an empty checkout is one query, ran {per_run}"
        assert all(r == results[0] for r in results)

        d.queries = 0
        await asyncio.gather(
            code_graph.get_checkout_graph(d, REPO, T1, "files", "", 200),
            code_graph.get_checkout_graph(d, REPO, T1, "symbols", "", 200),
            code_graph.get_checkout_graph(d, REPO, T2, "files", "", 200),
        )
        assert d.queries == 1 + 2 + 1, d.queries  # symbols: edges, then node fill-up

        d.queries = 0
        await code_graph.get_checkout_graph(d, REPO, T1, "files", "", 200)
        assert d.queries == 1, "a finished run must not be served from a cache"

        d.queries = 0
        quitter = asyncio.ensure_future(code_graph.get_checkout_graph(d, REPO, T1, "files", "", 200))
        stayer = asyncio.ensure_future(code_graph.get_checkout_graph(d, REPO, T1, "files", "", 200))
        await asyncio.sleep(0.01)
        quitter.cancel()
        assert (await stayer)["counts"] == {"node_count": 0, "edge_count": 0}
        assert d.queries == 1
        assert not code_graph._inflight_graphs, "finished runs must leave the in-flight map"

        bad = _SlowCountingDriver(fail=True)
        outcomes = await asyncio.gather(
            *[code_graph.get_checkout_graph(bad, REPO, T1, "symbols", "", 200) for _ in range(3)],
            return_exceptions=True,
        )
        assert all(isinstance(o, RuntimeError) for o in outcomes), outcomes
        assert bad.queries == 1

    asyncio.run(scenario())
    print("OK  concurrent identical /graph requests share one query run")


def main() -> None:
    check_ast_languages()
    check_incremental_graph_and_isolation()
    check_links_and_siblings()
    check_multi_batch_edges_match_single_batch()
    check_unchanged_files_follow()
    check_large_package()
    check_concurrent_graph_requests_share_one_run()
    print("test_code_graph: OK")


if __name__ == "__main__":
    main()
