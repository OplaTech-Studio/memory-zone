"""Self-check for zero-effort Git & Claude Code auto-hooks (app/mz_auto_hook.py + /hooks route).
Run with: python -m app.test_hooks

Projects and messages go to the real app in process, so an address that does not exist fails
here. Only what needs Neo4j or a model (/code/*, /memory/context) is answered by the test.
"""

import ast
import base64
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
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

    for secret, text in (
        ("wJalrXUtnFEMI", "AWS_SECRET_ACCESS_KEY=wJalrXUtnFEMI/K7MDENG"),
        ("two words", 'then set "password": "two words", and go on'),
        ("hunter2", "postgres://app:hunter2@db.internal:5432/shop"),
        ("glpat-", "with glpat-abcdefghij1234567890"),
        ("xoxb-", "xoxb-123456789012-abcdefghijkl"),
        ("AIza", "AIzaSyA1234567890abcdefghijklmnopqrstuv"),
        ("hf_", "hf_" + "abcdefghijklmnopqrstuvwxyzABCDEFGH"),
        ("MIIE", "-----BEGIN RSA PRIVATE KEY-----\n" + "MIIEpAIBAAKCAQEA" * 4 + "\n-----END RSA PRIVATE KEY-----"),
        ("MIIE", 'key = "-----BEGIN PRIVATE KEY-----\\n' + "MIIEpAIBAAKCAQEA" * 4 + '\\n"'),
    ):
        clean = hook.redact_secrets(text)
        assert secret not in clean and "[REDACTED" in clean, clean
    for secret, text in (
        ("$ecret", "DB_PASSWORD=$ecret1"), ("it's", 'password: "it\'s mine"'), ("12345-abc", "token: 12345-abc"),
        ("none-of", "secret=none-of-yours"), ("8231", "PASSWORD=8231"), ("*star", "password = *star"),
    ):
        assert secret not in hook.redact_secrets(text), hook.redact_secrets(text)
    assert "it's" not in hook.redact_file("a.yaml", 'password: "it\'s mine"') and "12345" not in hook.redact_file("a.yaml", "token: 12345-abc")
    assert hook.redact_secrets("go on") == "go on" and "and go on" in hook.redact_secrets('"password": "x y", and go on')

    # A file with settings loses them too; a program keeps its types and calls.
    assert "s3cret" not in hook.redact_file("deploy/compose.override.yml", "POSTGRES_PASSWORD: s3cret\nPORT: 5432\n")
    program = "def login(password: str, token=None):\n    api_key = read_key()\n    max_tokens = 4096\n"
    assert hook.redact_file("app/login.py", program) == program
    marker = 'if "-----BEGIN PRIVATE KEY-----" in text:\n    hf_model_name_or_path = "x"\n'
    assert hook.redact_file("app/scan.py", marker) == marker, "code that names a key loses the rest of the file"
    settings = {"password": {"min": 8}, "useToken": True, "token": "abcdefgh", "secret": None, "maxToken": 4096}
    clean = json.loads(hook.redact_file("a.json", json.dumps(settings, indent=1)))
    assert clean == {**settings, "token": "[REDACTED]"}, clean
    chart = "secret:\n  name: app\npassword: ${DB_PASSWORD}\ntoken: abc123def\n"
    assert hook.redact_file("a.yaml", chart) == chart.replace("abc123def", "[REDACTED]")
    assert "hunter2" not in hook.redact_file("app/db.py", 'URL = "postgres://app:hunter2@db/shop"')

    assert hook.is_secret_or_ignored(".env.local") is True
    assert hook.is_secret_or_ignored("keys/id_ed25519") is True
    assert hook.is_secret_or_ignored("node_modules/pkg/index.js") is True
    assert hook.is_secret_or_ignored("internal/config/onboard.go") is False
    print("ok: /hooks/mz_auto_hook.py served and client-side secret redaction/filtering holds")


def b64(text: str) -> str:
    return base64.b64encode(text.encode()).decode()


