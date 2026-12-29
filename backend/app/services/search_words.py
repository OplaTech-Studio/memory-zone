"""Full-text search over facts, entities, episodes and communities, in place of graphiti's.

graphiti hands a question to Lucene as it is. That finds nothing for one typed without tone
marks, for ``fixQueue`` where the fact says ``fix_queue``, or for one of more than 128 words, and
words such as "how" and "nào" weigh as much as the ones that matter. Its scope for two groups,
``group_id:"a" OR group_id:"b" AND (words)``, means to Lucene that a hit must be in b, so a
project with an agent's group beside its own finds nothing in its own.

``patch_word_search`` puts the functions of this module in its place, for searches as well as for
the look-ups that graphiti makes while it takes in a message.
"""

import asyncio
import logging
import re
import statistics
import unicodedata
from collections.abc import Callable
from typing import Any, NamedTuple

from graphiti_core.driver.driver import GraphProvider
from graphiti_core.edges import get_entity_edge_from_record
from graphiti_core.helpers import validate_group_ids
from graphiti_core.models.edges.edge_db_queries import get_entity_edge_return_query
from graphiti_core.models.nodes.node_db_queries import (
    COMMUNITY_NODE_RETURN,
    EPISODIC_NODE_RETURN,
    get_entity_node_return_query,
)
from graphiti_core.nodes import (
    get_community_node_from_record,
    get_entity_node_from_record,
    get_episodic_node_from_record,
)
from graphiti_core.search.search import edge_search as graphiti_edge_search
from graphiti_core.search.search_config import EdgeReranker, EdgeSearchMethod
from graphiti_core.search.search_filters import (
    SearchFilters,
    edge_search_filter_query_constructor,
    node_search_filter_query_constructor,
)
from graphiti_core.search.search_utils import edge_similarity_search

logger = logging.getLogger(__name__)

NEO4J = GraphProvider.NEO4J

# Lucene refuses a query of more than 1,024 clauses.
MAX_CLAUSES = 1_000
# How many hits are taken from an index for one that is wanted. It cannot leave out facts that
# have ended, and those of a fact that changed often look just like the one that holds now.
POOL = 10
# How much more a fact counts whose whole subject the question names than one that mentions the
# same words somewhere: "python is_pinned_to 3.13" for "python phiên bản mấy". Half the subject
# counts half.
SUBJECT_WEIGHT = 1.0
# What the best fact has to reach to be shown to someone who did not ask for it, see is_sure.
SURE = 0.5

# Words that a question is made of and that say nothing about what it asks for, longer phrases
# first. "mà" is not here, as "mã" looks the same without tone marks.
_FILLER = """
như thế nào|thế nào|ra sao|bao nhiêu|bao lâu|bao giờ|khi nào|lúc nào|chỗ nào|ở đâu|là gì|là ai
|cái gì|kiểu gì|bằng gì|có phải|tại sao|vì sao|làm sao|là|gì|nào|sao|có|không|thì|và|của|cho|các
|những|được|bị|với|ở|này|một|hay|hoặc
|how long|how many|how much|what|which|who|when|where|why|how|do|does|did|should|can|could|would
|we|i|you|my|our|your|have|has|had|be|been|from|about|a|an|the|to|of|in|on|for|is|are|was|were
|and|or|it|its|with|at|by|there|any
"""

_WORD = re.compile(r"\w+(?:\.\w+)*")
_CAMEL = re.compile(r"(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])")


_TONE_MARKS = re.compile("(?<=[\\x00-\u024f])[\u0300-\u036f]+")


def _fold(text: str) -> str:
    """Lower case without tone marks, as the analyzer of the folded indexes makes it. Only Latin
    letters lose theirs: が is another letter than か, and й than и."""
    split = unicodedata.normalize("NFD", text.lower().replace("đ", "d"))
    return unicodedata.normalize("NFC", _TONE_MARKS.sub("", split))


_filler = [tuple(p.split()) for p in _FILLER.replace("\n", "").split("|")]
_FILLER_MARKED = frozenset(_filler)
_FILLER_FOLDED = frozenset(tuple(_fold(w) for w in p) for p in _filler)
_LONGEST_FILLER = max(map(len, _filler))


def _words(text: str) -> list[str]:
    """Without what is longer than any name: a pasted key or picture, which Lucene may refuse."""
    found = _WORD.findall(unicodedata.normalize("NFC", text))
    return [w for w in found if w.strip("_.") and len(w) <= 100]


