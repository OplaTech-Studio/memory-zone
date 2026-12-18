"""Self-check of the code graph built from checkouts that kode synced (POST /code/sync).

kode sends only chunk text and labels (symbol_name, symbol_kind, lines): no calls, receivers,
interface method lists or imports, labels Go members ``*Type.method``, and redacts
``key|token|auth...: value`` look-alikes in the text, which can leave Go that no longer parses
(``repoKeys :[redacted] ...``). The fixture is excerpts of real kode files (MIT, github.com/
OplaTech-Studio/kode), chunked and redacted the way kode's uploader does. It pins:

- :CALLS resolve through the caller's imports: ``sandbox.Wrap`` reaches only package sandbox
  (so tools/types.go's defaultCommandRunner is a caller of Wrap), and ``errors.New`` never
  reaches the repository's own ``New`` constructors; same-name functions of other packages,
  and methods called on values outside the caller's imports, are never linked; the same holds
  for Python and TypeScript imports.
- Go :IMPLEMENTS from kode's chunks: ui.Prompter and headlessApprover implement dap.Approver
  (kode's own compile-time checks), shellTool implements tools.Tool, also when a redacted line
  breaks the file's parse.
- Memory facts link to a symbol by whole identifier: "privilege wrappers" is not ``Wrap``,
  "runs" is not ``Run``; a fact naming ``sandbox.Wrap`` or the file ranks first.
- A checkout whose graph was built by an older server (bare-name calls, no import bindings,
  graph_version 0) gets exactly the graph of a fresh sync, without a re-upload: on its next
  sync that changes a file, or at once via POST /code/{repo_key}/{tree_id}/relink; a relink
  that failed is repaired the same way.

Run with: python -m app.test_code_kode
"""

import asyncio
import hashlib
import logging
import os
import re
import tempfile
from types import SimpleNamespace

os.environ.setdefault("NEO4J_PASSWORD", "x")
os.environ.setdefault("ADMIN_PASSWORD", "x")
os.environ.setdefault("JWT_SECRET_KEY", "t" * 32)
os.environ["DATABASE_URL"] = f"sqlite:///{os.path.join(tempfile.mkdtemp(), 'code_kode.db')}"

from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from app.auth import verify_caller  # noqa: E402
from app.config import settings  # noqa: E402
from app.dependencies import get_graphiti  # noqa: E402
from app.groups import register_group  # noqa: E402
from app.models.database import DBCodeTree, DBUser, SessionLocal, init_db  # noqa: E402
from app.routes import code as code_routes  # noqa: E402
from app.services import code_ast, code_graph, code_index  # noqa: E402
from app.test_code_graph import GraphAwareFakeNeo4j  # noqa: E402

REPO = "kode-0123456789abcdef0123456789abcdef"
TREE = "1" * 32
MOD = "github.com/OplaTech-Studio/kode"

