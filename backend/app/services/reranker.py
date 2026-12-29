"""Two-stage retrieval reranker: deterministic AST structural boost + pluggable /v1/rerank.

Stage A (always on, 0 external tokens):
  Scores code hits by exact symbol-name match, camelCase/snake_case sub-token overlap on symbol
  and signature, path segment match, and primary AST declaration kind so exact definitions rank
  above incidental mentions in comments or string literals.

Stage B (when ``RERANKER_MODEL`` is set, e.g. ``nvidia/Nemotron-3.5-Rerank-8B-BF16`` on NanoGPT,
  Cohere, Jina, vLLM, or local HuggingFace TEI):
  Sends top-K candidates to ``{RERANKER_BASE_URL or OPENAI_BASE_URL}/rerank``. Normalises raw
  cross-encoder logits (including negative logits) monotonically via sigmoid + batch min-max,
  blends with AST structural and RRF signals, and degrades silently to Stage A on timeout/error.
"""

from __future__ import annotations

import logging
import math
import re
from typing import Any
from urllib.parse import urlparse

import httpx

from app.config import settings

logger = logging.getLogger(__name__)

MAX_RERANK_DOC_CHARS = 1800
_PRIMARY_SYMBOL_KINDS: frozenset[str] = frozenset({
    "func", "method", "class", "struct", "interface", "type", "enum",
})
_CAMEL_BOUNDARY_RE = re.compile(r"(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])")
_TOKEN_RE = re.compile(r"[A-Za-z0-9]+")


def _is_loopback(url: str) -> bool:
    try:
        host = (urlparse(url).hostname or "").lower()
    except ValueError:
        return False
    return host in ("127.0.0.1", "localhost", "::1")


def split_code_tokens(text: str) -> tuple[set[str], set[str]]:
    """Return ``(whole_lower_idents, subword_tokens)`` for ``text``."""
    wholes: set[str] = set()
    subs: set[str] = set()
    for raw in re.findall(r"[A-Za-z_][A-Za-z0-9_]*", text or ""):
        low = raw.lower()
        if len(low) >= 2:
            wholes.add(low)
        expanded = _CAMEL_BOUNDARY_RE.sub(" ", raw).replace("_", " ")
        for part in _TOKEN_RE.findall(expanded):
            p_low = part.lower()
            if len(p_low) >= 2:
                subs.add(p_low)
    return wholes, subs


def ast_structural_score(query: str, hit: dict[str, Any]) -> float:
    """Deterministic [0.0, 1.0] AST & path relevance boost (zero external tokens)."""
    q_wholes, q_subs = split_code_tokens(query)
    if not q_wholes and not q_subs:
        return 0.0

    sym = (hit.get("symbol_name") or "").strip()
    kind = (hit.get("symbol_kind") or "").strip().lower()
    sig = (hit.get("signature") or "").strip()
    rel_path = (hit.get("rel_path") or "").strip()

    score = 0.0
    if sym:
        sym_low = sym.lower()
        _, sym_subs = split_code_tokens(sym)
        if sym_low in q_wholes:
            score += 0.50
        elif any(len(w) >= 4 and (w in sym_low or len(sym_low) >= 4 and sym_low in w) for w in q_wholes):
            score += 0.28
        if q_subs and sym_subs:
            overlap = len(q_subs & sym_subs) / len(q_subs)
            score += 0.22 * overlap

    if sig and q_subs:
        _, sig_subs = split_code_tokens(sig)
        if sig_subs:
            score += 0.08 * (len(q_subs & sig_subs) / len(q_subs))

    if rel_path and q_subs:
        _, path_subs = split_code_tokens(rel_path)
        if path_subs:
            score += 0.12 * (len(q_subs & path_subs) / len(q_subs))

    if kind in _PRIMARY_SYMBOL_KINDS:
        score += 0.08

    return min(1.0, score)


def _sigmoid(x: float) -> float:
    clamped = max(-50.0, min(50.0, float(x)))
    return 1.0 / (1.0 + math.exp(-clamped))


