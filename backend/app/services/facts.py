"""Facts a client already holds as clean triples (``POST /facts``), stored without an LLM call.

``/memory/add`` gives a sentence to the LLM, which decides what facts are in it, under which
ids, and whether they replace older ones. A client such as kode knows all of that already: it
sends subject, relation, object, sentence and dates under an id of its own. The only model used
here is the embedder, so this works while the LLM's quota is used up, and a fact has the same id
on both sides, so sending it twice stores it once.
"""

import asyncio
import unicodedata
from datetime import datetime, timedelta, timezone
from uuid import UUID, uuid4, uuid5
from weakref import WeakValueDictionary

from graphiti_core import Graphiti
from graphiti_core.edges import EntityEdge, EpisodicEdge
from graphiti_core.nodes import EntityNode, EpisodeType, EpisodicNode

from app.groups import project_of, resolve_group_ids
from app.models.schemas import Fact
from app.services.code_index import (
    EMBED_BATCH_SIZE,
    EMBED_TIMEOUT_SECONDS,
    MAX_EMBED_INPUT_CHARS,
)
from app.services.fact_log import alog_edges
from app.services.forgetting import forget_ended
from app.services.search_words import other_spelling


class EmbedderUnavailable(Exception):
    """The embedder could not be reached or refused; nothing was stored."""


class ForeignFact(Exception):
    """A fact id is already used in another project."""


class EntityDeleted(Exception):
    """An entity of the batch was deleted since it was looked up; nothing was stored."""


# The project's own group first, so a name that an agent subgroup knows as well resolves to the
# entity every reader of the project sees.
_FIND_ENTITIES = """
MATCH (n:Entity)
WHERE n.group_id IN $gids AND toLower(trim(n.name)) IN [x IN $names | toLower(trim(x))]
RETURN n.uuid AS uuid, n.name AS name
ORDER BY n.group_id <> $project_id, n.created_at
"""

# Only what the client said, so an end date that someone else set meanwhile stays.
_UPDATE_EDGES = """
UNWIND $rows AS row
MATCH ()-[e:RELATES_TO {uuid: row.uuid}]->()
SET e += row.props,
    e.episodes = [x IN coalesce(e.episodes, []) WHERE x <> row.episode] + row.episode
"""

# A relationship cannot change its endpoints in Neo4j; it is removed and written again.
_REMOVE_MOVED = """
UNWIND $rows AS row
OPTIONAL MATCH ()-[e:RELATES_TO {uuid: row.uuid}]->()
OPTIONAL MATCH (:Episodic {uuid: row.episode})-[m:MENTIONS]->()
DELETE e, m
"""

# What the episodes of facts that are there already say of where they came from.
_ORIGINS = """
MATCH (ep:Episodic) WHERE ep.uuid IN $episodes
RETURN ep.uuid AS uuid, ep.name AS name, [(s:Saga)-[:HAS_EPISODE]->(ep) | s.name] AS sessions
"""

_LINK_SESSIONS = """
UNWIND $rows AS row
MATCH (ep:Episodic {uuid: row.episode})
MERGE (s:Saga {name: row.session, group_id: ep.group_id})
ON CREATE SET s.uuid = randomUUID(), s.created_at = ep.valid_at, s.summary = ''
MERGE (s)-[h:HAS_EPISODE]->(ep)
ON CREATE SET h.uuid = randomUUID(), h.group_id = ep.group_id, h.created_at = $now
"""

# Also returns those that had ended before, see the end of store_facts. A client whose clock is a
# little ahead means now: $soon.
_EXPIRE_SUPERSEDED = """
UNWIND $rows AS row
MATCH ()-[e:RELATES_TO {uuid: row.uuid}]->()
WHERE e.group_id IN $gids
WITH e, row, e.expired_at IS NULL AND row.at <= $soon AS ended
SET e.invalid_at = CASE WHEN e.expired_at IS NULL THEN row.at ELSE e.invalid_at END,
    e.expired_at = CASE WHEN ended THEN $now ELSE e.expired_at END
RETURN e.uuid AS uuid, ended
"""

# Neo4j writes no edge at an entity that is not there, and says nothing. Those that are there are
# locked by the SET: whoever deletes one waits for the end of the transaction.
_DELETED_MEANWHILE = """
UNWIND $rows AS row
OPTIONAL MATCH (n:Entity {uuid: row.uuid})
SET n.uuid = row.uuid
WITH row, n WHERE n IS NULL
RETURN row.uuid AS uuid
"""

CLOCKS_APART = timedelta(minutes=5)

# One batch of a project at a time: two that name the same new entity would both create it.
_locks: WeakValueDictionary[str, asyncio.Lock] = WeakValueDictionary()


def _key(name: str) -> str:
    """The same for each way to write a name: "Hà Nội" is typed with letters or with accents, and
    the tone mark of "Hóa đơn" stands on either vowel."""
    words = unicodedata.normalize("NFC", name).strip().lower().split(" ")
    return " ".join(min(w, other_spelling(w)) for w in words)