KODE_FILES: dict[str, str] = {
    "internal/sandbox/seatbelt_darwin.go": """//go:build darwin

package sandbox

import (
	"errors"
	"os"

	"github.com/OplaTech-Studio/kode/internal/procgroup"
)

const darwinSandboxExec = "/usr/bin/sandbox-exec"

// Detect reports Seatbelt sandbox availability on macOS.
func Detect(_ string) Status {
	info, err := os.Stat(darwinSandboxExec)
	if err != nil || info.IsDir() || info.Mode()&0o111 == 0 {
		return Status{Available: false, Backend: "seatbelt"}
	}
	return Status{Available: true, Backend: "seatbelt", Detail: darwinSandboxExec}
}

// Wrap wraps spec using macOS Seatbelt (/usr/bin/sandbox-exec).
func Wrap(_ string, spec procgroup.Spec, policy Policy) (procgroup.Spec, error) {
	st := Detect("")
	if !st.Available {
		return procgroup.Spec{}, errors.New(st.Detail)
	}
	return WrapForSeatbelt(darwinSandboxExec, spec, policy)
}

// RunHelper is unused on macOS because Seatbelt uses /usr/bin/sandbox-exec directly.
func RunHelper(_ []string) (int, error) {
	return 1, errors.New("__sandbox helper is only supported on linux")
}
""",
    "internal/sandbox/sandbox_other.go": """//go:build !darwin && !linux

package sandbox

import (
	"errors"
	"runtime"

	"github.com/OplaTech-Studio/kode/internal/procgroup"
)

// Detect reports that no OS sandbox backend is implemented for this GOOS.
func Detect(_ string) Status {
	return Status{
		Available: false,
		Backend:   "none",
		Detail:    "OS sandbox unsupported on " + runtime.GOOS,
	}
}

// Wrap returns an error on unsupported operating systems so callers fall back to explicit approval.
func Wrap(_ string, _ procgroup.Spec, _ Policy) (procgroup.Spec, error) {
	return procgroup.Spec{}, errors.New("OS sandbox unsupported on " + runtime.GOOS)
}
""",
    "internal/sandbox/sandbox.go": """package sandbox

import "github.com/OplaTech-Studio/kode/internal/procgroup"

// Status reports whether an OS sandbox backend is usable.
type Status struct {
	Available bool
	Backend   string
	Detail    string
}

// Policy is the filesystem and network policy of one sandboxed command.
type Policy struct {
	Worktree string
}

// WrapForSeatbelt returns spec rewritten to run under sandbox-exec with policy's profile.
func WrapForSeatbelt(sandboxExecPath string, spec procgroup.Spec, policy Policy) (procgroup.Spec, error) {
	return procgroup.Spec{Path: sandboxExecPath, Args: append([]string{"-p", policy.Worktree}, spec.Args...)}, nil
}
""",
    "internal/procgroup/procgroup.go": """package procgroup

import "context"

// Spec describes a subprocess invocation.
type Spec struct {
	Path string
	Args []string
	Dir  string
}

// Result holds captured output and exit status from a finished one-shot subprocess.
type Result struct {
	Stdout   []byte
	ExitCode int
}

func Run(ctx context.Context, spec Spec) (Result, error) {
	return Result{}, ctx.Err()
}
""",
    "internal/pathguard/pathguard.go": """package pathguard

import (
	"errors"
	"fmt"
	"os"
	"path/filepath"
)

// Errors returned by CheckWrite and CheckRead.
var (
	ErrOutsideWorktree = errors.New("path is outside the workspace")
)

// Guard holds the identities of the directories that paths are checked against.
type Guard struct {
	worktree     string
	worktreeInfo os.FileInfo
}

// New builds a Guard for worktreeRoot (which must exist).
func New(worktreeRoot, kodeHome string) (*Guard, error) {
	root, err := filepath.Abs(worktreeRoot)
	if err != nil {
		return nil, fmt.Errorf("abs worktree: %w", err)
	}
	info, err := os.Stat(root)
	if err != nil {
		return nil, fmt.Errorf("stat worktree: %w", err)
	}
	return &Guard{worktree: root, worktreeInfo: info}, nil
}
""",
    "internal/httpclient/client.go": """package httpclient

import "net/http"

// Client is a pooled outbound HTTP client.
type Client struct {
	httpClient *http.Client
}

// New constructs a pooled outbound Client.
func New() *Client {
	return &Client{httpClient: &http.Client{}}
}
""",
    "internal/tools/types.go": """package tools

import (
	"context"
	"encoding/json"

	"github.com/OplaTech-Studio/kode/internal/procgroup"
	"github.com/OplaTech-Studio/kode/internal/sandbox"
	"github.com/OplaTech-Studio/kode/internal/ui"
)

// RiskLevel classifies how dangerous a tool call is.
type RiskLevel int

// CallOutput is what a tool returns to the model.
type CallOutput struct {
	Content string
	IsError bool
}

// Tool is one capability the agent can call.
type Tool interface {
	Spec() string
	Risk(raw json.RawMessage) (RiskLevel, string)
	Execute(ctx context.Context, raw json.RawMessage) (CallOutput, error)
}

// Approver asks the user to approve risky operations.
type Approver interface {
	CanAnswer() bool
	ApproveEdit(ctx context.Context, req ui.EditPrompt) (ui.ApprovalResult, error)
	ApproveShell(ctx context.Context, req ui.ShellPrompt) (ui.ApprovalResult, error)
	ApproveExternalRead(ctx context.Context, req ui.ExternalReadPrompt) (ui.ReadScope, error)
	ApproveProjectHooks(ctx context.Context, req ui.ProjectHooksPrompt) (bool, error)
}

// CommandRunner runs a command, sandboxed when policy is set.
type CommandRunner func(ctx context.Context, spec procgroup.Spec, policy *sandbox.Policy) (procgroup.Result, error)

func defaultCommandRunner(selfExe string, status sandbox.Status) CommandRunner {
	return func(ctx context.Context, spec procgroup.Spec, policy *sandbox.Policy) (procgroup.Result, error) {
		runSpec := spec
		if policy != nil && status.Available {
			wrapped, err := sandbox.Wrap(selfExe, spec, *policy)
			if err != nil {
				return procgroup.Result{}, err
			}
			runSpec = wrapped
		}
		return procgroup.Run(ctx, runSpec)
	}
}
""",
    "internal/tools/shell.go": """package tools

import (
	"context"
	"encoding/json"
	"strings"
)

type shellArgs struct {
	Command string `json:"command"`
}

type shellTool struct {
	runner CommandRunner
}

func newShellTool(runner CommandRunner) Tool {
	return &shellTool{runner: runner}
}

func (t *shellTool) Spec() string {
	return "bash"
}

func (t *shellTool) Risk(raw json.RawMessage) (RiskLevel, string) {
	var a shellArgs
	_ = json.Unmarshal(raw, &a)
	return RiskLevel(len(strings.TrimSpace(a.Command))), a.Command
}

func (t *shellTool) Execute(ctx context.Context, raw json.RawMessage) (CallOutput, error) {
	level, cmd := t.Risk(raw)
	_ = level
	return CallOutput{Content: cmd}, nil
}
""",
    "internal/dap/manager.go": """package dap

import (
	"context"

	"github.com/OplaTech-Studio/kode/internal/ui"
)

// Approver gates project debug trust, debug target execution, and debug_eval expressions.
type Approver interface {
	CanAnswer() bool
	ApproveDebug(ctx context.Context, req ui.DebugTrustPrompt) (bool, error)
	ApproveDebugStart(ctx context.Context, req ui.DebugStartPrompt) (ui.ApprovalResult, error)
	ApproveDebugEval(ctx context.Context, req ui.DebugEvalPrompt) (ui.ApprovalResult, error)
}

// NewManager builds the debugger manager.
func NewManager(approver Approver) *Manager {
	return &Manager{approver: approver}
}

// Manager runs debug sessions.
type Manager struct {
	approver Approver
}
""",
    "internal/ui/prompt.go": """package ui

import (
	"context"
	"io"
	"strings"
	"sync"
)

type Prompter struct {
	out            io.Writer
	nonInteractive bool
	queueMu        sync.Mutex
}

func (p *Prompter) CanAnswer() bool {
	return p != nil && !p.nonInteractive
}

func (p *Prompter) ApproveEdit(ctx context.Context, req EditPrompt) (ApprovalResult, error) {
	return p.decide(ctx, strings.TrimSpace(req.Path))
}

func (p *Prompter) ApproveShell(ctx context.Context, req ShellPrompt) (ApprovalResult, error) {
	return p.decide(ctx, req.Command)
}

func (p *Prompter) ApproveExternalRead(ctx context.Context, req ExternalReadPrompt) (ReadScope, error) {
	return ReadDenied, nil
}

func (p *Prompter) ApproveProjectHooks(ctx context.Context, req ProjectHooksPrompt) (bool, error) {
	return false, nil
}

func (p *Prompter) ApproveDebug(ctx context.Context, req DebugTrustPrompt) (bool, error) {
	return false, nil
}

func (p *Prompter) ApproveDebugStart(ctx context.Context, req DebugStartPrompt) (ApprovalResult, error) {
	return p.decide(ctx, req.Target)
}

func (p *Prompter) ApproveDebugEval(ctx context.Context, req DebugEvalPrompt) (ApprovalResult, error) {
	return p.decide(ctx, req.Expression)
}

func (p *Prompter) decide(ctx context.Context, title string) (ApprovalResult, error) {
	p.queueMu.Lock()
	defer p.queueMu.Unlock()
	return ApprovalResult{}, ctx.Err()
}
""",
    "cmd/kode/app.go": """package main

import (
	"context"
	"fmt"
	"io"
	"strings"
	"sync"

	"github.com/OplaTech-Studio/kode/internal/config"
	"github.com/OplaTech-Studio/kode/internal/dap"
	"github.com/OplaTech-Studio/kode/internal/memory/remotesync"
	"github.com/OplaTech-Studio/kode/internal/pathguard"
	"github.com/OplaTech-Studio/kode/internal/ui"
)

func newApp(ws config.WorkspacePaths) *app {
	// One cached resolver for the process: the outbox stamps rows with the key and the syncer
	// pushes by it, so both must see the same value, resolved once.
	repoKeys := remotesync.NewWorkspaceKeyResolver(ws)
	return &app{RepoKey: func(ctx context.Context, ask bool) (string, error) {
		return repoKeys.KeyOrEmpty(), nil
	}}
}

// workspaceLinkResolver turns a file reference from the model into an absolute path.
func workspaceLinkResolver(ws config.WorkspacePaths) func(string) (string, bool) {
	guard, err := pathguard.New(ws.WorktreeRoot, ws.HomeDir)
	if err != nil {
		return nil
	}
	return func(ref string) (string, bool) {
		return ref, guard != nil
	}
}

// headlessApprover answers approval prompts in -p mode, where no person can.
type headlessApprover struct {
	mu sync.Mutex
	w  io.Writer
}

func (h *headlessApprover) CanAnswer() bool { return true }

func (h *headlessApprover) ApproveEdit(_ context.Context, req ui.EditPrompt) (ui.ApprovalResult, error) {
	h.notice("denied %s (no one can approve in -p mode)", oneLine(req.Path))
	return ui.ApprovalResult{Approved: false}, nil
}

func (h *headlessApprover) ApproveShell(_ context.Context, req ui.ShellPrompt) (ui.ApprovalResult, error) {
	h.notice("denied bash: %s (no one can approve in -p mode)", oneLine(req.Command))
	return ui.ApprovalResult{Approved: false}, nil
}

func (h *headlessApprover) ApproveExternalRead(_ context.Context, req ui.ExternalReadPrompt) (ui.ReadScope, error) {
	h.notice("denied reading %s outside the workspace", oneLine(req.TargetPath))
	return ui.ReadDenied, nil
}

func (h *headlessApprover) ApproveProjectHooks(_ context.Context, req ui.ProjectHooksPrompt) (bool, error) {
	return false, nil
}

var (
	_ dap.Approver = (*ui.Prompter)(nil)
	_ dap.Approver = (*headlessApprover)(nil)
)

func (h *headlessApprover) ApproveDebug(_ context.Context, req ui.DebugTrustPrompt) (bool, error) {
	return false, nil
}

func (h *headlessApprover) ApproveDebugStart(_ context.Context, req ui.DebugStartPrompt) (ui.ApprovalResult, error) {
	return ui.ApprovalResult{Approved: false}, nil
}

func (h *headlessApprover) ApproveDebugEval(_ context.Context, req ui.DebugEvalPrompt) (ui.ApprovalResult, error) {
	return ui.ApprovalResult{Approved: false}, nil
}

func (h *headlessApprover) notice(format string, args ...any) {
	h.mu.Lock()
	defer h.mu.Unlock()
	fmt.Fprintf(h.w, format+"\\n", args...)
}

func oneLine(s string) string {
	return strings.ReplaceAll(s, "\\n", " ")
}
""",
}

