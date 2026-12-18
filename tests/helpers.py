"""Factories for test data. Every object is created directly in the database."""
import ast
import base64
import hashlib
import itertools
import json
import re
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any, Dict, Iterable, Optional

import httpx
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID
from sqlmodel import col, select
from sqlmodel.ext.asyncio.session import AsyncSession

from app.backend.api.v1 import V1
from app.backend.auth.roles.user_types import USER_TYPES, boundary
from app.backend.auth.session.certificates import CN_SCHEME_CURRENT, certificate_values, hash_certificate_data
from app.backend.auth.tree.scope import ROOT, Node
from app.backend.bootstrap.permissions import role_kind_of
from app.backend.enums.general import BuiltinRole, CertificateSource, Permissions, RoleKind, UserType
from app.backend.enums.routes import BrigadeRoutes, PostRoutes, ScopeGroupRoutes, UserRoutes
from app.backend.errors.problems import PROBLEM_JSON
from app.backend.migrations.support.authz_v2 import REMOVED, LegacyRole, LegacyUser, plan_conversion
from app.backend.migrations.support.authz_v3 import V2Assignment, V2Role, V2User, plan_v3
from app.backend.models.media import MediaFile
from app.backend.models.observation import Category, Observation, ObservationFrequency, SignalType, Tag
from app.backend.models.place import Place
from app.backend.models.post import Post
from app.backend.models.role import Permission, Role, RolePermission
from app.backend.models.role_assignment import RoleAssignment, scope_columns
from app.backend.models.scope_group import ScopeGroup
from app.backend.models.system_role_assignment import SystemRoleAssignment
from app.backend.models.user import User
from app.backend.models.user_certificate import UserCertificate
from tests.paths import APP_DIR

# Control and format characters used by tests, named so that no raw character sits in source
RLO = chr(0x202E)  # right-to-left override
LRI = chr(0x2066)  # left-to-right isolate
ZWSP = chr(0x200B)  # zero-width space
ZWNJ = chr(0x200C)  # zero-width non-joiner
ZWJ = chr(0x200D)  # zero-width joiner
DOTTED_CAPITAL_I = chr(0x0130)  # lower-cases to two characters

_counter = itertools.count(1)
# Users whose type the test chose (make_user with user_type, make_admin): assign() and give() never change it
_EXPLICIT_TYPES: set = set()
# The test is marked fit_types (conftest): the factories may widen the type of a user the test did not type
FIT_TYPES = {"allowed": False}

# The legacy flags (gone from the permission catalog with migration 023): make_user still takes them, the frozen
# conversion turns them into assignments exactly like the migration did
ADMIN_TRUE = "admin.true"
ACCESS_ALL = "post.access_all"


class FormClient(httpx.AsyncClient):
    """The test client: a PUT or PATCH that names a parent states the place the node holds now (expected_group_id and
    so on, API.md "A move during work"), as a form that has just read the record, unless the test wrote its own. The
    tests of permissions and tree rules are about what comes after that check. The marker raw_moves turns this off:
    tests/units/test_queued_moves.py sends every request as written."""

    def __init__(self, session_maker, **kwargs):
        super().__init__(**kwargs)
        self._session_maker = session_maker

    async def request(self, method, url, *, json=None, **kwargs):
        if method in ("PUT", "PATCH") and isinstance(json, dict):
            for pattern, field, expected, column, table in _MOVE_FORMS:
                found = pattern.fullmatch(str(url))
                if found and field in json and expected not in json:
                    async with self._session_maker() as session:
                        place = (await session.exec(select(column).where(col(table.id) == int(found[1])))).all()
                    json = {**json, expected: place[0]} if place else json
        return await super().request(method, url, json=json, **kwargs)


def _move_form(route, field: str, expected: str, column, table) -> tuple:
    template = re.escape(V1.path(route))
    return re.compile(re.sub(r"\\\{\w+\\\}", r"(\\d+)", template)), field, expected, column, table


