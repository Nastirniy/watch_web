"""
SimpleFilterEngine - Applies the criteria of a filter service to queries
Every service declares its criteria as a frozen dataclass extending ListCriteria
"""

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from enum import Enum
from typing import Any, ClassVar, FrozenSet, Generic, List, Optional, Sequence, Set, Type, TypeVar, Union, overload

from pydantic import BaseModel
from sqlalchemy import inspect as sa_inspect
from sqlalchemy import or_
from sqlalchemy.exc import NoInspectionAvailable
from sqlalchemy.orm import class_mapper
from sqlalchemy.sql.elements import ColumnElement, SQLCoreOperations
from sqlalchemy.sql.selectable import Select
from sqlmodel import SQLModel

from app.backend.enums.general import SortOrder
from app.backend.utils.columns import not_archived
from app.backend.utils.datetime_utils import as_utc

C = TypeVar("C")

# A column, or any SQL expression a filter compares (a CASE, a correlated subquery): col(Model.x) for a model column
Column = SQLCoreOperations[Any]
# A bound of a range filter: times, numbers (int is accepted where float is)
RangeBound = Union[datetime, Decimal, float]

LIKE_ESCAPE = "\\"


@dataclass(frozen=True, kw_only=True)
class ListCriteria:
    """Pagination and sorting of a list; every filter service extends it with what it filters by"""
    page: int = 1
    page_size: int = 50
    sort_by: Optional[str] = None
    sort_order: SortOrder = SortOrder.ASCENDING

    @property
    def offset(self) -> int:
        return (self.page - 1) * self.page_size


CriteriaT = TypeVar("CriteriaT", bound=ListCriteria)
# The query a filter narrows: a select of any shape (sqlmodel's select() included); every helper returns the same type
QueryT = TypeVar("QueryT", bound=Select[Any])


def as_criteria(criteria_class: Type[C], params: Union[C, BaseModel]) -> C:
    """The criteria of a service from the query model of an API version (the same field names). A field the
    service does not know is a TypeError, never a silently ignored filter; a version whose names differ
    builds the criteria itself. Anything else than the criteria or a query model is a TypeError too."""
    if isinstance(params, criteria_class):
        return params
    if not isinstance(params, BaseModel):
        raise TypeError(f"{type(params).__name__} is neither {criteria_class.__name__} nor a query model")
    return criteria_class(**params.model_dump())


@overload
def stored_value(value: Enum) -> Any: ...
@overload
def stored_value(value: C) -> C: ...
def stored_value(value: object) -> object:
    """The value a column holds for a criteria value: enums are stored as their value"""
    return value.value if isinstance(value, Enum) else value


def _get_model_columns(model: Optional[Type[Any]]) -> Set[str]:
    """Get all column names from a SQLModel class"""
    if model is None:
        return set()
    if hasattr(model, '__table__'):
        columns = {c.name for c in model.__table__.columns}
        # Mapper-level column properties (e.g. presence values attached in models/presence_properties.py)
        try:
            columns |= {attr.key for attr in sa_inspect(model).column_attrs}
        except NoInspectionAvailable:
            pass
        return columns
    if hasattr(model, 'model_fields'):
        return set(model.model_fields.keys())
    return set()


