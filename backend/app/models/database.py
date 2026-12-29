"""SQLAlchemy database setup — engine, session factory, ORM models."""

import datetime
import logging
import os
import time

from sqlalchemy import (
    Boolean,
    Column,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    create_engine,
    event,
)
from sqlalchemy.orm import declarative_base, relationship, sessionmaker

from app.config import settings

logger = logging.getLogger(__name__)


def _make_engine():
    url = settings.database_url
    if not url.startswith("sqlite"):
        return create_engine(url, pool_pre_ping=True)
    # SQLite file next to the app (a docker volume in production). Its directory may not exist
    # on a first run, and SQLite will not create it.
    path = url.split(":///", 1)[1]
    if path and path != ":memory:":
        os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    eng = create_engine(url, connect_args={"check_same_thread": False, "timeout": 30})

    @event.listens_for(eng, "connect")
    def _pragmas(conn, _record):
        # WAL lets the dashboard read while the ingest worker writes; busy_timeout makes a
        # concurrent writer wait instead of failing with "database is locked".
        cur = conn.cursor()
        cur.execute("PRAGMA journal_mode=WAL")
        cur.execute("PRAGMA busy_timeout=30000")
        cur.execute("PRAGMA foreign_keys=ON")
        cur.close()

    return eng


def utcnow() -> datetime.datetime:
    """Naive UTC now, the form every stored timestamp here uses (datetime.utcnow is deprecated)."""
    return datetime.datetime.now(datetime.UTC).replace(tzinfo=None)


engine = _make_engine()
SessionLocal = sessionmaker(
    autocommit=False, autoflush=False, expire_on_commit=False, bind=engine
)
Base = declarative_base()


class DBProject(Base):
    """A project: its id is also the Graphiti group id its memory lives under."""

    __tablename__ = "projects"

    id = Column(String, primary_key=True, index=True)  # Graphiti group_id string
    name = Column(String, nullable=False)
    created_at = Column(DateTime, default=utcnow)
    # When this project's memory was last wiped. The worker drops any queued job produced
    # before it, so a flush is not refilled by work that was already waiting. NULL = never.
    memory_flushed_at = Column(DateTime, nullable=True)
class DBUser(Base):
    """The single admin account, seeded from ADMIN_USERNAME / ADMIN_PASSWORD at startup.

    Kept as a row (rather than checking the env directly everywhere) because API keys hang off
    it and episodes are attributed to its username.
    """

    __tablename__ = "users"

    id = Column(Integer, primary_key=True, index=True)
    username = Column(String, unique=True, index=True, nullable=False)
    hashed_password = Column(String, nullable=False)
    role = Column(String, nullable=False, default="admin")
    created_at = Column(DateTime, default=utcnow)

    # Many-to-many relationship to projects
    # One-to-many relationship to API keys
    api_keys = relationship("DBAPIKey", back_populates="user", cascade="all, delete-orphan")


class DBAPIKey(Base):
    """Stores hashed API keys for bearer-token authentication scoped to a user."""

    __tablename__ = "api_keys"

    id = Column(Integer, primary_key=True, index=True)
    hashed_key = Column(String, unique=True, index=True, nullable=False)
    prefix = Column(String, nullable=False)
    name = Column(String, nullable=False)
    created_at = Column(DateTime, default=utcnow)

    # Scoped to a user
    user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=True)
    user = relationship("DBUser", back_populates="api_keys")



class DBTokenUsage(Base):
    """Stores persistent token usage statistics that survive server restarts."""

    __tablename__ = "token_usage"

    id = Column(Integer, primary_key=True)
    input_tokens = Column(Integer, default=0, nullable=False)
    output_tokens = Column(Integer, default=0, nullable=False)


class DBProjectTokenUsage(Base):
    """Per-project LLM token usage, attributed at ingestion time. Lets a developer see their
    own project's spend while the global DBTokenUsage stays the platform-wide (admin) total."""

    __tablename__ = "project_token_usage"

    project_id = Column(String, primary_key=True, index=True)
    input_tokens = Column(Integer, default=0, nullable=False)
    output_tokens = Column(Integer, default=0, nullable=False)


