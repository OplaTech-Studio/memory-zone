"""Self-check for the two-stage reranker (AST structural boost + /v1/rerank negative logits).
Run with: python -m app.test_reranker
"""

import asyncio
import json
import os
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from types import SimpleNamespace

os.environ.setdefault("NEO4J_PASSWORD", "x")
os.environ.setdefault("ADMIN_PASSWORD", "x")
os.environ.setdefault("JWT_SECRET_KEY", "t" * 32)

from app.config import settings  # noqa: E402
from app.services import reranker  # noqa: E402


def check_ast_structural_reranker() -> None:
    orig_model = settings.reranker_model
    settings.reranker_model = ""
    try:
        # Candidate 0 is a comment mention with a slightly higher raw RRF score; Candidate 1 is
        # the actual `func SaveOnboarding` AST declaration. Stage A must promote Candidate 1.
        candidates = [
            {
                "rel_path": "docs/notes.go",
                "chunk_index": 0,
                "symbol_name": "",
                "symbol_kind": "",
                "signature": "",
                "start_line": 1,
                "end_line": 5,
                "content": "// SaveOnboarding writes config and env permissions",
                "score": 0.0330,
                "channels": ["bm25", "vector"],
            },
            {
                "rel_path": "internal/config/onboard.go",
                "chunk_index": 2,
                "symbol_name": "SaveOnboarding",
                "symbol_kind": "func",
                "signature": "func SaveOnboarding(homeDir string, in OnboardingInput) ([]string, error)",
                "start_line": 76,
                "end_line": 129,
                "content": "func SaveOnboarding(homeDir string, in OnboardingInput) ([]string, error) {}",
                "score": 0.0315,
                "channels": ["bm25", "vector"],
            },
        ]
        hits, meta = asyncio.run(reranker.rerank_code_hits("SaveOnboarding env", candidates, limit=2))
        assert meta["reranked"] is False and meta["reranker"] == "ast_structural", meta
        assert hits[0]["symbol_name"] == "SaveOnboarding", hits
        # Channels array must stay strictly retrieval channels ("bm25", "vector").
        assert set(hits[0]["channels"]) == {"bm25", "vector"}, hits[0]
    finally:
        settings.reranker_model = orig_model
    print("ok: Stage A AST structural reranker promotes exact symbol definitions (0 tokens)")


def check_neural_reranker_negative_logits_and_fallback() -> None:
    """NanoGPT's nvidia/Nemotron-3.5-Rerank-8B-BF16 returns negative logits (e.g. -1.62 vs -4.00).
    Verify ordering, memory edge reranking, and graceful fallback when the endpoint errors."""
    requests_seen: list[dict] = []
    mode = {"fail": False}

    class _Handler(BaseHTTPRequestHandler):
        def log_message(self, *_a):
            pass

        def do_POST(self):
            raw = self.rfile.read(int(self.headers.get("Content-Length", "0")))
            body = json.loads(raw)
            requests_seen.append({
                "path": self.path,
                "auth": self.headers.get("Authorization"),
                "body": body,
            })
            if mode["fail"]:
                self.send_response(503)
                self.end_headers()
                self.wfile.write(b'{"error":"upstream overloaded"}')
                return
            # Score documents containing "0600" or "HttpOnly" with higher (less negative) logit.
            results = []
            for idx, doc in enumerate(body["documents"]):
                logit = -1.42 if ("0600" in doc or "HttpOnly" in doc) else -4.85 - idx * 0.1
                results.append({"index": idx, "relevance_score": logit})
            results.sort(key=lambda r: -r["relevance_score"])
            out = json.dumps({
                "id": "rerank-test",
                "model": body["model"],
                "results": results,
            }).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(out)))
            self.end_headers()
            self.wfile.write(out)

    srv = HTTPServer(("127.0.0.1", 0), _Handler)
    port = srv.server_address[1]
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()

    orig = (
        settings.reranker_base_url,
        settings.reranker_api_key,
        settings.reranker_model,
        settings.reranker_timeout_seconds,
    )
    try:
        settings.reranker_base_url = f"http://127.0.0.1:{port}/api/v1"
        settings.reranker_api_key = "nanogpt-test-key"
        settings.reranker_model = "nvidia/Nemotron-3.5-Rerank-8B-BF16"
        settings.reranker_timeout_seconds = 3.0

        candidates = [
            {
                "rel_path": "internal/config/types.go",
                "chunk_index": 0,
                "symbol_name": "Config",
                "symbol_kind": "struct",
                "start_line": 1,
                "end_line": 20,
                "content": "type Config struct { Port int }",
                "score": 0.036,
                "channels": ["bm25"],
            },
            {
                "rel_path": "internal/config/env.go",
                "chunk_index": 0,
                "symbol_name": "upsertDotEnvKey",
                "symbol_kind": "func",
                "start_line": 320,
                "end_line": 360,
                "content": "func upsertDotEnvKey() { os.OpenFile(p, flags, 0600) }",
                "score": 0.021,
                "channels": ["vector"],
            },
        ]
        hits, meta = asyncio.run(
            reranker.rerank_code_hits("where are env keys written with 0600 mode", candidates, 2)
        )
        assert meta["reranked"] is True and meta["reranker"] == "nvidia/Nemotron-3.5-Rerank-8B-BF16"
        assert requests_seen[-1]["path"] == "/api/v1/rerank"
        assert requests_seen[-1]["auth"] == "Bearer nanogpt-test-key"
        assert hits[0]["symbol_name"] == "upsertDotEnvKey", hits
        assert hits[0]["rerank_score"] == -1.42, hits[0]

        # Memory fact edge reranking promotes the semantically matching active fact.
        edges = [
            SimpleNamespace(uuid="e1", fact="Server listens on port 8080.", invalid_at=None, expired_at=None),
            SimpleNamespace(uuid="e2", fact="Session tokens moved to HttpOnly cookies.", invalid_at=None, expired_at=None),
        ]
        reordered = asyncio.run(reranker.rerank_memory_edges("session cookie storage", edges))
        assert [e.uuid for e in reordered] == ["e2", "e1"], reordered

        # Upstream 503 degrades silently to Stage A without raising.
        mode["fail"] = True
        fallback_hits, fb_meta = asyncio.run(
            reranker.rerank_code_hits("Config", candidates, 2)
        )
        assert fb_meta["reranked"] is False
        assert len(fallback_hits) == 2
    finally:
        (
            settings.reranker_base_url,
            settings.reranker_api_key,
            settings.reranker_model,
            settings.reranker_timeout_seconds,
        ) = orig
        srv.shutdown()
    print("ok: /v1/rerank handles Nemotron negative logits, memory edges, and 503 fallback")


def main() -> None:
    check_ast_structural_reranker()
    check_neural_reranker_negative_logits_and_fallback()
    print("test_reranker: OK")


if __name__ == "__main__":
    main()
