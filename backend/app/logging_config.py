"""Logging setup: one handler, a request id on every record, JSON in production.

Deliberately stdlib-only. A JSON formatter and a contextvar filter are about forty lines
between them, which is cheaper than taking on structlog or python-json-logger.

Three problems this exists to solve, all of them observed in this app:

1. ``print()`` in the lifespan and in the token-usage writer. Those bypass levels and
   handlers entirely, and because stdout is block-buffered when it is not a tty, they
   surface out of order with uvicorn's own logs — or not at all until the process exits.
2. No way to tie a client-visible failure to a log line. Eighteen routes answer
   ``500 {"detail": "internal error"}``; ingestion fails in a background task seconds
   after its request returned. Both are now correlated by request id.
3. Vendor log noise drowning real signal — see QUIET below.
"""

import json
import logging
import os
import sys
from contextvars import ContextVar
from typing import Any

# Set per request by RequestIdMiddleware; also read by background tasks, which Starlette
# runs inside the request's context, so the id carries over without being passed around.
request_id_var: ContextVar[str] = ContextVar("request_id", default="-")

# Fields logging puts on every LogRecord. Anything outside this set came from a caller's
# `extra=` and belongs in the JSON output.
_STANDARD = frozenset(
    "name msg args levelname levelno pathname filename module exc_info exc_text stack_info"
    " lineno funcName created msecs relativeCreated thread threadName processName process"
    " taskName request_id message asctime"
    # uvicorn attaches color_message to its own records: the same text with ANSI codes. It is
    # not caller context, and echoing it would duplicate every uvicorn line.
    " color_message".split()
)

# Vendor loggers that emit high-volume or misleading records. Each entry is a deliberate
# decision, not a blanket mute:
QUIET: dict[str, int] = {
    # Logs every outbound call at INFO ("HTTP Request: POST .../embeddings 200 OK"). One
    # line per embedding is unusable at ingestion volume; failures still surface as WARNING+.
    "httpx": logging.WARNING,
    "httpcore": logging.WARNING,
    # passlib 1.7.4 reads bcrypt.__about__, removed in bcrypt 4.x, and logs the resulting
    # AttributeError with a traceback on first use. Cosmetic — hashing works.
    "passlib.handlers.bcrypt": logging.CRITICAL,
    # openai's client logs retries at INFO; the retry that matters is the one that fails.
    "openai._base_client": logging.WARNING,
    # The Neo4j driver reports every "index already exists" notice here at INFO, each as a
    # multi-line GqlStatusObject repr — dozens of them on every boot from graphiti's
    # CREATE ... IF NOT EXISTS pass. WARNING keeps the notifications worth reading, such as
    # cartesian-product query warnings.
    "neo4j.notifications": logging.WARNING,
}


class DropNeo4jNoise(logging.Filter):
    """Drop two specific Neo4j notifications that this app provokes by design.

    Matched on content rather than by silencing the driver, so any other Neo4j record —
    including genuinely useful hints like cartesian-product or index-not-used warnings —
    still gets through.

    ``EquivalentSchemaRuleAlreadyExists`` / ``00NA0``: graphiti runs CREATE ... IF NOT EXISTS
    for every index on every boot, and Neo4j answers with a notice per index. Depending on
    driver version these arrive as an ERROR from the graphiti driver or as INFO from
    ``neo4j.notifications`` — a dozen or more alarming records at each start, all meaningless.

    ``01N52`` (property key does not exist): graphiti's search Cypher selects optional
    properties such as ``name_embedding`` and ``fact_embedding``. On a graph where nothing
    has been written yet those keys are absent and Neo4j warns once per property, five
    multi-line records per search — enough to bury real output at query volume.
    """

    NOISE = ("EquivalentSchemaRuleAlreadyExists", "gql_status='00NA0'", "gql_status='01N52'")

    def filter(self, record: logging.LogRecord) -> bool:
        message = record.getMessage()
        return not any(marker in message for marker in self.NOISE)


class RequestIdFilter(logging.Filter):
    """Attach the current request id to every record so formatters can rely on it."""

    def filter(self, record: logging.LogRecord) -> bool:
        record.request_id = request_id_var.get()
        return True


