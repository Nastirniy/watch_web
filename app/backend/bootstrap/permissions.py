"""The display texts and levels of every permission and the built-in roles; seeding keeps the database in sync."""
from typing import TYPE_CHECKING, Dict, Iterable, Optional

from sqlmodel import col, select
from sqlmodel.ext.asyncio.session import AsyncSession

from app.backend.enums.general import BuiltinRole, PermissionLevel, Permissions, RoleKind
from app.backend.utils.logging_config import get_database_logger

if TYPE_CHECKING:
    from app.backend.models.role import Role

_logger = get_database_logger()

PERMISSION_META = {
    "user.view": ("Перегляд користувачів", "Дозволяє переглядати інформацію та профілі користувачів"),
    "user.create": ("Створення користувачів", "Дозволяє створювати нові облікові записи користувачів"),
    "user.update": ("Оновлення користувачів", "Дозволяє змінювати інформацію та налаштування користувачів"),
    "user.archive": ("Архівування користувачів", "Дозволяє архівувати та відновлювати облікові записи користувачів. Архівований користувач втрачає доступ і зникає зі списків, але його дані та спостереження зберігаються; також дозволяє бачити архівованих у списках (include_deleted)"),
    "post.view": ("Перегляд посту", "Дозволяє переглядати пости та їх деталі"),
    "post.create": ("Створення посту", "Дозволяє створювати нові пости"),
    "post.update": ("Оновлення посту", "Дозволяє редагувати існуючі пости"),
    "post.archive": ("Архівування постів", "Дозволяє архівувати та відновлювати пости. Дані не видаляються"),
    "observation.view": ("Перегляд спостережень", "Дозволяє переглядати сигнальні спостереження та їх дані"),
    "observation.create": ("Створення спостережень", "Дозволяє створювати нові сигнальні спостереження"),
    "observation.update": ("Оновлення спостережень", "Дозволяє змінювати існуючі сигнальні спостереження"),
    "observation.archive": ("Архівування спостережень", "Дозволяє архівувати та відновлювати власні спостереження (чужі - разом з observation.manage_any). Архівоване спостереження приховується зі списків, медіафайли залишаються прикріпленими; також дозволяє бачити архівовані у списках (include_deleted)"),
    "role.view": ("Перегляд ролей", "Дозволяє переглядати інформацію про ролі та дозволи"),
    "role.create": ("Створення ролей", "Дозволяє створювати нові ролі та призначати дозволи"),
    "role.update": ("Оновлення ролей", "Дозволяє змінювати існуючі ролі та їх дозволи"),
    "role.archive": ("Архівування ролей", "Дозволяє архівувати та відновлювати ролі. Архівована роль одразу перестає надавати дозволи, її не можна призначати, але призначення користувачам зберігаються; також дозволяє бачити архівовані ролі у списках (include_deleted)"),
    "role.delete": ("Остаточне видалення ролей", "НЕБЕЗПЕЧНО: безповоротно видаляє архівовану роль без призначених користувачів разом з усіма її дозволами. Це єдина операція в системі, яка фізично видаляє дані; відновлення неможливе"),
    "audit.view": ("Перегляд аудиту", "Дозволяє переглядати системні журнали аудиту та історію активності"),
    "audit.view_scope": ("Перегляд аудиту вузла", "Дозволяє переглядати журнал аудиту вузла, на якому діє цей дозвіл, і всього, що нижче: постів і підрозділів. Системні записи та дані пристроїв (IP-адреса, браузер, сесія, адреса запиту) не показуються"),
    "audit.manage": ("Керування журналом аудиту", "Дозволяє вимикати та вмикати категорії подій журналу аудиту і задавати строк зберігання записів кожної категорії. Події безпеки, призначення ролей і записи про остаточне видалення пишуться завжди; кожна зміна налаштувань записується в журнал"),
    "audit.export": ("Експорт журналу аудиту", "Дозволяє вивантажувати журнал аудиту файлом (JSON Lines або CSV) разом із даними пристроїв: IP-адресами, браузерами, сесіями. Діє разом з дозволом на перегляд аудиту; кожне вивантаження записується в журнал"),
    "export.create": ("Створення експортів", "Дозволяє створювати та завантажувати експорти даних"),
    "category.view": ("Перегляд категорій", "Дозволяє переглядати інформацію про категорії"),
    "category.create": ("Створення категорій", "Дозволяє створювати нові категорії"),
    "category.update": ("Оновлення категорій", "Дозволяє змінювати існуючі категорії"),
    "category.archive": ("Архівування категорій", "Дозволяє архівувати та відновлювати категорії. Архівована категорія приховується зі списків, дані зберігаються; також дозволяє бачити архівовані у списках (include_deleted)"),
    "signal_type.view": ("Перегляд типів сигналів", "Дозволяє переглядати інформацію про типи сигналів"),
    "signal_type.create": ("Створення типів сигналів", "Дозволяє створювати нові типи сигналів"),
    "signal_type.update": ("Оновлення типів сигналів", "Дозволяє змінювати існуючі типи сигналів"),
    "signal_type.archive": ("Архівування типів сигналів", "Дозволяє архівувати та відновлювати типи сигналів. Тип з активними спостереженнями архівувати не можна; також дозволяє бачити архівовані у списках (include_deleted)"),
    "tag.view": ("Перегляд тегів", "Дозволяє переглядати інформацію про теги"),
    "tag.create": ("Створення тегів", "Дозволяє створювати нові теги"),
    "tag.update": ("Оновлення тегів", "Дозволяє змінювати існуючі теги"),
    "tag.archive": ("Архівування тегів", "Дозволяє архівувати та відновлювати теги. Архівований тег залишається прикріпленим до спостережень, але його не можна додавати до нових; також дозволяє бачити архівовані у списках (include_deleted)"),
    "scope_group.view": ("Перегляд груп постів", "Дозволяє переглядати групи постів і дерево груп"),
    "scope_group.create": ("Створення груп постів", "Дозволяє створювати нові групи постів"),
    "scope_group.update": ("Оновлення груп постів", "Дозволяє змінювати групи постів і переносити їх в інші групи"),
    "scope_group.archive": ("Архівування груп постів", "Дозволяє архівувати та відновлювати групи постів. Архівувати можна лише порожню групу; також дозволяє бачити архівовані у списках (include_deleted)"),
    "media.view": ("Перегляд медіафайлів", "Дозволяє переглядати прикріплені медіафайли"),
    "media.create": ("Завантаження медіафайлів", "Дозволяє завантажувати нові медіафайли"),
    "media.update": ("Оновлення медіафайлів", "Дозволяє змінювати інформацію про медіафайли"),
    "media.archive": ("Архівування медіафайлів", "Дозволяє архівувати та відновлювати власні медіафайли (чужі - разом з media.manage_any). Архівований файл приховується зі спостереження, але залишається на диску"),
    "observation.manage_any": ("Керування чужими спостереженнями", "Дозволяє змінювати, закривати, архівувати та відновлювати спостереження, створені іншими користувачами"),
    "media.manage_any": ("Керування чужими медіафайлами", "Дозволяє архівувати та відновлювати медіафайли, завантажені іншими користувачами"),
    "media_format.view": ("Перегляд форматів медіа", "Дозволяє переглядати перелік прийнятних форматів завантаження"),
    "media_format.create": ("Створення форматів медіа", "Дозволяє додавати прийнятні формати завантаження"),
    "media_format.update": ("Оновлення форматів медіа", "Дозволяє змінювати прийнятні формати та обмеження розміру файлів"),
    "media_format.archive": ("Архівування форматів медіа", "Дозволяє архівувати та відновлювати формати завантаження. Архівований формат одразу перестає прийматися, завантажені файли не змінюються; також дозволяє бачити архівовані у списках (include_deleted)"),
    "statistics.view": ("Перегляд статистики", "Дозволяє переглядати зведену статистику постів, на яких діє цей дозвіл"),
    "media.monitor": ("Моніторинг медіасховища", "Дозволяє переглядати стан сховища медіафайлів і черги обробки мініатюр"),
    "certificate.view": ("Перегляд сертифікатів", "Дозволяє переглядати клієнтські сертифікати користувачів, на постах яких діє цей дозвіл"),
    "certificate.create": ("Видача сертифікатів", "Дозволяє видавати нові клієнтські сертифікати користувачам і реєструвати файли сертифікатів"),
    "certificate.revoke": ("Відкликання сертифікатів", "Дозволяє відкликати клієнтські сертифікати користувачів. Відкликання остаточне: сертифікат більше не дає входу і потрапляє до списку відкликаних (CRL)"),
    "certificate.export": ("Повторне завантаження сертифікатів", "Дозволяє повторно завантажити збережений пакет виданого сертифіката (.p12 і пароль). Кожне завантаження записується в журнал аудиту"),
    "database.view": ("Перегляд стану бази даних", "Дозволяє переглядати стан сервера бази даних: версію, з'єднання, розмір і таблиці, ревізію міграцій"),
    "backup.view": ("Перегляд резервних копій", "Дозволяє переглядати резервні копії бази даних, час останньої успішної копії, копії на іншому сховищі та збережені стани після відновлення"),
    "guide.create": ("Створення інструкцій користувача", "Дозволяє створювати нові інструкції користувача"),
    "guide.update": ("Редагування інструкцій користувача", "Дозволяє змінювати існуючі інструкції користувача"),
    "place.create": ("Додавання населених пунктів", "Дозволяє додати населений пункт, якого немає в довіднику, під час створення або зміни посту"),
    "place.update": ("Редагування населених пунктів", "Дозволяє змінювати та зливати населені пункти, додані вручну"),
    "place.archive": ("Архівування населених пунктів", "Дозволяє архівувати та відновлювати населені пункти, додані вручну"),
    "guide.archive": ("Архівування інструкцій користувача", "Дозволяє архівувати та відновлювати інструкції користувача. Дані та файли не видаляються; також дозволяє бачити архівовані у списках (include_deleted)"),
}

