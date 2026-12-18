import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI

from app.backend.api.system import health, media_images
from app.backend.api.system import problems as problem_pages
from app.backend.api.v1 import V1
from app.backend.api.v1.models.response.events import render_v1
from app.backend.auth.tokens.signing import token_keyring
from app.backend.bootstrap.backups import check_backup_config
from app.backend.bootstrap.deployment import check_deployment
from app.backend.bootstrap.media_root import MediaRootError, check_media_root
from app.backend.bootstrap.pki import check_pki_settings, publish_crl_at_startup
from app.backend.bootstrap.schema_range import SchemaOutOfRange
from app.backend.bootstrap.startup import initialize_database_with_migrations
from app.backend.config import settings
from app.backend.database import close_audit_settings_engine, create_events_engine, get_session_maker
from app.backend.enums.errors import ErrorCode
from app.backend.enums.routes import AuthRoutes, DocsRoutes, SystemRoutes
from app.backend.errors.handlers import register_error_handlers
from app.backend.errors.openapi import problems
from app.backend.request_id import RequestIdMiddleware
from app.backend.services.audit.settings import prime_audit_settings
from app.backend.services.events.hub import EventHub
from app.backend.services.events.starter import HubStarter
from app.backend.utils.logging_config import get_main_logger, setup_logging

# Initialize logging system
setup_logging(
    log_file_path=settings.logging.file_path if settings.logging.enable_file_logging else None,
    log_level=settings.logging.level,
    environment=settings.app.environment
)

# Get application logger
_logger = get_main_logger()

# info.version of every OpenAPI document: the contract version, changed only with a new API version. The build
# (release tag, commit) is app/backend/build_info.py and shows in /health, never in the document.
API_DOCUMENT_VERSION = "1.0.0"

API_DESCRIPTION = f"""
Radio monitoring API. Every API version has its own OpenAPI document, generated from the code, errors included,
with Swagger UI and ReDoc next to it: `{V1.path(DocsRoutes.OPENAPI_JSON)}`, `{V1.path(DocsRoutes.SWAGGER_UI)}`,
`{V1.path(DocsRoutes.REDOC)}`.

## Authentication
`Authorization: Bearer <access token>` from `POST {V1.path(AuthRoutes.LOGIN)}`. A 401 with `invalid_token` means:
refresh with `POST {V1.path(AuthRoutes.REFRESH)}`; any other 401 code (`session_expired` included: the session
ended) means: log in again. A session lives while it is used and is bound to the client certificate it was
opened with.

## Errors (RFC 9457 Problem Details)
Every error answers `Content-Type: application/problem+json`:

| member | meaning |
|---|---|
| `type` | URI of the problem type; open it for its documentation (`{SystemRoutes.PROBLEMS.value}/<code>`) |
| `title` | fixed summary of the problem type |
| `status` | HTTP status code |
| `detail` | English text of this occurrence |
| `instance` | path of the request that failed |
| `code` | **localization key** of exactly this message (never a category) |
| other members | params of the message (`post_id`, `offset`, `max_file_size_bytes`, ...) |

Each response of each operation lists the problem types it can answer (`oneOf`, discriminator `code`).
Each problem type is a component schema `<Code>Problem` (`PostNotFoundProblem`); `{SystemRoutes.PROBLEMS.value}` documents them all.

`validation_error` (422) carries `errors`: one item per invalid value with `code`, `detail` and either
`pointer` (JSON Pointer into the body, `#/username`) or `parameter` + `location` (query, path, header, cookie).
Item codes are `components.schemas.FieldErrorCode` plus pydantic's codes (`missing`, `string_too_short`, ...).

## Typed client
`npx openapi-typescript <origin>{V1.path(DocsRoutes.OPENAPI_JSON)} --default-non-nullable false -o src/api/schema.ts` generates the types of v1;
operation ids are the endpoint names (`update_post`).
"""


async def _new_event_hub() -> EventHub:
    """A started hub on an engine of its own; a failed start disposes the engine"""
    engine = await create_events_engine()
    hub = EventHub(engine, render_v1, settings.events, settings.server.workers)
    try:
        await hub.start()
    except BaseException:
        await engine.dispose()
        raise
    return hub


