"""Self-check for input that is odd but real. Run with: python -m app.test_misuse

Each check stands for something that destroyed data, let somebody in, lost a message, or answered
500: names that look like another project's, ids with a path in them, calls that arrive at the same
time, files that are broken or not in UTF-8, Vietnamese typed in the two ways there are.

Stubs graphiti and uses SQLite, so it needs no Neo4j or LLM.
"""

import asyncio
import hashlib
import io
import json
import os
import re
import subprocess
import tempfile
import unicodedata
import zipfile
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace

TMP = Path(tempfile.mkdtemp())
os.environ["NEO4J_PASSWORD"] = "x"
os.environ["ADMIN_USERNAME"] = "admin"
os.environ["ADMIN_PASSWORD"] = "a" * 72 + "the rest counts too"
os.environ["JWT_SECRET_KEY"] = "t" * 32
os.environ["DEFAULT_ADMIN_KEY"] = "zp_live_default_key_of_the_environment"
os.environ["DATABASE_URL"] = f"sqlite:///{TMP / 'misuse.db'}"
os.environ["LOGIN_MAX_ATTEMPTS"] = "5"

from fastapi.testclient import TestClient  # noqa: E402

import mcp_server  # noqa: E402
from app import mz_auto_hook as hook  # noqa: E402
from app.config import settings  # noqa: E402
from app.dependencies import get_graphiti  # noqa: E402
from app.main import api, app as service, seed_defaults  # noqa: E402
from app.models.database import (  # noqa: E402
    DBIngestionJob,
    DBKbDocument,
    DBKbDocumentChunk,
    DBQueueItem,
    DBRetrievalStats,
    SessionLocal,
    init_db,
)
from app.routes.memory import _record_retrieval  # noqa: E402
from app.services import code_ast, code_index, facts, kb  # noqa: E402

KEY = {"Authorization": f"Bearer {os.environ['DEFAULT_ADMIN_KEY']}"}


class Driver:
    async def execute_query(self, query, **params):
        return SimpleNamespace(records=[])


async def nothing(*_, **__):
    return []


NODES = SimpleNamespace(get_by_uuids=nothing)
api.dependency_overrides[get_graphiti] = lambda: SimpleNamespace(
    driver=Driver(), embedder=None, nodes=SimpleNamespace(entity=NODES, episode=NODES),
)
client = TestClient(api, raise_server_exceptions=False)


def start() -> None:
    init_db()
    with SessionLocal() as db:
        seed_defaults(db)


def login(password: str) -> int:
    body = json.dumps({"username": "admin", "password": password})  # which can say half a character
    return client.post("/auth/login", content=body, headers={"Content-Type": "application/json"}).status_code


def check_sign_in() -> str:
    whole = os.environ["ADMIN_PASSWORD"]
    assert login(whole) == 200
    assert login(whole[:72]) == 401, "only the first 72 bytes of the password counted"
    assert login(whole) == 200
    with ThreadPoolExecutor(20) as many:
        codes = list(many.map(lambda _: login("wrong"), range(20)))
        assert codes.count(401) == 5, f"guesses sent at once got round the limit: {codes}"
        set_attempts([])
        codes = list(many.map(lambda _: login(whole), range(12)))
        assert codes == [200] * 12, f"right passwords sent at once were refused: {codes}"
    for odd in ("a\0b", "\ud800", ""):
        assert login(odd) == 401, repr(odd)
    set_attempts([])
    r = client.post("/auth/login", json={"username": "admin", "password": whole})
    return r.json()["access_token"]


def set_attempts(ages: list[float]) -> None:
    """One failed sign-in as admin for each age in seconds, each from an address of its own."""
    from app.models.database import DBLoginAttempt, utcnow
    with SessionLocal() as db:
        db.query(DBLoginAttempt).delete()
        db.add_all(DBLoginAttempt(ip=f"198.51.100.{n}", username="admin",
                                  created_at=utcnow() - timedelta(seconds=age)) for n, age in enumerate(ages))
        db.commit()


def check_guesses_from_everywhere() -> None:
    """Whoever makes up an address for each guess is slowed down, and locks nobody out."""
    def from_new_address(n: int, password: str) -> int:
        new = TestClient(api, client=(f"203.0.113.{n}", 1), raise_server_exceptions=False)
        r = new.post("/auth/login", json={"username": "admin", "password": password})
        assert r.status_code != 429 or int(r.headers["Retry-After"]) <= 7, r.headers
        return r.status_code

    whole = os.environ["ADMIN_PASSWORD"]
    set_attempts([1] * 50)
    assert login(whole) == 200, "an address that has signed in before was locked out"
    assert from_new_address(1, whole) == 429, "guesses from ever new addresses are not slowed down"
    set_attempts([10] * 50)  # as after the wait it was told
    assert from_new_address(1, whole) == 200, "a new address was locked out with the right password"
    assert [from_new_address(n, "guess") for n in (2, 3, 4)] == [401, 429, 429]
    set_attempts([-3600] * 50)
    assert from_new_address(5, whole) == 200, "failures from before the clock was set back count for an hour"

    # Without the limit nothing is counted, or the table would grow with every guess for ever.
    from app.models.database import DBLoginAttempt
    set_attempts([])
    most, settings.login_max_attempts = settings.login_max_attempts, 0
    assert login("wrong") == 401
    settings.login_max_attempts = most
    with SessionLocal() as db:
        assert db.query(DBLoginAttempt).count() == 0


