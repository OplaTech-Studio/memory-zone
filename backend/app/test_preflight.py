"""Self-check for what a start finds: the model endpoints, and its own files wherever it is started
from. Run with: python -m app.test_preflight"""

import asyncio
import os
import shutil
import subprocess
import sys
import tempfile
import types
from pathlib import Path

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


def check_places() -> None:
    """The database and the settings are those of the installation, and one that is in use stays."""
    root = Path(tempfile.mkdtemp()).resolve() / "checkout"
    backend = root / "backend"
    (backend / "app").mkdir(parents=True)
    (backend / "app/__init__.py").touch()
    shutil.copy(Path(__file__).with_name("config.py"), backend / "app")
    env = {"PATH": os.environ["PATH"], "PYTHONPATH": str(backend), "NEO4J_PASSWORD": "x",
           "ADMIN_PASSWORD": "x", "JWT_SECRET_KEY": "t" * 32}

    def start(cwd: Path) -> tuple[Path, str, str]:
        r = subprocess.run(
            [sys.executable, "-c", "import os; from app.config import settings; "
             "print(settings.database_url, os.environ.get('EMBEDDING_DIM'))"],
            cwd=cwd, env=env, capture_output=True, text=True, check=True)
        url, dim = r.stdout.split()
        return (cwd / url.removeprefix("sqlite:///")).resolve(), dim, r.stderr

    def make(where: Path) -> Path:
        where.mkdir()
        (where / "memory-zone.db").touch()
        return where / "memory-zone.db"

    documented = backend / "data/memory-zone.db"
    assert {start(d)[0] for d in (backend, root, root.parent)} == {documented}
    # An installation that was always started from the root has its database there.
    of_root = make(root / "data")
    assert {start(d)[0] for d in (backend, root)} == {of_root}, "an update made it look empty"
    make(backend / "data")
    assert (start(backend)[0], start(root)[0], start(root.parent)[0]) == (documented, of_root, documented)

    assert start(root)[1:] == ("None", ""), start(root)
    (root / ".env").write_text("EMBEDDING_DIM=1536\n")
    assert start(backend)[1:] == ("1536", ""), "graphiti does not hear of the setting"
    (root.parent / ".env").write_text("EMBEDDING_DIM=7\n")
    _, dim, said = start(root)
    assert dim == "1536" and str(root.parent / ".env") in said, "settings from elsewhere, in silence"
    assert start(backend)[2] == ""


def main() -> None:
    check_places()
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
