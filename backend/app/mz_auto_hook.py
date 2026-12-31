#!/usr/bin/env python3
"""Zero-dependency Auto-Hook CLI for Memory Zone (Python 3.9+ stdlib only).

Automates:
  1. Git ``post-commit`` & ``post-checkout`` incremental AST code-graph sync + commit episodes
     (runs detached in the background so ``git commit`` returns immediately).
  2. Claude Code ``SessionStart`` / ``UserPromptSubmit`` context injection (fetches unified
     ``/memory/context`` and injects ``additionalContext``; fails open silently if offline).
  3. Claude Code ``Stop`` durable session capture (redacts secrets, skips trivial turns,
     deduplicates by SHA-256, and posts to ``/memory/add``).

Configuration (environment variables override ``~/.config/memory-zone/env``):
  MZ_URL         Memory Zone base URL (e.g. https://memory.example.com or http://127.0.0.1:8080)
  MZ_API_KEY     Bearer API key (never stored in git-tracked files)
  MZ_PROJECT_ID  Target project_id / repo_key (or stored per worktree in .git/mz-project)
"""

from __future__ import annotations

import argparse
import base64
import fnmatch
import hashlib
import json
import os
import re
import shlex
import stat
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request
import uuid
from itertools import zip_longest
from pathlib import Path
from typing import Any, Callable, Mapping, Optional

MAX_FILE_BYTES = 512 * 1024
MAX_BATCH_FILES = 80
MAX_BATCH_BYTES = 3_500_000  # the server takes 8 MiB, and one request may have two such parts
HOOK_MARKER_BEGIN = "# --- BEGIN memory-zone auto-hook ---"
HOOK_MARKER_END = "# --- END memory-zone auto-hook ---"

# The server parses a whole batch before it answers. The git hooks run in the background,
# so nobody waits, and a first upload of a large repository must not stop half way.
INDEX_TIMEOUT = 120.0

SKIP_DIRS = frozenset({
    ".git", "node_modules", ".next", "dist", "build", "out", "target", "vendor",
    ".venv", "venv", "__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache",
    "coverage", ".turbo", ".idea", ".vscode",
})

SKIP_NAMES = frozenset({
    "package-lock.json", "yarn.lock", "pnpm-lock.yaml", "bun.lockb", "bun.lock",
    "cargo.lock", "go.sum", "poetry.lock", "uv.lock", "pipfile.lock", "composer.lock",
})

SECRET_PATTERNS = (
    ".env", ".env.*", "*.env", "*.pem", "*.key", "*.p12", "*.pfx", "*.jks", "*.keystore",
    "id_rsa", "id_rsa.*", "id_ed25519", "id_ed25519.*", "id_ecdsa", "id_ecdsa.*", "id_dsa",
    ".netrc", ".npmrc", ".pypirc", ".htpasswd", "kubeconfig", "credentials", "credentials.*",
    "secrets.*", "*service-account*.json", "*service_account*.json", "*.tfstate", "*.tfstate.*",
    # What the server refuses by name must not leave the machine either.
    ".envrc", ".env-sample", ".env_local", ".environment", ".git-credentials", "id_rsa*",
    "id_ed25519*", "*.tfstate*", "*.tfvars", ".pgpass", "*.secret", "*.secrets",
)

SETTINGS_SUFFIXES = (
    ".yml", ".yaml", ".toml", ".ini", ".cfg", ".conf", ".properties", ".json", ".tfvars", ".envrc",
    ".jsonc", ".json5", ".cnf",
)

def _hide_basic(match: re.Match[str]) -> str:
    """A name and its password in Base64 go; "Basic authentication" and "Basic Okta setup" stay."""
    value = match[2].rstrip("=").replace("-", "+").replace("_", "/")
    if len(value) % 4 == 1:  # no Base64 has this length
        value = value[:-1]
    try:
        plain = base64.b64decode(value + "=" * (-len(value) % 4)).decode("utf-8")
    except UnicodeDecodeError:
        return match[0]
    return f"{match[1]}[REDACTED_BASIC]" if ":" in plain and len(plain) > 3 and plain.isprintable() else match[0]


