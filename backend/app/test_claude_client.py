"""Self-check for the native Claude client (LLM_PROVIDER=anthropic), fully offline.
Run with: python -m app.test_claude_client

Pins the request shape (structured output via output_config, nothing Claude rejects), result
parsing, error mapping, token accounting, the provider/effort validators, the key resolution
that must never fall back to OPENAI_*, and that the OpenAI endpoint resolution is unchanged.
A fake AsyncAnthropic stands in for the SDK, so no key or network is needed.
"""

import asyncio
import os
import tempfile
import time
from types import SimpleNamespace

os.environ.setdefault("NEO4J_PASSWORD", "x")
os.environ.setdefault("ADMIN_PASSWORD", "x")
os.environ.setdefault("JWT_SECRET_KEY", "t" * 32)
os.environ["DATABASE_URL"] = f"sqlite:///{os.path.join(tempfile.mkdtemp(), 'claude.db')}"

import anthropic  # noqa: E402
import httpx2  # noqa: E402
from graphiti_core.llm_client.config import LLMConfig, ModelSize  # noqa: E402
from graphiti_core.llm_client.errors import EmptyResponseError, RateLimitError  # noqa: E402
from graphiti_core.prompts.models import Message  # noqa: E402
from pydantic import BaseModel, ValidationError  # noqa: E402

from app.config import Settings, settings  # noqa: E402
from app.services import graphiti_service  # noqa: E402
from app.services.claude_llm import (  # noqa: E402
    ClaudeClient,
    ClaudeMaxTokensError,
    ClaudeRefusalError,
    build_anthropic_client,
)

FORBIDDEN = {"temperature", "top_p", "top_k", "tool_choice", "thinking", "tools"}


class Inner(BaseModel):
    note: str


class Out(BaseModel):
    name: str
    inner: Inner
    items: list[Inner]


def msg(text="{}", *, blocks=None, stop="end_turn", usage=None, details=None):
    content = blocks if blocks is not None else [SimpleNamespace(type="text", text=text)]
    return SimpleNamespace(
        content=content,
        stop_reason=stop,
        stop_details=details,
        usage=usage or SimpleNamespace(input_tokens=10, output_tokens=5),
    )


class FakeMessages:
    def __init__(self, owner, beta=False):
        self.owner, self.beta = owner, beta

    async def create(self, **kw):
        self.owner.calls.append((self.beta, kw))
        out = self.owner.queue.pop(0)
        if isinstance(out, Exception):
            raise out
        return out


class FakeAnthropic:
    def __init__(self, *responses):
        self.calls: list[tuple[bool, dict]] = []
        self.queue = list(responses)
        self.messages = FakeMessages(self)
        self.beta = SimpleNamespace(messages=FakeMessages(self, beta=True))

    @property
    def last(self) -> dict:
        return self.calls[-1][1]


def make(*responses, small="small-m", hook=None):
    fake = FakeAnthropic(*responses)
    cfg = LLMConfig(api_key="k", model="big-m", small_model=small, max_tokens=settings.claude_max_output_tokens)
    c = ClaudeClient(cfg, fake)
    c.usage_hook = hook
    return c, fake


def run(coro):
    return asyncio.run(coro)


def msgs():
    return [Message(role="system", content="sys A"), Message(role="user", content="u1"),
            Message(role="system", content="sys B")]


def all_additional_props_false(node) -> bool:
    if isinstance(node, dict):
        if node.get("type") == "object" and node.get("additionalProperties") is not False:
            return False
        return all(all_additional_props_false(v) for v in node.values())
    if isinstance(node, list):
        return all(all_additional_props_false(v) for v in node)
    return True


def check_request_shape() -> None:
    orig = settings.llm_effort
    settings.llm_effort = ""
    try:
        c, fake = make(msg('{"name": "a", "inner": {"note": "n"}, "items": []}'))
        run(c._generate_response(msgs(), Out, 4096, ModelSize.medium))
        req = fake.last
        assert not (FORBIDDEN & set(req)), set(req)
        assert req["model"] == "big-m"
        assert req["system"] == "sys A\nsys B", req["system"]
        assert req["messages"] == [{"role": "user", "content": "u1"}], req["messages"]
        assert all(m["role"] == "user" for m in req["messages"])
        fmt = req["output_config"]["format"]
        assert fmt["type"] == "json_schema" and "effort" not in req["output_config"]
        assert all_additional_props_false(fmt["schema"]), fmt["schema"]
        assert fmt["schema"]["$defs"]["Inner"]["additionalProperties"] is False
        assert req["max_tokens"] >= settings.claude_max_output_tokens

        # small model, and a larger caller value is kept
        c, fake = make(msg('{"name": "a", "inner": {"note": "n"}, "items": []}'))
        run(c._generate_response(msgs(), Out, 30000, ModelSize.small))
        assert fake.last["model"] == "small-m" and fake.last["max_tokens"] == 30000
        # small model empty -> falls back to the main model
        c, fake = make(msg("{}"), small=None)
        run(c._generate_response(msgs(), None, 10, ModelSize.small))
        assert fake.last["model"] == "big-m"

        # no response_model: plain call, no output_config at all
        c, fake = make(msg("{}"))
        run(c._generate_response(msgs(), None, 10, ModelSize.medium))
        assert "output_config" not in fake.last and not (FORBIDDEN & set(fake.last))

        # effort only when set, in the same output_config
        settings.llm_effort = "high"
        c, fake = make(msg('{"name": "a", "inner": {"note": "n"}, "items": []}'))
        run(c._generate_response(msgs(), Out, 10, ModelSize.medium))
        assert fake.last["output_config"]["effort"] == "high" and "format" in fake.last["output_config"]
        c, fake = make(msg("{}"))
        run(c._generate_response(msgs(), None, 10, ModelSize.medium))
        assert fake.last["output_config"] == {"effort": "high"}
        settings.llm_effort = ""

        # at least one user message even when only system messages exist
        c, fake = make(msg("{}"))
        run(c._generate_response([Message(role="system", content="only")], None, 10, ModelSize.medium))
        assert fake.last["messages"] == [{"role": "user", "content": "only"}] and "system" not in fake.last
    finally:
        settings.llm_effort = orig
    print("ok: request carries output_config json_schema, merged system, no forbidden params")


