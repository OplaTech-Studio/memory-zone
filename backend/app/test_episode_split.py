"""Self-check for the oversized-episode split. Run with: python -m app.test_episode_split

What this pins:

1. **A long message is split, a normal one is not.** Entity extraction sends the whole episode
   body in one prompt, and vLLM answers 400 — not a truncation — once prompt + reserved output
   passes the model window. That fails the job and dead-letters the caller's message, so the
   split has to happen before ingestion, not be discovered by it.

2. **Every part stays inside the budget.** ``chunk`` prepends a breadcrumb *after* filling a
   part to ``max_chars``, so a part can exceed the limit by the length of that breadcrumb.
   The overshoot is bounded and small; this pins it, because a splitter that silently returns
   a part twice the budget would put the overflow back.

Pure function test: no graphiti, no broker, no database.
"""

import os

os.environ.setdefault("NEO4J_PASSWORD", "x")
os.environ.setdefault("ADMIN_PASSWORD", "x")
os.environ.setdefault("JWT_SECRET_KEY", "t" * 32)

from app.config import settings  # noqa: E402
from app.services.kb import chunk  # noqa: E402


def split(body: str, name: str = "Message from tester") -> list[str]:
    """The branch taken in memory_service.ingest_and_auto_process, isolated."""
    if len(body) <= settings.max_episode_chars:
        return [body]
    return chunk(body, name, settings.max_episode_chars)


def test_short_message_is_not_split() -> None:
    body = "Anh Sang lam viec tai FPT Telecom."
    assert split(body) == [body]


def test_long_message_is_split_within_budget() -> None:
    cap = settings.max_episode_chars
    paragraph = "Cau tieng Viet du dai de test viec cat episode. " * 40
    body = "\n\n".join([paragraph] * 30)
    parts = split(body)

    assert len(parts) > 1, "a body many times the cap must be split"
    # The breadcrumb is added on top of a filled part, so allow that much and no more.
    breadcrumb_max = len("[Message from tester]\n\n")
    assert max(map(len, parts)) <= cap + breadcrumb_max
    assert all(p.startswith("[Message from tester") for p in parts), "each part names its source"


def test_one_unbroken_paragraph_is_hard_split() -> None:
    """A PDF page or a pasted log has no blank lines to cut on — it must still be split."""
    parts = split("x" * (settings.max_episode_chars * 8))
    assert len(parts) > 1
    assert max(map(len, parts)) <= settings.max_episode_chars + len("[Message from tester]\n\n")


if __name__ == "__main__":
    test_short_message_is_not_split()
    test_long_message_is_split_within_budget()
    test_one_unbroken_paragraph_is_hard_split()
    print("ok")