def _normalize_ce_scores(raw_by_idx: dict[int, float], count: int) -> dict[int, float]:
    """Map raw cross-encoder scores (negative logits or [0, 1] probabilities) into [0.0, 1.0]."""
    if not raw_by_idx:
        return {}
    sigs = {idx: _sigmoid(val) for idx, val in raw_by_idx.items()}
    lo = min(sigs.values())
    hi = max(sigs.values())
    span = hi - lo
    out: dict[int, float] = {}
    for idx in range(count):
        if idx not in sigs:
            out[idx] = 0.0
        elif span > 1e-9:
            # Blend batch min-max with absolute sigmoid so clear winners stand out even when
            # logits cluster tightly (e.g. -1.6 vs -4.0).
            rel = (sigs[idx] - lo) / span
            out[idx] = 0.65 * rel + 0.35 * sigs[idx]
        else:
            out[idx] = sigs[idx]
    return out


def _parse_rerank_payload(body: Any, doc_count: int) -> dict[int, float]:
    items: list[Any] = []
    if isinstance(body, dict):
        items = body.get("results") or body.get("data") or []
    elif isinstance(body, list):
        items = body

    scores: dict[int, float] = {}
    for item in items:
        if not isinstance(item, dict):
            continue
        idx = item.get("index")
        raw_score = item.get("relevance_score")
        if raw_score is None:
            raw_score = item.get("score")
        if isinstance(idx, int) and 0 <= idx < doc_count and isinstance(raw_score, (int, float)):
            scores[idx] = float(raw_score)
    return scores


async def rerank_documents(
    query: str,
    documents: list[str],
    top_n: int | None = None,
) -> tuple[dict[int, float] | None, dict[str, Any]]:
    """Call the configured /v1/rerank endpoint. Returns ``(index_to_raw_score, metadata)`` or
    ``(None, metadata)`` when disabled or when the endpoint fails/times out."""
    model = (settings.reranker_model or "").strip()
    if not model:
        return None, {"enabled": False, "model": None}
    if len(documents) < 2:
        return {0: 1.0} if documents else {}, {"enabled": True, "model": model, "skipped": True}

    url, api_key = settings.reranker_endpoint
    if not url:
        return None, {"enabled": False, "model": model, "error": "missing reranker base URL"}

    headers = {"Content-Type": "application/json"}
    if api_key and api_key != "EMPTY":
        headers["Authorization"] = f"Bearer {api_key}"

    payload: dict[str, Any] = {
        "model": model,
        "query": query[:1000],
        "documents": [d[:MAX_RERANK_DOC_CHARS] for d in documents],
    }
    if top_n is not None and top_n > 0:
        payload["top_n"] = min(int(top_n), len(documents))

    timeout = httpx.Timeout(max(0.5, float(settings.reranker_timeout_seconds)), connect=4.0)
    try:
        async with httpx.AsyncClient(timeout=timeout, trust_env=not _is_loopback(url)) as client:
            resp = await client.post(url, headers=headers, json=payload)
        if resp.status_code != 200:
            logger.warning(
                "Reranker HTTP %d from %s (model=%s): %s",
                resp.status_code, url, model, resp.text[:240],
            )
            return None, {"enabled": True, "model": model, "error": f"HTTP {resp.status_code}"}
        scores = _parse_rerank_payload(resp.json(), len(documents))
        if not scores:
            logger.warning("Reranker returned no parseable scores from %s (model=%s)", url, model)
            return None, {"enabled": True, "model": model, "error": "empty results"}
        return scores, {"enabled": True, "model": model}
    except Exception as exc:
        logger.warning("Reranker call failed (%s, model=%s): %s", url, model, exc)
        return None, {"enabled": True, "model": model, "error": type(exc).__name__}


