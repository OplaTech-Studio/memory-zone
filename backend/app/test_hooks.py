"""Self-check for zero-effort Git & Claude Code auto-hooks (app/mz_auto_hook.py + /hooks route).
Run with: python -m app.test_hooks

Projects and messages go to the real app in process, so an address that does not exist fails
here. Only what needs Neo4j or a model (/code/*, /memory/context) is answered by the test.
"""

import json
import os
import subprocess
import tempfile
from pathlib import Path

os.environ.setdefault("NEO4J_PASSWORD", "x")
os.environ.setdefault("ADMIN_PASSWORD", "x")
os.environ.setdefault("JWT_SECRET_KEY", "t" * 32)
os.environ.setdefault("RERANKER_MODEL", "")
os.environ["DATABASE_URL"] = f"sqlite:///{os.path.join(tempfile.mkdtemp(), 'hooks.db')}"

from fastapi.testclient import TestClient  # noqa: E402

from app import mz_auto_hook as hook  # noqa: E402
from app.auth import hash_api_key  # noqa: E402
from app.main import api, seed_defaults  # noqa: E402
from app.models.database import DBAPIKey, DBProject, DBQueueItem, SessionLocal, init_db  # noqa: E402
from app.services.queue import decode  # noqa: E402

client = TestClient(api)
BASE = "http://127.0.0.1:18080"


def setup_app() -> None:
    init_db()
    db = SessionLocal()
    seed_defaults(db)
    db.add(DBAPIKey(hashed_key=hash_api_key("test-key"), prefix="t", name="t", user_id=1))
    db.commit()
    db.close()


def app_transport(method: str, url: str, headers: dict, payload: dict | None, _timeout: float):
    """What default_transport does over the network, against the app in this process."""
    resp = client.request(method, url.removeprefix(BASE), headers=headers, json=payload)
    return resp.status_code, resp.json()


def queued(project_id: str) -> list[dict]:
    db = SessionLocal()
    try:
        rows = db.query(DBQueueItem).filter(DBQueueItem.project_id == project_id).all()
        return [decode(r.payload) for r in rows]
    finally:
        db.close()


def check_route_and_redaction() -> None:
    resp = client.get("/hooks/mz_auto_hook.py")
    assert resp.status_code == 200, resp.text
    assert "def sync_code_worktree" in resp.text
    assert resp.headers.get("etag")

    dirty = (
        "Fixed auth with OPENAI_API_KEY=sk-proj-1234567890abcdefghij "
        "and header Authorization: Bearer zp_live_secret9876543210token "
        "plus AKIAIOSFODNN7EXAMPLE."
    )
    clean = hook.redact_secrets(dirty)
    assert "sk-proj-" not in clean, clean
    assert "zp_live_secret" not in clean, clean
    assert "AKIAIOSFODNN7EXAMPLE" not in clean, clean
    assert "[REDACTED" in clean, clean

    assert hook.is_secret_or_ignored(".env.local") is True
    assert hook.is_secret_or_ignored("keys/id_ed25519") is True
    assert hook.is_secret_or_ignored("node_modules/pkg/index.js") is True
    assert hook.is_secret_or_ignored("internal/config/onboard.go") is False
    print("ok: /hooks/mz_auto_hook.py served and client-side secret redaction/filtering holds")