_MOVE_FORMS = (
    _move_form(PostRoutes.POST_BY_ID, "group_id", "expected_group_id", Post.group_id, Post),
    _move_form(ScopeGroupRoutes.GROUP_BY_ID, "parent_id", "expected_parent_id", ScopeGroup.parent_id, ScopeGroup),
    _move_form(BrigadeRoutes.BRIGADE_BY_ID, "corps_id", "expected_corps_id", ScopeGroup.parent_id, ScopeGroup),
)


async def errors_are_problems(response: httpx.Response) -> None:
    """httpx response hook of the test client: every error the API answers is a problem (API.md)"""
    if response.status_code >= 400:
        content_type = response.headers.get("content-type", "")
        assert content_type == PROBLEM_JSON, (
            f"{response.request.method} {response.request.url.path} answered {response.status_code} "
            f"without application/problem+json ({content_type or 'no content type'})")


def audit_params_mismatch(event, params: dict) -> Optional[str]:
    """Why the read API would not serve these params (as create_audit_log stores them) as their event, None when it
    would: they must validate, strictly, against the event's v1 params model (api/v1/models/response/audit.py)"""
    from pydantic import ValidationError

    from app.backend.api.v1.models.response.audit import audit_event_models
    from app.backend.services.audit.writer import serialize_for_audit
    model = audit_event_models()[event].model_fields["params"].annotation
    try:
        model.model_validate(serialize_for_audit(params) or {}, strict=True)
    except ValidationError as exc:
        return f"{event.code}: {[(error['loc'], error['type']) for error in exc.errors()]}"
    return None


def _next() -> int:
    return next(_counter)


def perm_name(permission) -> str:
    return permission.value if isinstance(permission, Permissions) else str(permission)


async def make_post(db: AsyncSession, name: Optional[str] = None, group_id: Optional[int] = None) -> Post:
    n = _next()
    post = Post(name=name or f"Post {n}", code=f"P{n:04d}", group_id=group_id)
    db.add(post)
    await db.commit()
    await db.refresh(post)
    return post


async def make_place(db: AsyncSession, name: Optional[str] = None, level: str = "settlement",
                     parent: Optional[Place] = None, source: str = "codifier") -> Place:
    """A place of the dictionary, with the ancestors of its parent (a codifier row with a made-up code, or a manual one)"""
    from app.backend.services.places.names import normalise_place_name
    from app.backend.services.places.resolve import ancestors_under, manual_key
    n = _next()
    name = name or f"Place {n}"
    oblast_id, raion_id, hromada_id, settlement_id = ancestors_under(parent)
    manual = source == "manual"
    place = Place(
        code=None if manual else f"UA99{n:015d}", level=level, category=None if manual else "C", name=name,
        name_search=normalise_place_name(name), parent_id=parent.id if parent else None, oblast_id=oblast_id,
        raion_id=raion_id, hromada_id=hromada_id, settlement_id=settlement_id, source=source,
        manual_key=manual_key(parent.id if parent else None, normalise_place_name(name)) if manual else None)
    db.add(place)
    await db.commit()
    await db.refresh(place)
    return place


async def make_group(db: AsyncSession, name: Optional[str] = None, parent_id: Optional[int] = None, kind: str = "group") -> ScopeGroup:
    n = _next()
    group = ScopeGroup(name=name or f"Group {n}", parent_id=parent_id, parent_key=parent_id or 0, kind=kind)
    db.add(group)
    await db.commit()
    await db.refresh(group)
    return group


async def make_role(db: AsyncSession, perms: Iterable, name: Optional[str] = None, kind: Optional[RoleKind] = None,
                    allow_mixed: bool = False) -> Role:
    """A custom role holding perms. Its kind follows the permissions (system when all are system ones); a mix of
    both levels is refused unless allow_mixed (only a bug, or v2 data before the conversion, makes one)."""
    n = _next()
    names = [perm_name(p) for p in perms]
    inferred = role_kind_of(names)
    assert inferred is not None or allow_mixed or not names, f"a role mixing tree and system permissions: {names}"
    role = Role(name=name or f"role_{n}", display_name=f"Role {n}", kind=(kind or inferred or RoleKind.TREE).value)
    db.add(role)
    await db.flush()
    await _grant(db, role, [perm_name(p) for p in perms])
    await db.commit()
    await db.refresh(role)
    return role


