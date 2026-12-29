"""Self-check for how a question becomes a full-text query. Run with: python -m app.test_search_words

Needs no Neo4j. app.test_search_quality measures what the queries find in a real one.
"""

import os

os.environ.setdefault("NEO4J_PASSWORD", "x")
os.environ.setdefault("ADMIN_PASSWORD", "x")
os.environ.setdefault("JWT_SECRET_KEY", "t" * 32)

import asyncio  # noqa: E402
import unicodedata  # noqa: E402
from types import SimpleNamespace  # noqa: E402

from graphiti_core.driver.neo4j.operations.entity_edge_ops import Neo4jEntityEdgeOperations  # noqa: E402
from graphiti_core.driver.neo4j.operations.entity_node_ops import Neo4jEntityNodeOperations  # noqa: E402
from graphiti_core.search.search_config_recipes import EDGE_HYBRID_SEARCH_RRF  # noqa: E402

from app.services import search_words  # noqa: E402
from app.services.communities import communities_of  # noqa: E402
from app.services.search_words import MAX_CLAUSES, word_query  # noqa: E402


def asked(question: str, groups: list[str] | None = None) -> str:
    return word_query(search_words._words(question), groups, ("fact",))


def clauses(question: str) -> list[str]:
    text = asked(question).removeprefix("+(fact:(").removesuffix("))")
    return text.replace('" "', '"\n"').replace(' "', '\n"').replace('" ', '"\n').split("\n")


def words(question: str) -> set[str]:
    return {w for c in clauses(question) if not c.startswith('"') for w in c.split()}


