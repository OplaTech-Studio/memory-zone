"""Self-check for knowledge-base documents. Run with: python -m app.test_kb

What this pins, in the order the failures actually cost something:

1. **A re-upload replaces, it does not accumulate.** The removal must be published before the
   new chunks and share their partition key, so it is consumed first. Get that backwards and the
   graph holds both versions of the document, the old one keeps asserting what it used to say,
   and nothing reports a contradiction — the failure is silent and permanent.

2. **A chunk is self-contained.** Every chunk carries its document title and heading path,
   because ingestion passes ``previous_episode_uuids=[]`` — nothing else ever tells the
   extractor, or a later reader, which document a stray sentence came from.

3. **A PDF with no text layer is refused loudly.** A scan extracts to "", and ingesting that
   would create a document row, a saga and zero facts while answering 200. The team would
   believe their handbook is in memory and get nothing back from it, forever.

4. **What belongs to a version is not told by the clock.** It can be set back between an upload and
   its jobs, and the failed ones were then not seen, nor tried again.

5. **The removal is queued first, and the chunks wait for it.** That they also do when it has to
   be tried again is what app.test_queue pins. It still carries the time of the upload, for a
   server that is set back to an older version, where the chunks do not wait: without it, that
   one would delete part of the upload that just replaced the document.

6. **A document is project-level.** Chunks must be queued with ``agent_id=None`` or only one
   agent can read the document, with nothing logged.

Stubs the upload file and the broker, and uses SQLite: no Kafka, Postgres, Neo4j or LLM.
"""

import asyncio
import hashlib
import io
import os
import tempfile

os.environ.setdefault("NEO4J_PASSWORD", "x")
os.environ.setdefault("ADMIN_PASSWORD", "x")
os.environ.setdefault("JWT_SECRET_KEY", "t" * 32)
os.environ["DATABASE_URL"] = f"sqlite:///{os.path.join(tempfile.mkdtemp(), 'kb.db')}"

from fastapi import HTTPException  # noqa: E402

from app.models.database import (  # noqa: E402
    Base,
    DBIngestionJob,
    DBKbDocument,
    DBProject,
    DBQueueItem,
    DBUser,
    SessionLocal,
    engine,
)
from app.routes import memory as memory_routes  # noqa: E402
from app.routes.memory import (  # noqa: E402
    delete_document,
    get_document,
    list_documents,
    reingest_document,
    upload_document,
)
from app.config import settings  # noqa: E402
from app.models.schemas import KbEditRequest  # noqa: E402
from app.services.kb import chunk, parse_document, saga_for, slugify  # noqa: E402

# Everything the routes tried to publish, in order. Standing in for the broker: what matters
# here is which messages were produced and in what order, not that a broker accepted them.
published: list[dict] = []


async def _fake_publish(payload, _db=None):
    published.append(dict(payload))


memory_routes.publish = _fake_publish

PID = "proj-kb"


class _Upload:
    """The two attributes upload_document reads off a starlette UploadFile."""

    def __init__(self, filename: str, data: bytes) -> None:
        self.filename = filename
        self.file = io.BytesIO(data)


def _fresh_db():
    published.clear()
    Base.metadata.drop_all(bind=engine)
    Base.metadata.create_all(bind=engine)
    db = SessionLocal()
    user = DBUser(username="alice", hashed_password="x", role="admin")
    project = DBProject(id=PID, name="KB")
    db.add_all([user, project])
    db.commit()
    return db, user


def _queued(_db=None):
    """Messages in the order they were published — which, sharing a partition key, is the order
    they are consumed in."""
    return published


def test_chunking_is_self_contained():
    text = "# Auth\n\nWe use Keycloak.\n\n## Tokens\n\nRotate every 90 days."
    chunks = chunk(text, "Handbook")
    assert len(chunks) == 2, chunks
    assert chunks[0].startswith("[Handbook > Auth]"), chunks[0]
    # The heading path, not just the nearest heading: "Rotate every 90 days" is meaningless
    # without knowing it is about auth tokens.
    assert chunks[1].startswith("[Handbook > Auth > Tokens]"), chunks[1]
    assert "Rotate every 90 days." in chunks[1]

    # A paragraph larger than the whole budget is split, never dropped. PDF extraction can
    # return a whole page as one paragraph, and dropping it loses a page with no error.
    big = chunk("x" * 5000, "Doc", max_chars=1000)
    assert len(big) == 5, len(big)
    assert sum(c.count("x") for c in big) == 5000

    # In a text without spaces no letter is cut in two, nor a flag or the box around a number.
    for whole in ("\U0001f1fb\U0001f1f3", "1\ufe0f\u20e3", "e\u0301", "\U0001f469\u200d\U0001f4bb"):
        for before in range(94, 101):
            parts = chunk("x" * before + whole + "y" * 50, "Doc", max_chars=100)
            assert sum(whole in part for part in parts) == 1, (whole, before, parts)

    assert chunk("", "Doc") == []
    print("ok: chunking carries the heading path and never drops text")


def test_parse_rejects_what_it_cannot_read():
    assert parse_document("notes.md", b"# Hi") == "# Hi"
    assert parse_document("notes.txt", "café".encode()) == "café"

    for name in ("archive.zip", "noext"):
        try:
            parse_document(name, b"...")
            raise AssertionError(f"{name} should not have parsed")
        except ValueError as e:
            assert "Supported" in str(e), e

    # A scanned PDF: a real, valid PDF whose pages carry no text layer.
    try:
        from pypdf import PdfWriter
    except ImportError:
        print("skip: pypdf not installed, cannot check the scanned-PDF refusal")
    else:
        writer = PdfWriter()
        writer.add_blank_page(width=200, height=200)
        buf = io.BytesIO()
        writer.write(buf)
        try:
            parse_document("scan.pdf", buf.getvalue())
            raise AssertionError("a PDF with no text layer must not parse to nothing")
        except ValueError as e:
            assert "OCR" in str(e), e
        print("ok: a PDF with no text layer is refused by name, not ingested as emptiness")

        # The dashboard shows this text as it is, so it is no place for the name of an exception.
        try:
            parse_document("cut-off.pdf", b"%PDF-1.7 nothing more")
            raise AssertionError("a PDF that is cut off must not parse")
        except ValueError as e:
            assert "damaged or incomplete" in str(e) and "Error" not in str(e), e
    print("ok: unparseable uploads are refused with a reason")


