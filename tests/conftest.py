"""Shared fixtures: in-memory sqlite database, FastAPI test client, seeded permissions.

The application lifespan (migrations + seed against MySQL) never runs under
httpx ASGITransport, so tests need no external database.
"""
import asyncio
import os
import secrets
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

os.environ.setdefault("MYSETTINGS_APP__ENVIRONMENT", "development")

import httpx
import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy import event
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool, StaticPool
from sqlmodel.ext.asyncio.session import AsyncSession

from app.backend.api.versioning import PublishedVersion
from app.backend.auth.service import AuthService
from app.backend.auth.session import sessions as session_lifetimes
from app.backend.auth.tokens.keys import init_keyring
from app.backend.bootstrap.permissions import seed_roles_and_permissions
from app.backend.config import settings
from app.backend.database import get_session
from app.backend.enums.general import AppEnvironment
from app.backend.models import metadata
from app.backend.models.user import UserSession
from app.backend.services.certificates.signer_client import use_signer_transport
from app.backend.services.files.formats import invalidate_registry_cache, seed_media_formats
from app.backend.services.media.manager import reset_media_manager
from app.backend.signer.app import create_app as create_signer_app
from app.backend.signer.settings import SignerSettings
from app.main import fastapi_app
from tests import helpers as factories
from tests.helpers import FormClient, audit_params_mismatch, errors_are_problems
from tests.pki_helpers import DownTransport, client_ca, write_ca_files


@pytest.fixture(scope="session", autouse=True)
def token_keyring_of_the_tests(tmp_path_factory):
    """One throwaway token keyring per test process (each xdist worker has its own basetemp): the tokens of every test
    are signed with it, and no test ever creates the development keyring of the user running them"""
    directory = tmp_path_factory.mktemp("token-keys") / "keyring"
    init_keyring(directory, datetime.now(timezone.utc))
    previous = settings.security.jwt_keys_dir
    settings.security.jwt_keys_dir = str(directory)
    yield directory
    settings.security.jwt_keys_dir = previous


@pytest.fixture(autouse=True)
def _chosen_types_are_per_test(request):
    """Ids repeat between the tests' databases: the users whose type a test chose (tests/helpers.py) are per test, and
    so is the fit_types mark (the factories widen types only in a marked test)"""
    factories._EXPLICIT_TYPES.clear()
    factories.FIT_TYPES["allowed"] = request.node.get_closest_marker("fit_types") is not None
    yield
    factories._EXPLICIT_TYPES.clear()
    factories.FIT_TYPES["allowed"] = False


@pytest.fixture(autouse=True)
def _scope_tree_cache_per_test():
    """The scope tree cache is per process (auth/tree/cache.py), and the versions (MAX(id), COUNT(*)) repeat between
    the tests' databases: every test starts and ends without a cached tree"""
    from app.backend.auth.tree.cache import SCOPE_TREE_CACHE
    SCOPE_TREE_CACHE.clear()
    yield
    SCOPE_TREE_CACHE.clear()


@pytest.fixture(autouse=True)
def audit_settings_per_test(request):
    """The audit settings cache is per process: every test starts and ends without one.

    The writers read the settings on an engine of their own (services/audit/settings.fetch_audit_settings,
    database.get_audit_settings_engine), which names the configured database, not the test's. So here the read runs
    in place, on the session given, without a flush of its pending rows (no session, the prime of the api start:
    every category on). The patch is this fixture's own, never the test's monkeypatch: a test that calls
    monkeypatch.undo() must keep it. A test that asks for the fixture own_settings_engine keeps the real read."""
    from app.backend.services.audit import settings as audit_settings

    async def in_place(session):
        if session is None:
            return audit_settings.AuditSettings({})
        with session.no_autoflush:
            return await audit_settings.read_audit_settings(session)

    with pytest.MonkeyPatch.context() as patch:
        if "own_settings_engine" not in request.fixturenames:
            patch.setattr(audit_settings, "fetch_audit_settings", in_place)
        audit_settings.reset_audit_settings_cache()
        yield
        audit_settings.reset_audit_settings_cache()


