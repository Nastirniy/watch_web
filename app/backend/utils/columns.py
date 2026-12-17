"""Typed shapes of model columns in SQL expressions.

SQLModel types a column attribute as its Python value (`Model.is_deleted` is a `bool`, `Model.id` an `int`), so an
expression over it does not type-check; `col()` from sqlmodel gives the column its SQL type and returns the same
object at runtime, so the SQL text is unchanged. The frequent shapes get a helper here that hides the `col()`.
The select helpers give session.exec a typed sqlmodel Select where select() has none: select_columns past four
columns (same SQL), select_row for one column read as rows (same SQL), union_rows over a UNION (one statement, the
union as a derived table); QueryT is the type of a helper that narrows a select and returns it. table_of gives the
Table of a table model for Core statements (SQLModel does not type `Model.__table__`).
Only sqlalchemy and sqlmodel are imported: models, filters and services can all use it without an import cycle.
"""
from typing import Any, Protocol, TypeVar

from sqlalchemy import Table, false
from sqlalchemy import inspect as sa_inspect
from sqlalchemy.orm import QueryableAttribute
from sqlalchemy.sql.elements import ColumnElement
from sqlalchemy.sql.selectable import CompoundSelect
from sqlalchemy.sql.selectable import Select as CoreSelect
from sqlmodel import SQLModel, col
from sqlmodel.sql.expression import Select

T = TypeVar("T")
# The query a helper narrows: a select of any shape (sqlmodel's select() included), returned as the same type
QueryT = TypeVar("QueryT", bound=CoreSelect[Any])


class Archivable(Protocol):
    """A model with the archive flag (the archiving rule: is_deleted, never a hard delete)"""
    is_deleted: bool


def not_archived(model: type[Archivable]) -> ColumnElement[bool]:
    """The rows of model that are not archived: `is_deleted = false`, the text `Model.is_deleted == false()` gives"""
    return col(model.is_deleted) == false()


def table_of(model: type[SQLModel]) -> Table:
    """The Table of a table model (`Model.__table__`, the mapper's local table), as Core statements take it
    (`delete(table)`, `table.c`). A class that is not mapped raises sqlalchemy.exc.NoInspectionAvailable; one mapped
    to anything but one Table is a TypeError."""
    table = sa_inspect(model, raiseerr=True).local_table
    if not isinstance(table, Table):
        raise TypeError(f"{model!r} is not mapped to one table")
    return table


def mapped_attribute(attribute: object) -> QueryableAttribute[Any]:
    """A mapped attribute of a model class (a column or a relationship) as the ORM loader options take it
    (`selectinload`, `load_only`, `contains_eager`); SQLModel types it as its Python value. Anything else is a
    TypeError, as col() refuses what is not a column."""
    if not isinstance(attribute, QueryableAttribute):
        raise TypeError(f"Not a mapped attribute: {attribute!r}")
    return attribute


# sqlmodel's select() is typed for up to four columns; a row of more is built by this one
SELECT_TYPED_COLUMNS = 4


def select_columns(*columns: Any) -> Select[*tuple[Any, ...]]:
    """The select of a row of more than four columns: the Select sqlmodel's select() builds for two or more (same
    statement, same SQL), its rows typed Any (Row objects: by position or by name), which session.exec and the row
    locks take. Up to four columns select() itself types each value: four or fewer here is a TypeError."""
    if len(columns) <= SELECT_TYPED_COLUMNS:
        raise TypeError(f"select_columns is for more than {SELECT_TYPED_COLUMNS} columns: use select()")
    return Select(*columns)


def select_row(column: ColumnElement[T]) -> Select[T]:
    """The select of one column read as rows (Row objects, row[0]) alone or inside a UNION: sqlmodel's select() of
    one column is a SelectOfScalar, which session.exec reads as scalars. The class select() builds for two columns
    or more, the SQL of select(column)."""
    return Select(column)


def union_rows(compound: CompoundSelect) -> Select[*tuple[Any, ...]]:
    """The rows of a UNION / UNION ALL as a select session.exec takes (sqlmodel types exec for no compound select):
    SELECT <its columns> FROM (<the union>) AS anon_1, one statement, the same rows (duplicates as the union keeps
    them). Rows by position or by name (session.exec types the result as a TupleResult, which has no typed
    `.scalars()`: read row[0] for the first column). An ORDER BY or LIMIT on the compound stays inside the derived
    table and does not order the outer rows: sort in the caller."""
    return Select(*compound.subquery().c)
