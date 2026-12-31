"""Look-ahead: ask the model about the next messages of a project while one is being stored.

A project's messages are stored one at a time, in order, because each is compared with what the
graph holds by then. Nearly all of that time is spent waiting for the model. So while one message
is stored, the next ones are *rehearsed*: graphiti's own ``add_episode`` runs on a copy of the
engine that saves nothing. All that remains of a rehearsal is the model's answers. When the
message's turn comes it is stored as ever, only that a question that was asked already is answered
at once.

An answer belongs to the exact question. If the graph has changed in between so that the message
is compared with other facts, the question reads differently and is asked again. What ends up in
the graph is therefore what a run without look-ahead would have asked for, too.

To ask little in vain, a rehearsal goes in two steps. Which entities and facts a message holds, and
since when, does not depend on the graph, and is always asked. What they are to those in the graph
is asked once no earlier message under way names one of the same entities, and only as long as
enough of these answers turn out to be of use.

A rehearsal can never harm its message: it writes nothing, its failure is not the job's, and what
it leaves is thrown away with the job. Everything here runs on the event loop of the ingest worker.
"""

import asyncio
import contextvars
import copy
import hashlib
import logging
import time
from collections.abc import Callable

from graphiti_core.nodes import EpisodicNode
from graphiti_core.utils.datetime_utils import utc_now
from graphiti_core.utils.maintenance.edge_operations import _extract_edge_timestamps, extract_edges
from graphiti_core.utils.maintenance.node_operations import extract_nodes

from app.groups import project_of
from app.services import memory_service
from app.services.graphiti_service import job_token_usage

logger = logging.getLogger(__name__)

# Without rehearsals after the provider refused one: they are the first that can do without it.
REST_SECONDS = 60
# Comparing a message with the graph ahead of time is kept up while at least this share of the answers
# is used, and otherwise tried again with every so many messages: where everything is about the same
# things, each message changes what the next one is compared with.
WORTH = 0.5
TRY_AGAIN_AFTER = 10


class _Ahead:
    """A message, or a part of a long one, that is rehearsed or being stored."""

    def __init__(self, place: tuple[int, int], group_id: str) -> None:
        self.place = place  # queue row and part: the lower one is stored first
        self.group_id = group_id
        self.names: frozenset[str] | None = None  # of its entities, once they are known
        self.rehearsal: asyncio.Task | None = None  # None while it is stored without one
        self.stored_now = False
        self.asked: list[str] = []
        self.compared: list[str] = []  # the questions of the second step


_rehearsed: contextvars.ContextVar[_Ahead | None] = contextvars.ContextVar("rehearsed", default=None)


def _identity(episode: dict) -> tuple:
    return tuple(episode[k] for k in ("group_id", "name", "episode_body", "reference_time"))


async def _save_nothing(episode, *_args, **_kwargs):
    return [], episode