@pytest_asyncio.fixture
async def own_settings_engine(request, engine):
    """The audit settings are read as in production: on a settings engine of their own, one connection and no
    overflow, here on the test's file database (pytest.mark.separate_connections is required: the in-memory engine
    has one connection for everything). Disposed when the test ends."""
    from sqlalchemy.pool import AsyncAdaptedQueuePool

    from app.backend import database

    assert request.node.get_closest_marker("separate_connections") is not None, \
        "own_settings_engine needs the file database (pytest.mark.separate_connections)"
    own = create_async_engine(engine.url, poolclass=AsyncAdaptedQueuePool, pool_size=1, max_overflow=0,
                              pool_timeout=5, connect_args={"check_same_thread": False, "timeout": 30})
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(database, "audit_settings_engine", own)
        try:
            yield own
        finally:
            await own.dispose()


SEPARATE_CONNECTIONS_DB = "test.db"


def _file_engine(path: Path, immediate: bool = False):
    """A file database where every session has a connection of its own (NullPool), for tests whose requests run at
    once (pytest.mark.separate_connections). The in-memory engine shares ONE connection between every session, so
    one request's commit or rollback ends the transaction of another in flight: its flushed rows vanish.

    WAL: a reader (the test's own db session, which may keep a read transaction open) never blocks a writer. The
    request sessions (immediate=True, the client fixture) begin every transaction with BEGIN IMMEDIATE and a busy
    connection waits (timeout): two requests write in turn, as rows locked FOR UPDATE make them on MariaDB, and
    SQLite never refuses a lock upgrade of a request with "database is locked"."""
    engine = create_async_engine(f"sqlite+aiosqlite:///{path.as_posix()}", poolclass=NullPool,
                                 connect_args={"check_same_thread": False, "timeout": 30})

    @event.listens_for(engine.sync_engine, "connect")
    def _connect(dbapi_connection, _record):
        dbapi_connection.isolation_level = None      # the driver begins nothing itself: "begin" below does
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA journal_mode=WAL")
        cursor.close()

    @event.listens_for(engine.sync_engine, "begin")
    def _begin(connection):
        connection.exec_driver_sql("BEGIN IMMEDIATE" if immediate else "BEGIN")

    return engine


@pytest_asyncio.fixture
async def engine(request, tmp_path):
    if request.node.get_closest_marker("separate_connections") is not None:
        engine = _file_engine(tmp_path / SEPARATE_CONNECTIONS_DB)
    else:
        engine = create_async_engine(
            "sqlite+aiosqlite://",
            poolclass=StaticPool,
            connect_args={"check_same_thread": False},
        )
    async with engine.begin() as conn:
        await conn.run_sync(metadata.create_all)
    yield engine
    await engine.dispose()


class _TestSession(AsyncSession):
    """Database session of the tests: on entering, it first stores the login sessions headers() issued since the
    last one, so a token minted in the test names a stored session by the time a request reads it (the request's
    database session comes from session_maker as well). Under the list's lock: a request entering while another one
    stores the rows waits for that commit, or it would find the list empty and read the table before the rows are
    in it (two requests sent at once, separate_connections: 401 session_expired)"""

    async def __aenter__(self):
        issued = self.info.get("issued_sessions")
        if issued is not None:
            async with issued.lock:
                if issued:
                    self.add_all(issued)
                    issued.clear()
                    await self.commit()
        return self


class IssuedSessions(list):
    """UserSession rows headers() created and no database session has stored yet, and the lock of storing them"""

    def __init__(self) -> None:
        super().__init__()
        self.lock = asyncio.Lock()


@pytest.fixture
def issued_sessions() -> list:
    return IssuedSessions()


@pytest_asyncio.fixture
async def session_maker(engine, issued_sessions):
    return async_sessionmaker(engine, class_=_TestSession, expire_on_commit=False,
                              info={"issued_sessions": issued_sessions})


@pytest_asyncio.fixture
async def db(session_maker):
    """Session with roles, permissions and the default media formats seeded (admin role holds everything)"""
    async with session_maker() as session:
        await seed_roles_and_permissions(session)
        await seed_media_formats(session)
        invalidate_registry_cache()
        yield session
    invalidate_registry_cache()


@pytest_asyncio.fixture
async def client(session_maker, db, request, tmp_path, issued_sessions):
    request_engine = None
    request_sessions = session_maker
    if request.node.get_closest_marker("separate_connections") is not None:
        # the requests write through an engine of their own on the same file (BEGIN IMMEDIATE, see _file_engine)
        request_engine = _file_engine(tmp_path / SEPARATE_CONNECTIONS_DB, immediate=True)
        request_sessions = async_sessionmaker(request_engine, class_=_TestSession, expire_on_commit=False,
                                              info={"issued_sessions": issued_sessions})

    async def _override_get_session():
        async with request_sessions() as session:
            yield session

    fastapi_app.dependency_overrides[get_session] = _override_get_session
    transport = ASGITransport(app=fastapi_app, raise_app_exceptions=False)
    settings_of_client = dict(transport=transport, base_url="http://test", event_hooks={"response": [errors_are_problems]})
    raw = request.node.get_closest_marker("raw_moves") is not None
    async with (AsyncClient(**settings_of_client) if raw else FormClient(session_maker, **settings_of_client)) as async_client:
        yield async_client
    fastapi_app.dependency_overrides.clear()
    if request_engine is not None:
        await request_engine.dispose()