class DBRetrievalStats(Base):
    """Size of the context GET /memory/context actually returned, per project.

    Exists because the figure it replaced was a guess: /admin/metrics used to assume every
    retrieval cost a flat 900 tokens, a number nobody had checked against a real call. A live
    call against a mid-size project measured ~4,400 — about 5x — so every "% saved" ever shown
    was inflated roughly fivefold, and nothing in the output said which numbers were assumed.
    That estimate has since been removed entirely rather than corrected, because the other half
    of it (what an agent *without* memory would have spent) is not observable from inside this
    process at all. What remains here is observed: calls made, and how large the blocks were.

    ``total_tokens`` is accumulated from ``len(context) // 4``, so it is an estimate of tokens
    from an exact character count — this service hands the block to the caller and never sends
    it to a model, so there is no usage field to read. ``calls`` is exact.
    """

    __tablename__ = "retrieval_stats"

    project_id = Column(String, primary_key=True, index=True)
    calls = Column(Integer, default=0, nullable=False)
    total_tokens = Column(Integer, default=0, nullable=False)


class DBQueueItem(Base):
    """One queued job (see app/services/queue.py). Deleted once the job reached a conclusion."""

    __tablename__ = "queue"

    id = Column(Integer, primary_key=True, autoincrement=True)
    topic = Column(String, nullable=False, index=True)
    payload = Column(Text, nullable=False)
    created_at = Column(DateTime, default=utcnow)
    # Copied out of the payload so the worker can pick "the oldest job of a project that is not
    # already running" in SQL, and the API can tell a retried job id is already queued.
    project_id = Column(String, nullable=True, index=True)
    job_id = Column(String, nullable=True, index=True)
    # So the worker can still take jobs that need no LLM while the quota is used up.
    kind = Column(String, nullable=True)
    # So the parts of a document can wait for the removal of its version before.
    saga = Column(String, nullable=True)
    # A job that waits for its next attempt is left alone until then. NULL = ready.
    not_before = Column(DateTime, nullable=True)

    __table_args__ = (Index("ix_queue_kind_saga", "kind", "saga"),)


class DBIngestionJob(Base):
    """What happened to one ingestion job. Written by the worker, not by the API.

    It answers ``GET /memory/jobs/{id}``: **no row means "not started yet"** while the job is
    still queued, and "unknown job" otherwise. It is also the idempotency ledger — a job whose
    row is already terminal is not run again — and it bounds a crash loop: ``attempts`` is
    incremented before the work starts, so a job that kills the process is abandoned after
    ``MAX_ATTEMPTS`` restarts instead of looping forever.
    """

    __tablename__ = "ingestion_jobs"

    id = Column(String, primary_key=True)  # uuid, minted by the API and carried in the message
    # running | retrying | waiting for quota | waiting for the model | done | failed
    status = Column(String, nullable=False, default="running")
    attempts = Column(Integer, nullable=False, default=0)
    error = Column(String, nullable=True)
    # How many parts of a split message are in the graph already, so the next attempt goes on
    # behind them instead of ingesting them twice.
    parts_done = Column(Integer, nullable=False, default=0)
    # JSON list of the uuids of the facts the job created or changed. NULL = not recorded: the
    # job extracts no facts, or it ran before this column existed.
    edges = Column(Text, nullable=True)
    group_id = Column(String, nullable=True)  # compound project:agent scope
    # The saga the job belonged to, which for a knowledge-base chunk names its document.
    saga = Column(String, nullable=True, index=True)
    created_at = Column(DateTime, default=utcnow)


