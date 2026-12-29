"""Self-check for the work that machines share. Run with: python -m app.test_work

Uses SQLite and the real app, so it needs no Neo4j, LLM or embedder, as the feature needs none.
"""

import asyncio
import os
import tempfile

os.environ.setdefault("NEO4J_PASSWORD", "x")
os.environ.setdefault("ADMIN_PASSWORD", "x")
os.environ.setdefault("JWT_SECRET_KEY", "t" * 32)
os.environ["DATABASE_URL"] = f"sqlite:///{os.path.join(tempfile.mkdtemp(), 'work.db')}"

from fastapi.testclient import TestClient  # noqa: E402
from sqlalchemy import event  # noqa: E402

from app.auth import verify_caller  # noqa: E402
from app.main import create_app  # noqa: E402
from app.models.database import (  # noqa: E402
    Base, DBProject, DBUser, DBWorkItem, SessionLocal, engine, number_anew,
)
from app.routes.projects import delete_project, flush_project_memory  # noqa: E402
from app.services import work  # noqa: E402
from app.test_flush import _FakeGraphiti  # noqa: E402


def main() -> None:
    Base.metadata.create_all(bind=engine)
    db = SessionLocal()
    user = DBUser(username="worker", hashed_password="x", role="admin")
    db.add_all([user, DBProject(id="p", name="p"), DBProject(id="q", name="q")])
    db.commit()
    app = create_app()
    api = TestClient(app)
    assert api.get("/projects/p/work").status_code in (401, 403), "no key, no work"
    app.dependency_overrides[verify_caller] = lambda: user

    def put(project, kind, item, content="body", **more):
        r = api.put(f"/projects/{project}/work/{kind}/{item}", json={"content": content, **more})
        assert r.status_code == 200, (r.status_code, r.text)
        return r.json()["seq"]

    def changes(project="p", after=0, **query):
        r = api.get(f"/projects/{project}/work", params={"after": after, **query})
        assert r.status_code == 200, r.text
        return r.json()

    # A list says what there is, and sends only small content along.
    put("p", "session", "s1", "a long conversation", title="Fix the login", meta={"machine": "mac"})
    put("p", "summary", "e1", "short")
    put("q", "session", "s1", "of another project")
    page = changes(inline=10)
    assert [(i["kind"], i["id"], i["content"]) for i in page["items"]] == [
        ("session", "s1", None), ("summary", "e1", "short"),
    ], page
    assert page["items"][0]["title"] == "Fix the login"
    assert page["items"][0]["meta"] == {"machine": "mac"}
    assert page["items"][0]["size"] == len("a long conversation")
    one = api.get("/projects/p/work/session/s1").json()
    assert one["content"] == "a long conversation", one

    # A change comes again under a new seq, once; so does a deletion.
    seen = page["next_after"]
    put("p", "session", "s1", "longer")
    put("p", "session", "s1", "longest")
    page = changes(after=seen)
    assert [(i["id"], i["size"]) for i in page["items"]] == [("s1", len("longest"))], page
    seen = page["next_after"]
    assert api.delete("/projects/p/work/session/s1").json()["seq"] > seen
    page = changes(after=seen, inline=10)
    assert [(i["id"], i["deleted"], i["content"]) for i in page["items"]] == [("s1", True, "")], page
    assert api.get("/projects/p/work/session/s1").status_code == 404
    assert api.delete("/projects/p/work/session/s1").json()["seq"] is None, "deleted twice"
    assert api.get("/projects/q/work/session/s1").json()["content"] == "of another project"

    # Pages: nothing is skipped, and a position from before a restored backup is too high.
    page = changes(limit=1)
    assert page["has_more"] and len(page["items"]) == 1
    end = changes(after=page["next_after"])
    assert not end["has_more"] and len(end["items"]) == 1
    assert changes(after=end["next_after"])["next_after"] == end["next_after"]
    assert changes(after=10_000)["next_after"] == end["next_after"]

    # What does not fit is refused, not cut.
    for path, body, want in (
        ("/projects/none/work/session/s1", {"content": "x"}, 404),
        ("/projects/p/work/secret/s1", {"content": "x"}, 422),
        ("/projects/p/work/session/..%2Fx", {"content": "x"}, (404, 422)),
        ("/projects/p/work/session/s1", {"content": ""}, 422),
        ("/projects/p/work/session/s1", {"content": "x", "meta": {"a": "x" * 20_000}}, 422),
        ("/projects/p/work/session/s1", {"content": "x" * (8 << 20)}, 413),
    ):
        got = api.put(path, json=body).status_code
        assert got == want or isinstance(want, tuple) and got in want, (path, got)

    # A note is a line; taken back, the other machines hear of it.
    seen = put("q", "note", "n1", "- short answers")
    page = changes("q", after=seen - 1, inline=100)
    assert [i["content"] for i in page["items"]] == ["- short answers"], page
    api.delete("/projects/q/work/note/n1")
    assert [i["deleted"] for i in changes("q", after=seen)["items"]] == [True]

    # The oldest are let go.
    keep, work.KEEP["plan"] = work.KEEP["plan"], 2
    for n in range(4):
        put("p", "plan", f"plan-{n}")
    assert [i["id"] for i in changes()["items"] if i["kind"] == "plan"] == ["plan-2", "plan-3"]
    work.KEEP["plan"] = keep

    # One of those is deleted by the machine that made it: the others have it still, and hear of it.
    seen = changes()["next_after"]
    assert api.delete("/projects/p/work/plan/plan-0").json()["seq"] > seen
    assert [(i["id"], i["deleted"]) for i in changes(after=seen)["items"]] == [("plan-0", True)]
    assert api.delete("/projects/p/work/plan/plan-0").json()["seq"] is None, "deleted twice"
    assert api.delete("/projects/none/work/plan/plan-0").json()["seq"] is None

    # To forget many costs no more statements than to forget a few: they hold the lock for writing.
    for n in range(40):
        put("q", "summary", f"many-{n}")
    seen, asked = changes("q")["next_after"], []
    event.listen(engine, "before_cursor_execute", lambda *a: asked.append(a[2]))
    assert work.forget_items(db, "q", ("summary",)) == 40 and work.forget_items(db, "q", ("summary",)) == 0
    db.commit()
    assert len(asked) < 10, f"{len(asked)} statements"
    gone = [i["id"] for i in changes("q", after=seen)["items"] if i["deleted"]]
    assert gone == [f"many-{n}" for n in range(40)], gone

    # A flush takes the summaries, which are memory, and says so; a deleted project keeps no
    # content, but tells a machine that comes back after a project of that name was made again.
    seen = changes()["next_after"]
    graph = _FakeGraphiti()
    asyncio.run(flush_project_memory("p", confirm="p", graphiti=graph, caller=user, db=db))
    assert [(i["id"], i["deleted"]) for i in changes(after=seen)["items"]] == [("e1", True)]
    assert {i["kind"] for i in changes()["items"] if not i["deleted"]} == {"plan"}
    asyncio.run(delete_project("p", confirm="p", graphiti=graph, admin_user=user, db=db))
    assert api.get("/projects/p/work").status_code == 404
    db.add(DBProject(id="p", name="p"))
    db.commit()
    put("p", "plan", "new", "content")
    page = changes(after=seen, inline=100)
    left = {(i["id"], i["deleted"], i["content"]) for i in page["items"]}
    assert ("new", False, "content") in left and len(left) > 2, left
    assert all(d and not c for i, d, c in left if i != "new"), left

    # A machine that has read further than a restored backup is told so, whatever came since.
    number_anew()
    backup = put("p", "plan", "in-the-backup")
    lost = put("p", "plan", "after-it")
    db.query(DBWorkItem).filter_by(item_id="after-it").delete()
    db.commit()
    number_anew()
    since = put("p", "plan", "since")
    assert since > lost and changes(after=lost)["next_after"] == backup
    assert changes(after=backup)["next_after"] == since == changes(after=since)["next_after"]

    db.close()
    print("test_work: OK")


if __name__ == "__main__":
    main()