_REDACT_RULES: tuple[tuple[re.Pattern[str], Any], ...] = (
    (  # with the key behind it: code and documentation name the first line alone
        re.compile(
            r"-----BEGIN [A-Z ]*PRIVATE KEY-----(?:\s|\\n)+(?:[A-Za-z-]+: [^\n]*\n\s*)*"
            r"(?:[A-Za-z0-9+/=]|\s|\\n){40,}(?:-----END [A-Z ]*PRIVATE KEY-----)?"
        ),
        "[REDACTED_PRIVATE_KEY]",
    ),
    # The same in Base64, as Kubernetes keeps it: it starts with "-----BEGIN ".
    (re.compile(r"\bLS0tLS1CRUdJTi[A-Za-z0-9+/]{40,}={0,2}"), "[REDACTED_PRIVATE_KEY]"),
    (re.compile(r"\b(sk|zp|rk|pk)-[A-Za-z0-9_-]{14,}\b"), "[REDACTED_KEY]"),
    (
        re.compile(
            r"\b(zp_live|mz_live|gh[opsur]|github_pat|[sr]k_live|[sr]k_test|whsec)_[A-Za-z0-9_]{14,}\b"
        ),
        "[REDACTED_TOKEN]",
    ),
    (re.compile(r"\b(?:hf|npm)_[A-Za-z0-9]{30,}\b"), "[REDACTED_TOKEN]"),
    (re.compile(r"\b(?:glpat-[A-Za-z0-9_-]{14,}|xox[abeprs]-[A-Za-z0-9-]{10,}|AIza[A-Za-z0-9_-]{30,})"), "[REDACTED_TOKEN]"),
    # Up to the last "@" of the address, because a password may have one, and so may a user.
    (re.compile(r"\b([a-z][a-z0-9+.-]{0,20}://[^\s:/\"']*):[^\s/\"']+@"), r"\1:[REDACTED]@"),
    # Or a "/", but that is no port or "${port}" with a path behind it.
    (re.compile(r"\b([a-z][a-z0-9+.-]{0,20}://[^\s:/@\"']*):(?!\d{1,5}/|[${<%])[^\s@\"']{1,200}@"), r"\1:[REDACTED]@"),
    (re.compile(r"\bA[KS]IA[0-9A-Z]{16}\b"), "[REDACTED_AWS_KEY]"),
    (  # any of the letters of Base64, but no path such as "bearer app/routes/auth"
        re.compile(
            r"""((?i:Bearer|\bAuthorization["']?\s*[:=,]\s*["']?(?:Token|Api-?Key))\s+["']?)"""
            r"(?=[a-z._/-]*[A-Z0-9+=~]|[a-z._-]{16})[A-Za-z0-9._~+/=-]{16,}"
        ),
        r"\1[REDACTED_BEARER]",
    ),
    (re.compile(r"""(\b(?i:Basic)\s+["']?)([A-Za-z0-9+/_-]+={0,2})"""), _hide_basic),
    (re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}"), "[REDACTED_TOKEN]"),
)

# What stands behind a name such as DB_PASSWORD, or in the "value" that follows such a "name".
_NAME = (
    r"(?:API[_-]?KEY|ACCESS[_-]?KEY|PRIVATE[_-]?KEY|SECRET(?:[_-]?KEY(?:_BASE)?)?"
    r"|TOKEN|PASSWORD|PASSWD|PASSPHRASE|(?-i:_PASS|_PWD))"
)
# A limited number of blanks: without a limit the time grows with the square of them.
_PAIR = rf"""name\\*["']?\s{{0,200}}[:=]\s{{0,200}}\\*["']?[\w.-]*{_NAME}\\*["']?\s{{0,200}},?\s{{0,200}}\\*["']?value\\*["']?"""
_QUOTED = (
    r"""\"""[\s\S]+?\"""|\'\'\'[\s\S]+?\'\'\'"""
    r"""|"(?:[^"\\\n]|\\.)+"|'(?:[^'\\\n]|\\.|'')+'"""
)
# In a message all of it goes, also from "**API key:** `abc`".
_IN_MESSAGE = re.compile(
    rf"""(?i)\b([A-Z0-9_]*{_NAME.replace("[_-]", "[ _-]")}[\\"'`*_]*|{_PAIR})"""
    rf"""(\s*[:=]+>?[`*]*\s*)({_QUOTED}|`[^`\n]+`|\S+)"""
)
# In a file with settings it stays on its line, and what is a list, a reference, a switch or a
# small number stays, so that the file can still be read.
_STAYS = r"""(?!(?:true|false|null|none|~|\d{1,5})[ \t]*(?:[,}\]#\r\n]|$)|\$[A-Za-z_{(])"""
_ON_ITS_LINE = re.compile(  # up to the end of it: a password may have spaces, commas and brackets
    rf"""(?im)(^[ \t]*(?:(?:-|export)[ \t]+)*["']?[^\s:=#"'{{\[]*{_NAME}["']?|\b{_PAIR})"""
    rf"""([ \t]*(?:=|:(?![ \t]*[|>*]))[ \t]*){_STAYS}(?![\[{{"'])"""
    r"""([^ \t\r\n]+(?:[ \t]+(?!#)[^ \t\r\n]+)*)"""
)
_IN_SETTINGS = re.compile(
    rf"""(?i)\b([A-Z0-9_]*{_NAME}(?:\\*["'])?|{_PAIR})([ \t]*[:=]+>?[ \t]*){_STAYS}"""
    rf"""({_QUOTED}|["'](?![\s,}}\]"']|$)[^\r\n]*|[^\s"'{{}}\[\]|>&*,][^\s,}}\]]*)"""
)
# A name whose value may go on below it: after nothing at all, "|", ">", an open quotation or words.
_OPEN = re.compile(
    rf"""(?i)([ \t]*(?:-[ \t]+)*)["']?[^\s:=#"'{{\[]*{_NAME}["']?[ \t]*([:=])[ \t]*(?:[&!]\S*[ \t]+)*"""
    r"""(?:([|>][-+\d]*[ \t]*(?:#.*)?|"(?:[^"\\]|\\.)*\\?|'[^']*)|(?![ \t]*[\[{*"']).*)\r?$"""
)
# Below such a name, but no value: another name, a list, a reference or a comment.
_NO_VALUE = re.compile(
    r""":(?:(?:"[^"]*"|'[^']*'|[^\s"':][^:]*)[ \t]*:(?:\s|$)|-(?:\s|$)|\*)"""
    r"""|=[\w.-]+[ \t]*=(?!=*\s*$)|[:=](?:[#\[\]{}]|\$[A-Za-z_{(])"""
)