async def give(db: AsyncSession, user: User, perms: Iterable, node: Node = ROOT) -> list:
    """Roles giving the user perms at node, split by level as authorization v3 requires: the tree permissions in a
    tree role assigned at node, the system ones in a system role (a system assignment: node must be the root).
    Returns the roles, the tree one first."""
    names = [perm_name(p) for p in perms]
    tree = [name for name in names if role_kind_of([name]) is RoleKind.TREE]
    system = [name for name in names if name not in tree]
    roles = []
    if tree or not system:
        role = await make_role(db, tree)
        await assign(db, user, role, node)
        roles.append(role)
    if system:
        assert node == ROOT, f"system permissions act only at the root: {system}"
        role = await make_role(db, system)
        await assign(db, user, role, ROOT)
        roles.append(role)
    return roles


async def _grant(db: AsyncSession, role: Role, names: Iterable[str]) -> None:
    names = sorted(set(names))
    if not names:
        return
    result = await db.exec(select(Permission).where(Permission.name.in_(names)))
    found = {p.name: p for p in result.all()}
    missing = [x for x in names if x not in found]
    assert not missing, f"permissions not seeded: {missing}"
    for x in names:
        db.add(RolePermission(role_id=role.id, permission_id=found[x].id))


async def _permission_names(db: AsyncSession, role_id: int) -> frozenset:
    rows = await db.exec(select(Permission.name).join(RolePermission, col(RolePermission.permission_id) == col(Permission.id))
                         .where(col(RolePermission.role_id) == role_id))
    return frozenset(rows.all())


async def assign(db: AsyncSession, user: User, role: Role, node: Node):
    """An assignment of the role to the user at the node (root, scope group or post); a system role is a system
    assignment (the node must be the root)"""
    if role.kind == RoleKind.SYSTEM.value:
        assert node == ROOT, "a system role has no node"
        assignment = SystemRoleAssignment(user_id=user.id, role_id=role.id)
    else:
        assignment = RoleAssignment(user_id=user.id, role_id=role.id, **scope_columns(node))
    db.add(assignment)
    await db.flush()
    await _fit_type(db, user)
    await db.commit()
    await db.refresh(assignment)
    return assignment


def _new_user(n: int, username: Optional[str], post_id: Optional[int], user_type: str,
              home_group_id: Optional[int] = None) -> User:
    assert post_id is None or home_group_id is None, "a user has one home: a post or a group"
    return User(
        username=username or f"user_{n}",
        username_alias=f"User {n}",
        post_id=post_id,
        home_group_id=home_group_id,
        user_type=user_type,
    )