def test_upload_then_reupload_replaces():
    db, user = _fresh_db()

    result = asyncio.run(upload_document(
        project_id=PID,
        file=_Upload("Team Handbook.md", b"# Auth\n\nWe use Keycloak.\n\n## Tokens\n\n90 days."),
        doc_id=None,
        title=None,
        force=False,
        api_user=user,
        db=db,
    ))
    doc_id = result["doc_id"]
    assert doc_id == slugify("Team Handbook.md") == "Team-Handbook", doc_id
    assert result["replaced"] is False
    assert result["chunks"] == 2

    rows = _queued()
    assert [r["kind"] for r in rows] == ["ingest", "ingest"], [r["kind"] for r in rows]
    assert all(r["saga"] == saga_for(doc_id) for r in rows)
    # Project-level, or only one agent can read the document.
    assert all(r["agent_id"] is None for r in rows)
    assert all(r["role"] is None for r in rows)
    assert db.query(DBKbDocument).count() == 1

    # Re-upload the same document, changed.
    again = asyncio.run(upload_document(
        project_id=PID,
        file=_Upload("Team Handbook.md", b"# Auth\n\nWe use SSO now."),
        doc_id=None,
        title=None,
        force=False,
        api_user=user,
        db=db,
    ))
    assert again["replaced"] is True
    assert again["chunks"] == 1

    rows = _queued()
    kinds = [r["kind"] for r in rows]
    # The removal must be published ahead of the new chunk. All four share a partition key, so
    # publish order is consume order — and that is what keeps both versions from coexisting.
    assert kinds == ["ingest", "ingest", "kb_delete", "ingest"], kinds
    assert rows[2]["saga"] == saga_for(doc_id)
    # A server that is set back to an older version lets the chunks pass a removal that failed,
    # and then this keeps it from touching them.
    delete_msg = rows[2]
    assert delete_msg["reference_time"] is not None, "the removal carries no cutoff"
    # Every project's messages share one key, or the ordering above is not guaranteed at all.
    assert len({r["project_id"] for r in rows}) == 1
    # Still one index row, now carrying the new text — not a second document.
    assert db.query(DBKbDocument).count() == 1
    stored = db.query(DBKbDocument).first()
    assert "SSO now" in stored.text and "Keycloak" not in stored.text

    listed = list_documents(project_id=PID, api_user=user, db=db)["documents"]
    assert len(listed) == 1 and listed[0]["doc_id"] == doc_id
    # `pending` is chunks-minus-finished, not a queue count: the topic cannot be asked what it
    # still holds. Nothing has finished, and the current version is one chunk.
    assert listed[0]["pending"] == 1 and listed[0]["failed"] == 0, listed[0]

    assert listed[0]["waiting"] is None, listed[0]

    # A wait for the model may last for hours, and the dashboard says what it is for.
    job = DBIngestionJob(id="x1", status="waiting for quota", saga=saga_for(doc_id), group_id=PID)
    db.add(job)
    db.commit()
    listed = list_documents(project_id=PID, api_user=user, db=db)["documents"]
    assert listed[0]["pending"] == 1 and listed[0]["waiting"] == "waiting for quota", listed[0]

    # Once terminal rows exist, `failed` is exact and `pending` shrinks to match. This is the
    # only progress signal left, so it has to be right.
    job.status = "failed"
    db.commit()
    listed = list_documents(project_id=PID, api_user=user, db=db)["documents"]
    assert listed[0]["failed"] == 1 and listed[0]["pending"] == 0, listed[0]

    db.close()
    print("ok: re-upload replaces in place, with removal queued ahead of the new chunks")


def test_folder_upload_keeps_two_same_named_files_apart():
    """The bug a folder upload introduces, and the reason slugify keeps the path.

    A folder of documentation almost always holds more than one README.md — one per
    subdirectory. On the basename alone every one of them slugifies to "README", so the second
    upload is byte-for-byte the request that means *replace the first*: the previous version is
    swept from the graph, one kb_documents row survives, and both the API and the listing
    report success. Nothing distinguishes it from an intentional re-upload, so nobody finds out
    until someone asks memory about the missing document.
    """
    db, user = _fresh_db()

    for path in ("api/README.md", "db/README.md"):
        result = asyncio.run(upload_document(
            project_id=PID,
            file=_Upload(path, b"# Title\n\nSome content for this one."),
            doc_id=None,
            title=None,
            force=False,
            api_user=user,
            db=db,
        ))
        # Never a replace: these are two different files that merely share a basename.
        assert result["replaced"] is False, f"{path} replaced an unrelated document"

    assert db.query(DBKbDocument).count() == 2, "two documents collapsed into one"
    ids = sorted(d.doc_id for d in db.query(DBKbDocument).all())
    assert ids == ["api-README", "db-README"], ids
    # Distinct sagas, or the second upload's kb_delete would sweep the first one's episodes.
    assert len({saga_for(i) for i in ids}) == 2

    # A dot in a *directory* is not an extension. Splitting the whole path on the last dot
    # would cut "v1.2/setup.md" at the version number and produce "v1".
    assert slugify("v1.2/setup.md") == "v1-2-setup", slugify("v1.2/setup.md")
    # A plain filename is unchanged, which is what keeps existing documents addressable.
    assert slugify("Team Handbook.md") == "Team-Handbook"
    assert slugify("docs\\api\\guide.md") == "docs-api-guide"
    print("ok: two files sharing a basename stay two documents")


