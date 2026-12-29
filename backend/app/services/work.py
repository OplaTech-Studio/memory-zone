"""Rows of the work that machines share (see DBWorkItem). The caller commits."""

from app.models.database import DBWorkItem

# How many items of a kind a project keeps; the oldest are let go. The machine that made one
# still has it.
KEEP = {"session": 200, "plan": 500, "summary": 2000, "note": 500}
# Of deleted ones only the id is left. They are counted apart, or a machine that was off while
# others were made would never hear that it has to delete its copy.
KEEP_DELETED = 5000


def replace_item(db, project_id: str, kind: str, item_id: str, **values) -> int:
    """Put an item in the place of the one with its id, under a new seq, which it returns."""
    same_kind = db.query(DBWorkItem).filter_by(project_id=project_id, kind=kind)
    same_kind.filter_by(item_id=item_id).delete(synchronize_session=False)
    row = DBWorkItem(project_id=project_id, kind=kind, item_id=item_id, **values)
    db.add(row)
    db.flush()
    for deleted, keep in ((False, KEEP[kind]), (True, KEEP_DELETED)):
        some = same_kind.filter(DBWorkItem.deleted.is_(deleted))
        oldest_out = (
            some.order_by(DBWorkItem.seq.desc()).offset(keep).limit(1)
            .with_entities(DBWorkItem.seq).scalar()
        )
        if oldest_out is not None:
            some.filter(DBWorkItem.seq <= oldest_out).delete(synchronize_session=False)
    return row.seq


def forget_items(db, project_id: str, kinds=tuple(KEEP)) -> int:
    """Delete the items of these kinds. Their rows stay without content, to tell the machines."""
    rows = db.query(DBWorkItem.kind, DBWorkItem.item_id).filter(
        DBWorkItem.project_id == project_id, DBWorkItem.kind.in_(kinds), DBWorkItem.deleted.is_(False)
    ).all()
    for kind, item_id in rows:
        replace_item(db, project_id, kind, item_id, deleted=True)
    return len(rows)
