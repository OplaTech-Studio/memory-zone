"""Self-check for the look-ahead of the ingest worker. Run with: python -m app.test_lookahead

Pins:

1. With look-ahead the graph ends up as without it, in the same order, and no question is asked
   twice when it is the same; the model is asked about several messages at a time.
2. A message about the same entity waits for the one before it with what depends on the graph. An
   answer to a question that has changed since is not used: the new question is asked. When that
   happens all the time, no more is asked in vain.
3. A rehearsal that fails harms nothing: no attempt is lost, nothing is in the ledger, and the
   provider is left alone for a while when it was the one that refused. An answer that made a
   rehearsal fail is not given to the message.
4. A flush in between takes the answers with it, and its messages do not come into the graph.
5. A stop ends the rehearsals and leaves their messages in the queue.
6. The tokens of a rehearsal are counted for its project, also when several count at once.
7. The parts of a long message are rehearsed as well.

The worker, the queue and graphiti's extraction are real. What compares a message with the graph is
a stand-in, as are the graph (a list) and the model. No Neo4j, no network.
"""

import asyncio
import json
import os
import re
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

os.environ.setdefault("NEO4J_PASSWORD", "x")
os.environ.setdefault("ADMIN_PASSWORD", "x")
os.environ.setdefault("JWT_SECRET_KEY", "t" * 32)
os.environ["DATABASE_URL"] = f"sqlite:///{os.path.join(tempfile.mkdtemp(), 'lookahead.db')}"

import httpx  # noqa: E402
import openai  # noqa: E402
from graphiti_core.nodes import EpisodicNode  # noqa: E402
from graphiti_core.prompts.models import Message  # noqa: E402
from graphiti_core.utils.datetime_utils import utc_now  # noqa: E402
from graphiti_core.utils.maintenance.edge_operations import _extract_edge_timestamps, extract_edges  # noqa: E402
from graphiti_core.utils.maintenance.node_operations import extract_nodes  # noqa: E402

from app import worker  # noqa: E402
from app.config import settings  # noqa: E402
from app.models.database import (  # noqa: E402
    Base, DBIngestionJob, DBProject, DBProjectTokenUsage, DBQueueItem, SessionLocal, engine,
)
from app.services import lookahead, memory_service  # noqa: E402
from app.services.graphiti_service import job_token_usage  # noqa: E402
from app.services.queue import INGEST, publish  # noqa: E402

PAUSE = 0.05  # of the model
COUNT_TOKENS = memory_service._add_project_tokens


def _between(text: str, tag: str) -> str:
    return re.search(f"<{tag}>\n?(.*?)\n?</{tag}>", text, re.S)[1]


class Model:
    """Names are the words with a capital letter; a later fact ends the ones that it is shown."""

    def __init__(self) -> None:
        self.asked: list[tuple[str, str, bool]] = []  # kind, about what, in a rehearsal
        self.at_once = self.most_at_once = 0
        self.fault = lambda kind, text, rehearsed: None

    async def generate_response(self, messages, response_model=None, **_kwargs):
        kind, text = response_model, messages[-1].content
        if kind == "Verdict":
            about = text
        else:
            kind = response_model.__name__
            tag = {"ExtractedEntities": "CURRENT MESSAGE", "ExtractedEdges": "CURRENT_MESSAGE"}
            about = _between(text, tag.get(kind, "FACT"))
        rehearsed = lookahead._rehearsed.get() is not None
        self.asked.append((kind, about, rehearsed))
        self.at_once += 1
        self.most_at_once = max(self.most_at_once, self.at_once)
        try:
            await asyncio.sleep(PAUSE * (10 if "Slowly" in about else 1))
        finally:
            self.at_once -= 1
        if (usage := job_token_usage.get()) is not None:
            usage[0] += 10
            usage[1] += 1
        if (fault := self.fault(kind, about, rehearsed)) is not None:
            if isinstance(fault, Exception):
                raise fault
            return fault
        names = re.findall(r"\b[A-Z]\w+", about)
        if kind == "ExtractedEntities":
            return {"extracted_entities": [{"name": n, "entity_type_id": 0} for n in dict.fromkeys(names)]}
        if kind == "ExtractedEdges":
            if len(names) != 2:
                return {"edges": []}
            return {"edges": [{"source_entity_name": names[0], "target_entity_name": names[1],
                               "relation_type": "MEETS", "fact": about}]}
        if kind == "EdgeTimestamps":
            return {"valid_at": None, "invalid_at": None}
        return {"over": re.findall(r"^- (.*)$", text, re.M)}