class DBKbDocument(Base):
    """A document the team uploaded so the project's memory knows what the project is.

    Holds the *extracted text*, never the uploaded file. The text is what a re-chunk or a
    re-ingest needs, and keeping it here is what makes better chunking possible later without
    asking anyone to upload again; the original PDF or docx buys only "give me back the exact
    artefact" and would cost object storage, its credentials and its backups. Add that the day
    someone actually needs the artefact.

    The chunks themselves live in Neo4j as episodes under the saga ``doc__<doc_id>``. This row
    is the index: what exists, how big it was, who uploaded it and — the reason it is worth a
    table at all — ``updated_at``, so a dashboard can show which documents have gone stale.
    A wrong document nobody can see is worse than a missing one.
    """

    __tablename__ = "kb_documents"

    # Composite key: doc ids only have to be unique inside a project, and the pair is exactly
    # what every lookup here has in hand.
    # No FK to projects.id, matching project_token_usage and retrieval_stats: cleanup is
    # explicit in delete_project/flush_project_memory, which is where the graph sweep it has
    # to stay in step with also lives.
    project_id = Column(String, primary_key=True, index=True)
    doc_id = Column(String, primary_key=True)
    title = Column(String, nullable=False)
    filename = Column(String, nullable=True)
    text = Column(Text, nullable=False)
    chars = Column(Integer, nullable=False, default=0)
    chunks = Column(Integer, nullable=False, default=0)
    uploaded_by = Column(String, nullable=False)
    # SHA-256 of the *uploaded bytes*, not of the extracted text, so it identifies the file a
    # person has on disk — which is what "did this change since last time" has to compare.
    #
    # Nullable, and null carries meaning: "unknown, assume it changed". Rows written before
    # this column existed have no hash, and a hand-edited document (PUT /kb/documents/{id})
    # clears it because its text no longer corresponds to any file. Treating null as
    # "unchanged" would skip a real update and report success — the one outcome this whole
    # mechanism exists to prevent.
    source_sha256 = Column(String, nullable=True)
    # Number of chunks carried over unchanged from the previous version during an incremental
    # update, so list_documents subtracts only newly queued chunks when computing `pending`.
    reused_chunks = Column(Integer, nullable=False, default=0)
    created_at = Column(DateTime, default=utcnow)
    updated_at = Column(DateTime, default=utcnow)


class DBKbDocumentChunk(Base):
    """Per-chunk SHA-256 manifest of a Knowledge Base document for incremental re-uploads.

    Only chunks whose ``job_id`` reached ``status == 'done'`` in ``ingestion_jobs`` are eligible
    for reuse on a later edit or re-upload, guaranteeing their ``:Episodic`` node and extracted
    facts already live in Neo4j before skipping LLM extraction.
    """

    __tablename__ = "kb_document_chunks"

    project_id = Column(String, primary_key=True, index=True)
    doc_id = Column(String, primary_key=True)
    chunk_index = Column(Integer, primary_key=True)
    chunk_sha256 = Column(String, nullable=False, index=True)
    job_id = Column(String, nullable=False)


class DBProjectGroup(Base):
    """Every Graphiti group id that holds data for a project: the bare project id and each
    ``{project}__{agent}`` subgroup.

    Aggregate reads need the full list. Asking Neo4j for it meant a scan of every node in the
    graph on every search, because the question ("which distinct group ids start with this
    prefix") cannot use an index. The list only grows when something writes under a new agent
    id, so it is recorded at those writes instead and read back by primary key.
    """

    __tablename__ = "project_groups"

    project_id = Column(String, primary_key=True)
    group_id = Column(String, primary_key=True)


class DBFactChange(Base):
    """Log of facts (RELATES_TO edges) that may have changed, in commit order, with the last
    change of each.

    ``seq`` is assigned when the row is inserted, which happens after the graph write
    committed, so a client that has read every row up to ``seq`` N and asks for ``> N`` never
    misses a change. Timestamps on the edges cannot give that guarantee: an ingest job stamps
    ``created_at`` when extraction starts and commits minutes later, after other writes with
    later stamps were already read.

    A row says "re-read this edge", not what happened to it. The feed reads the edge's current
    state, so a row for a deleted edge reports a deletion, and the row before it says nothing more.
    ``edge_uuid`` NULL means the whole project was reset (flushed or deleted).
    """

    __tablename__ = "fact_changes"

    seq = Column(Integer, primary_key=True, autoincrement=True)
    project_id = Column(String, nullable=False)
    edge_uuid = Column(String, nullable=True)
    created_at = Column(DateTime, default=utcnow, nullable=False)

    __table_args__ = (Index("ix_fact_changes_project_seq", "project_id", "seq"),)