# kode's uploader (internal/codeindex/remote.go, secretColonRe) redacts these in chunk text.
_KODE_SECRET_COLON = re.compile(
    r"(?i)\b([a-z0-9_.-]*(?:key|token|secret|passw(?:or)?d|pwd|credentials?|auth)[a-z0-9_.-]*)"
    r"(\"?\s*:\s*)(\"[^\"\n]*\"|'[^'\n]*'|[^\s\"'&;,]+)"
)


def kode_upsert(rel: str, src: str) -> dict:
    """The /code/sync upsert kode sends for a Go file (internal/codeindex/ast.go
    buildChunksFromSymbols): unlabelled chunks between declarations, each top-level
    declaration one chunk labelled with its name, methods ``<receiver text>.name``, then the
    redaction above. Fixture declarations stay under kode's 70-line window."""
    lines = src[:-1].split("\n") if src.endswith("\n") else src.split("\n")
    chunks: list[dict] = []

    def add(start: int, end: int, name: str, kind: str) -> None:
        while start <= end and not lines[start - 1].strip():
            start += 1
        while end >= start and not lines[end - 1].strip():
            end -= 1
        body = "\n".join(lines[start - 1:end])
        if start <= end and re.search(r"\w", body):
            assert end - start < 70, (rel, name)
            chunks.append({"chunk_index": len(chunks), "symbol_name": name, "symbol_kind": kind,
                           "start_line": start, "end_line": end,
                           "content": _KODE_SECRET_COLON.sub(r"\1\2[redacted]", body)})

    cursor = 1
    for sym in code_ast.parse_file_ast(rel, src).symbols:
        if not sym.top_level or sym.start_line < cursor:
            continue
        if cursor < sym.start_line:
            add(cursor, sym.start_line - 1, "", "")
        label = sym.name
        if sym.kind == "method":
            recv = re.match(r"func \(([^)]*)\)", lines[sym.start_line - 1]).group(1).split()[-1]
            label = f"{recv}.{sym.name}"
        add(sym.start_line, sym.end_line, label, sym.kind)
        cursor = sym.end_line + 1
    if cursor <= len(lines):
        add(cursor, len(lines), "", "")
    return {"rel_path": rel, "sha256": hashlib.sha256(src.encode()).hexdigest(),
            "language": "go", "chunks": chunks}