def _spellings(name: str) -> set[str]:
    """How an entity of this name may be stored: as it stands here, or with all of its tone marks
    on the one or on the other vowel."""
    key = _key(name)
    ways = (name.strip().lower(), key, " ".join(other_spelling(w) for w in key.split(" ")))
    return {unicodedata.normalize(form, way) for way in ways for form in ("NFC", "NFD")}


def episode_id(fact_id: str) -> str:
    return str(uuid5(UUID(fact_id), "episode"))


async def _embed(graphiti: Graphiti, texts: list[str]) -> dict[str, list[float]]:
    """A vector for each text, in as few requests as the batch size allows."""
    texts = list(dict.fromkeys(texts))
    vectors: list[list[float]] = []
    try:
        for i in range(0, len(texts), EMBED_BATCH_SIZE):
            part = [t.replace("\n", " ")[:MAX_EMBED_INPUT_CHARS] for t in texts[i:i + EMBED_BATCH_SIZE]]
            got = await asyncio.wait_for(
                graphiti.embedder.create_batch(part), timeout=EMBED_TIMEOUT_SECONDS
            )
            if len(got) != len(part) or not all(got):
                raise ValueError(f"{len(got)} vectors for {len(part)} texts")
            vectors += got
    except Exception as e:
        raise EmbedderUnavailable(f"{type(e).__name__}: {e}") from e
    return dict(zip(texts, vectors))


def _from(source: str) -> str:
    return f"Fact from {source} (by "


async def store_facts(
    graphiti: Graphiti, project_id: str, facts: list[Fact], username: str
) -> list[dict[str, str]]:
    """Store the batch, all of it or nothing. Returns ``{id, state}`` per fact, in order."""
    lock = _locks.setdefault(project_id, asyncio.Lock())
    async with lock:
        try:
            return await _store(graphiti, project_id, facts, username)
        except EntityDeleted:
            return await _store(graphiti, project_id, facts, username)