class Embedder:
    async def create(self, input_data):
        return [float(len(input_data[0]))]

    async def create_batch(self, input_data_list):
        return [[float(len(t))] for t in input_data_list]


class Driver:
    async def execute_query(self, *_args, **_kwargs):
        return SimpleNamespace(records=[])


class Engine:
    """What the look-ahead sees of graphiti. ``related`` picks the facts a message is compared with."""

    def __init__(self, model, related) -> None:
        self.llm_client, self.embedder, self.driver = model, Embedder(), Driver()
        self.clients = SimpleNamespace(llm_client=model, embedder=self.embedder, driver=self.driver)
        self.related = related
        self.graph: list[dict] = []

    async def add_episode(self, **e):
        node = EpisodicNode(
            name=e["name"], group_id=e["group_id"], labels=[], source=e["source"], content=e["episode_body"],
            source_description=e["source_description"], created_at=utc_now(), valid_at=e["reference_time"],
        )
        nodes, _ = await extract_nodes(self.clients, node, [])
        edges = await extract_edges(self.clients, node, nodes, [], {("Entity", "Entity"): []}, e["group_id"])
        await self.embedder.create(input_data=[node.content])
        facts = [f["text"] for f in self.graph if not f["over"] and self.related(f["text"], node.content)]
        verdict = await self.llm_client.generate_response(
            [Message(role="user", content="\n".join([node.content, *(f"- {f}" for f in facts)]))],
            response_model="Verdict",
        )
        for edge in edges:
            await _extract_edge_timestamps(self.llm_client, edge, node)
        await self._process_episode_data(node, verdict["over"])
        return SimpleNamespace(episode=node, edges=[])

    async def _process_episode_data(self, node, over):
        for fact in self.graph:
            fact["over"] = fact["over"] or fact["text"] in over
        self.graph.append({"text": node.content, "over": False})
        return [], node

    async def close(self):
        pass


def _names(text: str) -> set[str]:
    return set(re.findall(r"\b[A-Z]\w+", text))


def by_name(fact: str, text: str) -> bool:
    return bool(_names(fact) & _names(text))


def by_word(fact: str, text: str) -> bool:
    return bool(set(fact.split()) & set(text.split()))


class Run:
    def __init__(self, ahead: int, related=by_name) -> None:
        Base.metadata.drop_all(bind=engine)
        Base.metadata.create_all(bind=engine)
        with SessionLocal() as db:
            db.add_all(DBProject(id=p, name=p) for p in ("p1", "p2"))
            db.commit()
        settings.ingest_lookahead, settings.ingest_concurrency = ahead, 2
        self.model = Model()
        self.engine = Engine(self.model, related)
        self.tokens: dict[str, int] = {}
        self.aheads: list[lookahead.Lookahead] = []
        memory_service._add_project_tokens = self._spent

        async def init(**_kwargs):
            return self.engine

        def made(*args):
            self.aheads.append(lookahead.Lookahead(*args))
            return self.aheads[-1]

        worker.init_graphiti, worker.Lookahead = init, made

    def _spent(self, project, tokens_in, _out):
        self.tokens[project] = self.tokens.get(project, 0) + tokens_in

    async def send(self, *messages: str, project: str = "p1") -> None:
        for text in messages:
            await publish({
                "job_id": f"{project}:{len(text)}:{text[:60]}", "kind": INGEST, "project_id": project,
                "agent_id": None, "message": text, "saga": None, "username": "admin", "role": None,
            })

    async def until(self, reached, seconds: float = 10) -> None:
        end = time.monotonic() + seconds
        while not reached():
            assert time.monotonic() < end, (self.model.asked, _ledger())
            await asyncio.sleep(0.01)

    def start(self) -> None:
        worker._shutdown.clear()
        self.loop = asyncio.create_task(worker._run(INGEST))

    async def stop(self) -> None:
        worker._shutdown.set()
        worker.wake[INGEST].set()
        await asyncio.wait_for(self.loop, 5)

    def digest(self, *messages: str) -> "Run":
        async def main():
            await self.send(*messages)
            self.start()
            await self.until(lambda: _waiting() == 0)
            await self.stop()

        asyncio.run(main())
        return self

    def questions(self, rehearsed: bool | None = None) -> list[tuple[str, str]]:
        return [(k, t) for k, t, r in self.model.asked if rehearsed in (None, r)]


def _waiting() -> int:
    with SessionLocal() as db:
        return db.query(DBQueueItem).count()