async def sync_kode_fixture(g, repo_key: str, tree_id: str, batch: int = 3) -> None:
    """Upload the fixture the way kode does: a few files per /code/sync call."""
    upserts = [kode_upsert(rel, src) for rel, src in KODE_FILES.items()]
    root = code_index.compute_root_hash({u["rel_path"]: u["sha256"] for u in upserts})
    for i in range(0, len(upserts), batch):
        await code_index.sync_files(g, repo_key, tree_id, root, upserts[i:i + batch], [])


async def check_kode_graph(g, repo_key: str, tree_id: str) -> None:
    """The graph invariants of the fixture; shared with the Neo4j integration test."""
    insp = await code_graph.inspect_symbol(g, repo_key, tree_id, "Wrap", "internal/sandbox",
                                           include_memory=False)
    assert {d["rel_path"] for d in insp["definitions"]} == {
        "internal/sandbox/seatbelt_darwin.go", "internal/sandbox/sandbox_other.go"}, insp
    callers = {(c["rel_path"], c["symbol_name"], c["called_symbol"]) for c in insp["callers"]}
    assert callers == {("internal/tools/types.go", "defaultCommandRunner", "sandbox.Wrap")}, callers
    callees = {(c["rel_path"], c["symbol_name"]) for c in insp["callees"]}
    assert callees == {
        ("internal/sandbox/seatbelt_darwin.go", "Detect"),
        ("internal/sandbox/sandbox_other.go", "Detect"),
        ("internal/sandbox/sandbox.go", "WrapForSeatbelt"),
    }, f"errors.New must not reach the repository's New constructors: {callees}"

    for name, path, want in (
        ("New", "internal/pathguard", {("cmd/kode/app.go", "workspaceLinkResolver")}),
        ("New", "internal/httpclient", set()),
        ("NewManager", "internal/dap", set()),
    ):
        insp = await code_graph.inspect_symbol(g, repo_key, tree_id, name, path, include_memory=False)
        got = {(c["rel_path"], c["symbol_name"]) for c in insp["callers"]}
        assert got == want, (name, path, got)

    insp = await code_graph.inspect_symbol(g, repo_key, tree_id, "defaultCommandRunner",
                                           include_memory=False)
    got = {(c["rel_path"], c["called_symbol"]) for c in insp["callees"]}
    assert got == {("internal/sandbox/seatbelt_darwin.go", "sandbox.Wrap"),
                   ("internal/sandbox/sandbox_other.go", "sandbox.Wrap"),
                   ("internal/procgroup/procgroup.go", "procgroup.Run")}, got

    # Methods called on values reach methods of the caller's own package only.
    insp = await code_graph.inspect_symbol(g, repo_key, tree_id, "*shellTool.Execute",
                                           include_memory=False)
    assert {(c["rel_path"], c["symbol_name"]) for c in insp["callees"]} == {
        ("internal/tools/shell.go", "*shellTool.Risk")}, insp["callees"]
    insp = await code_graph.inspect_symbol(g, repo_key, tree_id, "*headlessApprover.ApproveEdit",
                                           include_memory=False)
    assert {c["symbol_name"] for c in insp["callees"]} == {"*headlessApprover.notice", "oneLine"}, \
        insp["callees"]

    impl = {}
    for iface, path in (("Approver", "internal/dap"), ("Approver", "internal/tools"),
                        ("Tool", "internal/tools")):
        insp = await code_graph.inspect_symbol(g, repo_key, tree_id, iface, path, include_memory=False)
        impl[(path, iface)] = {(x["rel_path"], x["symbol_name"]) for x in insp["implemented_by"]}
    both = {("internal/ui/prompt.go", "Prompter"), ("cmd/kode/app.go", "headlessApprover")}
    assert impl[("internal/dap", "Approver")] == both, impl
    assert impl[("internal/tools", "Approver")] == both, impl
    assert impl[("internal/tools", "Tool")] == {("internal/tools/shell.go", "shellTool")}, impl


