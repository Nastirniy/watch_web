"""A deadlock (MariaDB / MySQL error 1213) is an expected outcome of concurrent InnoDB writes: InnoDB rolled the
transaction back and nothing of it is stored. The answer is 503 database_conflict with Retry-After and one warning
line, never 500 internal_error with a traceback. A snapshot isolation conflict (1020) is a missing lock_first, a
defect to fix, and stays a 500."""
import httpx
import pytest
from fastapi import FastAPI
from loguru import logger
from sqlalchemy.exc import InternalError, OperationalError
from sqlmodel import col, select

from app.backend.api.v1 import V1
from app.backend.api.v1 import tags as tags_routes
from app.backend.enums.errors import ErrorCode
from app.backend.enums.routes import TagRoutes
from app.backend.errors.handlers import DATABASE_CONFLICT_RETRY_AFTER_SECONDS, register_error_handlers
from app.backend.models.observation import Tag
from app.backend.request_id import REQUEST_ID_HEADER, RequestIdMiddleware
from app.backend.utils.db_errors import is_deadlock
from app.main import fastapi_app
from tests.helpers import make_admin

FAILING = "/writes-a-row"
REQUEST_ID = "0123456789abcdef0123456789abcdef"
DEADLOCK_TEXT = "Deadlock found when trying to get lock; try restarting transaction"


class DriverError(Exception):
    """Shaped like pymysql.err.OperationalError: args are (error number, message)"""


def _database_error(number: int, message: str = "driver text") -> OperationalError:
    return OperationalError("UPDATE users SET secret_column=%s", {"secret_column": "secret-value"},
                            DriverError(number, message))


def _app_failing_with(exc: Exception) -> FastAPI:
    app = FastAPI()
    register_error_handlers(app)
    app.add_middleware(RequestIdMiddleware)

    @app.post(FAILING)
    async def writes_a_row() -> None:
        raise exc

    return app


async def _post(app: FastAPI, path: str) -> httpx.Response:
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        return await client.post(path, headers={REQUEST_ID_HEADER: REQUEST_ID})


@pytest.fixture
def log_records():
    captured = []
    sink = logger.add(lambda message: captured.append(message.record), level="DEBUG", format="{message}")
    yield captured
    logger.remove(sink)


async def test_a_deadlock_is_503_database_conflict_with_retry_after(log_records):
    response = await _post(_app_failing_with(_database_error(1213, DEADLOCK_TEXT)), FAILING)
    assert response.status_code == 503
    assert response.headers["content-type"].startswith("application/problem+json")
    assert response.headers["retry-after"] == str(DATABASE_CONFLICT_RETRY_AFTER_SECONDS)
    body = response.json()
    assert body["code"] == ErrorCode.DATABASE_CONFLICT.value and "error_id" not in body
    for hidden in ("Deadlock", "UPDATE", "secret"):
        assert hidden not in response.text, "no driver text, SQL or parameters in the answer"


async def test_a_deadlock_is_logged_once_as_a_warning_with_the_request_id(log_records):
    await _post(_app_failing_with(_database_error(1213, DEADLOCK_TEXT)), FAILING)
    lines = [record for record in log_records if record["level"].name in ("WARNING", "ERROR", "CRITICAL")]
    assert [record["level"].name for record in lines] == ["WARNING"], [record["message"] for record in lines]
    line = lines[0]
    assert REQUEST_ID in line["message"] and FAILING in line["message"] and "1213" in line["message"]
    assert line["exception"] is None, "an expected outcome has no traceback"
    assert "secret" not in line["message"] and "UPDATE" not in line["message"], "no SQL or parameters in the line"


@pytest.mark.parametrize("number", [1020, 1205, 2013])
async def test_any_other_database_error_stays_500_internal_error(log_records, number):
    """1020 (a row changed after the read view) is a write that did not lock first: logged as an error and fixed"""
    response = await _post(_app_failing_with(_database_error(number)), FAILING)
    assert response.status_code == 500 and "retry-after" not in response.headers
    body = response.json()
    assert body["code"] == ErrorCode.INTERNAL_ERROR.value and body["error_id"] == REQUEST_ID
    assert [record["level"].name for record in log_records if record["level"].no >= 30] == ["ERROR"]


def test_is_deadlock_reads_the_driver_s_error_number_only():
    assert is_deadlock(_database_error(1213))
    # older drivers raised it as InternalError: the number decides, not the class
    assert is_deadlock(InternalError("x", {}, DriverError(1213, DEADLOCK_TEXT)))
    assert not is_deadlock(_database_error(1020)) and not is_deadlock(_database_error(1205))
    assert not is_deadlock(OperationalError("x", {}, DriverError("(1213, 'text only')")))
    assert not is_deadlock(OperationalError("x", {}, DriverError()))
    assert not is_deadlock(ValueError(1213))


async def test_a_real_route_answers_database_conflict_and_stores_nothing(client, db, headers, monkeypatch):
    """The deadlock arrives after the row was flushed: nothing of the request is stored and the repeat succeeds"""
    admin = await make_admin(db)
    url, body = V1.path(TagRoutes.CREATE), {"name": "deadlocked tag"}

    async def deadlocked(*args, **kwargs):
        raise _database_error(1213, DEADLOCK_TEXT)

    with monkeypatch.context() as patch:
        patch.setattr(tags_routes, "create_audit_log", deadlocked)
        refused = await client.post(url, json=body, headers=headers(admin))
    assert refused.status_code == 503 and refused.json()["code"] == "database_conflict", refused.text
    assert refused.headers["retry-after"] == str(DATABASE_CONFLICT_RETRY_AFTER_SECONDS)
    assert (await db.exec(select(Tag).where(col(Tag.name) == body["name"]))).first() is None
    repeated = await client.post(url, json=body, headers=headers(admin))
    assert repeated.status_code == 200, repeated.text


def test_every_operation_declares_database_conflict_also_next_to_a_503_of_its_own():
    document = V1.openapi(fastapi_app)
    for path, item in document["paths"].items():
        for method, operation in item.items():
            text = str(operation["responses"].get("503", ""))
            assert "DatabaseConflict" in text, f"{method.upper()} {path}"
            assert "DatabaseBusy" in text, f"{method.upper()} {path}"
