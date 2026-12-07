"""utils/columns.py: the typed column shapes build the SQL the plain expressions built (D1 of the type work: the SQL
text stays the same, so every index use stays)."""
import pytest
from sqlalchemy import false
from sqlalchemy.dialects import mysql, sqlite
from sqlalchemy.orm import selectinload
from sqlmodel import col, select

from app.backend.models.media import MediaFile
from app.backend.models.observation import Observation
from app.backend.models.post import Post
from app.backend.models.user import User
from app.backend.utils.columns import mapped_attribute, not_archived, select_columns

DIALECTS = [mysql.dialect(), sqlite.dialect()]


def compiled(statement, dialect) -> str:
    return str(statement.compile(dialect=dialect))


@pytest.mark.parametrize("dialect", DIALECTS, ids=lambda dialect: dialect.name)
@pytest.mark.parametrize("model", [Post, User, MediaFile], ids=lambda model: model.__name__)
def test_not_archived_is_the_text_of_the_plain_comparison(model, dialect):
    old = select(model.id).where(model.is_deleted == false(), model.id > 3)
    new = select(col(model.id)).where(not_archived(model), col(model.id) > 3)
    assert compiled(new, dialect) == compiled(old, dialect)
    assert "is_deleted = false" in compiled(new, dialect) or "is_deleted = 0" in compiled(new, dialect)


def test_col_returns_the_column_itself():
    """col() only gives the type checker the SQL type: the expression is the same object, so is its SQL"""
    assert col(Post.group_id) is Post.group_id


def test_mapped_attribute_returns_columns_and_relationships_unchanged():
    assert mapped_attribute(User.username) is User.username
    assert mapped_attribute(Observation.tags) is Observation.tags
    old = select(Observation).options(selectinload(Observation.tags))
    new = select(Observation).options(selectinload(mapped_attribute(Observation.tags)))
    assert compiled(new, DIALECTS[0]) == compiled(old, DIALECTS[0])


@pytest.mark.parametrize("value", ["tags", None, 3])
def test_mapped_attribute_refuses_what_is_not_a_mapped_attribute(value):
    with pytest.raises(TypeError):
        mapped_attribute(value)


@pytest.mark.parametrize("dialect", DIALECTS, ids=lambda dialect: dialect.name)
def test_select_columns_is_the_statement_of_select(dialect):
    """select_columns builds the class select() builds for two columns or more: same SQL, rows of the same shape"""
    columns = (User.id, User.is_active, User.is_deleted, User.username, User.post_id)
    old = select(*columns).where(User.id == 3).with_for_update(read=True)
    new = select_columns(*columns).where(col(User.id) == 3).with_for_update(read=True)
    assert type(new) is type(old)
    assert compiled(new, dialect) == compiled(old, dialect)


@pytest.mark.parametrize("count", [0, 1, 4])
def test_select_columns_refuses_what_select_types(count):
    with pytest.raises(TypeError):
        select_columns(*(User.id,) * count)
