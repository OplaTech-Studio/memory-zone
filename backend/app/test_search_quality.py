"""How well POST /memory/search finds the fact that answers a question, on 300 invented facts of
six projects against a real Neo4j 5.26+. Skipped unless MZ_NEO4J_TEST_URI is set.

    export MZ_NEO4J_TEST_URI=bolt://localhost:7688 MZ_NEO4J_TEST_PASSWORD=...
    python -m app.test_search_quality                        # the numbers, and what was missed
    python -m app.test_search_quality --output before.json   # keep them
    python -m app.test_search_quality --compare before.json  # both, side by side
    python -m app.test_search_quality --speed                # 100, 1,000 and 10,000 facts too

An older version is measured by copying this file and search_quality_data.py into its app/ and
running it there with --output. The run fails when the search finds less than FLOORS.

With MZ_QUALITY_EMBEDDER_URL (an OpenAI-compatible address that ends in /v1) and
MZ_QUALITY_EMBEDDER_MODEL, and EMBEDDER_API_KEY where one is needed, the facts and questions are
embedded by a real model, asked as the server asks it. EMBEDDING_DIM has to be its vector size.
There are no floors then, as each model finds something else.

Without them no model takes part. The embedder here gives every text a direction of its own, so
no two are alike and only the words of a question can find a fact: the least that the search does
when embeddings add nothing. The app is started the way the server starts it, and asked over HTTP as
an agent asks (ten facts, only those that are true now).

"found first" and "found in 5" are the share of questions with an answer at the top and among
the first five, "mean 1/rank" is the mean reciprocal rank within ten. A question about something
that is not in memory should get nothing back; "false hits" is how many facts it gets.

"unasked" is what a client shows that takes only the fact marked ``sure``: how often it is a right
one, how often a wrong one, and how often there is one although memory has no answer. For the last
one every question is asked in another project too, where the answer is not (now and then a fact
there answers it as well, so that number is a little too high).
"""

import argparse
import asyncio
import hashlib
import json
import logging
import os
import random
import statistics
import sys
import tempfile
import time
import uuid

URI = os.environ.get("MZ_NEO4J_TEST_URI", "")
if not URI:
    print("test_search_quality: skipped (set MZ_NEO4J_TEST_URI to run against a disposable Neo4j)")
    sys.exit(0)

os.environ.setdefault("ADMIN_PASSWORD", "x")
os.environ.setdefault("JWT_SECRET_KEY", "t" * 32)
os.environ["DATABASE_URL"] = f"sqlite:///{os.path.join(tempfile.mkdtemp(), 'quality.db')}"
os.environ["NEO4J_URI"] = URI
os.environ["NEO4J_USER"] = os.environ.get("MZ_NEO4J_TEST_USER", "neo4j")
os.environ["NEO4J_PASSWORD"] = os.environ.get("MZ_NEO4J_TEST_PASSWORD", "") or "x"
# Without an address nothing is asked of a model at the start.
for name in ("OPENAI_BASE_URL", "LLM_BASE_URL", "EMBEDDER_BASE_URL", "RERANKER_MODEL"):
    os.environ[name] = ""
MODEL_URL = os.environ.get("MZ_QUALITY_EMBEDDER_URL", "")
if MODEL_URL:
    os.environ["EMBEDDER_BASE_URL"] = MODEL_URL
    os.environ["EMBEDDER_MODEL"] = os.environ["MZ_QUALITY_EMBEDDER_MODEL"]
os.environ["STRUCTURED_OUTPUT_PROBE_ENABLED"] = "false"

import httpx  # noqa: E402
import numpy as np  # noqa: E402
from neo4j import AsyncGraphDatabase  # noqa: E402

from app.auth import hash_api_key  # noqa: E402
from app.groups import register_group  # noqa: E402
from app.main import api, seed_defaults  # noqa: E402
from app.models.database import DBAPIKey, DBProject, SessionLocal, init_db  # noqa: E402
from app.search_quality_data import (  # noqa: E402
    FACTS,
    HELD_OUT,
    HELD_OUT_INSTRUCTIONS,
    INSTRUCTIONS,
    QUESTIONS,
)
from app.services.graphiti_service import init_graphiti  # noqa: E402
from app.test_facts_neo4j import Embedder, NoLLM  # noqa: E402

RUN = uuid.uuid4().hex[:8]
ASKED_FOR = 10
DIM = 1024  # what the vectors of a common embedding model have, for the times