def test_progress_is_scoped_to_this_project_and_this_version():
    """`pending`/`failed` must describe this document, not a namesake or a previous upload.

    Both failures are silent and both mislead in the direction that matters. A saga is only
    "doc__<doc_id>" and a doc id is unique per project, so two teams that each upload a
    "handbook" share the string. And a re-upload keeps the saga, so the previous version's
    terminal rows outlive it — with a smaller new version they can outnumber `chunks` and drive
    `pending` to 0 while the new chunk is still in flight.
    """
    db, user = _fresh_db()
    other = DBProject(id="proj-b", name="B")
    db.add(other)
    db.commit()

    asyncio.run(upload_document(
        project_id=PID, file=_Upload("handbook.md", b"# A\n\nfirst"),
        doc_id=None, title=None, api_user=user, db=db,
    ))
    asyncio.run(upload_document(
        project_id="proj-b", file=_Upload("handbook.md", b"# A\n\nfirst"),
        doc_id=None, title=None, api_user=user, db=db,
    ))
    saga = saga_for("handbook")

    # proj-b's chunk fails. proj-a shares the saga string and must not inherit it.
    db.add(DBIngestionJob(id="b1", status="failed", saga=saga, group_id="proj-b"))
    db.commit()
    a = list_documents(project_id=PID, api_user=user, db=db)["documents"][0]
    b = list_documents(project_id="proj-b", api_user=user, db=db)["documents"][0]
    assert a["failed"] == 0, f"another project's failure was counted here: {a}"
    assert b["failed"] == 1, b

    # Now re-upload proj-a's document, and let the *old* version's job be marked done.
    db.add(DBIngestionJob(id="a-old", status="done", saga=saga, group_id=PID))
    db.commit()
    asyncio.run(upload_document(
        project_id=PID, file=_Upload("handbook.md", b"# A\n\nsecond version"),
        doc_id=None, title=None, api_user=user, db=db,
    ))
    a = list_documents(project_id=PID, api_user=user, db=db)["documents"][0]
    assert a["chunks"] == 1, a
    # The old version's completed job must not make the new one look finished.
    assert a["pending"] == 1, f"a previous version's jobs were counted as this one's: {a}"
    db.close()
    print("ok: progress counts are scoped to this project and this version of the document")


def test_a_failed_publish_leaves_a_recoverable_document():
    """If publishing dies part-way, prefer the orphan that can be cleaned up.

    Chunks already acked are on the topic and will be ingested whatever happens next. If the
    index row is only committed after every chunk is published, that content lands in the graph
    with no row behind it: invisible in the listing, and DELETE /kb/documents 404s on it. There
    is then no way to remove it through the API at all. Committing the row first inverts that
    into a document whose chunks are incomplete — which shows up as pending and which a
    re-upload repairs, because the removal it publishes sweeps the saga first.
    """
    db, user = _fresh_db()
    original = memory_routes.publish
    calls = {"n": 0}

    async def fail_on_second(payload, _db=None):
        calls["n"] += 1
        if calls["n"] == 2:
            raise RuntimeError("broker went away mid-upload")
        published.append(dict(payload))

    memory_routes.publish = fail_on_second
    try:
        body = b"# A\n\none\n\n# B\n\ntwo\n\n# C\n\nthree"
        try:
            asyncio.run(upload_document(
                project_id=PID, file=_Upload("spec.md", body),
                doc_id=None, title=None, api_user=user, db=db,
            ))
            raise AssertionError("a failed publish should have propagated")
        except RuntimeError:
            pass
    finally:
        memory_routes.publish = original

    listed = list_documents(project_id=PID, api_user=user, db=db)["documents"]
    assert len(listed) == 1, "the half-published document is invisible and cannot be deleted"
    assert listed[0]["pending"] == 3, listed[0]
    # And it can actually be removed, which is the whole point of preferring this orphan.
    result = asyncio.run(delete_document(doc_id="spec", project_id=PID, api_user=user, db=db))
    assert result["doc_id"] == "spec"
    assert db.query(DBKbDocument).count() == 0
    db.close()
    print("ok: a broker failure mid-upload leaves a document that can still be deleted")


class _FakeEdge:
    def __init__(self, uuid, fact, episodes, group_id="proj-kb"):
        self.uuid, self.fact, self.episodes, self.group_id = uuid, fact, episodes, group_id
        self.name = "MENTIONS"
        self.valid_at = self.invalid_at = None


class _FakeGraphiti:
    """Enough of graphiti to answer the document detail query."""

    def __init__(self, uuids, edges, summary="A short summary of the handbook.", fail=False):
        self._fail = fail
        outer = self

        class _Driver:
            async def execute_query(self, query, **params):
                if outer._fail:
                    raise RuntimeError("graph is down")

                class _R:
                    records = [{"summary": summary, "uuids": uuids}]

                return _R()

        class _Entity:
            async def get_by_group_ids(self, gids):
                return edges

        self.driver = _Driver()
        self.edges = type("E", (), {"entity": _Entity()})()


def test_document_detail_shows_text_and_only_its_own_facts():
    """What went in, and what the graph made of it — scoped to this document.

    A fact from a different document, or from a conversation, must not appear here. The whole
    point of the view is judging whether *this* upload was understood, and padding it with
    facts from elsewhere makes it useless for that.
    """
    db, user = _fresh_db()
    asyncio.run(upload_document(
        project_id=PID, file=_Upload("handbook.md", b"# Auth\n\nRotate keys every 90 days."),
        doc_id=None, title=None, api_user=user, db=db,
    ))
    mine = _FakeEdge("e1", "Keys are rotated every 90 days.", ["ep-1"])
    other_doc = _FakeEdge("e2", "From a different document entirely.", ["ep-9"])
    conversation = _FakeEdge("e3", "Something someone said in chat.", [])
    graphiti = _FakeGraphiti(uuids=["ep-1"], edges=[mine, other_doc, conversation])

    out = asyncio.run(get_document(
        doc_id="handbook", project_id=PID, graphiti=graphiti, api_user=user,
    ))
    assert out["document"]["title"] == "handbook.md"
    # The extracted text, readable back — it is stored at upload and was previously unreachable.
    assert "Rotate keys every 90 days." in out["document"]["text"]
    assert out["summary"] == "A short summary of the handbook."
    assert [f["uuid"] for f in out["facts"]] == ["e1"], out["facts"]

    try:
        asyncio.run(get_document(doc_id="nope", project_id=PID, graphiti=graphiti, api_user=user))
        raise AssertionError("an unknown document must 404")
    except HTTPException as e:
        assert e.status_code == 404, e.status_code
    db.close()
    print("ok: document detail returns its own text, summary and only its own facts")


def test_document_detail_survives_a_dead_graph():
    """Neo4j being down must not hide the document.

    The text lives in PostgreSQL and is the half that always works. Returning 500 because the
    graph half failed would take away the one thing still available — and "the graph is down"
    and "this upload is still in flight" reach this code by the same path.
    """
    db, user = _fresh_db()
    asyncio.run(upload_document(
        project_id=PID, file=_Upload("runbook.md", b"# On call\n\nPage the owner."),
        doc_id=None, title=None, api_user=user, db=db,
    ))
    out = asyncio.run(get_document(
        doc_id="runbook", project_id=PID,
        graphiti=_FakeGraphiti(uuids=[], edges=[], fail=True), api_user=user,
    ))
    assert "Page the owner." in out["document"]["text"]
    assert out["facts"] == [] and out["summary"] is None
    db.close()
    print("ok: the text still comes back when the graph cannot be read")


