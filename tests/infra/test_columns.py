"""utils/columns.py: the typed column shapes build the SQL the plain expressions built (D1 of the type work: the SQL
text stays the same, so every index use stays). The union_rows tests are the deliberate exception: the union becomes
a derived table (one statement, the same rows), and they pin that SQL and those rows."""
import pytest
from sqlalchemy import Integer, false, literal, union, union_all
from sqlalchemy import select as core_select
from sqlalchemy.dialects import mysql, sqlite
from sqlalchemy.exc import NoInspectionAvailable
from sqlalchemy.orm import selectinload
from sqlmodel import col, select

from app.backend.models.media import MediaFile
from app.backend.models.observation import Observation, Tag
from app.backend.models.outbox_event import OutboxEvent
from app.backend.models.post import Post
from app.backend.models.user import User
from app.backend.utils.columns import mapped_attribute, not_archived, select_columns, select_row, table_of, union_rows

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


@pytest.mark.parametrize("model", [OutboxEvent, Post], ids=lambda model: model.__name__)
def test_table_of_is_the_table_of_the_model(model):
    assert table_of(model) is model.__table__


@pytest.mark.parametrize("value", [str, 3])
def test_table_of_refuses_what_is_no_table_model(value):
    with pytest.raises(NoInspectionAvailable):
        table_of(value)


@pytest.mark.parametrize("value", ["tags", None, 3])
def test_mapped_attribute_refuses_what_is_not_a_mapped_attribute(value):
    with pytest.raises(TypeError):
        mapped_attribute(value)


@pytest.mark.parametrize("dialect", DIALECTS, ids=lambda dialect: dialect.name)
def test_select_columns_is_the_statement_of_select(dialect):
    """select_columns builds the class select() builds for two columns or more: same SQL, rows of the same shape"""
    columns = (User.id, User.is_active, User.is_deleted, User.username, User.post_id)
    old = select(*columns).where(col(User.id) == 3).with_for_update(read=True)
    new = select_columns(*columns).where(col(User.id) == 3).with_for_update(read=True)
    assert type(new) is type(old)
    assert compiled(new, dialect) == compiled(old, dialect)


@pytest.mark.parametrize("count", [0, 1, 4])
def test_select_columns_refuses_what_select_types(count):
    with pytest.raises(TypeError):
        select_columns(*(User.id,) * count)


@pytest.mark.parametrize("dialect", DIALECTS, ids=lambda dialect: dialect.name)
def test_select_row_is_the_statement_of_select(dialect):
    """select_row builds the class select() builds for two columns or more, with the SQL of select(column)"""
    column = literal(7, Integer).label("group_id")
    new = select_row(column).where(col(User.id) == 3)
    assert type(new) is type(select(User.id, User.username))
    assert compiled(new, dialect) == compiled(core_select(column).where(col(User.id) == 3), dialect)


async def test_select_row_reads_rows(db, tags):
    """One column read as rows (row[0]), where select() of one column gives scalars"""
    rows = (await db.exec(select_row(col(Tag.id)).order_by(col(Tag.id)))).all()
    assert [row[0] for row in rows] == [1, 2, 3, 4]


def _halves(*columns):
    """Two selects of the tags table that overlap: ids up to 3 and ids from 2 (2 and 3 in both)"""
    return (select(*columns).where(col(Tag.id) <= 3), select(*columns).where(col(Tag.id) >= 2))


@pytest.fixture
async def tags(db):
    db.add_all([Tag(name=f"tag {number}") for number in range(1, 5)])
    await db.commit()


@pytest.mark.parametrize("combine", [union, union_all], ids=["union", "union_all"])
@pytest.mark.parametrize("columns", [(Tag.id,), (Tag.id, Tag.name)], ids=["one_column", "two_columns"])
async def test_union_rows_reads_the_rows_of_the_union(db, tags, combine, columns):
    """The rows of the derived table are those of the bare compound: UNION ALL keeps the overlap twice, UNION once"""
    compound = combine(*_halves(*columns))
    bare = sorted(tuple(row) for row in (await (await db.connection()).execute(compound)).all())
    rows = sorted(tuple(row) for row in (await db.exec(union_rows(compound))).all())
    assert rows == bare
    ids = [row[0] for row in rows]
    assert ids == ([1, 2, 2, 3, 3, 4] if combine is union_all else [1, 2, 3, 4])


async def test_union_rows_gives_rows_by_position_and_scalars(db, tags):
    """The two reads the later callers make: row[0] of a one-column union (api/v1/roles.py, services/scope/units.py) and
    .scalars().all() (a Result method sqlmodel's TupleResult does not type)"""
    compound = union(*_halves(Tag.id))
    assert sorted(row[0] for row in (await db.exec(union_rows(compound))).all()) == [1, 2, 3, 4]
    assert sorted((await db.exec(union_rows(compound))).scalars().all()) == [1, 2, 3, 4]
    named = union_all(*_halves(Tag.id, Tag.name))
    assert sorted((await db.exec(union_rows(named))).scalars().all()) == [1, 2, 2, 3, 3, 4]
    assert {row.name for row in (await db.exec(union_rows(named))).all()} == {f"tag {number}" for number in range(1, 5)}


@pytest.mark.parametrize("dialect", DIALECTS, ids=lambda dialect: dialect.name)
@pytest.mark.parametrize("combine, keyword", [(union, "UNION"), (union_all, "UNION ALL")], ids=["union", "union_all"])
def test_union_rows_is_one_statement_with_the_union_in_from(dialect, combine, keyword):
    """The union stays one statement: the derived table in FROM (its columns labelled by name), nothing else"""
    marker = "%s" if dialect.name == "mysql" else "?"
    part = "SELECT tags.id AS id, tags.name AS name FROM tags WHERE tags.id {} " + marker
    sql = " ".join(compiled(union_rows(combine(*_halves(Tag.id, Tag.name))), dialect).split())
    assert sql == (f"SELECT anon_1.id, anon_1.name FROM ({part.format('<=')} {keyword} {part.format('>=')}) "
                   "AS anon_1")