# Permissions of the system level: they act on the whole system and are held only through system roles (system role
# assignments, without a node); every other permission is of the tree level (acts at a node and below it). A level is
# never changed by seeding: the start refuses a database whose levels differ (bootstrap/authorization.py), a change
# is a migration that decides what happens to the roles holding the permission.
_SYSTEM_PERMISSIONS = frozenset({
    "role.create", "role.update", "role.archive", "role.delete",
    "category.create", "category.update", "category.archive",
    "signal_type.create", "signal_type.update", "signal_type.archive",
    "tag.create", "tag.update", "tag.archive",
    "media_format.create", "media_format.update", "media_format.archive",
    "media.monitor", "audit.view", "audit.manage", "audit.export",
    "certificate.export",
    "database.view", "backup.view",
    "guide.create", "guide.update", "guide.archive",
    "place.update", "place.archive",
})

PERMISSION_LEVELS: Dict[str, PermissionLevel] = {
    perm.value: PermissionLevel.SYSTEM if perm.value in _SYSTEM_PERMISSIONS else PermissionLevel.TREE
    for perm in Permissions
}


def permission_level(name: str) -> PermissionLevel:
    return PERMISSION_LEVELS[name]


def role_level(permission_names: Iterable[str]) -> PermissionLevel:
    """System when at least one permission is of the system level"""
    if any(permission_level(name) is PermissionLevel.SYSTEM for name in permission_names):
        return PermissionLevel.SYSTEM
    return PermissionLevel.TREE


