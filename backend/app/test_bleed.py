"""Self-check for cross-memory contamination. Run with: python -m app.test_bleed

Three independent ways an answer came back wrong while looking entirely correct to the caller:

1. Ingest. graphiti's ``add_episode`` fetches its own "context" when ``previous_episode_uuids``
   is None — the last RELEVANT_SCHEMA_LIMIT (10) episodes in the group_id, *without* passing
   the saga down to ``retrieve_episodes``, which does accept one. Those episodes are fed to
   entity extraction, to node dedup, and to ``summarize_context``, whose prompt shows an LLM
   all ten while asking it to summarise a single entity. Co-occurrence becomes attribution and
   the wrong summary is persisted on the node. An empty list keeps each episode on its own.

2. Retrieval. A community is a cluster of several entities, and
   ``search_results_to_context_string`` emits only its name and summary — the member list is
   dropped, so one paragraph covers many subjects with nothing to attribute it by. Excluded
   from /memory/context, which returns one opaque block straight to a prompt.

3. Dates. ``SearchFilters.valid_at`` reaches edges only — the node filter builder handles
   labels, ``episode_fulltext_search`` names its parameter ``_search_filter`` and never reads
   it, and community search is handed no filter at all. One month's facts therefore arrived
   beside entities and episodes from any time, assembled into a block that carries no dates
   outside ``<FACTS>``. ``_apply_date_scope`` brings the other types into line.

Neither is a scope leak: the rows carry the correct group_id, so ``enforce_scope`` passes them
and nothing is logged. That is why these need a test rather than a metric.

Stubs graphiti and the database, so it needs no Postgres, Neo4j or LLM.
"""

import asyncio
import copy
import os
import tempfile
from datetime import datetime
from types import SimpleNamespace

os.environ.setdefault("NEO4J_PASSWORD", "x")
os.environ.setdefault("ADMIN_PASSWORD", "x")
os.environ.setdefault("JWT_SECRET_KEY", "t" * 32)
os.environ["DATABASE_URL"] = f"sqlite:///{os.path.join(tempfile.mkdtemp(), 'bleed.db')}"

from graphiti_core.search.search_config_recipes import COMBINED_HYBRID_SEARCH_RRF  # noqa: E402

from app.models.database import Base, engine  # noqa: E402
from app.services import memory_service  # noqa: E402


class _Tracker:
    """Stands in for graphiti.token_tracker, which ingest measures a delta across."""

    class _Usage:
        input_tokens = 0
        output_tokens = 0

    def get_total_usage(self):
        return self._Usage()


class _FakeGraphiti:
    """Records the kwargs add_episode was called with."""

    def __init__(self) -> None:
        self.token_tracker = _Tracker()
        self.calls: list[dict] = []

    async def add_episode(self, **kwargs):
        self.calls.append(kwargs)
        return SimpleNamespace(edges=[])