def has_tone_marks(words: list[str]) -> bool:
    """Whether someone types tone marks, who then types all of them: a "bao" is no "bảo"."""
    return any(_fold(w) != w.lower() for w in words)


def _parts(word: str) -> list[str]:
    """The words of a name from code: fix, queue for fix_queue and fixQueue."""
    return [p for p in re.split(r"[_.]", _CAMEL.sub("_", word).lower()) if p]


def other_spelling(word: str) -> str:
    """hoá for hóa and the other way round; both are in use."""
    split = unicodedata.normalize("NFD", word)
    moved = re.sub(r"(o|u)([\u0300\u0301\u0303\u0309\u0323])(a|e|y)$", r"\1\3\2", split)
    if moved == split:
        moved = re.sub(r"(o|u)(a|e|y)([\u0300\u0301\u0303\u0309\u0323])$", r"\1\3\2", split)
    return unicodedata.normalize("NFC", moved)


def _without_filler(words: list[str]) -> list[list[str]]:
    """The words of a question that say what it is about, in the runs in which they stood."""
    marked = has_tone_marks(words)
    known = _FILLER_MARKED if marked else _FILLER_FOLDED
    forms = [w.lower() if marked else _fold(w) for w in words]
    runs: list[list[str]] = [[]]
    i = 0
    while i < len(words):
        for n in range(min(_LONGEST_FILLER, len(words) - i), 0, -1):
            if tuple(forms[i:i + n]) in known:
                runs.append([])
                i += n
                break
        else:
            runs[-1].append(words[i])
            i += 1
    return [r for r in runs if r] or [words]


def _more_clauses(run: list[str]) -> list[str]:
    """What to look for besides each word: its other spelling, those of a name from code, and
    words that stand together, which say more than each of them alone."""
    out = []
    for word in run:
        low = word.lower()
        out.append(other_spelling(low))
        parts = _parts(word)
        if len(parts) > 1:
            # Also inside a longer name: visible_to finds QuerySet.visible_to.
            out += [f"*{low}*", "_".join(parts), "".join(parts), f'"{" ".join(parts)}"']
    for i, first in enumerate(run[:-1]):
        out.append(f'"{first} {run[i + 1]}"'.lower())
        for name in (run[i:i + 2], run[i:i + 3]):  # a name from code, typed as words
            if "".join(name).isascii():
                out += ["_".join(name).lower(), "".join(name).lower()]
    return out


def word_query(words: list[str], group_ids: list[str] | None, fields: tuple[str, ...]) -> str:
    """The Lucene query for the words of a question in ``group_ids``, or "" if there is none.

    ``fields`` are named because the group id is a field of the index too: a word that is part of
    it, such as the "kode" of kode's project ids, would find everything in the project.
    """
    runs = _without_filler(words)
    # The words first: when a long message is cut, its last sentence may be the question.
    clauses = [w.lower() for run in runs for w in run] + [c for r in runs for c in _more_clauses(r)]
    left = (MAX_CLAUSES - len(group_ids or [])) // len(fields)
    kept = []
    for clause in dict.fromkeys(clauses):
        # Lucene takes a word apart at some of its dots, and Chinese at every character.
        left -= 1 + clause.count(".") + sum(c > "\u2e7f" for c in clause)
        if left < 0:
            break
        kept.append(clause)
    if not kept:
        return ""
    text = " ".join(kept)
    asked = "+(" + " ".join(f"{f}:({text})" for f in fields) + ")"
    if not group_ids:
        return asked
    # The scope counts nothing: a group with few facts would come first for being rare.
    return "+(" + " ".join(f'group_id:"{g}"' for g in group_ids) + f")^0 {asked}"


# What graphiti returns for a fact or an entity holds its embedding, and throws it away once it is
# here. That is most of the time of a search, with 1,000 numbers for each of up to 60 hits, and more
# so of a page of 200 facts with their entities: see patch_word_search.
_FACT_RETURNS = get_entity_edge_return_query(NEO4J).replace(
    "properties(e) AS attributes", "e {.*, fact_embedding: null} AS attributes")
_ENTITY_RETURNS = get_entity_node_return_query(NEO4J).replace(
    "properties(n) AS attributes", "n {.*, name_embedding: null} AS attributes")
COMMUNITY_RETURNS = COMMUNITY_NODE_RETURN.replace("c.name_embedding AS", "null AS")


class _Kind(NamedTuple):
    index: str  # graphiti's own; the folded one beside it has "_folded" after its name
    pattern: str
    var: str  # what the RETURN clause of graphiti calls the hit
    fields: tuple[str, ...]
    returns: str
    parse: Callable[[Any], Any]