def role_kind_of(permission_names: Iterable[str]) -> Optional[RoleKind]:
    """The kind a role holding exactly these permissions has; None for none or a mix of both levels"""
    levels = {permission_level(name) for name in permission_names}
    if len(levels) != 1:
        return None
    return RoleKind.TREE if levels == {PermissionLevel.TREE} else RoleKind.SYSTEM


async def sync_builtin_roles(session: AsyncSession) -> Dict[BuiltinRole, "Role"]:
    """The built-in roles of auth/builtin_roles.py, owned by code: found by builtin_key, else a role already named like
    the key is claimed, else created. Kind, display texts, the archive flag and the permission set are restored at
    every start. The permissions must already be seeded. Does not commit."""
    from app.backend.auth.builtin_roles import BUILTIN_ROLES
    from app.backend.models.role import Permission, Role, RolePermission

    permission_ids = {name: pid for pid, name in (await session.exec(select(Permission.id, Permission.name))).all()}
    roles: Dict[BuiltinRole, Role] = {}
    for builtin, spec in BUILTIN_ROLES.items():
        key = builtin.value
        role = (await session.exec(select(Role).where(col(Role.builtin_key) == key))).first()
        if role is None:
            role = (await session.exec(select(Role).where(col(Role.name) == key))).first()
            if role is not None:
                _logger.warning(f"Role '{key}' claimed as a built-in role")
        if role is None:
            role = Role(name=key, display_name=spec.display_name, description=spec.description, builtin_key=key,
                        kind=spec.kind.value)
            session.add(role)
            await session.flush()
            _logger.info(f"Built-in role '{key}' created")
        else:
            if role.is_deleted:
                _logger.warning(f"Built-in role '{key}' was archived; restored by seeding")
            role.builtin_key = key
            role.name = key
            role.kind = spec.kind.value
            role.display_name = spec.display_name
            role.description = spec.description
            role.is_deleted = False
            session.add(role)
            await session.flush()

        wanted = {permission_ids[name] for name in spec.permissions}
        present = set()
        for grant in (await session.exec(select(RolePermission).where(col(RolePermission.role_id) == role.id))).all():
            if grant.permission_id in wanted:
                present.add(grant.permission_id)
            else:
                await session.delete(grant)
        for permission_id in sorted(wanted - present):
            session.add(RolePermission(role_id=role.id, permission_id=permission_id))
        await session.flush()
        roles[builtin] = role
    return roles


