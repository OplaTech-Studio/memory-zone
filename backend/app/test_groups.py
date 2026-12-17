"""Minimal self-check for group-id partitioning helpers. Run: python -m app.test_groups

Includes enforce_scope, the post-condition that every read path applies before returning rows.
It is the last thing standing between a scoping bug anywhere below (Graphiti's search recipes,
its Cypher, a hand-written query) and one project's memory appearing inside another's.
"""

import logging

from app.groups import enforce_scope, memory_group_id, project_of, scope_error


def demo() -> None:
    # compound scoping (Graphiti forbids ":" in group ids, so we use "__")
    assert memory_group_id("proj", "agent-007") == "proj__agent-007"
    # no agent -> bare project (aggregate / legacy)
    assert memory_group_id("proj", None) == "proj"
    assert memory_group_id("proj", "") == "proj"

    # tenant extraction is the inverse for RBAC checks
    assert project_of("proj__agent-007") == "proj"
    assert project_of("proj") == "proj"
    # only the first "__" splits (agent ids may contain "__")
    assert project_of("proj__a__b") == "proj"

    # Ids that Graphiti would reject as a group_id are refused up front. A space is the case
    # seen in production: a project created as "qc agent" made every memory call 500.
    assert scope_error("qc agent", "project_id"), "a space must be rejected"
    assert scope_error("qc.agent", "project_id"), "punctuation must be rejected"
    assert scope_error("", "project_id"), "empty must be rejected"
    assert scope_error("proj__x", "project_id"), "the agent separator must be rejected"
    assert scope_error("qc agent", "agent_id"), "agent ids share the character rule"
    # The separator is only reserved for project ids — project_of splits on the first one,
    # so an agent id may contain it.
    assert scope_error("a__b", "agent_id") is None

    for good in ("qc-agent", "qc_agent", "cam-meta", "Proj123"):
        assert scope_error(good, "project_id") is None, good

    # The message must name the field and show the offending value, since it is what the
    # caller sees in the 400.
    msg = scope_error("qc agent", "project_id")
    assert "project_id" in msg and "qc agent" in msg

    _scope_enforcement()
    print("test_groups OK")


class _Row:
    def __init__(self, group_id):
        self.group_id = group_id


def _scope_enforcement() -> None:
    rows = [
        _Row("proj"),            # legacy: written before agent scoping existed
        _Row("proj__agent-1"),   # a subgroup of the same project
        _Row("proj__agent-2"),
    ]
    assert enforce_scope(rows, "proj", "t") == rows, "same-project rows must all survive"

    # A sibling project must not pass, and neither must one whose id merely starts the same
    # way — "proj" and "project-x" share a prefix but are different tenants.
    intruders = [_Row("other"), _Row("other__agent"), _Row("project-x"), _Row("project-x__a")]
    assert enforce_scope(rows + intruders, "proj", "t") == rows

    # A row with no group_id cannot be shown to belong here, so it is dropped rather than
    # assumed safe — guessing permissively is the exact failure this guards against.
    assert enforce_scope([_Row(None), _Row("")], "proj", "t") == []
    assert enforce_scope([object()], "proj", "t") == []

    # A breach must be loud. Silently filtering would hide the bug that caused it.
    logged = []

    class _Capture(logging.Handler):
        def emit(self, record):
            logged.append(record.getMessage())

    log = logging.getLogger("app.groups")
    handler = _Capture()
    log.addHandler(handler)
    try:
        enforce_scope(rows, "proj", "clean")          # nothing foreign
        assert not logged, "a clean result must not log"
        enforce_scope(intruders, "proj", "/leaky")
    finally:
        log.removeHandler(handler)
    assert len(logged) == 1 and "/leaky" in logged[0] and "other" in logged[0], logged
    assert logging.getLogger("app.groups").getEffectiveLevel() <= logging.ERROR


if __name__ == "__main__":
    demo()