_FACTS = _Kind(
    "edge_name_and_fact", "()-[e:RELATES_TO]-()", "e", ("name", "fact"),
    _FACT_RETURNS, lambda r: get_entity_edge_from_record(r, NEO4J),
)
_ENTITIES = _Kind(
    "node_name_and_summary", "(n:Entity)", "n", ("name", "summary"),
    _ENTITY_RETURNS, lambda r: get_entity_node_from_record(r, NEO4J),
)
_EPISODES = _Kind(
    "episode_content", "(e:Episodic)", "e", ("content", "source_description"),
    EPISODIC_NODE_RETURN, get_episodic_node_from_record,
)
_COMMUNITIES = _Kind(
    "community_name", "(c:Community)", "c", ("name",),
    COMMUNITY_RETURNS, get_community_node_from_record,
)


async def _find(
    kind: _Kind, driver, query: str, group_ids: list[str] | None, limit: int,
    where: list[str] = [], params: dict[str, Any] = {},  # noqa: B006 (never changed)
) -> list:
    validate_group_ids(group_ids)
    words = _words(query)
    asked = word_query(words, group_ids, kind.fields) if words else ""
    if not asked:
        return []
    var = kind.var
    where = [*where, *([f"{var}.group_id IN $group_ids"] if group_ids else [])]
    facts = kind is _FACTS
    what = "relationship" if facts else "node"
    cypher = f"""
        CALL db.index.fulltext.query{what.capitalize()}s($index, $query, {{limit: $pool}})
        YIELD {what} AS {var}, score
        {"WITH e, score, startNode(e) AS n, endNode(e) AS m" if facts else ""}
        {"WHERE " + " AND ".join(where) if where else ""}
        RETURN {kind.returns}, score, {"n.name" if facts else "''"} AS subject
        ORDER BY score DESC
        LIMIT $limit
        """
    # A question without tone marks can only be compared without them. One that has them is not
    # to find "bao" for "bảo".
    index = kind.index if has_tone_marks(words) else f"{kind.index}_folded"
    records, _, _ = await driver.execute_query(
        cypher, index=index, query=asked, pool=POOL * limit, limit=3 * limit,
        group_ids=group_ids, routing_="r", **params,
    )
    said = {_fold(p) for w in words for p in _parts(w)}

    def weight(record) -> float:
        subject = {_fold(p) for w in _words(record["subject"] or "") for p in _parts(w)}
        named = len(subject & said) / len(subject) if subject else 0
        return record["score"] * (1 + SUBJECT_WEIGHT * named)

    return [kind.parse(r) for r in sorted(records, key=weight, reverse=True)[:limit]]


async def _facts(driver, query, search_filter: SearchFilters, group_ids=None, limit=10):
    where, params = edge_search_filter_query_constructor(search_filter, NEO4J)
    return await _find(_FACTS, driver, query, group_ids, limit, where, params)


async def _entities(driver, query, search_filter: SearchFilters, group_ids=None, limit=10):
    where, params = node_search_filter_query_constructor(search_filter, NEO4J)
    return await _find(_ENTITIES, driver, query, group_ids, limit, where, params)


async def _episodes(driver, query, _search_filter, group_ids=None, limit=10):
    return await _find(_EPISODES, driver, query, group_ids, limit)


async def _communities(driver, query, group_ids=None, limit=10):
    return await _find(_COMMUNITIES, driver, query, group_ids, limit)


def _share(words: list[str], text: str) -> float:
    """How much of what the question asks for ``text`` has, from 0 to 1."""
    form = str.lower if has_tone_marks(words) else _fold
    has = {form(p) for w in _words(text) for p in (w, *_parts(w))}
    asked = {w for run in _without_filler(words) for w in run}
    found = sum(
        form(w) in has or form(other_spelling(w.lower())) in has
        or all(form(p) in has for p in _parts(w))
        for w in asked
    )
    return found / len(asked)


def _weight(words: list[str], text: str) -> float:
    """What a hit by words counts beside one by meaning: as much when ``text`` has half of what the
    question asks for, else only its share. One word in common is chance more often than not."""
    share = _share(words, text)
    return 1.0 if share >= 0.5 else share