def check_max_tokens_floor() -> None:
    orig = settings.claude_max_output_tokens
    settings.claude_max_output_tokens = 12345
    try:
        c, fake = make(msg("{}"))
        run(c._generate_response(msgs(), None, 100, ModelSize.medium))
        assert fake.last["max_tokens"] == 12345
    finally:
        settings.claude_max_output_tokens = orig
    print("ok: max_tokens never drops below CLAUDE_MAX_OUTPUT_TOKENS")


def check_parsing() -> None:
    c, _ = make(msg('{"a": 1}'))
    assert run(c._generate_response(msgs(), None, 10, ModelSize.medium)) == {"a": 1}
    c, _ = make(msg('```json\n{"a": 2}\n```'))
    assert run(c._generate_response(msgs(), None, 10, ModelSize.medium)) == {"a": 2}
    blocks = [
        SimpleNamespace(type="thinking", thinking="hmm", text="IGNORED"),
        SimpleNamespace(type="text", text='{"a": '),
        SimpleNamespace(type="text", text="3}"),
    ]
    c, _ = make(msg(blocks=blocks))
    assert run(c._generate_response(msgs(), None, 10, ModelSize.medium)) == {"a": 3}
    print("ok: text, fenced and thinking+multi-block replies parse")


def check_errors() -> None:
    c, fake = make(msg(stop="refusal", details=SimpleNamespace(category="cyber", explanation="no")))
    try:
        run(c._generate_response(msgs(), None, 10, ModelSize.medium))
        raise AssertionError("refusal must raise")
    except ClaudeRefusalError as e:
        assert e.category == "cyber" and "cyber" in str(e)
    assert len(fake.calls) == 1

    c, _ = make(msg(stop="max_tokens", text='{"a"'))
    try:
        run(c._generate_response(msgs(), None, 10, ModelSize.medium))
        raise AssertionError("max_tokens must raise")
    except ClaudeMaxTokensError as e:
        assert "CLAUDE_MAX_OUTPUT_TOKENS" in str(e)

    for empty in (msg(""), msg(blocks=[SimpleNamespace(type="thinking", thinking="x")])):
        c, _ = make(empty)
        try:
            run(c._generate_response(msgs(), None, 10, ModelSize.medium))
            raise AssertionError("empty must raise")
        except EmptyResponseError:
            pass

    resp = httpx2.Response(429, request=httpx2.Request("POST", "https://x/v1/messages"))
    c, _ = make(anthropic.RateLimitError("slow down", response=resp, body=None))
    try:
        run(c._generate_response(msgs(), None, 10, ModelSize.medium))
        raise AssertionError("rate limit must map")
    except RateLimitError:
        pass

    resp = httpx2.Response(400, request=httpx2.Request("POST", "https://x/v1/messages"))
    c, _ = make(anthropic.BadRequestError("bad", response=resp, body=None))
    try:
        run(c._generate_response(msgs(), None, 10, ModelSize.medium))
        raise AssertionError("other errors must propagate")
    except anthropic.BadRequestError:
        pass
    print("ok: refusal, max_tokens, empty, rate limit and other errors map as designed")


def check_fallback_flag() -> None:
    orig = settings.claude_refusal_fallback
    try:
        c, fake = make(msg("{}"))
        run(c._generate_response(msgs(), None, 10, ModelSize.medium))
        assert fake.calls[-1][0] is False and "fallbacks" not in fake.last
        settings.claude_refusal_fallback = True
        c, fake = make(msg("{}"))
        run(c._generate_response(msgs(), None, 10, ModelSize.medium))
        beta, kw = fake.calls[-1]
        assert beta and kw["fallbacks"] == "default" and kw["betas"] == ["server-side-fallback-2026-07-01"]
        assert not (FORBIDDEN & set(kw))
    finally:
        settings.claude_refusal_fallback = orig
    print("ok: refusal fallback is off by default and uses the beta endpoint when on")