def _hide(match: re.Match[str]) -> str:
    quote = match[3][0] if match[3][0] in "\"'`" else ""
    lines = "\n" * match[3].count("\n")  # so that what stands below keeps its number
    return f"{match[1]}{match[2]}{quote}[REDACTED]{lines}{quote}"


def _hide_below(text: str, in_message: bool = False) -> str:
    """YAML may put a value on the lines below its name, each further in than the name. Every line
    is hidden by itself, so that the others keep their numbers. In a message only what stands
    below "|" or ">": there "Token:" can be the start of a paragraph."""
    lines = text.split("\n")
    name, sure = None, False
    for i, line in enumerate(lines):
        inner = line.lstrip(" \t")
        if not inner.strip():
            continue
        depth = len(line) - len(inner)
        if name and depth > len(name[1]) and (sure or not _NO_VALUE.match(name[2] + inner)):
            lines[i] = line[:depth] + "[REDACTED]" + ("\r" if line.endswith("\r") else "")
            sure = True
            continue
        name = _OPEN.match(line)
        sure = bool(name and name[3])
        if in_message and not (sure and name[3][0] in "|>"):
            name = None
    return "\n".join(lines)


# Optional, because Python 3.9 evaluates this line and has no "| None".
TransportFn = Callable[[str, str, dict[str, str], Optional[dict[str, Any]], float], tuple[int, Any]]


def redact_secrets(text: str) -> str:
    out = text or ""
    for pat, repl in _REDACT_RULES:
        out = pat.sub(repl, out)
    return _IN_MESSAGE.sub(_hide, _hide_below(out, in_message=True))


def redact_file(rel_path: str, text: str) -> str:
    """The text of a file without secrets. In a program "password: str" and "token = read()" are
    no secrets, so what stands behind such a name goes only from files with settings."""
    for pattern, repl in _REDACT_RULES:
        text = pattern.sub(repl, text)
    if not rel_path.lower().endswith(SETTINGS_SUFFIXES):
        return text
    return _IN_SETTINGS.sub(_hide, _ON_ITS_LINE.sub(_hide, _hide_below(text)))


def is_secret_or_ignored(rel_path: str) -> bool:
    parts = rel_path.split("/")
    if any(p in SKIP_DIRS for p in parts[:-1]):
        return True
    base = parts[-1].lower()
    if base in SKIP_NAMES or base.endswith((".min.js", ".min.css", ".map", ".pyc", ".so", ".dylib")):
        return True
    return any(fnmatch.fnmatchcase(base, pat) for pat in SECRET_PATTERNS)