def check_every_shape_of_a_secret() -> None:
    """The shapes in which a password or a key has got past the rules, and the ordinary text that
    looks like them."""
    everywhere = (
        ("qrstuv", "Authorization: Bearer abcdefghijklmnop/qrstuvwxyz0123456789+ABCDEF=="),
        ("cdefgh", "Authorization: Bearer ab/cdefghijklmnopqrstuvwxyz0123456789=="),
        ("qrstuv", "curl -H 'Authorization: Bearer abcdefghijklmnop+qrstuvwxyz0123456789=='"),
        ("9944b09", "Authorization: Token 9944b09199c62bcf9418ad846dd0e4bbdfc6ee4b"),
        ("dXNlcjpw", "Authorization: Basic " + b64("user:password")), ("Og", "Basic " + b64(":a-token-alone")),
        ("ss@db", "postgres://app:p@ss@db.internal/shop"), ("ter@db", "postgres://app:hun/ter@db.internal/shop"),
        ("hunter2", "smtp://me@example.com:hunter2@smtp.example.com"),
        ("eyJzd", "sid=eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.abcdefghijklmnop"),
        ("LS0tLS1C", "tls: " + b64("-----BEGIN RSA PRIVATE KEY-----\n" + "MIIEpAIBAAKCAQEA" * 4)),
    )
    for secret, text in everywhere:
        for clean in (hook.redact_secrets(text), hook.redact_file("notes.md", text), hook.redact_file("a.yaml", text)):
            assert secret not in clean and "[REDACTED" in clean, clean

    for secret, text in (
        ("hunter2", "database:\n  password: |\n    hunter2\n  user: bob\n"), ("s3cret", "token: >-\n  s3cret\n"),
        ("hunter2", "password:\n    hunter2\n"), ("hunter2", "- **Password:** hunter2"), ("hunter2", "**API key**: `hunter2`"),
        ("hunter2", "`DB_PASSWORD` = `hunter2`"), ("hunter2", 'password := "hunter2"'), ("hunter2", "'password' => 'hunter2'"),
        ("hunter2", 'curl -d "{\\"password\\":\\"hunter2\\"}"'), ("tail", '"password": "with\\"tail"'),
        ("hunter2", "X-API-Key: hunter2"), ("hunter2", "DB_PASS=hunter2"), ("hunter2", "- name: DB_PASSWORD\n  value: hunter2"),
    ):
        assert secret not in hook.redact_secrets(text), hook.redact_secrets(text)

    for name, secret, text in (
        ("a.yaml", "hunter2", "database:\n  password:\n    hunter2\n  user: bob\n"),
        ("a.yaml", "hunter2", "- password: |2-  # why\n\n    hunter2\n\n    hunter2\n  user: bob\n"),
        ("a.yaml", "hunter2", "database:\r\n  password: |\r\n    hunter2\r\n  user: bob\r\n"),
        ("a.yaml", "tail", 'password: "over\n  tail"\nuser: bob\n'), ("a.yaml", "tail", "password: over\n  tail\nuser: bob\n"),
        ("a.yaml", "tail", "password: with spaces, commas} and a tail\nuser: bob\n"), ("a.yaml", "tail", "password: 'it''s tail'\nuser: bob\n"),
        ("a.yaml", "hunter2", "password: &pw\n  hunter2\nuser: bob\n"), ("a.yaml", "hunter2", "password: !!str hunter2\nuser: bob\n"),
        ("a.yaml", "tail", "env:\n  - name: DB_PASSWORD\n    value: with,tail\n  - name: user\n    value: bob\n"),
        ("a.yaml", "tail", "env:\n  - DB_PASSWORD=with,tail\n  - USER=bob\n"), ("a.yaml", "hunter2", "api-key: hunter2\nuser: bob\n"),
        ("a.yaml", "tail", "example.com/token: with a tail\nuser: bob\n"), ("a.ini", "hunter2", "password =\n    *hunter2\nuser = bob\n"),
        ("a.json", "tail", '{"password": "with\\"tail", "user": "bob"}'), ("a.json", "hunter2", '{"name": "DB_PASSWORD", "value": "hunter2", "user": "bob"}'),
        ("a.toml", "hunter2", 'password = """\nhunter2\n"""\nuser = "bob"\n'), ("a.ini", "hunter2", "password =\n    hunter2\nuser = bob\n"),
        ("a.properties", "hunter2", "db.password=*|hunter2\ndb.user=bob\n"),
    ):
        clean = hook.redact_file(name, text)
        assert secret not in clean and "bob" in clean, clean
    block = "a: 1\npassword: |\n  one\n  two\nb: 2\n"
    assert hook.redact_file("a.yaml", block).split("\n")[4] == "b: 2", "the lines below have other numbers now"
    assert hook.redact_file("a.toml", 'password = """\none\ntwo\n"""\nb = 2\n').split("\n")[4] == "b = 2", "and here"

    for text in (
        "The bearer authentication/authorization of the API", "bearer app/services/code_index", "Basic authentication", "Basic Okta setup",
        "basic implementation of the parser", "http://localhost:4873/@types/node", "http://localhost:${port}/@vite/client", "git@github.com:org/repo.git",
    ):
        assert hook.redact_secrets(text) == hook.redact_file("a.yaml", text) == text, hook.redact_secrets(text)
    for name, text in (
        ("a.yaml", "secret:\n  name: app\npassword:\n  type: string\ntoken:\n  - a\n"), ("a.yaml", "password:\nuser: bob\n"),
        ("a.yaml", "env:\n- name: DB_PASSWORD\n  valueFrom:\n    secretKeyRef:\n      name: db\n"), ("a.yaml", "token: {{ .Values.token }}\npassword:\n  ${PW}\n"),
        ("a.yaml", "password: true # by default\ntoken: *shared\n"), ("a.ini", "password =\n  user = bob\n"),
        ("a.json", '{\n "password": "",\n "secret": {\n  "min": 8\n },\n "token": [\n  "a"\n ]\n}\n'),
    ):
        assert hook.redact_file(name, text) == text, hook.redact_file(name, text)
    began = time.monotonic()
    for text in ("a-" * 200_000, "a://b:c" * 50_000, "password: a" + " " * 20_000 + "b", "password: " + "!" * 50_000 + '"', "  password:\n" * 20_000,
                 "name: X_TOKEN" + " " * 200_000 + "x", "name: X_TOKEN" + "\n" * 200_000 + "x"):
        hook.redact_secrets(text), hook.redact_file("a.yaml", text)
    assert time.monotonic() - began < 20, "a commit would wait for a long line"
    print("ok: a secret goes in every shape it was seen in, and ordinary text stays")


