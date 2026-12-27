"""Self-check for the startup check of the model endpoints. Run with: python -m app.test_preflight"""

import asyncio
import os
import types

os.environ.setdefault("NEO4J_PASSWORD", "x")
os.environ.setdefault("ADMIN_PASSWORD", "x")
os.environ.setdefault("JWT_SECRET_KEY", "t" * 32)

from app.services import graphiti_service  # noqa: E402


def _client(embeds: bool):
    """An endpoint that lists one chat model and may embed with a model it does not list."""

    class Client:
        def __init__(self, **_):
            self.models = types.SimpleNamespace(list=self._list)
            self.embeddings = types.SimpleNamespace(create=self._create)

        async def _list(self):
            return types.SimpleNamespace(data=[types.SimpleNamespace(id="chat")])

        async def _create(self, **_):
            if not embeds:
                raise RuntimeError("no such model")
            return types.SimpleNamespace(data=[[0.1]])

        async def close(self):
            pass

    return Client


def main() -> None:
    original = graphiti_service.AsyncOpenAI
    try:
        for kind, embeds, want in (
            ("Embedder", True, True), ("Embedder", False, False), ("LLM", True, False),
        ):
            graphiti_service.AsyncOpenAI = _client(embeds)
            got = asyncio.run(graphiti_service.preflight(kind, "http://x", "k", "embed-3"))
            assert got["ok"] is want, (kind, embeds, got)
    finally:
        graphiti_service.AsyncOpenAI = original
    print("test_preflight: OK")


if __name__ == "__main__":
    main()