class NothingAlike(Embedder):
    """A random direction per text: two different texts have a cosine near zero."""

    def vector(self, text):
        seed = int.from_bytes(hashlib.sha256(text.encode()).digest()[:8], "big")
        v = np.random.default_rng(seed).standard_normal(DIM)
        return (v / np.linalg.norm(v)).tolist()


class Switched(Embedder):
    """The embedder of the server, which can be away."""

    def __init__(self, real) -> None:
        super().__init__()
        self.real = real

    async def create_batch(self, input_data_list):
        if self.down:
            raise ConnectionError("embedder is away")
        return await self.real.create_batch(input_data_list)


def project_id(alias: str) -> str:
    """An id as kode makes it: a prefix that every project has, and a hash."""
    return "kode-" + hashlib.sha256(f"{RUN}/{alias}".encode()).hexdigest()[:32]


def fact_id(alias: str, key: str) -> str:
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f"{RUN}/{alias}/{key}"))


def rows(table: str) -> list[list[str]]:
    return [[cell.strip() for cell in line.split(" | ")] for line in table.strip().splitlines()]


def wire_facts(alias: str, place: str = "") -> list[dict]:
    out = []
    for n, (key, subject, relation, obj, detail) in enumerate(rows(FACTS[alias])):
        key, _, replaced = key.partition(" < ")
        out.append({
            "id": fact_id(place + alias, key), "subject": subject, "relation": relation, "object": obj,
            "fact": f"{subject} {relation} {obj}: {detail}",
            "valid_at": f"2026-{1 + n // 25:02d}-{1 + n % 25:02d}T09:00:00+00:00",
            "supersedes": [fact_id(place + alias, replaced)] if replaced else [], "source": "kode",
        })
    return out


def often_changed(alias: str, times: int = 40) -> list[dict]:
    """One fact that got a new value again and again, as a version or a state does. The last one
    is the one that holds."""
    return [{
        "id": fact_id(alias, f"v{n}"), "subject": "bản phát hành", "relation": "is_at",
        "object": f"1.{n}.0", "fact": f"bản phát hành is_at 1.{n}.0: bản mới nhất trên production",
        "valid_at": f"2026-04-{1 + n // 24:02d}T{n % 24:02d}:00:00+00:00", "source": "kode",
        "supersedes": [fact_id(alias, f"v{n - 1}")] if n else [],
    } for n in range(times)]


CHANGED_OFTEN = {"changed 40 times": """
often | bản phát hành mới nhất trên production là bản nào | v39
often | ban phat hanh hien tai | v39
often | production đang chạy bản phát hành nào | v39
"""}


# What someone pastes before the question. Nothing in it is about the question.
PASTED = """Sáng nay mình ngồi đọc lại nhật ký của tuần trước rồi viết vài dòng cho cả đội cùng biết.
Hôm thứ hai trời mưa nên mọi người tới trễ, buổi họp bắt đầu muộn hơn thường lệ và kéo dài tới
trưa. Sau đó chúng mình ăn bún chả ở quán đầu ngõ, bàn chuyện đi chơi cuối năm, có người muốn ra
biển, có người thích lên núi, cuối cùng vẫn chưa thống nhất. Buổi chiều mỗi người quay về bàn làm
nốt phần của mình, tới khoảng năm giờ thì mất nước, cả tòa nhà lục tục kéo nhau về sớm. Hôm sau thì
bình thường, không có chuyện gì đáng kể ngoài việc cái ghế xoay ở góc phòng bị gãy chân và bác bảo
vệ mang đi hàn lại giúp. Kể dài dòng vậy để mọi người đỡ thắc mắc vì sao tuần rồi im ắng thế.
"""
AFTER_A_LONG_TEXT = {"after a long text": """
bakery | Còn đây là câu hỏi: invoice_batcher thử lại mấy lần | b07
ferry | Còn đây là câu hỏi: trẻ em dưới 5 tuổi có được miễn phí không | f19
clips | Con day la cau hoi: nhac nen lay o dau | c21
"""}


# What a change of the search may not fall below: found first, found in 5.
FLOORS = {
    "questions": (0.75, 0.85),
    "300 facts in one project": (0.72, 0.80),
    "a fact changed 40 times": (1.0, 1.0),
    # Not the one without tone marks: after a text that has them it is taken to have them too.
    "a question after a long text": (0.6, 0.6),
    "embedder away": (0.75, 0.85),
    "project with an agent's group": (0.75, 0.85),
}