def _edges(driver, tree_id: str) -> set[tuple]:
    by_id = {n["chunk_id"]: n for n in driver.nodes}
    return {(k, by_id[a]["rel_path"], by_id[a]["start_line"], s, by_id[b]["rel_path"],
             by_id[b]["start_line"]) for a, k, b, s in driver.edges if by_id[a]["tree_id"] == tree_id}


def _graph_version(tree_id: str) -> int:
    with SessionLocal() as s:
        return s.get(DBCodeTree, (REPO, tree_id)).graph_version


def check_kode_checkout_graph() -> None:
    driver = GraphAwareFakeNeo4j()
    g = SimpleNamespace(driver=driver, embedder=None)
    up = kode_upsert("cmd/kode/app.go", KODE_FILES["cmd/kode/app.go"])
    assert any("repoKeys :[redacted]" in c["content"] for c in up["chunks"]), \
        "the fixture must carry kode's redaction that breaks the Go parse"
    asyncio.run(sync_kode_fixture(g, REPO, TREE))
    asyncio.run(check_kode_graph(g, REPO, TREE))
    assert _graph_version(TREE) == code_index.GRAPH_VERSION
    print("OK  kode checkout: sandbox.Wrap callers/callees import-aware, no errors.New -> New, "
          "Prompter/headlessApprover implement dap.Approver")