class SimpleFilterEngine(Generic[CriteriaT]):
    """
    Base engine for applying simple filter params to SQLModel queries.
    Subclasses implement apply_filters() for each entity; a subclass names its criteria class as the type argument
    (`SimpleFilterEngine[TagCriteria]`) and in CRITERIA.

    SORTABLE_FIELDS are validated against MODEL columns at import time.
    If a field listed in SORTABLE_FIELDS does not exist on MODEL,
    an AttributeError is raised immediately.

    CRITERIA - the criteria dataclass of this service; criteria() converts a query model into it.
    EXPRESSION_SORTABLE - entries of SORTABLE_FIELDS that are not MODEL columns; the
    subclass builds their ORDER BY expression in _sort_expression().
    """

    MODEL: ClassVar[Type[SQLModel]]     # every service sets both
    CRITERIA: Type[CriteriaT]
    SORTABLE_FIELDS: List[str] = []
    EXPRESSION_SORTABLE: List[str] = []

    def __init_subclass__(cls, **kwargs: Any) -> None:
        """Validate SORTABLE_FIELDS against MODEL when subclass is defined"""
        super().__init_subclass__(**kwargs)
        model = getattr(cls, "MODEL", None)
        if model is not None and cls.SORTABLE_FIELDS:
            model_columns = _get_model_columns(model)
            if model_columns:
                invalid = [f for f in cls.SORTABLE_FIELDS if f not in model_columns and f not in cls.EXPRESSION_SORTABLE]
                if invalid:
                    raise AttributeError(
                        f"{cls.__name__}.SORTABLE_FIELDS contains fields "
                        f"not found on {model.__name__}: {invalid}. "
                        f"Available columns: {sorted(model_columns)}"
                    )

    @classmethod
    def criteria(cls, params: Union[CriteriaT, BaseModel]) -> CriteriaT:
        """The criteria of this service from a query model (see as_criteria)"""
        return as_criteria(cls.CRITERIA, params)

    @classmethod
    def _apply_exact(cls, query: QueryT, column: Column, value: object) -> QueryT:
        """Apply exact match filter; an enum member matches its stored value"""
        if value is not None:
            return query.where(column == stored_value(value))
        return query

    @classmethod
    def _apply_contains(cls, query: QueryT, column: Column, value: Optional[str]) -> QueryT:
        """Apply case-insensitive contains filter; %, _ and the escape character match themselves"""
        if value:
            return query.where(cls._contains_condition(column, value))
        return query

    @classmethod
    def _contains_condition(cls, column: Column, value: str) -> ColumnElement[bool]:
        escaped = value.replace(LIKE_ESCAPE, LIKE_ESCAPE * 2).replace("%", LIKE_ESCAPE + "%").replace("_", LIKE_ESCAPE + "_")
        return column.ilike(f"%{escaped}%", escape=LIKE_ESCAPE)

    @classmethod
    def _apply_in_list(cls, query: QueryT, column: Column, values: Optional[Sequence[object]]) -> QueryT:
        """Apply IN list filter; enum members match their stored values"""
        if values:
            return query.where(column.in_([stored_value(value) for value in values]))
        return query

    @classmethod
    def _apply_range(cls, query: QueryT, column: Column, from_val: Optional[RangeBound],
                     to_val: Optional[RangeBound]) -> QueryT:
        """Apply range filter (from/to). A datetime bound is compared as its UTC instant: the database holds naive
        UTC and the drivers drop tzinfo, so 10:00+03:00 must reach SQL as 07:00 (criteria a version builds itself
        may carry any offset)."""
        return query.where(*cls._range_conditions(column, from_val, to_val))

    @classmethod
    def _range_conditions(cls, column: Column, from_val: Optional[RangeBound],
                          to_val: Optional[RangeBound]) -> List[ColumnElement[bool]]:
        """The conditions of _apply_range as a list (empty when no bound is set)"""
        if isinstance(from_val, datetime):
            from_val = as_utc(from_val)
        if isinstance(to_val, datetime):
            to_val = as_utc(to_val)
        conditions: List[ColumnElement[bool]] = []
        if from_val is not None:
            conditions.append(column >= from_val)
        if to_val is not None:
            conditions.append(column <= to_val)
        return conditions

    @classmethod
    def _apply_is_null(cls, query: QueryT, column: Column, is_null: Optional[bool]) -> QueryT:
        """Apply null check filter"""
        if is_null is True:
            return query.where(column.is_(None))
        elif is_null is False:
            return query.where(column.isnot(None))
        return query

    @classmethod
    def _apply_pagination(cls, query: QueryT, params: ListCriteria) -> QueryT:
        """Apply pagination"""
        return query.offset(params.offset).limit(params.page_size)

    @classmethod
    def _sort_expression(cls, name: str, params: CriteriaT) -> Optional[Column]:
        """ORDER BY target for a sortable field: a MODEL column; override for EXPRESSION_SORTABLE entries"""
        return getattr(cls.MODEL, name, None)

    @classmethod
    def _apply_sorting(cls, query: QueryT, params: CriteriaT) -> QueryT:
        """ORDER BY of a list: the requested field (SortOrder), then the primary key of MODEL, so that pages of
        a non-unique field neither repeat nor skip rows; without a field the primary key alone.

        NULLS FIRST / NULLS LAST are not MySQL syntax (error 1064): they are emulated with an `IS NULL` key in
        front of the column, which both MySQL and sqlite understand."""
        terms: List[ColumnElement[Any]] = []
        if params.sort_by and params.sort_by in cls.SORTABLE_FIELDS:
            column = cls._sort_expression(params.sort_by, params)
            if column is not None:
                order = params.sort_order
                descending = order in (SortOrder.DESCENDING, SortOrder.DESCENDING_NULLS_FIRST,
                                       SortOrder.DESCENDING_NULLS_LAST)
                if order in (SortOrder.ASCENDING_NULLS_FIRST, SortOrder.DESCENDING_NULLS_FIRST):
                    terms.append(column.is_(None).desc())
                elif order in (SortOrder.ASCENDING_NULLS_LAST, SortOrder.DESCENDING_NULLS_LAST):
                    terms.append(column.is_(None).asc())
                terms.append(column.desc() if descending else column.asc())
        terms.extend(class_mapper(cls.MODEL).primary_key)
        return query.order_by(*terms)

    @classmethod
    def _apply_soft_delete(
            cls,
            query: QueryT,
            params: ListCriteria,
            post_column: Optional[Column] = None,
            archived_post_ids: Optional[FrozenSet[int]] = None,
    ) -> QueryT:
        """Archived rows (is_deleted) only with include_deleted. With include_deleted and a post_column, archived
        rows are kept only where post_column is in archived_post_ids (the posts where X.archive is in effect; None:
        everywhere, a row without a post only then); live rows are never limited here."""
        if not hasattr(cls.MODEL, 'is_deleted'):
            return query
        if not getattr(params, 'include_deleted', False):
            return query.where(not_archived(cls.MODEL))
        if post_column is None or archived_post_ids is None:
            return query
        if not archived_post_ids:
            return query.where(not_archived(cls.MODEL))
        return query.where(or_(not_archived(cls.MODEL), post_column.in_(sorted(archived_post_ids))))

    @classmethod
    def _get_last_n_days_start(cls, n_days: int) -> datetime:
        """Get start datetime for last N days filter"""
        now = datetime.now(timezone.utc)
        target_date = now.date() - timedelta(days=n_days - 1)
        return datetime.combine(target_date, datetime.min.time()).replace(tzinfo=timezone.utc)