async def seed_roles_and_permissions(session: AsyncSession) -> Dict[BuiltinRole, "Role"]:
    """Idempotent: ensure every Permission row from the enum (inserted with its level, display texts refreshed from
    PERMISSION_META; a stored level is never changed here) and every built-in role with exactly its permissions
    (sync_builtin_roles). Renamed permissions are handled by migrations (010_archive_permissions), never here.

    Returns the built-in roles.
    """
    from app.backend.models.role import Permission

    result = await session.exec(select(Permission))
    existing_permissions = {p.name: p for p in result.all()}

    permissions_added = 0
    permissions_refreshed = 0
    for perm in Permissions:
        display_name, description = PERMISSION_META.get(perm.value, (perm.value, ""))
        row = existing_permissions.get(perm.value)
        if row is None:
            session.add(Permission(name=perm.value, display_name=display_name, description=description,
                                   level=PERMISSION_LEVELS[perm.value].value))
            permissions_added += 1
        elif row.display_name != display_name or row.description != description:
            # Display texts are code-owned (there is no API to edit them), keep the database in sync
            row.display_name = display_name
            row.description = description
            session.add(row)
            permissions_refreshed += 1
    if permissions_added or permissions_refreshed:
        await session.flush()
        _logger.info(f"Seeded {permissions_added} new permissions, refreshed {permissions_refreshed} descriptions")

    roles = await sync_builtin_roles(session)
    await session.commit()
    return roles