def check_python_and_ts_imports() -> None:
    driver = GraphAwareFakeNeo4j()
    g = SimpleNamespace(driver=driver, embedder=None)
    files = {
        "app/util.py": "def helper():\n    return 1\n\n\ndef run():\n    return 2\n",
        "app/other.py": "def helper():\n    return 3\n\n\nclass Store:\n    def run(self):\n        return 4\n",
        "app/main.py": (
            "import app.other as other\nfrom app.util import helper\nfrom app import util\n\n\n"
            "def main():\n    helper()\n    util.run()\n    other.Store().run()\n    json.dumps(1)\n"
        ),
        "web/a.ts": "export function send(): void {}\n",
        "web/b.ts": "export function send(): void {}\nexport function ping(): void {}\n",
        "web/main.ts": (
            "import { send } from './a';\nimport * as b from './b';\n\n"
            "export function go(): void {\n  send();\n  b.ping();\n  fetch('x');\n}\n"
        ),
    }
    asyncio.run(code_index.index_raw_files(g, REPO, "2" * 32,
                                           [{"rel_path": r, "content": c} for r, c in files.items()]))
    got = {(e[1], e[3], e[4]) for e in _edges(driver, "2" * 32) if e[0] == "CALLS"}
    assert got == {
        ("app/main.py", "helper", "app/util.py"),
        ("app/main.py", "util.run", "app/util.py"),
        ("app/main.py", "other.Store", "app/other.py"),
        ("web/main.ts", "send", "web/a.ts"),
        ("web/main.ts", "b.ping", "web/b.ts"),
    }, got
    print("OK  Python and TypeScript calls resolve through their imports, never by bare name")


