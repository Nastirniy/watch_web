"""The version of the scope tree: one row of scope_tree_changes per transaction that changes the tree (migration 044).

The tree is every group (parent, archived flag, kind) and every post (group, archived flag): auth/context.py
load_scope_tree. A transaction changes it when it inserts or deletes a post or a group, or changes posts.group_id,
posts.is_deleted, scope_groups.parent_id, scope_groups.is_deleted or scope_groups.kind. Such a transaction inserts one
row here, in the transaction of the change, so the row is visible exactly when the change is.

Every ORM flush goes through the before_flush hook below (registered on every Session by
configure_scope_tree_changes, called from app.backend.models): it looks at the new, deleted and changed posts and
groups and adds the row itself, once per transaction (once per savepoint that is still open). A core statement on
posts or scope_groups (update(Post), delete(ScopeGroup), insert(...)) bypasses the flush: one that touches those
columns calls note_scope_tree_change(session) in the same transaction (tests/infra/test_scope_tree_writes.py scans
app/backend for them).

The version a reader compares is read in its own snapshot (auth/tree/cache.py): MAX(id) and COUNT(*) + SUM(removed),
the number of rows ever committed. An insert never conflicts with another (no counter row, no hot row, no lock order),
and the count sees a late commit (an id taken before a higher one and committed after it) that leaves MAX where it
was. The media worker removes old rows (services/scope/tree_changes.py) and, in the same transaction, inserts one row
whose removed holds the rows it removed (and what they carried in removed): the number of rows ever committed never
goes back, so two snapshots with the same number saw the same committed changes. The rows are never updated.

No foreign key and no index but the primary key, like outbox_events: every insert would pay for each one.
"""
from datetime import datetime
from typing import Any, Dict, Iterable, Optional, Tuple

from sqlalchemy import BigInteger, Column, DateTime, Integer, event, func, inspect
from sqlalchemy.orm import Session, SessionTransaction, UOWTransaction
from sqlmodel import Field, SQLModel

from app.backend.models.post import Post
from app.backend.models.scope_group import ScopeGroup


class ScopeTreeChange(SQLModel, table=True):
    """One per transaction that changed the scope tree, plus one per purge; read only as aggregates. Migration 044
    creates id as BIGINT UNSIGNED and created_at as DATETIME(6) with the database clock in UTC (UTC_TIMESTAMP(6))."""
    __tablename__ = "scope_tree_changes"

    # the type of a stored row: None only until the insert's flush
    id: int = Field(default=None, sa_column=Column(
        BigInteger().with_variant(Integer, "sqlite"), primary_key=True, autoincrement=True))
    # 0 for a change; on a row of the purge: the rows it removed plus their removed
    removed: int = Field(default=0, sa_column=Column(BigInteger().with_variant(Integer, "sqlite"), nullable=False,
                                                     server_default="0"))
    created_at: Optional[datetime] = Field(default=None, sa_column=Column(
        DateTime(timezone=False), nullable=False, server_default=func.now()))


# The columns of the tree, per model: a change of any of them changes what load_scope_tree reads
TREE_COLUMNS: Dict[type, Tuple[str, ...]] = {
    Post: ("group_id", "is_deleted"),
    ScopeGroup: ("parent_id", "is_deleted", "kind"),
}
# session.info key: the transaction (or savepoint) that holds this session's row of scope_tree_changes
_HOLDER = "scope_tree_change_holder"


def _innermost(session: Session) -> Optional[SessionTransaction]:
    return session.get_nested_transaction() or session.get_transaction()


def changed_tree_in_transaction(session: Session) -> bool:
    """Whether the open transaction of this session holds a row of scope_tree_changes it wrote: its own tree is ahead
    of every other snapshot (auth/tree/cache.py then reads the tree from the database and caches nothing). A savepoint
    rolled back took its row with it: it is no longer on the chain of open transactions."""
    holder = session.info.get(_HOLDER)
    transaction = _innermost(session)
    while transaction is not None:
        if transaction is holder:
            return True
        transaction = transaction.parent
    return False


def _tree_changes(instances: Iterable[Any], dirty: bool) -> bool:
    for instance in instances:
        columns = TREE_COLUMNS.get(type(instance))
        if columns is None:
            continue
        if not dirty:
            return True
        attributes = inspect(instance).attrs
        if any(attributes[name].history.has_changes() for name in columns):
            return True
    return False


def note_scope_tree_change(session: Any) -> None:
    """A core statement of this transaction changed the tree (posts or scope_groups, the columns of TREE_COLUMNS, a
    row inserted or deleted): add the row of the transaction. Call it next to the statement, before the commit. Takes
    an AsyncSession or a Session; the flush that writes the row marks the transaction (before_flush below)."""
    session.add(ScopeTreeChange())


def _before_flush(session: Session, flush_context: UOWTransaction, instances: Optional[Any]) -> None:
    if any(isinstance(instance, ScopeTreeChange) for instance in session.new):
        session.info[_HOLDER] = _innermost(session)
        return
    if changed_tree_in_transaction(session):
        return
    if (_tree_changes(session.new, dirty=False) or _tree_changes(session.deleted, dirty=False)
            or _tree_changes(session.dirty, dirty=True)):
        session.add(ScopeTreeChange())
        session.info[_HOLDER] = _innermost(session)


def configure_scope_tree_changes() -> None:
    """Register the hook on every Session (the sync session under each AsyncSession included); once"""
    if not event.contains(Session, "before_flush", _before_flush):
        event.listen(Session, "before_flush", _before_flush)
