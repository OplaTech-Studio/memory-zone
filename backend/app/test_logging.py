"""Self-check for the logging setup. Run: python -m app.test_logging"""

import io
import json
import logging

from app.logging_config import (
    ConsoleFormatter,
    DropNeo4jNoise,
    JsonFormatter,
    RequestIdFilter,
    request_id_var,
    setup_logging,
)


def _capture(formatter: logging.Formatter, *, request_id: str = "-") -> str:
    """Emit one record through a formatter and return the rendered line."""
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.setFormatter(formatter)
    handler.addFilter(RequestIdFilter())
    log = logging.getLogger("selfcheck")
    log.handlers, log.propagate, log.level = [handler], False, logging.INFO
    token = request_id_var.set(request_id)
    try:
        log.info("hello", extra={"job_id": "j1"})
    finally:
        request_id_var.reset(token)
    return stream.getvalue()


def demo() -> None:
    # JSON output carries the request id and any extra= fields, and stays one line.
    line = _capture(JsonFormatter(), request_id="rid-1")
    assert line.count("\n") == 1, "one record must render as exactly one line"
    payload = json.loads(line)
    assert payload["msg"] == "hello"
    assert payload["request_id"] == "rid-1"
    assert payload["job_id"] == "j1", "extra= fields must survive into JSON"
    assert "args" not in payload, "internal LogRecord attributes must not leak"

    # Console output must carry extra= too. It silently did not, and the cost was real: the
    # worker logged extra={"job_id", "kind", "project_id"} and production, which runs the
    # console format, printed the bare word "Working" — so a job that hung could not be
    # identified from the log at all.
    console = _capture(ConsoleFormatter())
    assert "job_id=j1" in console, f"extra= fields must appear on the console line: {console!r}"
    assert "hello" in console

    # uvicorn's own records carry color_message — the same text with ANSI codes — which must
    # not be echoed as if it were caller context.
    noisy = logging.LogRecord("uvicorn.error", logging.INFO, __file__, 1, "started", None, None)
    noisy.color_message = "\x1b[32mstarted\x1b[0m"
    assert "color_message" not in ConsoleFormatter().format(noisy)

    # An unset request id degrades to a placeholder rather than raising.
    assert json.loads(_capture(JsonFormatter()))["request_id"] == "-"

    # Both known Neo4j noise shapes are dropped; anything else survives.
    noise = DropNeo4jNoise()
    make = lambda msg: logging.LogRecord("n", logging.ERROR, __file__, 1, msg, None, None)
    assert not noise.filter(make("... Neo.ClientError.Schema.EquivalentSchemaRuleAlreadyExists ..."))
    assert not noise.filter(make("notification <GqlStatusObject gql_status='00NA0', ...index already exists"))
    assert not noise.filter(make("notification <GqlStatusObject gql_status='01N52', ...property key does not exist"))
    assert noise.filter(make("Neo4j unreachable: connection refused"))
    assert noise.filter(make("notification <GqlStatusObject gql_status='03N90', cartesian product")), \
        "useful Neo4j hints must not be filtered"

    # setup_logging replaces handlers instead of stacking them, so records are not doubled.
    setup_logging(level="INFO")
    before = len(logging.getLogger().handlers)
    setup_logging(level="INFO")
    assert len(logging.getLogger().handlers) == before == 1, "handlers must not accumulate"

    # Level from the caller reaches the root logger.
    setup_logging(level="WARNING")
    assert logging.getLogger().level == logging.WARNING

    print("test_logging OK")


if __name__ == "__main__":
    demo()