def _parse_env_file(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    if not path.is_file():
        return values
    try:
        raw = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return values
    for line in raw.splitlines():
        s = line.strip()
        if not s or s.startswith("#"):
            continue
        if s.startswith("export "):
            s = s[7:].strip()
        if "=" not in s:
            continue
        k, v = s.split("=", 1)
        val = v.strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
            val = val[1:-1]
        values[k.strip()] = val
    return values


def _git_output(cwd: Path, *args: str, timeout: float = 5.0) -> str | None:
    # Git names the checkout of a hook in GIT_DIR and the like, which would win over cwd.
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    try:
        proc = subprocess.run(
            ["git", *args],
            cwd=str(cwd),
            capture_output=True,
            encoding="utf-8",
            errors="replace",  # one old name or message in Latin-1 stopped every sync after it
            timeout=timeout,
            check=False,
            env=env,
        )
        if proc.returncode == 0:
            return proc.stdout.strip()
    except (OSError, subprocess.SubprocessError):
        pass
    return None


def resolve_git_root_and_dir(start_dir: Path) -> tuple[Path, Path | None]:
    top = _git_output(start_dir, "rev-parse", "--show-toplevel")
    git_dir = _git_output(start_dir, "rev-parse", "--git-dir")
    if top and git_dir:
        root = Path(top).resolve()
        gd = Path(git_dir)
        if not gd.is_absolute():
            gd = (start_dir / gd).resolve()
        return root, gd
    return start_dir.resolve(), None


def derive_tree_id(root: Path, git_dir: Path | None) -> str:
    anchor = str((git_dir or root).resolve())
    return hashlib.sha256(anchor.encode("utf-8")).hexdigest()[:32]


def common_git_dir(git_dir: Path) -> Path:
    """What the checkouts of a repository share: git_dir itself but in a linked worktree."""
    common = git_dir / "commondir"
    if not common.is_file():
        return git_dir
    return (git_dir / common.read_text(encoding="utf-8", errors="replace").strip()).resolve()


def saved_project_id(git_dir: Path | None) -> str:
    """The project that `install --project-id` wrote down for this repository, or nothing."""
    proj_file = common_git_dir(git_dir) / "mz-project" if git_dir is not None else None
    if proj_file is None or not proj_file.is_file():
        return ""
    return proj_file.read_text(encoding="utf-8", errors="replace").strip()


def derive_default_project_id(root: Path, git_dir: Path | None) -> str:
    if saved := saved_project_id(git_dir):
        return saved
    slug = re.sub(r"[^A-Za-z0-9_-]+", "-", root.name).strip("-") or "repo"
    slug = re.sub(r"_{2,}", "_", slug)  # the server keeps "__" for its own ids
    suffix = hashlib.sha256(str(root).encode("utf-8")).hexdigest()[:12]
    return f"{slug[:51]}-{suffix}"  # 64 in all, and never without what tells two folders apart


def load_config(
    repo_dir: Path, explicit_project: str = "", named_after: Path | None = None
) -> dict[str, str]:
    """``named_after``: the folder that a repository without a project of its own is called after,
    when that is not the checkout."""
    home = Path.home()
    file_env = {
        **_parse_env_file(home / ".kode" / ".env"),
        **_parse_env_file(home / ".config" / "memory-zone" / "env"),
    }

    def pick(*keys: str, sources: tuple[Mapping[str, str], ...] = (os.environ, file_env)) -> str:
        for source in sources:  # the environment first, under any of the names
            for k in keys:
                if val := (source.get(k) or "").strip():
                    return val
        return ""

    root, git_dir = resolve_git_root_and_dir(repo_dir)
    url = pick("MZ_URL", "MEMORY_ZONE_URL").rstrip("/")
    api_key = pick("MZ_API_KEY", "MEMORY_ZONE_API_KEY", "KODE_REMOTE_API_KEY")
    # What a repository has written down goes before the file of the home directory, which is
    # one for all repositories: the commits of the first went to the project of the second.
    project_keys = ("MZ_PROJECT_ID", "MEMORY_ZONE_PROJECT_ID")
    project_id = (
        explicit_project.strip()
        or pick(*project_keys, sources=(os.environ,))
        or saved_project_id(git_dir)
        or pick(*project_keys, sources=(file_env,))
        or derive_default_project_id(named_after or root, git_dir)
    )
    return {
        "url": url,
        "api_key": api_key,
        "project_id": project_id,
        "root": str(root),
        "git_dir": str(git_dir) if git_dir else "",
        "tree_id": derive_tree_id(root, git_dir),
    }


def default_transport(
    method: str,
    url: str,
    headers: dict[str, str],
    payload: dict[str, Any] | None,
    timeout: float,
) -> tuple[int, Any]:
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    req_headers = {"Accept": "application/json", **headers}
    if data is not None:
        req_headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=req_headers, method=method)
    # Bypass HTTP proxy for loopback targets so local servers always connect directly.
    host = urllib.parse.urlparse(url).hostname or ""
    opener = (
        urllib.request.build_opener(urllib.request.ProxyHandler({}))
        if host in ("127.0.0.1", "localhost", "::1")
        else urllib.request.build_opener()
    )
    try:
        with opener.open(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            return resp.status, (json.loads(raw) if raw else {})
    except urllib.error.HTTPError as err:
        raw = err.read().decode("utf-8", errors="replace") if err.fp else ""
        try:
            parsed = json.loads(raw) if raw else {"detail": str(err)}
        except ValueError:
            parsed = {"detail": raw or str(err)}
        return err.code, parsed


def collect_worktree_files(root: Path, use_git: bool = True) -> dict[str, tuple[str, str]]:
    """Return ``{rel_path: (sha256_hex, text_content)}`` for eligible source files under ``root``."""
    candidates: list[str] = []
    if use_git:
        out = _git_output(
            root, "ls-files", "-z", "--cached", "--others", "--exclude-standard", timeout=60.0
        )
        if out is None:
            # Not the folder instead: that would send what the repository ignores.
            raise RuntimeError(f"git did not list the files of {root}")
        candidates = [p for p in out.split("\x00") if p]
    else:
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS]
            rel_dir = os.path.relpath(dirpath, root)
            for fn in filenames:
                rel = fn if rel_dir == "." else f"{rel_dir}/{fn}"
                candidates.append(rel.replace("\\", "/"))

    collected: dict[str, tuple[str, str]] = {}
    for rel in sorted(set(candidates)):
        if not rel or rel.startswith("/") or ".." in rel.split("/") or is_secret_or_ignored(rel):
            continue
        full = root / rel
        try:
            st = full.lstat()
            if not stat.S_ISREG(st.st_mode) or st.st_size > MAX_FILE_BYTES:
                continue
            raw = full.read_bytes()
        except OSError:
            continue
        if b"\x00" in raw[:8192]:
            continue
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError:
            continue
        # The hash is that of the text that is sent, or the server's copy would never match.
        text = redact_file(rel, text)
        collected[rel] = (hashlib.sha256(text.encode("utf-8")).hexdigest(), text)
    return collected


def _forget_removed_worktrees(
    cfg: dict[str, str], headers: dict[str, str], transport: TransportFn, timeout: float
) -> None:
    """Delete from the server the checkouts of linked worktrees that git has removed. The id of a
    checkout comes from the name of its worktree, so nothing else would ever touch them again.

    Each is written down in the repository when it is synced, so this is about worktrees of this
    repository on this machine. Another one with the same path and worktree has the same id: what it
    has sent goes too, and comes back with its next sync."""
    git_dir = Path(cfg["git_dir"]) if cfg["git_dir"] else None
    if git_dir is None:
        return
    common = common_git_dir(git_dir)
    notes = common / "mz-worktrees"
    try:
        if common != git_dir:
            notes.mkdir(exist_ok=True)
            (notes / cfg["tree_id"]).write_text(f"{cfg['project_id']}\n{git_dir.name}\n", encoding="utf-8")
        if not notes.is_dir():
            return
        for note in notes.iterdir():
            project_id, _, name = note.read_text(encoding="utf-8", errors="replace").strip().partition("\n")
            if not name or (common / "worktrees" / name).exists():
                continue
            url = f"{cfg['url']}/code/{urllib.parse.quote(project_id, safe='')}/{note.name}"
            status, _ = transport("DELETE", url, headers, None, timeout)
            if status == 200:
                note.unlink()
    except OSError:
        pass  # the next sync tries again