async def _store(
    graphiti: Graphiti, project_id: str, facts: list[Fact], username: str
) -> list[dict[str, str]]:
    now = datetime.now(timezone.utc)
    gids = await resolve_group_ids(project_id)
    old = {e.uuid: e for e in await graphiti.edges.entity.get_by_uuids([f.id for f in facts])}
    foreign = [e.uuid for e in old.values() if project_of(e.group_id) != project_id]
    if foreign:
        raise ForeignFact(f"already used in another project: {', '.join(sorted(foreign))}")
    end_uuids = {u for e in old.values() for u in (e.source_node_uuid, e.target_node_uuid)}
    end_names = {
        n.uuid: _key(n.name)
        for n in (await graphiti.nodes.entity.get_by_uuids(sorted(end_uuids)) if end_uuids else [])
    }

    origins: dict[str, dict] = {}
    if old:
        res = await graphiti.driver.execute_query(_ORIGINS, episodes=[episode_id(u) for u in old])
        origins = {r["uuid"]: r for r in res.records}

    def from_elsewhere(f: Fact) -> bool:
        """Whether the fact names a session or a source that its episode does not have. An episode
        that somebody deleted stays deleted."""
        known = origins.get(episode_id(f.id))
        return known is not None and bool(
            (f.session_id and f.session_id not in known["sessions"])
            or (f.source and not known["name"].startswith(_from(f.source)))
        )

    # What each fact needs: nothing, new values on its edge, or an edge between other entities.
    states: dict[str, str] = {}
    placed: list[Fact] = []
    in_place: list[Fact] = []
    for f in facts:
        edge = old.get(f.id)
        if edge is None:
            states[f.id] = "stored"
            placed.append(f)
        elif (end_names.get(edge.source_node_uuid), end_names.get(edge.target_node_uuid)) != (
            _key(f.subject), _key(f.object)
        ):
            states[f.id] = "updated"
            placed.append(f)
        elif (edge.name, edge.fact, edge.valid_at) != (f.relation, f.fact, f.valid_at) or (
            # No end date says nothing about the end: it must not bring back a fact that was
            # superseded or marked as no longer true here.
            f.invalid_at is not None and f.invalid_at != edge.invalid_at
        ) or from_elsewhere(f):
            states[f.id] = "updated"
            in_place.append(f)
        else:
            states[f.id] = "unchanged"

    names = {_key(n): n for f in reversed(placed) for n in (f.object, f.subject)}
    entities: dict[str, str] = {}
    if names:
        res = await graphiti.driver.execute_query(
            _FIND_ENTITIES, gids=gids, project_id=project_id,
            names=sorted({s for name in names.values() for s in _spellings(name)}),
        )
        for r in res.records:
            entities.setdefault(_key(r["name"]), r["uuid"])
    new_entities = [
        EntityNode(uuid=str(uuid4()), name=unicodedata.normalize("NFC", name), group_id=project_id, created_at=now)
        for key, name in names.items() if key not in entities
    ]
    entities.update({_key(n.name): n.uuid for n in new_entities})

    # Everything that can fail for a reason outside the graph happens before the first write.
    reworded = [f for f in in_place if f.fact != old[f.id].fact]
    texts = [f.fact for f in placed + reworded] + [n.name for n in new_entities]
    vectors = await _embed(graphiti, texts) if texts else {}
    for n in new_entities:
        n.name_embedding = vectors[n.name]

    def end_dates(f: Fact) -> dict:
        if f.invalid_at is None:
            return {}
        expired_at = old[f.id].expired_at if f.id in old else None
        if expired_at is None and f.invalid_at <= now + CLOCKS_APART:
            expired_at = now
        return {"invalid_at": f.invalid_at, "expired_at": expired_at}

    edges, rows, mentions = [], [], []
    for f in placed:
        edge = old.get(f.id) or EntityEdge(
            uuid=f.id, group_id=project_id, created_at=now,
            source_node_uuid="", target_node_uuid="", name="", fact="",
        )
        edges.append(edge.model_copy(update={
            "source_node_uuid": entities[_key(f.subject)],
            "target_node_uuid": entities[_key(f.object)],
            "name": f.relation,
            "fact": f.fact,
            "fact_embedding": vectors[f.fact],
            "valid_at": f.valid_at,
            "episodes": [*(x for x in edge.episodes if x != episode_id(f.id)), episode_id(f.id)],
            **end_dates(f),
        }))
    for f in in_place:
        props = {"name": f.relation, "fact": f.fact, "valid_at": f.valid_at, **end_dates(f)}
        if f.fact in vectors:
            props["fact_embedding"] = vectors[f.fact]
        rows.append({"uuid": f.id, "episode": episode_id(f.id), "props": props})

    # One episode per fact: it is where the dashboard's "where it came from" leads, deleting it
    # takes this fact and no other with it, and its mentions keep the entities alive when the
    # other episodes that named them are removed.
    changed = placed + in_place
    episodes = [
        EpisodicNode(
            uuid=episode_id(f.id),
            name=(
                f"{_from(f.source)}{username})" if f.source
                else origins.get(episode_id(f.id), {}).get("name") or f"Fact from {username}"
            ),
            group_id=old[f.id].group_id if f.id in old else project_id,
            source=EpisodeType.text,
            source_description=f"Added by developer: {username}",
            content=f.fact,
            created_at=old[f.id].created_at if f.id in old else now,
            valid_at=f.valid_at,
            entity_edges=[f.id],
        )
        for f in changed
    ]
    ends = {e.uuid: (e.source_node_uuid, e.target_node_uuid) for e in [*old.values(), *edges]}
    for ep in episodes:
        for node in dict.fromkeys(ends[ep.entity_edges[0]]):
            mentions.append(EpisodicEdge(
                uuid=str(uuid5(UUID(ep.uuid), node)), group_id=ep.group_id,
                source_node_uuid=ep.uuid, target_node_uuid=node, created_at=now,
            ))
    superseded: dict[str, datetime] = {}  # ended by the first of those that replace it
    for f in facts:
        for u in f.supersedes:
            if u != f.id:
                superseded[u] = min(f.valid_at, superseded.get(u, f.valid_at))

    expired: list[str] = []
    just_ended: list[str] = []
    if changed or superseded:
        async with graphiti.driver.transaction() as tx:
            known = {u for f in changed for u in ends[f.id]} - {n.uuid for n in new_entities}
            if known:
                gone = await tx.run(_DELETED_MEANWHILE, rows=[{"uuid": u} for u in sorted(known)])
                if gone := [r["uuid"] for r in await gone.data()]:
                    raise EntityDeleted(", ".join(gone))
            if moved := [f for f in placed if f.id in old]:
                await tx.run(_REMOVE_MOVED, rows=[
                    {"uuid": f.id, "episode": episode_id(f.id)} for f in moved
                ])
            if new_entities:
                await graphiti.nodes.entity.save_bulk(new_entities, tx=tx)
            if changed:
                await graphiti.nodes.episode.save_bulk(episodes, tx=tx)
                await graphiti.edges.episodic.save_bulk(mentions, tx=tx)
            if edges:
                await graphiti.edges.entity.save_bulk(edges, tx=tx)
            if rows:
                await tx.run(_UPDATE_EDGES, rows=rows)
            if sessions := [f for f in changed if f.session_id]:
                await tx.run(_LINK_SESSIONS, now=now, rows=[
                    {"episode": episode_id(f.id), "session": f.session_id} for f in sessions
                ])
            if superseded:
                res = await tx.run(_EXPIRE_SUPERSEDED, gids=gids, now=now, soon=now + CLOCKS_APART, rows=[
                    {"uuid": u, "at": at} for u, at in superseded.items()
                ])
                found = await res.data()
                expired = [r["uuid"] for r in found]
                just_ended = [r["uuid"] for r in found if r.get("ended")]
    # Also those that did not change: a server that died between the commit above and this
    # line has told nobody, and the client sends the same facts again until it gets an answer.
    await alog_edges(project_id, [*(f.id for f in facts), *expired])
    await forget_ended(graphiti, [u for u in expired if u not in just_ended])
    await forget_ended(graphiti, just_ended, rewrite=True)
    return [{"id": f.id, "state": states[f.id]} for f in facts]
