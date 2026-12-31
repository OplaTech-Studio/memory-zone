"""Pydantic request / response schemas."""

import unicodedata
from datetime import timezone
from typing import Annotated, Literal
from uuid import UUID

from pydantic import AfterValidator, AwareDatetime, BaseModel, Field, StringConstraints


def _composed(text: str) -> str:
    """Accents as part of their letters, as questions have them: the search compares bytes."""
    return unicodedata.normalize("NFC", text)


class AddMessageRequest(BaseModel):
    project_id: str
    # Optional, like every other agent_id here. Omitted, the episode lands on the bare
    # project group, which resolve_group_ids always includes — so a write with no agent_id
    # is still found by a read with no agent_id. Requiring it forced every caller to invent
    # a value, and an invented one that differs from the reader's returns nothing silently.
    agent_id: str | None = None
    message: Annotated[str, AfterValidator(_composed)]
    saga: Annotated[str, AfterValidator(_composed)] | None = None
    # conversation thread; maps onto a saga
    session_id: Annotated[str, AfterValidator(_composed)] | None = None
    role: str | None = None  # "user" | "assistant" | "system"
    timestamp: str | None = None  # ISO 8601; defaults to now if omitted
    # Optional caller-chosen job id (a UUID). Sending the same id again — a client retrying
    # after a timeout, or replaying its outbox — returns the existing job instead of queueing
    # the message a second time and paying for its extraction twice. The answer names the job.
    job_id: UUID | None = None


class RetrieveContextRequest(BaseModel):
    project_id: str
    agent_id: str | None = None  # scope to one agent; omit to search the whole project
    query: str
    # Held between 1 and 200: a negative one is an error in the graph, a billion a stalled server.
    num_results: Annotated[int, AfterValidator(lambda n: min(max(n, 1), 200))] = 10
    search_type: str = "edges"  # "edges" or "hybrid"
    start_date: str | None = None
    end_date: str | None = None
    # Ceiling on the assembled /memory/context block, in estimated tokens. None uses
    # CONTEXT_MAX_TOKENS; 0 removes the cap. num_results bounds how many items come back,
    # which is not the same thing: <EPISODES> prints ingested messages verbatim, so ten items
    # can be ten lines or ten thousand words. Ignored by /memory/search, which returns rows
    # rather than one string.
    max_tokens: int | None = None
    # When True and the project has a synced code checkout (repo_key == project_id),
    # /memory/context appends <CODE_CONTEXT> with hybrid code matches and 1-hop call-graph
    # signatures under the same max_tokens ceiling.
    include_code: bool = True
    tree_id: str | None = Field(default=None, pattern=r"^[a-f0-9]{32}$")
    code_limit: int = Field(default=4, ge=1, le=10)
    # /memory/context puts this many of the newest facts that still hold before those that match.
    # A session that begins has no question yet, and what is like a made-up one is often nothing.
    recent: int = Field(default=0, ge=0, le=50)


class SearchRequest(RetrieveContextRequest):
    search_type: Literal["edges", "hybrid"] = "edges"
    # Leave out facts that are no longer true, and skip the reranker, which is a model call: an
    # agent asks this at the start of a turn and cannot wait for one.
    current_only: bool = False
    # Leave out facts whose score is below this. A search by meaning always finds something.
    min_score: float | None = Field(default=None, ge=0, le=1)


class CreateKeyRequest(BaseModel):
    name: str


class InjectEntityRequest(BaseModel):
    project_id: str
    agent_id: str | None = None  # scope to one agent; omit for project-level
    name: str
    summary: str
    labels: list[str] = ["Entity"]


class InjectEdgeRequest(BaseModel):
    project_id: str
    agent_id: str | None = None  # scope to one agent; omit for project-level
    source_node_uuid: str
    target_node_uuid: str
    name: str
    fact: str


def _canonical_uuid(v: str) -> str:
    if str(UUID(v)) != v:
        raise ValueError("must be a lower-case uuid with hyphens")
    return v


# Entity names and relations are keys of Neo4j range indexes, which hold up to 8 KB.
_Name = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=2000),
    AfterValidator(_composed),
]
_Time = Annotated[AwareDatetime, AfterValidator(lambda v: v.astimezone(timezone.utc))]


class Fact(BaseModel):
    """One fact as a clean triple, with the sentence that says it."""

    # Chosen by the client and used as the uuid of the edge, letter for letter.
    id: Annotated[str, AfterValidator(_canonical_uuid)]
    subject: _Name
    relation: _Name
    object: _Name
    fact: Annotated[
        str, StringConstraints(strip_whitespace=True, min_length=1, max_length=65536),
        AfterValidator(_composed),
    ]
    valid_at: _Time
    # When it stopped being true. None says nothing: it does not revive a fact that has ended.
    invalid_at: _Time | None = None
    # Edges this fact replaces. They end at its valid_at; an id the project does not have is ignored.
    supersedes: list[str] = Field(default_factory=list, max_length=100)
    session_id: _Name | None = None
    source: _Name | None = None  # the client, such as "kode"


def _distinct_ids(facts: list[Fact]) -> list[Fact]:
    if len({f.id for f in facts}) != len(facts):
        raise ValueError("the same id twice in one request")
    return facts


class StoreFactsRequest(BaseModel):
    project_id: str
    facts: Annotated[
        list[Fact], Field(min_length=1, max_length=100), AfterValidator(_distinct_ids)
    ]


class InvalidateEdgeRequest(BaseModel):
    reason: str | None = Field(default=None, max_length=20_000)


class ProjectCreate(BaseModel):
    id: str  # group_id string
    name: str | None = None  # defaults to the id


class ProjectResponse(BaseModel):
    id: str
    name: str
    created_at: str


class ProjectCreated(ProjectResponse):
    # Random id of the server's database. A mirror that sees another one starts over from
    # /facts/snapshot.
    instance: str
    # What this server can do beyond its first version: "facts" is POST /facts,
    # "work" is /projects/{id}/work, and "notes" its items of the kind "note".
    features: list[str] = ["facts", "work", "notes"]


class ProjectUpdate(BaseModel):
    name: str


class LoginRequest(BaseModel):
    # Anybody may send this, and the name of a failed sign-in is stored and logged.
    username: str = Field(max_length=256)
    password: str = Field(max_length=4096)


class Token(BaseModel):
    access_token: str
    token_type: str
    role: str
    username: str


class APIKeyResponse(BaseModel):
    id: str
    prefix: str
    name: str
    created_at: str
    user_id: int | None = None



class KbDiffEntry(BaseModel):
    """One file the caller holds locally, by relative path and content hash."""

    path: str
    # Hex SHA-256 of the file's bytes, or None where the caller could not compute one — the
    # browser's crypto.subtle is unavailable outside a secure context. None must read as
    # "unknown", which resolves to "modified": a guess that re-uploads costs money, a guess
    # that skips loses an update silently.
    sha256: str | None = None


class KbDiffRequest(BaseModel):
    project_id: str
    files: list[KbDiffEntry]


class KbEditRequest(BaseModel):
    """Replace a document's extracted text and rebuild its memory from the new text."""

    project_id: str
    text: Annotated[str, AfterValidator(_composed)]
    title: Annotated[str, AfterValidator(_composed)] | None = None
