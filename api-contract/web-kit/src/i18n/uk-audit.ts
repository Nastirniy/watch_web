import type { Messages } from "./messages";

/**
 * Ukrainian texts of the audit log page: put them into the Ukrainian locale as its `audit` member
 * (`{ problems, field_errors, infrastructure, audit: ukAudit }`). `satisfies` fails `tsc` on an event the API added
 * or removed: add or remove its message here. Placeholders are only the required params of each event
 * (`<CamelCode>AuditParams` in the schema); the optional ones and old_values / new_values belong in the entry's
 * details view.
 */
export const ukAudit = {
  events: {
    user: {
      login: "Користувач {username} увійшов у систему",
      create: "Створено користувача {username} ({user_type})",
      update: "Змінено користувача {username}",
      archive: "Користувача {username} архівовано",
      restore: "Користувача {username} відновлено з архіву",
    },
    auth: {
      certificate_login: "Спроба входу за сертифікатом {certificate_cn} (серійний номер {certificate_serial})",
    },
    session: {
      logout: "Користувач {username} вийшов із системи",
      certificate_mismatch: "Токен ({token_kind}) користувача {username} пред'явлено з іншим клієнтським сертифікатом",
      end: "Сесію користувача {username} завершено: {cause}",
    },
    role_assignment: {
      create: "Користувачу {username} призначено роль «{role_name}» у вузлі «{node_name}»",
      delete: "У користувача {username} знято роль «{role_name}» у вузлі «{node_name}»",
    },
    system_role_assignment: {
      create: "Користувачу {username} призначено системну роль «{role_name}»",
      delete: "У користувача {username} знято системну роль «{role_name}»",
    },
    user_certificate: {
      issue: "Користувачу {username} видано сертифікат «{certificate_label}»",
      upload: "Для користувача {username} завантажено сертифікат «{certificate_label}»",
      export: "Експортовано пакет сертифіката «{certificate_label}» користувача {username}",
      revoke: "Відкликано сертифікат «{certificate_label}» користувача {username}",
    },
    role: {
      create: "Створено роль «{role_name}» ({role_kind})",
      update: "Змінено роль «{role_name}» ({role_kind})",
      archive: "Роль «{role_name}» ({role_kind}) архівовано",
      restore: "Роль «{role_name}» ({role_kind}) відновлено з архіву",
      clone: "Створено роль «{role_name}» ({role_kind}) копіюванням іншої",
      delete: "Роль «{role_name}» ({role_kind}) видалено остаточно",
      permission_add: "До ролі «{role_name}» ({role_kind}) додано дозвіл",
      permission_remove: "З ролі «{role_name}» ({role_kind}) прибрано дозвіл",
    },
    post: {
      create: "Створено пост «{post_name}» ({post_code})",
      update: "Змінено пост «{post_name}» ({post_code})",
      archive: "Пост «{post_name}» ({post_code}) архівовано",
      restore: "Пост «{post_name}» ({post_code}) відновлено з архіву",
    },
    scope_group: {
      create: "Створено підрозділ «{group_name}» ({group_kind})",
      update: "Змінено підрозділ «{group_name}» ({group_kind})",
      archive: "Підрозділ «{group_name}» ({group_kind}) архівовано",
      restore: "Підрозділ «{group_name}» ({group_kind}) відновлено з архіву",
    },
    observation_units: {
      fill_history: "Заповнено історію підрозділів: спостережень {observation_count}, записів {row_count}",
    },
    move: {
      requested: "Переміщення ({node_kind} #{node_id}) поставлено в чергу до завершення завантажень",
      completed: "Переміщення з черги ({node_kind} #{node_id}) виконано",
      cancelled: "Переміщення з черги ({node_kind} #{node_id}) скасовано: {cause}",
      failed: "Переміщення з черги ({node_kind} #{node_id}) відхилено під час виконання: {failure_code}",
    },
    observation: {
      create: "Створено спостереження #{observation_id} ({signal_type_code}) на посту «{post_name}»",
      update: "Змінено спостереження #{observation_id} ({signal_type_code}) на посту «{post_name}»",
      disappear: "Спостереження #{observation_id} ({signal_type_code}) на посту «{post_name}» позначено як зникле",
      archive: "Спостереження #{observation_id} ({signal_type_code}) на посту «{post_name}» архівовано",
      restore: "Спостереження #{observation_id} ({signal_type_code}) на посту «{post_name}» відновлено з архіву",
    },
    observation_frequency: {
      create: "До спостереження #{observation_id} додано смугу частот ({frequency_kind})",
      update: "Змінено смугу частот ({frequency_kind}) спостереження #{observation_id}",
      archive: "Смугу частот ({frequency_kind}) спостереження #{observation_id} архівовано",
      restore: "Смугу частот ({frequency_kind}) спостереження #{observation_id} відновлено з архіву",
    },
    media: {
      create: "До спостереження #{observation_id} завантажено файл «{file_name}» ({media_type})",
      archive: "Медіафайл архівовано",
      restore: "Медіафайл відновлено з архіву",
      share: "Створено посилання для перегляду медіафайлу",
    },
    upload_session: {
      create: "Відкрито сесію завантаження {upload_id}",
      abort: "Сесію завантаження {upload_id} перервано",
    },
    category: {
      create: "Створено категорію «{category_name}»",
      update: "Змінено категорію «{category_name}»",
      archive: "Категорію «{category_name}» архівовано",
      restore: "Категорію «{category_name}» відновлено з архіву",
    },
    tag: {
      create: "Створено тег «{tag_name}»",
      update: "Змінено тег «{tag_name}»",
      archive: "Тег «{tag_name}» архівовано",
      restore: "Тег «{tag_name}» відновлено з архіву",
    },
    signal_type: {
      create: "Створено тип сигналу {signal_type_code}",
      update: "Змінено тип сигналу {signal_type_code}",
      archive: "Тип сигналу {signal_type_code} архівовано",
      restore: "Тип сигналу {signal_type_code} відновлено з архіву",
    },
    media_format: {
      create: "Додано формат файлів {content_type}",
      update: "Змінено формат файлів {content_type}",
      archive: "Формат файлів {content_type} архівовано",
      restore: "Формат файлів {content_type} відновлено з архіву",
    },
    user_guide: {
      create: "Створено інструкцію «{guide_title}»",
      update: "Змінено інструкцію «{guide_title}»",
      archive: "Інструкцію «{guide_title}» архівовано",
      restore: "Інструкцію «{guide_title}» відновлено з архіву",
    },
    user_guide_file: {
      upload: "До інструкції «{guide_title}» завантажено файл «{file_name}» ({size_bytes} байт)",
      archive: "Файл «{file_name}» інструкції «{guide_title}» архівовано",
      restore: "Файл «{file_name}» інструкції «{guide_title}» відновлено з архіву",
    },
    place: {
      import: "Завантажено редакцію кодифікатора № {order_number} від {edition_date}: додано {added}, перейменовано {renamed}, переміщено {moved}, змінено категорію {recategorised}, архівовано {archived}, відновлено {restored}",
      create: "Створено місце «{place_name}»",
      update: "Змінено місце «{place_name}»",
      archive: "Місце «{place_name}» архівовано",
      restore: "Місце «{place_name}» відновлено з архіву",
      merge: "Місце «{place_name}» об'єднано з «{target_name}»",
      coordinates: "Завантажено координати місць з файлу «{file_name}»: оновлено {updated_count}",
    },
    search: {
      observations: "Пошук спостережень: знайдено {result_count}",
      users: "Пошук користувачів: знайдено {result_count}",
      posts: "Пошук постів: знайдено {result_count}",
      roles: "Пошук ролей: знайдено {result_count}",
      categories: "Пошук категорій: знайдено {result_count}",
      signal_types: "Пошук типів сигналів: знайдено {result_count}",
      tags: "Пошук тегів: знайдено {result_count}",
      media: "Пошук медіафайлів: знайдено {result_count}",
      media_formats: "Пошук форматів файлів: знайдено {result_count}",
    },
    observation_report: {
      export: "Експортовано звіт спостережень ({report_type}): рядків {row_count}, спостережень {observation_count}, постів {result_post_count}, охоплення: {coverage}",
    },
    media_posters: {
      reconcile: "Звірено постери відео: позначено збійними {failed_abandoned}, поставлено в чергу {queued_untracked}, повторно в черзі через відсутній файл {requeued_missing}, повторено збійних {retried_failed}",
    },
    database: {
      reconcile: "Файли звірено після відновлення бази даних: відкладено файлів без записів {orphan_files}, видалено похідних {stale_derived}, повернуто оригіналів {returned_originals}, бракує оригіналів {missing_originals}, відкладено пакетів сертифікатів {orphan_packages}, помилок {failed}",
      restore: "Базу даних відновлено з резервної копії {backup_label} ({backup_id}): відкликань перенесено {revocation_count}, сесій завершено {ended_session_count}",
      undo_restore: "Відновлення бази даних скасовано (повернуто схему {source_schema}), сесій завершено {ended_session_count}",
    },
    migration: {
      table_drop: "Міграція {revision} видалила таблицю {table_name}, її рядки ({row_count}) збережено в записі (частина {part} з {part_count})",
    },
    legacy: {
      unknown: "Запис, зроблений до каталогу подій: {action} ({resource_type})",
      migrate: "Записи, створені міграцією даних",
    },
    audit: {
      settings_update: "Змінено налаштування журналу аудиту",
      purge: "З журналу аудиту видалено {row_count} записів категорії {category_name}, старших за {older_than_days} дн. (архів {archive_name}): {via}",
      export: "Журнал аудиту експортовано ({export_format}): записів {row_count}, охоплення: {coverage}",
    },
  },
  categories: {
    authentication: "Вхід і вихід",
    access: "Доступ",
    structure: "Структура",
    data: "Дані",
    dictionaries: "Довідники",
    reads: "Пошук",
    exports: "Експорт",
    system: "Система",
    audit: "Журнал аудиту",
  },
  param_values: {
    cause: {
      account_deactivated: "обліковий запис деактивовано",
      account_archived: "обліковий запис архівовано",
      certificate_changed: "змінено сертифікат",
      ended_by_admin: "завершено адміністратором",
      user_type_changed: "змінено тип користувача",
      certificate_revoked: "сертифікат відкликано",
      database_restored: "базу даних відновлено",
      refresh_token_reused: "повторне використання токена оновлення",
      requested: "на запит",
      node_archived: "вузол архівовано",
    },
    reason: {
      unspecified: "без зазначення причини",
      key_compromise: "компрометація ключа",
      affiliation_changed: "зміна належності",
      superseded: "замінено новим",
      cessation_of_operation: "припинення використання",
    },
    token_kind: {
      access: "доступу",
      refresh: "оновлення",
    },
    role_kind: {
      tree: "роль у дереві",
      system: "системна роль",
    },
    group_kind: {
      group: "група",
      corps: "корпус",
      brigade: "бригада",
    },
    frequency_kind: {
      rc: "радіокерування",
      video: "відео",
    },
    user_type: {
      viewer: "глядач",
      operator: "оператор",
      senior_operator: "старший оператор",
      analyst: "аналітик",
      administrator: "адміністратор",
      system_administrator: "системний адміністратор",
    },
    media_type: {
      image: "зображення",
      video: "відео",
      audio: "аудіо",
      document: "документ",
    },
    node_kind: {
      post: "пост",
      group: "підрозділ",
    },
    via: {
      cli: "командою на сервері",
      base_roles: "перенесення базової ролі командою на сервері",
      match_posts: "прив'язка до місця командою на сервері",
      multipart: "звичайне завантаження",
      nginx_offload: "завантаження через nginx",
      resumable: "завантаження частинами",
      retention: "за графіком зберігання",
    },
    report_type: {
      rc_freq_part: "смуги РК, основні поля",
      video_freq_part: "смуги відео, основні поля",
      rc_freq_grouped: "смуги РК з групами випромінювачів",
      video_freq_grouped: "смуги відео з групами випромінювачів",
      all_fields: "усі смуги, усі поля",
    },
    coverage: {
      all: "усі пости",
      limited: "лише доступні пости",
    },
    export_format: {
      jsonl: "JSON Lines",
      csv: "CSV",
    },
  },
} satisfies Messages["audit"];