def check_fact_links_whole_identifiers() -> None:
    driver = GraphAwareFakeNeo4j()
    g = SimpleNamespace(driver=driver, embedder=None)
    asyncio.run(sync_kode_fixture(g, REPO, "3" * 32))
    register_group(REPO, REPO)

    def fact(uuid: str, text: str, src: str = "kode", dst: str = "agent") -> dict:
        return {"uuid": uuid, "group_id": REPO, "name": uuid, "fact": text, "source_name": src,
                "target_name": dst, "valid_at": None, "invalid_at": None, "expired_at": None,
                "created_at": f"2026-12-0{len(driver.memory_facts) + 1}T00:00:00Z"}

    driver.memory_facts.extend([
        fact("wrappers", "Shell commands go through privilege wrappers before they run"),
        fact("runs", "The agent runs gofmt after every edit"),
        fact("bare", "Wrap returns an error when no backend exists"),
        fact("qualified", "sandbox.Wrap rewrites the spec for sandbox-exec on macOS"),
        fact("file", "seatbelt_darwin.go holds the macOS Seatbelt backend"),
    ])
    insp = asyncio.run(code_graph.inspect_symbol(g, REPO, "3" * 32, "Wrap", "internal/sandbox"))
    ids = [f["uuid"] for f in insp["related_facts"]]
    assert ids[:2] in (["qualified", "file"], ["file", "qualified"]) and ids[2:] == ["bare"], ids
    insp = asyncio.run(code_graph.inspect_symbol(g, REPO, "3" * 32, "Run", "internal/procgroup"))
    assert "runs" not in [f["uuid"] for f in insp["related_facts"]], insp["related_facts"]
    print("OK  memory facts link by whole identifier; qualified names and files rank first")


