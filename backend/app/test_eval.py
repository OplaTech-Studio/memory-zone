"""Self-check for the retrieval, vector-isolation & temporal memory evaluation harness.
Run with: python -m app.test_eval
"""

import asyncio
import os
import tempfile

os.environ.setdefault("NEO4J_PASSWORD", "x")
os.environ.setdefault("ADMIN_PASSWORD", "x")
os.environ.setdefault("JWT_SECRET_KEY", "e" * 32)
os.environ["DATABASE_URL"] = f"sqlite:///{os.path.join(tempfile.mkdtemp(), 'eval.db')}"

from app.config import settings  # noqa: E402
from app.eval_benchmark import compare_reports, format_markdown_report, run_benchmark  # noqa: E402
from app.models.database import Base, engine  # noqa: E402


def main() -> None:
    Base.metadata.create_all(bind=engine)
    orig_rerank = settings.reranker_model
    settings.reranker_model = ""
    try:
        report = asyncio.run(run_benchmark(mode="offline"))
    finally:
        settings.reranker_model = orig_rerank

    code_track = report["tracks"]["code_retrieval"]
    flat = code_track["rrf_flat"]
    ast = code_track["rrf_plus_ast"]
    # AST structural reranking must never regress flat RRF and must beat the docs decoy!
    assert ast["mrr_at_5"] >= flat["mrr_at_5"], (flat, ast)
    assert ast["mrr_at_5"] > flat["mrr_at_5"], f"expected AST boost to beat docs decoy: {flat} vs {ast}"
    assert ast["recall_at_3"] >= 0.875, ast

    iso = report["tracks"]["scoped_vector_isolation"]
    assert iso["global_hnsw_postfilter_hits"] == 0, iso
    assert iso["scoped_cosine_rescued_vector_channel"] is True, iso
    assert iso["recall_at_1"] == 1.0, iso

    tm = report["tracks"]["temporal_memory"]
    assert tm["active_fact_precision_at_1"] == 1.0, tm
    assert tm["active_fact_recall"] == 1.0, tm
    assert tm["stale_as_active_leakage_rate"] == 0.0, tm
    assert tm["unified_code_memory_link_rate"] == 1.0, tm

    md = format_markdown_report(report)
    assert "Code Retrieval & Reranking" in md
    diff_md = compare_reports(report, report)
    assert "| Code MRR@5 |" in diff_md
    print("ok: eval_benchmark offline harness pins AST reranking gain, vector rescue, and 0% stale leakage")
    print("test_eval: OK")


if __name__ == "__main__":
    main()
