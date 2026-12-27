"""Rows of the work that machines share (see DBWorkItem). The caller commits."""

from app.models.database import DBWorkItem

# How many items of a kind a project keeps; the oldest are let go. The machine that made one
# still has it.
KEEP = {"session": 200, "plan": 500, "summary": 2000, "note": 500}


def replace_item(db, project_id: str, kind: str, item_id: str, **values) -> int:
    """Put an item in the place of the one with its id, under a new seq, which it returns."""
    same_kind = db.query(DBWorkItem).filter_by(project_id=project_id, kind=kind)
    same_kind.filter_by(item_id=item_id).delete(synchronize_session=False)
    row = DBWorkItem(project_id=project_id, kind=kind, item_id=item_id, **values)
    db.add(row)
    db.flush()
    oldest_out = (
        same_kind.order_by(DBWorkItem.seq.desc()).offset(KEEP[kind]).limit(1)
        .with_entities(DBWorkItem.seq).scalar()
    )
    if oldest_out is not None:
        same_kind.filter(DBWorkItem.seq <= oldest_out).delete(synchronize_session=False)
    return row.seq


def forget_summaries(db, project_id: str) -> int:
    """Summaries are memory, so they go with it. Their rows stay, to tell the machines."""
    rows = db.query(DBWorkItem.item_id).filter_by(
        project_id=project_id, kind="summary", deleted=False
    ).all()
    for (item_id,) in rows:
        replace_item(db, project_id, "summary", item_id, deleted=True)
    return len(rows)