def main() -> None:
    # Every group is allowed, words are required, and neither is the other's alternative.
    assert asked("queue", ["p", "p__reviewer"]) == (
        '+(group_id:"p" group_id:"p__reviewer")^0 +(fact:(queue))')
    print("1 OK  a project with an agent's group is searched in both groups")

    assert words("Khách đoàn mua vé như thế nào?") == {"khách", "đoàn", "mua", "vé"}
    assert words("khach doan mua ve the nao") >= {"khach", "doan", "mua", "ve"}
    assert not words("khach doan mua ve the nao") & {"the", "nao"}
    assert "bảo" in words("ai bảo trì máy") and "ma" in words("ma loi")
    assert words("là gì") == {"là", "gì"}, "a question of nothing but filler asks for it"
    print("2 OK  what only makes it a question is left out, with and without tone marks")

    assert '"khách đoàn"' in clauses("khách đoàn mua vé")
    assert '"vé khách"' not in clauses("vé của khách"), "words that did not stand together"
    print("3 OK  words that stand together are looked for together")

    assert {"offline_queue", "offlinequeue"} <= words("offline queue")
    assert {"clientorderid", "client_order_id"} <= words("clientOrderId")
    assert {"release_frame", "releaseframe"} <= words("release_frame")
    assert "*visible_to*" in words("visible_to") and "*login.spec*" in words("login.spec")
    assert not any("_" in w for w in words("khách đoàn mua vé"))
    print("4 OK  a name from code is found in its other spellings and inside a longer name")

    assert {"hoá", "hóa"} <= words("hoá đơn") and {"huỷ", "hủy"} <= words("hủy đơn")
    assert "toàn" in words("toàn bộ") and "tòan" not in words("toàn bộ")
    apart = unicodedata.normalize("NFD", "hàng đợi")
    assert asked(apart) == asked("hàng đợi")
    # Only Latin letters have tone marks. Lucene does not take が for か either.
    for other in ("がっこう", "데이터", "йод"):
        assert not search_words.has_tone_marks(search_words._words(other)), other
    assert not search_words.is_sure("かっこう", [("がっこう", None)])
    assert not search_words.has_tone_marks(["hang", "doi"]) and search_words.has_tone_marks(["đoi"])
    assert search_words._fold("Ở Đường ƯỚC") == "o duong uoc"
    print("5 OK  both ways to set a tone mark, and both ways to store it, are the same")

    # What Lucene would take for an instruction: operators, a field, a range, a regular expression.
    for text in ('a AND b OR NOT c', 'group_id:"other"', "[1 TO 5] {x} ^2 ~", "/etc/passwd\\", '"', "*?"):
        for w in words(text) - {"*"}:
            assert w == w.lower() and not set(w.strip("*")) & set('+-&|!(){}[]^"~?:\\/'), (text, w)
    assert search_words._words(' ?! "*" ') == []
    for text in (" ".join(f"word{n}" for n in range(5_000)), "a.1.b.2.c " * 2 + "d.3.e.4 " * 900,
                 "数据库用什么" * 15 + " " + " ".join(f"据{n}" for n in range(3_000))):
        query = word_query(search_words._words(text), ["p"], ("name", "fact"))
        assert 0 < query.count(" ") + query.count(".") <= MAX_CLAUSES, query.count(" ")
    assert "word0 " in asked(" ".join(f"word{n}" for n in range(5_000)))
    assert "question" in words("text " * 200 + "question?")
    print("6 OK  a question gives no orders to Lucene, and a long one is cut, not dropped")

    def weight(question, text):
        return search_words._weight(search_words._words(question), text)
    assert weight("khach doan mua ve the nao", "khách đoàn needs trên 20 vé") == 1.0
    assert weight("fixQueue", "clips.fix_queue requeues") == weight("hoá đơn", "hóa đơn") == 1.0
    assert weight("how do we prevent selling the same seat twice", "seat map is locked") == 0.2
    assert weight("bảo trì máy", "bao trọn gói") == 0
    print("7 OK  a hit by one word in five counts a fifth of one by meaning")

    edge = lambda u, fact: SimpleNamespace(uuid=u, name="is", fact=fact)  # noqa: E731
    chance, right, other = edge("c", "seat map"), edge("r", "no double booking"), edge("o", "x")

    async def by_words(*_a):
        return [chance]

    async def by_meaning(*_a):
        return [right, other, chance]

    async def merged(question):
        found, points = await search_words._facts_by_words_and_meaning(
            None, None, question, [1.0], ["p"], EDGE_HYBRID_SEARCH_RRF.edge_config, None, limit=2)
        assert points == sorted(points, reverse=True) and len(found) == 2
        return found[0].uuid
    search_words._facts, search_words.edge_similarity_search = by_words, by_meaning
    assert asyncio.run(merged("how do we prevent selling the same seat twice")) == "r"
    assert asyncio.run(merged("seat map")) == "c"
    first, second = edge("1", "seat"), edge("2", "selling the same seat twice")

    async def nothing(*_a):
        return []

    async def two(*_a):
        return [first, second]
    search_words._facts, search_words.edge_similarity_search = two, nothing
    assert asyncio.run(merged("how do we prevent selling the same seat twice")) == "1"
    print("8 OK  a hit by chance does not stand before the best one by meaning, a named fact does")

    sure, question = search_words.is_sure, "how do we prevent selling the same seat twice"
    others = [("x", 0.4), ("y", 0.38), ("z", 0.35), ("w", 0.3)]
    assert sure("khách đoàn mua vé thế nào", [("khách đoàn needs trên 20 vé", 0.4), *others])
    assert not sure("python phiên bản mấy", [("phiên bản API is chưa có", 0.3), *others])
    assert sure(question, [("unique index, seat and sailing", 0.75), *others])
    assert not sure(question, [("unique index, seat and sailing", 0.55), *others]), "a small lead"
    assert not sure("chạy lại nhé", [("hoàn tiền requires PIN", 0.5), *others])
    assert sure("fix_queue", [("fix_queue requeues", None), ("other", None)]), "without an embedder"
    assert not sure("fix_queue", []) and not sure("?!", [("x", 0.9)])
    print("9 OK  a fact is sure by the words it has and its lead over the others in meaning")

    # graphiti throws the vectors away, and unpacking them took most of the time of these reads.
    search_words.patch_word_search()
    seen = []

    class Driver:
        async def execute_query(self, query, **_params):
            seen.append(query)
            return [], None, None

    async def read_all():
        facts, entities = Neo4jEntityEdgeOperations(), Neo4jEntityNodeOperations()
        for kind in (facts, entities):
            await kind.get_by_uuids(Driver(), ["u"])
            await kind.get_by_group_ids(Driver(), ["p"], 200, "cursor")
    asyncio.run(read_all())
    assert len(seen) == 4
    for query in seen:
        assert "properties(" not in query and "_embedding: null} AS attributes" in query, query
    asyncio.run(communities_of(Driver(), ["p"]))
    assert len(seen) == 5 and "null AS name_embedding" in seen[4] and "c.name_embedding" not in seen[4], seen[4:]
    print("10 OK  facts, entities and communities are read without their embeddings")

    print("test_search_words: OK")


if __name__ == "__main__":
    main()