def _ledger() -> list[tuple]:
    with SessionLocal() as db:
        return [(j.status, j.attempts, j.error) for j in db.query(DBIngestionJob)]


SLOW = ["Anna drinks tea", "Slowly Bert wakes", "Slowly Carla wakes", "Slowly Dora wakes"]
APART = ["Anna drinks tea", "Bert plays chess", "Carla sings", "Dora runs", "Emil meets Gustav", "Fritz paints"]


def check_same_graph() -> None:
    plain, ahead = Run(0).digest(*APART), Run(4).digest(*APART)
    assert plain.engine.graph == ahead.engine.graph == [{"text": t, "over": False} for t in APART]
    assert plain.model.most_at_once == 1 and not plain.aheads, plain.model.most_at_once
    assert ahead.model.most_at_once >= 3, ahead.model.most_at_once
    assert sorted(ahead.questions()) == sorted(plain.questions())
    rehearsed = {t for _, t in ahead.questions(rehearsed=True)}
    assert rehearsed == set(APART[1:]), f"each one that waited was rehearsed, not {rehearsed}"
    assert not ahead.aheads[0]._answers and not ahead.aheads[0]._ahead
    assert _ledger() == [("done", 1, None)] * 6
    print("1 OK  the same graph, in order, no question asked twice, several messages at a time")


def check_dependent_questions() -> None:
    drinks = ["Anna drinks tea", "Anna drinks coffee", "Bert sleeps", "Anna drinks water"]
    plain, ahead = Run(0).digest(*drinks), Run(4).digest(*drinks)
    assert plain.engine.graph == ahead.engine.graph
    assert [f["over"] for f in ahead.engine.graph] == [True, True, False, False], ahead.engine.graph
    assert sorted(ahead.questions()) == sorted(plain.questions()), "nothing was asked in vain"
    assert ("ExtractedEntities", "Anna drinks water") in ahead.questions(rehearsed=True)

    # Compared by its words, a message meets facts about others: the names do not tell that.
    words = ["Zoe waits", "Anna drinks tea", "Bert drinks coffee", "Carla drinks water"]
    plain, ahead = Run(0, by_word).digest(*words), Run(4, by_word).digest(*words)
    assert plain.engine.graph == ahead.engine.graph
    changed = [t for k, t in ahead.questions() if k == "Verdict" and t.startswith("Bert")]
    assert changed == ["Bert drinks coffee", "Bert drinks coffee\n- Anna drinks tea"], changed
    assert set(plain.questions()) <= set(ahead.questions())

    # Where each message changes what the next one meets, comparing ahead is given up, not the rest.
    words = [f"Name{c} drinks {c}" for c in "abcdefghijklmnopqrst"]
    plain, ahead = Run(0, by_word).digest(*words), Run(4, by_word).digest(*words)
    assert plain.engine.graph == ahead.engine.graph
    in_vain = len(ahead.questions()) - len(plain.questions())
    assert 0 < in_vain <= 8, f"{in_vain} answers were of no use"
    assert len([k for k, _ in ahead.questions(rehearsed=True) if k == "ExtractedEntities"]) == 19
    print("2 OK  what depends on an earlier message waits for it, and a changed question is asked anew")


def _refusal(status: int) -> Exception:
    response = httpx.Response(status, request=httpx.Request("POST", "http://model"))
    return openai.RateLimitError("quota", response=response, body=None)


def check_failures() -> None:
    run = Run(4)
    run.model.fault = lambda kind, text, rehearsed: _refusal(429) if rehearsed else None
    run.digest(*APART)
    assert [f["text"] for f in run.engine.graph] == APART
    assert _ledger() == [("done", 1, None)] * 6, _ledger()
    refused = run.questions(rehearsed=True)
    assert 1 <= len(refused) <= 4, f"the provider was asked again and again: {refused}"

    run = Run(4)
    run.model.fault = lambda kind, text, rehearsed: (
        {"wrong": 1} if rehearsed and kind == "ExtractedEntities" else None
    )
    run.digest(*APART)
    assert [f["text"] for f in run.engine.graph] == APART
    assert _ledger() == [("done", 1, None)] * 6, _ledger()

    # The message itself is refused: nobody else asks while the provider is in doubt.
    run = Run(4)
    run.model.fault = lambda kind, text, rehearsed: None if rehearsed else _refusal(429)

    async def main():
        await run.send(*SLOW)
        run.start()
        await run.until(lambda: any(s == worker.WAITING_FOR_QUOTA for s, _, _ in _ledger()))
        asked = len(run.model.asked)
        await asyncio.sleep(15 * PAUSE)
        assert len(run.model.asked) == asked, run.model.asked
        await run.stop()

    asyncio.run(main())
    assert _waiting() == 4 and not run.engine.graph
    print("3 OK  a rehearsal that fails costs its message nothing, and a provider that refuses is left alone")


