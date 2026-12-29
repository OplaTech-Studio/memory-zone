"""Rows of the work that machines share (see DBWorkItem). The caller commits."""

from sqlalchemy import insert

from app.models.database import DBWorkItem

# How many items of a kind a project keeps; the oldest are let go. The machine that made one
# still has it.
KEEP = {"session": 200, "plan": 500, "summary": 2000, "note": 500}
# Of deleted ones only the id is left. They are counted apart, or a machine that was off while
# others were made would never hear that it has to delete its copy.
KEEP_DELETED = 5000


def replace_item(db, project_id: str, kind: str, item_id: str, **values) -> int:
    """Put an item in the place of the one with its id, under a new seq, which it returns."""
    db.query(DBWorkItem).filter_by(project_id=project_id, kind=kind, item_id=item_id).delete(
        synchronize_session=False
    )
    row = DBWorkItem(project_id=project_id, kind=kind, item_id=item_id, **values)
    db.add(row)
    db.flush()
    _let_go(db, project_id, kind)
    return row.seq


def _let_go(db, project_id: str, kind: str) -> None:
    for deleted, keep in ((False, KEEP[kind]), (True, KEEP_DELETED)):
        some = db.query(DBWorkItem).filter_by(project_id=project_id, kind=kind, deleted=deleted)
        oldest_out = (
            some.order_by(DBWorkItem.seq.desc()).offset(keep).limit(1)
            .with_entities(DBWorkItem.seq).scalar()
        )
        if oldest_out is not None:
            some.filter(DBWorkItem.seq <= oldest_out).delete(synchronize_session=False)


def forget_items(db, project_id: str, kinds=tuple(KEEP)) -> int:
    """Delete the items of these kinds. Their rows stay without content, to tell the machines."""
    there = db.query(DBWorkItem).filter(
        DBWorkItem.project_id == project_id, DBWorkItem.kind.in_(kinds), DBWorkItem.deleted.is_(False)
    )
    rows = there.order_by(DBWorkItem.seq).with_entities(DBWorkItem.kind, DBWorkItem.item_id).all()
    if not rows:
        return 0
    # All at once: one after the other, thousands of them kept every other write waiting until it failed.
    there.delete(synchronize_session=False)
    db.execute(insert(DBWorkItem), [
        {"project_id": project_id, "kind": kind, "item_id": item_id, "deleted": True}
        for kind, item_id in rows
    ])
    for kind in kinds:
        _let_go(db, project_id, kind)
    return len(rows)