def check_legacy_checkout_converges() -> None:
    """A graph built by the previous server converges to a fresh sync's graph without upload."""
    driver = GraphAwareFakeNeo4j()
    g = SimpleNamespace(driver=driver, embedder=None)
    fresh_tree, legacy_tree = "4" * 32, "5" * 32
    asyncio.run(sync_kode_fixture(g, REPO, fresh_tree))
    want = _edges(driver, fresh_tree)

    def make_legacy() -> None:
        """What the previous server stored: bare call names, receivers lost on kode labels, no
        import bindings, bare-name :CALLS (errors.New -> pathguard.New), no :IMPLEMENTS."""
        asyncio.run(sync_kode_fixture(g, REPO, legacy_tree))
        nodes = [n for n in driver.nodes if n["tree_id"] == legacy_tree]
        for n in nodes:
            n["calls"] = [c.rsplit(".", 1)[-1] for c in n.get("calls") or []]
            n.pop("import_bindings", None)
            if n.get("symbol_kind") == "method":
                n["receiver"] = ""
        ids = {n["chunk_id"] for n in nodes}
        driver.edges = {e for e in driver.edges if e[0] not in ids}
        by_name = {n["symbol_name"]: n["chunk_id"] for n in nodes}
        driver.edges.add((by_name["Wrap"], "CALLS", by_name["New"], "New"))
        code_index._set_graph_version(REPO, legacy_tree, 0)
        assert _edges(driver, legacy_tree) != want

    app = FastAPI()
    app.include_router(code_routes.router)
    app.dependency_overrides[verify_caller] = lambda: DBUser(id=1, username="tester")
    app.dependency_overrides[get_graphiti] = lambda: g
    client = TestClient(app)

    # 1. Next sync that changes any one file rebuilds the whole graph.
    make_legacy()
    up = kode_upsert("internal/httpclient/client.go",
                     KODE_FILES["internal/httpclient/client.go"] + "\n// edited\n")
    shas = {r: hashlib.sha256(s.encode()).hexdigest() for r, s in KODE_FILES.items()}
    shas[up["rel_path"]] = up["sha256"]
    asyncio.run(code_index.sync_files(g, REPO, legacy_tree, code_index.compute_root_hash(shas),
                                      [up], []))
    assert _edges(driver, legacy_tree) == want, _edges(driver, legacy_tree) ^ want
    assert _graph_version(legacy_tree) == code_index.GRAPH_VERSION

    # 2. Or at once, through the relink endpoint.
    asyncio.run(code_index.delete_tree(driver, REPO, legacy_tree))
    make_legacy()
    r = client.post(f"/code/{REPO}/{legacy_tree}/relink")
    assert r.status_code == 200 and r.json()["relinked"], r.text
    assert _edges(driver, legacy_tree) == want
    assert client.post(f"/code/{REPO}/{'z' * 32}/relink").status_code == 422

    # 3. A relink that fails leaves the graph stale; the next changing sync rebuilds it.
    asyncio.run(code_index.delete_tree(driver, REPO, legacy_tree))
    real = driver.execute_query
    failing = {"on": True}

    async def flaky(query, **p):
        if failing["on"] and "size(coalesce(c.calls, [])) > 0" in query:
            raise RuntimeError("transient neo4j error")
        return await real(query, **p)

    driver.execute_query = flaky
    logging.disable(logging.WARNING)  # the relink failures are the point here
    try:
        asyncio.run(sync_kode_fixture(g, REPO, legacy_tree))
    finally:
        logging.disable(logging.NOTSET)
    assert _graph_version(legacy_tree) == 0
    failing["on"] = False
    asyncio.run(code_index.sync_files(g, REPO, legacy_tree, code_index.compute_root_hash(shas),
                                      [up], []))
    driver.execute_query = real
    assert _edges(driver, legacy_tree) == want
    assert _graph_version(legacy_tree) == code_index.GRAPH_VERSION
    print("OK  legacy or failed graph converges to a fresh sync's edges on the next changing sync "
          "or POST /code/{repo}/{tree}/relink, no re-upload")


def main() -> None:
    init_db()
    settings.embedder_model = ""  # zero embedder / zero LLM calls
    check_kode_checkout_graph()
    check_python_and_ts_imports()
    check_fact_links_whole_identifiers()
    check_legacy_checkout_converges()
    print("test_code_kode: OK")


if __name__ == "__main__":
    main()