def _in_parts(items: list[Any], most: int = 0) -> list[list[Any]]:
    """The items in lists that each fit into one request, or one empty list. Measured as they are
    sent: in JSON an emoji of 4 bytes takes 12 and a line break takes 2."""
    parts: list[list[Any]] = [[]]
    size = 0
    for item in items:
        length = len(json.dumps(item)) + 2
        if parts[-1] and (len(parts[-1]) == most or size + length > MAX_BATCH_BYTES):
            parts.append([])
            size = 0
        parts[-1].append(item)
        size += length
    return parts


def sync_code_worktree(
    cfg: dict[str, str],
    transport: TransportFn = default_transport,
    timeout: float = 15.0,
) -> dict[str, Any]:
    """Incrementally diff and push changed AST source files to Memory Zone (0 LLM tokens)."""
    if not cfg["url"] or not cfg["api_key"]:
        return {"status": "skipped", "reason": "missing MZ_URL or MZ_API_KEY"}

    root = Path(cfg["root"])
    files = collect_worktree_files(root, use_git=bool(cfg["git_dir"]))
    headers = {"Authorization": f"Bearer {cfg['api_key']}"}
    repo_key = cfg["project_id"]
    tree_id = cfg["tree_id"]

    # Ensure project row exists (idempotent; 400/409 if already present is fine).
    transport(
        "POST",
        f"{cfg['url']}/projects",
        headers,
        {"id": repo_key, "name": root.name},
        timeout,
    )

    manifest = [{"rel_path": rel, "sha256": sha} for rel, (sha, _) in files.items()]
    to_upload: list[str] = []
    # The server names what it does not take, by its path here and by its content below.
    rejected: list[Any] = []
    extra: set[str] | None = None
    for part in _in_parts(manifest):
        status, diff_body = transport(
            "POST",
            f"{cfg['url']}/code/diff",
            headers,
            {"repo_key": repo_key, "tree_id": tree_id, "files": part},
            timeout,
        )
        if status != 200 or not isinstance(diff_body, dict):
            return {"status": "error", "code": status, "detail": diff_body}
        to_upload += [rel for rel in (diff_body.get("missing_or_changed") or []) if rel in files]
        rejected += diff_body.get("rejected_paths") or []
        # To the server the files of the other parts are extra: gone is only what no part has.
        not_here = set(diff_body.get("extra_on_server") or [])
        extra = not_here if extra is None else extra & not_here
    to_delete = sorted(extra or ())
    _forget_removed_worktrees(cfg, headers, transport, timeout)

    if not to_upload and not to_delete:
        return {
            "status": "partial" if rejected else "unchanged",
            "repo_key": repo_key,
            "tree_id": tree_id,
            "checked_files": len(files),
            "uploaded_files": 0,
            "deleted_files": 0,
            "rejected_paths": rejected,
        }

    uploads = [{"rel_path": rel, "content": files[rel][1]} for rel in to_upload]
    uploaded = 0
    last_res: dict[str, Any] = {}
    for batch, dels in zip_longest(_in_parts(uploads, MAX_BATCH_FILES), _in_parts(to_delete), fillvalue=[]):
        st_code, res = transport(
            "POST",
            f"{cfg['url']}/code/index-files",
            headers,
            {
                "repo_key": repo_key,
                "tree_id": tree_id,
                "files": batch,
                "deleted_paths": dels,
                "replace_all": False,
            },
            max(timeout, INDEX_TIMEOUT),
        )
        if st_code != 200:
            return {"status": "error", "code": st_code, "detail": res}
        refused = (res.get("rejected_paths") or []) if isinstance(res, dict) else []
        rejected += refused
        uploaded += len({f["rel_path"] for f in batch} - {r.get("rel_path") for r in refused})
        if isinstance(res, dict):
            last_res = res

    return {
        "status": "partial" if rejected else "synced",
        "repo_key": repo_key,
        "tree_id": tree_id,
        "uploaded_files": uploaded,
        "deleted_files": len(to_delete),
        "indexed_files": last_res.get("indexed_files", len(files)),
        "rejected_paths": rejected,
    }


def _add_memory(
    cfg: dict[str, str], message: dict[str, Any], transport: TransportFn, timeout: float
) -> tuple[int, Any]:
    """Queue one message, creating the project first when the server does not know it yet."""
    headers = {"Authorization": f"Bearer {cfg['api_key']}"}
    st_code, res = transport("POST", f"{cfg['url']}/memory/add", headers, message, timeout)
    if st_code == 404:
        transport("POST", f"{cfg['url']}/projects", headers, {"id": cfg["project_id"]}, timeout)
        st_code, res = transport("POST", f"{cfg['url']}/memory/add", headers, message, timeout)
    return st_code, res