def check_empty_password() -> None:
    kept = settings.admin_password
    try:
        settings.admin_password = ""
        with SessionLocal() as db:
            seed_defaults(db)
        assert login("") == 401, "a password that was not filled in let everybody in"
        assert client.get("/projects", headers=KEY).status_code == 200, "the agents go on"
    finally:
        settings.admin_password = kept
        with SessionLocal() as db:
            seed_defaults(db)
    set_attempts([])


def check_half_characters(session: dict) -> None:
    """A program that cuts a text in the middle of an emoji sends half of it."""
    half = "a\ud83d"
    good = {"id": "0" * 8 + "-0000-4000-8000-" + "0" * 12, "subject": "s", "relation": "r", "object": "o",
            "fact": half, "valid_at": "2026-01-01T00:00:00Z"}
    for method, path, body, want in (
        ("POST", "/memory/add", {"project_id": "app", "message": half, "session_id": half}, 200),
        ("PUT", "/projects/app", {"name": half}, 200),
        ("PUT", "/projects/app/work/note/half", {"content": half, "meta": {half: [half]}, "title": half}, 200),
        ("POST", "/kb/documents/diff", {"project_id": "app", "files": [{"path": f"{half}.md"}]}, 200),
        ("POST", "/api-keys", {"name": half}, 200),
        ("POST", "/auth/login", {"username": half, "password": half}, 401),
        ("POST", "/facts", {"project_id": half, "facts": [good]}, 404),
        ("POST", "/facts", {"project_id": "app", "facts": [{**good, "id": half}]}, 422),
        ("POST", "/code/diff", {"repo_key": "app", "tree_id": half, "files": []}, 422),
        ("POST", "/code/diff", {"repo_key": "app", "tree_id": "a" * 32, "files": [{"rel_path": half}]}, 422),
    ):
        for kind, text in (("escaped", json.dumps(body).encode()),
                           ("bytes", json.dumps(body, ensure_ascii=False).encode("utf-8", "surrogatepass"))):
            r = client.request(method, path, content=text, headers={**session, "Content-Type": "application/json"})
            assert r.status_code == want and r.json(), (path, kind, r.status_code, r.text)
    with SessionLocal() as db:
        queued = json.loads(db.query(DBQueueItem).order_by(DBQueueItem.id.desc()).first().payload)
        assert (queued["message"], queued["saga"]) == ("a\ufffd", "a\ufffd"), queued
        db.query(DBQueueItem).delete()
        db.commit()
    whole = client.post("/projects", headers={**KEY, "Content-Type": "application/json"},
                        content=b'{"id": "emoji", "name": "\\ud83d\\ude00 \\\\ud83d"}').json()
    assert whole["name"] == "\U0001f600 \\ud83d", whole

    # A path of the code index is not made another one: it is refused, by the name it came with.
    paths = [half + ".py", "../b.py"]
    r = client.post("/code/sync", headers={**KEY, "Content-Type": "application/json"}, content=json.dumps({
        "repo_key": "app", "tree_id": "a" * 32, "deleted_paths": [half],
        "upserts": [{"rel_path": p, "sha256": "x", "chunks": []} for p in paths],
    }))
    assert r.status_code == 200, r.text
    assert {p["rel_path"] for p in r.json()["rejected_paths"]} >= set(paths), r.json()


def check_every_body_has_a_limit() -> None:
    """A body is read before the key is looked at."""
    from fastapi.routing import APIRoute

    from app.routes.code import MAX_BODY_BYTES, BodyLimitRoute
    routes = [r for part in api.routes for r in getattr(part, "original_router", api).routes]
    takers = [r for r in routes if isinstance(r, APIRoute) and r.body_field]
    without = [r.path for r in takers if not isinstance(r, BodyLimitRoute)]
    assert len(takers) > 15 and not without, (len(takers), without)
    r = client.post("/auth/login", content=b"{}", headers={"Content-Length": str(MAX_BODY_BYTES + 1)})
    assert r.status_code == 413, r.status_code


def check_upload_without_room() -> None:
    kept, tempfile.tempdir = tempfile.tempdir, str(TMP / "is not there")
    try:
        r = client.post("/kb/documents", headers=KEY, data={"project_id": "app"},
                        files={"file": ("big.txt", b"x" * 1_100_000)})
    finally:
        tempfile.tempdir = kept
    assert r.status_code == 507 and "TMPDIR" in r.json()["detail"], (r.status_code, r.text)