class DBWorkItem(Base):
    """Work that the machines of one user share: a conversation, a plan, the summary of a
    conversation. The server keeps it as it came and reads none of it.

    A change replaces the row, so the item gets a new ``seq`` and a client that asks for what is
    after the last ``seq`` it saw misses nothing. A deleted item stays as a row without content.
    """

    __tablename__ = "work_items"

    seq = Column(Integer, primary_key=True)
    project_id = Column(String, nullable=False)
    kind = Column(String, nullable=False)
    item_id = Column(String, nullable=False)
    title = Column(String, nullable=False, default="")
    meta = Column(Text, nullable=False, default="{}")  # JSON of the client
    content = Column(Text, nullable=False, default="")
    deleted = Column(Boolean, nullable=False, default=False)
    updated_at = Column(DateTime, default=utcnow, nullable=False)

    __table_args__ = (
        UniqueConstraint("project_id", "kind", "item_id"),
        Index("ix_work_items_project_seq", "project_id", "seq"),
        # Without it SQLite gives the number of a deleted last row to the next one.
        {"sqlite_autoincrement": True},
    )


class DBSchemaMark(Base):
    """What has happened once and for all: maintenance steps that already ran (for example the
    project_groups backfill), a default key that was revoked, a session that was signed out, an
    address that somebody has signed in from."""

    __tablename__ = "schema_marks"

    name = Column(String, primary_key=True)
    done_at = Column(DateTime, default=utcnow, nullable=False)


class DBInstance(Base):
    """Which database this is: one row with a random id, made once. A client that mirrors facts
    keeps a position in this database's change log; when the id behind an address changes, the
    position means nothing any more and the client reads the snapshot again."""

    __tablename__ = "instance"

    key = Column(Integer, primary_key=True)  # always 1
    id = Column(String, nullable=False)


def instance_id() -> str:
    from uuid import uuid4

    from sqlalchemy.exc import IntegrityError

    db = SessionLocal()
    try:
        row = db.get(DBInstance, 1)
        if row is None:
            db.add(DBInstance(key=1, id=str(uuid4())))
            try:
                db.commit()
            except IntegrityError:
                db.rollback()  # another request made it first
            row = db.get(DBInstance, 1)
        return row.id
    finally:
        db.close()


# The two logs that clients follow by ``seq``, each with the column that keeps where it ended when
# the service was started, in a row of no project.
_FOLLOWED = ((DBFactChange, "edge_uuid", {}), (DBWorkItem, "item_id", {"kind": ""}))


def number_anew() -> None:
    """Have each start go on with numbers that no database before it has given.

    A backup has a shorter log. A restored one went on from its end and gave the numbers again that
    a client had read already, so the client never heard of what they stand for now. The time in
    milliseconds is beyond all of them, as nothing is written a thousand times a second."""
    if engine.dialect.name != "sqlite":  # another one counts in a sequence of its own
        return
    db = SessionLocal()
    try:
        for log, note, more in _FOLLOWED:
            last = db.query(log).order_by(log.seq.desc()).first()
            seq = end = last.seq if last else 0
            if last and not last.project_id:  # nothing was written since the start before
                end = int(getattr(last, note))
                db.delete(last)
                db.flush()
            now = int(time.time() * 1000)
            db.add(log(seq=max(now, seq + 1), project_id="", **{note: str(end)}, **more))
        db.commit()
    finally:
        db.close()


def end_before(log, after: int) -> int | None:
    """Where ``log`` ended before a start that came later than ``after``, if ``after`` is beyond that
    end: then a database gave it that a backup has replaced, and the client has to start over."""
    note = next(n for followed, n, _ in _FOLLOWED if followed is log)
    db = SessionLocal()
    try:
        end = (
            db.query(getattr(log, note)).filter(log.project_id == "", log.seq > after)
            .order_by(log.seq).limit(1).scalar()
        )
        return int(end) if end is not None and int(end) < after else None
    finally:
        db.close()


class DBLoginAttempt(Base):
    """One failed /auth/login, for the rate limiter. Only failures are stored, and a
    successful login deletes the caller's rows."""

    __tablename__ = "login_attempts"

    id = Column(Integer, primary_key=True)
    ip = Column(String, nullable=False)
    username = Column(String, nullable=False)
    created_at = Column(DateTime, default=utcnow, nullable=False)

    __table_args__ = (
        Index("ix_login_attempts_bucket", "ip", "username", "created_at"),
    )


