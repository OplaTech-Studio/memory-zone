"""Self-check for how a question becomes a full-text query. Run with: python -m app.test_search_words

Needs no Neo4j. app.test_search_quality measures what the queries find in a real one.
"""

import os

os.environ.setdefault("NEO4J_PASSWORD", "x")
os.environ.setdefault("ADMIN_PASSWORD", "x")
os.environ.setdefault("JWT_SECRET_KEY", "t" * 32)

import unicodedata  # noqa: E402

from app.services import search_words  # noqa: E402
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

    print("test_search_words: OK")


if __name__ == "__main__":
    main()