async def make_user(
        db: AsyncSession,
        perms: Iterable = (),
        post_id: Optional[int] = None,
        extra_access: Optional[Dict[int, bool]] = None,
        role: Optional[Role] = None,
        username: Optional[str] = None,
        user_type: Optional[UserType] = None,
        home_group_id: Optional[int] = None,
) -> User:
    """A user shaped like the old access model, written the way migrations 023 and 030 convert it: one role (perms,
    which may name ADMIN_TRUE and ACCESS_ALL, or an existing role), the home post post_id and access rows
    extra_access {post id: can_write} go through the frozen v2 conversion (plan_conversion), and its plan is
    written: the role itself or derived roles (<role>_system / _posts / _view, named against the roles of the
    database) at the planned nodes, and the inferred user type unless user_type is given. Then the frozen v3
    conversion (plan_v3) runs on what was written: roles get their kind, a role mixing both levels gives its system
    permissions to <role>_system, root assignments of system roles become system assignments, the v2 type its v3
    name. A user who would hold nothing gets no assignment.

    home_group_id: the user's home is that scope group instead of a post (users.home_group_id). The frozen planners
    know no home group and must not change: they see such a user as one without a home post, so perms of a
    group-homed user are assigned at the root (assign() places roles at a group)."""
    n = _next()
    user = _new_user(n, username, post_id, UserType.VIEWER.value, home_group_id)
    db.add(user)
    await db.flush()
    if role is None:
        names = frozenset(perm_name(p) for p in perms)
        role = await make_role(db, names - REMOVED, allow_mixed=True)
    else:
        names = await _permission_names(db, role.id)
    legacy_role = LegacyRole(id=role.id, name=role.name, display_name=role.display_name, is_deleted=role.is_deleted,
                             permissions=names)
    admin_role_id = None        # the v2 built-in admin role is gone: make_admin makes administrators
    legacy_user = LegacyUser(id=user.id, username=user.username, post_id=post_id, role_ids=(role.id,),
                             access=tuple(sorted((extra_access or {}).items())))
    taken = (await db.exec(select(Role.name))).all()
    plan = plan_conversion([legacy_user], {role.id: legacy_role}, admin_role_id, taken)

    derived: Dict[str, Role] = {}
    for part in plan.derived_roles:
        row = Role(name=part.name, display_name=part.display_name, is_deleted=part.is_deleted)
        db.add(row)
        await db.flush()
        await _grant(db, row, part.permissions)
        derived[part.name] = row
    (user_plan,) = plan.users
    written = []
    for planned in user_plan.assignments:
        role_id = planned.role if isinstance(planned.role, int) else derived[planned.role].id
        row = RoleAssignment(user_id=user.id, role_id=role_id, **scope_columns(Node.parse(planned.node)))
        db.add(row)
        written.append(row)
    await db.flush()
    await _convert_v3(db, user, written, user_plan.user_type)
    if user_type is not None:
        user.user_type = UserType(user_type).value
        _EXPLICIT_TYPES.add(user.id)
    db.add(user)
    await db.commit()
    await db.refresh(user)
    return user


async def _fit_type(db: AsyncSession, user: User) -> None:
    """A user whose type the test did not choose gets the first type of the catalog whose boundary covers all their
    assignments (as the v2 conversion inferred types), in tests marked fit_types only: such tests are about scope, not
    types, and before v3 the ceiling of the type did not act at evaluation. Anywhere else a role beyond the type fails
    the test here, so a widened type never hides a boundary. A user with a chosen type keeps it."""
    if user.id in _EXPLICIT_TYPES:
        return
    rows = (await db.exec(
        select(Role.kind, Permission.name).select_from(RoleAssignment)
        .join(Role, col(Role.id) == col(RoleAssignment.role_id))
        .join(RolePermission, col(RolePermission.role_id) == col(Role.id))
        .join(Permission, col(Permission.id) == col(RolePermission.permission_id))
        .where(col(RoleAssignment.user_id) == user.id)
        .union_all(
            select(Role.kind, Permission.name).select_from(SystemRoleAssignment)
            .join(Role, col(Role.id) == col(SystemRoleAssignment.role_id))
            .join(RolePermission, col(RolePermission.role_id) == col(Role.id))
            .join(Permission, col(Permission.id) == col(RolePermission.permission_id))
            .where(col(SystemRoleAssignment.user_id) == user.id))
    )).all()
    tree = {name for kind, name in rows if kind == RoleKind.TREE.value}
    system = {name for kind, name in rows if kind == RoleKind.SYSTEM.value}
    current = UserType(user.user_type)
    if tree <= boundary(current, RoleKind.TREE) and system <= boundary(current, RoleKind.SYSTEM):
        return
    assert FIT_TYPES["allowed"], (
        f"user {user.id} of type {current.value} is given roles beyond its boundary: pass user_type, or mark the "
        f"test fit_types to widen it")
    fitting = next(t for t in USER_TYPES
                   if tree <= boundary(t, RoleKind.TREE) and system <= boundary(t, RoleKind.SYSTEM))
    await db.exec(User.__table__.update().where(col(User.id) == user.id).values(user_type=fitting.value))
    user.user_type = fitting.value