def test_oversized_document_is_refused():
    db, user = _fresh_db()
    from app.config import settings

    original = settings.kb_max_chunks
    settings.kb_max_chunks = 2
    try:
        body = "\n\n".join(f"# H{i}\n\npara {i}" for i in range(5)).encode()
        try:
            asyncio.run(upload_document(
                project_id=PID, file=_Upload("big.md", body), doc_id=None, title=None,
                api_user=user, db=db,
            ))
            raise AssertionError("a document over kb_max_chunks must be refused")
        except HTTPException as e:
            assert e.status_code == 413, e.status_code
            assert "5 chunks" in e.detail, e.detail
        # Refused means nothing published and nothing stored — a half-accepted document would
        # show in the index while only part of it reached the topic.
        assert _queued() == [] and db.query(DBKbDocument).count() == 0
    finally:
        settings.kb_max_chunks = original
    db.close()
    print("ok: a document too large for the shared worker is refused whole")


def test_delete_queues_the_graph_sweep():
    db, user = _fresh_db()
    asyncio.run(upload_document(
        project_id=PID, file=_Upload("runbook.md", b"# On call\n\nPage the owner."),
        doc_id=None, title=None, api_user=user, db=db,
    ))
    result = asyncio.run(delete_document(doc_id="runbook", project_id=PID, api_user=user, db=db))
    assert result["doc_id"] == "runbook"
    assert db.query(DBKbDocument).count() == 0
    assert [r["kind"] for r in _queued()][-1] == "kb_delete"

    # The parts that still wait go with it, and with them the text: nobody is told that a job of a
    # document that is gone is pending. The removal stays, and so does what belongs to others.
    from app.routes.memory import get_ingestion_job
    from app.services import queue

    memory_routes.publish = queue.publish
    try:
        for project, name in ((PID, "a.md"), (PID, "b.md"), ("proj-b", "a.md")):
            if db.get(DBProject, project) is None:
                db.add(DBProject(id=project, name=project))
                db.commit()
            out = asyncio.run(upload_document(
                project_id=project, file=_Upload(name, b"# A\n\none\n\n# B\n\ntwo"),
                doc_id=None, title=None, force=False, api_user=user, db=db,
            ))
            if (project, name) == (PID, "a.md"):
                jobs = out["job_ids"]
        db.add(DBIngestionJob(id=jobs[0], status="waiting for quota", group_id=PID, saga=saga_for("a")))
        db.commit()
        asyncio.run(delete_document(doc_id="a", project_id=PID, api_user=user, db=db))
        left = [(r.project_id, r.kind, r.saga) for r in db.query(DBQueueItem).order_by(DBQueueItem.id)]
        assert left == [(PID, "ingest", saga_for("b"))] * 2 + [("proj-b", "ingest", saga_for("a"))] * 2 + [
            (PID, "kb_delete", saga_for("a"))], left
        for job in jobs:
            try:
                get_ingestion_job(job_id=job, api_user=user, db=db)
                raise AssertionError("a job of a deleted document is still told as under way")
            except HTTPException as e:
                assert e.status_code == 404, e.status_code
    finally:
        memory_routes.publish = _fake_publish

    try:
        asyncio.run(delete_document(doc_id="nope", project_id=PID, api_user=user, db=db))
        raise AssertionError("deleting a document that does not exist must 404")
    except HTTPException as e:
        assert e.status_code == 404, e.status_code
    db.close()
    print("ok: delete removes the index row and queues the graph sweep")


def test_a_clock_that_is_set_back_hides_no_job():
    import datetime
    from types import SimpleNamespace

    from app import worker
    from app.models import database
    from app.services.queue import decode, encode

    db, user = _fresh_db()
    body = b"# A\n\none\n\n# B\n\ntwo"
    kw = dict(project_id=PID, doc_id=None, title=None, force=False, api_user=user, db=db)

    def run(messages, *outcomes):
        for message, outcome in zip([decode(encode(m)) for m in messages], outcomes, strict=True):
            assert worker._claim(message) == (True, 1)
            worker._finish(message["job_id"], outcome)

    def shown() -> tuple[int, int]:
        row = list_documents(project_id=PID, api_user=user, db=db)["documents"][0]
        return row["pending"], row["failed"]

    try:
        asyncio.run(upload_document(file=_Upload("a.md", body), **kw))
        an_hour_ago = lambda tz: datetime.datetime.now(tz) - datetime.timedelta(hours=1)  # noqa: E731
        database.datetime = SimpleNamespace(UTC=datetime.UTC, datetime=SimpleNamespace(now=an_hour_ago))
        run(published, "done", "failed")
        assert shown() == (0, 1), shown()
        published.clear()
        again = asyncio.run(upload_document(file=_Upload("a.md", body), **kw))
        assert again["status"] == "success", f"a part failed, and nothing is tried again: {again}"
        # One part is kept. What the version before left behind does not count for this one.
        assert shown() == (1, 0), shown()
        run(published, "failed", "done")
        assert shown() == (0, 1), f"the removal failed: {shown()}"
    finally:
        database.datetime = datetime
    db.close()
    print("ok: a clock that is set back hides no job of a document, and counts no older one")


def test_listing_reads_what_it_shows():
    """The dashboard asks for the list every few seconds while something is under way. That does not
    read the text of the documents, nor all jobs that the server ever had."""
    from sqlalchemy import event

    from app.models.schemas import KbDiffEntry, KbDiffRequest
    from app.routes.memory import diff_documents

    db, user = _fresh_db()
    asyncio.run(upload_document(project_id=PID, file=_Upload("a_b.md", b"# A\n\none"),
                                doc_id=None, title=None, force=False, api_user=user, db=db))
    db.expunge_all()
    asked = []
    note = lambda _c, _cur, statement, params, *_: asked.append((statement, params))  # noqa: E731
    event.listen(engine, "before_cursor_execute", note)
    try:
        assert list_documents(project_id=PID, api_user=user, db=db)["documents"][0]["chars"] == 8
        diff_documents(KbDiffRequest(project_id=PID, files=[KbDiffEntry(path="a_b.md")]), api_user=user, db=db)
    finally:
        event.remove(engine, "before_cursor_execute", note)
    assert len(asked) == 3 and not any("kb_documents.text" in statement for statement, _ in asked), asked
    with engine.connect() as conn:
        plans = [row[-1] for statement, params in asked
                 for row in conn.exec_driver_sql("EXPLAIN QUERY PLAN " + statement, params)]
    assert not any("SCAN ingestion_jobs" in plan for plan in plans), plans
    db.close()
    print("ok: the listing reads neither the texts nor the jobs of others")


