"""Every error of the API is an RFC 9457 problem (application/problem+json).

- ApiError: rendered from its problem type (enums/errors.py).
- Request validation (FastAPI's 422): the validation_error problem with one item per invalid value in
  "errors" ({code, detail, pointer | parameter + location, **params}); the submitted value is never echoed.
- Framework HTTP errors: unknown route, wrong method and unparsable body have problem types; any other
  status becomes "about:blank" with the status phrase as title (RFC 9457 section 4.2.1).
- Any unhandled exception: 500 internal_error with an error_id that is logged once, with the traceback
  (UnhandledErrorMiddleware).
- A 401 always carries WWW-Authenticate (RFC 9110 section 15.5.2).
"""
import uuid
from pathlib import Path
from typing import Any, Dict, Optional

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, Response
from sqlalchemy.exc import TimeoutError as PoolTimeout
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.backend.config import settings
from app.backend.enums.errors import ErrorCode, ProblemType
from app.backend.errors.problems import PROBLEM_JSON, ApiError, about_blank_body, field_item, problem_body
from app.backend.request_id import current_request_id
from app.backend.utils.db_errors import MYSQL_DEADLOCK, is_deadlock
from app.backend.utils.logging_config import get_api_logger

_logger = get_api_logger()

# Context keys pydantic adds that are server objects or repeat the input
DROPPED_CONTEXT = frozenset({"error", "input"})
_PLAIN = (str, int, float, bool, type(None))

# Errors Starlette / FastAPI raise themselves (routes raise ApiError): no route, wrong method, unparsable body
_FRAMEWORK_PROBLEMS = {
    404: ErrorCode.ROUTE_NOT_FOUND,
    405: ErrorCode.METHOD_NOT_ALLOWED,
    400: ErrorCode.BODY_PARSE_ERROR,
}


class ProblemResponse(JSONResponse):
    media_type = PROBLEM_JSON


def _plain(value: Any) -> bool:
    return isinstance(value, _PLAIN) or (isinstance(value, (list, tuple)) and all(isinstance(v, _PLAIN) for v in value))


def pydantic_item(error: Dict[str, Any]) -> Dict[str, Any]:
    """A pydantic error as an item of validation_error; codes from invalid() keep their params"""
    context = {k: (list(v) if isinstance(v, tuple) else v) for k, v in (error.get("ctx") or {}).items()
               if k not in DROPPED_CONTEXT and _plain(v)}
    return field_item(error["type"], error["msg"], tuple(error.get("loc", ())), context)


def _headers(status_code: int, headers: Optional[Dict[str, str]]) -> Dict[str, str]:
    headers = dict(headers or {})
    if status_code == 401 and not any(k.lower() == "www-authenticate" for k in headers):
        headers["WWW-Authenticate"] = "Bearer"
    return headers


def problem_response(request: Request, code: ProblemType, params: Dict[str, Any], headers: Optional[Dict[str, str]] = None) -> ProblemResponse:
    return ProblemResponse(status_code=code.status, content=problem_body(request, code, params), headers=_headers(code.status, headers))


# Each handler takes any Exception, as Starlette types a handler, and answers only the class it is registered for
async def validation_error_handler(request: Request, exc: Exception) -> ProblemResponse:
    if not isinstance(exc, RequestValidationError):
        raise exc
    errors = [pydantic_item(error) for error in exc.errors()]
    return problem_response(request, ErrorCode.VALIDATION_ERROR, {"error_count": len(errors), "errors": errors})


async def http_error_handler(request: Request, exc: Exception) -> Response:
    if not isinstance(exc, StarletteHTTPException):
        raise exc
    headers = getattr(exc, "headers", None)
    if exc.status_code in (204, 304):
        return Response(status_code=exc.status_code, headers=headers)
    if isinstance(exc, ApiError):
        return problem_response(request, exc.code, exc.params, headers)
    code = _FRAMEWORK_PROBLEMS.get(exc.status_code)
    if code is not None:
        return problem_response(request, code, {}, headers)
    # Only framework errors get here: routes raise ApiError (tests/api/test_error_contract.py)
    _logger.warning(f"HTTP {exc.status_code} without a problem type on {request.method} {request.url.path}: {exc.detail!r}")
    return ProblemResponse(status_code=exc.status_code, content=about_blank_body(request, exc.status_code),
                           headers=_headers(exc.status_code, headers))


# Retry-After of database_busy: the pool frees connections in milliseconds once the burst is over
DATABASE_BUSY_RETRY_AFTER_SECONDS = 5
# Retry-After of database_conflict: the deadlock ended with the rollback, the other transaction is committing
DATABASE_CONFLICT_RETRY_AFTER_SECONDS = 1
# How much of the statement a deadlock's log line carries (the template, never its parameters)
STATEMENT_LOG_LIMIT = 300
_APP_ROOT = Path(__file__).resolve().parents[2]     # .../app
_THIS_FILE = Path(__file__).resolve()


class _Deadlocks:
    """Deadlocks this process could not absorb since it started: the count /health shows (counts only)"""
    count = 0