ELSEWHERE = "asked in another project"
# What may be shown to someone who did not ask: a right one at least, a wrong one and one without
# an answer at most.
UNASKED = {"questions": (0.65, 0.10, 0.10), "300 facts in one project": (0.55, 0.10, 0.10)}


class Bench:
    def __init__(self, graphiti, client, ask_for: int = ASKED_FOR) -> None:
        self.graphiti, self.client, self.ask_for = graphiti, client, ask_for
        self.times: list[float] = []
        self.errors = 0

    async def store(self, project: str, facts: list[dict]) -> None:
        for i in range(0, len(facts), 100):
            r = await self.client.post(
                "/facts", json={"project_id": project, "facts": facts[i:i + 100]})
            assert r.status_code == 200, (r.status_code, r.text)

    async def search(self, project: str, query: str) -> list[dict]:
        """The facts found, best first. A search that fails finds nothing, and counts."""
        began = time.perf_counter()
        r = await self.client.post("/memory/search", json={
            "project_id": project, "query": query, "num_results": self.ask_for,
            "current_only": True})
        self.times.append((time.perf_counter() - began) * 1000)
        if r.status_code != 200:
            self.errors += 1
            return []
        return r.json()["raw_edges"]

    async def ask(
        self, questions: dict[str, str], place: str = "", before: str = "", elsewhere: bool = False
    ) -> dict[str, dict]:
        """Per question the place of its first answer (0: none), or how much came back for one
        that has no answer. ``place`` is a project that holds the facts of all, ``before`` a text
        in front of each question, ``elsewhere`` asks in a project that has no answer."""
        aliases = [*FACTS]
        out = {}
        for kind, table in questions.items():
            for alias, query, keys in rows(table):
                errors = self.errors
                if elsewhere:
                    alias = aliases[(aliases.index(alias) + 2) % len(aliases)]
                    kind, keys = "not there", "-"
                found = await self.search(project_id(place or alias), before + query)
                answers = {fact_id(place + alias, k) for k in keys.split() if k != "-"}
                rank = next((n for n, e in enumerate(found, 1) if e["uuid"] in answers), 0)
                out[f"{alias}: {query}"] = {
                    "kind": kind, "rank": rank, "extra": 0 if answers else len(found),
                    "failed": self.errors - errors,
                    # For whoever wants to try another rule: is it an answer, its score, is it sure.
                    "found": [[e["uuid"] in answers, e["score"], e.get("sure")] for e in found]}
        return out


def summary(asked: dict[str, dict]) -> dict[str, float]:
    ranks = [a["rank"] for a in asked.values() if a["kind"] != "not there"]
    extra = [a["extra"] for a in asked.values() if a["kind"] == "not there"]
    out = {}
    if ranks:
        out["found first"] = sum(r == 1 for r in ranks) / len(ranks)
        out["found in 5"] = sum(1 <= r <= 5 for r in ranks) / len(ranks)
        out["mean 1/rank"] = sum(1 / r for r in ranks if r) / len(ranks)
    if failed := sum(a["failed"] for a in asked.values()):
        out["searches that failed"] = failed
    if extra:
        out["false hits"] = statistics.mean(extra)
    return out


def unasked(asked: dict[str, dict]) -> dict[str, float]:
    """What is shown of the facts marked as sure; nothing for a version that marks none."""
    shown = [(a["kind"] == "not there", [f for f in a["found"] if f[2]]) for a in asked.values()]
    if all(f[2] is None for a in asked.values() for f in a["found"]):
        return {}
    there = [facts for nothing, facts in shown if not nothing]
    not_there = [facts for nothing, facts in shown if nothing]
    out = {}
    if there:
        out["a right one"] = sum(any(f[0] for f in facts) for facts in there) / len(there)
        out["a wrong one"] = sum(any(not f[0] for f in facts) for facts in there) / len(there)
    if not_there:
        out["one without an answer"] = sum(map(bool, not_there)) / len(not_there)
    return out


def percentile(values: list[float], share: float) -> float:
    return sorted(values)[min(len(values) - 1, int(len(values) * share))]


