"""The MCP bridge (stateless Streamable HTTP), served at /mcp by app.main's dispatcher.

``mcp_server``'s tools call the REST API over ``ZEP_API_URL`` — a loopback to this same
process — and forward the caller's own Authorization header, so the bridge holds no privilege
of its own. Every tool is async, so a loopback request never ties up a thread.
"""

import logging
import threading
import time

import anyio.to_thread

from app.auth import hash_api_key
from app.config import settings
from app.logging_config import RequestIdMiddleware
from app.models.database import DBAPIKey, SessionLocal

logger = logging.getLogger(__name__)


class RequireAPIKeyASGI:
    """ASGI guard for the MCP app.

    FastMCP answers ``tools/list`` from its own registry without ever calling the backend, so
    without this an anonymous client could enumerate every tool and its schema — the per-tool
    check downstream only bites once a tool actually runs. This validates the bearer key so
    unauthenticated callers get 401 before the handshake.

    **Stateless HTTP makes this a per-request check, not a per-connection one.** Over SSE the
    lookup ran once when a client opened its stream; every JSON-RPC call now arrives as its own
    POST, so the same database query would run on every single tool call from every agent.
    Hence the cache below.
    """

    def __init__(self, app):
        self.app = app
        # hashed key -> (is_known, expires_at). Holds negatives too: without them a client
        # looping with a bad key hits the database as hard as a valid one, which is the cheaper
        # half of a brute-force to serve and the half we control.
        self._cache: dict[str, tuple[bool, float]] = {}
        self._lock = threading.Lock()  # _known_cached runs in several worker threads at a time

    def _known_cached(self, token: str) -> bool:
        """Answer from cache when fresh, else ask the database and remember the answer.

        The trade this makes is explicit: **a revoked key keeps working for up to
        ``mcp_key_cache_seconds``** (default 60). Set it to 0 to check the database every time,
        at the cost of one indexed SELECT per tool call. Sixty seconds is chosen because key
        revocation here is a deliberate, rare act and the alternative is a query on the hottest
        path in the service.
        """
        ttl = settings.mcp_key_cache_seconds
        hashed = hash_api_key(token)
        now = time.monotonic()
        if ttl > 0:
            with self._lock:
                cached = self._cache.get(hashed)
                if cached is not None and cached[1] > now:
                    return cached[0]
                # Drop everything expired rather than only this entry: the dict is keyed by
                # whatever tokens are presented, so a spray of junk keys would otherwise grow it
                # without bound and nothing would ever clean it up.
                for key in [k for k, (_, exp) in self._cache.items() if exp <= now]:
                    del self._cache[key]

        db = SessionLocal()
        try:
            known = (
                db.query(DBAPIKey).filter(DBAPIKey.hashed_key == hashed).first() is not None
            )
        finally:
            db.close()
        if ttl > 0:
            with self._lock:
                self._cache[hashed] = (known, now + ttl)
        return known

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":  # lifespan / websocket pass straight through
            return await self.app(scope, receive, send)

        auth = dict(scope.get("headers") or {}).get(b"authorization", b"").decode("latin-1")
        scheme, _, token = auth.partition(" ")
        # A cache miss is a blocking database call and this runs on the event loop, so it goes
        # to a worker thread. Blocking the loop is exactly what made the old mounted bridge
        # hang under many concurrent agents.
        known = bool(token.strip()) and await anyio.to_thread.run_sync(
            self._known_cached, token.strip()
        )
        if scheme.lower() != "bearer" or not known:
            from starlette.responses import PlainTextResponse

            await PlainTextResponse(
                "Unauthorized: send 'Authorization: Bearer <Zep API key>'", status_code=401
            )(scope, receive, send)
            return

        await self.app(scope, receive, send)


def build_mcp_app():
    """The guarded MCP ASGI app. Its ``lifespan`` must be entered by the host app.

    ``stateless_http=True``: a new transport per request, so a server restart never wedges a
    connected client. ``host_origin_protection=False`` explicitly — it rejects any Host header
    not allow-listed, which behind a reverse proxy means every request.
    """
    from mcp_server import mcp

    app = mcp.http_app(transport="http", stateless_http=True, host_origin_protection=False)
    guarded = RequestIdMiddleware(RequireAPIKeyASGI(app))
    guarded.lifespan = app.lifespan
    return guarded