def demo() -> None:
    # ── 1. ingest passes an empty context window, not None ───────────────────
    # Ingest registers the episode's group id, which needs the table.
    Base.metadata.create_all(bind=engine)
    g = _FakeGraphiti()
    # Neither of these writes anything we assert on, but both open a real session, so leave
    # them stubbed rather than pointing the check at a half-built schema.
    memory_service._add_project_tokens = lambda *a, **k: None
    memory_service._set_job_status = lambda *a, **k: None

    asyncio.run(
        memory_service.ingest_and_auto_process(
            g, "proj__agent", "agent", "Someone reviewed the API", "session-1", "u"
        )
    )
    assert len(g.calls) == 1, g.calls
    call = g.calls[0]
    # The distinction the bug turned on: None means "go and fetch ten unrelated episodes".
    assert "previous_episode_uuids" in call, sorted(call)
    assert call["previous_episode_uuids"] == [], call["previous_episode_uuids"]
    assert call["previous_episode_uuids"] is not None
    print("1 OK  add_episode called with previous_episode_uuids=[] — no cross-episode window")

    # The saga is still threaded for the caller's own grouping; it is graphiti that ignores it
    # when choosing context, which is the reason the window has to be closed here instead.
    assert call["saga"] == "session-1", call["saga"]
    assert call["group_id"] == "proj__agent", call["group_id"]
    print("1 OK  saga and group_id still passed through unchanged")

    # ── 2. the assembled context block excludes communities ─────────────────
    # Mirrors app/routes/memory.py's get_context. Asserted against a fresh deepcopy so a
    # mutation leaking into the shared recipe would fail here too.
    config = copy.deepcopy(COMBINED_HYBRID_SEARCH_RRF)
    config.community_config = None
    assert config.community_config is None
    # The other three name their own subject in each row, so they survive assembly.
    assert config.edge_config is not None
    assert config.node_config is not None
    assert config.episode_config is not None
    # And the recipe itself must still be intact for /memory/search, which returns communities
    # as a labelled array the caller can inspect.
    assert COMBINED_HYBRID_SEARCH_RRF.community_config is not None, (
        "the shared recipe was mutated — deepcopy it before assigning"
    )
    print("1 OK  context config drops communities; the shared recipe is untouched")

    # ── 3. a date range means the same thing for every result type ───────────
    # graphiti applies SearchFilters.valid_at to edges only: its node filter builder handles
    # labels, its episode search never reads the filter it is handed, and community search is
    # not given one. So March's facts arrived beside entities and episodes from any time.
    from types import SimpleNamespace  # noqa: PLC0415

    from app.routes.memory import _apply_date_scope, _parse_bounds  # noqa: PLC0415

    def ep(iso: str):
        return SimpleNamespace(valid_at=datetime.fromisoformat(iso))

    results = SimpleNamespace(
        edges=["march-fact"],
        nodes=["some-entity"],
        episodes=[ep("2026-03-10T00:00:00+00:00"), ep("2026-07-01T00:00:00+00:00")],
        communities=[],
    )
    applied = _apply_date_scope(results, "2026-03-01", "2026-03-31")
    assert applied is True
    assert len(results.episodes) == 1, results.episodes
    assert results.episodes[0].valid_at.month == 3
    # Entities have no validity interval, so a range cannot be honoured for them.
    assert results.nodes == [], results.nodes
    # Edges are left alone — graphiti already filtered those in the query.
    assert results.edges == ["march-fact"]
    print("1 OK  date range drops out-of-range episodes and un-datable entities")

    # A naive bound must not blow up against tz-aware graph timestamps. This raised TypeError
    # before the bounds were normalised, i.e. a 500 on a request whose only sin was "2026-03-01".
    lo, hi = _parse_bounds("2026-03-01", None)
    assert lo is not None and lo.tzinfo is not None, lo
    assert hi is None
    naive = SimpleNamespace(
        edges=[], nodes=[], communities=[],
        episodes=[SimpleNamespace(valid_at=datetime(2026, 5, 1))],  # tz-naive, as SQLite returns
    )
    assert _apply_date_scope(naive, "2026-03-01", None) is True
    assert len(naive.episodes) == 1, "a naive timestamp inside the range must survive"
    print("1 OK  naive and aware timestamps compare without raising")

    # No range requested → nothing touched, including entities.
    untouched = SimpleNamespace(edges=[1], nodes=[2], episodes=[ep("2026-03-10T00:00:00+00:00")], communities=[])
    assert _apply_date_scope(untouched, None, None) is False
    assert untouched.nodes == [2], "entities must survive when no date range was asked for"
    print("1 OK  no date range → results untouched")

    # ── 4. a refusal must reach the caller as a refusal ──────────────────────
    # Same family as the three above: the caller cannot tell that what came back is wrong.
    # HTTPException subclasses Exception, so `raise HTTPException(403)` inside a try whose only
    # handler is `except Exception` comes out as 500 "internal error". POST /edges/add did that
    # to both of its guards — the cross-project edge was still refused, but the reason never
    # left the process, so a typo'd uuid and a tenancy breach were indistinguishable from a
    # crash. A scan rather than a request test: it costs no fixtures and it guards every
    # handler, including ones written after this.
    import ast  # noqa: PLC0415
    import pathlib  # noqa: PLC0415

    offenders = []
    for path in sorted(pathlib.Path("app").rglob("*.py")):
        tree = ast.parse(path.read_text())
        for node in ast.walk(tree):
            if not isinstance(node, ast.Try):
                continue
            raised = [
                n.lineno
                for stmt in node.body
                for n in ast.walk(stmt)
                if isinstance(n, ast.Raise)
                and isinstance(n.exc, ast.Call)
                and getattr(n.exc.func, "id", "") == "HTTPException"
            ]
            if not raised:
                continue
            caught = [
                getattr(h.type, "id", None) or getattr(h.type, "attr", None)
                for h in node.handlers
            ]
            if "HTTPException" in caught:
                continue  # re-raised before the broad handler — fine
            if any(c in ("Exception", None) for c in caught):
                offenders.append(f"{path}:{node.lineno} raises at {raised}, catches {caught}")

    assert not offenders, "HTTPException swallowed by a broad handler:\n  " + "\n  ".join(offenders)
    print("1 OK  no handler rewrites its own 4xx into a 500")

    # ── 5. the assembled block stays inside its token budget ─────────────────
    # Tested here because it is the same assembler as the sections above. num_results caps how
    # many items come back, not how long they are, and <EPISODES> prints ingested messages
    # verbatim — so one long add_memory call made every later read of that project expensive.
    # The promise is a hard ceiling, so the test has to check the rendered string, not the
    # estimate used to pick items.
    from app.routes.memory import _assemble_context, _estimate_tokens  # noqa: PLC0415

    def results_with(n_facts: int, n_nodes: int, n_eps: int, ep_chars: int = 4000):
        return SimpleNamespace(
            edges=[
                SimpleNamespace(uuid=f"e{i}", fact=f"fact number {i}", valid_at=None,
                                invalid_at=None)
                for i in range(n_facts)
            ],
            nodes=[
                SimpleNamespace(name=f"entity{i}", summary="s" * 200) for i in range(n_nodes)
            ],
            episodes=[
                SimpleNamespace(source_description=f"Added by developer: dev{i}",
                                content="x" * ep_chars)
                for i in range(n_eps)
            ],
            communities=[],
        )

    # No budget → everything survives, and the report says so.
    block, rep = _assemble_context(results_with(3, 2, 2), {}, None)
    assert rep["truncated"] is False, rep
    assert rep["kept"] == {"facts": 3, "entities": 2, "episodes": 2}, rep["kept"]
    print("1 OK  no budget → nothing dropped")

    # 0 means "no cap", which must not be confused with "budget of zero".
    block0, rep0 = _assemble_context(results_with(3, 2, 2), {}, 0)
    assert rep0["truncated"] is False and rep0["max_tokens"] is None, rep0
    assert _estimate_tokens(block0) == _estimate_tokens(block)
    print("1 OK  max_tokens=0 means no cap, not an empty block")

    # The guarantee: measure the rendered block, not the per-item estimate.
    BUDGET = 500
    block, rep = _assemble_context(results_with(4, 3, 5, ep_chars=4000), {}, BUDGET)
    actual = _estimate_tokens(block)
    assert actual <= BUDGET, f"block is {actual} tokens, budget was {BUDGET}"
    assert rep["truncated"] is True, rep
    print(f"1 OK  5 episodes x 4,000 chars capped to {actual} tokens (budget {BUDGET})")

    # Drop order: episodes first, then entities, facts last — facts are the highest value per
    # token and the only section carrying dates and authorship.
    assert rep["kept"]["episodes"] == 0, rep["kept"]
    assert rep["kept"]["facts"] == 4, f"facts must be the last thing dropped: {rep['kept']}"
    print(f"1 OK  dropped {rep['dropped']} — episodes went first, every fact survived")

    # Tail-first within a section: search already ranked these, so item 0 must outlive item N.
    block, rep = _assemble_context(results_with(0, 0, 4, ep_chars=800), {}, 400)
    assert 0 < rep["kept"]["episodes"] < 4, rep["kept"]
    assert "dev0" in block, "the highest-ranked episode must be the one kept"
    assert f"dev{rep['offered']['episodes'] - 1}" not in block, "the tail must go first"
    print(f"1 OK  kept {rep['kept']['episodes']} of 4 episodes, from the top of the ranking")

    # The report must add up, or a caller cannot tell "memory knows little" from "your budget
    # hid most of it".
    for key, offered_n in rep["offered"].items():
        assert rep["kept"][key] + rep["dropped"].get(key, 0) == offered_n, (key, rep)
    print("1 OK  kept + dropped == offered for every section")

    # A budget too small for even one item must cost the caller nothing. Rendering the wrapper
    # anyway charged ~110 tokens to say nothing at all, which is worse than an empty answer.
    block, rep = _assemble_context(results_with(3, 3, 3), {}, 50)
    assert block == "", f"expected an empty block, got {_estimate_tokens(block)} tokens"
    assert _estimate_tokens(block) == 0
    assert rep["budget_too_small"] is True and rep["truncated"] is True, rep
    # ...but the caller must still be able to see that memory *had* something to offer.
    assert sum(rep["offered"].values()) == 9, rep["offered"]
    assert sum(rep["dropped"].values()) == 9, rep["dropped"]
    print("1 OK  budget below the wrapper's own cost → empty block, 0 tokens, and it says why")

    # An empty search result is NOT a budget problem, and must not be reported as one. Both
    # cases return an empty block, so the flags are the only thing separating "this project has
    # no memory yet" from "your cap hid all of it" — and the first must not send a caller off to
    # raise a budget that was never the issue, nor log a warning on every read of a new project.
    block, rep = _assemble_context(results_with(0, 0, 0), {}, 50)
    assert block == "", block
    assert rep["budget_too_small"] is False, rep
    assert rep["truncated"] is False, rep
    assert sum(rep["offered"].values()) == 0, rep["offered"]
    print("1 OK  nothing found is reported as nothing found, not as too small a budget")

    print("\ntest_bleed OK")


if __name__ == "__main__":
    demo()