def _format_code_candidate(hit: dict[str, Any]) -> str:
    rel = hit.get("rel_path") or ""
    s_line = int(hit.get("start_line") or 1)
    e_line = int(hit.get("end_line") or s_line)
    sym_kind = hit.get("symbol_kind") or ""
    sym_name = hit.get("symbol_name") or ""
    header = f"File: {rel}:{s_line}-{e_line}"
    if sym_name:
        header += f" | Symbol: {sym_kind} {sym_name}".rstrip()
    content = (hit.get("content") or "")[:MAX_RERANK_DOC_CHARS]
    return f"{header}\n{content}"


async def rerank_code_hits(
    query: str,
    ranked_hits: list[dict[str, Any]],
    limit: int,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Apply AST structural boost + optional cross-encoder /v1/rerank over RRF code candidates."""
    if not ranked_hits:
        return [], {"reranked": False, "reranker": None}

    cap = max(limit, min(len(ranked_hits), max(2, int(settings.reranker_top_k or 20))))
    pool = [dict(h) for h in ranked_hits[:cap]]
    max_rrf = max((float(h.get("score") or 0.0) for h in pool), default=1.0) or 1.0
    ast_scores = [ast_structural_score(query, h) for h in pool]

    raw_ce, meta = await rerank_documents(
        query=query,
        documents=[_format_code_candidate(h) for h in pool],
        top_n=cap,
    )

    if raw_ce is not None and len(pool) >= 2:
        ce_norm = _normalize_ce_scores(raw_ce, len(pool))
        for idx, hit in enumerate(pool):
            rrf_norm = float(hit.get("score") or 0.0) / max_rrf
            combined = 0.75 * ce_norm.get(idx, 0.0) + 0.15 * ast_scores[idx] + 0.10 * rrf_norm
            hit["score"] = round(combined, 6)
            if idx in raw_ce:
                hit["rerank_score"] = round(raw_ce[idx], 6)
        pool.sort(key=lambda e: (-e["score"], e["rel_path"], e["start_line"]))
        return pool[:limit], {"reranked": True, "reranker": meta.get("model")}

    # Stage A fallback / zero-token mode: RRF + deterministic AST structural score.
    has_ast_signal = any(s > 0.0 for s in ast_scores)
    if has_ast_signal and len(pool) >= 2:
        for idx, hit in enumerate(pool):
            rrf_norm = float(hit.get("score") or 0.0) / max_rrf
            # Keep scale gentle when no neural reranker ran; exact AST matches rise cleanly.
            hit["score"] = round(float(hit.get("score") or 0.0) * (1.0 + 0.45 * ast_scores[idx]) + 0.002 * rrf_norm, 6)
        pool.sort(key=lambda e: (-e["score"], e["rel_path"], e["start_line"]))
    return pool[:limit], {"reranked": False, "reranker": "ast_structural"}


async def rerank_memory_edges(
    query: str,
    edges: list[Any],
    max_candidates: int = 24,
) -> list[Any]:
    """Optionally rerank Graphiti fact edges with the cross-encoder before max_tokens trimming."""
    if not (settings.reranker_model or "").strip() or len(edges) < 2:
        return edges

    cap = min(len(edges), max(2, max_candidates))
    head = list(edges[:cap])
    tail = list(edges[cap:])
    docs = [str(getattr(e, "fact", "") or "") for e in head]
    raw_ce, _ = await rerank_documents(query=query, documents=docs, top_n=cap)
    if raw_ce is None:
        return edges

    ce_norm = _normalize_ce_scores(raw_ce, len(head))
    scored: list[tuple[float, int, Any]] = []
    for idx, edge in enumerate(head):
        is_active = getattr(edge, "invalid_at", None) is None and getattr(edge, "expired_at", None) is None
        # Active current facts get a slight tie-break bonus so invalidated historical facts do
        # not displace a currently valid fact of comparable semantic relevance.
        active_bonus = 0.04 if is_active else 0.0
        base_rank_bonus = 0.08 * (1.0 - (idx / len(head)))
        scored.append((ce_norm.get(idx, 0.0) + active_bonus + base_rank_bonus, idx, edge))
    scored.sort(key=lambda item: (-item[0], item[1]))
    return [item[2] for item in scored] + tail