async def measure_speed(bench: Bench) -> dict[str, float]:
    """A project that grows. The words come from the invented facts, so common ones are common."""
    rng = random.Random(7)
    words = [w for table in FACTS.values() for w in table.replace("|", " ").split()]
    questions = [q for table in QUESTIONS.values() for _, q, _ in rows(table)][::4]
    project, stored, out = project_id("speed"), 0, {}
    for size in (100, 1_000, 10_000):
        await bench.store(project, [{
            "id": str(uuid.uuid4()), "subject": f"part {n % 500}", "relation": "relates_to",
            "object": f"thing {n % 700}", "fact": " ".join(rng.choices(words, k=20)),
            "valid_at": "2026-01-01T00:00:00+00:00",
        } for n in range(stored, size)])
        stored = size
        await settle(bench)
        for q in questions[:8]:
            await bench.search(project, q)
        bench.times.clear()
        for q in questions:
            await bench.search(project, q)
        out[f"{size:,} facts: median ms"] = statistics.median(bench.times)
        out[f"{size:,} facts: 95% within ms"] = percentile(bench.times, 0.95)
    return out


async def settle(bench: Bench) -> None:
    """The full-text index follows a write within moments, not at once."""
    await bench.graphiti.driver.execute_query(
        "CALL db.index.fulltext.awaitEventuallyConsistentIndexRefresh()")
    await asyncio.sleep(1)


async def forget_words() -> None:
    """Drop the full-text indexes, which the start creates again. Deleted facts of an earlier run
    stay in the word statistics for a while, and two runs would not rank alike."""
    auth = (os.environ["NEO4J_USER"], os.environ["NEO4J_PASSWORD"])
    async with AsyncGraphDatabase.driver(URI, auth=auth) as driver:
        found = await driver.execute_query("SHOW FULLTEXT INDEXES YIELD name")
        for record in found.records:
            await driver.execute_query(f"DROP INDEX `{record['name']}`")


async def run(speed: bool, ask_for: int) -> dict:
    init_db()
    db = SessionLocal()
    seed_defaults(db)
    aliases = [*FACTS, "one", "often", "speed"]
    db.add_all([DBProject(id=project_id(a), name=a) for a in aliases])
    db.add(DBAPIKey(hashed_key=hash_api_key("k"), prefix="k", name="k", user_id=1))
    db.commit()
    db.close()

    await forget_words()
    graphiti = await init_graphiti()
    embedder = Switched(graphiti.embedder) if MODEL_URL else NothingAlike()
    graphiti.embedder = graphiti.clients.embedder = embedder
    graphiti.llm_client = graphiti.clients.llm_client = NoLLM(None)
    await graphiti.driver.execute_query("CALL db.awaitIndexes(120)")
    api.state.graphiti = graphiti
    client = httpx.AsyncClient(transport=httpx.ASGITransport(app=api), base_url="http://t",
                               headers={"Authorization": "Bearer k"}, timeout=120)
    bench = Bench(graphiti, client, ask_for)
    try:
        for alias in FACTS:
            await bench.store(project_id(alias), wire_facts(alias))
            await bench.store(project_id("one"), wire_facts(alias, "one"))
        # Each replaces the one before it, which has to be there.
        for fact in often_changed("often"):
            await bench.store(project_id("often"), [fact])
        await settle(bench)
        await bench.ask(HELD_OUT)  # the first ones pay for cold caches
        bench.times.clear()
        questions = await bench.ask(QUESTIONS)
        times = {"median ms": statistics.median(bench.times),
                 "95% within ms": percentile(bench.times, 0.95)}
        held_out = await bench.ask(HELD_OUT)
        instructions = await bench.ask(INSTRUCTIONS)
        held_out_instructions = await bench.ask(HELD_OUT_INSTRUCTIONS)
        elsewhere = await bench.ask(QUESTIONS, elsewhere=True)
        in_one = await bench.ask(QUESTIONS, "one")
        often = await bench.ask(CHANGED_OFTEN)
        after_text = await bench.ask(AFTER_A_LONG_TEXT, before=PASTED)

        embedder.down = True
        logging.disable(logging.ERROR)  # every search says so
        no_embedder = await bench.ask(QUESTIONS)
        logging.disable(logging.NOTSET)
        embedder.down = False

        # An agent that writes with an agent_id has a group of its own beside the project's.
        for alias in FACTS:
            group = f"{project_id(alias)}__reviewer"
            await asyncio.to_thread(register_group, project_id(alias), group)
        with_agent = await bench.ask(QUESTIONS)

        report = {"questions": questions, "held out": held_out,
                  "instructions": instructions, "held out instructions": held_out_instructions,
                  ELSEWHERE: elsewhere,
                  "300 facts in one project": in_one, "a fact changed 40 times": often,
                  "a question after a long text": after_text,
                  "embedder away": no_embedder, "project with an agent's group": with_agent,
                  "times": times}
        if speed:
            report["times"].update(await measure_speed(bench))
        return report
    finally:
        embedder.down = False
        await graphiti.driver.execute_query(
            "MATCH (n) WHERE n.group_id IN $g CALL (n) { DETACH DELETE n }",
            g=[project_id(a) for a in aliases])
        await client.aclose()
        await graphiti.close()


