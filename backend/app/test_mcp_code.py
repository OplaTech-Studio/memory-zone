"""Self-check for the MCP code-index tools. Run with: python -m app.test_mcp_code

Verifies list_code_repos and search_code forward the caller's key, resolve the newest tree_id
when omitted, format hits cleanly, and handle missing repos / 503 errors without a live server.
"""

import asyncio
import json
import os

os.environ.setdefault("NEO4J_PASSWORD", "x")
os.environ.setdefault("ADMIN_PASSWORD", "x")
os.environ.setdefault("JWT_SECRET_KEY", "t" * 32)

import httpx  # noqa: E402
from fastmcp.exceptions import ToolError  # noqa: E402

import mcp_server  # noqa: E402

TREE_NEW = "a" * 32
TREE_OLD = "b" * 32
calls: list[tuple[str, str, dict | None]] = []


def _handler(request: httpx.Request) -> httpx.Response:
    assert request.headers["authorization"] == "Bearer k"
    body = json.loads(request.content.decode()) if request.content else None
    calls.append((request.method, str(request.url), body))

    if request.url.path == "/code/repos":
        repo_filter = request.url.params.get("repo_key")
        if repo_filter == "missing-repo":
            return httpx.Response(200, json={"repos": [], "totals": {"repo_count": 0}})
        return httpx.Response(
            200,
            json={
                "repos": [
                    {
                        "repo_key": "kode-demo",
                        "tree_count": 2,
                        "file_count": 5,
                        "chunk_total": 12,
                        "pending_files": 0,
                        "updated_at": "2026-12-17T03:00:00Z",
                        "trees": [
                            {
                                "repo_key": "kode-demo",
                                "tree_id": TREE_NEW,
                                "file_count": 3,
                                "chunk_total": 7,
                                "pending_files": 0,
                                "embedding_model": "text-embedding-3-small",
                                "embedding_dim": 1536,
                                "updated_at": "2026-12-17T03:00:00Z",
                            },
                            {
                                "repo_key": "kode-demo",
                                "tree_id": TREE_OLD,
                                "file_count": 2,
                                "chunk_total": 5,
                                "pending_files": 1,
                                "embedding_model": "text-embedding-3-small",
                                "embedding_dim": 1536,
                                "updated_at": "2026-12-16T03:00:00Z",
                            },
                        ],
                    }
                ],
                "totals": {
                    "repo_count": 1,
                    "tree_count": 2,
                    "file_count": 5,
                    "chunk_total": 12,
                    "pending_files": 1,
                },
            },
        )

    if request.url.path == "/code/search":
        if body and body.get("query") == "fail503":
            return httpx.Response(503, json={"detail": "code search unavailable"})
        return httpx.Response(
            200,
            json={
                "indexed_files": 3,
                "server_root_hash": "deadbeef",
                "hits": [
                    {
                        "rel_path": "internal/agent/loop.go",
                        "symbol_name": "RunLoop",
                        "symbol_kind": "func",
                        "start_line": 42,
                        "end_line": 58,
                        "content": "func RunLoop(ctx context.Context) error {\n\treturn nil\n}",
                        "score": 0.0352,
                        "channels": ["vector", "bm25"],
                    }
                ],
            },
        )

    return httpx.Response(404, json={"detail": "unexpected route"})


def demo() -> None:
    mcp_server.ZEP_API_KEY = "k"
    mcp_server.ZEP_API_URL = "http://backend"
    real = httpx.AsyncClient
    mcp_server.httpx.AsyncClient = lambda **kw: real(transport=httpx.MockTransport(_handler), **kw)
    try:
        listed = asyncio.run(mcp_server.list_code_repos())
        assert "kode-demo" in listed and TREE_NEW in listed and "text-embedding-3-small (1536d)" in listed, listed

        # Auto-resolve latest tree_id when omitted.
        res_auto = asyncio.run(mcp_server.search_code("run loop", "kode-demo", path_prefix="internal/agent", limit=5))
        assert TREE_NEW in res_auto, res_auto
        assert "+1 older checkout(s)" in res_auto, res_auto
        assert "internal/agent/loop.go:42-58 (func RunLoop)" in res_auto, res_auto
        assert "[vector+bm25 | score=0.0352]" in res_auto, res_auto

        # Explicit tree_id skips /code/repos lookup.
        calls.clear()
        res_explicit = asyncio.run(mcp_server.search_code("run loop", "kode-demo", tree_id=TREE_OLD))
        assert TREE_OLD in res_explicit, res_explicit
        assert len(calls) == 1 and calls[0][0] == "POST" and calls[0][2]["tree_id"] == TREE_OLD, calls

        # Missing repo returns actionable message.
        res_missing = asyncio.run(mcp_server.search_code("anything", "missing-repo"))
        assert "No synced checkouts found" in res_missing, res_missing

        # 503 surfaces cleanly.
        res_503 = asyncio.run(mcp_server.search_code("fail503", "kode-demo", tree_id=TREE_NEW))
        assert "Code search unavailable" in res_503, res_503

        # Empty query raises ToolError.
        try:
            asyncio.run(mcp_server.search_code("   ", "kode-demo"))
            raise AssertionError("expected ToolError for empty query")
        except ToolError:
            pass
    finally:
        mcp_server.httpx.AsyncClient = real
    print("ok")


if __name__ == "__main__":
    demo()