async def _convert_v3(db: AsyncSession, user: User, written: list, v2_type: str) -> None:
    """plan_v3 over the roles and assignments make_user wrote (custom roles only), applied to the database"""
    role_ids = sorted({row.role_id for row in written})
    roles = {}
    for role_id in role_ids:
        row = (await db.exec(select(Role).where(col(Role.id) == role_id))).one()
        roles[role_id] = V2Role(row.id, row.name, row.display_name, row.is_deleted, row.builtin_key,
                                await _permission_names(db, row.id))
    assignments = [V2Assignment(row.id, user.id, row.role_id, row.scope_key) for row in written]
    taken = (await db.exec(select(Role.name))).all()
    plan = plan_v3(roles, assignments, [V2User(user.id, v2_type)], taken)
    for role_id, kind in plan.role_kinds.items():
        row = (await db.exec(select(Role).where(col(Role.id) == role_id))).one()
        if row.builtin_key is None:
            row.kind = kind
            db.add(row)
    for role_id, removed in plan.role_permissions_removed.items():
        ids = (await db.exec(select(Permission.id).where(Permission.name.in_(sorted(removed))))).all()
        await db.exec(RolePermission.__table__.delete().where(
            col(RolePermission.role_id) == role_id, RolePermission.permission_id.in_(ids)))
    splits = {}
    for split in plan.split_roles:
        row = Role(name=split.name, display_name=split.display_name, is_deleted=split.is_deleted,
                   kind=RoleKind.SYSTEM.value)
        db.add(row)
        await db.flush()
        await _grant(db, row, split.permissions)
        splits[split.name] = row
    if plan.moved_assignment_ids:
        await db.exec(RoleAssignment.__table__.delete().where(RoleAssignment.id.in_(plan.moved_assignment_ids)))
    for planned in plan.system_assignments:
        role_id = splits[planned.role].id if isinstance(planned.role, str) else planned.role
        db.add(SystemRoleAssignment(user_id=planned.user_id, role_id=role_id))
    user.user_type = plan.user_types[user.id]
    await db.flush()


async def builtin_role(db: AsyncSession, key: BuiltinRole) -> Role:
    return (await db.exec(select(Role).where(col(Role.builtin_key) == key.value))).one()


async def make_admin(db: AsyncSession, post_id: Optional[int] = None, home_group_id: Optional[int] = None) -> User:
    """A user of type system_administrator holding its base roles: administrator at the root (every tree
    permission) and the system role system_administrator (every system permission)"""
    user = _new_user(_next(), None, post_id, UserType.SYSTEM_ADMINISTRATOR.value, home_group_id)
    db.add(user)
    await db.flush()
    _EXPLICIT_TYPES.add(user.id)
    db.add(RoleAssignment(user_id=user.id, role_id=(await builtin_role(db, BuiltinRole.ADMINISTRATOR)).id,
                          **scope_columns(ROOT)))
    db.add(SystemRoleAssignment(user_id=user.id,
                                role_id=(await builtin_role(db, BuiltinRole.SYSTEM_ADMINISTRATOR)).id))
    await db.commit()
    await db.refresh(user)
    return user