class DBCodeFile(Base):
    """One file of one checkout in the remote code index: the manifest kode's root hash is
    compared against. Keyed by (repo_key, tree_id, rel_path); tree_id is a random id kode keeps
    per checkout, so two checkouts of a repo never overwrite each other.

    ``embedding_model``/``embedding_dim`` record what every chunk of the file was embedded with
    ("" / 0 = not all chunks have a vector). A file that does not match the server's current
    embedder reports as not in sync, so kode pushes it again and it is re-embedded.

    A rebuildable cache: kode reconciles it from its own index. Separate from Graphiti's
    group_id so memory flushes never erase code chunks.
    """

    __tablename__ = "code_files"

    repo_key = Column(String, primary_key=True)
    tree_id = Column(String, primary_key=True)
    rel_path = Column(String, primary_key=True)
    sha256 = Column(String, nullable=False)
    language = Column(String, nullable=False, default="")
    chunk_count = Column(Integer, nullable=False, default=0)
    embedding_model = Column(String, nullable=False, default="")
    embedding_dim = Column(Integer, nullable=False, default=0)
    updated_at = Column(DateTime, default=utcnow, nullable=False)


class DBCodeTree(Base):
    """Cached summary of one checkout's manifest, so the hot path (every kode search syncs
    first) is a primary-key read instead of loading and hashing the whole manifest.

    Recomputed only when a sync changed the manifest. ``pending_files`` counts files without a
    current embedding and is valid for (``pending_model``, ``pending_dim``); a different
    embedder configuration triggers a recount. No row = empty checkout.
    """

    __tablename__ = "code_trees"

    repo_key = Column(String, primary_key=True)
    tree_id = Column(String, primary_key=True)
    root_hash = Column(String, nullable=False, default="")
    file_count = Column(Integer, nullable=False, default=0)
    chunk_total = Column(Integer, nullable=False, default=0)
    pending_files = Column(Integer, nullable=False, default=0)
    pending_model = Column(String, nullable=False, default="")
    pending_dim = Column(Integer, nullable=False, default=0)
    # Version of the code graph derivation the checkout's :CALLS/:IMPLEMENTS edges were last
    # fully built with; 0 while a relink is running or after one failed (see code_index).
    graph_version = Column(Integer, nullable=False, default=0)
    updated_at = Column(DateTime, default=utcnow, nullable=False)


def init_db() -> None:
    """Create missing tables, then add columns that later versions introduced.

    ``create_all`` only creates tables that do not exist, so a column added to an existing
    table needs an ``ALTER TABLE`` here. Every step is additive and checks first, so running
    it on every start is safe. A SQLite file is copied aside before the first change.
    """
    _drop_old_code_tables()
    Base.metadata.create_all(bind=engine)
    _add_job_columns()
    _add_kb_document_columns()
    _add_code_tree_columns()
    number_anew()


def _backup_sqlite(reason: str) -> None:
    url = settings.database_url
    if not url.startswith("sqlite:///"):
        return
    path = url.split(":///", 1)[1]
    if not path or path == ":memory:" or not os.path.exists(path):
        return
    import sqlite3

    stamp = utcnow().strftime("%Y%m%d%H%M%S")
    target = f"{path}.bak-{stamp}"
    if os.path.exists(target):  # from before an earlier change of this start
        return
    # The online backup API copies a consistent snapshot even with WAL and open connections,
    # unlike copying the file, which can capture a half-written page.
    src = sqlite3.connect(path)
    try:
        dst = sqlite3.connect(target)
        try:
            src.backup(dst)
        finally:
            dst.close()
    finally:
        src.close()
    logger.info("Backed up %s to %s before %s", path, target, reason)