def check_git_hooks_and_incremental_sync() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        repo = Path(tmp) / "sample-repo"
        repo.mkdir()
        subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
        subprocess.run(["git", "config", "user.email", "dev@example.com"], cwd=repo, check=True)
        subprocess.run(["git", "config", "user.name", "Dev"], cwd=repo, check=True)

        # Pre-existing user hook line must survive install_git_hooks.
        hooks_dir = repo / ".git" / "hooks"
        hooks_dir.mkdir(parents=True, exist_ok=True)
        (hooks_dir / "post-commit").write_text("#!/bin/sh\necho existing-hook\n", encoding="utf-8")

        inst = hook.install_git_hooks(repo, project_id="proj-hook-test")
        assert inst["project_id"] == "proj-hook-test"
        pc_body = (hooks_dir / "post-commit").read_text(encoding="utf-8")
        assert "echo existing-hook" in pc_body and hook.HOOK_MARKER_BEGIN in pc_body

        # Re-installing updates the block idempotently rather than duplicating it.
        hook.install_git_hooks(repo, project_id="proj-hook-test")
        pc_body_2 = (hooks_dir / "post-commit").read_text(encoding="utf-8")
        assert pc_body_2.count(hook.HOOK_MARKER_BEGIN) == 1, pc_body_2

        (repo / "main.go").write_text("package main\nfunc main() {}\n", encoding="utf-8")
        (repo / ".env").write_text("OPENAI_API_KEY=sk-secret123456789012345\n", encoding="utf-8")
        subprocess.run(["git", "add", "main.go"], cwd=repo, check=True)
        subprocess.run(
            ["git", "commit", "-q", "-m", "Add entrypoint with TOKEN=supersecretvalue"],
            cwd=repo,
            check=True,
        )

        server_shas: dict[str, str] = {}

        def fake_transport(method: str, url: str, headers: dict, payload: dict | None, timeout: float):
            assert headers.get("Authorization") == "Bearer test-key"
            if url.endswith("/code/diff"):
                client_map = {f["rel_path"]: f["sha256"] for f in payload["files"]}
                assert ".env" not in client_map, "secret file leaked into diff manifest"
                missing = [p for p, s in client_map.items() if server_shas.get(p) != s]
                extra = [p for p in server_shas if p not in client_map]
                return 200, {"missing_or_changed": missing, "extra_on_server": extra, "rejected_paths": []}
            if url.endswith("/code/index-files"):
                assert timeout >= 60, f"a batch of a large repository gets only {timeout} seconds"
                for f in payload["files"]:
                    server_shas[f["rel_path"]] = hook.hashlib.sha256(f["content"].encode()).hexdigest()
                for d in payload.get("deleted_paths") or []:
                    server_shas.pop(d, None)
                return 200, {"indexed_files": len(server_shas), "in_sync": True}
            return app_transport(method, url, headers, payload, timeout)

        cfg = {
            "url": BASE,
            "api_key": "test-key",
            "project_id": "proj-hook-test",
            "root": str(repo.resolve()),
            "git_dir": str((repo / ".git").resolve()),
            "tree_id": hook.derive_tree_id(repo, repo / ".git"),
        }

        res1 = hook.sync_code_worktree(cfg, transport=fake_transport)
        assert res1["status"] == "synced" and res1["uploaded_files"] == 1, res1

        # Second sync with no file edits uploads 0 files.
        res2 = hook.sync_code_worktree(cfg, transport=fake_transport)
        assert res2["status"] == "unchanged" and res2["uploaded_files"] == 0, res2

        # Commit episode redacts inline TOKEN=supersecretvalue and deduplicates on repeat calls.
        ep1 = hook.record_git_commit_episode(cfg, transport=fake_transport)
        assert ep1["status"] == "queued", ep1
        jobs = queued("proj-hook-test")
        assert len(jobs) == 1 and jobs[0]["saga"] == "git-commits", jobs
        assert "supersecretvalue" not in jobs[0]["message"]
        assert "TOKEN=[REDACTED]" in jobs[0]["message"], jobs[0]["message"]

        ep2 = hook.record_git_commit_episode(cfg, transport=fake_transport)
        assert ep2["status"] == "duplicate" and len(queued("proj-hook-test")) == 1, ep2
    print("ok: git hook installer preserves existing hooks, syncs incrementally, and deduplicates commits")


