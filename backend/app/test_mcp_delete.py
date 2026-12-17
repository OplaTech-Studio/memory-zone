"""Self-check for the MCP delete tools. Run with: python -m app.test_mcp_delete

delete_entity / delete_fact must hit the right backend route with the caller's key, and turn a
404 into a plain "not found" an agent can act on. Stubs httpx; needs no backend.
"""

import asyncio
import os

os.environ.setdefault("NEO4J_PASSWORD", "x")
os.environ.setdefault("ADMIN_PASSWORD", "x")
os.environ.setdefault("JWT_SECRET_KEY", "t" * 32)

import httpx  # noqa: E402

import mcp_server  # noqa: E402

calls: list[tuple[str, str]] = []


def _handler(request: httpx.Request) -> httpx.Response:
    calls.append((request.method, request.url.path))
    assert request.headers["authorization"] == "Bearer k"
    if request.url.path.endswith("/missing"):
        return httpx.Response(404, json={"detail": "not found"})
    return httpx.Response(200, json={"message": "deleted"})


def demo() -> None:
    mcp_server.ZEP_API_KEY = "k"
    mcp_server.ZEP_API_URL = "http://backend"
    real = httpx.AsyncClient
    mcp_server.httpx.AsyncClient = lambda **kw: real(transport=httpx.MockTransport(_handler), **kw)
    try:
        entity, fact = mcp_server.delete_entity, mcp_server.delete_fact
        assert asyncio.run(entity("e1")) == "Success: deleted"
        assert asyncio.run(fact("f1")) == "Success: deleted"
        assert asyncio.run(entity("missing")).startswith("Not found")
        assert calls == [
            ("DELETE", "/entities/e1"),
            ("DELETE", "/edges/f1"),
            ("DELETE", "/entities/missing"),
        ], calls
    finally:
        mcp_server.httpx.AsyncClient = real
    print("ok")


if __name__ == "__main__":
    demo()