def check_revoked_key_stays_revoked(token: str) -> None:
    session = {"Authorization": f"Bearer {token}"}
    made = client.post("/api-keys", headers=session, json={"name": "kept"}).json()["raw_key"]
    default = next(k for k in client.get("/api-keys", headers=session).json() if "DEFAULT" in k["name"])
    assert client.delete(f"/api-keys/{default['id']}", headers=session).status_code == 200
    start()
    assert client.get("/projects", headers=KEY).status_code == 401, "the revoked key came back"
    KEY["Authorization"] = f"Bearer {made}"
    assert client.get("/projects", headers=KEY).status_code == 200
    odd = TestClient(service, raise_server_exceptions=False).post("/mcp", headers={"Authorization": b"Bearer \xff\xfe", "X-Request-Id": b"\xff"})
    assert odd.status_code == 401, odd.status_code


def check_neighbours() -> None:
    for name in ("app", "app-web"):
        assert client.post("/projects", headers=KEY, json={"id": name}).status_code == 201
    assert client.post("/projects", headers=KEY, json={"id": "app_"}).status_code == 400, (
        "'app_' with the agent 'x' is the group of 'app' with the agent '_x'"
    )
    with SessionLocal() as db:
        for name in ("app", "app__bot", "app-web", "app-web__bot"):
            db.add(DBIngestionJob(id=name, status="done", group_id=name))
        db.commit()
    sent = client.post("/memory/add", headers=KEY, json={"project_id": "app", "message": "secret"})
    assert client.delete("/projects/app/memory?confirm=app", headers=KEY).status_code == 200
    with SessionLocal() as db:
        left = {j.id for j in db.query(DBIngestionJob)}
        assert left == {"app-web", "app-web__bot"}, f"jobs of another project went: {left}"
        assert db.query(DBQueueItem).count() == 0, "the text of a cleared message is still queued"
    job = client.get(f"/memory/jobs/{sent.json()['job_id']}", headers=KEY)
    assert job.status_code == 404, "a job of a cleared project is not pending"
    for route, body in (
        ("/entities/add", {"name": "n", "summary": "s"}),
        ("/edges/add", {"source_node_uuid": "a", "target_node_uuid": "b", "name": "R", "fact": "f"}),
    ):
        r = client.post(route, headers=KEY, json={"project_id": "ghost", **body})
        assert r.status_code == 404, f"{route} wrote into a project that is not there"


def check_ids_with_a_path() -> None:
    for uuid in ("x/../../projects/app/memory?confirm=app", "..", "a b", ""):
        said = asyncio.run(mcp_server._delete(f"/entities/{uuid}", "entity"))
        assert said.startswith("Not found"), said


def check_messages() -> None:
    add = {"project_id": "app", "message": "m", "session_id": "doc__runbook"}
    assert client.post("/memory/add", headers=KEY, json=add).status_code == 400, (
        "the worker takes this session for a document and drops the message"
    )
    outline = "\n\n".join(f"# Step {i} of the plan" for i in range(400))
    parts = kb.chunk(outline, "Message", 6000)
    assert all(f"Step {i} of the plan" in "".join(parts) for i in range(400)), "headings were lost"
    assert all(len(p) < 6100 for p in parts)
    mixed = kb.chunk("# A\n\n## Empty\n\n## Full\n\ntext\n\n# Last", "T")
    assert mixed == ["[T > A > Full]\n\ntext", "[T]\n\nA > Empty\nLast"], mixed
    text = unicodedata.normalize("NFD", "Quy trình đổi mật khẩu " * 300)
    pieces = kb._split_oversized(text, 1800)
    assert "".join(pieces) == text and all(len(p) <= 1800 for p in pieces)
    pieces = kb._split_oversized(unicodedata.normalize("NFD", "ế" * 3000), 1000)
    assert not any(unicodedata.combining(p[0]) for p in pieces), "an accent lost its letter"
    with ThreadPoolExecutor(20) as many:
        list(many.map(lambda _: _record_retrieval("app", 100), range(40)))
    with SessionLocal() as db:
        row = db.get(DBRetrievalStats, "app")
        assert (row.calls, row.total_tokens) == (40, 4000), (row.calls, row.total_tokens)


def refused(name: str, data: bytes) -> str:
    try:
        kb.parse_document(name, data)
    except ValueError as e:
        return str(e)
    raise AssertionError(f"{name} was taken")


def upload(name: str, data: bytes, **form) -> dict:
    r = client.post(
        "/kb/documents", headers=KEY, data={"project_id": "app", **form}, files={"file": (name, data)}
    )
    assert r.status_code == 200, r.text
    return r.json()