def check_claude_code_hooks() -> None:
    def fake_cfg(cwd: Path, _proj: str):
        return {
            "url": BASE,
            "api_key": "test-key",
            "project_id": "acme-kode",
            "root": str(cwd),
            "git_dir": "",
            "tree_id": "a" * 32,
        }

    def ok_transport(_m: str, url: str, _h: dict, payload: dict | None, _t: float):
        if url.endswith("/memory/context"):
            assert payload["include_code"] is True
            return 200, {
                "context": "<FACTS>[{\"fact\": \"Use ~/.kode/.env\"}]</FACTS>",
                "budget": {"assembled_items": 1},
            }
        return 500, {}

    out_json = hook.handle_claude_session_start(
        json.dumps({"cwd": "/tmp/kode", "hook_event_name": "SessionStart"}),
        cfg_loader=fake_cfg,
        transport=ok_transport,
    )
    parsed = json.loads(out_json)
    assert "Use ~/.kode/.env" in parsed["hookSpecificOutput"]["additionalContext"], parsed

    # Offline / timeout transport fails open with empty stdout instead of crashing Claude Code.
    def dead_transport(*_a):
        return 503, {"detail": "down"}

    assert hook.handle_claude_session_start("{}", cfg_loader=fake_cfg, transport=dead_transport) == ""

    # Claude Stop hook: ignores stop_hook_active, reads transcript JSONL, redacts secrets, deduplicates.
    assert hook.handle_claude_stop(
        json.dumps({"stop_hook_active": True, "last_assistant_message": "x" * 200}),
        cfg_loader=fake_cfg,
        transport=ok_transport,
    )["status"] == "skipped"

    # Nobody created the project before the first session ended.
    db = SessionLocal()
    assert db.get(DBProject, "acme-kode") is None
    db.close()
    with tempfile.TemporaryDirectory() as tmp:
        transcript = Path(tmp) / "session.jsonl"
        transcript.write_text(
            json.dumps({
                "message": {
                    "role": "assistant",
                    "content": [{
                        "type": "text",
                        "text": (
                            "Refactored SaveOnboarding to enforce 0600 permissions on ~/.kode/.env "
                            "and removed API_KEY=sk-live-abcdef1234567890secret from config.yaml."
                        ),
                    }],
                }
            }) + "\n",
            encoding="utf-8",
        )
        cache_dir = Path(tmp) / "cache"
        r1 = hook.handle_claude_stop(
            json.dumps({"cwd": tmp, "transcript_path": str(transcript)}),
            cfg_loader=fake_cfg,
            transport=app_transport,
            cache_dir=cache_dir,
        )
        assert r1["status"] == "queued", r1
        jobs = queued("acme-kode")
        assert len(jobs) == 1 and jobs[0]["agent_id"] == "claude-code", jobs
        assert "sk-live-" not in jobs[0]["message"], jobs[0]["message"]
        assert "SaveOnboarding" in jobs[0]["message"]

        r2 = hook.handle_claude_stop(
            json.dumps({"cwd": tmp, "transcript_path": str(transcript)}),
            cfg_loader=fake_cfg,
            transport=app_transport,
            cache_dir=cache_dir,
        )
        assert r2["status"] == "duplicate" and len(queued("acme-kode")) == 1
    print("ok: Claude SessionStart & Stop hooks inject context, redact secrets, and fail open")


def check_each_repository_keeps_its_project() -> None:
    """The file in the home directory is one for all repositories; what one was installed with is its own."""
    home = Path(tempfile.mkdtemp())
    (home / ".config" / "memory-zone").mkdir(parents=True)
    (home / ".config" / "memory-zone" / "env").write_text("MZ_PROJECT_ID=second\n", encoding="utf-8")
    first, plain = home / "first", home / "plain"
    for repo in (first, plain):
        subprocess.run(["git", "init", "-q", str(repo)], check=True)
    hook.install_git_hooks(first, project_id="first")
    before = {k: os.environ.pop(k, None) for k in ("HOME", "MZ_PROJECT_ID", "MEMORY_ZONE_PROJECT_ID")}
    os.environ["HOME"] = str(home)
    try:
        assert hook.load_config(first)["project_id"] == "first"
        assert hook.load_config(plain)["project_id"] == "second"
        assert hook.load_config(first, "given")["project_id"] == "given"
        os.environ["MZ_PROJECT_ID"] = "for this run"
        assert hook.load_config(first)["project_id"] == "for this run"
    finally:
        os.environ.pop("MZ_PROJECT_ID", None)
        os.environ.update({k: v for k, v in before.items() if v is not None})
    print("ok: a repository keeps the project it was installed with")


def main() -> None:
    setup_app()
    check_route_and_redaction()
    check_git_hooks_and_incremental_sync()
    check_claude_code_hooks()
    check_each_repository_keeps_its_project()
    print("test_hooks: OK")


if __name__ == "__main__":
    main()