def check_flush() -> None:
    run = Run(4)

    async def main():
        await run.send(*APART)
        run.start()
        await run.until(lambda: ("Verdict", "Carla sings") in run.questions(rehearsed=True))
        with SessionLocal() as db:
            db.query(DBQueueItem).delete()
            db.commit()
        await run.until(lambda: not run.aheads[0]._answers and not run.aheads[0]._ahead, 5)
        await run.stop()

    asyncio.run(main())
    assert len(run.engine.graph) <= 2 and "Fritz paints" not in str(run.engine.graph), run.engine.graph
    print("4 OK  a flush takes the answers along")


def check_stop() -> None:
    run = Run(4)

    async def main():
        await run.send(*APART)
        run.start()
        await run.until(lambda: len(run.questions(rehearsed=True)) >= 4)
        began = time.monotonic()
        await run.stop()
        assert time.monotonic() - began < 1, "it waited for the rehearsals"
        asked = len(run.model.asked)
        await asyncio.sleep(3 * PAUSE)
        assert len(run.model.asked) == asked and run.model.at_once == 0
        assert len(asyncio.all_tasks()) == 1, asyncio.all_tasks()

    asyncio.run(main())
    assert _waiting() + len(run.engine.graph) == 6 and _waiting() >= 4

    # While the message of another project still ends, too.
    run = Run(4)

    async def with_another():
        await run.send(*SLOW)
        await run.send("Slowly goes the snail", project="p2")
        run.start()
        await run.until(lambda: len(run.questions(rehearsed=True)) == 3)
        worker._shutdown.set()
        await run.until(lambda: len(run.engine.graph) == 2)
        assert len(run.questions(rehearsed=True)) == 3, run.questions(rehearsed=True)
        await run.stop()

    asyncio.run(with_another())
    print("5 OK  a stop ends the rehearsals, and their messages wait for the next start")


def check_tokens() -> None:
    run = Run(4)

    async def main():
        await run.send(*APART[:3])
        with SessionLocal() as db:  # a row that nobody can read is in nobody's way
            db.add(DBQueueItem(topic=INGEST, kind=INGEST, project_id="p1", payload="{"))
            db.commit()
        await run.send(*APART[3:])
        await run.send("Gerd swims", "Hanna reads", project="p2")
        run.start()
        await run.until(lambda: _waiting() == 0)
        await run.stop()

    asyncio.run(main())
    assert run.tokens == {"p1": 6 * 30 + 10, "p2": 2 * 30}, run.tokens
    assert run.questions(rehearsed=True)

    with ThreadPoolExecutor(8) as pool:
        list(pool.map(lambda _: COUNT_TOKENS("p1", 3, 1), range(200)))
    with SessionLocal() as db:
        spent = db.query(DBProjectTokenUsage).one()
        assert (spent.input_tokens, spent.output_tokens) == (600, 200), (spent.input_tokens, spent.output_tokens)
    print("6 OK  the tokens of a rehearsal count for its project")


def check_parts() -> None:
    long = "\n\n".join(f"Name{c} " + f"word{c} " * 40 for c in "ABCDE")
    limit, settings.max_episode_chars = settings.max_episode_chars, 400
    try:
        plain, ahead = Run(0).digest(long, "Zoe waits"), Run(4).digest(long, "Zoe waits")
    finally:
        settings.max_episode_chars = limit
    assert plain.engine.graph == ahead.engine.graph and len(ahead.engine.graph) > 4, len(ahead.engine.graph)
    assert sorted(ahead.questions()) == sorted(plain.questions())
    assert len(ahead.questions(rehearsed=True)) >= 9, len(ahead.questions(rehearsed=True))
    with SessionLocal() as db:
        assert sorted(j.parts_done for j in db.query(DBIngestionJob)) == [1, len(plain.engine.graph) - 1]
        assert all(json.loads(j.edges) == [] for j in db.query(DBIngestionJob))
    print("7 OK  the parts of a long message are rehearsed as well")


if __name__ == "__main__":
    check_same_graph()
    check_dependent_questions()
    check_failures()
    check_flush()
    check_stop()
    check_tokens()
    check_parts()
    print("OK")