class Lookahead:
    """Wraps the model, the embedder and ``add_episode`` of ``graphiti``, which must not be shared
    with another event loop. ``refused`` tells whether an error is the provider's refusal."""

    def __init__(self, graphiti, limit: int, refused: Callable[[BaseException], bool]) -> None:
        self._limit = limit
        self._refused = refused
        self._ahead: dict[tuple, _Ahead] = {}
        self._answers: dict[str, asyncio.Task] = {}
        self._moved = asyncio.Event()
        self._rest_until = 0.0
        self._used = 1.0  # the share of the answers of the second step, the last ones count most
        self._skipped = 0
        self._dry = copy.copy(graphiti)
        self._dry._process_episode_data = _save_nothing
        self._add_episode = graphiti.add_episode
        graphiti.add_episode = self._store
        llm, embedder = graphiti.llm_client, graphiti.embedder
        # An answer of the model serves once: a message that failed for it must not get it again.
        llm.generate_response = self._through(llm.generate_response, _question, once=True)
        embedder.create = self._through(embedder.create, _text("one"), once=False)
        embedder.create_batch = self._through(embedder.create_batch, _text("many"), once=False)

    # ── Answers ─────────────────────────────────────────────────────────────────────────

    def _through(self, ask, key_of, once: bool):
        async def through(*args, **kwargs):
            key = key_of(*args, **kwargs)
            mine = _rehearsed.get()
            if mine is not None:
                if key not in self._answers:
                    task = asyncio.create_task(self._ask(mine, ask, args, kwargs))
                    task.add_done_callback(lambda t: self._keep_no_failure(key, t))
                    self._answers[key] = task
                    mine.asked.append(key)
                    if once and mine.names is not None:
                        mine.compared.append(key)
                return await _answer(self._answers[key])
            answer = self._answers.pop(key, None) if once else self._answers.get(key)
            if answer is not None:
                try:
                    return await _answer(answer)
                except Exception:
                    pass  # asked again, as if there had been no rehearsal
            return await ask(*args, **kwargs)

        return through

    async def _ask(self, mine: _Ahead, ask, args, kwargs):
        usage = [0, 0]
        job_token_usage.set(usage)
        try:
            return await ask(*args, **kwargs)
        except Exception as e:
            if self._refused(e):
                self._rest_until = time.monotonic() + REST_SECONDS
            raise
        finally:
            if any(usage):
                await asyncio.to_thread(
                    memory_service._add_project_tokens, project_of(mine.group_id), *usage
                )

    def _keep_no_failure(self, key: str, task: asyncio.Task) -> None:
        if (task.cancelled() or task.exception() is not None) and self._answers.get(key) is task:
            del self._answers[key]

    def _drop_answers(self, ahead: _Ahead) -> None:
        for key in ahead.asked:
            if (task := self._answers.pop(key, None)) is not None:
                task.cancel()
        ahead.asked.clear()
        ahead.compared.clear()

    # ── Messages ────────────────────────────────────────────────────────────────────────

    @property
    def projects(self) -> set[str]:
        """Those that have something here: also one whose turn another project has got."""
        return {project_of(ahead.group_id) for ahead in self._ahead.values()}

    def prepare(self, episodes: list[tuple[tuple[int, int], dict]], alive: set[int], allowed: bool) -> None:
        """Rehearse the first of ``episodes``, as many as the limit has room for. What belongs to a
        queue row that is not in ``alive`` any more is thrown away. ``allowed=False``, while the
        provider refuses, ends the rehearsals under way and keeps the answers there are."""
        for identity, ahead in list(self._ahead.items()):
            if not ahead.stored_now and ahead.place[0] not in alive:
                self._forget(identity)
        if not allowed or time.monotonic() < self._rest_until:
            self.stop()
            return
        for place, episode in episodes:
            if sum(not a.stored_now for a in self._ahead.values()) >= self._limit:
                return
            identity = _identity(episode)
            if identity not in self._ahead:
                ahead = self._ahead[identity] = _Ahead(place, episode["group_id"])
                ahead.rehearsal = asyncio.create_task(self._rehearse(ahead, episode))

    async def _rehearse(self, ahead: _Ahead, episode: dict) -> None:
        _rehearsed.set(ahead)
        try:
            ahead.names = await self._extract(episode)
            self._wake()
            while self._waits(ahead):
                await self._moved.wait()
            if self._worth_comparing():
                await self._dry.add_episode(**episode)
        except Exception as e:
            # Its answers too: one of them may be what it failed for.
            self._drop_answers(ahead)
            logger.info("A look-ahead ended early, its message is not touched: %s: %s", type(e).__name__, e)

    async def _extract(self, episode: dict) -> frozenset[str]:
        """Ask what ``add_episode`` asks whatever the graph holds, with the words it asks it in:
        which entities, which facts between them, and since when each fact is true."""
        node = EpisodicNode(
            name=episode["name"], group_id=episode["group_id"], labels=[], source=episode["source"],
            content=episode["episode_body"], source_description=episode["source_description"],
            created_at=utc_now(), valid_at=episode["reference_time"],
        )
        nodes, _ = await extract_nodes(self._dry.clients, node, [])
        edges = await extract_edges(
            self._dry.clients, node, nodes, [], {("Entity", "Entity"): []}, episode["group_id"]
        )
        await asyncio.gather(
            *(_extract_edge_timestamps(self._dry.llm_client, edge, node) for edge in edges)
        )
        return frozenset(" ".join(n.name.lower().split()) for n in nodes)

    def _waits(self, ahead: _Ahead) -> bool:
        return any(
            other.place < ahead.place and other.group_id == ahead.group_id
            and (other.names is None or other.names & ahead.names)
            for other in self._ahead.values()
        )

    def _worth_comparing(self) -> bool:
        if self._used >= WORTH or self._skipped >= TRY_AGAIN_AFTER:
            self._skipped = 0
            return True
        self._skipped += 1
        return False

    def _wake(self) -> None:
        self._moved.set()
        self._moved = asyncio.Event()

    async def _store(self, **episode):
        """``add_episode`` for real. Its rehearsal, if it still runs, has nothing more to find out:
        the questions that are out are waited for, the others are asked here."""
        identity = _identity(episode)
        ahead = self._ahead.get(identity)
        if ahead is None:  # not rehearsed, so nobody knows its entities: the others wait for it
            ahead = self._ahead[identity] = _Ahead((0, 0), episode["group_id"])
        elif ahead.rehearsal is not None:
            ahead.rehearsal.cancel()
        ahead.stored_now = True
        try:
            return await self._add_episode(**episode)
        finally:
            if ahead.compared:
                left = sum(key in self._answers for key in ahead.compared)
                self._used += ((1 - left / len(ahead.compared)) - self._used) / 4
            self._forget(identity)

    def _forget(self, identity: tuple) -> None:
        ahead = self._ahead.pop(identity)
        if ahead.rehearsal is not None:
            ahead.rehearsal.cancel()
        self._drop_answers(ahead)
        self._wake()

    def stop(self) -> None:
        """End the rehearsals. The answers stay for the messages that are being stored."""
        for ahead in self._ahead.values():
            if ahead.rehearsal is not None:
                ahead.rehearsal.cancel()

    async def close(self) -> None:
        tasks = [a.rehearsal for a in self._ahead.values() if a.rehearsal] + list(self._answers.values())
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


async def _answer(task: asyncio.Task):
    """The answer to a question that somebody else asked. Shielded: who stops waiting for it does
    not take it from the others."""
    try:
        return copy.deepcopy(await asyncio.shield(task))
    except asyncio.CancelledError:
        if asyncio.current_task().cancelling():
            raise
        raise RuntimeError("the question was withdrawn") from None


def _key(*parts) -> str:
    return hashlib.sha256(repr(parts).encode("utf-8", "surrogatepass")).hexdigest()


def _question(messages, response_model=None, **kwargs) -> str:
    """All that ``generate_response`` makes its request of."""
    return _key(
        [(m.role, m.content) for m in messages], getattr(response_model, "__name__", None),
        sorted((k, str(v)) for k, v in kwargs.items()),
    )


def _text(kind: str):
    return lambda input_data: _key(kind, input_data)
