"""Live smoke test of ClaudeClient against the real Messages API. Skipped unless MZ_CLAUDE_TEST_KEY is set.

    MZ_CLAUDE_TEST_KEY=sk-ant-... MZ_CLAUDE_TEST_MODEL=<model id> python -m app.test_claude_live

Makes one small structured-output call (a few dozen tokens, real money). It is the only check
of what the offline suite cannot prove: that the API accepts the output_config schema the
client sends. MZ_CLAUDE_TEST_BASE_URL optionally points at a gateway.
"""

import asyncio
import os
import sys

KEY = os.environ.get("MZ_CLAUDE_TEST_KEY", "")
MODEL = os.environ.get("MZ_CLAUDE_TEST_MODEL", "")
if not KEY or not MODEL:
    print("test_claude_live: skipped (set MZ_CLAUDE_TEST_KEY and MZ_CLAUDE_TEST_MODEL to call the real API)")
    sys.exit(0)

os.environ.setdefault("NEO4J_PASSWORD", "x")
os.environ.setdefault("ADMIN_PASSWORD", "x")
os.environ.setdefault("JWT_SECRET_KEY", "t" * 32)

from graphiti_core.llm_client.config import LLMConfig, ModelSize  # noqa: E402
from graphiti_core.prompts.models import Message  # noqa: E402
from pydantic import BaseModel  # noqa: E402

from app.config import settings  # noqa: E402
from app.services.claude_llm import ClaudeClient, build_anthropic_client  # noqa: E402


class Answer(BaseModel):
    city: str
    country: str


async def main() -> None:
    base_url = os.environ.get("MZ_CLAUDE_TEST_BASE_URL") or None
    cfg = LLMConfig(api_key=KEY, model=MODEL, small_model=MODEL, max_tokens=settings.claude_max_output_tokens)
    client = ClaudeClient(cfg, build_anthropic_client(base_url, KEY))
    out = await client.generate_response(
        [
            Message(role="system", content="You extract facts."),
            Message(role="user", content="Paris is the capital of France. Extract the city and country."),
        ],
        response_model=Answer,
        model_size=ModelSize.medium,
    )
    parsed = Answer(**out)
    assert parsed.city.lower() == "paris" and parsed.country.lower() == "france", out
    print(f"ok: live structured output from {MODEL}: {out}")


asyncio.run(main())