def deadlock_count() -> int:
    """Deadlocks this process could not absorb since it started (the database part of /health): requests answered
    503 database_conflict, and steps after a commit that stayed undone (count_deadlock)"""
    return _Deadlocks.count


def count_deadlock() -> None:
    """One more deadlock that left something undone without a 503: a step that runs after the commit of its
    request's change, and logs the failure itself (the record of a stored upload, helpers/media/uploads.record_upload)"""
    _Deadlocks.count += 1


def _statement_of(exc: BaseException) -> str:
    """The SQL template of a database error on one line, cut: the text with its placeholders, never the parameter
    values (those are exc.params and str(exc), which are not logged)"""
    statement = " ".join(str(getattr(exc, "statement", None) or "").split())
    return statement if len(statement) <= STATEMENT_LOG_LIMIT else statement[:STATEMENT_LOG_LIMIT] + "..."


def _app_frame(exc: BaseException) -> str:
    """Where our code was when the error was raised: file:line and function of the innermost frame of the traceback
    that lies in the application (the statement's caller), without dumping the traceback"""
    found = "unknown"
    tb = exc.__traceback__
    while tb is not None:
        code = tb.tb_frame.f_code
        path = Path(code.co_filename)
        if path != _THIS_FILE and _APP_ROOT in path.parents:
            found = f"{path.relative_to(_APP_ROOT).as_posix()}:{tb.tb_lineno} in {code.co_name}"
        tb = tb.tb_next
    return found


class UnhandledErrorMiddleware:
    """500 internal_error for any exception the routes and the other middleware let through, logged once with
    the error_id the body carries. One failure is not internal: no free connection of the request pool within
    database.pool_timeout_seconds (sqlalchemy.exc.TimeoutError, an overload) is 503 database_busy with Retry-After
    and one warning line, never a traceback. Nor is a deadlock (1213, utils/db_errors.is_deadlock): InnoDB rolled the
    transaction back, which concurrent writes can always end in, so the client gets 503 database_conflict with
    Retry-After and repeats. It is not harmless for us: a deadlock that comes back between the same routes is a lock
    order to fix (tests/infra/test_hot_rows.py, the lock order of moves). So each one is traceable: one warning line
    with the request id, the statement that was refused (its template, never the parameter values) and the place in
    our code that ran it, and a count per process in /health (database.deadlocks, a number only). The request is not
    run again here: its body may be consumed, and what it did outside the transaction (files, a signed certificate,
    earlier commits) would be done twice; a route that can repeat its write does it itself (POST
    /observations/create). A snapshot conflict (1020) stays a 500: it is a write that did not lock first, to be found
    in the log and fixed.

    Not app.add_exception_handler(Exception): Starlette calls that handler from ServerErrorMiddleware and then
    re-raises, so the server logged every error a second time, without the error_id. This middleware answers and
    the error ends here. An error after the response started cannot be answered: it goes on to the server, which
    logs it and drops the connection."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        started = False

        async def tracking_send(message: Message) -> None:
            nonlocal started
            started = started or message["type"] == "http.response.start"
            await send(message)

        try:
            await self.app(scope, receive, tracking_send)
        except Exception as exc:
            if started:
                raise
            request = Request(scope)
            if isinstance(exc, PoolTimeout):
                _logger.warning(f"Database busy on {request.method} {request.url.path}: no free connection of the "
                                f"request pool within {settings.database.pool_timeout_seconds} s")
                await problem_response(request, ErrorCode.DATABASE_BUSY, {},
                                       {"Retry-After": str(DATABASE_BUSY_RETRY_AFTER_SECONDS)})(scope, receive, send)
                return
            # The request id (X-Request-ID, nginx's $request_id behind nginx): one id for the user to quote
            error_id = current_request_id() or uuid.uuid4().hex
            if is_deadlock(exc):
                # Never the driver's message or str(exc): they carry the parameter values
                _Deadlocks.count += 1
                _logger.warning(f"Database conflict {error_id} on {request.method} {request.url.path}: deadlock "
                                f"(database error {MYSQL_DEADLOCK}), the transaction was rolled back; at "
                                f"{_app_frame(exc)}; statement: {_statement_of(exc)}")
                await problem_response(request, ErrorCode.DATABASE_CONFLICT, {},
                                       {"Retry-After": str(DATABASE_CONFLICT_RETRY_AFTER_SECONDS)})(scope, receive, send)
                return
            _logger.opt(exception=exc).error(f"Unhandled error {error_id} on {request.method} {request.url.path}: {exc!r}")
            await problem_response(request, ErrorCode.INTERNAL_ERROR, {"error_id": error_id})(scope, receive, send)


def register_error_handlers(app: FastAPI) -> None:
    app.add_exception_handler(RequestValidationError, validation_error_handler)
    app.add_exception_handler(StarletteHTTPException, http_error_handler)
    # Outermost but for RequestIdMiddleware (main.py): an error of any other middleware is answered too
    app.add_middleware(UnhandledErrorMiddleware)