@pytest.fixture(scope="session", autouse=True)
def audit_params_are_served():
    """Every params dict a test makes create_audit_log write must validate against its event's v1 params model, so
    the read API serves the row as its event, never as legacy.unknown (tests/helpers.py audit_params_mismatch).

    Wraps services/audit/writer.check_event_params (create_audit_log looks it up at every call) and checks what it
    accepted; the mismatches fail the run when the session ends."""
    from app.backend.services.audit import writer

    mismatches = set()
    original = writer.check_event_params

    def checked(event, params):
        original(event, params)
        mismatch = audit_params_mismatch(event, params)
        if mismatch is not None:
            mismatches.add(mismatch)

    writer.check_event_params = checked
    yield mismatches
    writer.check_event_params = original
    assert not mismatches, "audit params the read API would serve as legacy.unknown:\n" + "\n".join(sorted(mismatches))


_EVENT_GUARD = {"on": True}


@pytest.fixture(autouse=True)
def _event_guard_per_test(request):
    """A test that writes audit rows by hand (pytest.mark.raw_audit_rows) is no write path: events_follow_audit skips it"""
    _EVENT_GUARD["on"] = request.node.get_closest_marker("raw_audit_rows") is None
    yield
    _EVENT_GUARD["on"] = True


@pytest.fixture(scope="session", autouse=True)
def events_follow_audit():
    """Every committed transaction holding an audit row of an event mapped in enums/events.AUDIT_EVENT_TYPES must have
    called publish() with the mapped event type (events on or off): an audited write path of the administration that
    forgets its event fails the run when the session ends, naming the test.

    Wraps services/events/publish._published (publish() looks it up at every call) and listens to the ORM session:
    audit rows are seen in session.new at each flush and at the commit, both marks are cleared when the outermost
    transaction ends."""
    import importlib

    from sqlalchemy import event as sa_event
    from sqlalchemy.orm import Session

    from app.backend.enums.events import AUDIT_EVENT_TYPES
    from app.backend.models.audit import AuditLog

    module = importlib.import_module("app.backend.services.events.publish")    # the package exports a function publish
    mapped = {audit.code: event.value for audit, event in AUDIT_EVENT_TYPES.items() if event is not None}
    missing = set()
    original = module._published

    def published(session, event):
        original(session, event)
        session.info.setdefault("_events_published", set()).add(event.value)

    def collect(session):
        if _EVENT_GUARD["on"]:
            audited = session.info.setdefault("_events_audited", set())
            audited.update(obj.event for obj in session.new if isinstance(obj, AuditLog) and obj.event in mapped)

    def after_flush(session, flush_context):
        collect(session)

    def before_commit(session):
        collect(session)
        done = session.info.get("_events_published", set())
        for code in session.info.get("_events_audited", ()):
            if mapped[code] not in done:
                test = os.environ.get("PYTEST_CURRENT_TEST", "?").split(" ")[0]
                missing.add(f"{test}: audit row {code} committed without a {mapped[code]} event")

    def after_transaction_end(session, transaction):
        if transaction.parent is None:
            session.info.pop("_events_audited", None)
            session.info.pop("_events_published", None)

    module._published = published
    listeners = (("after_flush", after_flush), ("before_commit", before_commit),
                 ("after_transaction_end", after_transaction_end))
    for name, listener in listeners:
        sa_event.listen(Session, name, listener)
    yield missing
    for name, listener in listeners:
        sa_event.remove(Session, name, listener)
    module._published = original
    assert not missing, "audited writes without their event (enums/events.py AUDIT_EVENT_TYPES):\n" + \
        "\n".join(sorted(missing))