def table_of(report: dict) -> dict[tuple[str, str], float]:
    """Everything the report says as rows of a table: what was asked, and which number."""
    out = {}
    asked = report["questions"]
    parts = {f"all {len(asked)} questions": asked}
    for kind in QUESTIONS:
        parts[kind] = {q: a for q, a in asked.items() if a["kind"] == kind}
    parts[f"held out ({len(report['held out'])})"] = report["held out"]
    parts |= {name: part for name, part in report.items()
              if name not in ("questions", "held out", "times", ELSEWHERE)}
    for part, answers in parts.items():
        for name, value in summary(answers).items():
            out[part, name] = value
    for part in ("questions", "held out", "instructions", "held out instructions",
                 "300 facts in one project", ELSEWHERE, "embedder away"):
        for name, value in unasked(report.get(part, {})).items():
            out[f"unasked: {part}", name] = value
    for name, value in report["times"].items():
        out["time", name] = value
    return out


def show(report: dict, before: dict | None) -> None:
    now, old = table_of(report), table_of(before) if before else {}
    print("| | | before | after |\n|---|---|---|---|" if before else "| | | |\n|---|---|---|")
    last = None
    for (part, name), value in now.items():
        cells = [part if part != last else "", name]
        if before:
            cells.append(f"{old[part, name]:.2f}" if (part, name) in old else "-")
        print("| " + " | ".join([*cells, f"{value:.2f}"]) + " |")
        last = part

    print("\nNot among the first five:")
    for question, a in report["questions"].items():
        if a["kind"] != "not there" and not 1 <= a["rank"] <= 5:
            print(f"  [{a['kind']}] {question}" + (f"  (place {a['rank']})" if a["rank"] else ""))
    if not before:
        return
    print("\nIn a worse place than before:")
    for question, a in report["questions"].items():
        was = before["questions"].get(question, {"rank": 0, "extra": 0})
        if was["rank"] and (not a["rank"] or a["rank"] > was["rank"]):
            print(f"  [{a['kind']}] {question}  ({was['rank']} -> {a['rank'] or 'not found'})")
        elif a["extra"] > was["extra"]:
            print(f"  [{a['kind']}] {question}  ({was['extra']} -> {a['extra']} false hits)")
    lost = sum(1 <= before["held out"][q]["rank"] <= 5 and not 1 <= a["rank"] <= 5
               for q, a in report["held out"].items() if q in before["held out"])
    print(f"\nHeld out: {lost} found among the first five before and not now.")


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--output")
    parser.add_argument("--compare")
    parser.add_argument("--speed", action="store_true")
    parser.add_argument("--ask-for", type=int, default=ASKED_FOR, metavar="FACTS")
    args = parser.parse_args()
    before = None
    if args.compare:
        with open(args.compare) as f:
            before = json.load(f)
    report = asyncio.run(run(args.speed, args.ask_for))
    if args.output:
        with open(args.output, "w") as f:
            json.dump(report, f, ensure_ascii=False, indent=1)
    show(report, before)
    worse = []
    for part, (first, in_five) in FLOORS.items() if not MODEL_URL else ():
        now = summary(report[part])
        if now["found first"] < first or now["found in 5"] < in_five or "searches that failed" in now:
            worse.append(f"{part}: {now}, wanted at least {first} and {in_five}")
    for part, (right, wrong, nothing) in UNASKED.items() if not MODEL_URL else ():
        now = unasked(report[part])
        if (now["a right one"] < right or now["a wrong one"] > wrong
                or now["one without an answer"] > nothing):
            worse.append(f"unasked, {part}: {now}, wanted {right}, {wrong} and {nothing}")
    if worse:
        sys.exit("\nThe search finds less than it should:\n  " + "\n  ".join(worse))
    print("test_search_quality: OK")


if __name__ == "__main__":
    main()