async def make_certificate_row(
        db: AsyncSession,
        user: User,
        source: CertificateSource = CertificateSource.UPLOADED,
        cert: Optional[x509.Certificate] = None,
        **values,
) -> UserCertificate:
    """A certificate row of the user. With cert: its hashes (scheme 2) and, for issued and uploaded rows, its plain
    values, as register_certificate stores them (legacy and configured rows hold only the hashes); without one
    made-up unique hashes that match no certificate. values set any column (cn_hash_scheme=1, revoked_at=...)."""
    n = _next()
    if cert is not None:
        parsed = certificate_values(cert.public_bytes(serialization.Encoding.PEM))
        cn_hash, serial_hash, fingerprint_hash = await hash_certificate_data(parsed.cn, parsed.serial, parsed.fingerprint)
        fields = dict(label=parsed.cn[:64], subject_cn=parsed.cn, serial=parsed.serial, not_before=parsed.not_before,
                      not_after=parsed.not_after)
    else:
        cn_hash, serial_hash, fingerprint_hash = f"cn-hash-{n}", f"serial-hash-{n}", f"fp-hash-{n}"
        fields = dict(label=f"Device {n}", subject_cn=f"Device {n}", serial=f"{n:x}")
    if source in (CertificateSource.LEGACY, CertificateSource.CONFIGURED):
        fields = dict(label="")
    fields.update(cn_hash=cn_hash, cn_hash_scheme=CN_SCHEME_CURRENT, serial_hash=serial_hash,
                  fingerprint_hash=fingerprint_hash)
    fields.update(values)
    row = UserCertificate(user_id=user.id, source=source.value, **fields)
    db.add(row)
    await db.commit()
    await db.refresh(row)
    return row


async def make_dictionary(db: AsyncSession) -> Dict[str, int]:
    n = _next()
    category = Category(name=f"Category {n}", alias=f"cat{n}")
    db.add(category)
    await db.flush()
    signal_type = SignalType(code=f"ST{n}", name=f"Signal type {n}", category_id=category.id)
    tag = Tag(name=f"tag{n}")
    db.add(signal_type)
    db.add(tag)
    await db.commit()
    await db.refresh(signal_type)
    await db.refresh(tag)
    return {"category_id": category.id, "signal_type_id": signal_type.id, "tag_id": tag.id}


async def make_observation(db: AsyncSession, user: User, post: Post, signal_type_id: int, bands: Optional[Iterable] = None) -> Observation:
    """Observation with bands given as (kind, min, max) tuples; one rc band 100-200 MHz by default"""
    observation = Observation(
        user_id=user.id,
        post_id=post.id,
        signal_type_id=signal_type_id,
        observed_at=datetime.now(timezone.utc),
    )
    db.add(observation)
    await db.flush()
    for kind, low, high in bands or [("rc", "100.000", "200.000")]:
        low, high = Decimal(low), Decimal(high)
        db.add(ObservationFrequency(
            observation_id=observation.id, kind=kind,
            frequency_min=low, frequency_max=high, frequency_center=(low + high) / 2,
        ))
    await db.commit()
    await db.refresh(observation)
    return observation


MEDIA_KINDS = {
    "image": ("jpg", "image/jpeg"),
    "video": ("mp4", "video/mp4"),
    "audio": ("mp3", "audio/mpeg"),
}


async def make_media(db: AsyncSession, observation: Observation, user: User, media_type: str = "image", **fields) -> MediaFile:
    """Media row. Videos start with poster_status = pending like a real upload; pass poster_status=... to override."""
    n = _next()
    ext, mime = MEDIA_KINDS[media_type]
    values = dict(
        observation_id=observation.id,
        user_id=user.id,
        original_filename=f"file{n}.{ext}",
        stored_filename=f"stored_{n}.{ext}",
        file_path=f"2026/09/02/obs_{observation.id}/stored_{n}.{ext}",
        mime_type=mime,
        file_extension=ext,
        media_type=media_type,
        file_hash=f"{n:064d}",
        file_size=123,
    )
    if media_type == "video":
        values["poster_status"] = "pending"
    values.update(fields)
    media = MediaFile(**values)
    db.add(media)
    await db.commit()
    await db.refresh(media)
    return media


def observation_payload(post_id: int, signal_type_id: int) -> dict:
    return {
        "post_id": post_id,
        "signal_type_id": signal_type_id,
        "frequencies": [{"kind": "rc", "frequency_min": "100.000", "frequency_max": "200.000"}],
        "observed_at": datetime.now(timezone.utc).isoformat(),
    }