def is_sure(query: str, facts: list[tuple[str, float | None]]) -> bool:
    """Whether the first of the facts found is about the question beyond doubt, so that it can be
    shown to someone who did not ask for it. ``facts`` are the sentences and their cosines.

    It is when the share of the question's words that it has, plus its lead in cosine over the
    middle one of the facts found, is at least ``SURE``. The lead and not the cosine: how alike
    two unrelated texts are is another number with each embedding model. Without an embedder the
    words decide alone.
    """
    words = _words(query)
    if not words or not facts:
        return False
    text, score = facts[0]
    scores = [s for _, s in facts if s is not None]
    lead = score - statistics.median(scores) if score is not None else 0.0
    return _share(words, text) + lead >= SURE


async def _facts_by_words_and_meaning(
    driver, cross_encoder, query, query_vector, group_ids, config, search_filter,
    center_node_uuid=None, bfs_origin_node_uuids=None, limit=10, *more,
):
    """graphiti's merge of the two lists, 1 for the first of a list, 1/2 for the second and so on,
    with ``_weight`` for the words. Without it the best hit by meaning stands behind a fact that
    shares one word with the question. When nothing is near in meaning, the words keep their
    order."""
    both = {EdgeSearchMethod.bm25, EdgeSearchMethod.cosine_similarity}
    words = _words(query)
    if (
        config is None or not words or set(config.search_methods) != both
        or config.reranker != EdgeReranker.rrf
    ):
        return await graphiti_edge_search(
            driver, cross_encoder, query, query_vector, group_ids, config, search_filter,
            center_node_uuid, bfs_origin_node_uuids, limit, *more,
        )
    by_words, by_meaning = await asyncio.gather(
        _facts(driver, query, search_filter, group_ids, 2 * limit),
        edge_similarity_search(driver, query_vector, None, None, search_filter, group_ids,
                               2 * limit, config.sim_min_score),
    )
    edges = {e.uuid: e for e in [*by_words, *by_meaning]}
    points = dict.fromkeys(edges, 0.0)
    for rank, e in enumerate(by_words, 1):
        weight = _weight(words, f"{e.name} {e.fact}") if by_meaning else 1.0
        points[e.uuid] += weight / rank
    for rank, e in enumerate(by_meaning, 1):
        points[e.uuid] += 1 / rank
    best = sorted(edges, key=points.__getitem__, reverse=True)[:limit]
    return [edges[u] for u in best], [points[u] for u in best]


def patch_word_search() -> None:
    """Every caller of graphiti's full-text searches resolves them as globals of these modules."""
    from graphiti_core import edges, nodes
    from graphiti_core.driver.neo4j.operations import entity_edge_ops, entity_node_ops
    from graphiti_core.search import search, search_utils

    # Whatever reads facts and entities by their ids or a page of a project: the snapshot and the
    # feed for mirrors, the graph of the dashboard, and what graphiti looks up for a message.
    for module in (edges, entity_edge_ops):
        module.get_entity_edge_return_query = lambda _provider: _FACT_RETURNS
    for module in (nodes, entity_node_ops):
        module.get_entity_node_return_query = lambda _provider: _ENTITY_RETURNS

    # Its searches by meaning, which stay as they are otherwise.
    search_utils.get_entity_edge_return_query = lambda _provider: _FACT_RETURNS
    search_utils.get_entity_node_return_query = lambda _provider: _ENTITY_RETURNS
    for module in (search, search_utils):
        module.edge_fulltext_search = _facts
        module.node_fulltext_search = _entities
        module.episode_fulltext_search = _episodes
        module.community_fulltext_search = _communities
    search.edge_search = _facts_by_words_and_meaning


async def create_folded_indexes(driver) -> None:
    """A second index beside each full-text index of graphiti, which takes "đợi" and "doi" for the
    same word. Neo4j fills them from the texts it has, about 20,000 a second, and the start waits
    for that. A version that does not know them is not disturbed by them."""
    kinds = (_FACTS, _ENTITIES, _EPISODES, _COMMUNITIES)
    for kind in kinds:
        # The group id first: over the same properties in graphiti's order, Neo4j takes it for
        # the index that is there already and makes none.
        fields = ", ".join(f"{kind.var}.{f}" for f in ("group_id", *kind.fields))
        await driver.execute_query(
            f"CREATE FULLTEXT INDEX {kind.index}_folded IF NOT EXISTS FOR {kind.pattern} "
            f"ON EACH [{fields}] OPTIONS {{indexConfig: "
            "{`fulltext.analyzer`: 'standard-folding'}}"
        )
    for kind in kinds:
        try:
            await driver.execute_query("CALL db.awaitIndex($name, 300)", name=f"{kind.index}_folded")
        except Exception:
            logger.exception("Full-text index %s_folded is not ready. Until it is, searches "
                             "without tone marks fail", kind.index)