def _make_pptx(slides: list[list[str]]) -> bytes:
    """A minimal but real .pptx, built with zipfile so no library is needed to make one.

    Deliberately stuffed with the parts that are *not* supposed to be read — a slide master, a
    layout with a placeholder prompt, speaker notes, and document properties naming an author
    and a company. Each of those is ordinary prose of a supported type sitting inside a file
    the user did upload, so nothing downstream would ever flag it; the only thing keeping it
    out of memory is that _parse_pptx never opens those parts.
    """
    import zipfile

    def deck(paragraphs: list[str]) -> bytes:
        body = "".join(
            # Two runs per paragraph, split mid-sentence, because that is what PowerPoint
            # produces whenever any formatting changes — and joining runs per paragraph is
            # what stops one sentence arriving as several fragments.
            f"<a:p><a:r><a:t>{p[: len(p) // 2]}</a:t></a:r>"
            f"<a:r><a:t>{p[len(p) // 2 :]}</a:t></a:r></a:p>"
            for p in paragraphs
        )
        return (
            '<?xml version="1.0"?><p:sld '
            'xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main" '
            'xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main">'
            f"<p:cSld><p:spTree>{body}</p:spTree></p:cSld></p:sld>"
        ).encode()

    def junk(text: str) -> bytes:
        return (
            '<?xml version="1.0"?><root '
            'xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main">'
            f"<a:p><a:r><a:t>{text}</a:t></a:r></a:p></root>"
        ).encode()

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        for i, paragraphs in enumerate(slides, start=1):
            z.writestr(f"ppt/slides/slide{i}.xml", deck(paragraphs))
        z.writestr("ppt/slideMasters/slideMaster1.xml", junk("MASTER_BOILERPLATE"))
        z.writestr("ppt/slideLayouts/slideLayout1.xml", junk("Click to add title"))
        z.writestr("ppt/notesSlides/notesSlide1.xml", junk("SCRATCH_SPEAKER_NOTE"))
        z.writestr("ppt/theme/theme1.xml", junk("Calibri Light"))
        z.writestr(
            "docProps/core.xml",
            b'<?xml version="1.0"?><cp:coreProperties '
            b'xmlns:cp="http://schemas.openxmlformats.org/package/2006/metadata/core-properties" '
            b'xmlns:dc="http://purl.org/dc/elements/1.1/">'
            b"<dc:creator>SOME_EMPLOYEE</dc:creator><cp:revision>17</cp:revision>"
            b"</cp:coreProperties>",
        )
        z.writestr(
            "docProps/app.xml",
            b'<?xml version="1.0"?><Properties><Company>SOME_COMPANY</Company></Properties>',
        )
    return buf.getvalue()


def test_pptx_reads_slides_and_nothing_else():
    """The junk is removed by never being opened, so this asserts on absence."""
    data = _make_pptx([
        ["Release process", "Deploy on Tuesday, never Friday."],
        ["Rollback", "Redeploy the previous image tag."],
    ])
    text = parse_document("deck.pptx", data)

    assert "Deploy on Tuesday, never Friday." in text, text
    assert "Redeploy the previous image tag." in text
    # Runs are joined per paragraph. Without that, PowerPoint's mid-sentence run splits arrive
    # as separate fragments and every one of them is extracted alone.
    assert "Deploy on Tue" not in text.replace("Deploy on Tuesday, never Friday.", "")

    for junk in ("MASTER_BOILERPLATE", "Click to add title", "SCRATCH_SPEAKER_NOTE",
                 "Calibri Light", "SOME_EMPLOYEE", "SOME_COMPANY", "17"):
        assert junk not in text, f"Office junk leaked into the extracted text: {junk!r}\n{text}"

    # A heading per slide, so chunk() can name which slide a bullet came from.
    assert "# Slide 1" in text and "# Slide 2" in text
    crumbs = chunk(text, "deck.pptx")
    assert any(c.startswith("[deck.pptx > Slide 2]") for c in crumbs), crumbs

    # Ten slides, to catch string-sorted part names putting slide10 before slide2 — which
    # reorders a deck into something that still reads as a coherent document.
    many = parse_document("big.pptx", _make_pptx([[f"Point number {i}"] for i in range(1, 11)]))
    assert many.index("Point number 2") < many.index("Point number 10"), "slides came out misordered"

    # A deck of images extracts to nothing and must be refused, like a scanned PDF.
    try:
        parse_document("images.pptx", _make_pptx([[], []]))
        raise AssertionError("a pptx with no text must not parse to nothing")
    except ValueError as e:
        assert "OCR" in str(e), e

    try:
        parse_document("notzip.pptx", b"this is not a zip at all")
        raise AssertionError("a non-zip must be refused")
    except ValueError as e:
        assert "zip" in str(e).lower(), e
    print("ok: pptx reads slide text only — masters, notes and docProps never reach memory")


def _make_xlsx(sheets: dict, hidden: str | None = None) -> bytes:
    from openpyxl import Workbook

    wb = Workbook()
    wb.remove(wb.active)
    for name, rows in sheets.items():
        ws = wb.create_sheet(title=name)
        for row in rows:
            ws.append(row)
        if name == hidden:
            ws.sheet_state = "hidden"
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def test_xlsx_keeps_values_and_says_what_it_cut():
    data = _make_xlsx(
        {
            "Permissions": [["Role", "Read", "Write"], ["admin", "yes", "yes"], ["viewer", "yes", "no"]],
            "Scratch": [["OLD_DRAFT_VALUE"]],
        },
        hidden="Scratch",
    )
    text = parse_document("matrix.xlsx", data)
    assert "# Permissions" in text
    assert "| Role | Read | Write |" in text, text
    assert "| admin | yes | yes |" in text
    # A hidden sheet is nearly always a previous version or working scratch, and it reads as
    # current fact once extracted.
    assert "OLD_DRAFT_VALUE" not in text, "a hidden sheet reached memory"
    assert "# Scratch" not in text

    # A pipe in a cell would end the markdown cell early and shift every column after it.
    piped = parse_document("p.xlsx", _make_xlsx({"S": [["a|b", "c"], ["1", "2"]]}))
    assert r"a\|b" in piped, piped

    # Truncation must be visible *in the text*, where the model reading the table sees it.
    # Silence here is the worst outcome: an answer drawn from part of a table, stated wholly.
    settings.kb_xlsx_max_rows = 5
    big = parse_document("big.xlsx", _make_xlsx({"Data": [[f"r{i}", i] for i in range(50)]}))
    assert "truncated" in big, big
    assert "50 rows" in big and "first 5" in big, big
    assert "r49" not in big
    settings.kb_xlsx_max_rows = 500

    # Nothing extractable is refused, not accepted as an empty document.
    try:
        parse_document("empty.xlsx", _make_xlsx({"Blank": [[None, None]]}))
        raise AssertionError("an empty workbook must not parse to nothing")
    except ValueError as e:
        assert "No text" in str(e), e

    # The legacy binary formats say what to do, rather than falling into "unsupported".
    for legacy, modern in ((".doc", ".docx"), (".ppt", ".pptx"), (".xls", ".xlsx")):
        try:
            parse_document(f"old{legacy}", b"\xd0\xcf\x11\xe0")
            raise AssertionError(f"{legacy} should be refused")
        except ValueError as e:
            assert modern in str(e), e
    print("ok: xlsx skips hidden sheets and states what it truncated")