async def issue(client, headers, caller, user, label: str = "Laptop", **body):
    """POST /users/{id}/certificates as caller: issue a certificate for the user (needs the pki fixture)"""
    from app.backend.api.v1 import V1
    from app.backend.enums.routes import UserRoutes
    return await client.post(V1.path(UserRoutes.USER_CERTIFICATES, user_id=user.id), json={"label": label, **body},
                             headers=headers(caller))


# ---------------------------------------------------------------- client certificates as nginx forwards them
def make_certificate(common_name: str, serial: int) -> x509.Certificate:
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, common_name)])
    now = datetime.now(timezone.utc)
    return (
        x509.CertificateBuilder()
        .subject_name(name).issuer_name(name).public_key(key.public_key())
        .serial_number(serial)
        .not_valid_before(now).not_valid_after(now + timedelta(days=1))
        .sign(key, hashes.SHA256())
    )


_RFC2253_SPECIALS = ',+"\\<>;'


def openssl_rfc2253(name: x509.Name) -> str:
    """$ssl_client_s_dn as nginx writes it (OpenSSL X509_NAME_print_ex, XN_FLAG_RFC2253): RDNs last first (the
    attributes of a multi-valued RDN too, XN_FLAG_DN_REV reverses every entry), the
    specials of RFC 2253 and a leading '#' or space escaped with a backslash, every byte of a character above 0x7F
    (and every control character) as \\XX. rfc4514_string() leaves non-ASCII characters as they are."""
    def escape(value: str) -> str:
        out = []
        for index, char in enumerate(value):
            if ord(char) > 0x7E or ord(char) < 0x20:
                out.extend(f"\\{byte:02X}" for byte in char.encode("utf-8"))
            elif char in _RFC2253_SPECIALS or (index == 0 and char in "# ") or (index == len(value) - 1 and char == " "):
                out.append("\\" + char)
            else:
                out.append(char)
        return "".join(out)
    return ",".join("+".join(f"{attribute.rfc4514_attribute_name}={escape(attribute.value)}" for attribute in reversed(list(rdn)))
                    for rdn in reversed(name.rdns))