def record_git_commit_episode(
    cfg: dict[str, str],
    transport: TransportFn = default_transport,
    timeout: float = 8.0,
) -> dict[str, Any]:
    """Capture the latest git commit metadata (redacted, deduplicated) as a Memory Zone episode."""
    if not cfg["url"] or not cfg["api_key"] or not cfg["git_dir"]:
        return {"status": "skipped"}

    root = Path(cfg["root"])
    head_sha = _git_output(root, "rev-parse", "HEAD")
    if not head_sha:
        return {"status": "skipped", "reason": "no HEAD"}

    marker = Path(cfg["git_dir"]) / "mz-last-commit"
    last = marker.read_text(encoding="utf-8", errors="replace").strip() if marker.is_file() else ""
    if last == head_sha:
        return {"status": "duplicate", "commit": head_sha[:12]}
    # Also those of the time when the server was away. After a rebase or on another branch the
    # last one is no ancestor, and only the newest is told.
    missed: list[str] = []
    email = _git_output(root, "log", "-1", "--pretty=format:%ce")  # whoever has just committed
    if last and email and _git_output(
        root, "merge-base", "--is-ancestor", last, head_sha, timeout=60.0
    ) is not None:
        # Not those of others, which a pull has brought. All of them: the marker moves past each.
        missed = (_git_output(
            root, "rev-list", "--reverse", "--first-parent", "--fixed-strings", f"--committer=<{email}>",
            f"{last}..{head_sha}", timeout=60.0,
        ) or "").split()
    res: dict[str, Any] = {}
    for sha in [*(s for s in missed if s != head_sha), head_sha]:
        res = _record_commit(cfg, root, sha, transport, timeout)
        if res["status"] != "queued":
            break
        try:
            marker.write_text(sha + "\n", encoding="utf-8")
        except OSError:
            break
    return res


def _record_commit(
    cfg: dict[str, str], root: Path, head_sha: str, transport: TransportFn, timeout: float
) -> dict[str, Any]:
    branch = _git_output(root, "rev-parse", "--abbrev-ref", "HEAD") or "HEAD"
    meta = _git_output(root, "log", "-1", "--pretty=format:%an%n%s%n%b", head_sha) or ""
    stat_txt = _git_output(root, "show", "--stat", "--format=", head_sha) or ""
    lines = meta.splitlines()
    author = lines[0].strip() if lines else "developer"
    subject = lines[1].strip() if len(lines) > 1 else ""
    # Shortened without its secrets: half of one, such as an address cut before its "@", is not found.
    body = redact_secrets("\n".join(lines[2:]).strip())[:1200]

    # Filter secret paths from --stat summary and redact inline secrets.
    safe_stat_lines = [
        ln for ln in stat_txt.splitlines()[:25]
        if not any(fnmatch.fnmatchcase(ln.split("|", 1)[0].strip().rsplit("/", 1)[-1].lower(), p) for p in SECRET_PATTERNS)
    ]
    episode = redact_secrets(
        f"Git commit {head_sha[:12]} on branch {branch} by {author}: {subject}"
        + (f"\n\n{body}" if body else "")
        + ("\n\nChanged files:\n" + "\n".join(safe_stat_lines) if safe_stat_lines else "")
    )

    st_code, res = _add_memory(
        cfg,
        {
            "project_id": cfg["project_id"],
            "message": episode,
            "role": "developer",
            "saga": "git-commits",
            # Hooks of commits in quick succession tell the same one, and the server takes it once.
            "job_id": str(uuid.uuid5(uuid.NAMESPACE_URL, f"{cfg['project_id']}#{head_sha}")),
        },
        transport,
        timeout,
    )
    if st_code == 200:
        return {"status": "queued", "commit": head_sha[:12]}
    return {"status": "error", "code": st_code, "detail": res}


# How many of the newest facts a session begins with.
NEWEST_FACTS = 12


def handle_claude_session_start(
    stdin_text: str,
    cfg_loader: Callable[[Path, str], dict[str, str]] = load_config,
    transport: TransportFn = default_transport,
    timeout: float = 3.5,
) -> str:
    """Read Claude Code hook JSON, fetch unified /memory/context, return JSON stdout (or '')."""
    try:
        payload = json.loads(stdin_text) if stdin_text.strip() else {}
    except ValueError:
        payload = {}

    cwd = Path(payload.get("cwd") or os.getcwd())
    event_name = payload.get("hook_event_name") or "SessionStart"
    prompt = (payload.get("prompt") or "").strip()
    query = prompt or (
        f"Active architecture decisions, constraints, and recent changes in {cwd.name}"
    )
    cfg = cfg_loader(cwd, "")
    if not cfg["url"] or not cfg["api_key"]:
        return ""

    st_code, body = transport(
        "POST",
        f"{cfg['url']}/memory/context",
        {"Authorization": f"Bearer {cfg['api_key']}"},
        {
            "project_id": cfg["project_id"],
            "query": redact_secrets(query)[:500],  # a prompt may have one, and the embedder reads it
            "max_tokens": 1800,
            "include_code": True,
            "tree_id": cfg["tree_id"],
            # Without a question what was learned last counts, and not what is like the sentence above.
            **({} if prompt else {"recent": NEWEST_FACTS}),
        },
        timeout,
    )
    if st_code != 200 or not isinstance(body, dict):
        return ""
    ctx = (body.get("context") or "").strip()
    if not ctx or int((body.get("budget") or {}).get("assembled_items", 1)) == 0:
        return ""
    return json.dumps({
        "hookSpecificOutput": {
            "hookEventName": event_name,
            "additionalContext": f"[Memory Zone ({cfg['project_id']})]\n{ctx}",
        }
    })