def test_unchanged_upload_costs_nothing():
    """The whole point of hashing: re-uploading a folder must not re-extract what did not change."""
    db, user = _fresh_db()
    body = b"# Runbook\n\nRestart the pod, then check the queue depth is falling."

    first = asyncio.run(upload_document(
        project_id=PID, file=_Upload("ops/runbook.md", body),
        doc_id=None, title=None, force=False, api_user=user, db=db,
    ))
    assert first["status"] == "success" and first["chunks"] == 1
    published.clear()

    again = asyncio.run(upload_document(
        project_id=PID, file=_Upload("ops/runbook.md", body),
        doc_id=None, title=None, force=False, api_user=user, db=db,
    ))
    assert again["status"] == "unchanged", again
    # Not one message. A republish would have swept this document's facts and rebuilt exactly
    # the same ones, at one LLM pass per chunk.
    assert published == [], f"an unchanged upload published {len(published)} message(s)"

    # force is the escape hatch for the case the hash cannot see: the chunker changed.
    forced = asyncio.run(upload_document(
        project_id=PID, file=_Upload("ops/runbook.md", body),
        doc_id=None, title=None, force=True, api_user=user, db=db,
    ))
    assert forced["status"] == "success" and forced["replaced"] is True
    assert [m["kind"] for m in published] == ["kb_delete", "ingest"], published

    # Changed bytes are ordinary work again.
    published.clear()
    changed = asyncio.run(upload_document(
        project_id=PID, file=_Upload("ops/runbook.md", body + b" Then page the on-call."),
        doc_id=None, title=None, force=False, api_user=user, db=db,
    ))
    assert changed["status"] == "success"
    assert [m["kind"] for m in published] == ["kb_delete", "ingest"], published
    db.close()
    print("ok: an unchanged re-upload publishes nothing; force still rebuilds")


def test_reupload_after_a_failed_ingest_is_not_called_unchanged():
    """The escape hatch other teams will actually reach for: upload the same file again.

    Identical bytes normally skip the work, and that shortcut used to fire even when the
    previous ingest had dead-lettered — 200 "unchanged", no job ids, nothing published, and
    a document whose facts are still missing. The team reads that as "already in memory".
    A failed row for this saga is the consumer saying otherwise, so it must win over the hash.
    """
    db, user = _fresh_db()
    body = b"# Business rules\n\nA camera offline for 15 minutes raises a ticket."

    first = asyncio.run(upload_document(
        project_id=PID, file=_Upload("rules.md", body),
        doc_id=None, title=None, force=False, api_user=user, db=db,
    ))
    assert first["status"] == "success"

    # What the worker writes when a chunk exhausts its attempts.
    db.add(DBIngestionJob(
        id=first["job_ids"][0], status="failed", attempts=3, group_id=PID,
        saga=saga_for("rules"), error="ValidationError: EdgeDuplicate",
    ))
    db.commit()
    published.clear()

    again = asyncio.run(upload_document(
        project_id=PID, file=_Upload("rules.md", body),
        doc_id=None, title=None, force=False, api_user=user, db=db,
    ))
    assert again["status"] == "success", f"same bytes, but the last ingest failed: {again}"
    assert again["job_ids"], "an upload that reports success must have queued something"
    assert [m["kind"] for m in published] == ["kb_delete", "ingest"], published

    # And it settles by itself: the republish above bumped updated_at, so the failed row now
    # belongs to a previous version and stops counting — the same version scoping the listing
    # uses. Without that, one failure would disable the shortcut for this document forever.
    published.clear()
    settled = asyncio.run(upload_document(
        project_id=PID, file=_Upload("rules.md", body),
        doc_id=None, title=None, force=False, api_user=user, db=db,
    ))
    assert settled["status"] == "unchanged", settled
    assert published == []
    db.close()
    print("ok: a re-upload after a failed ingest re-queues instead of answering 'unchanged'")


def test_reingest_rebuilds_from_stored_text_without_the_file():
    """The retry a person can reach: a button, not a shell in the pod.

    `kb_documents.text` is what `chunk()` consumes, so a rebuild needs neither the original
    upload nor the dead-letter topic — which matters because the DLQ expires after the
    broker's retention and PostgreSQL does not.
    """
    db, user = _fresh_db()
    body = b"# Rules\n\nA camera offline for 15 minutes raises a ticket."
    first = asyncio.run(upload_document(
        project_id=PID, file=_Upload("rules.md", body),
        doc_id=None, title=None, force=False, api_user=user, db=db,
    ))
    digest_before = db.query(DBKbDocument).filter(DBKbDocument.doc_id == "rules").first().source_sha256
    db.add(DBIngestionJob(
        id=first["job_ids"][0], status="failed", attempts=3, group_id=PID,
        saga=saga_for("rules"), error="ValidationError: EdgeDuplicate",
    ))
    db.commit()
    published.clear()

    out = asyncio.run(reingest_document(doc_id="rules", project_id=PID, api_user=user, db=db))
    assert out["status"] == "success" and out["job_ids"]
    assert [m["kind"] for m in published] == ["kb_delete", "ingest"], published

    row = db.query(DBKbDocument).filter(DBKbDocument.doc_id == "rules").first()
    # Kept, unlike an edit. Clearing it makes diff answer "edited" and warn that re-uploading
    # the file would discard a correction — but nothing was corrected, so that would be a lie.
    assert row.source_sha256 == digest_before

    # The failed row belonged to the previous version, so the listing is clean again.
    listing = list_documents(project_id=PID, api_user=user, db=db)["documents"][0]
    assert listing["failed"] == 0, listing

    missing = _fresh_db()[0]
    try:
        asyncio.run(reingest_document(doc_id="nope", project_id=PID, api_user=user, db=missing))
        raise AssertionError("reingesting a document that does not exist must 404")
    except HTTPException as e:
        assert e.status_code == 404
    finally:
        missing.close()
    db.close()
    print("ok: reingest rebuilds from stored text, keeps the hash, clears the failed count")