def check_broken_office_files() -> None:
    """Broken in the container, or in one part that is read only halfway through. Each is refused with a
    reason, and none answers 500."""
    from openpyxl import Workbook

    slide = ('<p:sld xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main" '
             'xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main"><a:p><a:r><a:t>Plan A</a:t></a:r></a:p></p:sld>')
    deck = io.BytesIO()
    with zipfile.ZipFile(deck, "w", zipfile.ZIP_STORED) as z:
        z.writestr("ppt/slides/slide1.xml", slide)
        z.writestr("ppt/slides/slide2.xml", slide.replace("Plan A", "Plan B"))
    assert "Plan B" in kb.parse_document("a.pptx", deck.getvalue())
    book = Workbook()
    book.active.append(["Step", "Owner"])
    sheet = io.BytesIO()
    book.save(sheet)

    def changed(data: bytes, part: str, change) -> bytes:
        out = io.BytesIO()
        with zipfile.ZipFile(io.BytesIO(data)) as whole, zipfile.ZipFile(out, "w") as copy:
            for item in whole.namelist():
                copy.writestr(item, change(whole.read(item)) if item == part else whole.read(item))
        return out.getvalue()

    half = lambda part: part[: len(part) // 2]  # noqa: E731
    for name, data in (
        ("crc.pptx", deck.getvalue().replace(b"Plan B", b"Plan X")),
        ("half.pptx", changed(deck.getvalue(), "ppt/slides/slide2.xml", half)),
        ("coding.pptx", changed(deck.getvalue(), "ppt/slides/slide1.xml",
                                lambda part: b'<?xml version="1.0" encoding="bogus"?>' + part)),
        ("half.xlsx", changed(sheet.getvalue(), "xl/worksheets/sheet1.xml", half)),
        ("book.xlsx", changed(sheet.getvalue(), "xl/workbook.xml", half)),
    ):
        assert "could not be read" in refused(name, data), name
    r = client.post("/kb/documents", headers=KEY, data={"project_id": "app"},
                    files={"file": ("crc.pptx", deck.getvalue().replace(b"Plan B", b"Plan X"))})
    assert r.status_code == 400 and "could not be read" in r.json()["detail"], r.text
    # Office puts a file with a password into the container of the formats before 2007.
    for name in ("a.docx", "a.xlsx", "a.pptx"):
        assert "password" in refused(name, bytes.fromhex("d0cf11e0a1b11ae1") + b"\0" * 600)


def check_documents() -> None:
    refused("broken.pdf", b"%PDF-1.7 nothing more")
    refused("broken.docx", b"PK\x03\x04 nothing more")
    bomb = io.BytesIO()
    with zipfile.ZipFile(bomb, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("word/document.xml", b"0" * (settings.kb_zip_max_uncompressed_bytes + 1))
    assert "expands to" in refused("bomb.docx", bomb.getvalue())
    check_broken_office_files()
    note = "# Quy trình\n\nĐổi mật khẩu mỗi 90 ngày."
    for coding in ("utf-16", "utf-16-le", "utf-16-be", "utf-32", "utf-8-sig", "utf-8"):
        assert kb.parse_document("a.txt", note.encode(coding)) == note, coding
    # Most scripts have a control character in every other byte of UTF-16, Chinese and Japanese only
    # a zero at each end of a line.
    for text in ("Привет, мир\nвторая строка", "# 支払い規程\n\n返金は財務の承認を二つ必要とします。",
                 "退款需要两次批准。\n密码每九十天更换一次。\n", "환불에는 두 번의 승인이 필요합니다.\n", "คืนเงิน\nสองครั้ง"):
        for coding in ("utf-16-le", "utf-16-be", "utf-8"):
            assert kb.parse_document("a.txt", text.encode(coding)) == text, (coding, text)
    # What cannot be told is refused, and not kept as a row of question marks. One bad byte is not that.
    assert "UTF-8" in refused("a.txt", "返金は財務の承認を必要とします".encode("shift_jis"))
    assert "UTF-8" in refused("a.txt", "Пароль меняют каждые 90 дней".encode("cp1251"))
    assert kb.parse_document("a.txt", b"One bad byte: \xe9, and the rest of it.").count("\ufffd") == 1
    log = "\x1b[32mok\x1b[0m \x1b[31mno\x1b[0m\n" * 9
    assert kb.parse_document("a.txt", log.encode()) == log, "the colours of a terminal"
    for odd in ("\0" + note, note + "\0", "\0" * 300 + note * 9):
        assert note in kb.parse_document("a.txt", odd.encode()), "zero bytes in a text in UTF-8"
    assert (kb.slugify("Đơn.md"), kb.slugify("Đàn.md")) == ("Don", "Dan")
    assert kb.slugify("docs/v1.2/Hà Nội.md") == "docs-v1-2-Ha-Noi"
    assert kb.slugify(unicodedata.normalize("NFD", "Hà.md")) == kb.slugify("Hà.md")
    assert kb.slugify("報告.md").startswith("doc-") and kb.slugify("報告.md") != kb.slugify("議事.md")

    # One stored under the id its name had before keeps that id, in the upload and in the diff.
    with SessionLocal() as db:
        db.add(DBKbDocument(project_id="app", doc_id="n", title="Đơn.md", filename="Đơn.md", text="old",
                            chars=3, chunks=1, source_sha256="0" * 64, uploaded_by="x"))
        db.commit()
    assert upload("Đơn.md", b"new text")["doc_id"] == "n"
    diff = client.post("/kb/documents/diff", headers=KEY, json={
        "project_id": "app",
        "files": [{"path": "Đơn.md", "sha256": hashlib.sha256(b"new text").hexdigest()}],
    }).json()["files"][0]
    assert (diff["doc_id"], diff["status"]) == ("n", "unchanged"), diff

    ids = {upload(name, name.encode())["doc_id"] for name in ("Bán hàng.md", "Bàn hàng.md", "ban hang.md", "Ban-hang.md")}
    assert len(ids) == 4, f"four names are four documents: {ids}"
    apart = unicodedata.normalize("NFD", "Bàn hàng.md")
    assert upload(apart, "Bàn hàng.md".encode())["status"] == "unchanged", "the same file from a Mac"

    first = upload("Handbook-2024.md", b"# Auth\n\nKeycloak.", doc_id="handbook")
    assert upload("Handbook-2025.md", b"# Auth\n\nSSO.", doc_id="handbook")["replaced"] is True
    assert upload("Handbook-2025.md", b"# Auth\n\nSSO.", doc_id="handbook")["status"] == "unchanged"
    named = upload("Handbook-2025.md", b"# Auth\n\nSSO.", doc_id="handbook", title="The handbook")
    assert named["title"] == "The handbook" and named["job_ids"], "a new title was not taken"

    # A removal that failed is seen, and tried again with the next upload.
    with SessionLocal() as db:
        db.add(DBIngestionJob(id="sweep", status="failed", group_id="app", saga=kb.sweep_saga("handbook")))
        db.commit()
    listed = client.get("/kb/documents?project_id=app", headers=KEY).json()["documents"]
    assert next(d for d in listed if d["doc_id"] == "handbook")["failed"] == 1
    last = upload("Handbook-2025.md", b"# Auth\n\nSaml.", doc_id="handbook")
    assert last["status"] == "success"

    # What an earlier upload still queues does not come back over the version that replaced it.
    from app.services.queue import decode
    from app.worker import _is_stale
    with SessionLocal() as db:
        payloads = {p["job_id"]: p for p in (decode(q.payload) for q in db.query(DBQueueItem))}
        assert db.query(DBKbDocumentChunk).filter_by(doc_id="handbook").count() == 1
    assert _is_stale(payloads[first["job_ids"][0]]), "a chunk of the version before"
    assert _is_stale(payloads[last["job_ids"][0]]) is None, "the chunk of the version that is there"


def check_two_uploads_at_once() -> None:
    from app.routes.memory import _take_in, _turn, upload_document

    async def names_at_once(*names: str) -> list:
        async def one(name):
            with SessionLocal() as db:
                return await upload_document(
                    project_id="app", file=SimpleNamespace(filename=name, file=io.BytesIO(name.encode())),
                    doc_id=None, title=None, force=False, api_user=SimpleNamespace(username="x"), db=db)
        return await asyncio.gather(*map(one, names), return_exceptions=True)

    # As one after the other: names that only the id takes for one get an id of their own.
    taken = asyncio.run(names_at_once("Đà Nẵng.md", "Da-Nang.md", "Đa Nang.md", "Đà Nẵng.md"))
    assert all(isinstance(r, dict) for r in taken), f"refused, and taken when it is sent again: {taken}"
    ids = [r["doc_id"] for r in taken]
    assert ids[0] == ids[3] and len(set(ids)) == 3, ids

    async def upload_at_once():
        async def one(name, body):
            async with _turn("app", "same"):
                with SessionLocal() as db:
                    return await _take_in(db, "app", "same", False, name, body, "", False, "x")
        return await asyncio.gather(
            one("a-b/same.md", b"# One\n\nfirst"), one("a/b/same.md", b"# Two\n\nsecond"),
            return_exceptions=True,
        )

    first, second = asyncio.run(upload_at_once())
    from app.models.database import engine
    assert engine.pool.checkedout() == 0, "an upload keeps its connection"
    assert first["status"] == "success" and getattr(second, "status_code", 0) == 409, (
        f"one of two documents was replaced without a word: {first}, {second}"
    )


def check_text_in_boxes() -> None:
    import docx
    from docx.oxml import parse_xml
    box = (
        '<w:p xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main" '
        'xmlns:mc="http://schemas.openxmlformats.org/markup-compatibility/2006" '
        'xmlns:wps="http://schemas.microsoft.com/office/word/2010/wordprocessingShape" '
        'xmlns:v="urn:schemas-microsoft-com:vml"><w:r><mc:AlternateContent>'
        '<mc:Choice Requires="wps"><w:drawing><wps:txbx><w:txbxContent><w:p><w:r><w:t>In a </w:t></w:r>'
        '<w:r><w:t>box</w:t></w:r></w:p></w:txbxContent></wps:txbx></w:drawing></mc:Choice>'
        '<mc:Fallback><w:pict><v:textbox><w:txbxContent><w:p><w:r><w:t>In a box</w:t></w:r></w:p>'
        '</w:txbxContent></v:textbox></w:pict></mc:Fallback></mc:AlternateContent></w:r></w:p>'
    )
    doc = docx.Document()
    doc.element.body.insert(0, parse_xml(box))
    w = 'xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"'
    doc.element.body.insert(0, parse_xml(
        f"<w:sdt {w}><w:sdtContent><w:p><w:r><w:t>Cover</w:t></w:r></w:p></w:sdtContent></w:sdt>"
    ))
    doc.element.body.insert(0, parse_xml(
        f'<w:sdt {w}><w:sdtPr><w:docPartObj><w:docPartGallery w:val="Table of Contents"/></w:docPartObj>'
        "</w:sdtPr><w:sdtContent><w:p><w:r><w:t>Contents</w:t></w:r></w:p></w:sdtContent></w:sdt>"
    ))
    doc.element.body.insert(2, parse_xml(
        f"<w:p {w}><w:r><w:t>eu</w:t><w:noBreakHyphen/><w:t>west</w:t><w:tab/></w:r><w:sdt><w:sdtContent><w:r><w:t>Ana</w:t></w:r>"
        "</w:sdtContent></w:sdt></w:p>"
    ))
    outer = doc.add_table(rows=1, cols=2)
    outer.cell(0, 0).text = "Region"
    outer.cell(0, 1).add_table(rows=1, cols=1).cell(0, 0).text = "eu-west-1"
    out = io.BytesIO()
    doc.save(out)
    assert kb.parse_document("a.docx", out.getvalue()) == "Cover\n\neu-west\tAna\n\nIn a box\n\nRegion | eu-west-1"


def check_headers_and_footers() -> None:
    """Each line that stands above or below the pages is told once, however many sections have it."""
    import docx
    from docx.oxml import parse_xml
    w = 'xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"'

    def number(shown: int) -> list:
        """The number of the page, as Word stores it with what it last showed."""
        return [parse_xml(f"<w:r {w}>{x}</w:r>") for x in (
            '<w:fldChar w:fldCharType="begin"/>', "<w:instrText> PAGE </w:instrText>",
            '<w:fldChar w:fldCharType="separate"/>', f"<w:t>{shown}</w:t>", '<w:fldChar w:fldCharType="end"/>')]

    doc = docx.Document()
    doc.add_paragraph("Rotate the key every 90 days.")
    for n, name in enumerate(("Handbook", "Handbook", "Appendix")):
        section = doc.sections[0] if n == 0 else doc.add_section()
        section.header.is_linked_to_previous = section.footer.is_linked_to_previous = False
        section.header.paragraphs[0].text = f"ACME {name}"
        section.footer.paragraphs[0].text = "Internal, page "
        section.footer.paragraphs[0]._p.extend(number(n + 3))
        pages = section.footer.add_paragraph("Page ")._p  # of which nothing is left to tell
        pages.extend([*number(n + 3), parse_xml(f'<w:r {w}><w:t xml:space="preserve"> of </w:t></w:r>'), *number(9)])
        section.footer.add_paragraph()._p.append(parse_xml(
            f'<w:fldSimple {w} w:instr=" PAGE "><w:r><w:t>{n + 3}</w:t></w:r></w:fldSimple>'))
    doc.add_section()  # has those of the section before
    doc.sections[0].first_page_header.paragraphs[0].text = "Not shown: the first page is like the others"
    doc.sections[1].different_first_page_header_footer = True
    doc.sections[1].first_page_header.is_linked_to_previous = False
    doc.sections[1].first_page_header.paragraphs[0].text = "Draft"
    out = io.BytesIO()
    doc.save(out)
    said = kb.parse_document("a.docx", out.getvalue())
    assert said == "ACME Handbook\n\nInternal, page\n\nDraft\n\nACME Appendix\n\nRotate the key every 90 days.", said
    # Some programs name a header that is not in the file. The rest is read all the same.
    lost = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(out.getvalue())) as whole, zipfile.ZipFile(lost, "w") as copy:
        for item in whole.namelist():
            data = whole.read(item)
            copy.writestr(item, re.sub(rb'(<w:headerReference [^>]*r:id=")[^"]*', rb"\1rId99", data)
                          if item == "word/document.xml" else data)
    assert kb.parse_document("a.docx", lost.getvalue()) == "Rotate the key every 90 days."
    empty = docx.Document()
    empty.sections[0].header.paragraphs[0].text = "ACME"
    out = io.BytesIO()
    empty.save(out)
    assert "no text" in refused("scan.docx", out.getvalue()), "pictures under a header were taken for a text"


def check_large_upload() -> None:
    """A file that is too large is refused on its way in, and not after it has filled the disk."""
    limit, settings.kb_max_upload_bytes = settings.kb_max_upload_bytes, 300_000
    read = 0

    def form(size: int):
        nonlocal read
        yield (b'--x\r\nContent-Disposition: form-data; name="project_id"\r\n\r\napp\r\n--x\r\n'
               b'Content-Disposition: form-data; name="file"; filename="big.txt"\r\n\r\n')
        for _ in range(size // 10_000):
            read += 10_000
            yield b"0123456789" * 1000
        yield b"\r\n--x--\r\n"

    async def send(size: int) -> int:
        nonlocal read
        read = 0
        parts, status = form(size), []

        async def receive():
            part = next(parts, None)
            return {"type": "http.request", "body": part or b"", "more_body": part is not None}

        async def answer(message):
            if message["type"] == "http.response.start":
                status.append(message["status"])

        await api({
            "type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": "POST", "scheme": "http",
            "path": "/kb/documents", "raw_path": b"/kb/documents", "query_string": b"", "root_path": "",
            "headers": [(b"content-type", b"multipart/form-data; boundary=x"),
                        (b"authorization", KEY["Authorization"].encode())],
            "client": ("127.0.0.1", 1), "server": ("t", 80),
        }, receive, answer)
        return status[0]

    try:
        assert asyncio.run(send(5_000_000)) == 413 and read < 400_000, f"{read} bytes were taken in first"
        assert asyncio.run(send(300_000)) == 200, "a file of just the size that is allowed"
        declared = client.post("/kb/documents", headers=KEY, data={"project_id": "app"},
                               files={"file": ("big.txt", b"x" * 400_000)})
        assert (declared.status_code, declared.json()["detail"]) == (
            413, "File is larger than the 300000 byte limit")
    finally:
        settings.kb_max_upload_bytes = limit


def check_community_forgets() -> None:
    """What is deleted is not told by the community of its entities either. A fact that only ended
    leaves it: that is what a community was, until it is made anew."""
    from app.services import forgetting

    asked = []

    async def execute_query(query, **params):
        asked.append((query, params))
        ends = query == forgetting._ENDS and [{
            "uuid": "0" * 32, "fact": "x", "nodes": ["a", "b"], "episodes": ["e"], "current": True,
            "communities": ["c2", "c1", "c1"],
        }]
        return SimpleNamespace(records=ends or [])

    graph = SimpleNamespace(
        driver=SimpleNamespace(execute_query=execute_query),
        edges=SimpleNamespace(entity=SimpleNamespace(delete_by_uuids=nothing)),
    )
    for do, cleared in ((forgetting.delete_facts, [["c1", "c2"]]), (forgetting.forget_ended, [])):
        asked.clear()
        asyncio.run(do(graph, ["0" * 32]))
        assert [p["uuids"] for q, p in asked if q == forgetting._FORGET_COMMUNITIES] == cleared, do


def check_stop() -> None:
    """The counts are written before a job that is still running is waited for: the process may be
    killed meanwhile. And once more after it."""
    from app import main as service_main

    did = []

    async def graph(**_):
        async def close():
            did.append("close")
        return SimpleNamespace(driver=Driver(), embedder=None, close=close)

    kept = {n: getattr(service_main, n) for n in ("init_graphiti", "start_workers", "stop_workers", "flush_token_usage")}
    service_main.init_graphiti = graph
    service_main.start_workers = lambda: []
    service_main.stop_workers = lambda _: did.append("wait")
    service_main.flush_token_usage = lambda force: did.append("count")

    async def run():
        async with service_main.lifespan(api):
            pass

    try:
        asyncio.run(run())
    finally:
        for name, value in kept.items():
            setattr(service_main, name, value)
    assert did == ["count", "wait", "count", "close"], did


def check_other_machines() -> None:
    from app.models.database import DBWorkItem
    from app.services.work import KEEP, replace_item
    with SessionLocal() as db:
        replace_item(db, "app", "session", "gone", deleted=True)
        for i in range(KEEP["session"] + 5):
            replace_item(db, "app", "session", f"s{i}", content="x")
        db.commit()
        rows = db.query(DBWorkItem).filter_by(project_id="app", kind="session")
        assert rows.filter_by(deleted=False).count() == KEEP["session"]
        assert rows.filter_by(item_id="gone").count() == 1, "nobody hears that it was deleted"


def check_models() -> None:
    from app.worker import _away_error
    unknown = type("NotFound", (Exception,), {"status_code": 404})("The model `x` does not exist")
    assert _away_error(unknown), "a wrong model name in the settings costs the messages"

    from app.routes import memory
    asked = []

    async def search(*_, query_vector=None):
        asked.append(query_vector)
        if query_vector:
            raise RuntimeError("Vectors must have the same length")
        return "found by words"

    async def create(input_data):
        return [0.1, 0.2]

    kept, memory.graphiti_search = memory.graphiti_search, search
    try:
        found = asyncio.run(memory._search_graph(
            SimpleNamespace(embedder=SimpleNamespace(create=create), clients=None), "q", ["app"],
            memory.EDGE_HYBRID_SEARCH_RRF, 5, None,
        ))
    finally:
        memory.graphiti_search = kept
    assert found == ("found by words", None) and asked == [[0.1, 0.2], None]


def check_numbers() -> None:
    big = 2**63
    for url in (f"/projects/app/facts/feed?after={big}", f"/projects/app/work?after={big}",
                f"/code/app/{'a' * 32}/files?offset={big}"):
        assert client.get(url, headers=KEY).status_code == 422, url
    from app.models.schemas import SearchRequest
    ask = {"project_id": "app", "query": "q"}
    odd = client.post("/memory/search", headers=KEY, json={**ask, "search_type": "everything"})
    assert odd.status_code == 422, "an unknown kind of search was answered as another one"
    long = client.post("/auth/login", json={"username": "x" * 10**6, "password": "p"})
    assert long.status_code == 422, "anybody could fill the database with names"
    assert [SearchRequest(**ask, num_results=n).num_results for n in (-1, 0, 10, 10**9)] == [1, 1, 10, 200]


def check_code() -> None:
    assert code_index._lucene_query("x") == "x" and code_index._lucene_query("get x") == "get"
    line = {"chunk_index": 0, "start_line": 10**9, "end_line": 10**9}
    assert code_index._chunk_problem([line]) and not code_index._chunk_problem([{**line, "start_line": 1, "end_line": 2}])
    from app.routes.code import CodeRawFilePayload
    assert CodeRawFilePayload(rel_path="a.go", content="a\ud800b").content == "a\ufffdb"
    parsed = code_ast.parse_file_ast("a.py", "def tính_tổng(a):\n    return a\n\ndef main():\n    tính_tổng(1)\n")
    assert any("tính_tổng" in c.calls for c in parsed.chunks), "a call with a Vietnamese name"


def check_facts() -> None:
    apart, whole = unicodedata.normalize("NFD", "Hà Nội"), unicodedata.normalize("NFC", "Hà Nội")
    assert apart != whole and facts._key(apart) == facts._key(whole)
    from app.models.schemas import Fact
    said = Fact(id="0" * 8 + "-0000-4000-8000-" + "0" * 12, subject=apart, relation="R", object="o",
                fact=apart, valid_at="2026-01-01T00:00:00Z")
    assert said.fact == said.subject == whole, "stored in another way than questions are typed"


def check_hook() -> None:
    missing = set(code_index.SECRET_NAME_PATTERNS) - set(hook.SECRET_PATTERNS)
    assert not missing, f"the hook sends files that the server refuses for their names: {missing}"
    home = TMP / "home"
    (home / ".config/memory-zone").mkdir(parents=True)
    (home / ".config/memory-zone/env").write_text("MZ_URL=http://file\nMZ_API_KEY=file\n")
    repo = TMP / "shop__api"
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    before = dict(os.environ)
    os.environ.update(HOME=str(home), MEMORY_ZONE_URL="http://environment", MEMORY_ZONE_API_KEY="environment")
    try:
        cfg = hook.load_config(repo)
    finally:
        os.environ.clear()
        os.environ.update(before)
    assert (cfg["url"], cfg["api_key"]) == ("http://environment", "environment"), cfg["url"]
    assert "__" not in cfg["project_id"], cfg["project_id"]

    tool = TMP / "my $(touch ran)" / "hook.py"
    hook.install_git_hooks(repo, "p", script_path=tool)
    line = (repo / ".git/hooks/post-commit").read_text()
    assert f"'{tool.resolve()}'" in line, f"the shell runs what is in the path: {line}"

    sent = []
    said = '{"last_assistant_message": "' + "the same words " * 10 + '"}'
    for project in ("shop", "billing", "shop"):
        out = hook.handle_claude_stop(
            said, cache_dir=TMP / "cache",
            cfg_loader=lambda *_, p=project: {**cfg, "project_id": p},
            transport=lambda *a: (sent.append(a), (200, {}))[1],
        )
        last = out["status"]
    assert last == "duplicate" and len({str(s) for s in sent}) >= 2, "a second project was a duplicate"


def main() -> None:
    start()
    token = check_sign_in()
    check_revoked_key_stays_revoked(token)
    check_neighbours()
    check_half_characters({"Authorization": f"Bearer {token}"})
    for check in (check_guesses_from_everywhere, check_empty_password, check_every_body_has_a_limit,
                  check_upload_without_room, check_ids_with_a_path, check_messages, check_documents,
                  check_two_uploads_at_once, check_text_in_boxes, check_headers_and_footers, check_large_upload,
                  check_community_forgets, check_other_machines, check_models, check_numbers, check_code,
                  check_facts, check_hook, check_stop):
        check()
        print(f"ok: {check.__name__[6:].replace('_', ' ')}")
    print("test_misuse: OK")


if __name__ == "__main__":
    main()