def _extract_last_assistant_text(transcript_path: str) -> str:
    p = Path(transcript_path).expanduser()
    if not p.is_file():
        return ""
    try:
        lines = p.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return ""
    for line in reversed(lines[-80:]):
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except ValueError:
            continue
        msg = row.get("message") if isinstance(row.get("message"), dict) else row
        if msg.get("role") != "assistant":
            continue
        content = msg.get("content")
        if isinstance(content, str) and content.strip():
            return content.strip()
        if isinstance(content, list):
            texts = [
                blk.get("text", "")
                for blk in content
                if isinstance(blk, dict) and blk.get("type") == "text" and blk.get("text")
            ]
            if texts:
                return "\n".join(texts).strip()
    return ""


def handle_claude_stop(
    stdin_text: str,
    cfg_loader: Callable[[Path, str], dict[str, str]] = load_config,
    transport: TransportFn = default_transport,
    cache_dir: Path | None = None,
    timeout: float = 5.0,
) -> dict[str, Any]:
    """Capture non-trivial final assistant summary from Claude Code Stop hook into memory."""
    try:
        payload = json.loads(stdin_text) if stdin_text.strip() else {}
    except ValueError:
        return {"status": "skipped", "reason": "invalid json"}

    if payload.get("stop_hook_active"):
        return {"status": "skipped", "reason": "stop_hook_active"}

    cwd = Path(payload.get("cwd") or os.getcwd())
    summary = (payload.get("last_assistant_message") or "").strip()
    if not summary and payload.get("transcript_path"):
        summary = _extract_last_assistant_text(str(payload["transcript_path"]))

    if len(summary) < 80:
        return {"status": "skipped", "reason": "too short"}

    cleaned = redact_secrets(summary)[:4500]
    digest = hashlib.sha256(cleaned.encode("utf-8")).hexdigest()
    state_dir = cache_dir or (Path.home() / ".cache" / "memory-zone")
    cfg = cfg_loader(cwd, "")
    # One for each project: the same words said in another one are news there.
    where = hashlib.sha256(cfg["project_id"].encode("utf-8")).hexdigest()[:12]
    marker = state_dir / f"last_claude_stop.{where}.sha256"
    try:
        if marker.is_file() and marker.read_text(encoding="utf-8").strip() == digest:
            return {"status": "duplicate"}
    except OSError:
        pass

    if not cfg["url"] or not cfg["api_key"]:
        return {"status": "skipped", "reason": "missing config"}

    st_code, res = _add_memory(
        cfg,
        {
            "project_id": cfg["project_id"],
            "agent_id": "claude-code",
            "message": cleaned,
            "role": "assistant",
            "saga": "claude-sessions",
        },
        transport,
        timeout,
    )
    if st_code == 200:
        try:
            state_dir.mkdir(parents=True, exist_ok=True)
            marker.write_text(digest + "\n", encoding="utf-8")
        except OSError:
            pass
        return {"status": "queued", "sha256": digest[:12]}
    return {"status": "error", "code": st_code, "detail": res}


def _upsert_hook_file(hook_path: Path, command_line: str) -> None:
    block = f"{HOOK_MARKER_BEGIN}\n{command_line}\n{HOOK_MARKER_END}\n"
    if hook_path.is_file():
        existing = hook_path.read_text(encoding="utf-8", errors="replace")
        if HOOK_MARKER_BEGIN in existing and HOOK_MARKER_END in existing:
            pattern = re.compile(
                re.escape(HOOK_MARKER_BEGIN) + r".*?" + re.escape(HOOK_MARKER_END) + r"\n?",
                re.DOTALL,
            )
            updated = pattern.sub(block, existing)
        else:
            sep = "" if existing.endswith("\n") else "\n"
            updated = existing + sep + "\n" + block
    else:
        updated = "#!/bin/sh\n\n" + block

    hook_path.parent.mkdir(parents=True, exist_ok=True)
    hook_path.write_text(updated, encoding="utf-8")
    hook_path.chmod(hook_path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)