def nginx_headers(cert: x509.Certificate) -> dict:
    """What nginx sets after ssl_verify_client: $ssl_client_s_dn (OpenSSL RFC 2253 form), $ssl_client_serial (OpenSSL
    i2a_ASN1_INTEGER: two upper-case hex digits per byte), $ssl_client_fingerprint (SHA-1 of the DER, lower case)"""
    serial = cert.serial_number
    return {
        "X-SSL-Client-Verify": "SUCCESS",
        "X-SSL-Client-DN": openssl_rfc2253(cert.subject),
        "X-SSL-Client-Serial": serial.to_bytes((serial.bit_length() + 7) // 8, "big").hex().upper(),
        "X-SSL-Client-Fingerprint": hashlib.sha1(cert.public_bytes(serialization.Encoding.DER)).hexdigest(),
    }

STREAM_WAIT_SECONDS = 5.0     # the bound of every wait of OpenStream (start, one chunk, the end of the request)


class OpenStream:
    """A streaming response read through the ASGI app directly: httpx's ASGITransport buffers a whole response, so an
    endless stream would hang. The test controls the end of the request (disconnect) and reads the messages."""

    def __init__(self, app, path: str, headers: Dict[str, str]):
        import asyncio
        self.app, self.path, self.headers = app, path, headers
        self.sent = asyncio.Queue()
        self.gone = asyncio.Event()
        self.requested = False
        self.status: Optional[int] = None
        self.response_headers: Dict[str, str] = {}
        self.task = None
        self.ended = False

    async def _receive(self):
        if not self.requested:
            self.requested = True
            return {"type": "http.request", "body": b"", "more_body": False}
        await self.gone.wait()
        return {"type": "http.disconnect"}

    async def _send(self, message):
        await self.sent.put(message)

    async def start(self) -> "OpenStream":
        import asyncio
        scope = {
            "type": "http", "asgi": {"version": "3.0", "spec_version": "2.3"}, "http_version": "1.1",
            "method": "GET", "scheme": "http", "path": self.path, "raw_path": self.path.encode(), "root_path": "",
            "query_string": b"", "headers": [(k.lower().encode(), v.encode()) for k, v in self.headers.items()],
            "client": ("127.0.0.1", 50000), "server": ("testserver", 80),
        }
        self.task = asyncio.create_task(self.app(scope, self._receive, self._send))
        async with asyncio.timeout(STREAM_WAIT_SECONDS):
            start = await self.sent.get()
        self.status = start["status"]
        self.response_headers = {k.decode().lower(): v.decode() for k, v in start["headers"]}
        return self

    async def chunk(self) -> bytes:
        """The next body message (ended is True after the last one)"""
        import asyncio
        async with asyncio.timeout(STREAM_WAIT_SECONDS):
            message = await self.sent.get()
        self.ended = not message.get("more_body", False)
        return message.get("body", b"")

    async def body(self) -> bytes:
        """Every chunk until the response ends"""
        parts = []
        while not self.ended:
            parts.append(await self.chunk())
        return b"".join(parts)

    async def disconnect(self) -> None:
        import asyncio
        self.gone.set()
        async with asyncio.timeout(STREAM_WAIT_SECONDS):
            await self.task


async def open_stream(app, path: str, headers: Dict[str, str], last_event_id: Optional[str] = None) -> OpenStream:
    sent = dict(headers)
    if last_event_id is not None:
        sent["Last-Event-ID"] = last_event_id
    return await OpenStream(app, path, sent).start()


def column_width(sheet, column: int) -> Optional[float]:
    """The stored width of a column (1-based) of a sheet openpyxl read: a file may hold equal neighbours as one
    <col min max> range, which openpyxl keys under the first column's letter only"""
    return next((dim.width for dim in sheet.column_dimensions.values() if dim.min <= column <= dim.max), None)


CREATE_USER_URL = V1.path(UserRoutes.ROOT)
USER_URL = V1.path(UserRoutes.USER_BY_ID)


def make_certificate_bytes(common_name: str) -> bytes:
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, common_name)])
    now = datetime.now(timezone.utc)
    cert = (
        x509.CertificateBuilder()
        .subject_name(name).issuer_name(name).public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now).not_valid_after(now + timedelta(days=1))
        .sign(key, hashes.SHA256())
    )
    return cert.public_bytes(serialization.Encoding.PEM)


async def create_user_with_certificate(client, headers, username: str, user_type: str = "viewer"):
    return await client.post(
        CREATE_USER_URL, headers=headers,
        files={"certificate": ("cert.pem", make_certificate_bytes(f"cn-{username}"), "application/x-pem-file")},
        data={"username": username, "username_alias": "Alias", "user_type": user_type},
    )


def imported_modules(path: Path, root: Path = APP_DIR.parent):
    """Absolute names a module imports: relative imports resolved against its package, and for
    `from package import name` also package.name (the name may be a module: from app.backend.api import v1)"""
    package = list(path.relative_to(root).with_suffix("").parts[:-1])
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8-sig"))):
        if isinstance(node, ast.ImportFrom):
            base = package[:len(package) - node.level + 1] if node.level else []
            module = ".".join(base + ([node.module] if node.module else []))
            yield node.lineno, module
            for alias in node.names:
                yield node.lineno, f"{module}.{alias.name}"
        elif isinstance(node, ast.Import):
            for alias in node.names:
                yield node.lineno, alias.name


def _token_segment(token: str, index: int) -> Dict[str, Any]:
    segment = token.split(".")[index]
    return json.loads(base64.urlsafe_b64decode(segment + "=" * (-len(segment) % 4)))


def token_claims(token: str) -> Dict[str, Any]:
    """The payload of a JWT, read without checking the signature and without a JWT library"""
    return _token_segment(token, 1)


def token_header(token: str) -> Dict[str, Any]:
    """The header of a JWT (alg, kid, typ), read without checking the signature and without a JWT library"""
    return _token_segment(token, 0)