class JsonFormatter(logging.Formatter):
    """One JSON object per line, for log collectors in production."""

    def format(self, record: logging.LogRecord) -> str:
        out: dict[str, Any] = {
            "ts": self.formatTime(record, "%Y-%m-%dT%H:%M:%S%z"),
            "level": record.levelname,
            "logger": record.name,
            "msg": record.getMessage(),
            "request_id": getattr(record, "request_id", "-"),
        }
        if record.exc_info:
            out["exc"] = self.formatException(record.exc_info)
        for key, value in record.__dict__.items():
            if key not in _STANDARD:
                # repr() as a fallback: a non-serialisable extra must not lose the record.
                out[key] = value if isinstance(value, (str, int, float, bool, type(None))) else repr(value)
        return json.dumps(out, ensure_ascii=False, default=repr)


class ConsoleFormatter(logging.Formatter):
    """Readable single line for local work. Request id shown only once it is known."""

    def format(self, record: logging.LogRecord) -> str:
        rid = getattr(record, "request_id", "-")
        prefix = f"[{rid}] " if rid != "-" else ""
        base = (
            f"{self.formatTime(record, '%H:%M:%S')} {record.levelname:<7} "
            f"{record.name} {prefix}{record.getMessage()}"
        )
        # Render whatever was passed as extra={...}. Without this the console format silently
        # dropped it while the JSON format kept it, so a production line logged as
        # extra={"job_id": ..., "kind": ..., "project_id": ...} printed as the bare word
        # "Working" — the identifying detail existed at the call site and was thrown away by
        # the formatter, which is the worst possible place to lose it.
        extras = " ".join(
            f"{k}={v}" for k, v in record.__dict__.items() if k not in _STANDARD
        )
        if extras:
            base += f" ({extras})"
        if record.exc_info:
            base += "\n" + self.formatException(record.exc_info)
        return base


def setup_logging(level: str = "INFO", json_output: bool = False) -> None:
    """Install a single stdout handler on the root logger. Safe to call more than once.

    Replaces any handler uvicorn or a previous call installed, rather than adding to them —
    otherwise every record is emitted twice, once per handler.
    """
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(JsonFormatter() if json_output else ConsoleFormatter())
    handler.addFilter(RequestIdFilter())
    handler.addFilter(DropNeo4jNoise())

    root = logging.getLogger()
    for existing in root.handlers[:]:
        root.removeHandler(existing)
    root.addHandler(handler)
    root.setLevel(level.upper())

    for name, lvl in QUIET.items():
        logging.getLogger(name).setLevel(lvl)

    # uvicorn installs its own handlers; clear them so its records reach ours and pick up
    # the same format and request id instead of printing in a second style.
    for name in ("uvicorn", "uvicorn.error", "uvicorn.access"):
        vendor = logging.getLogger(name)
        vendor.handlers.clear()
        vendor.propagate = True

    # stdout is block-buffered when it is not a tty, which is what made the lifespan's
    # print() output appear out of order with uvicorn's logs. Harmless for the handler
    # above, but keep it unbuffered so anything still writing directly stays in order.
    os.environ.setdefault("PYTHONUNBUFFERED", "1")


class RequestIdMiddleware:
    """Pure-ASGI request id propagation.

    Reads an inbound ``X-Request-ID`` (so a gateway's id wins and traces join up), otherwise
    mints one. Publishes it to the contextvar for logging and echoes it back on the response
    so a client hitting ``500 {"detail": "internal error"}`` has a token to quote — the
    routes need no change for that to work.

    Pure ASGI rather than BaseHTTPMiddleware on purpose: BaseHTTPMiddleware buffers the
    response body, which breaks the SSE stream that /mcp is mounted on.
    """

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        headers = dict(scope.get("headers") or {})
        incoming = headers.get(b"x-request-id", b"").decode("ascii", "ignore").strip()
        # uuid4().hex[:12] is plenty to disambiguate within a log retention window, and
        # short enough that someone can read it off a screen and type it into a search.
        from uuid import uuid4

        rid = incoming or uuid4().hex[:12]
        token = request_id_var.set(rid)

        async def send_with_id(message):
            if message["type"] == "http.response.start":
                # Build a new dict rather than mutating the caller's. Starlette can route the
                # same http.response.start object through here more than once — that is
                # exactly what happens when a response is attempted after one already
                # started, e.g. an exception handler firing mid-stream on a cancelled SSE
                # connection — and mutating in place appended a second x-request-id each time.
                headers = list(message.get("headers") or [])
                headers.append((b"x-request-id", rid.encode()))
                message = {**message, "headers": headers}
            await send(message)

        try:
            await self.app(scope, receive, send_with_id)
        finally:
            request_id_var.reset(token)