@pytest.fixture(scope="session", autouse=True)
def problems_are_declared():
    """Every problem a test makes the app answer must be declared on its operation (responses=problems(...)).

    Records (method, path, code) at error_handlers.problem_response and checks them against the OpenAPI
    document of each version when the session ends. Framework problems belong to no operation and are not
    recorded."""
    from app.backend.errors import handlers as error_handlers
    from app.backend.errors.openapi import FRAMEWORK_PROBLEMS, operation_problems

    recorded = set()
    original = error_handlers.problem_response

    def recording(request, code, params, headers=None):
        route = request.scope.get("route")
        if request.scope.get("app") is fastapi_app and route is not None and getattr(route, "include_in_schema", False) \
                and code not in FRAMEWORK_PROBLEMS:
            recorded.add((request.method, route.path_format, code.value))
        return original(request, code, params, headers)

    error_handlers.problem_response = recording
    yield recorded
    error_handlers.problem_response = original

    declared = {(method.upper(), path): {c for codes in operation_problems(operation).values() for c in codes}
                for version in PublishedVersion.published.values()
                for path, path_item in version.openapi(fastapi_app)["paths"].items()
                for method, operation in path_item.items()}
    undeclared = sorted(f"{method} {path}: {code}" for method, path, code in recorded
                        if code not in declared.get((method, path), set()))
    assert not undeclared, "answered but not declared in responses=problems(...):\n" + "\n".join(undeclared)


@pytest.fixture
def headers(issued_sessions):
    """headers(user): a login of the user. Every call opens a live session (development: bound to no certificate,
    no audit row) and returns the Bearer header of an access token bound to it, like POST /auth/login. The row is
    stored when the next database session opens (_TestSession), i.e. before the request that sends the header."""
    def auth_headers(user) -> dict:
        now = datetime.now(timezone.utc)
        row = UserSession(id=secrets.token_urlsafe(32), user_id=user.id, created_at=now, last_activity=now, expires_at=now)
        session_lifetimes.touch(row, now)
        issued_sessions.append(row)
        return {"Authorization": f"Bearer {AuthService.create_access_token(user.id, session_id=row.id)}"}
    return auth_headers


@dataclass
class PkiEnv:
    """A configured PKI: a throwaway client CA, an in-process signer, folders under tmp_path"""
    ca: tuple
    ca_cert_path: Path
    store_dir: Path
    crl_path: Path
    signer_settings: SignerSettings
    up_transport: httpx.AsyncBaseTransport

    def signer_down(self) -> None:
        use_signer_transport(DownTransport())

    def signer_up(self) -> None:
        use_signer_transport(self.up_transport)


@pytest.fixture
def pki(tmp_path, monkeypatch) -> PkiEnv:
    """settings.pki points at tmp_path; the signer client talks to an in-process signer (httpx.ASGITransport)"""
    ca = client_ca()
    ca_dir = tmp_path / "ca"
    ca_dir.mkdir()
    cert_path, key_path = write_ca_files(ca_dir, ca)
    store_dir, crl_dir = tmp_path / "issued", tmp_path / "crl"
    store_dir.mkdir()
    crl_dir.mkdir()
    signer_settings = SignerSettings(ca_cert_path=str(cert_path), ca_key_path=str(key_path))
    monkeypatch.setattr(settings.pki, "ca_cert_path", str(cert_path))
    monkeypatch.setattr(settings.pki, "signer_socket", str(tmp_path / "signer.sock"))
    monkeypatch.setattr(settings.pki, "store_dir", str(store_dir))
    monkeypatch.setattr(settings.pki, "crl_path", str(crl_dir / "nginx.crl"))
    monkeypatch.setattr(settings.pki, "extra_crl_paths", [])
    up = httpx.ASGITransport(app=create_signer_app(signer_settings))
    env = PkiEnv(ca=ca, ca_cert_path=cert_path, store_dir=store_dir, crl_path=crl_dir / "nginx.crl",
                 signer_settings=signer_settings, up_transport=up)
    env.signer_up()
    yield env
    use_signer_transport(None)


@pytest.fixture
def production(monkeypatch):
    monkeypatch.setattr(settings.app, "environment", AppEnvironment.PRODUCTION.value)


@pytest.fixture
def storage(tmp_path, monkeypatch):
    monkeypatch.setattr(settings.storage, "upload_path", str(tmp_path))
    monkeypatch.setattr(settings.storage, "temp_path", str(tmp_path / "_tmp"))
    reset_media_manager()
    yield tmp_path
    reset_media_manager()


@pytest.fixture
def temp_dir(tmp_path, monkeypatch):
    directory = tmp_path / "nginx_uploads"
    directory.mkdir()
    monkeypatch.setattr(settings.storage, "enable_nginx", True)
    monkeypatch.setattr(settings.storage, "nginx_upload_temp_path", str(directory))
    return directory
