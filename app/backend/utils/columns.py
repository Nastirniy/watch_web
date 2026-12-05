"""Typed shapes of model columns in SQL expressions.

SQLModel types a column attribute as its Python value (`Model.is_deleted` is a `bool`, `Model.id` an `int`), so an
expression over it does not type-check; `col()` from sqlmodel gives the column its SQL type and returns the same
object at runtime, so the SQL text is unchanged. The frequent shapes get a helper here that hides the `col()`.
Only sqlalchemy and sqlmodel are imported: models, filters and services can all use it without an import cycle.
"""
from typing import Any, Protocol

from sqlalchemy import false
from sqlalchemy.orm import QueryableAttribute
from sqlalchemy.sql.elements import ColumnElement
from sqlmodel import col


class Archivable(Protocol):
    """A model with the archive flag (the archiving rule: is_deleted, never a hard delete)"""
    is_deleted: bool


def not_archived(model: type[Archivable]) -> ColumnElement[bool]:
    """The rows of model that are not archived: `is_deleted = false`, the text `Model.is_deleted == false()` gives"""
    return col(model.is_deleted) == false()


def mapped_attribute(attribute: object) -> QueryableAttribute[Any]:
    """A mapped attribute of a model class (a column or a relationship) as the ORM loader options take it
    (`selectinload`, `load_only`, `contains_eager`); SQLModel types it as its Python value. Anything else is a
    TypeError, as col() refuses what is not a column."""
    if not isinstance(attribute, QueryableAttribute):
        raise TypeError(f"Not a mapped attribute: {attribute!r}")
    return attribute