def test_colliding_paths_are_refused_not_silently_replaced():
    """slugify maps "/" to "-", so a folder name containing "-" can collide with a deeper path."""
    db, user = _fresh_db()
    kw = dict(doc_id=None, title=None, force=False, api_user=user, db=db)

    asyncio.run(upload_document(
        project_id=PID, file=_Upload("agent-memory/README.md", b"# One\n\nThe first document."), **kw))
    try:
        asyncio.run(upload_document(
            project_id=PID, file=_Upload("agent/memory/README.md", b"# Two\n\nA different one."), **kw))
        raise AssertionError("a colliding path silently replaced an unrelated document")
    except HTTPException as e:
        assert e.status_code == 409, e.status_code
        # Both paths named, or nobody can tell which two files collided.
        assert "agent-memory/README.md" in e.detail and "agent/memory/README.md" in e.detail, e.detail

    assert db.query(DBKbDocument).count() == 1
    assert db.query(DBKbDocument).first().text.startswith("# One")
    db.close()
    print("ok: two paths that slugify alike are refused, not silently merged")


def test_diff_reports_what_an_upload_would_do():
    from app.models.schemas import KbDiffEntry, KbDiffRequest
    from app.routes.memory import diff_documents, edit_document

    db, user = _fresh_db()
    kw = dict(doc_id=None, title=None, force=False, api_user=user, db=db)
    body = b"# Guide\n\nHow the deployment pipeline is wired together end to end."
    asyncio.run(upload_document(project_id=PID, file=_Upload("docs/guide.md", body), **kw))
    asyncio.run(upload_document(
        project_id=PID, file=_Upload("docs/other.md", b"# Other\n\nSomething else entirely."), **kw))

    digest = hashlib.sha256(body).hexdigest()
    ask = lambda files: {  # noqa: E731
        f["path"]: f["status"]
        for f in diff_documents(
            KbDiffRequest(project_id=PID, files=[KbDiffEntry(path=p, sha256=h) for p, h in files]),
            api_user=user, db=db,
        )["files"]
    }

    assert ask([("docs/guide.md", digest)]) == {"docs/guide.md": "unchanged"}
    assert ask([("docs/guide.md", "f" * 64)]) == {"docs/guide.md": "modified"}
    assert ask([("docs/new.md", "a" * 64)]) == {"docs/new.md": "new"}
    # No hash available (the browser outside a secure context) must mean "upload it".
    assert ask([("docs/guide.md", None)]) == {"docs/guide.md": "modified"}
    # A colliding path is not "modified" — uploading it would destroy the other document.
    assert ask([("agent/memory/guide.md", digest)])["agent/memory/guide.md"] == "new"

    # After a hand edit the stored text corresponds to no file, so re-uploading the original
    # would discard the edit. That has to be visible before it happens.
    asyncio.run(edit_document(
        doc_id="docs-guide",
        req=KbEditRequest(project_id=PID, text="# Guide\n\nCorrected by hand after a bad parse."),
        api_user=user, db=db,
    ))
    assert ask([("docs/guide.md", digest)]) == {"docs/guide.md": "edited"}

    # diff answers only about paths the caller named; it is not a way to enumerate the project.
    assert "docs/other.md" not in ask([("docs/guide.md", digest)])
    db.close()
    print("ok: diff distinguishes new, modified, unchanged and edited")


def test_edit_rebuilds_from_the_corrected_text():
    from app.routes.memory import edit_document

    db, user = _fresh_db()
    asyncio.run(upload_document(
        project_id=PID, file=_Upload("spec.md", b"# Spec\n\nThe parser garbled this sentence."),
        doc_id=None, title=None, force=False, api_user=user, db=db,
    ))
    published.clear()

    result = asyncio.run(edit_document(
        doc_id="spec",
        req=KbEditRequest(project_id=PID, text="# Spec\n\nThe corrected sentence, written by hand."),
        api_user=user, db=db,
    ))
    assert result["status"] == "success"
    # Same replace contract as a re-upload: removal first, carrying a cutoff, then the chunks.
    kinds = [m["kind"] for m in published]
    assert kinds[0] == "kb_delete" and kinds[1:] == ["ingest"] * result["chunks"], kinds
    assert published[0]["reference_time"] is not None, "the removal lost its cutoff"
    assert all(m["saga"] == saga_for("spec") for m in published)
    assert "corrected sentence" in published[1]["message"]

    row = db.query(DBKbDocument).first()
    assert row.text.endswith("written by hand.")
    # Cleared, and that is what makes the "edited" state above visible rather than a guess.
    assert row.source_sha256 is None

    # Saving nothing is DELETE wearing another name, and is not what "save" means.
    try:
        asyncio.run(edit_document(
            doc_id="spec", req=KbEditRequest(project_id=PID, text="   "), api_user=user, db=db))
        raise AssertionError("an empty edit must not sweep the document")
    except HTTPException as e:
        assert e.status_code == 400 and "delete" in e.detail.lower(), e.detail

    try:
        asyncio.run(edit_document(
            doc_id="nope", req=KbEditRequest(project_id=PID, text="hello there"), api_user=user, db=db))
        raise AssertionError("editing a missing document must 404")
    except HTTPException as e:
        assert e.status_code == 404
    db.close()
    print("ok: edit rebuilds from corrected text and clears the source hash")