def check_token_accounting() -> None:
    graphiti_service._last_flush = time.monotonic()  # keep the DB flush out of this check
    graphiti_service._pending.update(input=0, output=0)
    usage = SimpleNamespace(input_tokens=10, output_tokens=5, cache_read_input_tokens=3,
                            cache_creation_input_tokens=2)
    c, _ = make(msg("{}", usage=usage))
    c.usage_hook = lambda model, p, o: graphiti_service.record_token_usage(c, model, p, o)
    job = [0, 0]
    token = graphiti_service.job_token_usage.set(job)
    try:
        run(c._generate_response(msgs(), None, 10, ModelSize.medium))
    finally:
        graphiti_service.job_token_usage.reset(token)
    assert job == [15, 5], job
    assert graphiti_service._pending == {"input": 15, "output": 5}, graphiti_service._pending
    assert c.token_tracker.get_total_usage().input_tokens == 15
    assert c.token_tracker.get_total_usage().output_tokens == 5
    graphiti_service._pending.update(input=0, output=0)
    print("ok: usage lands in token_tracker, _pending and job_token_usage")


def check_settings() -> None:
    base = dict(neo4j_password="x", admin_password="x", jwt_secret_key="t" * 32)
    s = Settings(_env_file=None, **base)
    assert s.llm_provider == "openai" and s.llm_effort == "" and s.claude_max_output_tokens == 16000
    assert s.claude_refusal_fallback is False and s.llm_small_model == ""
    assert Settings(_env_file=None, llm_provider="Anthropic", **base).llm_provider == "anthropic"
    for bad in ({"llm_provider": "gemini"}, {"llm_effort": "turbo"}):
        try:
            Settings(_env_file=None, **bad, **base)
            raise AssertionError(f"{bad} must be rejected")
        except ValidationError:
            pass
    assert Settings(_env_file=None, llm_effort="xhigh", **base).llm_effort == "xhigh"

    # Never falls back to the shared OpenAI values.
    shared = dict(openai_api_key="sk-openai", openai_base_url="http://openai-host/v1", **base)
    assert Settings(_env_file=None, **shared).anthropic_endpoint == (None, "")
    assert Settings(_env_file=None, anthropic_api_key="ak", **shared).anthropic_endpoint == (None, "ak")
    both = Settings(_env_file=None, anthropic_api_key="ak", llm_api_key="lk",
                    anthropic_base_url="http://gw", **shared)
    assert both.anthropic_endpoint == ("http://gw", "lk")

    # OpenAI path unchanged.
    o = Settings(_env_file=None, llm_base_url="http://llm/v1", **shared)
    assert o.llm_endpoint == ("http://llm/v1", "sk-openai")
    assert Settings(_env_file=None, **base).llm_endpoint == (None, "EMPTY")
    assert Settings(_env_file=None, **shared).embedder_endpoint == ("http://openai-host/v1", "sk-openai")
    print("ok: provider/effort validators, anthropic_endpoint isolation, OpenAI endpoints unchanged")


def check_client_builder() -> None:
    cl = build_anthropic_client("http://gw.example", "ak")
    assert cl.api_key == "ak" and str(cl.base_url).startswith("http://gw.example")
    assert cl.max_retries == settings.llm_max_retries
    assert cl.timeout.read == settings.llm_timeout_seconds
    assert cl.timeout.connect == settings.llm_connect_timeout_seconds
    print("ok: build_anthropic_client applies explicit key, base URL, timeout and retries")


def check_probe_and_preflight() -> None:
    orig = settings.structured_output_probe_enabled
    graphiti_service.LAST_PREFLIGHT.clear()
    try:
        settings.structured_output_probe_enabled = True
        c, fake = make(msg('{"ok": true}'))
        r = run(graphiti_service.verify_claude_structured_output(c))
        assert r["ok"] is True and "output_config" in fake.last and not (FORBIDDEN & set(fake.last))
        c, _ = make(RuntimeError("boom"))
        r = run(graphiti_service.verify_claude_structured_output(c))
        assert r["ok"] is False and "boom" in r["problem"]
        settings.structured_output_probe_enabled = False
        c, fake = make()
        r = run(graphiti_service.verify_claude_structured_output(c))
        assert r["ok"] is None and not fake.calls
    finally:
        settings.structured_output_probe_enabled = orig

    class Models:
        async def retrieve(self, model):
            if model == "gone":
                raise RuntimeError("404")
            return SimpleNamespace(id=model)

    client = SimpleNamespace(models=Models())
    ok = run(graphiti_service.preflight_claude(client, None, "big-m"))
    bad = run(graphiti_service.preflight_claude(client, None, "gone"))
    assert ok["ok"] is True and ok["served_models"] == ["big-m"] and ok["component"] == "LLM"
    assert bad["ok"] is False and "404" in bad["problem"]
    print("ok: Claude preflight and structured-output probe report without raising")


if __name__ == "__main__":
    check_request_shape()
    check_max_tokens_floor()
    check_parsing()
    check_errors()
    check_fallback_flag()
    check_token_accounting()
    check_settings()
    check_client_builder()
    check_probe_and_preflight()
    print("test_claude_client: all checks passed")