def install_git_hooks(repo_dir: Path, project_id: str = "", script_path: Path | None = None) -> dict[str, Any]:
    root, git_dir = resolve_git_root_and_dir(repo_dir)
    if git_dir is None:
        raise RuntimeError(f"{repo_dir} is not inside a Git repository")

    # Where git looks for them: not in the folder of a linked worktree, and elsewhere with
    # core.hooksPath. A hook runs in the checkout of the commit, which is $PWD.
    common = common_git_dir(git_dir).resolve()
    # Written down also when it was not given: a linked worktree would get a project of its own,
    # or give its name to all. Git knows where the checkout of a submodule is; a bare repository
    # has none and gives its own name.
    if git_dir.resolve() == common:
        main_checkout = root
    elif common.name == ".git":
        main_checkout = common.parent
    else:
        main_checkout = Path(_git_output(common, "rev-parse", "--show-toplevel") or common)
    project = load_config(root, project_id, main_checkout)["project_id"]
    (common / "mz-project").write_text(project + "\n", encoding="utf-8")
    hooks_dir = (root / (_git_output(root, "rev-parse", "--git-path", "hooks") or git_dir / "hooks")).resolve()
    # Quoted for the shell: in double quotes it would expand a "$" in the path.
    self_path = shlex.quote(str((script_path or Path(__file__)).resolve()))
    if ".husky" in hooks_dir.parts or not any(hooks_dir.is_relative_to(d) for d in (root.resolve(), common)):
        raise RuntimeError(
            f"git reads the hooks of this repository from {hooks_dir}, which is shared with others or belongs to "
            f"husky. No hook was installed. This line in your post-commit hook does the same, and only for "
            f"repositories that install-git was run in:\n"
            f'[ ! -f "$(git rev-parse --git-common-dir)/mz-project" ] || '
            f'python3 {self_path} git-post-commit --repo-dir "$PWD" --background || true'
        )

    run = f"{shlex.quote(sys.executable or 'python3')} {self_path}"
    _upsert_hook_file(
        hooks_dir / "post-commit",
        f'{run} git-post-commit --repo-dir "$PWD" --background >/dev/null 2>&1 || true',
    )
    _upsert_hook_file(
        hooks_dir / "post-checkout",
        f'{run} git-post-checkout "$@" --repo-dir "$PWD" --background >/dev/null 2>&1 || true',
    )
    return {
        "status": "installed",
        "git_root": str(root),
        "hooks": [str(hooks_dir / "post-commit"), str(hooks_dir / "post-checkout")],
        "project_id": project,
    }


def _spawn_detached(argv: list[str]) -> None:
    subprocess.Popen(
        [sys.executable or "python3", str(Path(__file__).resolve()), *argv],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Memory Zone zero-effort auto-hook helper")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_inst = sub.add_parser("install-git", help="Install non-blocking post-commit & post-checkout hooks")
    p_inst.add_argument("--repo-dir", default=".")
    p_inst.add_argument("--project-id", default="")

    p_sync = sub.add_parser("sync-code", help="Incrementally diff and sync worktree AST code graph")
    p_sync.add_argument("--repo-dir", default=".")
    p_sync.add_argument("--project-id", default="")

    p_pc = sub.add_parser("git-post-commit", help="Git post-commit hook entry point")
    p_pc.add_argument("--repo-dir", default=".")
    p_pc.add_argument("--project-id", default="")
    p_pc.add_argument("--no-commit-memory", action="store_true")
    p_pc.add_argument("--background", action="store_true")

    p_co = sub.add_parser("git-post-checkout", help="Git post-checkout hook entry point")
    p_co.add_argument("prev_head", nargs="?", default="")
    p_co.add_argument("new_head", nargs="?", default="")
    p_co.add_argument("branch_flag", nargs="?", default="1")
    p_co.add_argument("--repo-dir", default=".")
    p_co.add_argument("--project-id", default="")
    p_co.add_argument("--background", action="store_true")

    sub.add_parser("claude-session-start", help="Claude Code SessionStart / UserPromptSubmit hook")
    sub.add_parser("claude-stop", help="Claude Code Stop hook")

    args = parser.parse_args(argv)
    try:
        if args.cmd == "install-git":
            res = install_git_hooks(Path(args.repo_dir), args.project_id)
            print(json.dumps(res, indent=2))
            return 0

        if args.cmd == "sync-code":
            res = sync_code_worktree(load_config(Path(args.repo_dir), args.project_id))
            print(json.dumps(res, indent=2))
            return 1 if res["status"] == "error" else 0

        if args.cmd == "git-post-commit":
            if args.background:
                fwd = ["git-post-commit", "--repo-dir", args.repo_dir]
                if args.project_id:
                    fwd.extend(["--project-id", args.project_id])
                if args.no_commit_memory:
                    fwd.append("--no-commit-memory")
                _spawn_detached(fwd)
                return 0
            cfg = load_config(Path(args.repo_dir), args.project_id)
            # Each commit of a rebase has been told before.
            rebase = any((Path(cfg["git_dir"]) / d).exists() for d in ("rebase-merge", "rebase-apply"))
            if not args.no_commit_memory and not rebase:  # first: it is short, and the code may not get through
                record_git_commit_episode(cfg)
            sync_code_worktree(cfg)
            return 0

        if args.cmd == "git-post-checkout":
            if args.branch_flag != "1" or (args.prev_head and args.prev_head == args.new_head):
                return 0
            if args.background:
                fwd = [
                    "git-post-checkout", args.prev_head, args.new_head, args.branch_flag,
                    "--repo-dir", args.repo_dir,
                ]
                if args.project_id:
                    fwd.extend(["--project-id", args.project_id])
                _spawn_detached(fwd)
                return 0
            cfg = load_config(Path(args.repo_dir), args.project_id)
            sync_code_worktree(cfg)
            return 0

        if args.cmd == "claude-session-start":
            out = handle_claude_session_start(sys.stdin.read())
            if out:
                print(out)
            return 0

        if args.cmd == "claude-stop":
            handle_claude_stop(sys.stdin.read())
            return 0
    except Exception:
        # Hooks must fail open (exit 0) so an unreachable memory server never breaks git or Claude.
        if args.cmd in ("install-git", "sync-code"):
            raise
        return 0
    return 0


if __name__ == "__main__":
    sys.exit(main())