def test_incremental_chunk_diff_spares_unchanged_chunks_and_episodes():
    """Editing 1 section of a multi-chunk document reuses completed chunks (0 LLM calls) and
    tells _delete_doc to remove only the stale section's episode from Neo4j."""
    from app import worker
    from app.routes.memory import edit_document

    db, user = _fresh_db()
    sec = lambda n, txt: f"# Section {n}\n\n{txt} " + ("detail " * 40)  # noqa: E731
    v1_body = "\n\n".join([
        sec(1, "Alpha policy"),
        sec(2, "Beta old policy"),
        sec(3, "Gamma policy"),
        sec(4, "Delta policy"),
    ]).encode()

    first = asyncio.run(upload_document(
        project_id=PID, file=_Upload("arch.md", v1_body),
        doc_id=None, title="Arch", force=False, api_user=user, db=db,
    ))
    assert first["chunks"] == 4 and first["reused_chunks"] == 0, first
    v1_messages = [m["message"] for m in published if m["kind"] == "ingest"]
    assert len(v1_messages) == 4

    # Mark all 4 initial chunk jobs as completed by the worker.
    for jid in first["job_ids"]:
        db.add(DBIngestionJob(id=jid, status="done", attempts=1, group_id=PID, saga=saga_for("arch")))
    db.commit()
    published.clear()

    # Re-upload v2: Sections 1, 3, 4 are byte-identical; Section 2 changed; Section 5 added.
    v2_body = "\n\n".join([
        sec(1, "Alpha policy"),
        sec(2, "Beta UPDATED policy"),
        sec(3, "Gamma policy"),
        sec(4, "Delta policy"),
        sec(5, "Epsilon new policy"),
    ]).encode()
    second = asyncio.run(upload_document(
        project_id=PID, file=_Upload("arch.md", v2_body),
        doc_id=None, title="Arch", force=False, api_user=user, db=db,
    ))
    assert second["chunks"] == 5
    assert second["reused_chunks"] == 3, second
    assert second["ingested_chunks"] == 2, second
    assert second["removed_chunks"] == 1, second
    assert len(second["job_ids"]) == 2
    assert [m["kind"] for m in published] == ["kb_delete", "ingest", "ingest"], [m["kind"] for m in published]
    del_payload = published[0]
    assert sum(del_payload["keep_hashes"].values()) == 3, del_payload

    # Listing tracks only the 2 newly queued chunks as pending, not the 3 reused ones.
    doc_row = list_documents(project_id=PID, api_user=user, db=db)["documents"][0]
    assert doc_row["chunks"] == 5 and doc_row["reused_chunks"] == 3 and doc_row["pending"] == 2, doc_row

    # Verify worker._delete_doc removes ONLY Section 2's episode and spares Sections 1, 3, 4.
    removed_uuids: list[str] = []

    class _SweepDriver:
        async def execute_query(self, query, **params):
            if "RETURN e.uuid AS uuid, e.content AS content" in query:
                recs = [
                    {"uuid": f"ep-{i}", "content": msg}
                    for i, msg in enumerate(v1_messages)
                ]
                return type("R", (), {"records": recs})()
            return type("R", (), {"records": []})()

    class _SweepGraphiti:
        driver = _SweepDriver()

        async def remove_episode(self, uuid):
            removed_uuids.append(uuid)

    orig_cand = worker.episode_edge_candidates
    orig_alog = worker.alog_edges
    async def _no_cand(_g, _u): return []
    async def _no_alog(_p, _t): return None
    worker.episode_edge_candidates = _no_cand
    worker.alog_edges = _no_alog
    try:
        asyncio.run(worker._delete_doc(_SweepGraphiti(), del_payload))
    finally:
        worker.episode_edge_candidates = orig_cand
        worker.alog_edges = orig_alog

    assert removed_uuids == ["ep-1"], f"expected only Section 2 (ep-1) removed, got {removed_uuids}"

    # Complete the 2 new chunk jobs -> pending drops to 0, and hand-editing Section 5 reuses 4/5!
    for jid in second["job_ids"]:
        db.add(DBIngestionJob(id=jid, status="done", attempts=1, group_id=PID, saga=saga_for("arch")))
    db.commit()
    doc_row2 = list_documents(project_id=PID, api_user=user, db=db)["documents"][0]
    assert doc_row2["pending"] == 0 and doc_row2["failed"] == 0, doc_row2

    published.clear()
    edited_text = "\n\n".join([
        sec(1, "Alpha policy"),
        sec(2, "Beta UPDATED policy"),
        sec(3, "Gamma policy"),
        sec(4, "Delta policy"),
        sec(5, "Epsilon HAND-EDITED policy"),
    ])
    third = asyncio.run(edit_document(
        doc_id="arch",
        req=KbEditRequest(project_id=PID, title="Arch", text=edited_text),
        api_user=user, db=db,
    ))
    assert third["reused_chunks"] == 4 and third["ingested_chunks"] == 1, third
    assert [m["kind"] for m in published] == ["kb_delete", "ingest"]

    # force=True bypasses reuse completely and rebuilds every chunk.
    for jid in third["job_ids"]:
        db.add(DBIngestionJob(id=jid, status="done", attempts=1, group_id=PID, saga=saga_for("arch")))
    db.commit()
    published.clear()
    forced = asyncio.run(upload_document(
        project_id=PID, file=_Upload("arch.md", edited_text.encode()),
        doc_id=None, title="Arch", force=True, api_user=user, db=db,
    ))
    assert forced["reused_chunks"] == 0 and forced["ingested_chunks"] == 5, forced
    db.close()
    print("ok: incremental chunk diff spares unchanged episodes and queues only modified chunks")


if __name__ == "__main__":
    test_chunking_is_self_contained()
    test_parse_rejects_what_it_cannot_read()
    test_upload_then_reupload_replaces()
    test_folder_upload_keeps_two_same_named_files_apart()
    test_progress_is_scoped_to_this_project_and_this_version()
    test_a_failed_publish_leaves_a_recoverable_document()
    test_document_detail_shows_text_and_only_its_own_facts()
    test_document_detail_survives_a_dead_graph()
    test_oversized_document_is_refused()
    test_delete_queues_the_graph_sweep()
    test_a_clock_that_is_set_back_hides_no_job()
    test_listing_reads_what_it_shows()
    test_pptx_reads_slides_and_nothing_else()
    test_xlsx_keeps_values_and_says_what_it_cut()
    test_unchanged_upload_costs_nothing()
    test_reupload_after_a_failed_ingest_is_not_called_unchanged()
    test_reingest_rebuilds_from_stored_text_without_the_file()
    test_colliding_paths_are_refused_not_silently_replaced()
    test_diff_reports_what_an_upload_would_do()
    test_edit_rebuilds_from_the_corrected_text()
    test_incremental_chunk_diff_spares_unchanged_chunks_and_episodes()
    print("\nAll knowledge-base checks passed.")