def check_runs_on_old_python() -> None:
    """The script is used with the Python 3.9 of macOS, which evaluates everything but annotations
    and has no "| None"."""
    tree = ast.parse(Path(hook.__file__).read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        for field in ("annotation", "returns"):
            if getattr(node, field, None) is not None:
                setattr(node, field, None)
    for node in ast.walk(tree):
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.BitOr):
            assert not any(isinstance(n, ast.Constant) and n.value is None for n in (node.left, node.right)), (
                f"line {node.lineno} does not run on Python 3.9"
            )
    print("ok: nothing in the script needs a newer Python")


def check_nothing_is_cut_before_it_is_redacted() -> None:
    """A text is shortened after its secrets are gone: a password cut before its "@" is no address
    any more. What a person has typed goes without secrets too."""
    address = "postgres://app:hunter2@db.internal:5432/shop"
    sent: list[dict] = []

    def server(_method: str, _url: str, _headers: dict, payload: dict | None, _timeout: float):
        sent.append(payload)
        return 200, {}

    repo = Path(tempfile.mkdtemp())
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    cfg = {"url": BASE, "api_key": "k", "project_id": "p", "root": str(repo), "git_dir": str(repo / ".git"), "tree_id": "a" * 32}
    said = ("progress notes. " * 300)[:4478] + address + " and more"
    hook.handle_claude_stop(json.dumps({"cwd": str(repo), "last_assistant_message": said}), lambda *_: cfg, server, cache_dir=repo / "cache")
    body = ("notes " * 400)[:1178] + address + "\n\nand more"
    subprocess.run(["git", "-c", "user.name=Dev", "-c", "user.email=d@example.com", "commit", "-q", "--allow-empty", "-m", "db", "-m", body],
                   cwd=repo, check=True)
    hook.record_git_commit_episode(cfg, server)
    hook.handle_claude_session_start(json.dumps({"cwd": str(repo), "prompt": f"why does {address} not answer"}), lambda *_: cfg, server)
    assert len(sent) == 3 and "why does" in sent[2]["query"], sent
    assert "hunter2" not in json.dumps(sent), sent
    assert len(sent[0]["message"]) <= 4500, len(sent[0]["message"])
    print("ok: a summary, a commit and a prompt lose their secrets before they are shortened")