def _add_job_columns() -> None:
    """Columns the queue and its ledger gained after their first version."""
    import json

    from sqlalchemy import inspect, text

    wanted = {
        "queue": {
            "project_id": "VARCHAR", "job_id": "VARCHAR", "kind": "VARCHAR",
            "not_before": "DATETIME", "saga": "VARCHAR",
        },
        "ingestion_jobs": {"parts_done": "INTEGER NOT NULL DEFAULT 0", "edges": "TEXT"},
        "projects": {"memory_flushed_at": "DATETIME"},
        "kb_documents": {"source_sha256": "VARCHAR"},
    }
    insp = inspect(engine)
    missing = [
        (table, col, ddl)
        for table, cols in wanted.items()
        for col, ddl in cols.items()
        if col not in {c["name"] for c in insp.get_columns(table)}
    ]
    if not missing:
        with engine.begin() as conn:  # queued by an older version that ran again in between
            conn.execute(text(
                "UPDATE queue SET saga = json_extract(payload, '$.saga') "
                "WHERE saga IS NULL AND json_valid(payload)"
            ))
        return
    names = [f"{table}.{col}" for table, col, _ in missing]
    _backup_sqlite(f"adding {names}")
    with engine.begin() as conn:
        for table, col, ddl in missing:
            conn.execute(text(f"ALTER TABLE {table} ADD COLUMN {col} {ddl}"))
        # Rows queued by the previous version carry the values only inside the payload.
        rows = conn.execute(text("SELECT id, payload FROM queue")).fetchall()
        for row_id, payload in rows:
            try:
                body = json.loads(payload)
            except ValueError:
                continue
            conn.execute(
                text("UPDATE queue SET project_id = :p, job_id = :j, kind = :k, saga = :s WHERE id = :i"),
                {"p": body.get("project_id"), "j": body.get("job_id"), "k": body.get("kind"),
                 "s": body.get("saga"), "i": row_id},
            )
        conn.execute(text("CREATE INDEX IF NOT EXISTS ix_queue_project_id ON queue (project_id)"))
        conn.execute(text("CREATE INDEX IF NOT EXISTS ix_queue_job_id ON queue (job_id)"))
        conn.execute(text("CREATE INDEX IF NOT EXISTS ix_queue_kind_saga ON queue (kind, saga)"))
    logger.info("Added columns %s", names)


def _add_kb_document_columns() -> None:
    from sqlalchemy import inspect, text

    insp = inspect(engine)
    if "kb_documents" not in set(insp.get_table_names()):
        return
    have = {c["name"] for c in insp.get_columns("kb_documents")}
    if "reused_chunks" in have:
        return
    _backup_sqlite("adding kb_documents.reused_chunks")
    with engine.begin() as conn:
        conn.execute(
            text("ALTER TABLE kb_documents ADD COLUMN reused_chunks INTEGER NOT NULL DEFAULT 0")
        )
    logger.info("Added kb_documents.reused_chunks column")


def _add_code_tree_columns() -> None:
    """``code_trees.graph_version``: existing checkouts start at 0, so their next changing sync
    rebuilds the code graph from the chunks already stored."""
    from sqlalchemy import inspect, text

    if "graph_version" in {c["name"] for c in inspect(engine).get_columns("code_trees")}:
        return
    _backup_sqlite("adding code_trees.graph_version")
    with engine.begin() as conn:
        conn.execute(
            text("ALTER TABLE code_trees ADD COLUMN graph_version INTEGER NOT NULL DEFAULT 0")
        )
    logger.info("Added code_trees.graph_version column")


def _drop_old_code_tables() -> None:
    """Drop the code index tables of the first version (keyed by repo_key alone, with a JSON
    vector cache table) so create_all builds the per-checkout ones.

    Dropped rather than migrated: they are a cache kode rebuilds — the next sync reports not in
    sync, kode's diff re-uploads, and embeddings are reused from the chunks still in Neo4j where
    they match. The file is backed up first all the same.
    """
    from sqlalchemy import inspect, text

    insp = inspect(engine)
    tables = set(insp.get_table_names())
    old_files = "code_files" in tables and "tree_id" not in {
        c["name"] for c in insp.get_columns("code_files")
    }
    if not old_files and "code_embeddings" not in tables:
        return
    _backup_sqlite("dropping the pre-tree_id code index tables")
    with engine.begin() as conn:
        conn.execute(text("DROP TABLE IF EXISTS code_embeddings"))
        if old_files:
            conn.execute(text("DROP TABLE code_files"))
    logger.info("Dropped the old code index tables; kode re-syncs them")