async def start_event_hub(app: FastAPI) -> None:
    """The hub of this process when events are on and this process serves the streams (events.serve_streams false:
    it only publishes, a separate process serves them, and the route answers 204).

    Best effort: a hub that fails to start never stops the API. The error is logged, the start is retried in the
    background (services/events/starter.py) and the route answers 503 until app.state.event_hub is set; the SIGTERM
    drain is chained in when the hub starts, early or late."""
    app.state.event_hub = None
    app.state.event_hub_starter = None
    if not (settings.events.enabled and settings.events.serve_streams):
        return

    def started(hub: EventHub) -> None:
        hub.install_drain(asyncio.get_running_loop())
        app.state.event_hub = hub

    app.state.event_hub_starter = HubStarter(_new_event_hub, started, get_session_maker)
    await app.state.event_hub_starter.start()


async def stop_event_hub(app: FastAPI) -> None:
    """Cancel a start still retried, stop the hub (started early or late)"""
    starter = getattr(app.state, "event_hub_starter", None)
    if starter is not None:
        await starter.stop()
        app.state.event_hub_starter = None
    app.state.event_hub = None


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    """Manage application lifecycle"""
    try:
        check_deployment(settings)
        await check_media_root(settings, "api")     # production: never run on an empty or unmounted media directory
        token_keyring().current()   # every worker loads the token keyring at start (development: creates it once)
        check_pki_settings(settings.pki)
        check_backup_config(settings.backup)
        _logger.info("Starting application...")
        await initialize_database_with_migrations()
        await publish_crl_at_startup()
        await prime_audit_settings()    # no write of this process waits for the first read of the audit settings
        await start_event_hub(app)
        _logger.info("Database initialization completed. Server ready.")
        yield
        _logger.info("Shutting down application...")
        await stop_event_hub(app)
    except SchemaOutOfRange:
        raise  # its one line is logged already (bootstrap/startup.py); a traceback would only bury it
    except MediaRootError as refused:
        _logger.error(str(refused))
        raise  # the one line, no traceback
    except Exception as e:
        _logger.error(f"Startup failed: {e}")
        import traceback
        traceback.print_exc()
        raise
    finally:
        await close_audit_settings_engine()     # after a failed start too: the prime may have opened it


fastapi_app = FastAPI(
    title=settings.app.name,
    version=API_DOCUMENT_VERSION,
    description=API_DESCRIPTION,
    lifespan=lifespan,
    # No document at the root: each API version serves its own (/api/v1/openapi.json, /docs, /redoc), so models
    # of two versions never share or rename each other's components (api/versioning.py)
    openapi_url=None,
    docs_url=None,
    redoc_url=None,
    # Any route may fail unexpectedly: 500 internal_error is documented once for all of them, as are the two 503
    # of the database (no free connection, a deadlock)
    responses=problems(ErrorCode.INTERNAL_ERROR, ErrorCode.DATABASE_BUSY, ErrorCode.DATABASE_CONFLICT),
    # operationId = the endpoint function name (update_post), what client generators name their functions after;
    # tests/api/test_openapi.py keeps them unique within a version
    generate_unique_id_function=lambda route: route.name,
)

# Every error is an RFC 9457 problem (application/problem+json), FastAPI's own 422/404/405/500 included
register_error_handlers(fastapi_app)
# Added last, so the outermost: every response and every log line of a request carries its X-Request-ID
fastapi_app.add_middleware(RequestIdMiddleware)

# No CORS here: the web client is served by nginx from the same origin as the API, and a browser client on
# another origin gets CORS at the nginx edge, where nginx's own errors get the headers too (DEPLOYMENT.md)

# Include routers: each module carries its prefix and tag; a published version adds its prefix (api/vN)
fastapi_app.include_router(health.router)
fastapi_app.include_router(V1.router)
# Documentation of the problem types (the "type" URI of every error); not part of the OpenAPI schema
fastapi_app.include_router(problem_pages.router)
# The check nginx makes before it serves a public media image (auth_request); not in the OpenAPI schema
fastapi_app.include_router(media_images.router)


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(
        "app.main:fastapi_app",
        host=settings.server.host,
        port=settings.server.port,
        reload=settings.server.reload,
        log_level=settings.logging.level.lower(),
        # Logging is already set up above (uvicorn's loggers go to loguru); uvicorn's default LOGGING_CONFIG would
        # drop the handler of uvicorn.error and its startup messages (tests/api/test_server_logging.py)
        log_config=None,
    )