def check_large_checkouts_get_through() -> None:
    """No request is larger than the server takes, measured as it is sent, and a list of files that
    goes in parts deletes only what no part has."""
    repo = Path(tempfile.mkdtemp())
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    cfg = {"url": BASE, "api_key": "k", "project_id": "p", "root": str(repo), "git_dir": str(repo / ".git"), "tree_id": "a" * 32}
    limit = {"bytes": 8 * 1024 * 1024}
    there: dict[str, str] = {}
    diffs = []

    def server(_method: str, url: str, _headers: dict, payload: dict | None, _timeout: float):
        if len(json.dumps(payload)) > limit["bytes"]:
            return 413, {"detail": "body over the limit"}
        if url.endswith("/code/diff"):
            mine = {f["rel_path"]: f["sha256"] for f in payload["files"]}
            diffs.append(len(mine))
            return 200, {"missing_or_changed": [p for p, sha in mine.items() if there.get(p) != sha],
                         "extra_on_server": [p for p in there if p not in mine], "rejected_paths": []}
        if url.endswith("/code/index-files"):
            there.update({f["rel_path"]: hook.hashlib.sha256(f["content"].encode()).hexdigest() for f in payload["files"]})
            for gone in payload["deleted_paths"]:
                del there[gone]
        return 200, {}

    for n in range(7):
        (repo / f"{n}.txt").write_text("\U0001f600" * (499_000 // 4), encoding="utf-8")
    res = hook.sync_code_worktree(cfg, server)
    assert (res["status"], res["uploaded_files"], len(there)) == ("synced", 7, 7), res

    before, hook.MAX_BATCH_BYTES = hook.MAX_BATCH_BYTES, 2000
    limit["bytes"] = 2 * 2000 + 200
    try:
        for n in range(7):
            (repo / f"{n}.txt").unlink()
        for n in range(60):
            (repo / f"{'file' * 20}-{n}.go").write_text(f"package a{n}\n", encoding="utf-8")
        diffs.clear()
        res = hook.sync_code_worktree(cfg, server)
        assert len(diffs) > 1 and (res["status"], res["uploaded_files"], res["deleted_files"]) == ("synced", 60, 7), (diffs, res)
        assert sorted(there) == sorted(p.name for p in repo.glob("*.go")), there
        assert hook.sync_code_worktree(cfg, server)["status"] == "unchanged"
        for file in repo.glob("*.go"):
            file.unlink()
        assert hook.sync_code_worktree(cfg, server)["deleted_files"] == 60 and not there, there
    finally:
        hook.MAX_BATCH_BYTES = before
    print("ok: a large checkout goes in requests that the server takes")


def check_every_missed_commit_is_told() -> None:
    repo = Path(tempfile.mkdtemp()) / "away"
    repo.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    cfg = {"url": BASE, "api_key": "test-key", "project_id": "away", "root": str(repo), "git_dir": str(repo / ".git"), "tree_id": "a" * 32}

    def commit(text: str) -> None:
        subprocess.run(["git", "-c", "user.name=Dev", "-c", "user.email=d@example.com", "commit", "-q", "--allow-empty", "-m", text], cwd=repo, check=True)

    commit("first")
    assert hook.record_git_commit_episode(cfg, app_transport)["status"] == "queued"
    for n in range(60):
        commit(f"away {n}")
    assert hook.record_git_commit_episode(cfg, app_transport)["status"] == "queued"
    told = [job["message"].splitlines()[0].rsplit(": ", 1)[1] for job in queued("away")]
    assert sorted(told) == sorted(["first", *(f"away {n}" for n in range(60))]), told

    # Neither a message nor a name that is not UTF-8 stops what comes after it.
    subprocess.run(["git", "-c", "user.name=Dev", "-c", "user.email=d@example.com", "commit", "-q", "--allow-empty", "-F", "-"],
                   cwd=repo, input="caf\xe9".encode("latin-1"), check=True, capture_output=True)
    commit("after it")
    assert hook.record_git_commit_episode(cfg, app_transport)["status"] == "queued"
    assert "after it" in " ".join(job["message"] for job in queued("away"))
    (repo / "a.go").write_text("package a\n", encoding="utf-8")
    try:
        (repo / os.fsdecode(b"caf\xe9.go")).write_text("package b\n", encoding="utf-8")
    except OSError:
        pass  # macOS has no such names
    assert list(hook.collect_worktree_files(repo)) == ["a.go"]
    print("ok: however long the server was away, every commit is told")


def check_names_of_projects() -> None:
    """Two folders never share a derived id, the server takes it, and a worktree of a submodule or
    of a bare repository does not give its name to the others."""
    home = Path(tempfile.mkdtemp()).resolve()
    before = {k: os.environ.pop(k, None) for k in ("HOME", "MZ_PROJECT_ID", "MEMORY_ZONE_PROJECT_ID")}
    os.environ["HOME"] = str(home)

    def git(*args: str, cwd: Path) -> None:
        subprocess.run(["git", "-c", "user.name=Dev", "-c", "user.email=d@example.com", "-c", "protocol.file.allow=always", *args],
                       cwd=cwd, check=True, capture_output=True)

    try:
        ids = [hook.derive_default_project_id(home / name, None) for name in ("a" * 64 + "1", "a" * 64 + "2", "b" * 63 + "_")]
        assert len(set(ids)) == 3 and all(len(i) <= 64 for i in ids), ids
        for project_id in ids:
            made = client.post("/projects", headers={"Authorization": "Bearer test-key"}, json={"id": project_id})
            assert made.status_code in (200, 201), made.text
        short = hook.derive_default_project_id(home / "shop_", None)
        assert short == f"shop_-{hook.hashlib.sha256(str(home / 'shop_').encode()).hexdigest()[:12]}", "a project in use has another id now"

        library, app = home / "library", home / "app"
        for repo in (library, app):
            repo.mkdir()
            git("init", "-q", cwd=repo)
            git("commit", "-q", "--allow-empty", "-m", "one", cwd=repo)
        git("submodule", "-q", "add", str(library), "sm", cwd=app)
        git("worktree", "add", "-q", "-b", "fix", str(home / "sm-fix"), cwd=app / "sm")
        own = hook.load_config(app / "sm")["project_id"]
        assert own.startswith("sm-"), own
        assert hook.install_git_hooks(home / "sm-fix")["project_id"] == own == hook.load_config(app / "sm")["project_id"]

        git("clone", "-q", "--bare", str(library), str(home / "shared.git"), cwd=home)
        git("worktree", "add", "-q", "-b", "fix", str(home / "bare-fix"), cwd=home / "shared.git")
        called = hook.install_git_hooks(home / "bare-fix")["project_id"]
        assert called.startswith("shared-git-"), called
        hook.install_git_hooks(home / "bare-fix", project_id="given")
        assert hook.install_git_hooks(home / "bare-fix")["project_id"] == "given"
    finally:
        os.environ.update({k: v for k, v in before.items() if v is not None})
    print("ok: every repository has an id of its own, and its worktrees have the same")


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


def check_what_the_server_refuses_and_what_git_removed() -> None:
    """A file that the server does not take is named, and the checkout of a worktree that git has
    removed goes from the server with the next sync."""
    home = Path(tempfile.mkdtemp()).resolve()
    main_dir, linked = home / "shop", home / "shop-fix"

    def git(*args: str) -> None:
        subprocess.run(["git", "-c", "user.name=Dev", "-c", "user.email=d@example.com", *args],
                       cwd=main_dir, check=True, capture_output=True)

    main_dir.mkdir()
    git("init", "-q")
    (main_dir / "a.go").write_text("package main\n", encoding="utf-8")
    git("add", ".")
    git("commit", "-qm", "first")
    git("worktree", "add", "-q", str(linked))
    hook.install_git_hooks(main_dir, project_id="shop")

    asked: list[tuple[str, str]] = []
    up, by_name, by_content = {"yes": True}, [], []

    def server(method: str, url: str, _headers: dict, payload: dict | None, _timeout: float):
        asked.append((method, url.removeprefix(BASE)))
        if method == "DELETE":
            return (200, {}) if up["yes"] else (503, {})
        if url.endswith("/code/diff"):
            missing = [f["rel_path"] for f in payload["files"] if f["rel_path"] not in by_name]
            return 200, {"missing_or_changed": missing, "extra_on_server": [],
                         "rejected_paths": [{"rel_path": p, "reason": "no"} for p in by_name]}
        return 200, {"indexed_files": 1, "rejected_paths": [{"rel_path": p, "reason": "no"} for p in by_content]}

    def sync(where: Path) -> tuple[dict, list[str]]:
        asked.clear()
        cfg = {**hook.load_config(where), "url": BASE, "api_key": "k"}
        return hook.sync_code_worktree(cfg, transport=server), [u for m, u in asked if m == "DELETE"]

    res, gone = sync(main_dir)
    assert (res["status"], res["uploaded_files"], res["rejected_paths"]) == ("synced", 1, []), res
    (main_dir / "b\nc.go").write_text("package main\n", encoding="utf-8")
    by_name.append("b\nc.go")
    res, _ = sync(main_dir)
    assert (res["status"], res["uploaded_files"]) == ("partial", 1), res
    assert [r["rel_path"] for r in res["rejected_paths"]] == by_name, res
    by_content.append("a.go")
    res, _ = sync(main_dir)
    assert (res["status"], res["uploaded_files"], len(res["rejected_paths"])) == ("partial", 0, 2), res
    by_name.clear(), by_content.clear()

    res, gone = sync(linked)
    tree = res["tree_id"]
    assert not gone and not sync(main_dir)[1], "a worktree that is there was deleted"
    git("worktree", "remove", "--force", str(linked))
    up["yes"] = False
    assert sync(main_dir)[1] == [f"/code/shop/{tree}"]
    up["yes"] = True
    assert sync(main_dir)[1] == [f"/code/shop/{tree}"], "not tried again after the server was away"
    assert not sync(main_dir)[1], "deleted more than once"
    print("ok: the hook names what was refused, and deletes the checkout of a worktree that is gone")


def check_linked_worktree_and_missed_commits() -> None:
    """The hook as git runs it: a commit in a linked worktree belongs to the same project and has
    the code of that worktree, and commits of the time without a server are told later."""
    sent: list[tuple[str, dict]] = []
    up = {"yes": True}

    class Stub(BaseHTTPRequestHandler):
        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            if up["yes"]:
                sent.append((self.path, body))
            if self.path == "/code/diff":
                answer = {"missing_or_changed": [f["rel_path"] for f in body["files"]], "extra_on_server": []}
            else:
                answer = {"status": "ok"}
            raw = json.dumps(answer).encode()
            self.send_response(200 if up["yes"] else 503)
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def log_message(self, *_args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Stub)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    home = Path(tempfile.mkdtemp()).resolve()
    env = {k: v for k, v in os.environ.items() if not k.startswith(("GIT_", "MZ_", "MEMORY_ZONE_"))}
    env.update(HOME=str(home), MZ_URL=f"http://127.0.0.1:{server.server_port}", MZ_API_KEY="k")
    main_dir, linked = home / "shop", home / "shop-fix"

    def git(*args: str, cwd: Path = main_dir) -> None:
        subprocess.run(["git", "-c", "user.name=Dev", "-c", "user.email=d@example.com", *args], cwd=cwd, env=env,
                       check=True, capture_output=True)

    def commits() -> list[tuple[str, str]]:
        return [(b["project_id"], b["message"].splitlines()[0]) for p, b in sent if p == "/memory/add"]

    def wait_for(count: int) -> None:
        end = time.monotonic() + 20
        while len(commits()) < count or not any(p == "/code/index-files" for p, _ in sent):
            assert time.monotonic() < end, sent
            time.sleep(0.05)

    try:
        main_dir.mkdir()
        git("init", "-q")
        (main_dir / "a.go").write_text("package main // main\n", encoding="utf-8")
        git("add", ".")
        git("commit", "-qm", "first")
        git("worktree", "add", "-q", str(linked))
        hook.install_git_hooks(linked, project_id="shop-project")
        installed = hook.install_git_hooks(linked)  # again, as after an update
        assert installed["project_id"] == "shop-project", installed
        assert Path(installed["hooks"][0]).resolve() == main_dir / ".git" / "hooks" / "post-commit", installed

        (linked / "a.go").write_text("package main // linked\n", encoding="utf-8")
        git("commit", "-qam", "in the worktree", cwd=linked)
        wait_for(1)
        assert commits()[0][0] == "shop-project" and "in the worktree" in commits()[0][1], commits()
        code = next(b for p, b in sent if p == "/code/index-files")
        assert code["repo_key"] == "shop-project" and "linked" in code["files"][0]["content"], code

        up["yes"] = False
        # Not a hook but a command: whoever runs it learns that it did not work.
        ran = subprocess.run([sys.executable, hook.__file__, "sync-code", "--repo-dir", str(linked)], env=env, capture_output=True, text=True)
        assert ran.returncode == 1 and json.loads(ran.stdout)["code"] == 503, ran
        for n in range(2):
            (linked / "a.go").write_text(f"package main // away {n}\n", encoding="utf-8")
            git("commit", "-qam", f"away {n}", cwd=linked)
        time.sleep(1)
        up["yes"] = True
        sent.clear()
        (linked / "a.go").write_text("package main // back\n", encoding="utf-8")
        git("commit", "-qam", "back", cwd=linked)
        wait_for(3)
        assert [m.rsplit(": ", 1)[1] for _, m in commits()] == ["away 0", "away 1", "back"], commits()

        # A pull brings the commits of others, which are theirs to tell.
        sent.clear()
        for n in range(3):
            subprocess.run(["git", "-c", "user.name=Mate", "-c", "user.email=mate@example.com", "-c", "core.hooksPath=/dev/null",
                            "commit", "-q", "--allow-empty", "-m", f"theirs {n}"], cwd=linked, env=env, check=True, capture_output=True)
        (linked / "a.go").write_text("package main // mine\n", encoding="utf-8")
        git("commit", "-qam", "mine", cwd=linked)
        wait_for(1)
        time.sleep(0.5)
        assert [m.rsplit(": ", 1)[1] for _, m in commits()] == ["mine"], commits()
        jobs = [b["job_id"] for p, b in sent if p == "/memory/add"]
        assert len(jobs) == 1 and jobs[0], jobs

        # A folder of hooks that other repositories share is left alone.
        shared = home / "hooks"
        shared.mkdir()
        odd = home / "mz$(touch PWNED)" / "it's.py"
        odd.parent.mkdir()
        shutil.copy(hook.__file__, odd)
        subprocess.run(["git", "config", "core.hooksPath", str(shared)], cwd=main_dir, env=env, check=True)
        try:
            hook.install_git_hooks(main_dir, script_path=odd)
            raise AssertionError("installed for every repository on the machine")
        except RuntimeError as e:
            assert str(shared) in str(e) and not list(shared.iterdir()), e
            line = str(e).splitlines()[-1]

        # Its line does the same where install-git was run, and nothing elsewhere.
        (shared / "post-commit").write_text("#!/bin/sh\n" + line.replace("--background", "") + "\n", encoding="utf-8")
        (shared / "post-commit").chmod(0o755)
        other = home / "other"
        other.mkdir()
        subprocess.run(["git", "init", "-q"], cwd=other, env=env, check=True)
        subprocess.run(["git", "config", "core.hooksPath", str(shared)], cwd=other, env=env, check=True)
        sent.clear()
        git("commit", "-q", "--allow-empty", "-m", "not yours", cwd=other)
        assert not sent, sent
        git("commit", "-q", "--allow-empty", "-m", "by the line", cwd=main_dir)
        assert [p for p, _ in commits()] == ["shop-project"], commits()
        assert not (main_dir / "PWNED").exists(), "the shell ran what the path of the script says"

        # Without a name of its own the repository is called like the main checkout.
        named = home / "plain"
        named.mkdir()
        git("init", "-q", cwd=named)
        git("commit", "-q", "--allow-empty", "-m", "one", cwd=named)
        git("worktree", "add", "-q", str(home / "plain-fix"), cwd=named)
        before = {k: os.environ.pop(k) for k in ("MZ_PROJECT_ID", "MEMORY_ZONE_PROJECT_ID") if k in os.environ}
        saved_home, os.environ["HOME"] = os.environ.get("HOME", ""), str(home)
        try:
            called = hook.install_git_hooks(home / "plain-fix")["project_id"]
        finally:
            os.environ.update(before, HOME=saved_home)
        assert called.startswith("plain-") and not called.startswith("plain-fix"), called

        # What git ignores stays here, also when git does not answer.
        real, hook._git_output = hook._git_output, lambda *a, **kw: None
        try:
            hook.collect_worktree_files(main_dir)
            raise AssertionError("the whole folder was read instead")
        except RuntimeError:
            pass
        finally:
            hook._git_output = real
    finally:
        server.shutdown()
    print("ok: a linked worktree keeps the project, and commits made without a server are told later")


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

    asked: list[dict] = []

    def ok_transport(_m: str, url: str, _h: dict, payload: dict | None, _t: float):
        if url.endswith("/memory/context"):
            assert payload["include_code"] is True
            asked.append(payload)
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
    # A session begins with what was learned last; a prompt is a question and has none of it.
    hook.handle_claude_session_start(
        json.dumps({"cwd": "/tmp/kode", "hook_event_name": "UserPromptSubmit", "prompt": "who pays"}),
        cfg_loader=fake_cfg,
        transport=ok_transport,
    )
    assert asked[0]["recent"] == hook.NEWEST_FACTS and "recent" not in asked[1], asked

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
    check_every_shape_of_a_secret()
    check_runs_on_old_python()
    check_nothing_is_cut_before_it_is_redacted()
    check_large_checkouts_get_through()
    check_every_missed_commit_is_told()
    check_names_of_projects()
    check_git_hooks_and_incremental_sync()
    check_what_the_server_refuses_and_what_git_removed()
    check_linked_worktree_and_missed_commits()
    check_claude_code_hooks()
    check_each_repository_keeps_its_project()
    print("test_hooks: OK")


if __name__ == "__main__":
    main()
