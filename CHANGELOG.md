# Changelog

All notable changes to this project are documented here.
Format: Keep a Changelog. Entries are grouped by step of the permission refactor.

## [Unreleased] - Permission system refactor

## Web kit: typed audit log translations and the Ukrainian texts

### Added (web kit and documents only; the API and the contract file are unchanged)

- `Messages` gains the required member `audit`: `events` (one message per audit event code, nested like the code,
  `audit.events.user.login`, since a dot is the key separator of i18n libraries), `categories`, optional
  `param_values` (texts of fixed-list params). A locale without a message for an event, or with one for a code the
  API no longer has, fails `tsc` like a problem code.
- `client.ts`: the `AuditEntry`, `AuditEventCode`, `AuditCategory` types and `auditText()` (fixed-list values
  translated first; `legacy.unknown` without a message shows its old English `message`).
- `src/i18n/uk-audit.ts`: Ukrainian texts of all 103 events (`legacy.unknown` and `legacy.migrate` included), the
  nine categories and the fixed-list param values. WEB_TOOLING.md section 5, API.md "Audit log".

## Base roles: `python -m app.backend.cli.base_roles` moves the base role of the listed users to their home

### Added (a tool that changes the database; no migration; the contract file gains the optional audit param `via` of the two events)

- `python -m app.backend.cli.base_roles` (dry run) and `--apply` (owner decision 2026-12-18): for every user that
  `authz_report --base-roles` lists, the tree base role of their type is given at the home node and removed at the one
  other node where they held it (the earlier home); held at two or more other nodes it is given and the others stay
  (a note names them); held nowhere it is given. One transaction per user under the locks of a home move
  (administrators, home node, user, assignments and roles); a user whose home, type or role changed since the list is
  skipped. Archived and deactivated users are fixed too. A second run finds nothing.
- Audit: the rows are `role_assignment.create` at the home and `role_assignment.delete` at the earlier node, with no
  `user_id` (no acting user) and the new param `via` = `base_roles` (`role_assignment.create` / `.delete` take an optional
  `via`); one `user.changed` event per fixed user.
- The locks of a type change and a home move (`lock_user_and_roles`, `lock_home_node`, `lock_node`) moved from
  `api/v1/users.py` to `auth/roles/locks.py`, so the tool takes the same locks in the same order; `lock_user_and_roles`
  gained an optional `also_roles` (role ids locked with the user's roles; the default changes nothing for the route).
- A user without a home (the root) is skipped unless `--include-root` (the base role would act on every post; the dry
  run says "gives <role> at the root (every post)" with the flag); a user whose home node is archived is skipped, and
  a user gone since the list too. The output line shows the nodes read under the locks (and what the report said when
  they differ).

## Contract: schema descriptions no longer name source files

### Changed (descriptions only, no field or status changes)

- The descriptions of `MovesHealthModel`, `TokenKeysHealthModel`, `AuthorizationHealthModel` and `UserType` named a
  source file of the server; the files moved into packages, so the descriptions no longer name any.

## A disk that fills during the backup dump is no_space

### Changed (backup tool only, no migration, no change to the contract file)

- When the backup directory filled up (or a quota ran out) while the dump was being written, the tool ended with a
  traceback and recorded `error_code: error`. It now logs one line, records `no_space` and exits 3 like the check
  before the dump; no backup folder and no `.tmp-` folder are left. Any other write error behaves as before.

## sqlmodel 0.0.50 (typing only)

### Changed (no migration, no change to the contract file, no change in behavior)

- sqlmodel 0.0.47 -> 0.0.50. The row locks (`lock`, `lock_first`, `lock_all`, `locking` in `utils/row_locks.py`) and the
  select helpers (`select_columns`, `select_row`, `union_rows` in `utils/columns.py`) are typed with `TypeVarTuple`
  overloads, as sqlmodel 0.0.50 types a select of several columns; the same SQL (`tests/infra/test_columns.py`
  unchanged). `begin_account_session_write` returns the named tuple `AccountFlags` instead of a bare row.

## Datetime columns are aware UTC (sqlmodel 0.0.47)

### Changed (no migration, no change to the contract file, the stored values are the same)

- sqlmodel 0.0.44 -> 0.0.47: every datetime field of a table model is bound and read as aware UTC (`UTCDateTime`; a
  naive bind raises), except the two explicitly naive columns written by the database clock
  (`outbox_events.occurred_at`, `scope_tree_changes.created_at`). The columns stay `DATETIME` / `DATETIME(6)` with
  naive UTC values; a previous release runs on the same schema and values. The places import lease (`services/places/importer.py`) and the audit purge cutoff
  (`services/audit/retention.py`) now bind aware values. `tests/infra/test_aware_datetimes.py` refuses a naive datetime
  producer outside the pinned backup and compat code.
- Audit `old_values` / `new_values` (both): a datetime read from the database is written with `Z` (UTC), like the
  values a request set; rows already stored are not rewritten.
- Audit archives written after this release carry `created_at` with `+00:00` (older ones have no offset; both are
  UTC, `FORMAT_VERSION` stays 1 and the reader takes both). The manifest `cutoff` is unchanged.
- The `media_tools` worker status (`cli/media_tools.py`, `last_seen=`) prints `+00:00`; no other response changes.

## A worker that answers late is no longer killed with its requests

### Changed (deployment only, no migration, no change to the contract file)

- uvicorn 0.35.0 -> 0.37.0 (the first release with `--timeout-worker-healthcheck`; the loop is now chosen by a loop
  factory instead of a global loop policy, uvloop as before). The api image starts uvicorn with
  `--timeout-worker-healthcheck 30` (owner 2026-12-17): the supervisor killed a healthy worker, with every request it
  was serving, when the host swapped and the worker did not answer its ping within the default 5 s (stage 9, four
  concurrent reports on a 3.3 GB host). A worker that is really stuck is now replaced after 30 s. A venv run passes
  the same option (DEPLOYMENT.md).

## Report temporary files are private and swept

### Changed (API internals and worker, no migration, no change to the contract file)

- `POST /observations/report` writes its workbook to `<storage.temp_path>/reports/report_<id>.xlsx` (the folder is
  created 0700, the file 0600 whatever the umask, created exclusively). The streaming and the removal after the answer
  are as before.
- A process killed in the middle of a report (out of memory, a worker that missed its ping) used to leave its file in
  `_tmp` for good. The media worker now removes `report_*.xlsx` regular files of that folder older than one hour at
  every sweep (`services/report_files.py`; links are never followed). New command
  `python -m app.backend.cli.media_tools sweep-report-temp [--max-age-hours N]` (default 1) does it by hand.
- Documentation only: the docstrings of `_lock_role_then_user` (not every write of role assignments takes
  `lock_administrators`: a new user's base roles, the permanent role delete and seeding do not) and of
  `auth/tree_cache.py` (a transaction that stored its tree after a released savepoint) are exact now; RELEASE.md has
  the order for the public image link release (API first, then the nginx files, rollback needs the old nginx files
  first) and the rule that a migration that changes the scope tree inserts a `scope_tree_changes` row.

## Public media images stop with their media

### Changed (API and deployment, no migration, no change to the contract file)

- Owner decision 2026-12-15 (stage 9 finding: a share link kept serving the image after its media was archived): every
  public `/media-images/` URL (`thumbnail_urls` of media responses, `POST /media/{id}/share`, storyboard sheets) now
  carries its media id as its first signed imgproxy option, `cb:<media_id>` (`cb:<media_id>-<generation>` for posters and
  storyboards). nginx reads it and asks the API with `auth_request`, passing the URI, whether the URI carries the
  API's signature (checked first, without the database) and its media is live; the answer is kept 30 s per URI. A
  forged URI answers `404` like a gone media and never reaches imgproxy, so nobody learns which media ids are live
  without holding a link (stage 9 audit). An archived media's links answer nginx's `404` within about 30 s (a render already cached included), a
  restored media's unexpired links work again within about 30 s. A link whose sharer has lost `media.create` keeps
  working until it expires. Clients treat the URLs as opaque (API.md "Public image URLs"); a URL of the old shape
  answers `404` once nginx has the new files: refetch the media.
- New unversioned route `GET /internal/media-images/{media_id}` (`SystemRoutes.MEDIA_IMAGE_ACCESS`,
  `api/system/media_images.py`, the public URI in the header `X-Media-Image-Uri`): 204 while the URI carries the
  API's signature for that media and the media exists and is not archived, else 404 `media_not_found`. No token,
  no `require()`: only nginx asks it, from the internal location `/_media_image_auth`; no location a client reaches
  claims the path. Not in the OpenAPI documents (like the problem pages), so `api-contract/v1/openapi.json` is unchanged.
  The internal X-Accel paths of `GET /media/{id}/thumbnail` (`/_thumb/`) are unchanged.
- nginx: `nginx-http.conf` has a new cache zone `media_image_auth` (`/var/cache/nginx/media_image_auth`) and the map
  `$request_uri $media_image_id`; `nginx-app.conf` has `auth_request` in `/media-images/` and the locations
  `/_media_image_auth`, `@media_image_refused`, `@media_image_gone`. Both imgproxy locations hide imgproxy's own
  `X-Request-Id` (the client got two request ids).
- Deploy: deploy this release first (its URLs also work through the old location: imgproxy ignores the id), then
  create `/var/cache/nginx/media_image_auth` owned by the nginx user, install `nginx-http.conf` and `nginx-app.conf`
  together (the app file needs the zone and the map), `nginx -t`, reload (DEPLOYMENT.md "Host nginx", "Public media
  images"). A rollback to a release before this one must put that release's nginx files back as well: its API has no
  check route, so with the new files every public image answers 404 (`release.sh` warns while the installed files
  differ).
## The scope tree is kept per process

### Changed (database: migration 044; behaviour: no API change)

- Migration `044_scope_tree_changes` (`CONTRACT = False`): the table `scope_tree_changes` (id BIGINT UNSIGNED
  auto-increment, removed BIGINT UNSIGNED default 0, created_at DATETIME(6) by the database clock in UTC; no foreign
  key, no index but the primary key).
  Every transaction that changes the scope tree (a post or a group inserted or deleted, a change of `posts.group_id`,
  `posts.is_deleted`, `scope_groups.parent_id`, `scope_groups.is_deleted` or `scope_groups.kind`) inserts one row in
  that transaction, through a `before_flush` hook of the models (`models/scope_tree_change.py`); a core statement on
  those columns calls `note_scope_tree_change(session)` (`tests/infra/test_scope_tree_writes.py`). The media worker
  sweep removes rows older than ten minutes, always keeping the newest, and adds in the same transaction one row whose
  `removed` counts them (`services/scope_tree_changes.py`).
- Every request read every group and every post (about 3600 rows on the test server, 70 % of request handling under
  load). Now each api process keeps the tree (`auth/tree_cache.py`) under the version of `scope_tree_changes`
  (the rows ever committed, `COUNT(*) + SUM(removed)`, and `MAX(id)`), read in the request's own snapshot (one
  statement), and reads the tree again only when the version moved: a change is seen by the very next request, with the same rights as before. Besides, the tree is read
  again after `security.scope_tree_cache_seconds` (new setting, 60; `0` turns the cache off; ENV.md) whatever the
  version: a change written by the previous release during a deploy overlap, or a restore. The event hub's tree
  reloads go through the same cache; the write paths that read the tree after their locks (brigades, corps, moves)
  read it from the database as before.
## Grants of tree roles under concurrent moves and archives

### Fixed (API, no migration, contract unchanged)

- `POST /users/{user_id}/assignments` takes its locks in the order of the other assignment writes: the
  administrators' lock, the role, the node of the grant (post or group, shared), then the user. Before, the node was
  first locked by the foreign key check of the insert, after the user: a move or an archive of the post or group
  committed meanwhile answered 500 `internal_error` (MariaDB 1020), and a grant met a home move of another user and a
  post move in a deadlock (503 `database_conflict`), as did a grant to one user and a home move of the next user by
  id (the unique index puts their rows side by side). Now such a grant waits and answers as documented: 201, 404
  `post_not_found` / `scope_group_not_found` for a node archived first, 409 `assignment_exists`.
  `tests/docker/assignment_races.py` runs these races on MariaDB.

## Report filter cells stay within Excel's cell limit

### Changed (API, no migration, contract unchanged)

- `POST /observations/report`: a filter row whose list is too long for one Excel cell (32767 characters:
  `observation_ids`, `user_ids`, `post_ids`, `place_ids`, `signal_type_ids`, `tag_ids`, `disappeared_by_ids`, the unit
  ids, `statuses`) keeps as many leading entries as fit and ends with ` та ще N (усього M)`. Before, a list of about
  5000 ids made the workbook fail with 500 `internal_error`. Lists that fit are written as before.

## Non-finite media durations answer 422

### Changed (API, no migration, contract unchanged)

- `GET /media` and `GET /search/media`: `duration_from` and `duration_to` refuse a value that is not a finite number
  (`1e400`, `-1e400`, `inf`, `nan`): 422 `validation_error` with the field code `finite_number` at the parameter.
  Before, `1e400` parsed to infinity, passed `ge=0` and reached MariaDB, which refused it: 500 `internal_error`. The
  OpenAPI document is unchanged (`allow_inf_nan` has no schema form); no other float field takes input.
## The observation report holds less memory

### Changed (no API or database change)

- `POST /observations/report` reads the band rows as plain columns (one dataclass per band, one per observation,
  shared by its bands; the tags of the observations in one more read per 500) instead of ORM entities with their
  relations, and writes the workbook to a file in `storage.temp_path` (XlsxWriter `constant_memory`) that is streamed
  to the client and removed after the answer (or on any failure). The file, its hash in the audit row and every cell
  are the same. In a measurement of 20000 band rows on sqlite the Python objects of an all_fields report peaked at
  90 MB before and 47 MB now (rc_freq_part: 82 MB before, 32 MB now); on the test server one such report grew its
  worker by about 400 MB. There is still no limit on concurrent exports (owner decision 2026-12-15).
## body_parse_error is declared on every operation with a request body

### Changed (API contract, additive)

- 400 `body_parse_error` (FastAPI could not read the body: bytes that are no text in a JSON encoding, a form or multipart body it cannot parse; an empty or malformed JSON text stays 422 validation_error) is
  now declared at 400 on every operation with a `requestBody` (JSON, form, multipart), merged with the operation's own
  400 problems (a union discriminated by `code`). The answer itself is unchanged. Clients that switch on the
  declared codes of an operation now see it; operations without a body do not declare it. `api-contract/v1/openapi.json` regenerated.

## restore_reconcile --apply runs once at a time

### Changed (tool, no API or database change)

- `python -m app.backend.cli.restore_reconcile --apply` takes an exclusive lock on `<upload_path>/.restore-reconcile.lock`
  (hidden, 0600, released with the process) before it plans anything. A second `--apply` meanwhile exits 3 at once
  with `another --apply is running`, changing nothing, instead of racing the first for the same files and reporting
  them as failed (exit 1). The dry run takes no lock. BACKUPS.md lists the refusal.

## Resumable chunks over HTTP/2: larger body buffer in nginx

### Changed (deployment, no API or database change)

- `nginx-app.conf`, location `^~ /api/v1/media/uploads`: `client_body_buffer_size 1m`. Over HTTP/2 nginx opens the
  window of an unbuffered request body by that much per round trip; with the default a chunk went at about 2 MB/s
  with 30 ms of latency (about 10 MB/s over HTTP/1.1); with 1m HTTP/2 reaches 10 to 11 MB/s there and 126 MB/s on
  the loopback (live check L1, 2026-12-15). Up to 1 MB of nginx memory per upload in flight. Install the new file and
  reload nginx (`release.sh` warns until the installed copy matches).

## Share link needs media.create

### Changed (API, no migration, breaking for clients)

- `POST /media/{id}/share` (signed public thumbnail link) needs `media.create` besides `media.view` (owner,
  2026-12-15): a public link is handed out only by a caller who may add media there. After `media.view` (404
  `media_not_found`, 403 `post_access_denied` / `no_post_assigned`), `media.create` must be in effect at the post of
  the media: 403 `post_write_denied` (new in this operation's problems), or at the root for media without an
  observation: 403 `permission_required_for_action`; then the state (archived media 404). View mode still refuses it
  (403 `workspace_read_only`). `GET /auth/route-access` lists both permissions; the contract file changed for this
  operation only.

## Event stream lifetime

### Added (API, no migration)

- A stream of `GET /api/v1/events/stream` ends after at most `events.max_stream_seconds` (new setting, 600 by
  default, at least 60, no off switch; `MYSETTINGS_EVENTS__MAX_STREAM_SECONDS`), each stream up to 10 percent earlier
  at random so streams opened together do not end together. The last block is `close` with the new reason
  `lifetime` (`StreamCloseReason`, `CloseData.reason` in the contract) and a `retry` of 1 to 3 s; the client
  reconnects with that block's position and the ring replays what came meanwhile (a position it cannot answer for
  gives `reload`, as before). A response whose writes never return (a client that stopped reading: one HTTP/2 stream
  held by flow control, load test 13) is given up 60 s after its lifetime and the hub forgets the stream; uvicorn
  then closes the connection to nginx. Before, such a stream held its coroutine until its token ended (30 minutes).
- Web kit `events.ts`: reconnects after `close` `lifetime` (and every other reason it does not know) with its
  position; `refresh` returns a `RefreshOutcome` (`true`, `false`, `{ retryAfterMs }`) and `refreshOutcome(response)`
  maps the answer of `POST /auth/refresh`. A refresh refused with `429` is tried again with the back-off and at least
  its `Retry-After`; one answered `5xx` or that throws (`maybeRotated`: the tokens may have rotated) only within 25 s
  of the first failure, then the stream stops (`onStop("refresh_failed")`), so a retry never falls after the 30 s
  grace and ends the session; before, any of them stopped the stream for good. The `retry` of a `close` block
  applies to that one reconnect and no longer replaces the back-off base. WEB_TOOLING.md section 11
  shows the new `refresh` line. The load generator (`tests/docker/events_load`) counts `stream.lifetime`.

## POST /users with a certificate file is audited

### Fixed (audit and events, no schema change)

- `POST /users` with a `certificate` file wrote the `user_certificates` row but only the audit row `user.create`.
  It now also writes `user_certificate.upload` (label, serial, SHA-256 fingerprint, `not_after`, the same params as
  `POST /users/{id}/certificates/upload`) and publishes `certificate.changed`, in the same transaction as the user.

## release.sh compares the installed nginx files

### Added (deploy tooling, no API or database change)

- `deploy/release.sh status` and the `deploy` pre-flight compare `nginx-http.conf`, `nginx-app.conf` and
  `nginx-proxy.conf` with the installed copies and print a WARNING with the diff; `--strict` refuses (exit 2).
  `nginx-proxy.conf` is compared byte for byte; the other two without the per-host lines DEPLOYMENT.md has every host
  edit (`alias`, `root`, `client_body_temp_path`, `client_max_body_size`, `proxy_cache_path`, upstream `server`
  lines). RELEASE.md, "The installed nginx files".

## MariaDB only

### Changed (no API or database change)

- Every process that connects (api, `migrate`, media worker, `audit-purge`, `cli/schema_check check`) reads
  `SELECT VERSION()` in the schema check: a server that is not MariaDB 11.6 or newer is refused with one
  `SCHEMA CHECK FAILED (<role>)` line and exit 3 (SQLite for tests and development is allowed). MySQL 8 is no longer
  supported; the docs say so (BACKUPS.md, DEPLOYMENT.md, PKI.md, README.md, ENV.md). DEPLOYMENT.md has a MariaDB
  upgrade runbook (not yet tried on a server).
  The check works before the database exists (a fresh install: the version is read over a connection without a
  database name), and the start, `init_user` and `migrations_manager init` check the server before they create a
  database, so an old server is refused without a database left on it.

## SECRET_KEY removed

### Removed (configuration, no API or database change)

- `MYSETTINGS_SECURITY__SECRET_KEY` (`security.secret_key`) and `ROLLBACK_ONLY_SETTINGS`: no HS256 release is kept to
  roll back to. A value left in `.env`, the environment or `config.toml` is ignored with the ordinary
  `WARNING: unknown setting security.secret_key is ignored` line and never stops the start. Delete the line from `.env`.
  `.env.example`, ENV.md, DEPLOYMENT.md and RELEASE.md no longer mention it.

## Stage 7 cleanups

### Removed (database, migration 043, contract)

- Migration `043_drop_legacy_tables` (`CONTRACT = True`, `min_code_head` stays `039_user_home_group`: every release
  the schema admits reads `user_roles_v1` only when it exists and never reads the others) drops `user_roles_v1`,
  `user_post_access_v1`, `authz_v2_migration_log`, `authz_v3_migration_log`, `builtin_roles_migration_log` and
  `export_jobs`, each only when present. Before each drop a full copy of the table's rows goes into the audit log:
  the new event `migration.table_drop` (category `system`, always written; `params` `table_name`, `revision`,
  `row_count`, `part`, `part_count`; `old_values` `{columns, rows}`), one entry per table, several when a copy would
  pass about 1 MB of JSON as stored (non-ASCII text counts as `\uXXXX`, 6 characters). The downgrade creates the tables again, empty: a downgrade below 043 restores none of the
  legacy data that 022, 023 and 030 kept for their downgrades (use the pre-upgrade backup).
- `DELETE /api/v1/roles/{id}` no longer looks for `user_roles_v1` rows; its audit row has no `user_roles_v1` member
  in `old_values` any more. The model `ExportJob` (never used) and the enums `ExportJobType` / `ExportJobStatus` are
  removed; a fresh install never creates `export_jobs`.
- The audit event catalog has `migration.table_drop` (`GET /audit-logs/events`, the typed params of the OpenAPI
  document; the web needs a message for it).

### Changed (API, no migration)

- `POST /api/v1/moves/{id}/cancel` by anyone but the user who asked now applies the whole rule of making the same
  move: besides the permissions of the move covering where the node sits and where it goes, what the destination
  would put in effect at the node must be grantable by the caller there (the rule a move already applies), otherwise
  403 `grant_exceeds_own_permissions` with `missing`; the operation declares that problem. The user who asked still
  cancels always. One function (`auth/move_access.check_could_move`) decides a cancel and the run of a queued move.

## Workspaces

### Added (API, no migration)

- `GET /api/v1/auth/workspaces`: the nodes the caller can open as a workspace, as one page of the children of
  `parent` (a scope key `root`, `g:<id>`, `p:<id>`; the top without it). A node is openable where their own
  permissions put `post.view` (a post) or `scope_group.view` (a group) in effect, and a group above such a node is
  listed as a folder; an archived node only with `include_archived` and its archive permission in effect (a grant on
  an archived node opens nothing). Query: `parent`, `q` (name or code), `kind` (`post`, `group`),
  `include_archived`, `page`, `page_size` (at most 200), `sort_order`. Each item: `key`, `kind`, `id`, `name`, `code`,
  `group_kind`, `is_archived`, `is_home`, `has_children`, `permissions` (hints: every request is still checked). The
  envelope has `count_total` and `switcher` (the caller has a choice of workspace). A `parent` that cannot be opened
  (unknown, archived, foreign) is 403 `workspace_access_denied`, one body for every reason; a malformed `parent` is 422
  `workspace_invalid` (`p:0`, `p:007`, `g:-1`). Names come from two queries for the listed nodes (every child of the parent: `q` filters by name, so the page is cut
  after them), whatever the page size. `parent=root` is the top, the same answer as without `parent`. `permissions`
  lists tree permissions only (a system grant is not bound to a node).
- Two optional request headers on every operation behind authentication (not on login, refresh or the event
  stream, which ignore them): `X-Workspace` (`root`, `g:<id>`, `p:<id>`: the node the client works in) and
  `X-Workspace-Mode` (`work`, the default, or `view`). The workspace grants and filters nothing; it is checked with the
  same rule as the list: a malformed value is 422 `workspace_invalid` / `workspace_mode_invalid` (`location: header`,
  `p:0`, `p:007`, `g:-1` included), `view` without `X-Workspace` is 422 `workspace_required`, a node that cannot be
  opened (unknown, archived without the archive permission, foreign) is 403 `workspace_access_denied`, one body for
  every reason. In view mode a request whose method is not GET, HEAD or OPTIONS is 403 `workspace_read_only` before any
  handler code runs, unless its operation carries `x-workspace-read: true` in the OpenAPI document: `POST
  /auth/check-permission`, `POST /auth/logout`, `POST /observations/report`, `POST /media/list-all-attached`
  and `POST /users/{id}/certificates/{id}/export` (owner 2026-12-13: certificate.export and every
  other check still run). `POST /media/{id}/share` is not one: it hands out an unauthenticated bearer URL. `GET /moves/{id}` does not run a due move in view mode. Every guarded operation now declares
  `workspace_access_denied` among its 403 problems, and `workspace_read_only` only where it can be answered (not on a
  GET / HEAD / OPTIONS operation or one marked `x-workspace-read`). The two header descriptions point to API.md,
  "Workspaces". Whether a node is openable is decided from a set computed once per request, so the work does not
  depend on the id (no timing tells an unknown id from a hidden one); a folder group over archived nodes only is
  listed only with `include_archived`.

### Changed (API and database: migration 042_audit_workspace, CONTRACT = False)

- `audit_logs.workspace_key` (VARCHAR(24) null, indexed): every audit row written in a request with `X-Workspace`
  records the node, next to the scope (the scope is where the event happened, the workspace where the client was
  working); null without the header and on older rows. Downgrade drops the column and its index.
- `GET /audit-logs/`, `GET /audit-logs/{id}` and the export: every entry has `workspace` (`kind`, `id`, `name`; null
  without one). With `audit.view_scope` it is named only for a post where that permission is in effect, a group the reader
  may name (`node_named`) or the root; any other workspace of a row the reader may see is null. The CSV export ends with
  `workspace_kind`, `workspace_id`, `workspace_name`. New filters `workspace_post_ids` and `workspace_group_ids` (the
  workspace exactly, not what lies below it), narrowed like `post_ids` / `group_ids` (ids outside the reader's rights
  are dropped, none inside is 403 `filter_outside_scope` with `filter_name` `workspace_post_ids` /
  `workspace_group_ids`); the root has no filter.

## Coordinates of the districts of Kyiv

### Changed (data; no API change, no migration)

- `data/places/coordinates-2026-12.csv.gz` now has a coordinate for every district of Kyiv (29,524 codes, nine
  more): their Wikidata items have a coordinate but no KATOTTH ID, so `data/places/wikidata-links.csv` ties each
  code to its item by hand and `tools/places/wikidata_coordinates.py` reads it (`--links`; `--base` starts from an
  earlier file without asking every oblast again). Source and licence unchanged (Wikidata, CC0). On a server that
  loaded the earlier file, run `places coordinates` with the new file once (nine places updated).

## The media root must be there

### Changed (operations; no API change, no migration)

- In production the api and the media worker no longer start on an empty or unmounted media directory. A marker
  file `.watch-web-media-root` lives on `storage.upload_path`; with it the start goes on, without it a directory
  that holds files (more than `_tmp` and `lost+found`: an install from before) gets it written at the start
  (one WARNING) only when the database proves it: media_files or user_guide_files rows exist and the newest live
  ones are on disk at their paths; data without proving rows, rows whose files are absent and an empty folder are
  refused with one `MEDIA ROOT CHECK FAILED (<role>)` line and exit 3 (the api image checks before uvicorn,
  `media_tools check-media-root --if-production --adopt`). A relative `upload_path`, a missing, unreadable or
  non-answering (10 s) directory is refused too; production never creates the folder (development does). Only a
  service start (`--adopt`) and `init-media-root` write the marker: `check-media-root` alone is read-only, and in
  production `cleanup-legacy-thumbnails`, `reconcile-posters`, `reconcile-storyboards`, `probe-missing` and
  `expire-uploads` refuse on a missing or unmarked root. New install: `media_tools init-media-root` once, after the
  directory is mounted; it refuses (exit 3) when the database holds media rows whose newest files are not there,
  unless `--force`. `restore_reconcile --apply` refuses (exit 3, nothing moved) in production while the marker is
  missing. DEPLOYMENT.md recommends `chattr +i` on the mount point before mounting a share.
- The adoption proof tolerates an upload cut short (a row is committed before its file is moved): at least one of
  the newest live rows (older than 15 minutes) has its file and more are present than missing; an empty or stale
  folder never proves. `media_tools check-media-root --prove` runs the proof alone (read-only); `release.sh deploy`
  runs it with the target image when the probe found files without the marker, before switching. The proof and the
  marker write run under the 10 s deadline in a daemon thread. The probe container is named and removed with
  `docker rm -f` when it hangs (`timeout -k 10`). Rows that are all archived count as no rows.
- After a rollback the older image does not check the media root at its own restarts: the check belongs to the
  release that brought it (`release.sh rollback` still probes it before it switches).
- `docker-compose.yml` mounts `MEDIA_ROOT` with `create_host_path: false` (api, media-worker, imgproxy read-only):
  a missing host path stops the start instead of becoming an empty folder. Older releases still start where the
  folder exists.
- `deploy/release.sh deploy` and `rollback` probe the media root inside a container of the target release as
  `MEDIA_UID` (sh and coreutils only, with a timeout; `ok   media root DIR`), not on the host.

## Places

### Added

- The places dictionary: tables `places` (every unit of the administrative-territorial division from an oblast down
  to a village, and city districts, a tree with the ancestors stored on each row) and `place_editions` (the loaded
  editions of the KATOTTG codifier), and a nullable `posts.place_id` (migration `041_places`, `CONTRACT = False`:
  new tables and a nullable column, the previous release runs on it). No route yet.
- `python -m app.backend.cli.places import <file.csv.gz> --order <n> --date <YYYY-MM-DD> [--dry-run]` loads an
  edition from a normalised snapshot (upsert by code: a rename or a move keeps the id, a vanished code is archived,
  a returning one restored, places added by hand stay; the same file twice is a no-op), `places status` lists the
  editions and the counts. One audit row `place.import` (category `dictionaries`) and one `dictionary.changed`
  event with `dictionary: "places"` (every stream) per real load.
- `places coordinates <file.csv.gz>` sets the latitude and longitude of settlements and city districts from a file
  and leaves every other place as it is (audit row `place.coordinates`, one `dictionary.changed`).
- The image carries `data/places/`: the snapshot of the codifier edition of 07.07.2026 (order No. 1321, 31,744
  rows) and the coordinates of 29,515 settlements and city districts (Wikidata, CC0); `SOURCES.md` there has the
  sources, hashes and licences. The converters (XLSX to snapshot, Wikidata query) are development tools in
  `tools/places/`; the server reads only the `.csv.gz` (DEPLOYMENT.md "Places").
- `places import` is safe against a second run and a truncated file (no API change): a lease on the edition
  (`place_editions.claim_token`, `claimed_until`, `abandoned_at`; `loaded_at` is null until the load finishes), exit 3
  while another run holds it, exit 2 for another half loaded edition (`--abandon <id>`), an edition that archives more
  than max(50, 1 percent) of the places or an oblast (`--allow-archive N`), or one dated before the latest
  (`--allow-older`); a resumed load ends with the counts of one run. `places.name_search` and `places.manual_key` are
  compared exactly (utf8mb4_bin) so that i and the dotted i are different names. The coordinates file drops points
  shared by codes of different hromadas (28; 29,515 coordinates remain).
- Audit events `place.import` (params `order_number`, `edition_date`, the six counts) and `place.coordinates`
  (`file_name`, `updated_count`), and the dictionary name `places` in `dictionary.changed` (delivered to every
  stream): the contract (`api-contract/v1/openapi.json`) shows both.

### Changed (breaking)

- `POST /posts` needs a place: exactly one of `place_id` (a place of the dictionary) and `place_text` (a name; the
  text is matched against the live places, apostrophe and case insensitive, never transliterated: one match binds it,
  several are 409 `place_ambiguous` with `candidates` (id, name, level, path) and `place_parent_id` (a hromada or a
  raion) chooses, none creates a settlement added by hand). Neither is 422 `place_required`, both 422
  `place_conflict`, `place_parent_id` without `place_text` 422 `place_parent_needs_text`. Creating a place from the
  text needs `place.create` where the post is (403 `permission_required_for_action`, nothing written).
- `PUT /posts/{id}` takes the same three fields (all optional: a PUT without them keeps the place; an explicit null
  `place_id` is 422 `value_null`). A place is a field apart from the move: a request that moves a post and changes
  its place together with a waiting move is 422 `move_not_alone`.

### Added

- `PostResponse.place` (id, name, level, category and the names above it: oblast, raion, hromada, settlement,
  `is_deleted`) or null. While a place is bound, `region` and `city` are derived from it (the oblast name; the
  settlement or the city, null for a hromada or a raion); the request fields `region` and `city` are deprecated.
- Permissions `place.create` (tree, the administrator types), `place.update` and `place.archive` (system).
- Problem codes `place_not_found` (404), `place_archived`, `place_not_archived`, `place_ambiguous`,
  `place_from_codifier`, `place_name_taken`, `place_merge_target` (409), field codes `place_required`,
  `place_conflict`, `place_parent_needs_text`, `place_coordinates_pair`, `place_parent_level`; audit events
  `place.create`, `place.update`, `place.archive`, `place.restore`, `place.merge` (category `dictionaries`, each with
  one `dictionary.changed`). A `place.create` written by a post create or update publishes it in the same transaction.

### Added (routes `/api/v1/places`)

- `GET /places` (any authenticated user): search by `q` (at least 2 characters; prefix matches first, then
  settlements before hromadas, raions and oblasts, then the name), `level`, `category`, `parent_id`, `place_ids` (these
  places and everything under them; ids that are not places only narrow); `include_deleted` needs `place.archive`.
  Every place carries `path` (id and name of the places above it). `GET /places/editions`, `GET /places/{id}` (an
  archived place too), `GET /places/{id}/children`.
- `POST /places` (`place.create`, 201), `PATCH /places/{id}` and `POST /places/{id}/merge` (`place.update`),
  `POST /places/{id}/archive` and `/restore` (`place.archive`): only places added by hand are written (a place of the
  codifier is 409 `place_from_codifier`). A merge moves the posts bound to the place to `target_id` and archives it
  (`place.merge` lists the moved post ids). Every write is one audit row and one `dictionary.changed` (`places`).
- Locks: a write of a place takes its row first; a merge takes the two places in id order, then the posts bound to
  the source in id order; a post bind or a create under a parent takes the place row shared before anything else.

### Added (post filters)

- `GET /posts` and `GET /search/posts`: `place_ids` (posts bound to these places or to any place under them; an
  unknown id only narrows, never 403) and `has_place` (true / false).
- The legacy `region`, `region_contains`, `city` and `city_contains` read the value the response shows: the place's
  region and city for a bound post, the stored text for an unbound one, compared without regard to case and
  apostrophe forms (U+2019, U+02BC, backtick, U+2018 equal U+0027). The `city` sort follows the same value; a post
  without a place sorts by its stored text, a bound post whose place has no city (a hromada, a raion, an oblast) is null.

### Added (units, observations, media, statistics, export by place)

- `place_ids` on `GET /corps`, `GET /brigades`, `GET /corps/{id}/brigades` (units with at least one active post in
  the area that the caller sees, `post.view` in effect), `GET /observations/list-all`, `GET /search/observations`,
  `GET /media`, `GET /search/media` (the place the post has now, not `placement`), `GET /statistics` (the post, user
  by home post, observation and media figures; `post_ids` of the answer is the posts the figures cover) and the body
  of `POST /observations/report`. A place filter is a column filter: it only narrows and never answers
  `filter_outside_scope`; the scope narrowing runs first and is unchanged.
- `CorpsResponse.places`, `BrigadeResponse.places` (and `BrigadeUpdateResponse`): `[{id, name, post_count}]`, the
  oblasts of the unit's active posts the caller sees, the most posts first.
- The report `all_fields` has four columns after the unit columns: Область, Район, Громада, Населений пункт (the
  place of the post now; empty without one); the filter rows name `place_ids` ("Місця:"). The presets keep their
  layout.

### Added (match-posts backfill)

- `python -m app.backend.cli.places match-posts [--apply] [--report out.csv]`: binds posts without a place to the one
  settlement their typed region and city name (a dry run without `--apply`). Each bind writes a `post.update` audit
  row with the new optional param `via` (`match_posts`), visible in the contract of `GET /audit-logs/events`.

### Fixed (places, review round)

- `PUT /posts/{id}` that moves the post and names a new place in one request no longer answers 500 when another
  request creates the same place name first (the update retries once).
- `PATCH /places/{id}`: a concurrent rename or create of the same name answers 409 `place_name_taken` instead of 500;
  a move under a parent with a lower id and a merge no longer deadlock (place rows are locked in id order).
- A manual place with no oblast above it (created without a parent) is no longer the region of its posts: the
  region text stored on the post stays, in the response and in the `region` filters.
- `cli places match-posts` binds Kyiv and Sevastopol (an empty region, the city itself, or the oblast named after
  it, unless a settlement of that name fits too) and ignores a settlement type typed before the city ("m.", "s.",
  "smt", "selo"...); the CSV report has a `note` column.
- The report column "Населений пункт" shows the city as `PostResponse.city` does (Kyiv for Kyiv and its districts).
- `PUT /posts/{id}`: the place checks (archived place 409) run after the move's access checks (403 first).

## Restore into an empty database

### Fixed

- `db-backup restore` into a live database without tables (disaster recovery: MariaDB installed again, the
  database created and nothing in it) failed with a traceback (`the backup has no users table`, although it was the
  live side that had none). It now restores: a table the live database lacks has nothing to carry over, the plan
  and the summary say that the database held no tables, and the kept schema stays empty. A live database that
  holds only some tables restores the same way. New refusal `live_data_incomplete` (exit 3): the live database
  holds certificates but not their users; `backup_too_old` is now listed in BACKUPS.md too. No migration, no change
  to the API (BACKUPS.md "Restore into an empty database").
- After such a restore no id counter was raised (there is no replaced data to read them from), so new media files,
  guides, users and certificates got the ids of lost rows whose files are still on disk. `restore_reconcile` now
  reads the highest id in the file and folder names the application writes (originals, posters, storyboards,
  `_guides/<guide>/<file>/`, `issued/<user>/<certificate>/`, and what it moved aside) and with `--apply` raises
  the counters of `media_files`, `observations`, `user_guides`, `user_guide_files`, `users` and
  `user_certificates` past them, before it moves anything; the dry run lists them. BACKUPS.md orders the steps so
  it runs before the api starts (`migrate`, then the reconcile in a one-off api container, then `up -d`). It
  refuses with exit 3 and moves nothing when the media directory or the PKI store cannot be read, when a folder
  cannot be listed (`--allow-unreadable`), when the database holds media files, guide files or certificate
  packages and none of a kind is on disk (a share that is not mounted is an empty folder;
  `--allow-missing-files`), when a counter would go up by more than 1 000 000 (`--allow-large-id-jump`) or when
  the database does not raise a counter within 5 s (counters raised before that one stay raised).
- The media worker's stop no longer waits for running poster jobs (a job is several ffmpeg runs, minutes at
  worst): their ffmpeg is stopped and the jobs go back to the queue with the attempt not counted, as storyboards
  do. A stop takes about 30 s whatever `poster.timeout_seconds` is (an estimate: a database that hangs at the
  stop still holds the worker until Docker's `stop_grace_period`).
- The space check of `restore` and `verify --deep` takes the larger of the live database and the dump (an empty
  live database said that no room was needed). A new backup's manifest carries `uncompressed_bytes` (the SQL text;
  optional, older manifests stay valid and count with the size of the compressed file).

## Deadlocks: 503 database_conflict

### Added

- Problem type `database_conflict` (503, `Retry-After: 1`), declared on every operation next to `database_busy`:
  the database stopped the request's change as the victim of a deadlock (MariaDB error 1213) and rolled its
  transaction back. Nothing of it is stored; the client repeats the request after `Retry-After` (API.md "Concurrent
  change"). Before, such a request answered 500 `internal_error` with a traceback in the log; now one warning line
  with the request id. The server does not repeat the request (`POST /observations/create` keeps its one retry).
  A snapshot conflict (error 1020) stays 500 `internal_error`: it marks a write that did not lock first. The web
  translates the new code.
- `GET /health`: `database.deadlocks`, the number of requests the answering api process refused with
  `database_conflict` since it started (a number only, not part of `status`). Each one is a warning line with the
  request id, the statement's template (never its values) and the place in the code: a deadlock that comes back
  between the same routes is a lock order to fix.
- A deadlock in the last step of an upload (metadata, poster hold, audit row; the file and its row are stored
  before it) no longer answers an error: the step runs once more, and if it deadlocks again the upload answers the
  stored file and writes its audit row and `media.changed` alone (the poster comes after the hold runs out). A
  third deadlock leaves the stored file without an audit row: an ERROR line `NO AUDIT ROW`, counted in
  `/health` `database.deadlocks` (which now counts every deadlock the process could not absorb).
- A deadlock of the CRL publication after a committed revoke no longer fails the answer: the revoke answers 200 and
  the CRL stays stale until the next publication, as after a signer or file failure.

## Audit log (phase B): switches, retention, export

### Added

- `GET /audit-logs/settings` (`audit.view`) and `PATCH /audit-logs/settings` (`audit.view` and the new system
  permission `audit.manage`, held by `system_administrator`): the switch (`enabled`) and the retention
  (`retention_days`, null: kept) of every audit category, with `switchable`, the `always_written` events of the
  category, `updated_at` / `updated_by`, and the server's `min_purge_age_days` and `cache_seconds`. A change writes
  one `audit.settings_update` row (new event, category `audit`, param `category_names`, the values before and after
  in `old_values` / `new_values`). Problems: 422 `audit_category_not_switchable` (`category_name`) for the category
  `audit`, 422 `audit_purge_too_recent` (`category_name`, `min_days`) for a `retention_days` below the minimum; field
  error `audit_categories_duplicate`.
- `GET /audit-logs/events`: every event has `always_written` (written whatever the switch of its category:
  `session.certificate_mismatch`, `role_assignment.*`, `system_role_assignment.*`, `role.delete`,
  `role.permission_remove`, `role.update`, `user.update`, and `role.permission_add` and `user.create`, which widen
  rights like a grant).
- Changed value of an existing field: `switchable` of `GET /audit-logs/events` is now false for the
  `always_written` events too (it was true for every event of a switchable category). A client that offered "this
  event stops when its category is off" by `switchable` keeps working; one that derived the category's switch from
  an event's `switchable` reads `GET /audit-logs/settings` instead.
- A category that is switched off writes no audit row: the request answers as before, its changes are committed
  and its real-time events are published (they never depend on a switch). The category `audit` and the
  `always_written` events are written whatever the switches say; a search with `reads` off stays a read (no write
  transaction).
- `GET /audit-logs/export`: the entries matching the filters of the list as one streamed file, `format=jsonl`
  (`application/x-ndjson`, each line an entry of the list) or `csv` (a header line, JSON columns as JSON texts,
  formula leads defused), `Cache-Control: no-store`. For the readers of the log (`audit.view` or `audit.view_scope`,
  the gate of the list) who hold an export right: `audit.view` with `audit.export` (new system permission, held by
  the built-in `auditor` and `system_administrator` roles) gives every entry, otherwise the entries where
  `audit.view_scope` and `export.create` are both in effect, without device fields; a reader whose rights meet
  nowhere answers 403 `permission_required_for_action` and nothing is written. One `audit.export` row per export (new event, category `audit`; params `export_format`,
  `row_count`, `coverage`). The built-in role `auditor` now holds `audit.view` and `audit.export` (seeding adds it).
- `tests/docker/audit_purge.py`: the live check of the purge on MariaDB 11.8 (retention under concurrent writers,
  archives against the removed ids, the purge lock, the restore carry-over).
- Audit retention: audit rows are removed only by the `audit-purge` tool service (`docker-compose.audit.yml`,
  `python -m app.backend.cli.audit {retention,purge,list,verify}`, a user of its own, `AUDIT_UID` / `AUDIT_GID`) and
  its daily timer (`deploy/systemd/watch-web-audit-retention.{service,timer}`), by category and age, never below
  `audit.min_purge_age_days`. The rows are written to an archive folder first (`AUDIT_ARCHIVE_DIR`, a host directory
  outside the project, mounted into that service only: `rows.jsonl.gz` and `manifest.json`), and every removal is one
  `audit.purge` row (new event, category `audit`; params `category_name`, `older_than_days`, `cutoff`, `row_count`,
  `min_id`, `max_id`, `archive_name`, `archive_sha256`, `via`; the count and the ids are those of the rows removed,
  moved on batch by batch, so a killed run leaves a row that names no stored row), never removed itself. The tool
  runs only on the schema of its own release (`SCHEMA CHECK FAILED (audit-purge)`, exit 3, after a rollback by tag
  or before the api has migrated): its archive holds the columns it knows. There is no purge route and no
  `audit.delete` permission. `deploy/release.sh` checks the audit lines of `.env` (directory, ids of its own).
  Settings `audit.archive_dir`, `audit.purge_batch_size` (5000), `audit.purge_max_rows` (200000).
- A database restore keeps the purges and the settings of the audit log (carry-over): rows a purge removed after
  the backup was taken are removed again and its `audit.purge` row comes along; `audit_settings` stays as it is now.
  The rows `database.restore` / `database.undo_restore` have the new optional param `reapplied_purge_count`, and the
  restore summary prints it.
- The audit settings are read on an engine of their own, one connection per process (budget: one more connection
  per api worker, for the media worker and for a CLI that writes audit rows), never on a second connection of the
  request pool; the api reads them at start, one read runs at a time, and a read that fails keeps the last value
  (logged once) instead of failing the write.
- Setting `audit.min_purge_age_days` (`MYSETTINGS_AUDIT__MIN_PURGE_AGE_DAYS`, default 180): the youngest rows a
  purge may remove, the same for every category.

### Database

- Migration `040_audit_settings` (`CONTRACT = False`): table `audit_settings` (`category` primary key, `enabled`,
  `retention_days`, `updated_at`, `updated_by`); seeding inserts a row per category (on, no retention). The previous
  release runs on it unchanged (it writes every category).

## Users by unit: the base role follows the home (owner, 2026-12-10)

### Changed (breaking)

- `PATCH /users/{id}` with `post_id` or `home_group_id` that changes the home (post to post, post to group, group to
  group, group to post) now moves the base role of the user's type: the assignment of the type's built-in tree role
  at the old home node is removed and the role is given at the new home in the same transaction (a new assignment
  id, `created_by` the caller; an assignment of the role the user already has at the new home is kept and the old
  one only removed). Before, a home move changed no assignment and the user kept the rights of the unit they left.
  Roles given by hand stay (other roles at the old home, the base role at any other node), as do a base role that
  acts at the root (`system_administrator`) and the system roles. A user without a home has the base role at the
  root: the first home takes it from the root to the home node. Users moved before this release keep the base role
  where it was left (the rows cannot be told from roles given by hand; no migration) and their next move moves
  nothing: list them with `authz_report --base-roles` (below) and move the role with the assignment routes.
- The move of the base role is a grant at the new home: the caller needs `user.update` and every permission of the
  base role there (403 `grant_exceeds_own_permissions`, already declared on the route; answered before the state of
  the new node, nothing is written), besides `user.update` covering both homes as before. With `user_type` in the
  same request the answer is that of two requests, the type change and then the move: the base role that moves and
  must be grantable at the new home is the new type's, and the user ends with it at the new home, once. Not at the
  home: a new type whose base role acts at the root (`system_administrator`) puts it at the root, and a change away
  from `system_administrator` leaves `administrator` at the root (a type change keeps the node of the role it
  replaces; only a user who had no home takes it to the new home).
- Audit: a home move that moves the base role writes `role_assignment.delete` (scope: the old home, `old_values` the
  removed row) and `role_assignment.create` (scope: the new home; none when the role was already held there) next
  to `user.update`, whose `new_values.moved_assignments` lists `{before, after}` or `{before, merged_into}`. Events:
  the two `user.changed` of a home move, unchanged. No new error code, audit event, event type or schema change;
  the contract file changes only in the description of `PATCH /users/{user_id}`.
- `PATCH /users/{id}` with `post_id` or `home_group_id` now takes the locks of a type change (the user's
  assignments and their roles, shared, after the user's id), in the same order.

### Added

- `python -m app.backend.cli.authz_report --base-roles [--json]`: read-only list of the users whose type's tree base
  role is not held at their home node (id, username, type, home node, the role and where it is held; deactivated
  and archived users marked; types whose base role acts at the root left out). It shows the users moved before the
  rule above. Nothing is changed and there is no `/health` field for it.

## Users by unit (phase B): a corps, a brigade or a group as the home node

### Added

- A user's home node may be a scope group of any kind (the staff of a corps, a brigade or a plain group) instead of
  a post: form field `home_group_id` on `POST /users/` and `PATCH /users/{id}`, never together with `post_id` (422,
  field error `home_node_conflict` on `home_group_id`). Setting one home clears the other; a home cannot be removed.
  `home_group_id` is on every user record (`GET /users/`, `/users/{id}`, `/search/users`, the create and update
  answers), on `GET /auth/me` and on the login answer (`POST /auth/login`, `LoginResponse`: next to `post_id`);
  `home` is then `{kind: "group", ...}`, `post` null, and `brigade` / `corps` name
  the home group itself when it is one.
- `POST /users/` with `home_group_id`: the tree base role of the type is assigned at the group; `user.create` (and
  `certificate.view` / `certificate.create` with a certificate file) must cover the group, held at it or above it
  (403 `permission_required_for_action`, the same for an unknown or archived group outside the caller's scope);
  inside it an unknown group answers 404 `scope_group_not_found`, an archived one 409 `scope_group_archived` (new
  code, param `group_id`).
- `PATCH /users/{id}` with `home_group_id`: a move needs `user.update` covering the user and the new group (403
  `permission_required_for_action`, action `move_user`), then 404 `scope_group_not_found` / 409
  `scope_group_archived`; the current home group sent again is accepted. A home move, to a post or a group, changes
  no assignment (changed 2026-12-10: the base role follows the home, see above). A group with a waiting move can become a home. A type change puts the bar of the new base role at
  the home group, as at a home post.
- Events: `user.changed`, `session.changed` and `certificate.changed` of a user homed at a group go to the holders of
  the permission at the group and above it, never below it (outbox scope key `cg:<id>`; the stream message shows
  `scope: {kind: "group", id}`). A home move publishes `user.changed` at the new and at the old home.

### Fixed

- `POST /users/` and `PATCH /users/{id}` with `post_id` or `home_group_id` no longer answer 500 when the post or the
  group is archived at the same moment (MariaDB error 1020 on the foreign key check: 15 of 20 concurrent pairs for a
  create at a post before the fix): the home node is locked shared before the user, and the request answers 200 or
  409 `post_archived` / `scope_group_archived`.

### Database

- Migration `039_user_home_group` (`CONTRACT = True`, minimum code head `039_user_home_group`): nullable
  `users.home_group_id` with the foreign key `fk_users_home_group_id` to `scope_groups.id` and the index
  `ix_users_home_group_id`. Code older than this revision would treat users homed at a group as users without a
  home and cannot read the `cg:` event keys, so the schema check refuses it (RELEASE.md). The downgrade removes
  `cg:` rows of `outbox_events`, the column, and the minimum.

### Changed

- "Covers a user" has one definition for every route that reads a user's home (`AuthContext.covers_user`): a home
  post, the permission in effect at the post (as before); a home group (`users.home_group_id`), the permission held
  at the group or above it (a grant below the home group does not cover its staff); no home, held at the root. It
  decides `GET /users/{id}` and every write to a user, their sessions, assignments and certificates, and the names of
  users in the observation report's filter rows.
- `GET /users/` and `/search/users` list the users `user.view` covers by their home node (and the caller); archived
  ones where `user.archive` covers them. The home side of `post_ids`, `group_ids`, `corps_ids`, `brigade_ids`
  (`membership` = home | any) is the home node: the home post there, or a home group that is the node or lies below
  it.
- `GET /certificates/` lists the certificates of the users both `certificate.view` and `user.view` cover by their home
  node; `corps_ids` / `brigade_ids` also match users homed at the unit itself or at a group below it.
- `GET /statistics/`: the user figures count the users `statistics.view` covers by their home node (users homed at a
  group were counted only by a caller at the root).
- User guides: a caller homed at a group (no tree grant needed) sees the guides whose audience lies on one path with
  the home group, as a home post does.
- Restore: the carry-over leaves a placeholder user without a home group the restored data lacks (as for a home
  post).
- Audit rows about a user homed at a group (user, session, certificate events) have the scope of the home group
  (`g:<id>`), read with `audit.view_scope` at the group or above it.

## Media: a media file by id answers as an observation by id

### Changed (breaking)

- Every route that takes a media id (`GET /media/{media_id}/info`, `/download`, `/stream`, `/thumbnail`,
  `/storyboard`, `POST /media/{media_id}/share`, `/thumbnail/regenerate`, `/archive`, `/restore`) answers by the
  rule of the observation routes (owner decision 2026-12-10: "ids carry no information, the refusal comes anyway,
  the rules are unified"). It replaces the one 404 of 2026-12-09 (unknown and foreign media alike 404
  `media_not_found`), an entry of this unreleased section that is gone with it: against the behaviour before
  2026-12-09 the 403 of a foreign media is unchanged (`post_access_denied` with `post_id` and `resource_type`, or
  `no_post_assigned`), what changed is listed below.
  - an unknown id: 404 `media_not_found` (as before);
  - an existing media of a post where `media.view` is not in effect for the caller: 403 `post_access_denied`
    (`post_id`, `resource_type` `media`), or `no_post_assigned`, the code, members and order of
    `GET /observations/{observation_id}/frequencies` and the observation writes, whatever the request headers
    (`Range`, `If-None-Match`: never a 304 or an `ETag` before the access checks);
  - existence, then scope, then state, as the observation routes: a caller outside the post gets the same 403 for
    a live media, an archived one and a media of an archived observation. Against the behaviour before 2026-12-09: an archived
    media on a read route and a media of an archived observation answered their 404 (`media_not_found`,
    `media_observation_not_found`) before the 403; `resource_type` is `media` on every route (it was `media
    thumbnail` / `media storyboard` on three).
- After the 403 checks (`media.view`, then `media.update` / `media.archive` at the post: `post_write_denied`, then
  `media_not_owner` / `observation_not_active`, then 409 `post_archived`) the state: an archived media is 404
  `media_not_found` on the reads and on `/archive`, 409 `media_not_archived` is the answer of `/restore` for a live
  one. Kept from 2026-12-09, as fixes: `/thumbnail/regenerate` acts on an archived media only where `media.archive`
  is in effect too (else 404 `media_not_found`; it regenerated with `media.update` alone); a media of an archived
  observation is 404 `media_observation_not_found` only for a caller who sees archived observations there
  (`observation.view` and `observation.archive` in effect at the post) and 404 `media_not_found` for everyone else
  at the post (an archived observation is not there for them on the observation routes either); `/archive` and
  `/restore` of old data without an observation need `media.archive` at the root (403
  `permission_required_for_action`, `archive_media`; before 2026-12-09 neither route checked `media.archive`
  anywhere for such a media, the uploader's ownership was enough).
- `POST /media/list-all-attached` follows the same order: an unknown observation 404 `observation_not_found`, then
  `media.view` at its post (403 `post_access_denied`, archived or not), then the archived observation 404
  `observation_not_found` (an outsider got that 404 for an archived observation and the 403 for a live one).
- Upload sessions (`GET` / `HEAD` / `PATCH /media/uploads/{upload_id}`, `/complete`, `/abort`): `media.view` and
  `media.create` at the post of the session are checked before ownership, as the observation writes do. A caller
  outside the post who is not the creator gets 403 `post_access_denied` / `post_write_denied` / `no_post_assigned`
  (was 403 `upload_session_not_owner`); `upload_session_not_owner` stays for a caller with both in effect there.
  No code joined or left an operation.
- Uploads (`POST /media/upload`, `/media/nginx-upload`, `POST /media/uploads`): the same order. An unknown
  observation 404 `observation_not_found`; `media.view`, then `media.create` at its post, archived or not (a caller
  outside the post got 404 `observation_not_found` for an archived observation and the 403 for a live one); 409
  `post_archived`; then the archived observation 404 `observation_not_found` (an archived observation of an
  archived post answered that 404, now 409 `post_archived`, as the observation writes). The state is still decided
  on the locked rows (post, then observation, shared) and again in the store transaction: nothing lands in an
  archived parent (raced on MariaDB 11.8, `tests/docker/upload_archive.py`). No code joined or left an operation.
  `POST /media/uploads/{upload_id}/complete` and the store transaction of every upload use the same order for the
  state: with the post and the observation both archived they answer 409 `post_archived` (was 404
  `observation_not_found`); only the order of the two checks changed, on the same locked rows.
- Old data without an observation has no post: its node is the root. Every route of it needs `media.view` at the
  root, 403 `permission_required_for_action` (`permission` `media.view`, new `action` value `view_media`; the reads
  answered 404 `media_observation_not_found` to anyone, `/archive` and `/restore` acted for the uploader). With it the reads answer
  404 `media_observation_not_found` as before.
- nginx: no change. The stream location hands a refusal of its access question to the API, whose problem the
  client gets; a 403 is the ordinary refused answer of `auth_request` (the 404 of 2026-12-09 went the same way
  through nginx's "unexpected status" path, with an error log line per request).
- Contract (`api-contract/v1/openapi.json`), against the one before 2026-12-09: `permission_required_for_action` joined the
  403 of the six read operations (`get_media_info`, `download_media_file`, `stream_media_file`,
  `get_media_thumbnail`, `get_media_storyboard`, `share_media_thumbnail`) and of `archive_media_file` and
  `restore_media_file`; descriptions. `post_access_denied` and `no_post_assigned` are on all nine operations, as
  they were. No schema or param was added, renamed or removed. Web: handle 403 `post_access_denied` /
  `no_post_assigned` on these routes as on the observation routes, 404 `media_not_found` as "not available" (API.md
  "One media file by id"); a client already changed for the one 404 gets the 403 back.
- Code: `api/shared/helpers/media_helper.py` `load_media_in_scope` (the one lookup of a media by id: existence,
  then `media.view` where the media is), `get_viewable_media` (the reads: plus the state), `observation_of_media`,
  `sees_archived_media`; `get_media_or_404` and `get_observation_from_media` are gone. Tests:
  `tests/media/test_media_like_observations.py` (every media route: unknown id 404, foreign id 403, own id
  answered; a media 403 compared with the observation 403 of the same post).

## Documents: corrections (2026-12-09)

### Changed

- Only text: the description of the OpenAPI document (`info.description`, "Typed client") names
  `--default-non-nullable false` in the openapi-typescript command, and the description of `observation_id` of the
  `observation.changed` data names `GET /observations/list-all?id=<id>` (there is no `GET /observations/{id}`).
- `db_backup restore` prints `N waiting move(s) cancelled, N event row(s) removed` in its carry-over summary (also for
  `undo-restore`).
- README, ENV.md (minimal `.env`), DEPLOYMENT.md, BACKUPS.md ("Known limits"), RELEASE.md, PKI.md, WEB_TOOLING.md,
  WEB_DEV_AND_RELEASE.md, the web kit `client.ts` (relative URLs, same origin): corrected against the code;
  `tests/infra/test_env_example.py` keeps every `${VAR:?...}` of the compose files in `.env.example`.

## Observations: Idempotency-Key on create

### Added

- `POST /observations/create` takes an optional request header `Idempotency-Key` (16 to 64 letters, digits, `-`,
  `_`). The same key with the same request (the body as sent) answers 200 with the observation the first request
  created, with the response header `Idempotency-Replayed: true`, and writes nothing again (no observation, audit row
  or `observation.changed`); with another request 422 `idempotency_key_reused` (new problem type); a malformed key
  422 `validation_error` with the new field code `idempotency_key_invalid` (`location: header`). The access checks
  run before the key is read; a key belongs to its user and answers for 24 hours. Without the header nothing
  changes. API.md "Creating an observation"; web kit `newSubmitKey()` and `createObservation()`.
- Database: migration `038_idempotency_keys` (CONTRACT = False), table `idempotency_keys` (user, operation, sha256
  of the key, sha256 of the request, resource id, created_at; unique index on user, operation, key hash). The media
  worker removes rows older than a day in its sweep. After a restore, keys younger than the backup are gone (BACKUPS.md).
- Code: `services/idempotency.py`, `utils/db_errors.is_unique_violation_of`.
- Clients (owner decision 2026-12-09): the key belongs to the form's content, not to a click: the same key on every
  press of "Send" with unchanged fields (kept with the draft), a new one after a changed field or a 200. A repeat of a
  create archived since answers 200 with `is_deleted: true`, never 404 (a 404 would keep the form and the next send
  would bring the archived observation back). API.md "Creating an observation" has the table of what the form does
  with each answer; web kit `createObservation()` returns `archivedSince`. A post archived since replays only for
  rights reaching it from above (a grant at the post itself answers 403). Contract: descriptions only.

## Observations: media ids follow media.view

### Changed (breaking)

- `ObservationWithMedia.media_ids` (`GET /observations/list-all`, `GET /search/observations`, and the answers of
  `POST /observations/create`, `PUT /observations/{id}`, `POST /observations/{id}/archive` and `/restore`) is present
  only where `media.view` is in effect at the observation's post, and ABSENT from the body elsewhere (never null; `[]`
  still means an observation without files). A list decides per row. Before, every reader with `observation.view`
  saw the ids and the count of the files. The schema: `media_ids` left `required` and lost its default (API.md
  "Authorization: pages, buttons, scope").
- Known, unchanged, pending an owner decision: the audit log and `GET /statistics` still name media to readers
  without `media.view`, by their own permissions (API.md, same section).
- Code: `utils/validators.AbsentMembersModel`, a response base whose class names the members a body may leave out
  (`absent_members`); every other None member stays null and required.

## Token signing: Ed25519 keys with rotation

### Added

- `GET /health`: part `token_keys` (`TokenKeysHealthModel`) with `status` (`healthy`, or `degraded` when the
  rotation is overdue or the keyring on disk can no longer be read: the api goes on with the keyring it loaded, a
  restart would fail, the log has one warning line per distinct error) and `rotation_overdue` (the active signing
  key is older than `security.token_key_rotation_days` plus 7 days). Nothing else: no kid, date, age, key count or
  directory. The overall `status` follows it (degraded); null only when the process never loaded a keyring (never
  in production: the api does not start without one).
  `GET /health/ready` ignores it: an overdue rotation never makes the api unready.
- `POST /api/v1/auth/login` and `POST /api/v1/auth/refresh` may answer `429` from nginx when one client certificate
  exceeds their limit: an infrastructure answer without a problem body, handled by status (wait, then try again;
  API.md "Errors").
- Deployment (DEPLOYMENT.md "Token keys"): `.env` needs `JWT_KEYS_DIR`, `JWT_KEYS_UID` and `JWT_KEYS_GID` (compose
  stops without them); the keyring directory is mounted read-only into the api only, which joins `JWT_KEYS_GID`. The
  tool service `jwt-keys` (profile `tools`, no network, no `.env`) runs `init`, `rotate`, `prune`, `status`, `check`;
  `deploy/systemd/watch-web-jwt-rotate.timer` rotates monthly and `watch-web-jwt-prune.timer` prunes daily, both only
  where the image has the tool. `deploy/release.sh` checks the keyring from the release it deploys or rolls back to
  (`ok   token keys: <dir>`), before anything changes. Set the keyring up (`jwt-keys init`) before the deploy.
- Deployment, nginx: the login and refresh limits are a zone in `nginx-http.conf` and its locations in
  `nginx-app.conf`; unpacking the release installs neither. Back up the installed copies, copy both files together,
  carry the server's own values over, `sudo nginx -t`, `sudo systemctl reload nginx` (DEPLOYMENT.md "Upgrading to
  token keys", step 5; RELEASE.md "Move a release to the server", step 5).

### Changed

- Tokens are signed with Ed25519 keys (JWS `alg` `EdDSA`) of a keyring on the server (`security.jwt_keys_dir`,
  rotated with `python -m app.backend.cli.jwt_keys`): the header carries the `kid` of the key, the claims `iss`
  (`security.token_issuer`) and `aud` (`security.token_audience`); a token without them or signed otherwise is
  refused. HS256 and `security.secret_key` are gone; `MYSETTINGS_SECURITY__SECRET_KEY` stays in `.env` for one more
  release, read only by the releases before this one (a rollback). Tokens stay opaque strings to the client.
- Every signed-in user logs in once again after the upgrade: the tokens of the previous release answer 401
  (`invalid_token`; the refresh `invalid_refresh_token`). With a client certificate the client can log in by itself.
  No schema change.
- `app.environment` must be exactly `development` or `production`; any other value (a misspelled or capitalised one
  included) stops the start.

## Observations: two statuses

### Removed

- Observations: statuses `confirmed`, `false_positive`, `under_review` removed (never written: leftovers of the
  first scaffold); `ObservationStatus` is `active` and `disappeared` only. `statuses` with a removed value answers
  422 `validation_error` with item code `enum` on `GET /observations/list-all`, `GET /search/observations` and
  `POST /observations/report` instead of an empty result. No schema change: the column is a plain string; a stored
  value outside the set is still shown as stored.

## Observation report: export audit, coverage, columns, grouped presets, file writer

### Added

- Audit: every `POST /observations/report` writes one `observation_report.export` row (category `exports`,
  switchable): params `report_type`, `row_count`, `observation_count`, `result_post_count`, `coverage` (`all`,
  `limited`), `file_sha256` and the optional `dropped_count` (the ids of `post_ids`, `corps_ids` and `brigade_ids` the
  filter scope rule dropped, every field together; absent when none was); `new_values` hold the filters (the kept ids
  only) and `post_ids`. The row is scoped to the lowest node (a group, a post or the root) that holds every post of
  the rows, every kept `post_ids` entry and every kept `corps_ids` / `brigade_ids` unit that exists; with none of
  them, the lowest node holding the caller's report scope. User ids have no node. A failed audit insert answers 500
  and sends no file. API.md "Audit log".
- The file names its export: a meta row "Ідентифікатор вивантаження: <id>" (after the generation date) and the custom
  document property `export_id` hold the request id of the response, the `request_id` of its audit row.
- The filter block states its coverage first: "Охоплення:" (every post of the system, or the number of posts in the
  caller's rights, archived posts left out also under `include_deleted`, with their lowest units), then
  "Додаткові фільтри:" when no other filter is given; the line "Фільтри: Всі записи" is gone.
- The body takes every filter of the observation list: besides the plurals it had, `frequency_kind`, `is_disappeared`,
  `disappeared_by_ids`, `comment_contains` (at most 100 characters, the free-text rule), `last_n_days` (1 to 365; with
  `observed_at_from` / `observed_at_to` 422 `date_filters_conflict` on `#/last_n_days`, as in the list),
  `updated_at_from` / `updated_at_to`, `disappeared_at_from` / `disappeared_at_to`; plus `observation_ids` (a test
  keeps the body and the list in step).
- `band_rows`: `matching` (the default and the earlier behaviour: the rows are the bands meeting every band
  condition) or `all` (an observation qualifies when one band it may show meets them all, and every band it may show
  is a row: of the report type's kind for a preset, of every kind for `all_fields`). The filter block names which
  bands are shown ("Смуги:") when a band condition beyond the report type's kind is given.
- Field code `report_kind_conflict` (422 item, no params, on `#/frequency_kind`): `frequency_kind` differs from the
  kind of the preset (`rc` for `rc_freq_part` / `rc_freq_grouped`, `video` for `video_freq_part` /
  `video_freq_grouped`); the same kind is accepted.
- Report types `rc_freq_grouped` and `video_freq_grouped` (the `ObservationReportType` enum, listed by
  `GET /observations/report/types` as "RC частоти з групами" / "Відео частоти з групами"; audit `report_type` takes
  them): the columns of `rc_freq_part` / `video_freq_part` with the emitter group ("Група", the band's `link_group`,
  empty without one) after frequency max, titled "ЗВІТ ПРО СПОСТЕРЕЖЕННЯ - RC ЧАСТОТИ (З ГРУПАМИ)" /
  "... - ВІДЕО ЧАСТОТИ (З ГРУПАМИ)", with the kind and every rule of their preset.

### Changed

- Every list filter of the body (`observation_ids`, `user_ids`, `post_ids`, `corps_ids`, `brigade_ids`,
  `signal_type_ids`, `tag_ids`, `statuses`, `disappeared_by_ids`) answers `[]` with 422 `validation_error` (item code
  `too_short`, `min_length` 1, on its pointer); `[]` was taken as no filter. Leave the field out for no filter
  (contract: `minItems` 1).
- `all_fields` has 24 columns: user, post, post code, corps, brigade, signal type, category, status, confidence
  level, band kind, emitter group, frequency min / max / center, bandwidth, observed date, observed time, disappear
  time, duration (minutes), disappearance marked by, comment, creation date, tags, archived (new: post code,
  category, status, confidence level, observed date, disappearance marked by, archived). Status and confidence are
  words ("Активне", "Зникло"; "Низький", "Середній", "Високий"), in the rows and in the filter block; another
  stored value is shown as stored.
- `rc_freq_part` / `video_freq_part`: the first column is the observed date (from `observed_at`; it was the creation
  date); the disappear time column is wider.
- Every layout: rows are ordered by observed time, then observation, then band; a disappear time on a later Kyiv day
  than the observed one carries "(+N д)"; the row fill alternates per observation, not per band.
- Archived rows (the band or its observation, with `include_deleted`): "Так" in the `all_fields` column "Архів",
  grey italics in the presets with the header line "Сірим курсивом - архівні записи". Archived tags, signal types,
  categories and units are marked " (архівовано)" in the rows (tags read " (видалено)" before), archived posts,
  signal types and tags in the filter block; the filter row "Включати видалені:" reads "Включати архівні:".
- The filter block names every filter given, and posts, signal types, tags and users as `name (#id)`: the posts of
  `post_ids`; a signal type where `signal_type.view` is held anywhere or it is in the rows; a tag where `tag.view` is
  held anywhere or it is on a row (every tag was named); a user (also of `disappeared_by_ids`) only when the caller is
  that user, `user.view` covers the user's home, or the user wrote or marked a row; any other id as `#id`. The units
  of `corps_ids` / `brigade_ids` are named by the rule that kept them (the filter scope rule: a unit on one path with
  a node where each of the report's two permissions is held, such as the brigade and corps of the caller's post, as
  the coverage row names it, or recorded on an observation the report can include; a unit was named only where both
  permissions were held at or above it); a group of another kind than its field as `#id`. The labels
  "ID постів:", "ID типів сигналів:", "ID користувачів:" read "Пости:", "Типи сигналів:", "Користувачі:". A row whose
  post, signal type or user is not loaded shows `#id` too.
- The report copy and `GET /observations/report/types` (labels and descriptions of `ObservationReportType`, which
  name the columns of each type) are written with the Cyrillic letters і / І where Latin i / I stood ("ЗВІТ ...
  ВІДЕО ЧАСТОТИ", "Критерії відбору даних:", "Відео частоти", "Повний звіт (всі поля)"): a search or a comparison of
  these texts finds them now.
- The workbook is written by XlsxWriter (3.3.1, `requirements.txt`) through its public API, as a stream through a
  temporary file in a directory of the report under `TMPDIR` (removed when the report is done or fails), in a worker
  thread off the event loop; only the zipped file is held in memory. The workbook build of 20000 `all_fields` rows
  takes about 3.85 s in-process (0.19 ms per row; the 17-column openpyxl build was about 0.3 ms per row),
  `rc_freq_part` about 1.5 s; a 20000-row `all_fields` export needs about 50 MB of `TMPDIR`. DEPLOYMENT.md.
- Text in the file: a CR LF or CR is one LF in the cell; text shaped like XlsxWriter rich-string markup (starting
  with `<r>`, ending with `</r>`) is written escaped, as the exact text; a cell over 32767 characters fails the report
  with 500 instead of a cut text.
- `comment_contains` (report body, `GET /observations/list-all`, `GET /search/observations`) follows the free-text
  rule: a control character answers 422 `text_control_character`, a script pattern `text_script_pattern`.

### Fixed

- A control character in stored text no longer fails the report with 500: it is written with the standard's
  `_xHHHH_` escape.

### Notes

- Unchanged and now documented (API.md "Observation report filters"): with `include_deleted` the report matches
  its band conditions against archived bands as well (at the posts where `observation.archive` is in effect); the
  list matches active bands only.

## List filters: plurals

Filters by the ids of related records are plurals (repeated parameters, any of the values; every field given
holding). The singles they replace are removed, never deprecated (no web client used them yet): like any parameter a
list does not know, each answers 422 `validation_error` with item code `extra_forbidden` (send `?post_ids=7` for
`?post_id=7`). `id` stays an exact single on every list. Scope fields (`post_ids`, `group_ids`, `corps_ids`,
`brigade_ids`, and `parent_ids` of the scope group list) follow the filter scope rule (next section); every other
filter only narrows and never answers 403.

### Added

- `GET /observations/list-all`, `GET /search/observations`: `user_ids`, `post_ids`, `signal_type_ids`, `corps_ids`,
  `brigade_ids`, `statuses` and `disappeared_by_ids` (who marked the disappearance; the names of the report body);
  `updated_at_from` / `updated_at_to`, `disappeared_at_from` / `disappeared_at_to` (inclusive; an observation that has
  not disappeared is outside any disappeared range).
- `GET /media/`, `GET /search/media`: `observation_ids`, `post_ids`, `user_ids` (the uploader), `corps_ids`,
  `brigade_ids` (with `placement` as before); `duration_from` / `duration_to` (seconds, at least 0; media without a
  duration are outside any range); `video_codec` / `audio_codec` (exact; the ffprobe codec name,
  `^[a-z0-9_]{1,64}$`, another value 422 `string_pattern_mismatch`); `thumbnail_status` (the `ThumbnailStatus`
  enum, now a schema of the document: exactly the items with that `thumbnail_status`); `file_hash` (64 hex digits in
  either case, exact; another value 422 `string_pattern_mismatch`); `sort_by` takes `duration_seconds`.
- `GET /posts/`, `GET /search/posts`, `GET /corps/{corps_id}/posts`, `GET /brigades/{brigade_id}/posts`:
  `group_ids` (posts at or below any of the groups, of any kind), `corps_ids`, `brigade_ids` (an id of another kind
  matches nothing); `user_count_from` / `user_count_to` (inclusive, at least 0).
- `GET /scope-groups/`: `parent_ids` (direct children of any of the groups), `description_contains` (at most 100
  characters, the free-text rule), `created_at_from` / `created_at_to` (inclusive).
- `GET /users/`, `GET /search/users`: `post_ids`, `corps_ids`, `brigade_ids` and the new `group_ids` (any kind), each
  matching as the singles did (the home post at the node or below it, or a role assignment there, chosen by
  `membership`); `role_ids` (users holding any of the roles through a tree assignment at a node that is not archived
  or through a system assignment, the role not archived; an archived or unknown role matches nothing; no `role.view`
  needed: the roles of a listed user are readable through `GET /users/{user_id}/assignments`; a condition of its
  own, never "the role at that node"); `last_activity_from` / `last_activity_to` (inclusive; users without a live
  session never match).
- `GET /roles/`, `GET /search/roles`: `permissions` (roles holding any of them; the values of the new `Permissions`
  schema, an unknown name answers 422 item code `enum`).
- `GET /signal-types/list-all`, `GET /search/signal-types`: `category_ids`.
- `GET /certificates/`: `user_ids` (owners), `post_ids`, `corps_ids`, `brigade_ids` (the owner's home post now: any
  of the posts, in any of the corps with their brigades, in any of the brigades); `label_contains` (at most 64
  characters, the length of a label; any case; the certificate label grammar: trimmed, no control or format
  characters, item code `certificate_label_invalid`); `serial` (hex in either form, as nginx writes it, `0A1B` or
  `0a:1b`, or as stored, `a1b`; leading zeros ignored; pattern `^[0-9A-Fa-f]+([:-][0-9A-Fa-f]+)*$`, at most 64;
  legacy and configured rows hold no serial and never match); `revoked_from` / `revoked_to` (inclusive).
- `GET /brigades/`: `corps_ids`.
- `GET /audit-logs/`: `events`, `categories`, `user_ids` (who acted), `resource_types` (each exact, at most 50
  characters), `resource_ids`, `post_ids`, `group_ids` (rows at any of the groups or below them), `corps_ids`,
  `brigade_ids`. `request_id` and `session_id` stay exact single identifiers.

### Changed

- The post lists above: `name_contains`, `code_contains`, `region_contains`, `city_contains` and
  `description_contains` follow the free-text rule (single line, their length limits as before): a control
  character answers 422 item code `text_control_character`, a script pattern `text_script_pattern`.
- `GET /users/`, `GET /search/users`: `membership=assigned` (and the assigned side of `any`) looks only at
  assignments at nodes the caller may name, the rule of `GET /users/{user_id}/assignments` (a post where `post.view`
  is in effect, a group inside a subtree where `scope_group.view` is held or on one path with a node where
  `user.view` is held): a filter by a unit above a hidden assignment no longer lists the user through it, so
  successive ancestors cannot locate it; an administrator at the root sees every assignment as before.
- `GET /audit-logs/`: an id below 1 in a scope field is no longer a 422: it counts as outside (the filter scope
  rule).

### Removed

- Observation lists: `user_id`, `post_id`, `signal_type_id`, `corps_id`, `brigade_id`, `status`, `status_in`,
  `disappeared_by` (send `?statuses=active&statuses=confirmed` for `status_in`; the rule that `status` with
  `status_in` meant their intersection is gone with them).
- Media lists: `observation_id`, `corps_id`, `brigade_id`.
- Post lists: `corps_id`, `brigade_id`; `GET /scope-groups/`: `parent_id`.
- User lists: `post_id`, `corps_id`, `brigade_id`.
- Signal type lists: `category_id`.
- `GET /certificates/`: `user_id`, `post_id`.
- `GET /brigades/`: `corps_id`.
- `GET /audit-logs/`: `event`, `category` (lists already: renamed to the plurals `events`, `categories`), `user_id`,
  `resource_type`, `resource_id`, `post_id`, `group_id`, `corps_id`, `brigade_id`.

### Fixed

- Media lists: `has_thumbnail` is exactly `thumbnail_status` = `ready` (images within imgproxy's render limit,
  videos once the poster is ready); `has_thumbnail=false` now lists videos whose `poster_status` is NULL (pending),
  which it silently left out before.

## The filter scope rule

### Added

- 403 `filter_outside_scope` (`filter_name`, `required`, `missing`): a list filter naming scope entities
  (`post_ids`, `group_ids`, `corps_ids`, `brigade_ids`, `parent_ids` of the scope group list) has no id within the
  caller's rights. The same body whatever the ids (foreign, unknown, 0 or negative alike); it never names them.
  `missing` lists the permissions that decide: fixed per list (on the audit log per reader class: `audit.view` for
  the system view, `audit.view_scope` for a scoped reader), the same whatever the ids; a client does not present it
  as "you lack X" for this code.

### Changed

- `GET /observations/list-all`, `GET /search/observations`, `POST /observations/report`, `GET /media/`,
  `GET /search/media`, `GET /posts/`, `GET /search/posts`, `GET /corps/{corps_id}/posts`,
  `GET /brigades/{brigade_id}/posts`, `GET /users/`, `GET /search/users`, `GET /certificates/`, `GET /brigades/`,
  `GET /scope-groups/` (`parent_ids`), `GET /audit-logs/`: the scope fields keep the ids within the caller's rights
  and drop the others silently; the answer equals the request with only the allowed ids. A field with no id inside
  answers 403 `filter_outside_scope`; each field stands alone. An unknown id alone answers 403 for every caller, an
  administrator at the root and an `audit.view` reader too (it gave an empty list). Within the rights: a post where
  the list's permissions are in effect, a known group the caller may be told of (inside a subtree where it holds
  `scope_group.view`, or on one path with a node where the list's permissions are held); the permissions are
  `observation.view` (observation lists), `observation.view` and `export.create` (the report), `media.view` (media
  lists), `post.view` (post lists, groups only), `user.view` (user lists), `certificate.view` and `user.view` (the
  certificate list, the rights it reads its rows by), `scope_group.view` (the brigade list, the scope group list),
  `audit.view` (in effect everywhere: every known post and group) or else `audit.view_scope` (the audit log). API.md
  "Filters outside your rights". `include_deleted` without its permission answers first (403
  `permission_required_for_action`), before the scope fields, on every list.
- What the routes answered before for an id outside: observation lists 403 `post_access_denied` / `no_post_assigned`
  for a post, observation and media lists an empty list for a unit; the report `post_access_denied` /
  `post_write_denied` / `no_post_assigned`; the post lists no check (the singles) or 403
  `permission_required_for_action`; the scope group list an empty list for `parent_ids` outside; the user lists
  `post_access_denied` / `no_post_assigned`, a unit 403 `permission_required_for_action` (action `list_users` /
  `search_users`); the certificate list `post_access_denied` / `no_post_assigned`; the audit log, for a scoped reader,
  `post_access_denied`, `no_post_assigned` or `permission_required_for_action` (a corps above the reader's brigade now
  narrows to the rows of that brigade), for `audit.view` an empty list. Every route above declares
  `filter_outside_scope` and no longer declares the codes it stopped answering (`permission_required_for_action` stays
  where `include_deleted` needs it).
- With `placement` `recorded` (observation lists, the report, media lists) a unit of `corps_ids` / `brigade_ids` the
  current tree keeps from the caller is still within when it is recorded on an observation the list could show (a
  post where the list's permissions are in effect, for the report both at the same post; archived observations only
  where the list shows archived rows, never for media; on the media lists only an observation with a media row the
  list shows): a post that left a brigade keeps its old observations findable by it. `current` reads the current
  tree only.
- The report's filter block and audit row name only the kept ids (`dropped_count` counts the others); search audit
  rows keep the parameters as asked, dropped ids included (system-wide rows, `audit.view` only).
- The `Permissions` schema description is written for clients (texts only).

## Release images and schema compatibility

### Added

- `/health`: `revision` (the commit the image was built from, null outside an image) next to `version`, which is
  now the release tag of the image (`YYYY.MM.DD-sha7`, `dev` outside an image) instead of the fixed `1.0.0`. The
  image carries the same values as OCI labels and in `app/build_info.json`; the media worker heartbeat details
  end with ` version=<tag>` (`/media/posters/status`). RELEASE.md.

### Changed

- `info.version` of the OpenAPI document stays `1.0.0`: it is the contract version (`API_DOCUMENT_VERSION` in
  `app/main.py`), changed only with a new API version. The setting `app.version` is removed
  (`MYSETTINGS_APP__VERSION` is reported as an unknown setting and ignored).
- Schema compatibility (RELEASE.md): every migration after `037_outbox_events` declares `CONTRACT = True | False`
  (`tests/migrations/test_migration_policy.py`); a contract migration stores the oldest code head that still runs in
  `schema_compat.min_code_head` (a one-row table without a model, created by the first contract migration). The api,
  `migrations_manager migrate`, the media worker and `python -m app.backend.cli.schema_check` decide at start
  (`bootstrap/schema_range.py`): on a schema newer than the code the previous release runs without migrating or
  seeding; on a schema that admits only newer code, or (worker) a schema behind the code, the process logs one
  `SCHEMA CHECK FAILED (<role>): ... Fix: ...` line and exits 3. The api image runs the check before uvicorn.
- `GET /health/ready` (unversioned, like `/health`; in the v1 document): 200 `{ready, version, revision,
  schema_revision}` when the database answers and its schema admits this release, else 503 problem
  `service_not_ready` with `reason_code` `database_unreachable` or `schema_out_of_range` (`Retry-After: 10`).
  Cached 10 s; the event hub, PKI and backups do not count. Same host check as `/health`, its own rate limit
  (`health.ready_rate_limit_requests` 60 per `ready_rate_limit_window_seconds` 60). nginx proxies it
  (`location = /health/ready`). `/health` gains a `schema` part (`revision`, `code_head`, `min_code_head`,
  `compatible`) and turns `degraded` when the schema does not admit the release. The web translates the new code.
- Compose healthchecks: the api on `/health/ready` (an older image's 404 falls back to `/health`), the media worker
  on an alive file it touches after every heartbeat (`app/backend/workers/alive.py`), the signer on `GET /health`
  over its socket (`app/backend/signer/health.py`); both run only where the image has the module, so a rollback to
  an older image is not reported unhealthy.
- Signer protocol: every request of the api to pki-signer sends `X-Signer-Protocol: 1`; the signer refuses a
  missing or other version with 409 `{"reason": "protocol_unsupported", "supported": [1]}` and lists `protocols`
  in its `/health`; its request bodies refuse unknown fields (422). The api maps the refusal to 503
  `certificate_authority_unavailable` with one log line naming both versions. `python -m app.backend.signer check`
  (and the container's health check) asks the signer's `/health` over its socket. A deployment always runs one
  release for both (RELEASE.md); a mismatch means a container was started by hand.
- `migrations_manager migrate` now takes the api's path: schema check, the schema lock, upgrade, seeding, the start
  checks (exit 3 on a refused schema). With `WATCH_WEB_ALEMBIC_URL` set it stays a plain alembic upgrade.

## media.changed always names its observation

### Changed

- `media.changed`: `observation_id` is required in `MediaChangedData` (it was optional). Media of old data
  without an observation (listed nowhere, `GET /media/{id}/info` 404) publishes no event any more instead of one
  at the root with `observation_id` absent: work media always has an observation, and nothing on screen follows
  the others (owner, 2026-11-26). The web drops the branch for an absent `observation_id`.

## Overload: 503 database_busy

### Added

- Problem type `database_busy` (503, `Retry-After: 5`), declared on every operation (next to a route's own 503
  too): the request found no free connection of the database pool within `database.pool_timeout_seconds`
  (`MYSETTINGS_DATABASE__POOL_TIMEOUT_SECONDS`, default 10, was a fixed 30). Nothing was done; the client backs off
  and repeats (API.md "Overload"). Before, such a request waited 30 s and answered 500 `internal_error` with a
  traceback in the log; now one warning line. Measured on the test server (plan Task 14 test 5: one event, 2,000
  refetches at once): 430 answers 500 after 30 s. The web translates the new code.

## Part 2 follow-ups

### Changed

- OpenAPI descriptions only (`api-contract/v1/openapi.json` rewritten, no schema changed): the `mime_type` filter of
  the media lists (matches the canonical name and the value itself), the `content_type` filter of
  `GET /media-formats/list-all` (any case), and `POST /media/nginx-upload` (`X-Original-Filename` as UTF-8 bytes).

### Fixed

- `POST /guides/{guide_id}/files` after a restore that restarted the guide ids: a folder left at the new file's
  place that holds anything (a NAS index folder such as `@eaDir`, which `restore_reconcile` leaves in place, or a
  stray file) answered 500 `media_store_failed` until removed by hand. The store moves it to
  `MEDIA_ROOT/_orphaned/<time>/_guides/<same path>` (logged, never deleted) and the upload lands; so is a file or a
  symlink where the guide's folder belongs. `restore_reconcile` also leaves `Thumbs.db` and `desktop.ini` (any case)
  alone, as it does hidden and NAS names. BACKUPS.md, "What a rollback does not bring back".
- `POST /guides/{guide_id}/files`: a 413 the store answers (its own size check, against the registry it reads
  again) names the limit the file was held to in `max_file_size_bytes`, not the one the route saw before the body
  arrived. The file is checked and hashed before the guide row is locked, so the lock is held only for the insert,
  the folder and the commit. Tests of the store-side 413 for guide files and for media (`POST /media/nginx-upload`).
- `GET /media/formats` and every `Accept-Post` no longer list a format that accepts nothing (a legacy
  `image/svg+xml` row: its content type and aliases all forbidden or opaque, so the registry already refused every
  file of it). Its extension is now answered 415 `media_extension_not_accepted` instead of
  `media_content_type_not_accepted`. `GET /media-formats/list-all` (administration) shows the row as it is; edit or
  archive it there.
- `POST /media/nginx-upload`: `X-Original-Filename` is read as UTF-8 (the server hands header bytes over as
  Latin-1), so a name lands as it does through `POST /media/upload`: a bidi override or a joiner in the name no longer
  leaves letters of its UTF-8 bytes in the stored name. Bytes that are no UTF-8 are read as Latin-1, as before. Tests
  pin that no file name answers 500 on any upload path: invalid UTF-8 and the encoding of a lone surrogate in a
  multipart or header name, names outside the BMP, format characters, 5000 characters; a lone surrogate in the JSON
  of `POST /media/uploads` is 422 `string_unicode`.
- `Content-Disposition` of a name longer than the budget whose extension changes length in lower case (`.İ`,
  capital I with dot): the cut kept one character of the stem with the extension; it keeps the extension as written.

## Real-time events: observations and media

### Added

- Two new event types for the work screens (union members and data in parentheses; ids and enum values only, never
  data; one event per operation, in the transaction of the change after its audit row, so a refused or failed write
  sends nothing). Both are delivered at the post (`scope` `{kind: "post", id}`) and conflated per observation / per
  media. API.md, "Observations and media".
  - `observation.changed` (`ObservationChanged`, `ObservationChangedData`: `observation_id`, `observation_change`, new
    enum schema `ObservationChange`: `created`, `updated`, `archived`, `restored`): `POST /observations/create`,
    `PUT /observations/{id}` (tags included), `POST /observations/{id}/disappeared` (updated), archive, restore, and
    every band change under `/observations/{id}/frequencies...` (updated). To the holders of `observation.view` in
    effect at the post.
  - `media.changed` (`MediaChanged`, `MediaChangedData`: `media_id`, `observation_id`, `media_change`, new enum schema
    `MediaChange`: `created`, `archived`, `restored`, `processed`): a file stored by any upload (multipart, nginx,
    resumable complete: once, never upload progress), archive, restore, and `processed` from the media worker when a
    poster or storyboard ends ready, failed or unsupported (`thumbnail_status` / `storyboard_status` changed). To the
    holders of `media.view` in effect at the post of the observation. Media of old data without an observation
    (listed nowhere, `GET /media/{id}/info` 404) sends it at the root with `observation_id` absent, never null.
- Not on events: share links (`POST /media/{id}/share`), upload sessions (create, chunks, abort), a poster that goes
  back to pending for a retry, `POST /media/{id}/thumbnail/regenerate` (the page that asked refetches; the worker's
  outcome comes as `processed`), and the observations of an archived post or unit (its `scope.changed`).
- The event catalog takes an optional id param (`Optional[int]`): `None` leaves it out of `data`, never `null`
  (`observation_id` of `media.changed`).

### Changed

- The media worker fails expired last-attempt claims (posters and storyboards) by locking those rows first and then
  updating them by id, so its event names exactly the rows it failed. Same outcome as before.
- No database change.

## Web types: response fields with a default are required

### Changed

- OpenAPI document: every response field with a default is listed in `required` (145 fields, among them
  `PostResponse.is_deleted`, `MediaFileInfo.thumbnail_urls`, `UserResponse.is_online`, the lists of
  `RequiredPermissions`); nothing else changed and the bodies are the same. Request fields with a default stay
  optional. The web generates its types with `openapi-typescript --default-non-nullable false` now (WEB_TOOLING.md,
  API.md "Typed client"): without the flag every request field with a default (`force` of `PUT /posts/{id}`) had to be
  sent and `tsc` failed on the web kit's own example. Only members that a body leaves out (`scope` of an event, audit
  `params`) stay optional in a response. Model bases set `json_schema_serialization_defaults_required`
  (`utils/validators.SERIALIZED_DEFAULTS_REQUIRED`: `ResponseModel`, `PlainTextModel`, `SecureBaseModel`);
  `tests/api/test_openapi.py` keeps it so.

## Real-time events: rights_changed

### Added

- Stream message `rights_changed` (`StreamRightsChanged`: `type`, `refetch_within_ms`; a new member of
  `StreamMessage`, no `id`, like `reload`): the rights in effect for the user changed, also when no event names them (a
  permission added to or removed from a role they hold without `role.view`, a role they hold archived or restored, a
  node where they hold a role archived or restored, a post or group moved into or out of a group where they hold a
  role, their own assignments or type). The tab rereads `GET /auth/me` after a random wait below `refetch_within_ms`.
  Sent to every stream of that user by each hub holding one (nothing is published to the outbox: the hub compares a
  fingerprint of what is in effect after every load of the tree or of grants); never at a first connect, but a stream
  that reconnects with its position is told of a change it missed meanwhile; conflated, one waits per stream; a change in effect only (a permission still held through another role, or outside the user type, sends
  nothing). Within about a second through events, within 30 s otherwise (the rights refresh). The web translates
  nothing (no code); its exhaustive `switch` handles the new type: the web kit's `startEvents` takes the required
  option `onRightsChanged`. API.md, "Your own rights: `rights_changed`".
- `reload` (API.md, Messages): what is on screen includes the user's own rights (`GET /auth/me`); the description of
  `StreamReload` only.

## Real-time events: fixes

### Fixed

- A tab that reconnected after a late commit never got that event: the position in `id:` passes an uncommitted id
  after `events.position_hold_seconds` (8 s), and a replay gave only rows after the position. Measured on the test
  server (plan test 6: an event committed 20 s after its insert, every connection dropped meanwhile): 49 of 60
  reconnected streams missed it. The `id:` now also names such late ids (`<position>.<d1>.<d2>`, each a distance below
  the position, at most 16; with more the position stays below the lowest), and a replay sends every late id that
  arrived since. Still opaque to the client (API.md "Two ids, both opaque"): the web kit and any client that stores and
  sends back the string need no change; an old plain position is still accepted.

- A stream opened while its worker's session check was waiting for the database was closed with `session_ended`
  although its session was live (the check judged every stream, also those it had not asked about). Seen on the test
  server: 2 of 200 browsers right after their login.
- `/health` with events on, on MariaDB: `events.oldest_row_age_seconds` read a statement without FROM (1054), so the
  whole report answered `unhealthy` and logged a traceback on every call. The query names `outbox_events` now.
- nginx closes idle upstream connections before uvicorn (4 s, uvicorn 5 s) and imgproxy (8 s, imgproxy 10 s) do: a
  request sent on a connection the server was closing failed with a reset, a 502 on a POST (seen once under load on
  the test server). Hosts: copy `nginx-http.conf` again and reload.
- `POST /media/nginx-upload`: a body refused before the handler ran (no or expired token, 422, API down) stayed in
  `NGINX_UPLOAD_TEMP` until the hourly sweep removed it a day later, so anyone with a valid client certificate could
  fill the disk without logging in. nginx deletes every body when its request ends now (`client_body_in_file_only
  clean`) and waits for the API's answer even when the client leaves (`proxy_ignore_client_abort on`), so a running
  store keeps its file. The `sweep-nginx-temp` cron job stays as a backstop for a worker stopped mid-request.
  Hosts: copy `nginx-app.conf` again and reload.

## Real-time events: the administration

### Added

- Five new event types for the administration pages (union members and data in parentheses; ids and enum values
  only, never data; one event per operation, in the transaction of the change after its audit row, so a refused or
  failed write sends nothing). The web translates the new types. API.md, "The administration".
  - `user.changed` (`UserChanged`, `UserChangedData`: `subject_user_id`): a user created, updated (name, alias, home
    post, activation, type), archived or restored, a tree or system role assignment added or removed. To the
    holders of `user.view` in effect at the user's home node (scope: the home post or the root) and to the user; a
    move of the home also at the old home.
  - `certificate.changed` (`CertificateChanged`, `CertificateChangedData`: `subject_user_id`, `certificate_id`):
    issue, upload, revoke (API and CLI); not export. To `certificate.view` over the user and the user.
  - `session.changed` (`SessionChanged`, `SessionChangedData`: `subject_user_id`): login, logout, a session ended by
    an administrator, a certificate revocation, a deactivation, archive or type change, a refresh token used again.
    Not idle or expired ends (computed when read). To `user.view` over the user and the user.
  - `role.changed` (`RoleChanged`, `RoleChangedData`: `role_id`): create, clone, update, permission added or removed,
    archive, restore, permanent delete. To the holders of `role.view` at any node in effect; no `scope`.
  - `dictionary.changed` (`DictionaryChanged`, `DictionaryChangedData`: `dictionary`, new enum schema `Dictionary`:
    `categories`, `signal_types`, `tags`, `media_formats`, `guides`): any create, update, archive or restore (guide
    files too). To the holders of the dictionary's view permission at any node in effect; `guides` to every stream.
- Every new type is conflated by what it names (per user, certificate, role, dictionary): a stream that is behind
  keeps only the latest of each in its queue.

### Changed

- `scope` of a domain event is also absent for an event about a global object (a role, a dictionary): the
  description of `EventEnvelope.scope` says so (schemas `MoveChanged`, `ScopeChanged`,
  `SecurityCertificateMismatch` changed in their description only).
- A stream's rights follow the user's own changes at once: after a `user.changed` (assignments, a type change) or a
  `role.changed` the hub reloads the grants of the users concerned before it delivers the events of that tick,
  instead of at the next 30 s refresh.
- No database change: an event for holders "at any node" or for every stream is stored with `scope_key` `*`, which
  is never a node key.

## Real-time events: follow-ups

### Added

- New event type `security.certificate_mismatch` (union member `SecurityCertificateMismatch`, data
  `CertificateMismatchData`: `audit_log_id`, `session_user_id`): a valid token of a session presented with another
  client certificate. Published with the audit row `session.certificate_mismatch`, in its transaction and exactly as
  often (at most one per session in 5 minutes), to the holders of `audit.view` (scope root); never to the user of the
  session, never a token, fingerprint or certificate value. The web translates the new type. API.md, "Messages".

### Changed

- `POST /posts`, `POST /scope-groups`, `POST /brigades` and `POST /corps` publish `scope.changed` at the new node's
  parent (the group of a new post, the parent of a new group, the corps of a new brigade, the root for a new corps or
  a node directly under the root), once, in the transaction of the create. Open streams learn of a new node at once
  instead of at the next 30 s rights refresh, and the events of a new post reach the holders above it at once (the
  hubs reload their tree on it).
- A hub that fails to start no longer stops the API. The error is logged with its traceback (a repeat of the same
  kind of failure in one line), the API starts, and the start is retried in the background (5 s, doubling to 5 min)
  until it works; then streams are served and the SIGTERM drain is in place. Meanwhile `GET /events/stream` answers
  503 `event_stream_capacity` with `Retry-After` 30 to 120 s (204 stays only for events off or
  `events.serve_streams` false). `/health` `events` has a new field `workers_down` (worker processes whose hub is
  down, from a row of `worker_heartbeats` the process keeps while it retries): degraded while it is above 0, and
  `workers` counts running hubs only.
- The web kit's `events.ts` waits at least `Retry-After` after an answer that carries one.

## Real-time events

### Added

- `GET /api/v1/events/stream` (tag `EVENTS`, operation `stream_events`): a `text/event-stream` of hints that something
  on screen changed, for any authenticated user, read with `fetch` over HTTP/2. Thin events: no data, the client
  refetches through REST. Messages are the union `StreamMessage` (discriminated by `type`): `ready`, `heartbeat`,
  `reload`, `close` (`data.reason`: `token_expired`, `session_ended`, `restart`), and the domain events
  `move.changed` (`data.move_id`, `data.move_status`) and `scope.changed`. A domain event carries `id`, `v`,
  `occurred_at`, `scope` (absent for an event of one user) and `refetch_within_ms`. The `id:` line of each block is
  a position to send back as `Last-Event-ID`; a position the server cannot answer for gives `reload`. 204 while
  events are off (`MYSETTINGS_EVENTS__ENABLED`, false by default); new problem `event_stream_capacity` (503 with
  `Retry-After`). Opening or holding a stream is not activity. API.md, "Real-time events".
- Table `outbox_events` (migration 037): one row per event in the transaction of the change, deleted after
  `events.retention_seconds` (1 hour). Delivery data, never a record. Published today: `move.changed` at every state
  change of a queued move (to `post.update` holders at the node and to the requester), `scope.changed` when a post,
  group, corps or brigade moves (the node and its old place), is archived or restored (the node, once per
  operation).
- `/health` has an `events` part while events are on (`EventsHealthModel`, counts only): the hubs that reported
  within 60 s (`workers`), open `streams`, `lag_ms`, open `gaps`, `slow_closed`, `reloads`,
  `oldest_row_age_seconds`. Degraded when no hub reported or the lag is above 30 s. Each hub writes its counts to
  `worker_heartbeats` (kind `events`) every 15 s; the media worker removes rows past retention every 60 s.
- A restore deletes the rows of `outbox_events` in the backup (carry-over): they must not replay (BACKUPS.md).
- `X-Activity: background` on any request: authorized as any other, but it does not count as activity, so the session
  is not touched (`last_activity` and the idle end stay). For requests the user did not cause: pollers, refetches an
  event asked for, the refresh of a tab for its stream. `POST /auth/refresh` with the header still rotates its tokens
  and keeps the session's idle end. Any other value, or none, is activity as before. API.md, "Background requests".

## Performance 2026-11-22

### Changed

- Database pool per process lowered from 20 + 40 to 10 + 10 (`database.pool_size`, `database.max_overflow`): four api
  workers could open 240 connections against MariaDB's default `max_connections` of 151. Now 4 x 20 plus the media
  worker's 20 = 100. ENV.md says how to size it.
- The api runs on uvloop on Linux (`requirements.txt`, picked by uvicorn's `--loop auto`). With `--workers` uvicorn
  binds the socket itself, and asyncio then leaves `TCP_NODELAY` off on accepted sockets: every response waited for a
  delayed ACK, about 40 ms (measured in a proof of concept through nginx: p50 46 ms on asyncio, 5 ms on uvloop).
- A stop of the api waits at most 25 s for open requests (`--timeout-graceful-shutdown 25`, `stop_grace_period: 30s`);
  the api container's open-file limit is 65536.

## Owner decisions 2026-10-30

### Added

- Queued moves. `PUT /posts/{id}` with a new `group_id`, `PATCH /scope-groups/{id}` with a new `parent_id` and
  `PATCH /brigades/{id}` with a new `corps_id` no longer run over running uploads: with upload sessions (`open`,
  `completing`) below the node the answer is 202 with a move operation, `Location` and `Retry-After`, and nothing moves
  yet. Without uploads the answer is 200 as before. `force: true` (new body field of the three requests) runs the move
  at once and the uploads continue. While a move waits, new uploads below the node (`POST /media/uploads`,
  `POST /media/upload`, `POST /media/nginx-upload`) answer 409 `move_pending`; chunks, completes and other writes go
  on. An upload with no new bytes for `moves.upload_stale_seconds`, or a `complete` silent for that time, stops holding
  the move and is left alone: it is never cancelled, it goes on at the post's new place, and the session lifetime removes
  an abandoned one. The move runs at the end of the last upload, when a request meets it after nothing holds it (a
  refused upload, a refused move, `GET /moves/{id}`), or at the media worker's next look (every
  `moves.check_interval_seconds`), with the permission checks of that moment: refused, it ends `failed` and nothing
  moves. New routes `GET /moves/{id}`, `POST /moves/{id}/cancel`. An archive of the node cancels its waiting move; a
  restore cancels the waiting moves of the backup. API.md, "A move during work"; UPLOADS.md, "While a move waits".
- A move states where it thinks the node is: new body fields `expected_group_id` (`PUT /posts/{id}`),
  `expected_parent_id` (`PATCH /scope-groups/{id}`), `expected_corps_id` (`PATCH /brigades/{id}`); presence counts, null
  is a value. **Breaking for clients:** a request that changes the parent without the expected value, or with another
  one, now answers 409 `move_conflict` (`current_place` `root`, `group` with `current_group_id`, or `hidden`), `force`
  or not. A client that sends the whole record is refused once the node has moved, instead of moving it back. The node
  already at the target with another expected value answers 200 with the record and `already_there: true`, nothing
  written, no audit row. A target equal to the current value is an ordinary edit, with no expected value or with the
  same one. The three routes now answer `PostUpdateResponse`, `ScopeGroupUpdateResponse`, `BrigadeUpdateResponse`: the
  usual record plus `already_there`.
- A repeat of a waiting move (same node, same target) answers 202 with that same move, from anyone allowed to make it. A
  node on the way is busy: while a move waits, a move of its node, of anything below or above it, of anything into its
  subtree, of its target or of a group holding the target answers 409 `move_pending`, `force` included.
- `GET /moves/{id}`: `target_visible`; a reader who does not see the target group gets `target_group_id` null and
  `target_visible` false. The user who asked always sees it.
- `/health`: new part `moves` (`waiting`, `oldest_waiting_seconds`), counts only.
- New settings `moves.upload_stale_seconds` (300) and `moves.check_interval_seconds` (15):
  `MYSETTINGS_MOVES__UPLOAD_STALE_SECONDS`, `MYSETTINGS_MOVES__CHECK_INTERVAL_SECONDS`.
- Database: migration `035_queued_moves` creates `pending_moves` (the operations; index `ix_pending_moves_waiting` for
  the reads, `ix_pending_moves_node` for the locking read of an archive) and `move_locks` (one row, locked first by every
  write that moves a node) and adds `upload_sessions.last_chunk_at` (DATETIME NULL, the last time bytes arrived; sessions
  that have received bytes start from `last_activity_at`). The tables are in `TABLES_OWNED_BY_LATER_REVISIONS`, every
  create is guarded, the downgrade drops all three.
- Database: migration `036_webm_media_types`: `media_files` rows of `.webm` files holding `video/x-matroska` become
  `video/webm`, with the base of `playback_type` (frozen map `migrations/support/media_types_v2.py`, batches of 10,000
  ids; every other row keeps its data; downgrade is a no-op: `video/webm` stays valid and a row no longer tells what it
  held).
- Contract: new schemas `MoveResponse`, `MoveUploadResponse`, `PostUpdateResponse`, `ScopeGroupUpdateResponse`,
  `BrigadeUpdateResponse`; `force` and `expected_*` in `PostUpdate`, `ScopeGroupUpdate`, `BrigadeUpdate`; the three move
  operations declare the 202, `move_pending`, `move_conflict` and `move_not_alone`; the three upload routes declare
  `move_pending`. Web translations: new error codes `move_not_found`, `move_not_waiting`, `move_pending`, `move_conflict`
  (values of `current_place`: `root`, `group`, `hidden`), `move_not_alone`; new audit events `move.requested`,
  `move.completed`, `move.cancelled`, `move.failed` (params `node_kind`, `cause`, `failure_code`, API.md "Audit log");
  `database.restore` and `database.undo_restore` have the optional param `cancelled_move_count`.

### Changed

- A move of a group or brigade now locks every post below it and the moves lock (`services/moves.py`): a new upload and a
  move at the same moment always end in a defined state. Only a value that differs from the current one takes the moves
  lock: a request that sends the current `group_id`, `parent_id` or `corps_id` is an edit like any other.
- `POST /scope-groups` locks the parent first, as `POST /posts` and `POST /brigades` do: a create under a parent being
  renamed or moved used to answer 500 (error 1020, on main too; error 1213 with a move). A move and a unit archive lock
  groups and posts by primary key in short statements, then one statement per parent through its index: over a list of
  parents MariaDB scanned every row.
- `POST /posts/{id}/archive`, `/scope-groups/{id}/archive`, `/brigades/{id}/archive`, `/corps/{id}/archive`: the pending
  upload sessions are locked through the parent's index, never the status index (a locking read there deadlocked with
  an abort, error 1213).
- `GET /audit-logs`: `post_id`, `group_id`, `corps_id` and `brigade_id` below 1 answer 422 `validation_error` (a scoped
  reader used to get 500 on `group_id=0`, `corps_id=0`, `brigade_id=0`; the system view an empty list).
- A valid token presented with another client certificate than the session's, an access token on any request or the
  current refresh token, now writes an audit row, the new event `session.certificate_mismatch` (params `username`,
  `token_kind`; the presenter's address and user agent, as on every audit row), at most one row per session in 5
  minutes. The answer stays `token_certificate_mismatch`, the session and the token stay as they were. The web needs a
  translation of the new event code.
- `POST /auth/refresh`: a used refresh token presented again ends its session (RFC 9700 section 4.14). The token
  the last refresh of the session replaced, presented within `security.refresh_reuse_grace_seconds` (new setting,
  default 30, `MYSETTINGS_SECURITY__REFRESH_REUSE_GRACE_SECONDS`) of that refresh, still answers 401
  `invalid_refresh_token` and the session stays (two tabs refreshing at once: one 200, one 401, the winner's tokens
  work). Any other reuse (that token later, or an older token of the session) answers 401 with the new code
  `refresh_token_reused` and ends the session in the same transaction: `end_reason` `revoked`, new `revoke_cause`
  `refresh_token_reused` (`SessionRevokeCause`), an audit row `session.end` with that `cause`, `ended_session_id`
  and the client's address. Every token of the session answers `session_expired` from then on. A used token
  presented with another client certificate than the session's still answers `token_certificate_mismatch` and now
  ends the session as well (`refresh_token_reused`), whatever the window; the current token with another
  certificate changes nothing, as before. A session from before this change that has not refreshed since records
  no previous token: a used token answers `invalid_refresh_token` and the session stays, as before.
- Database: migration `034_session_refresh_reuse` adds `user_sessions.previous_refresh_jti` (VARCHAR(64) NULL) and
  `user_sessions.refresh_rotated_at` (DATETIME NULL), written by every refresh in the claim's UPDATE
  (`auth/sessions.py` `claim_refresh`); each is added only where it is missing, the downgrade drops both.
- Contract: `refresh_token` declares `refresh_token_reused` (new schema `RefreshTokenReusedProblem`) and describes
  the rule; `SessionRevokeCause` has the value `refresh_token_reused` (web translations: one new error code, one new
  revoke cause).
- `GET /media/{id}/download`, `GET /media/{id}/stream` and `GET /guides/{id}/files/{id}/download` carry the file's own
  `ETag` (`"<sha256 hex>"`), `X-File-Hash` and the new `Repr-Digest: sha-256=:<base64>:` (RFC 9530) on every 200 and
  206, behind nginx as well: nginx's own ETag (mtime-size) is off in `/protected_uploads/` and the stream location,
  which copy the API's (`nginx-app.conf`, reload nginx). `If-Range` with that ETag works: same file 206, another 200.
- `If-None-Match` with the ETag (weak comparison, a list, or `*`) answers 304 with `ETag` and `Cache-Control`, no
  body, on those three routes: the API answers it after every access check and before the file is handed to nginx
  (nginx cannot, its not_modified filter runs before add_header). `/stream` used to answer 200 here: nginx now sends
  a request with `If-None-Match` to the API directly, past the 30 second cache of the access answer. A `HEAD` with
  `If-None-Match` on `/stream` goes the same way and answers 405, as `HEAD` does on `/download`.
- Contract: the three routes declare 304, `Repr-Digest` and, on the 206, `ETag` and `Repr-Digest`; the descriptions
  no longer say the ETag behind nginx is nginx's own.
- Free text has one rule, natural plain text (`SecurityValidators.plain_text`, the rule guide titles already had):
  trimmed, entities decoded, length limits as before, control characters and lone surrogates refused
  (`text_control_character`; descriptions and the observation comment keep line breaks and tabs, every other field
  is single-line and also refuses U+2028 / U+2029 and the bidi controls), script patterns refused
  (`text_script_pattern`), and no keyword list: SQL words ("select", "create", "update", "drop", "script", ...) are
  ordinary text, every value is a bound parameter. It applies to the names, aliases, codes, labels and descriptions
  of posts, scope groups, corps, brigades, tags, categories, signal types, roles and media formats, to
  `username_alias`, and, new, to the observation `comment` (`POST /observations/`, `PATCH /observations/{id}`), which
  had only its length limit. Newly refused there: control characters other than line breaks and tabs, and script
  patterns; newly refused in single-line fields that went through the old rule: line breaks, other control
  characters, U+2028 / U+2029 and the bidi controls. `username`, certificate labels, Content-Types, extensions and
  the login certificate values keep their own rules. API.md "Free text".
- The last-administrator guard (409 `last_admin_required`, `cannot_remove_own_admin`) counts effective administrators
  (`auth/integrity.administrators_query`): active, not archived users holding the built-in `system_administrator`
  system role and `administrator` at the root, whose user type puts every permission of both in effect (only the
  type `system_administrator`), and, where login requires a client certificate (every environment but development,
  `settings.app.environment`, the rule of `POST /auth/login`), holding an active certificate. Before, it counted the
  rows, whatever the type and the certificates. The same count is `/health` `authorization.system_administrators`
  and its `degraded` state, and the ERROR line at start. API.md "The last administrator".
- The guard runs for a change that takes an effective administrator away (the changed user was one before the change):
  it no longer refuses a deactivation, an archive or a type change of another user while no effective administrator
  exists (the certificate of the last one expired).
- `POST /users/{user_id}/certificates/{certificate_id}/revoke` answers 409 `last_admin_required` for the last active
  certificate of the last effective administrator, where login requires a client certificate; nothing changes. It
  takes `lock_administrators` first, then the user lock (`lock_certificate_owner(administrators=True)`), as every
  write that may take an administrator away. Deactivating, archiving and a type change were guarded already.
- Contract: `last_admin_required` is declared on `revoke_user_certificate`, its title reads "This change would leave
  no effective administrator"; the descriptions of `update_user`, `archive_user`, `delete_user_assignment`,
  `delete_user_system_assignment` and `revoke_user_certificate` and of `AuthorizationHealthModel` state the rule.
- Three route declarations match their handlers (finding L8). `GET /posts/{id}/observation-stats` checks `post.view`
  as well as `observation.view` at the post (403 `post_access_denied`; it was declared but checked only somewhere).
  `POST /media/posters/reconcile` requires `media.view`, `media.update` and `media.monitor` in effect at the root:
  it acts on every post, a holder of `media.view` and `media.update` at a post or group used to reach it. The writes
  of `/users/{user_id}/system-assignments` require `user.view`, and `user.update` in effect at the root: a brigade
  administrator always got a 403 from the handler, now the 403 `permission_denied` of the route, and
  `GET /auth/route-access` no longer lists them for such a caller. `GET /users/{user_id}/system-assignments` stays
  (`user.view` covering the user: no grant at the root is involved).
- New `at_root` in a requirement (`require(at_root=[...])`, `auth/require.py`): the permissions a route needs in effect
  at the root. It is on every `required` object, of `GET /auth/route-access` and of the 403 bodies (empty on every
  other route); `missing` of `permission_denied` lists what the caller lacks of it. Contract: the new field of
  `RequiredPermissions` and the descriptions of `get_post_observation_stats`, `reconcile_posters`,
  `create_user_system_assignment` and `delete_user_system_assignment`.
- Node names of other units no longer show in assignment answers (finding L10). `GET /users/{user_id}/assignments`:
  an assignment at a node the caller cannot see stays in the list with the node hidden, `scope` null and the new
  required boolean `node_visible` false; `id`, `role` and `created_at` stay. A group is visible inside a subtree where
  the caller holds `scope_group.view` or on one path with a node where it holds `user.view` (the user records name those
  units anyway), a post where `post.view` is in effect, the root always (`AccessControlService.node_named`; reading a
  group itself stays `node_visible`, `scope_group.view`). The caller's own assignments are in full,
  there and in the login, refresh and `/auth/me` answers. `POST /users/{user_id}/assignments` answers by the same rule
  (a caller may assign at a node it cannot see), and so do the items of 409 `user_type_ceiling_exceeded`. The web
  handles `scope: null` and needs a text for a hidden entry.
- `GET /users/` and `/search/users`: `brigade_id` and `corps_id` name a group the caller can see, with every
  `membership`, else 403 `permission_required_for_action` (`permission` `scope_group.view`, `action` `list_users` /
  `search_users`), the same for an unknown id. Before, any id was accepted and told which visible users are attached
  to that node. A caller with `user.view` at a post keeps the filter on the brigade and corps above that post; a
  brigade beside it answers this 403. With `scope_group.view` at the root an unknown id, 0 or a
  negative id still gives an empty list. `post_id` keeps its 403 `post_access_denied`.
- Contract: `AssignmentResponse` has `node_visible`, its `scope` is nullable; the same in `ExcessAssignment`; the
  descriptions of `list_users`, `search_users`, `list_user_assignments`, `create_user_assignment`, `update_user` and of
  the `corps_id` and `brigade_id` query parameters of both lists state the rule. No code is new: the 403 was declared
  on both lists already.

### Removed

- The field error code `text_sql_pattern` (the SQL-keyword rule of `sanitize_string`, now removed): no request
  answers it any more, the web drops its translation. Contract: the value `text_sql_pattern` is gone from the
  `FieldErrorCode` enum; the `comment` descriptions of `ObservationCreate` and `ObservationUpdate` name the rule.

## Owner decisions 2026-10-29

### Fixed

- Certificate writes (`POST /users/{user_id}/certificates`, `.../certificates/upload`,
  `.../certificates/{certificate_id}/export`, `.../certificates/{certificate_id}/revoke`) lock the target user row
  as the first statement of the write and check the target (`target_user_more_privileged`) after the lock; the check
  used to read the user's assignments before the lock, so an assignment added meanwhile could pass a stale check.
  Answers and codes are unchanged. `pki issue` takes the same lock (`lock_certificate_owner` in
  `services/certificates.py`).
- `POST /users/` with a `certificate` file needs `certificate.view` and `certificate.create` in effect at the new
  user's home node (the home post, the root without one), as `POST /users/{user_id}/certificates/upload` does; else
  403 `permission_required_for_action` (`permission` and `missing` name the first one lacking, `action`
  `register_certificate`) and nothing is written. It used to register the login certificate with `user.create`
  alone. Without a certificate nothing changes. Contract: the description of `create_user` (the code was declared
  already).

### Changed

- Session details are the user's own: `GET /users/{user_id}/sessions` and the answer of
  `POST /users/{user_id}/sessions/{session_id}/end` mask the device for any caller other than the user:
  `ip_address` is the network in CIDR form (IPv4 `/16`, IPv6 `/48`, an IPv4-mapped address as IPv4; null when the
  stored value is no address) and `user_agent` is null. New required field `device_masked` on `UserSessionResponse`
  (true when masked). Session `id`, `status` and times are unchanged, so the session can still be ended.
  `GET /auth/sessions` (the caller's own) stays in clear. The audit log is unchanged.
- An archive cancels every pending upload of what it archives: `POST /observations/{id}/archive`,
  `POST /posts/{id}/archive` and `POST /corps/{id}/archive` / `POST /brigades/{id}/archive` with `cascade=true` end
  every `open` resumable upload session of the affected observations as `aborted` in the archive's transaction
  (`error` `observation_not_found` for an observation, `post_archived` for a post or unit; one
  `upload_session.abort` audit row each, by the archiving user) and delete the part files after the commit. A
  restore does not reopen them. A completion that is storing its file is not cancelled: its insert refuses the
  archived observation or post and the session ends aborted. No schema change (status `aborted` and `error` exist).
- `PATCH /media/uploads/{id}` and `POST /media/uploads/{id}/complete` answer 404 `observation_not_found` for an
  archived observation (both now declare it); create answered it already. A completed session still answers its
  file again.
- Every media insert (`POST /media/upload`, `POST /media/nginx-upload`, resumable complete) begins its write with the
  post and observation rows locked shared (`MediaManager._lock_parents`): an observation or post archived while the
  file was being checked is refused (404 `observation_not_found`, 409 `post_archived`, both declared already).
  `POST /media/uploads` locks the post and the observation first, complete the observation before the session row.
  This ends the MariaDB 1020 answers (500) on the `upload_sessions` insert of create and the `media_files` insert of
  complete seen live on 2026-10-29: reproduced against MariaDB 11.8.9 (snapshot isolation on) with concurrent
  archives and observation edits, none after the change.

## Media vocabulary without literals

### Changed

- The names of the media vocabulary used alone have one enum each and are no longer written as literals in
  `app/backend`: `TopLevelType` (MIME family), `StreamType` (ffprobe stream type, new), `Disposition`
  (`attachment` / `inline`, RFC 6266, new; `services/files/serve.py` takes a member), `MediaType` (row media type)
  and `UploadTransport` (`multipart`, `nginx_offload`, `resumable`: the audit param `via` of `media.create`, new).
  `tests/media/test_media_type_literals.py` now checks every module of `app/backend` (it checked three) against the values
  of these enums.
- The `message` of an upload answer behind nginx reads `File uploaded successfully (nginx_offload)` (was
  `nginx offload`); `message` is prose, no client reads it.

## User guides and file formats

### Changed

- One registry of file formats for media and documents: `services/files/formats.py` (moved from
  `services/media/formats.py`; no other module keeps a copy), `services/files/names.py` (`extension_of`,
  `sanitize_filename`). The `media_formats` table and `/media-formats` keep their names.
- `media_type` of a format may be `document` (content type `application/*` or `text/*`); ten document formats are
  seeded (pdf, docx, xlsx, pptx, odt, doc, md, txt, csv, rtf; 100 MB each). Observation uploads are unchanged: they
  use only image, video and audio (`UploadPurpose.OBSERVATION_MEDIA`), so a `.pdf` answers 415
  `media_extension_not_accepted` and `GET /media/formats` lists the three media types.
- A format's content type and aliases `text/html`, `application/xhtml+xml`, `image/svg+xml`,
  `application/javascript`, `text/javascript`, `application/x-msdownload`, `application/x-sh`,
  `application/java-archive` are refused with 422 `validation_error` item `content_type_forbidden` (create and update).
- The rule "content type belongs to the media type" is one function, `content_type_allowed`.
- Format conflicts (create, update, restore): only the `content_type` and each extension are unique across formats.
  Aliases may be shared (several document rows list `application/zip` or `text/plain`) and may equal another
  format's `content_type`; `media_format_content_type_clash` now means the same `content_type` only (code and params
  unchanged).
- The details of `content_type_outside_media_type` and `media_format_content_type_mismatch` say the content type must
  belong to the families of the media type (no longer "must start with '{media_type}/'"); params unchanged.
- One content sniffer for every upload, `services/files/sniff.py`: libmagic on the first 8 KB, compared with the
  format's content type and aliases. The extension and the declared Content-Type never name the bytes any more: a
  file libmagic cannot name is `application/octet-stream`, which no format accepts, so a `.jpg` that is not a JPEG
  answers 415 `media_content_type_not_accepted` (was 400 `media_content_invalid` after an extension guess). Removed:
  `utils/mime_detector.py` (its own extension table, the `mimetypes` fallback, a signature table), the magic-byte
  checks of `MediaManager` and its unused helpers (`check_file_integrity`, `repair_file`, `cleanup_orphaned_files`,
  `validate_full_path_length`, `FileValidationResult`, `FileIntegrityCheck`, the 500 MB default size).
- Removed problem code `media_content_invalid` (400): nothing raises it since the sniffer decides; gone from
  `POST /media/upload`, `POST /media/nginx-upload`, `POST /media/uploads/{id}/complete` and the contract (schema
  `MediaContentInvalidProblem`). An upload session aborted with it before this change shows `error: null`.
- The text rule for `text/*` document formats (UTF-8 only, no NUL byte; problem `document_text_invalid`) arrives with
  the user guide upload, the first route that can store a text format.
- The aliases of the seeded document formats are what Debian's libmagic (5.46, the api image) reports for real
  files: docx, xlsx, pptx, odt and doc lose `application/zip` / `application/x-ole-storage` / `application/CDFV2`,
  CSV loses `application/csv` (keeps `text/plain`); Markdown keeps `text/plain`, RTF `text/rtf`. Seeding never
  updates a row: on a database seeded by the previous commit migration 032 replaces the old lists while they are
  still exactly as seeded (an edited list stays, see Media types).

### Media types

- One vocabulary of media types, `app/backend/enums/media_types.py` (`ContentType`): the IANA-registered name is
  canonical wherever one exists (RFC 6838, lower case), the de facto name where IANA has none (`audio/wav`,
  `video/webm`); every other member says why it is used. No other module of `app/backend` writes a media type as a
  string (`tests/media/test_media_type_literals.py`; migrations keep frozen copies). `PROBLEM_JSON` of
  `errors/problems.py`, the signer's problem type, the opaque and forbidden sets, the chunk and form types, the
  report's xlsx type, the OpenAPI file responses and examples are members.
- One Content-Type parser, `app/backend/utils/content_type.py` (RFC 9110 section 8.3: parameters, quoted strings,
  case; a malformed value is `None`), with `format_content_type` and `served_content_type`. It replaces the three
  hand-written "cut parameters, lower-case" parsers (`formats.normalise_content_type`, `PATCH /users/{id}`, the probe's
  playback type) and the `startswith("image/")` check of the store. A malformed declared Content-Type keeps its
  answer: 415 `media_content_type_not_accepted` (uploads), `upload_chunk_content_type` (chunks),
  `form_content_type_required` (`PATCH /users/{id}`), and is never echoed: the param `content_type` of
  `media_content_type_not_accepted` and `form_content_type_required` is optional now, present with the parsed type
  (`application/json`, the sniffed type) and left out when the header did not parse; their details no longer quote
  it ("The content type is not accepted for {media_type}", "Send the fields as multipart/form-data or
  application/x-www-form-urlencoded"). Contract: `content_type` is no longer required in
  `MediaContentTypeNotAcceptedProblem` and `FormContentTypeRequiredProblem`.
- The Matroska format is `video/matroska` (RFC 9559); `video/x-matroska` stays accepted as its alias. The other
  defaults already had their IANA name first: `audio/flac` (`audio/x-flac`), `audio/mpeg` (`audio/mp3`),
  `audio/mp4` (`audio/x-m4a`, `audio/aac`), `image/jpeg` (`image/pjpeg`), `video/mp4` (`video/x-m4v`), `audio/wav`
  (`audio/x-wav`, `audio/wave`, `audio/vnd.wave`).
- `media_files.mime_type` stores the canonical content type of the format that accepted the file, never the sniffed
  alias (the sniffed type only decides acceptance; a refusal still names it); `playback_type` is built on it, and
  `/download`, `/stream` (X-Accel-Redirect and the API's own streaming) serve it, text types with `charset=utf-8`
  (`text/markdown` with `charset=UTF-8`, RFC 7763). A resumable upload keeps a declared alias as the format's name.
- The storyboard WebVTT is `text/vtt` without `charset=utf-8` (WebVTT defines no parameter: it is always UTF-8).
- The `mime_type` filter of `GET /media` and the media search parses its value and matches it and its canonical
  name (`Video/X-Matroska` finds rows stored as `video/matroska` and rows still stored as `video/x-matroska`;
  `video/matroska` finds only the first); its description in the contract says so.
- `application/octet-stream` and `binary/octet-stream` are refused as a format's content type or alias with 422
  `validation_error` item `content_type_opaque` (new field code, param `content_type`; create and update): the
  sniffer answers `application/octet-stream` for bytes it cannot name, so such an alias switched the content check of
  the format off. `content_type_forbidden` keeps its one meaning (a type that runs code). A row that already holds an
  opaque alias (written before this rule) keeps it in the table, but the registry leaves it out of what the format
  accepts when it loads the rows (`FormatSpec.all_mimes`, the aliases of a loaded row).
- Migration `032_canonical_media_types`: through a frozen map (`migrations/support/media_types_v1.py`) the aliases of
  the default formats in `media_files.mime_type`, the base of `media_files.playback_type` (in batches of 10,000 ids)
  and `upload_sessions.declared_content_type` become canonical, only on rows whose file extension belongs to the
  target format (`application/ogg` on an `.ogv` file or `video/x-matroska` on a `.webm` file stays as it is);
  `text/plain` by the file extension (`.md`, `.csv`);
  the seeded Matroska row is renamed to `video/matroska` (its old name the first alias) while it still holds
  `video/x-matroska`, and the trimmed document alias lists are replaced while still exactly as seeded. An
  administrator's own values and formats stay. Downgrade changes nothing (the canonical names are valid before 032).
- `sanitize_filename` reads the extension with `extension_of`: a leading-dot name (`.jpg`) kept its extension in the
  declared check and lost it in the store (415 after the declared check passed); both now agree.
- API.md: section "Media types" (canonical names, accepted aliases, the charset rule); the `.p12` blob example uses
  `application/pkcs12` (registered) instead of `application/x-pkcs12`.

### File responses

- One file response for every stored file: `services/files/serve.py` (`content_disposition`, `file_headers`,
  `accel_headers`) and `stored_file_response` in `api/shared/helpers/media_helper.py` (`original_file_response` wraps
  it). `GET /media/{id}/download`, `GET /media/{id}/stream` and `POST /observations/report` use it.
- `Content-Disposition` names the file twice (RFC 6266, RFC 8187): an ASCII fallback in `filename="..."` (accents
  dropped, every run of other characters one `_`, no `"`, `\` or `%`) and the real name in
  `filename*=UTF-8''<percent-encoded>`; control characters (CR, LF, NUL), lone surrogates, the bidi controls
  (U+202A-202E, U+2066-2069, U+200E, U+200F, U+061C) and U+FEFF are left out of both (ZWJ / ZWNJ stay). A name
  longer than 512 UTF-8 bytes is cut between characters, its extension kept (fallback: 512 characters), so the
  header stays under about 2.1 KB, well inside nginx's 4 KB default `proxy_buffer_size`. Before, the name went into
  `filename="..."` with only `"` removed: a name outside Latin-1 (stored when upload name sanitising is off)
  answered 500.
- Every file answer carries `X-Content-Type-Options: nosniff` and `Content-Security-Policy: sandbox; default-src
  'none'` (a stored file opened as a page runs sandboxed, nothing loads; `<video>`, `<audio>` and `<img>` loads are
  not documents, playback is unchanged), on 200 and 206. Without nginx the API sends them (before: none); behind
  nginx `nginx-app.conf` adds both in `/protected_uploads/` and the stream location (before: nosniff only).
- Behind nginx every header arrives once (checked live in nginx:1.27): nginx drops all but a few headers of an
  X-Accel answer, so the API's X-Accel answer leaves out `Cache-Control`, `Accept-Ranges`, nosniff and the CSP, and
  `/protected_uploads/` no longer adds `Accept-Ranges` (a download answered `Cache-Control` twice and `Accept-Ranges`
  three times).
- Contract: the 200 answers of `/media/{id}/download`, `/media/{id}/stream` and `/observations/report` declare
  `X-Content-Type-Options` and `Content-Security-Policy`, and the new `Content-Disposition` form.

### User guides (tables, permissions, audit events)

- Migration `033_user_guides` creates `user_guides` (`title` 200, `description` 2000 plain text, `sort_order`
  default 0, `audience_key` 24 (null = everyone, else a scope key `g:<id>` / `p:<id>`), `is_deleted`, `created_at`,
  `updated_at`, `created_by`, `updated_by`; index `ix_user_guides_list (is_deleted, sort_order, title)`) and
  `user_guide_files` (`guide_id` with a foreign key to `user_guides.id`, `file_name` 255, `stored_name` 64,
  `file_path` 500, `content_type` 100, `format_id` (the `media_formats` row the upload matched), `size_bytes`
  BIGINT, `sha256` 64, `language` 8, `is_deleted`, `created_at`, `created_by`; index
  `ix_user_guide_files_guide_id`). Models `UserGuide`, `UserGuideFile` (`models/user_guide.py`). No foreign key on
  the actor columns (as 028) nor on `format_id`; no CHECK constraints. Both tables are listed in
  `TABLES_OWNED_BY_LATER_REVISIONS` of `002_sync_schema` and every create is guarded with an inspector check (a
  second run or a database built with create_all is left as it is). The downgrade drops both tables; files under
  `<upload_path>/_guides/` stay on disk.
- New system permissions `guide.create`, `guide.update`, `guide.archive` (Ukrainian display names: create / edit /
  archive user guides; `PERMISSION_META`, `_SYSTEM_PERMISSIONS`). Seeding inserts them with level `system` and
  grants them to the built-in `system_administrator` role (every system permission); only the
  `system_administrator` user type may hold them (the `administrator` type's system boundary is unchanged). Reading
  guides needs only an authenticated user: there is no `guide.view`.
- Audit catalog events (category `dictionaries`, system-wide: no scope): `user_guide.create`, `user_guide.update`,
  `user_guide.archive`, `user_guide.restore` (param `guide_title`) and `user_guide_file.upload`,
  `user_guide_file.archive`, `user_guide_file.restore` (params `guide_title`, `file_name`, `size_bytes`, `sha256`).
  Their (resource_type, action) pairs are added at the end of the mapping of
  `migrations/support/audit_events_v1.py` (no row written before 031 has them; rows written by them map back after a
  downgrade of 031 and an upgrade again, as for every catalog event).
- Contract: the event enum of `AuditEventResponse` and the `event` filter of `GET /audit-logs/`, and the entry
  unions of `GET /audit-logs/` and `GET /audit-logs/{audit_id}` gain the seven events (schemas
  `UserGuide*AuditEntry`, `UserGuide*AuditParams`). Permission names are not part of the document.

### User guides

- New routes under `/api/v1/guides` (`GuideRoutes`, `api/v1/guides.py`, tag `GUIDES`): `GET /` (list),
  `POST /` (create, 201), `GET /{guide_id}`, `PATCH /{guide_id}`, `POST /{guide_id}/archive`,
  `POST /{guide_id}/restore`. Reading needs only an authenticated user (there is no `guide.view`); create needs
  `guide.create`, PATCH `guide.update`, archive and restore `guide.archive` (system permissions: 403
  `permission_denied` otherwise). `include_deleted` (list and `GET /{guide_id}`) requires `guide.archive` (403
  `permission_required_for_action`).
- Body `GuideCreate {title (1-200), description? (plain text, at most 2000), sort_order? (default 0), audience?}`
  and `GuideUpdate` (the same fields, only those sent change; `title` and `sort_order` refuse null with 422
  `value_null`, `description: null` clears it, `audience: null` makes the guide for everyone, an absent `audience`
  keeps it). `audience` is `{kind: "post" | "group", id}`, stored as the scope key (`p:<id>` / `g:<id>`) in
  `user_guides.audience_key`; an unknown or archived post or group answers 404 `post_not_found` /
  `scope_group_not_found`, as the assignment API does. `is_deleted` is never accepted in a body.
- Response `GuideResponse {id, title, description, sort_order, audience: {kind, id, name} | null, files, is_deleted,
  created_at, updated_at}`; the audience is named as the node is now. `files` (`GuideFileResponse {id, file_name,
  content_type, size_bytes, sha256, language, created_at, is_deleted, download_url}`, see Guide files below) lists
  the guide's files; archived files only with `include_deleted`.
- List query `GuideFilterParams`: `q` (title contains, case-insensitive), `page`, `page_size`, `sort_by`
  (`sort_order` (default) or `title`, the other one follows, then the id), `sort_order`, `include_deleted`. Criteria
  `GuideCriteria` / `GuideFilterService` in `services/guides.py`.
- Who sees a guide: see the audience entry below. An archived guide answers 404 `guide_not_found` (param
  `guide_id`) on GET without `include_deleted`, on PATCH and on archive; a live one 409 `guide_not_archived` on
  restore. PATCH, archive and restore lock the row first (`lock_first`).
- Audit: every write and its row (`user_guide.create` / `update` / `archive` / `restore`, param `guide_title`,
  system-wide: no scope) are one transaction.
- Guide `title` and `description` are natural plain text (`SecurityValidators.plain_text`, `utils/validators.py`):
  entities decoded first as elsewhere, trimmed, length limits, script patterns refused (`text_script_pattern`, the
  same `xss_patterns` as `sanitize_string`), no control characters or lone surrogates (`text_control_character`; the
  description keeps line breaks and tabs, the title also refuses U+2028 / U+2029 and the bidi controls U+202A-202E,
  U+2066-2069, U+200E, U+200F, U+061C; ZWJ and ZWNJ stay). SQL keywords are NOT refused there ("How to create an
  observation" is a valid title): the ORM binds every value as a parameter. A title that is empty after decoding
  and trimming ("   ", "&nbsp;") answers 422 `value_empty` (the field has no `minLength` any more); an empty
  description is stored as null. Every other field keeps `sanitize_string`. New field error code
  `text_control_character` (422 item).
- Guide title and description are untrusted text: the web renders them as text (no `v-html`, no markdown-to-HTML
  without a sanitiser); API.md "User guides".
- New problem types `guide_not_found` (404) and `guide_not_archived` (409).
- Contract: the six operations above and the schemas `GuideCreate`, `GuideUpdate`, `GuideAudienceRef`,
  `GuideResponse`, `GuideAudienceResponse`, `GuideFileResponse`, `GuideNotFoundProblem`, `GuideNotArchivedProblem`,
  and the value `text_control_character` of the `FieldErrorCode` enum (additions only).
- Guide files: `POST /{guide_id}/files` (multipart `file` + optional `language`, `guide.update`, 201
  `GuideFileResponse`), `GET /{guide_id}/files/{file_id}/download` (any authenticated user),
  `POST /{guide_id}/files/{file_id}/archive` and `.../restore` (`guide.archive`). `GuideRoutes.FILES`,
  `FILE_DOWNLOAD`, `FILE_ARCHIVE`, `FILE_RESTORE`.
- Upload: the format is resolved for `UploadPurpose.USER_GUIDE` (document formats only). Before the body is read: a
  dangerous extension is 415 `media_extension_dangerous`, an extension of no document format 415
  `media_extension_not_accepted`, a declared Content-Type outside the format 415
  `media_content_type_extension_mismatch` / `media_content_type_not_accepted` (all with `Accept-Post`). The body is
  spooled in 1 MB chunks (`services/files/store.py` `spool_upload`, which `MediaManager.spool_upload` now uses: one
  implementation; `move_into_place` moved there too, and `DANGEROUS_EXTENSIONS` to `services/files/names.py`).
  The spooled file is checked again: size against the format's `max_file_size_bytes` capped by
  `storage.max_file_size_gb` (413 `media_file_too_large` with `max_file_size_bytes`), empty (400
  `media_file_empty`), the sniffed type against the format's content type and aliases (415
  `media_content_type_not_accepted`), and for a `text/*` format the text rule: UTF-8 (a BOM allowed) without NUL
  bytes, else 415 `document_text_invalid` (new problem type, params `content_type` and the format lists; declared on
  the guide upload only; `check_text` in `services/files/sniff.py`, also applied by `MediaManager` to a `text/*`
  format). The row stores the format's canonical content type and `format_id`, the sanitised file name
  (`names.sanitize_filename`), `size_bytes`, `sha256` and `language`.
- `language`: optional form field, at most 8 characters (422 `string_too_long`), a BCP 47 style tag: 2 or 3 letters,
  then subtags of 1 to 8 letters or digits joined by hyphens (`uk`, `en-US`, `zh-Hant`, `es-419`); stored as sent;
  empty is none. Otherwise 422 item `language_tag_invalid` (new `FieldErrorCode`).
- Storage: `<upload_path>/_guides/<guide_id>/<file_id>/<uuid hex + extension>`, written through a `.tmp-` folder
  renamed into place, files 0640, folders 0750 (the nginx user must be in `MEDIA_GID`: DEPLOYMENT.md); nginx serves
  them from `/protected_uploads/` (no new location). The
  upload locks the guide row first (`lock_first`; an archived or unknown guide is 404 `guide_not_found`), inserts
  the row, writes the folder and commits it with its audit row; when the write (500 `media_store_failed`), the audit
  row or the commit fails, the folder is removed and nothing stays. Files are never deleted.
- Download: always `attachment` under the file name (`stored_file_response`: RFC 6266 name, nosniff, sandbox CSP,
  Range; behind nginx `X-Accel-Redirect` to `/protected_uploads/_guides/...`), `Content-Type` the stored type with its
  charset for text types (`text/markdown; charset=UTF-8`, `text/plain; charset=utf-8`). A file gone from disk, of
  another guide, unknown or archived is 404 `guide_file_not_found` (new problem type, param `file_id`, absent when the
  file is gone from disk; never a path); a file of an archived guide 404 `guide_not_found`. `include_deleted=true`
  (requires `guide.archive`) serves archived ones. The file's sha256 is `GuideFileResponse.sha256`: behind nginx the
  download carries no `X-File-Hash` and nginx's own `ETag`; only an API serving the file itself sends both as the
  sha256.
- Archive and restore of a file lock the guide row, then the file row; a file of an archived guide is 404
  `guide_not_found`, an archived file 404 on archive, a live one 409 `guide_file_not_archived` (new problem type) on
  restore. Archived files stay on disk and are left out of `GuideResponse.files` unless `include_deleted`.
- Audit: `user_guide_file.upload` / `archive` / `restore` (params `guide_title`, `file_name`, `size_bytes`,
  `sha256`; system-wide; `resource_id` the file id), each in the transaction of its change.
- `GuideFileResponse` gains `download_url` (the path of the download in the request's version).
- Contract: the four operations above, the schemas `Body_upload_guide_file`, `DocumentTextInvalidProblem`,
  `GuideFileNotFoundProblem`, `GuideFileNotArchivedProblem`, the field `download_url` (and descriptions) of
  `GuideFileResponse` and the value `language_tag_invalid` of `FieldErrorCode` (additions only).
- Audience (who sees a guide): a guide without an audience is for everyone. A guide for a corps, a brigade or a
  post is for the people of that unit and of everything inside it, and for the people of the units around it:
  a user sees it when their home post, or a node where they hold a tree role, lies on one path with the audience
  node, inside it or above it. So a guide for a brigade is seen at its posts, by the administrators of the brigade,
  of its corps and of the root; not at the posts of a sibling brigade. A guide for a post is not seen at the other
  posts of its brigade (sibling posts are not on one path), but is seen by the brigade's and the corps' people.
  System roles do not widen this; a user without a home post and without tree roles sees only guides without an
  audience. Managers (`guide.update`, system administrators) see every guide. An archived audience node hides the
  guide from everyone but managers, also from the users on its own path (only the node itself counts: a live post
  below an archived brigade is still live). `services/guides.py`: `guide_visible(auth, audience)` is the rule,
  `related_keys(auth)` the same rule as the set of audience keys (None for managers), both from the request's
  `AuthContext` (no query).
- A guide the caller does not see is left out of `GET /guides/` (in SQL, `audience_key IS NULL OR audience_key
  IN (...)`, before the page is cut) and answers 404 `guide_not_found` (param `guide_id`), exactly as an unknown
  guide, on `GET /{guide_id}`, the file download, PATCH, archive and restore of the guide and of its files, and
  the upload. Writes check their permission first (403 from `require()`), then the lookup.
- `guide_file_not_found` gains the optional param `file_id` (the file of the path; absent when the file row exists
  but its file is gone from disk).
- A failed audit row or commit of a guide file upload removes the file's folder before the rollback
  (`discard_guide_file`): a rollback that fails (lost connection) no longer leaves the folder without its row.
- Contract: the descriptions of `GET /guides/`, `GET /guides/{guide_id}`, the guide archive, the file download,
  archive and restore; the optional property `file_id` of `GuideFileNotFoundProblem`.
- Restore reconcile (`services/backups/reconcile.py`, `cli/restore_reconcile.py`): the media walk skips `_guides`
  (`SKIPPED_TOP`), so guide files are no longer taken for media orphans and moved after a restore. A walk of their
  own compares `_guides/<guide_id>/<file_id>/<stored_name>` with the `user_guide_files` rows, live or archived: a
  file no row names moves with `--apply` to `_orphaned/<time>/_guides/<same path>`, a `.tmp-` folder of an
  interrupted upload moves there as a whole once it and everything in it is older than the age guard (10 minutes;
  younger ones are left alone), a guide file counts as old only with its folder. A row whose file is missing is
  reported in the new list `missing_guide_files` (guide id, file id, file name; printed by the CLI); one whose file
  sits under `_orphaned` gets it back (`returned_originals`). Nothing is deleted. The `database.reconcile` audit
  row keeps its params (they are in the contract): guide files are counted in `orphan_files` and
  `missing_originals`. BACKUPS.md "What a rollback does not bring back".
- API.md "User guides": list, get and download, and how the web renders guide text and files (as text; Markdown
  only through a renderer with raw HTML off and a sanitiser). No contract change.

### Final review fixes

- Guide ids reused after a restore: a restore from a backup without the guide tables (before 033), or a downgrade
  of 033 and an upgrade, starts their ids again at 1, and an old `_guides/<guide_id>/<file_id>/` folder made the
  next upload of that id answer 500 `media_store_failed`. `restore_reconcile --apply` now moves a file's folder no
  row names to `_orphaned/<time>/_guides/...` as a whole, even empty (and a guide's folder no row names, with
  everything in it), never deleting, with the same age guard, each entry checked again at apply; a folder holding a
  hidden or NAS name (`.x`, `@eaDir`, `#recycle`) is not moved whole, those names stay as in the media walk. The
  CLI line reads "user guide file or folder without a row". The upload takes over an empty folder of its id and
  still refuses one with anything in it. Folders a guide file needs when it moves back from `_orphaned` are made
  0750, as the store makes them. BACKUPS.md "Ids": the counters of tables the backup does not have start at 1.
- A media format row written before the forbidden rule (an `image/svg+xml` format, a `text/html` alias) keeps its
  values in the table, but the registry leaves forbidden types out of what the format accepts, as it does opaque
  ones (logged once per row): an `.svg` upload answers 415 `media_content_type_not_accepted`. A format left with no
  accepted type now refuses every file (the store took an empty list for "no check").
- Migration 032 first reads which aliases occur (distinct `mime_type` and `playback_type` bases) and updates only
  those, still in batches of 10,000 ids with the extension rule; no alias, no batch. DEPLOYMENT.md "Media types
  (migration 032)": what it rewrites, duration, a run stopped halfway.
- One set of top-level type names used alone (`TopLevelType` in `enums/media_types.py`) for the family rule, the
  text rule and the charset rule.
- Docs: the guide download's sha256 is `GuideFileResponse.sha256`; behind nginx the download (guides and
  `/media/{id}/download`) carries no `X-File-Hash` and nginx's own `ETag` (API.md, the header descriptions).
- Contract: descriptions only: the `ETag` and `X-File-Hash` headers of `/media/{id}/download`, `/media/{id}/stream`
  and the guide file download, and `POST /guides/{guide_id}/restore` (404 for a guide not for the caller).

### Rollback

- Before running older code on this database, archive the ten document formats (`POST /media-formats/{id}/archive`,
  media type `document`) or restore the backup made before the deploy: older code knows no upload purpose and would
  accept document uploads (`.pdf`, `.docx`, ...) as observation media.
- `PATCH /users/{id}` parses its Content-Type with the one parser now: an unquoted parameter (a `boundary`) with a
  character outside an RFC 9110 token (`:`, a space, `=`) answers 415 `form_content_type_required` (before, only
  the part before `;` was read). Clients that send such a boundary must quote it (browsers and common HTTP clients
  send token-only boundaries).

## Authorization fixes (moves, type change, user writes)

### Changed

- Moving a post (`PUT /posts/{post_id}` with `group_id`), a scope group (`PATCH /scope-groups/{group_id}` with
  `parent_id`) or a brigade (`PATCH /brigades/{brigade_id}` with `corps_id`) puts every role assignment at the new
  location and above it in effect at the moved node and everything below it. The move is now refused unless the
  caller could grant each of those assignments at the moved node: the caller must already hold there every
  permission the assignment newly gives its user, the assignments of other users included (moving a post under
  another brigade's administrator gives that administrator the post). 403 `grant_exceeds_own_permissions` with the
  permissions missing (permission names only, possibly those of another user's role), after the checks of the
  destination (404, 409). Not counted: assignments already above the moved node (a move to an ancestor), what a
  user already holds at the moved node through another assignment (a user holding administrator at both brigades
  gains nothing when a post moves between them), assignments of archived roles and of archived users (their restore
  or reactivation checks every node of theirs), and names no user type can put in effect (see below). Before, the
  location checks were enough, and an administrator of one group with `post.update` at the root could move a foreign
  post into the group and gain every permission there.
- Restoring an archived post (`POST /posts/{post_id}/restore`), scope group (`POST /scope-groups/{group_id}/restore`),
  corps (`POST /corps/{corps_id}/restore`) or brigade (`POST /brigades/{brigade_id}/restore`) makes the role
  assignments at that node apply again. The restore now needs the caller to hold at the node every permission they
  newly give their users (as the restore of a role does), otherwise 403 `grant_exceeds_own_permissions`; archived
  roles and archived users are left out, as for a move.
- Changing a user (fields, home post, type, archive state, sessions, assignments, certificates) judged the user's
  assignments through the user's current type, so a permission the type leaves out did not count. It now counts
  every permission of each role that some user type could put in effect: the caller must be able to grant the
  assignment as the role holds it (403 `target_user_more_privileged`). A type change also needs the caller to hold,
  at each assignment's node, every permission the new type puts in effect that the old one left out (403
  `grant_exceeds_own_permissions`). Before, a type change could switch on permissions the caller never held.
  Names no type can ever put in effect are not counted, here, in moves and restores, or in the removal of an
  assignment: a name unknown to the catalog, a permission of the other level, a role of the other kind than its
  table. Such a dead assignment never blocks an administrator.
- What a scoped administrator may notice: a user whose assignments, counted this way, go beyond the caller (a grant
  at a node the caller does not cover, or one the user's type leaves out today) can no longer be changed by that
  caller: editing the user, ending their sessions, archiving or restoring them, issuing, uploading, exporting or
  revoking their certificates, and adding or removing their assignments (removing the very assignment that goes
  beyond the caller included) answer 403 `target_user_more_privileged`. Ask an administrator who covers those nodes
  (the system administrator covers all of them).
- Every user write route now requires `user.view` in effect at the target user before anything else:
  `PATCH /users/{user_id}`, `POST /users/{user_id}/archive`, `POST /users/{user_id}/restore`,
  `POST /users/{user_id}/sessions/end`, `POST /users/{user_id}/sessions/{session_id}/end`, and `POST` and `DELETE`
  of `/users/{user_id}/assignments` and `/users/{user_id}/system-assignments`. A target the caller cannot see
  answers 403 `user_self_only`, the same as `GET /users/{user_id}`; before, a write answered with the full record of
  a user the caller could not read.
- OpenAPI: these operations now declare the new 403 codes (`grant_exceeds_own_permissions` on the moves and node
  restores, `user_self_only` on the user writes); `api-contract/v1/openapi.json` rewritten.

## Audit log

### Added

- The read API of the audit log (`api/v1/audit_logs.py`, `services/audit/query.py`), `audit.view` (system) on every
  route: every row and every column.
  - `GET /api/v1/audit-logs/`: entries newest first (`sort_order` descending by default, `page_size` at most 200),
    the next page with `before_id` (the id of the last entry). Filters (all given must hold): `event` and
    `category` (lists; `legacy.unknown` also matches rows without an event), `user_id`, `resource_type`,
    `resource_id`, `success`, `created_from` / `created_to`, `request_id`, `session_id`, `post_id`, `group_id`
    (the group and everything below it in the scope tree as it is now), `corps_id`, `brigade_id` (the same for a
    unit; an id of another kind gives nothing). A page costs three queries (rows, usernames, node names).
  - `GET /api/v1/audit-logs/{audit_id}`: one entry; 404 `audit_entry_not_found` (param `audit_id`). `audit_id` is at
    least 1 (422 `validation_error` otherwise), as on the other routes.
  - `GET /api/v1/audit-logs/events`: the event catalog, every code with its `category`, `switchable` (every
    category but `audit`) and English `title`.
- An entry is one schema per event, `<CamelCode>AuditEntry` (`event` const, `params` a `<CamelCode>AuditParams`
  with the typed params of the event; an optional param is absent, never null), and the list and the entry answer
  their union discriminated by `event` (openapi-typescript narrows `params` by `event`). Every entry has `id`,
  `created_at`, `category`, `actor` (`{id, username}`, the username now, null for an id no user has; null when no
  user acted), `resource_type`, `resource_id`, `scope` (`{kind, id, name}`, the name now, the application name at
  the root; null for a system-wide event), `success`, `old_values`, `new_values`, `request_id`, `ip_address`,
  `user_agent`, `session_id`, `request_url`. A row the catalog cannot describe (no event, a code it no longer has,
  or params that do not fit the event, such as the rows migration 031 backfilled) is served as `legacy.unknown`
  with `params` `{action, resource_type, message?, stored_event?, details?}` (`message` from the old `details`,
  `stored_event` the code the row holds when it is another one than `legacy.unknown`, `details` the stored details
  object as it is: the facts old rows kept there). The `event` filter matches the stored event (so
  `?event=user.login` also finds backfilled login rows, served as `legacy.unknown` with `stored_event`
  `user.login`); `?event=legacy.unknown` matches rows without an event, rows stored as `legacy.unknown` and rows
  of a code the catalog no longer has.
- `before_id` pages by itself: with `page` other than 1 or an ascending `sort_order` it answers 422
  `validation_error` with the field code `before_id_needs_first_page_newest_first`.
- Audit values are served as stored: the audit response models never strip or unescape strings.
- The values of the params named by an enum (`cause`, `reason`, `role_kind`, `group_kind`, `frequency_kind`,
  `user_type`, `media_type`, `via`) are listed in `enums/audit.py` and API.md, "Audit log"; they stay plain strings
  in the document (an old entry keeps a value a later version may drop).
- The scoped view of the audit log: the new tree permission `audit.view_scope` (in the built-in `administrator`
  role and in the boundary of the types `administrator` and `system_administrator`; seeding inserts it, no
  migration). The three audit routes now require `audit.view` or `audit.view_scope`. A holder of only
  `audit.view_scope` reads the entries of the posts where it is in effect (a group grant keeps its archived posts, a
  grant on an archived post applies nowhere), of the groups inside the subtrees where it is held and, held at the
  root, the entries at the root; never an entry without a scope (system-wide). `ip_address`, `user_agent`,
  `session_id` and `request_url` are null for it (the `session_id` filter matches nothing). An entry that exists
  outside its scope answers 403 `audit_entry_access_denied` (param `audit_id`; a missing one stays 404); a `post_id`
  filter outside it 403 `post_access_denied` (or `no_post_assigned`), a `group_id` / `corps_id` / `brigade_id`
  filter outside it 403 `permission_required_for_action` (`permission` `audit.view_scope`, `action`
  `list_audit_entries`). `post_access_denied` is now also the answer of a `*.view_scope` permission (it was meant
  for read permissions: `*.view`).

### Database

- Migration `031_audit_events` adds to `audit_logs`: `event` (catalog code, `enums/audit.py`), `category`,
  `request_id` (the request's X-Request-ID), `scope_key` / `scope_post_id` / `scope_group_id` (the node the event
  happened at, null for system-wide events), `params` (what the event's message needs, snapshotted), plus the indexes
  `ix_audit_logs_category_created` and `ix_audit_logs_scope_created`. It backfills `event` and `category` of
  existing rows from (resource_type, action) through the frozen mapping `migrations/support/audit_events_v1.py`
  (search rows -> `search.<entity>`, data migration rows -> `legacy.migrate`, anything else -> `legacy.unknown`)
  and the scope where it is cheap (observations, frequencies and media through the CURRENT post of their observation,
  posts, scope groups, role assignments), in batches of 10,000 ids never past the highest id at its start. The old
  rows of `database.restore`, `database.undo_restore`, `database.reconcile` and `media_posters.reconcile` get their
  `params` from their `details` keys (renamed to the catalog's names, frozen in `DETAILS_PARAMS`), so they are served
  as their events; a backup from before 031 restored later is backfilled the same way at the next start. Old
  `details` stay untouched. The frozen mapping also lists the pairs the catalog's writers produce (a downgrade and an
  upgrade again map rows written in between to their events). The downgrade drops the columns and indexes, and with
  them the event, params, scope and request id of every row written since. Deployment (run with the api stopped,
  duration, rollback): DEPLOYMENT.md, "Audit log (migration 031)".
- `create_audit_log(session, AuditEvent.X, params=..., scope=...)` writes them on every new row; it is the one
  writer form: the keywords `action=`, `resource_type=` and `details=` are gone (`tests/audit/test_audit_guard.py` scans
  `app/backend` for them and for raw INSERTs into `audit_logs` outside migrations and the restore tool). An optional
  param passed as None is left out (absent, never null); None in a required param is a TypeError; the served-only
  events `legacy.unknown` and `legacy.migrate` are refused. The test session checks every params dict written against
  its v1 params model (`tests/conftest.py` `audit_params_are_served`). No API change.

### Deployment

- The start's schema lock has no deadline any more: a worker waits as long as another connection holds
  `watch_web_schema_init` (it migrates), asking again every 30 s (`SCHEMA_LOCK_POLL_SECONDS`) and logging the holder's
  connection id; MySQL / MariaDB free the lock when the holder's connection closes, so a stopped holder never blocks
  the start. Before, the waiting workers failed after 300 s ("could not acquire schema lock") and uvicorn restarted
  them, which a migration 031 on more than about 1.4 million audit rows triggered. A `NULL` from `GET_LOCK` (a server
  error) still fails the start. Checked live on MariaDB 11.8.
- The api health check's `start_period` is 20 minutes (was 60 s): a long start migration no longer makes the api
  unhealthy, which made `docker compose up` refuse the media-worker after 2.5 minutes. A normal start is healthy at
  its first passing check. Larger migrations run on their own first (DEPLOYMENT.md, "Audit log (migration 031)").

### Changed (breaking for readers of audit rows)

- Every new row has `event`, `category`, `params`, `request_id`, `scope_key` / `scope_post_id` / `scope_group_id`.
  `details` is no longer written (old rows keep theirs). The human `message` texts are gone: the web localises the
  event code with its params.
- `force_logout` rows are now event `session.end` (action `end`, params `username`, `cause`, `session_count`,
  `ended_session_id`).
- `pki_auth_attempt` is now `auth.certificate_login`, written once per attempt (params `certificate_cn`,
  `certificate_serial`, `matched`, `certificate_id`, `certificate_fingerprint_prefix`; `certificate_id` absent when
  nothing matched).
- Search rows: action `search`, `resource_type` the singular entity (`observation`, not `observations`), event
  `search.<entity>`.
- Certificate rows carry `export_count` / `session_count` in `params` instead of the old `sessions_ended` /
  `export_count` details keys.
- Role clone rows carry `cloned_from` (the source role's name) and `cloned_from_id`.
- Param names (before the web localises them): certificate events `label` -> `certificate_label`, `serial` ->
  `certificate_serial` (now optional: legacy and configured certificates have no serial; their revoke rows used to
  be served as `legacy.unknown`); restore and undo-restore counts `revocations` -> `revocation_count`,
  `certificates_added` -> `added_certificate_count`, `users_added` -> `added_user_count`, `sessions_ended` ->
  `ended_session_count`, `ids_raised` -> `raised_id_count`, the restore's `label` -> `backup_label` (the restore
  tool's output and `CarryOverResult` keep their names); category and tag events `name` -> `category_name` /
  `tag_name`; post and group events `cascade_from` -> `cascade_group_id`; the upload transport in `via` of
  `media.create` is an identifier (`nginx offload` -> `nginx_offload`; `multipart`, `resumable` unchanged).

## Users by unit

### Added

- Every user record (`GET /users/`, `/users/{id}`, `/search/users`, `/auth/me`) carries `home`, `post`, `brigade`, `corps`: the home node and the units around it
  now.

### Changed

- Behaviour change: `post_id`, `brigade_id`, `corps_id` on `GET /users/` and `/search/users` also match users assigned (a tree role, not archived) at the node or below, not only users whose home is there; `membership` = any | home | assigned (`any` by default). `post_id=P` no longer equals the home users of P (`PostResponse.user_count`): pass `membership=home` for the home post only.

## Authorization v3

Tree roles at a node and system roles without one, the user type as a boundary applied at every request, no
`post_admin` / `admin` types (spec `docs/superpowers/specs/2026-10-26-authorization-v3-design.md`; upgrade:
`DEPLOYMENT.md`, "Upgrading to authorization v3", with `authz_report --v3` first). Migrations `029_authz_v3_schema`
and `030_authorization_v3` keep every user's permissions at every node (former `post_admin` holders gain unit
management) and downgrade exactly.

### Changed (breaking)

- User types are positions without a place: `post_admin` is now `administrator` (an administrator of the node it is
  assigned at: a post, a brigade, a corps or all data) and `admin` is now `system_administrator`. `UserType` values:
  `viewer`, `operator`, `senior_operator`, `analyst`, `administrator`, `system_administrator`.
- Permission levels are `tree` (acts at a node and below it) and `system` (acts on the whole system); `scoped` is
  gone (`GET /roles/list-all-permissions`, `level` of roles).
- Built-in roles: tree `viewer`, `operator`, `senior_operator`, `analyst`, `administrator` (every tree permission),
  system `system_administrator`, `auditor`, `dictionary_editor`, `tag_editor`. A new `system_administrator` user gets
  `administrator` at the root and the system role `system_administrator`.
- Database: `permissions.level`, `roles.kind`, table `system_role_assignments` (migration `029_authz_v3_schema`).
- Roles have a `kind` (`tree` or `system`): required in `POST /roles`, kept by clone, never changed; `RoleResponse`
  carries `kind` instead of `level`; `GET /roles` and `GET /search/roles` filter by `kind`. A role holds permissions of
  its kind's level only: create, `PATCH /roles/{role_id}` with `permission_ids` and
  `PUT /roles/{role_id}/permissions/{permission_id}` answer 409 `permission_level_mismatch` (`role_kind`,
  `permissions`) otherwise; these routes no longer answer `role_requires_root_scope`.
- The type boundary of every holder (both kinds of assignment) is checked for the role's kind when permissions are
  added (`role_holders_exceed_user_type`); `DELETE /roles/{role_id}` also removes the role's system assignments and
  copies them into the audit row (`system_assignments`).
- Evaluation: a grant puts in effect only the permissions of its kind's level inside the boundary of the user's
  type; anything else is left out (logged once per grant).
- New: system role assignments, `GET` / `POST /users/{user_id}/system-assignments` (`{"role_id"}`) and
  `DELETE /users/{user_id}/system-assignments/{assignment_id}`: user.view (+ user.update for writes) covering the user,
  every permission of the role held at the root, the system boundary of the user's type (409
  `role_exceeds_user_type`), 409 `role_is_tree`, `assignment_exists`, `last_assignment_required` (both kinds count),
  `last_admin_required` / `cannot_remove_own_admin` for the built-in `system_administrator`; audit rows
  `resource_type` `system_role_assignment`.
- `POST /users/{user_id}/assignments` answers 409 `role_is_system` for a system role; `role_requires_root_scope` is
  gone. The administrator is a user holding the system role `system_administrator` and the tree role
  `administrator` at the root: removing either from the last active one answers `last_admin_required`, from
  oneself `cannot_remove_own_admin`. A type change gives and removes system base roles (audit
  `added_system_assignments`, `removed_system_assignments`).
- `/auth/me` and the login response: new `system_assignments` and `system_permissions`; `root_permissions` holds the
  tree permissions at the root only; `permissions` (the menu) stays the union.
- `GET /user-types`: `base_roles` (`id`, `name`, `display_name`, `kind`, `at_root`), `tree_boundary` and
  `system_boundary` replace `base_role`, `base_permissions` and `allowed_permissions`.
- `/health`: new `authorization` part (`status`, `violations`, `system_administrators`, counts only); degraded (and
  the overall status with it) while a grant leaves permissions out or no active user holds `system_administrator`.
- Start: a permission level or a built-in role out of step with the code stops the start; grants that leave
  permissions out and a missing system administrator are logged.
- `user_type_ceiling_exceeded`: every item of `assignments` has `kind` (`tree` or `system`), the table its `id` is
  of; each assignment is checked against the boundary of its kind (a system permission in a tree role is excess).
- A type change (`PATCH /users/{user_id}` with `user_type`) and a permission added to a role the user holds no longer
  both succeed when they run together: one answers 409 (`user_type_ceiling_exceeded` or
  `role_holders_exceed_user_type`).
- `030_authorization_v3` writes an audit row (`action` `migrate`) for every user it changes (`resource_type` `user`)
  and every role it changes or creates (`resource_type` `role`: `name`, `builtin_key`, `kind`,
  `permissions_removed`, `permissions_added`, `split_into`; a split role `split_from` and `permissions`).

## Database backups

### Changed

- `GET /database/backups`, `/health` and the tool treat a backup folder whose manifest has a value of the wrong type, or
  whose dump file is missing, as incomplete (no longer listed, never a 500); a bad `last-run.json` is ignored. A
  backup made in the same second as the previous one waits for the next second instead of failing with `error`.
- A restore refuses a backup of another database (`other_database`), checks the free space of the MariaDB datadir
  first (`no_space`, `space_unknown`, `--skip-space-check`; setting `backup.datadir`, compose `DB_DATADIR`), checks
  the connections again right before the swap and carries over a second time there.
- `restore` and `verify --deep` load with `--one-database` (and `--sandbox` on MariaDB) and refuse a dump that
  switches or creates a database or runs a client command (`unsafe_dump`).
- A restore (and an undo) raises the id counter (`AUTO_INCREMENT`) of every table past the replaced data: no id is
  handed out twice (derived posters and storyboards, the thumbnail cache and certificate folders are keyed by id).
- Users created after the backup who have a certificate come back archived (inactive, no roles), so their
  certificates return revoked and go on the CRL; the refusal `orphan_certificates` and `--force-orphans` are gone.
- Tooling: `python -m app.backend.cli.restore_reconcile [--apply]` (api container) after a restore: media files
  without rows to `_orphaned/<time>/`, certificate packages without rows to `issued/.quarantine/<time>/`, derived
  files of ids without rows deleted, originals named again moved back; audit action `reconcile`.

### Added

- `GET /api/v1/database/status` (`database.view`): the database server (product, version, uptime, connections) and
  the schema (migration revision of the database and of the code, size, tables with estimated rows and sizes).
- `GET /api/v1/database/backups` (`backup.view`): the backups in `backup.dir` newest first, the summary (newest good
  backup, age, `stale`, outcome of the last run, sizes, free space, off-host copy) and the schemas a restore kept for
  undo. Problems `backups_not_configured` (503, `backup.dir` not set) and `backup_directory_unavailable` (503).
- Permissions `database.view` and `backup.view`, system level (assignable only at the root); the built-in admin role
  gets them at the next start (seeding). No other user type may hold them.
- `SessionRevokeCause` `database_restored`: sessions of a restored backup are ended by the restore (BACKUPS.md).
- `/health` has a `backups` part when backups are configured (`status`, `last_success_at`, `stale`,
  `last_run_outcome`): degraded when no good backup is newer than `backup.stale_after_hours`, the last run failed,
  the newest backup has no off-host copy (with `backup.copy_dir`) or the directory cannot be read. The API refuses to
  start when `backup.dir` / `backup.copy_dir` is set but not a readable directory.
- Tooling (no API change): `python -m app.backend.cli.db_backup` (create, list, verify, restore, undo-restore,
  prune, status) in the `db-backup` tool service (`docker-compose.backup.yml`, `docker-compose.backup-copy.yml`),
  `deploy/systemd/watch-web-db-backup.{service,timer}`, `mariadb-client` in the image; guide `BACKUPS.md`.

## Bug hunt 2 follow-ups

### Added

- `group_permissions` in the authorization info of the login, the refresh and `GET /auth/me`: `{"3": ["scope_group.update", ...]}`,
  per group (key: the group id as a string) the permissions the assignments at groups put in effect there (the group
  of the assignment and every group below it, archived ones included; an assignment at an archived group reaches
  nothing; assignments at the root and at posts are not in it). In effect at a group = `root_permissions` plus its
  entry. Web: unit management acts at the parent, so the buttons of a corps read `root_permissions`, those of a
  brigade or group `root_permissions` plus `group_permissions[<parent id>]`. API.md documents the field and how a
  move changes who has access (for the people at the destination).

### Changed

- Database: migration `028_no_actor_foreign_keys` drops the foreign keys from `audit_logs.user_id`, `user_certificates.created_by` and
  `user_certificates.revoked_by` to `users` (columns, values and API unchanged; `user_certificates.user_id` and all other keys stay).
  The key check locked the actor's users row: two admins acting on each other deadlocked (1213), export against revoke and
  login against deactivation answered 500 (1020) on MariaDB. Users are never hard-deleted, so nothing is lost. The downgrade
  creates the keys again.

- A brigade always sits in a corps (and a corps directly under the root): the server refuses to start with a corps or
  brigade anywhere else, archived rows included, and names the ids (`bootstrap/structure.py`, fix in DEPLOYMENT.md,
  Troubleshooting). The API never created such rows.
- Creating and updating a category, signal type, tag or media format is one transaction: the change and its audit row are
  committed together. A failing audit write used to answer 500 for a stored change and lose the audit row; now it
  answers 500 and stores nothing. The responses and the 409 `*_taken` / `media_format_exists` answers are unchanged.
- Creating and updating a post, creating, updating and cloning a role, granting and revoking a role permission and
  creating a user are one transaction too: the change and its audit row are committed together (500 stores nothing).
  Responses and the 409 answers (`post_code_taken`, `role_name_taken`, `username_taken`) are unchanged.
- Creating and updating (rename, move) a scope group, a corps or a brigade are one transaction too: the change and its
  audit row are committed together. Responses and `scope_group_name_taken` are unchanged.
- Media writes: opening an upload session (`POST /media/uploads`) and aborting one commit the change and its audit row
  together (the part file is deleted after that commit); an upload (`/media/upload`, `/media/nginx-upload`,
  `/media/uploads/{id}/complete`) writes its probed metadata, the release of the poster hold and its audit row in one
  last transaction, begun with the row lock, with ffprobe run outside any transaction (the new row is committed once,
  before the move, instead of twice). When that transaction fails the file and its row stay (500, as before) but the
  poster job stays held until `UPLOAD_HOLD` runs out. Searches end the request's read transaction before their audit
  row. Status codes and responses are unchanged.

### Fixed

- `POST /observations/` runs its write (post lock to commit) once more in a new transaction when the database
  answers a write conflict (MariaDB 1020 `Record has changed since last read` at the foreign key check of the
  creator's users row, or 1213 deadlock); a live run answered 500 for 23 of 160 concurrent creates. Nothing is stored by
  a failed attempt, so the retry cannot duplicate; a second conflict or any other error still answers 500.

## Bug hunt 2 (branch fix/hunt2)

### Fixed

- A datetime whose UTC instant leaves the calendar (`0001-01-01T00:00:00+01:00`, `9999-12-31T23:59:59-00:01`) answered
  500 on every route that takes one (`observed_at` / `disappeared_at` of create, update and mark-disappeared, and every
  `*_from` / `*_to` / `date_from` / `date_to` filter of lists, searches, the report, the stats and `/statistics`). It
  is now a 422 `validation_error` item with the existing field code `time_out_of_range`: for the observation times
  with the params of their bounds (2000-01-01 .. now + 1 day), for filters with `earliest` 0001-01-01T00:00:00Z and
  `latest` 9999-12-31T23:59:59Z. No new field code.
- `GET /corps/{id}/observation-stats`, `GET /brigades/{id}/observation-stats` and `GET /posts/{id}/observation-stats`
  answered 500 for a period touching year 1 or 9999 (the bucket arithmetic overflowed, also with plain `Z` values),
  and `GET /statistics` for a `date_to` within 30 days of year 1 without `date_from` (the default start overflowed).
  They answer 422 `stats_period_out_of_range` now (no params). New problem code: add its message to the web
  localization. Ordinary periods, future ones included, are unchanged.
- Post writes check `post.view` where they act, next to the write permission (CLAUDE.md: X.view AND the write, each
  in effect where it acts). `PUT /posts/{post_id}`, `POST /posts/{post_id}/archive` and `/restore` check `post.view`
  at the post first: a caller with `post.update` / `post.archive` wider than its `post.view` edited, archived or
  restored posts it could not see and got their full `PostResponse` back; it now gets 403 `post_access_denied`, as
  `GET /posts/{post_id}` answers (newly declared on these three operations). A caller without any of the two at the
  post gets `post_access_denied` (missing `post.view`) instead of `post_write_denied`; one who sees the post and lacks
  the write still gets `post_write_denied`. A move (`group_id`) needs `post.view` covering the old and the new
  location next to `post.update`, as a brigade or group move does, and `POST /posts/` needs `post.view` covering the
  location next to `post.create` (403 `permission_required_for_action`, `move_post` / `create_post`). The built-in
  user types always pair view with the writes: only custom roles see a difference.
- `POST /corps/`, `POST /scope-groups/` without `parent_id` and `PATCH /scope-groups/{group_id}` with `parent_id: null`
  check `scope_group.view` at the root next to `scope_group.create` / `.update`, before the name check: a holder of
  `scope_group.create` at the root who cannot see it created groups it would never see and learned which root names
  exist (409 against 201). It now gets 403 `permission_required_for_action` (`create_corps`, `create_scope_group`,
  `move_scope_group`, missing `scope_group.view`).
- `PATCH /brigades/{brigade_id}` with the brigade's own `corps_id` (a form sending every field) answered 404
  `scope_group_not_found` to a holder who cannot see the corps; the current corps is no move and the answer is the same
  as without it (403 `update_brigade` for a holder at the brigade).
- `POST /corps/{id}/archive` and `POST /brigades/{id}/archive` with `cascade=true` of a unit with no active post below
  it no longer ask for `post.archive` / `post.view` (as without cascade); they are asked after all when the database
  archived a post the request did not know of (nothing changes then). Without cascade, a corps archive asks
  `post.update` / `post.view` only for the posts directly in the corps, the ones a detach moves: a corps with an active
  brigade answers 409 `corps_has_brigades` to a caller with `scope_group` rights and no post rights instead of 403.
- `PATCH /scope-groups/{group_id}` with a new `parent_id` and `PATCH /brigades/{brigade_id}` with a new `corps_id` check
  `scope_group.view` at the old parent (the root for a group at the root) next to `scope_group.update`, as they already
  did at the new one: a caller with `scope_group.update` at both ends and `scope_group.view` only at the new one moved
  a group out of a parent it could not see. It now gets 403 `permission_required_for_action` (`move_scope_group` /
  `move_brigade`, missing `scope_group.view`). Corps never move. No new problem code; the two operation descriptions
  in `api-contract/v1/openapi.json` say it.
- A request whose session touch (the first request after `activity_touch_interval_seconds`) waited for an
  administrator ending the session (an end of the user's sessions, a deactivation, an archive, a certificate
  revocation) went on as authenticated, a write included. It now answers what the next request of the session
  answers: 401 `account_deactivated` / `account_deleted` when the account was deactivated or archived, else
  `session_expired`, whatever ended the session (a certificate revocation included). A request whose touch lost to
  another request of the same session goes on as before. No new problem code.
- `POST /auth/logout` read the session and ended it in the transaction its authentication opened: on MariaDB an end
  by an administrator, a refresh or a touch of the session committed in between made it answer 500 (error 1020). It
  is now a write of its own (shared user lock, one conditional update); a session ended meanwhile answers 400
  `session_already_invalidated` (as already declared) and writes no logout audit row.
- A request of a live session of a deactivated or archived account ended the user's sessions inside its read
  transaction: of parallel requests one answered 401 and the others 500 on MariaDB (1020), and two refreshes of two
  sessions of such a user could deadlock. The end is now a write of its own after the shared user lock (one
  conditional update, no read before it; a refresh rolls its token claim back first): every request answers 401
  `account_deactivated` / `account_deleted`, one `force_logout` audit row. The flags are checked again on the locked
  user row: an account reactivated since the request read it ends nothing and the request (a refresh: once more)
  goes on as for an active user. (Since Audit log: the row is event `session.end`.)
- `POST /auth/login` checked the account and stored the session in two transactions: a deactivation, an archive or a
  revocation of the login certificate committed in between left a 200 with tokens and a live session of a
  deactivated account. The session is now stored after a shared lock on the user row and a check of the committed
  account and certificate: 401 `account_deactivated`, `account_deleted`, `certificate_revoked` or
  `certificate_not_recognized`, as the login already declares. No new problem code.
- `POST /observations/` committed the observation and wrote its audit row in a second transaction: a failure there
  (on MariaDB 1020 from the audit row's foreign key check, a lock wait timeout) answered 500 for a stored observation,
  so a retry created it twice. The audit row is now written in the same transaction: a 500 stores nothing. The
  merged write can still answer 500 (1020 on the actor's `users` row through the audit row's foreign key), but now
  before anything is stored, so a retry is safe.
- `PUT /observations/{id}`, `POST /observations/{id}/archive` / `restore`, `POST /observations/{id}/frequencies`,
  `PUT /observations/{id}/frequencies/{frequency_id}` and `POST .../frequencies/{frequency_id}/archive` / `restore` committed the change and wrote the audit row in a
  second transaction: a failure there (on MariaDB 1020 from the audit row's foreign key check after the update's
  refresh, a lock wait timeout) answered 500 for a stored change with no audit row, and a client retrying the 500 of
  the band create added a second band. Change and audit row are one commit now: a 500 stores nothing. The merged write
  can still answer 500 (1020 on the actor's `users` row through the audit row's foreign key), but now before anything
  is stored, so a retry is safe. No contract change.
- `POST /auth/login`: the certificate is read again after the user lock as committed, not from the copy the request's
  session still held from the authentication: a revocation committed just before the lock answers 401
  `certificate_revoked` instead of a session bound to a revoked certificate.
- `POST /auth/refresh` that met an account deactivated at its token claim twice, and active again at the end of the
  second attempt, answered 401 `account_deactivated` for an active account. It now answers 401 `session_expired`
  (declared); `account_deactivated` / `account_deleted` stay for an account that is inactive or archived as committed.
- Renaming without a move: `PATCH /corps/{id}`, `PATCH /scope-groups/{id}` (no new `parent_id`) and
  `PATCH /brigades/{id}` (no new `corps_id`) with a `name` check `scope_group.view` at the parent (the root for a corps
  or a root group) next to `scope_group.update`, before the name check: a caller with update at the parent and view only
  at the unit got 409 `scope_group_name_taken` for names it could not see. It now gets 403
  `permission_required_for_action` (`update_corps` / `update_scope_group` / `update_brigade`, missing
  `scope_group.view`). A change that leaves the name alone needs no view at the parent. No new problem code; the three
  operation descriptions in `api-contract/v1/openapi.json` say it.

## Unit history fill (2026-10-20, branch feat/unit-history-fill)

### Added

- `python -m app.backend.cli.units fill-history [--dry-run]`: gives every observation (archived ones included) that has
  no saved unit at all one row for every unit its post is in at the run, with the observation's `created_at`. An
  observation that has any row (corps only, brigade only, or both) is recorded history and is left as it is. Per post,
  in chunks of 1000 observations, safe while the API runs, idempotent; a post with nothing to fill is not locked; one
  audit row per run that wrote anything (`fill_history`, resource `observation_units`). Database content only: new
  `observation_units` rows, no schema, API or contract change, no migration. Old observations now appear in
  `placement=recorded` filters, reports and the corps / brigade `observation-stats`; `placement=current` is
  unchanged. See DEPLOYMENT.md.

### Fixed

- `PATCH /brigades/{brigade_id}` with `corps_id` answered 500 for a brigade sitting directly under the root (a state the
  server now refuses to start with): the post rights of the move are now checked at the root, 403 `permission_required_for_action`
  (action `move_brigade`) without them, 200 with them.

## Corps follow-ups (2026-10-20, branch fix/corps-followups)

### Fixed

- Ending a user's sessions (`POST /users/{user_id}/sessions/end`, deactivation, archive, a new user type) or revoking
  a certificate while the user was active could answer 500 on MariaDB (error 1020 on `user_sessions`): a session
  touch now shares the user row lock those writes take first, so it waits for them and finds the session ended.
  `POST /auth/refresh`, the end of a session bound to a certificate that is no longer active and the recording of
  an expired session's end take the same shared lock first: no 500 (1020) or deadlock against such an end; a refresh
  that waited for it answers 401 `session_expired`.

### Changed

- `POST /observations/report` has at most `settings.reports.max_rows` band rows (20000 by default,
  `MYSETTINGS_REPORTS__MAX_ROWS`); a larger result answers 422 `report_too_large` (param `max_rows`): narrow the
  filters. New problem code: add its message to the web localization. The workbook styles are built once per report
  (about 2 times faster), the unit labels are read only for `all_fields`, and a corps or brigade in the filter rows is
  named only where `scope_group.view` or both `observation.view` and `export.create` cover it (before: either of
  `scope_group.view` and `observation.view`).
- Observation times in request bodies (`observed_at` of create and update, `disappeared_at` of mark-disappeared) lie
  between 2000-01-01 and now + 1 day, else 422 `time_out_of_range` (params `earliest`, `latest`). Query filters take
  any date, rows already stored are not touched, and an update without `observed_at` keeps working for them.
  New field code `time_out_of_range`: add its message to the web localization.
- `GET /corps/{corps_id}/observation-stats`, `GET /brigades/{brigade_id}/observation-stats` also answer for a unit
  that has a post under it now where the caller holds `observation.view` (before: 404 unless `scope_group.view` or
  `observation.view` covered the unit itself). A brigade's commander counts its corps and the viewer of one post its
  brigade, each over the posts they see; a unit with no such post and no covering grant still answers 404. Documented:
  an archived unit keeps answering its history. With `placement=current` the query has one `post_id` list.
- Unit management is scoped: `scope_group.create`, `scope_group.update` and `scope_group.archive` are no longer
  system permissions (`PermissionLevel` `scoped`, `RoleResponse.level` follows) and the `post_admin` type may hold
  them (ceiling; not in its base role). A write on a corps, brigade or plain group needs its permission covering the
  group's parent (the root for a corps or a root plain group), a move covering the old and the new parent: a holder
  at a corps creates, renames, moves, archives and restores the brigades of that corps, never the corps itself; a
  holder at a brigade manages nothing of the structure. Before, update, archive and restore checked the group's own
  node and `PATCH /corps/{corps_id}`, `PATCH /scope-groups/{group_id}`, `POST /scope-groups/` and
  `/scope-groups/{group_id}/archive|restore` checked no node at all. What an administrator gains: roles with these
  permissions can be assigned at a corps or a group (before 409 `role_requires_root_scope`). Existing assignments at
  the root behave exactly as before (the root is the parent of every top group and covers every other). A role
  that held these permissions with no other system permission is now a scoped role. Newly declared on
  `POST /scope-groups/`, `POST /scope-groups/{group_id}/archive|restore` and `PATCH /corps/{corps_id}`: 403
  `permission_required_for_action` (new actions `update_corps`,
  `update_brigade`, `create_scope_group`, `update_scope_group`, `archive_scope_group`, `restore_scope_group`; the
  existing action names are kept). No migration: permission levels are computed from code.
  `include_deleted` on `GET /corps/`, `GET /brigades/`, `GET /corps/{corps_id}/brigades` and `GET /scope-groups/`
  still needs `scope_group.archive` held somewhere (403 otherwise), and now lists an archived group only where
  `scope_group.archive` is in effect (the group lies in a subtree where it is held), as posts do; live groups are
  listed as before. A holder at the root sees every archived group, as before.
- Descriptions only (no behaviour change): the `observed_at` and `disappeared_at` fields of the observation request
  bodies state their bounds, `PATCH /corps/{corps_id}` names its action `update_corps`, and API.md names the parent
  rule of `permission_required_for_action`. The report cost in DEPLOYMENT.md is the measured end-to-end figure (about
  0.45 ms per band row).
- `POST /corps/{corps_id}/archive`, `POST /brigades/{brigade_id}/archive` without `cascade` no longer need `post.update`
  and `post.view` (at the unit and at its parent) for a unit that has no active post under it now: there is nothing to
  move, `scope_group.archive` at the parent is enough. A unit with an active post needs them as before.

## Bug hunt fixes (2026-10-20, branch fix/corps-bughunt)

### Fixed

- Parallel requests of one login session right after the activity touch interval (a page loading several lists
  after a minute idle) answered 500 for most of them on MariaDB (error 1020 on `user_sessions`; live: 14 of 32).
  The touch is now a write of its own with one conditional UPDATE; every request answers 200.
- Observation create during an archive with cascade of its brigade or corps answered 500 (1020; live: 28 of 104).
  The create now shares a lock on its post first and answers 409 `post_archived` once the post is archived.
- `POST /observations/report` answered 500 for every caller whose scope included an observation stored with a date
  at the edge of the calendar (`observed_at` 9999-12-31 is accepted); such a value is now shown in UTC.

### Changed

- Archive of a corps or brigade and moves of brigades and groups also need `post.view` where they change posts
  (cascade: covering the unit; detach and moves: the unit or group and the destination), as every write route
  needs the view permission next to the write one. A missing one answers 403 `permission_required_for_action`.
- The answer of a brigade move counts the brigade's posts after the move.

## Corps and brigades, stage 2: reporting (2026-10-20)

The contract changes: rewrite the generated types (`openapi-typescript`). API.md, "Corps and brigades".

### Added

- Observations and media (lists and search) filter by `corps_id` / `brigade_id` with `placement`: `recorded` (the
  default: the unit stored when the observation was created) or `current` (the unit its post is in now; archived
  posts left out). Both read today's data: `placement` is not a time filter, the period stays `observed_at_*` /
  `created_at_*`. New enum `UnitPlacement`.
- `POST /observations/report`: `corps_ids`, `brigade_ids` (any of the ids of a kind, every kind given) and
  `placement`; `all_fields` gets the columns "Корпус" and "Бригада" after "Пост" (as the placement says); the filter
  rows name the units and the placement. A unit archived today is marked " (архівовано)" in the report.
- `GET /corps/{corps_id}/observation-stats`, `GET /brigades/{brigade_id}/observation-stats`: the post counters
  (`UnitObservationStatsResponse`: `unit_id`, `placement` and the figures of `PostObservationStatsResponse`) over the
  posts where `observation.view` is in effect; an archived unit keeps its history.

### Changed

- `PostObservationStatsResponse` lists `post_id` after the figures in the schema (the same fields; key order only).

## Corps and brigades, stage 1 (2026-10-20)

An organisational level above posts: corps > brigade > post, the brigade optional, posts outside any corps allowed.
Corps and brigades are scope groups with a kind, so roles given at them cover everything below (no new
permissions). Migration 027. The contract changes: rewrite the generated types (`openapi-typescript`). API.md,
"Corps and brigades".

### Added

- `/corps` and `/brigades`: list (filters, paging, sort), create (201), get, update, archive (`?cascade=`), restore,
  `GET /corps/{id}/brigades`, `GET /corps/{id}/posts`, `GET /brigades/{id}/posts`. A brigade moves to another corps
  with `PATCH /brigades/{id}` (`corps_id`), its posts along.
- Archive of a corps or brigade: without cascade its posts move one level up (a brigade's into its corps, a corps'
  under the root) and a corps with an active brigade answers 409 `corps_has_brigades`; with `cascade=true` the
  brigades and posts below are archived too. Restore brings back the node only.
- `PostResponse.corps`, `.brigade` (`{id, name}` or null): where the post sits now. Posts and users (list and search)
  filter by `corps_id` / `brigade_id` (users by their home post).
- `ObservationWithMedia.corps`, `.brigade`: where the post was when the observation was created (recorded at every
  create from now on in the new table `observation_units`), with today's names.
- `ScopeGroupResponse.kind`, `ScopeTreeGroup.kind` (`group`, `corps`, `brigade`); `GET /scope-groups/?kind=`.
- Problem codes `scope_group_parent_not_allowed` (409, params `group_kind`, `parent_kind`) and `corps_has_brigades`
  (409).

### Changed

- Where a group may sit depends on its kind on every route: a plain group never goes into a corps or brigade, a
  corps stays under the root, a brigade in a corps (`POST`/`PATCH /scope-groups/...` and restore answer 409
  `scope_group_parent_not_allowed`).
- Post create, move and restore lock the group(s) before the post (groups top down, then posts), so an archive of a
  unit and a post write never leave an active post inside an archived unit.

## Filter values (2026-10-19)

Found by the live filter test (388 checks over every list and search). The contract changes: rewrite the
generated types (`openapi-typescript`); the new enums `ObservationStatus`, `ConfidenceLevel` and `MediaType` list
the accepted values.

### Changed

- Every list and search answers 422 `validation_error` (item code `extra_forbidden`, `parameter` = the name) for a
  query parameter it does not know. A misspelt filter (`comment_contain=`) used to return the unfiltered list.
  Web client: regenerate the types and run `npm run api:check` before deploying this version; a list request that
  still sends an old filter name or an extra parameter (`_=` cache busting) fails there or answers 422
  (WEB_TOOLING.md, section 4).
- `status`, `status_in`, `confidence_level` (observations) and `media_type` (media, media formats) accept only their
  values (item code `enum`); `status=bogus` used to return an empty page. The same holds for `statuses` and
  `confidence_level` of `POST /observations/report`, whose body now also refuses unknown fields.
- Observations: `last_n_days` together with `observed_at_from` or `observed_at_to` answers 422
  `date_filters_conflict` (on `last_n_days`); the observed_at bounds used to be dropped silently.

### Fixed

- Media `file_extension=png` found nothing (files keep `.png`); `png`, `.png` and `PNG` all match now.

## Stream authorization cache (2026-10-19)

### Changed

- `GET /media/{id}/stream`: nginx asks the API once per 30 seconds for each token, client certificate and media
  (`auth_request`, cached) and serves every `Range` request in between itself; a refusal is still the API's
  problem. Seeking no longer waits for the API (under the video stress test every Range request did). Access taken
  away (logout, revoked session or certificate, removed permission, archived media) stops a stream within about 30 s
  instead of at the next request, and `If-None-Match` on `/stream` answers `200`, never `304`. `/download` is
  unchanged. API.md, "Video and audio in a player".

### Added

- `api-contract/web-kit`: a starter service worker (`public/stream-sw.js`) and its page side
  (`src/api/streamWorker.ts`) that give `<video>` / `<audio>` elements the Bearer token (WEB_TOOLING.md, section 10).

### Deployment

- Create `/var/cache/nginx/stream_auth` owned by the nginx user (DEPLOYMENT.md) before installing the new
  `nginx-http.conf` and `nginx-app.conf`; an nginx reload is enough, the API does not change.

## Hot rows and crash behaviour (2026-10-19)

### Fixed

- Parallel requests of one user answered 500 on MariaDB 11.6+ (error 1020) and two logins of one user at once could
  deadlock (1213): every login wrote `users.last_login_at` and every observation create wrote
  `users.last_record_created_at`, so the user's other requests met a changed users row. Measured under the video
  stress test: 7 of 8 parallel observation creates of one user answered 500. No request writes the users row on a
  hot path any more.
- Two uploads with the same file name in the same second: the second answered 500 (the temporary `stored_filename`
  came from the name and the clock). It is random now.
- Upload complete answered 500 (1 of 8 under the video stress test) when the media worker claimed the poster of the
  new video while the request probed it: the request locks the media row after probing and writes the committed
  copy.
- While the API was down (restart, crash) nginx answered 404 instead of 502 / 504: `error_page` pointed at a
  `50x.html` the Ubuntu package does not have. The block is gone; nginx's own errors keep their status, which is
  all a client reads from them (API.md, "Errors").

### Changed (database, API)

- Migration 026 drops `users.last_login_at` and `users.last_record_created_at`. `last_login_at` in user responses,
  its sort and its `last_login_from` / `last_login_to` filters stay: the value is now the start of the user's latest
  login session (ended ones included). A user whose sessions were removed shows no last login. The downgrade adds
  both columns back and fills `last_login_at` from the sessions.

## Concurrent writes (2026-10-19)

### Fixed

- Two requests changing the same row at once: the one that lost answered 500 `internal_error` on MariaDB 11.6+
  (error 1020 "Record has changed since last read", `innodb_snapshot_isolation`, the server default): archive,
  restore and update of posts, scope groups, tags, categories, signal types, roles, users, media files, media formats
  and observations, mark disappeared, frequency bands, assignment removal, ending sessions, certificate revoke /
  export, role permission changes, the permanent role delete, upload chunk / complete / abort. Measured on the test
  server: 23 of 24 race scenarios answered 500 before, none after. Every write now locks its row as the first
  statement of its own transaction (`app/backend/utils/row_locks.py`, `lock_first`): the losing request waits for
  the winner and answers from its result like a request made after it (404 already archived, 409 not archived,
  409 already revoked, ...). The data was never wrong; MySQL 8 answered correctly before and does now.
- A user could be left with no assignment: two removals of a user's two assignments at once both succeeded (each
  saw the other still there). Every change of a user's assignments now locks the user first; the second removal
  answers 409 `last_assignment_required`. Writes that may take the admin role at the root from someone (assignment
  removal, user update, archive) lock that role first (`lock_administrators`), so the last active administrator
  stays when two administrators deactivate each other at once.

## Deployment fixes from the live test (2026-10-19)

### Changed

- `POST /auth/refresh`: a refresh token works once. The refresh that uses it retires it; the same token again answers
  401 `invalid_refresh_token` and the session goes on with the newest token (nothing is ended). Before, every
  refresh token of a live session worked until its own expiry, so a copy kept refreshing after the client had
  moved on. Two refreshes with the same token at once: one answers 200, the other `invalid_refresh_token`. Clients
  keep only the latest refresh token (API.md, "Session lifetime"); a client that lost the answer of a refresh logs
  in again. Only the description of the operation changed in `api-contract/v1/openapi.json`.
- Migration `025_session_refresh_jti`: column `user_sessions.refresh_jti` (VARCHAR 64, null), the jti of the one
  refresh token that may refresh the session, replaced by every refresh with a conditional UPDATE, the first
  statement of the refresh transaction (`auth/sessions.py`, `claim_refresh`). Sessions from before the upgrade
  have none: their first refresh sets it, so nobody is logged out. The downgrade drops the column.
- `POST /media-formats/create` of an archived `content_type` restores it only with `media_format.archive` as well,
  as `POST /media-formats/{id}/restore` requires; without it 403 `permission_denied` (`missing`:
  `media_format.archive`) and the row stays archived. Before, `media_format.create` alone restored it. Only the
  description of the operation changed in `api-contract/v1/openapi.json`.
- DEPLOYMENT.md: `chmod 755 /var/cache/nginx`. Created as `root 0700`, it kept the nginx workers out of
  `thumbs/`: every thumbnail answered 200 with an empty body (found on the test server).
- UPLOADS.md: a chunk may also be sent as `application/octet-stream` or without a `Content-Type` (as the API always
  accepted); the same bytes are stored once per observation (the existing `media_file_id` answers, with its first
  `original_filename`).

### Fixed

- `deploy/systemd/watch-web-crl.service`: `StartLimitIntervalSec=0`. Every revocation publishes the CRL and the path
  unit starts the reload once per publish; more than 5 publishes in 10 s (a burst of revocations) hit systemd's
  default start limit, the service failed with `start-limit-hit` and `watch-web-crl.path` failed with it and stopped
  watching for good. nginx never re-read the CRL again, so every certificate revoked afterwards kept passing nginx
  (the API still refused it: `certificate_revoked`, sessions ended). Upgrade: copy the unit to
  `/etc/systemd/system/`, `systemctl daemon-reload`, and `systemctl reset-failed watch-web-crl.service
  watch-web-crl.path && systemctl restart watch-web-crl.path` on a server where it already failed.
- `docker-compose.yml`: the api no longer pre-warms thumbnails (`MYSETTINGS_STORAGE__THUMBNAIL__PREWARM=false`,
  `PREWARM_BASE_URL` removed). It asked `http://127.0.0.1:80`, which `nginx.conf` only redirects to https, where a
  client certificate is required: every upload made a request that could only answer 301 and logged a warning.
  The first viewer of a thumbnail now waits for one render. `NGINX_HTTP_PORT` is gone from `.env.example` (it
  served only that URL).
- `docker-compose.yml`: `media-worker` starts once the api is healthy (`depends_on`, `service_healthy`). On a fresh
  database it started next to the api, before the migrations, and crashed on the missing `media_files` table until
  its restart policy caught up.
- `MYSETTINGS_HEALTH__ALLOWED_HOSTS` is read as a JSON list. `HealthConfig.allowed_hosts` had no parser for the
  string form, so the line `.env.example` ships stopped the api and the worker at startup (`list_type`). Every list
  setting now has a test that it reads its JSON form (`tests/infra/test_env_list_settings.py`).
- `python -m app.backend.cli.init_user` and `migrations_manager seed` close the database pool before the event loop
  ends: they finished their work, then printed a traceback `RuntimeError: Event loop is closed`.

## PKI client certificates

### Added

- Table `user_certificates` (migration `024_user_certificates`, model `UserCertificate`): one row per client
  certificate a user logs in with, several per user (a renewal may overlap). `source` (`issued`, `uploaded`,
  `legacy`, `configured`), `label` (the readable name), the plain values `subject_cn`, `serial` (lower-case hex),
  `not_before`, `not_after` (empty for `legacy` and `configured`, which have only hashes), the hashes the login
  matches (`fingerprint_hash`, unique; `cn_hash`, `cn_hash_scheme`, `serial_hash`), `ca_issued`, `revoked_at`,
  `revoked_by`, `revocation_reason`, `files_dir`, `export_count`, `last_exported_at`, `created_at`, `created_by`.
  The state (`active`, `expired`, `revoked`) is computed when a row is read, never stored. Table
  `certificate_authority_state` (one row, id 1: the number and dates of the last published CRL).
- Migration `024_user_certificates` turns the certificate of every user into a `legacy` row with the user's exact
  hashes and name hash scheme (`created_at` = the user's): every certificate from before the upgrade keeps logging
  in. Its downgrade gives `users` the columns back: the values of the user's `legacy` row exactly, otherwise the
  hashes of the newest active row; a user with none, or whose CN or serial hash another restored user holds (the
  columns are unique), gets the placeholder `unassigned:<user_id>`, which matches no certificate. A revoked `legacy`
  row is never restored (the older code knows no revocation and would let it log in again): its user gets the
  newest active row or the placeholder. The downgrade output names every such user and counts the certificates,
  revocations and exports it drops.
- `POST /users/`: optional `certificate_label`, the readable name of the certificate (1 to 64 characters after
  trimming, no control characters; field code `certificate_label_invalid`; default the CN cut to 64 characters).
- 401 `certificate_revoked` on `POST /auth/login`: the certificate is registered but revoked (the person asks for a
  new one).
- Session revoke cause `certificate_revoked`: a session bound to a certificate that is no longer an active row of
  its user (revoked or expired) ends on its next request or refresh, which answers 401 `token_certificate_mismatch`
  as before; the sessions of the user's other certificates stay.
- Settings `settings.pki` (`MYSETTINGS_PKI__*`): `ca_cert_path`, `signer_socket`, `store_dir`, `crl_path`,
  `extra_crl_paths`, `validity_days` (365), `max_validity_days` (730), `key_size` (2048), `p12_encryption`
  (`aes256` or `legacy`), `crl_days` (7). Out of range the API refuses to start: `key_size` 2048..4096, `crl_days`
  and `validity_days` at least 1, `validity_days` at most `max_validity_days`. An uploaded certificate signed by the
  client CA of `ca_cert_path` is `ca_issued` (it goes on the CRL when revoked).
- `python -m app.backend.cli.init_user`: the certificate path is optional; `--label` names the certificate (default
  its CN).
- `GET /certificates/authority` (any authenticated user): the client CA (`subject`, `not_after`, `fingerprint_sha256`,
  `certificate_pem`, to show or check it: clients never install it, only nginx trusts the CA) and the published CRL
  (`crl.this_update`, `crl.next_update`, `crl.revoked_count`); 503 `certificate_authority_not_configured` without PKI
  settings.
- `/health` has a `pki` part when `settings.pki` is configured (`status`, `ca_expires_in_days`,
  `crl_next_update_in_days` (the earliest of every CRL in the published file), `crl_stale`, `signer_available`);
  the overall status is `degraded` when it is (less than 2 days left, a CRL never published or stale, no signer).
- CRL publishing (`services/crl_publisher.py`): the API sends the revoked serials to the signer over its Unix
  socket and writes `crl_path` (the signed CRL, then the `extra_crl_paths` files) atomically; at API start when the
  file is missing or past half of its validity, and with `python -m app.backend.cli.pki crl`. The API refuses to
  start with a partial `settings.pki`, an unusable CA certificate, a folder it cannot write or an unparsable extra
  CRL. `python -m app.backend.cli.pki status` prints the CA, the CRL, the signer and the certificate counts.
- Permissions `certificate.view`, `certificate.create`, `certificate.revoke` (scoped) and `certificate.export`
  (system: only at the root). The built-in `admin` role holds all four; the base of `post_admin` gains view, create
  and revoke; no other type's ceiling allows them.
- Certificate routes of one user (tag `USERS`). Every one looks the user up as `GET /users/{user_id}` does (404
  `user_not_found`, 403 `user_self_only`, an archived user only with `user.archive` covering them), then needs
  `certificate.view` covering the user (403 `permission_denied`, the user themselves included); a change also needs
  its permission covering the user and every assignment of the user grantable by the caller (403
  `target_user_more_privileged`). Scope answers before existence and state.
  - `GET /users/{user_id}/certificates` (`certificate.view`): the user's certificates, filter `state`.
  - `POST /users/{user_id}/certificates` (`certificate.view` + `certificate.create`): issue, body `{label,
    validity_days?}` (default `settings.pki.validity_days`); 201 with `{certificate, p12_base64, password,
    filename}` and `Cache-Control: no-store`. The key is generated by the API, the certificate signed by the
    signer; the package is stored in `<store_dir>/<user_id>/<certificate_id>/`. An archived user answers 404
    `user_not_found`; 503 `certificate_authority_not_configured` without PKI, `certificate_authority_unavailable`
    when the signer does not answer (nothing is issued).
  - `POST /users/{user_id}/certificates/upload` (`certificate.view` + `certificate.create`): register a file,
    multipart `file` + `label`; 201 with the record (`uploaded`, `ca_issued` when signed by the client CA). The
    same certificate for any user answers 400 `certificate_taken`; `certificate_file_empty`,
    `certificate_file_too_large`, `certificate_invalid` as for `POST /users/`. Works without PKI.
  - `GET /users/{user_id}/certificates/{certificate_id}` (`certificate.view`): one certificate; another user's id
    answers 404 `certificate_not_found`.
  - `POST /users/{user_id}/certificates/{certificate_id}/export` (`certificate.view` + `certificate.export`): the
    stored package again (same `.p12` and password), `Cache-Control: no-store`; counts `export_count` and sets
    `last_exported_at`. 409 `certificate_not_exportable` (not issued here), 409 `certificate_not_active` (revoked
    or expired), 410 `certificate_files_missing` (folder removed), 503 `certificate_authority_not_configured`.
  - `POST /users/{user_id}/certificates/{certificate_id}/revoke` (`certificate.view` + `certificate.revoke`; optional
    body `{"reason": "unspecified" | "key_compromise" | "affiliation_changed" | "superseded" |
    "cessation_of_operation"}`): revoking is final. Sets `revoked_at`, `revoked_by`, `revocation_reason` and ends the
    live sessions bound to that certificate in the same transaction (revoke cause `certificate_revoked`: that device's
    next request answers 401 `session_expired`; the user's other devices keep working, a later login with it answers
    401 `certificate_revoked`). A certificate this server
    issued is then published on the CRL; when that publication fails (the signing service does not answer or
    refuses, an extra CRL file is missing or does not parse, the CRL file cannot be written) the answer is still 200
    and the next publication lists it (`GET /health` reports a stale CRL). 409 `certificate_already_revoked`.
- `GET /certificates/` (`certificate.view`, tag `CERTIFICATES`): the certificates of non-archived users whose home
  post is where both `certificate.view` and `user.view` are in effect (users without a home post: both at the
  root); filters `state`, `source`, `user_id`, `post_id` (403 where the two are not in effect), `expires_within_days`
  (0..3650: not yet expired and expiring within the days); sort `id`, `label`, `not_after`, `created_at`; `page`,
  `page_size`.
- A certificate record (`CertificateResponse`) carries every column of `user_certificates` but the hashes and
  `files_dir`, plus `state` and `has_package`.
- Problems `certificate_not_found` (404), `certificate_authority_not_configured` (503),
  `certificate_authority_unavailable` (503), `certificate_not_active` (409),
  `certificate_not_exportable` (409), `certificate_files_missing` (410), `certificate_already_revoked` (409); field code `validity_days_too_long`
  (param `max_days`: the limit is `settings.pki.max_validity_days`).
- Audit rows `resource_type` `user_certificate`, actions `issue`, `upload`, `export`, `revoke` (also `reason`, `sessions_ended`): label, serial,
  `sha256_fingerprint`, `not_after` (never a key, a `.p12` or a password; `export` also `export_count`). A `revoke`
  row has `sha256_fingerprint` only when the certificate file is stored (issued here) and `not_after` only when the
  row has one: left out for a `legacy` or `configured` row, never made up. (Since Audit log: `params` carry `export_count` / `session_count` instead of `sessions_ended`.)
- `python -m app.backend.cli.pki issue --username U --label L [--days N] --out DIR`: issues for an existing user
  exactly like the API (folder, audit row with `via: cli`, `created_by` null) and writes `<label>.p12` and
  `password.txt` into `DIR` (a new or empty directory).
- The signing service `pki-signer` (`python -m app.backend.signer serve`): the only holder of the client CA key,
  without any network, answering on a Unix socket; `init` creates the client CA, `sign-crl` signs a CRL for another
  CA (the existing root) offline (written to a temporary file renamed over `--out`). The published CRL file is the
  client CA's CRL followed by the CRLs parsed from every `extra_crl_paths` file, written again as PEM; when one is
  missing or does not parse nothing is published and the previous file stays. A publication at start that fails
  (the signer does not answer or refuses, the file cannot be written) is logged and the API starts.
  Deployment: the compose override `docker-compose.pki.yml` (enabled with
  `COMPOSE_FILE` in `.env`, `PKI_DIR`, `PKI_SIGNER_UID`, `PKI_SOCKET_GID`: the socket, 0660, belongs to a group of
  its own that only the api joins), `signer.env.example`, `deploy/systemd/watch-web-crl.*` (nginx reloads when the
  CRL file changes; verified in a systemd container, to be confirmed once on the host, PKI.md section 7) and
  `watch-web-crl-refresh.*` (daily CRL), `deploy/pki/remove-old-root.cmd` (only a 40-hex thumbprint);
  `PKI_DIR/issued/` is 0770 root:`PKI_SOCKET_GID`, out of reach of host accounts such as the nginx user;
  `nginx.conf` trusts the bundle `PKI_DIR/ca/nginx-client-cas.pem`, reads `PKI_DIR/crl/nginx.crl` and verifies depth
  1. The guide is `PKI.md`; the order of the upgrade is in DEPLOYMENT.md.

### Changed

- `GET /auth/me` has `certificate`: `id`, `label`, `not_after`, `state` of the certificate the session was opened
  with; null for a session bound to none (development login).
- The login matches the three hashes against `user_certificates` (`legacy` rows exactly as the `users` columns
  did). A revoked certificate answers `certificate_revoked`, an expired one `certificate_not_recognized`, then the
  account checks follow as before.
- `POST /users/`: `certificate` is optional (the form stays multipart); without one the user exists but cannot log
  in until a certificate is issued or uploaded. The file becomes an `uploaded` row; an expired file is accepted. Only
  the certificate itself (its fingerprint) is unique: the same certificate registered for any user answers 400
  `certificate_taken`, whose title is now "Certificate already registered"; two certificates may carry the same name
  or serial. The audit row `create` of a user has `certificate_id`.
- The development seed writes the admin's configured (or generated) certificate hashes as a `configured` row.

### Removed

- Columns `users.pki_certificate_cn_hash`, `pki_certificate_cn_hash_scheme`, `pki_certificate_serial_hash`,
  `pki_certificate_fingerprint_hash` and their unique indexes (the hashes live in `user_certificates`).
- `PATCH /users/{user_id}`: the `certificate` form field (now ignored like any unknown field) and the problems
  `certificate_file_empty`, `certificate_invalid`, `certificate_taken` and `certificate_file_too_large` of that
  operation. Replacing a certificate is issuing or uploading a new one and revoking the old one. The session revoke
  cause `certificate_changed` is no longer written (it stays in the enum for existing rows), and the audit rows
  `update` of a user no longer have `certificate_replaced`.

### Migration guide for the web client

Regenerate the types from `api-contract/v1/openapi.json`; API.md, "Client certificates", describes the flow.

- `PATCH /users/{user_id}` no longer takes `certificate`: the user edit form loses its certificate field. Replacing a
  certificate is issuing or uploading a new one and revoking the old one.
- `POST /users/`: the certificate file is optional (the form stays multipart), next to the optional
  `certificate_label`; a user created without one cannot log in until a certificate is issued or uploaded.
- New pages or dialogs: the certificates of a user (`GET`, `POST /users/{user_id}/certificates`, `.../upload`,
  `.../{certificate_id}`, `.../revoke`, `.../export`), the certificates across users with `expires_within_days` for
  renewals (`GET /certificates/`), and the authority (`GET /certificates/authority`). Issue and export answer the
  `.p12` as base64 with its password, once (`Cache-Control: no-store`): save the file, show the password, keep
  neither.
- `GET /auth/me` has `certificate` (`id`, `label`, `not_after`, `state`): warn before it expires.
- After a revocation the revoked device's next request answers 401 `session_expired` (revoke cause
  `certificate_revoked`): log in again with another certificate. `token_certificate_mismatch` now also means the
  session's certificate stopped being active (it expired).
- New translations: `certificate_revoked`, `certificate_label_invalid` and the revoke cause `certificate_revoked`; the
  text of `certificate_taken` reads "Certificate already registered". The certificate pages add
  `certificate_not_found`, `certificate_authority_not_configured`, `certificate_authority_unavailable`,
  `certificate_already_revoked`, `certificate_not_active`, `certificate_not_exportable`, `certificate_files_missing`
  and `validity_days_too_long` (param `max_days`), and the permission names `certificate.*`.

### Migration guide for operators

- Migration `024_user_certificates` runs at the first start: every user's certificate becomes a `legacy` row with the
  same hashes, so every certificate from before the upgrade keeps logging in. Upgrade and downgrade were checked live
  on MySQL 8.0 and MariaDB 11.8 (the legacy rows equal the old columns; after a downgrade the `users` rows equal the
  snapshot taken before the upgrade). The downgrade and what it loses: DEPLOYMENT.md, "Upgrading to PKI client
  certificates".
- PKI is optional and off until configured: without `docker-compose.pki.yml` the API runs as before plus the
  certificate list (issue and export answer 503 `certificate_authority_not_configured`; upload and revoke work).
- The order of the steps (server certificate, deploy, `PKI_DIR` and the signer, nginx, systemd, the existing root on
  the clients, new certificates): DEPLOYMENT.md, "Upgrading to PKI client certificates"; every step in `PKI.md`.
- `MYSETTINGS_ADMIN__PKI_CERTIFICATE_*` only serve the development seed; the first administrator on a server gets a
  certificate from `python -m app.backend.cli.pki issue` (PKI.md, section 3).

## Authorization v2

### Added

- Scope groups: nested groups of posts (migration `021_scope_groups`, table `scope_groups`, column `posts.group_id`).
  `GET/POST /scope-groups/`, `GET /scope-groups/tree`, `GET/PATCH /scope-groups/{group_id}`,
  `POST /scope-groups/{group_id}/archive` and `/restore`. Names are unique within a parent (archived groups included),
  groups nest at most 6 levels deep, a group cannot move into its own subtree, only an empty group can be archived.
  Errors: `scope_group_not_found`, `scope_group_not_archived`, `scope_group_not_empty`, `scope_group_cycle`,
  `scope_group_depth_exceeded` (`max_depth`), `scope_group_name_taken`.
- Permissions `scope_group.view`, `scope_group.create`, `scope_group.update`, `scope_group.archive`.
- `group_id` on `PostCreate`, `PostUpdate` and `PostResponse` (null: directly under the root); an unknown or archived
  group answers 404 `scope_group_not_found`.
- User types and built-in roles (migration `022_builtin_roles`, column `roles.builtin_key`, unique): one code-owned role
  per type (`viewer`, `operator`, `senior_operator`, `analyst`, `post_admin`, `admin`), created and restored at every
  start with exactly the base permissions of its type. A custom role already named like one of these keys (except
  `admin`) is renamed to `<key>_custom` by the migration.
- `GET /user-types/`: the catalog (`key`, `display_name`, `description`, `base_role`, `base_permissions`,
  `allowed_permissions` = the ceiling of the type). Nothing authorizes by type yet.
- Permission levels: `level` (`system` or `scoped`) on `RoleResponse` (system when the role holds a system permission)
  and on `PermissionResponse`. `RoleResponse` also has `is_builtin` and `builtin_key`; the role list and
  `/search/roles` take `is_builtin`.
- `POST /roles/{role_id}/clone` (`role.view` + `role.create`): a custom copy of a role with its permissions
  (403 `grant_exceeds_own_permissions` when the caller lacks one); audit `create` with `cloned_from`.
- Permission `media.monitor` (system level): `GET /media/statistics`, `GET /media/posters/status` and
  `POST /media/posters/reconcile`.
- Role assignments (migration `023_authorization_v2`, table `role_assignments`): a user holds a role at one node of
  the scope tree, the root, a scope group or a post (`scope_group_id`, `scope_post_id`: both null at the root, never
  both set; `scope_key` `root` / `g:<id>` / `p:<id>`, unique per user and role; `created_at`, `created_by`). They are
  the only source of access: an assignment applies to its node and everything below it, archived roles grant
  nothing. The home post (`users.post_id`) is membership only (who manages the user).
- `users.user_type` (NOT NULL): one of the types of `GET /user-types/`.
- Migration `023_authorization_v2` converts every user with the frozen conversion of spec section 8
  (`app/backend/migrations/support/authz_v2.py`): the inferred `user_type`, assignments at the root and at the posts
  of the home post and the access rows (derived roles `<role>_system`, `<role>_posts`, `<role>_view` where a role's
  permissions split), permissions that did nothing left out. One audit row per user (`action` `migrate`,
  `resource_type` `user`, `details`: type, roles and posts before, assignments after, dropped permissions,
  differences). `user_roles` and `user_post_access` are kept as `user_roles_v1` and `user_post_access_v1`; what the
  conversion removed and created is recorded in `authz_v2_migration_log`, so the downgrade restores the legacy rows,
  the removed permissions and their grants exactly and removes the derived roles. A permission the conversion needs
  and the database lacks (`media.monitor` before the first start of this version) is inserted by it. The log's
  `converted` row, written with the converted rows, marks the data as converted: a rerun after an interrupted upgrade
  (MySQL commits the conversion with the first table rename) never converts again and finishes the renames.
- Exact downgrade to 020 also after the new version has started (seeding ran). `022_builtin_roles` records in a
  table of its own, `builtin_roles_migration_log` (`kind`, `ref_id`, JSON `data`), every rename to `<key>_custom`,
  the texts of the `admin` role it marks and the display texts of every permission; its downgrade deletes the
  built-in roles seeding created (all but `admin`, which existed before on an upgraded database) with their grants, gives every renamed role
  its old name back, restores the texts seeding refreshed, deletes `media.monitor` with its grants and drops the
  column and the log. A built-in role a legacy `user_roles` row refers to is kept, and a role whose old name another
  role holds keeps `<key>_custom`; the output says so. `021_scope_groups`'s downgrade deletes `scope_group.*` with
  their grants. A downgrade and upgrade again no longer leave `<key>_custom` copies of the built-in roles behind.
  Names compare without case, as `roles.name` does on MySQL and MariaDB: a legacy "Viewer" is renamed too (the log
  keeps the stored name and the downgrade gives it back), and the suffix is chosen so that no name differs from a
  taken one only by case (before, "operator" next to "Operator_custom" made the rename fail with a duplicate key).
  Changes made through the API after the upgrade are not undone by a downgrade (DEPLOYMENT.md).
- `python -m app.backend.cli.authz_report [--json] [--url URL]`: dry run of the conversion on a database at
  `022_builtin_roles` (run it on a copy of production before the upgrade; read-only): the plan of every user, as the
  migration's audit rows will record it, and the derived roles. A database at 023 or later answers
  `already converted`; one before 022 is refused (exit code 2). Its second line names the administrators after the
  conversion, the active, non-archived users who will hold the built-in `admin` role at the root (`root_admins` in
  `--json`), and a `WARNING` line follows when there are none (recovery: `cli/init_user` with `--user-type admin`,
  DEPLOYMENT.md).
- Role assignments API. `GET /users/{user_id}/assignments` (`user.view` covering the user, 403 `user_self_only`;
  an archived user only with `user.archive` covering them, 404 `user_not_found` otherwise): every assignment of the
  user by id, assignments of archived roles included, as `AssignmentResponse` (`id`, `role` {`id`, `name`,
  `display_name`, `is_builtin`, `is_deleted` (an archived role: the assignment grants nothing)}, `scope` {`kind` `root` / `group` / `post`, `id` (null at the root), `name` (the
  application name at the root)}, `created_at`).
  `POST /users/{user_id}/assignments` (`user.view` + `user.update`, 201, body `AssignmentCreate` {`role_id`,
  `scope`: {`kind`, `id`}}; `id` is required for `group` / `post` and refused for `root`: 422 field codes
  `scope_id_required`, `scope_id_not_allowed`). Checked in this order: `user.update` covering the user and every
  assignment of the user grantable by the caller (403 `target_user_more_privileged`); an archived user 404
  `user_not_found`; an unknown or archived role 404 `role_not_found`; `user.update` and every permission of the role
  held by the caller at the node (403 `grant_exceeds_own_permissions`, `missing` lists both: a group or post outside
  the caller's scope answers this whether it exists, is archived or is live, for a role without permissions too); an unknown or archived group or post 404 `scope_group_not_found` /
  `post_not_found`; a role holding a system permission below the root 409 `role_requires_root_scope`
  (`system_permissions`); a role above the ceiling of the user's type 409 `role_exceeds_user_type` (`user_type`,
  `excess_permissions`); the same role at the same node 409 `assignment_exists`.
  `DELETE /users/{user_id}/assignments/{assignment_id}` (`user.view` + `user.update`, 204): the same user checks,
  then an assignment that is not this user's 404 `assignment_not_found`, `user.update` and every permission of its
  role held by the caller at its node (403 `grant_exceeds_own_permissions`), the user's last assignment 409
  `last_assignment_required` (an assignment of a live role goes only while another one of a live role remains, as
  an assignment of an archived role grants nothing; one of an archived role while any other remains), and for the built-in `admin` role at the root 409 `cannot_remove_own_admin` (the
  caller's own) / `last_admin_required` (no active administrator would remain).
  Audit rows `create` / `delete` with `resource_type` `role_assignment`; the delete row keeps a full copy of the
  removed row (every column) in `old_values`.
- Problem types `assignment_not_found`, `assignment_exists`, `last_assignment_required`, `role_requires_root_scope`,
  `role_exceeds_user_type`; field codes `scope_id_required`, `scope_id_not_allowed`.
- Type change: `PATCH /users/{user_id}` takes `user_type` (form field). Every assignment of the old type's built-in
  role gets the new type's built-in role at the same node (same assignment id); at the root when the new role holds
  system permissions (`admin`), as the default assignment of a new user; when the user already holds the new role at
  that node the old row is removed (merged). A user without an assignment of the old built-in role keeps their
  assignments. Checked in this order, nothing changes on a refusal: `user.update` covering the user and every
  assignment of the user grantable by the caller (403 `target_user_more_privileged`); `user.update` and every
  permission of the new built-in role held by the caller at each node it lands on and at the node a new user of the
  type would get it (the home post; the root without one or for a system role), also when nothing is replaced: the bar
  of `POST /users/` (403 `grant_exceeds_own_permissions`); every assignment of the user, those of archived roles
  included, within the ceiling of the new type (409 `user_type_ceiling_exceeded` with `user_type` and `assignments`:
  [{`id`, `role` {`id`, `name`, `display_name`}, `scope` {`kind`, `id`, `name`}, `excess_permissions`}]); then the
  built-in `admin` role at the root stays with an active user and is not taken from oneself (409 `last_admin_required`
  / `cannot_remove_own_admin`). Every session of the user ends (new `SessionRevokeCause` `user_type_changed`), so the
  web client never shows the pages of the old type. The same type again changes nothing. A concurrent assignment of
  the new built-in role at the same node answers 409 `assignment_exists` (the unique index; before it answered 500),
  and a username or certificate taken concurrently answers `username_taken` / `certificate_taken` also with a type
  change in the request (before: 500). The audit row (`update`, `user`), written in the same transaction as the
  change, carries `replaced_assignments`: per replaced assignment `before` (every column) and `after` (every column)
  or `merged_into` (the id of the assignment it was merged into).
- `UserResponse.user_type`; `GET /users/` and `GET /search/users` filter by `user_type` (422 for an unknown type).
- Auth fields for pages and buttons: `/auth/me`, the login and the refresh response carry `user_type` (pages),
  `permissions` (held at some node: the menu), `assignments` (as `GET /users/{user_id}/assignments` lists them,
  assignments of archived roles included with `role.is_deleted`), `root_permissions` (held at the root: in effect at
  every post) and `post_permissions` (`{"7": [...]}`: per post the permissions that assignments at groups and posts
  put in effect there, for every post they reach; an assignment on an archived post stops applying there, a group's
  keep applying to its archived posts). The permissions in effect at a post are `root_permissions` plus its entry.
  `post_id` and these fields are always present (required in the schema).
- `POST /auth/check-permission` takes an optional `post_id` (positive integer): `allowed` when the permissions are in
  effect at that post (without it: held at some node, as before).
- Problem types `user_type_ceiling_exceeded` and `role_holders_exceed_user_type`. The `user_type` param of these
  and of `role_exceeds_user_type` (and of each entry of `users`) is typed as the `UserType` enum in the schemas.

### Changed

- Built-in roles are not renamable, not archivable, not deletable and their permissions are fixed (409). The four
  `admin_role_*` codes are renamed: `builtin_role_not_renamable`, `builtin_role_permissions_fixed`,
  `builtin_role_not_archivable`, `builtin_role_not_deletable` (one message each, now for every built-in role).
- `002_sync_schema` creates a table owned by a later revision first when the table it creates refers to it
  (`posts.group_id` -> `scope_groups`), so a fresh MySQL install gets the foreign key.
- Permission at the post. Every route requirement (`require(all=..., any=...)`, `POST /auth/check-permission`,
  `GET /auth/route-access`) and the `include_deleted` check now count a permission only when it is held at some node
  of the scope tree (the role assignments; migration 023 converts the roles, home posts and access rows). A
  permission that did nothing without `admin.true` (`post.create/update/archive`, `user.create/update/archive`, `role.*`, dictionary writes,
  `media.update`, `export.create`, `audit.view`, `scope_group.*`) no longer counts for a role without `admin.true`:
  such a user gets 403 `permission_denied` (with `missing`) instead of `admin_required`, and `include_deleted` with
  such an `X.archive` answers 403 `permission_required_for_action`. A user with no home post and no access rows holds
  no post-scoped permission (`post.view`, `observation.*`, `media.*`, `user.view`, ...): routes needing one answer
  403 `permission_denied` instead of `no_post_assigned` or an empty list. `no_post_assigned` now means: the
  permission is held, but applies at no post (for example it is held only at a scope group without posts).
- A permission whose only grants are on archived posts or at archived scope groups is held nowhere (spec section 5:
  such assignments do not apply): it is left out of `permissions` (`/auth/me`, the login and the refresh response),
  does not pass a route requirement (403 `permission_denied` with `missing`; before: `no_post_assigned`, or a list
  or statistics answered empty), `POST /auth/check-permission` and `GET /auth/route-access`, and does not count for
  role edits. A user whose only post is archived therefore also loses the reads without a post (dictionaries, media
  formats, roles) that the grants of that post gave. The assignments are kept and apply again when the post or the
  group is restored.
- The admin gate is removed from `POST /posts/`, `PUT /posts/{post_id}`, `POST /posts/{post_id}/archive` and
  `/restore` (403 `admin_required` is no longer declared there). Each checks its permission at the post:
  `post.update` / `post.archive` in effect at the post (403 `post_write_denied`, `no_post_assigned`); creating a post
  needs `post.create` at its group or above (at the root for a post without a group), moving one (`group_id`)
  `post.update` covering both the old and the new location (a grant on the post itself covers neither): otherwise
  403 `permission_required_for_action` (`action` `create_post` /
  `move_post`). Restoring an archived post needs `post.archive` inherited from a group or the root (a grant on the
  post itself stops applying while it is archived). Administrators keep all of this: `admin.true` with these
  permissions holds them at the root.
- Post records follow `post.view` (`GET /posts/`, `GET /search/posts`, `GET /posts/{post_id}`: 403
  `post_access_denied` now with `required` and `missing`), user records `user.view` (`GET /users/`,
  `GET /search/users`, `GET /users/{user_id}`); users without a home post are listed and shown only with `user.view`
  at the root. The caller is always in their own user list (before: only when their home post was in scope).
- Archived records: an archived post or user is shown only to a holder of `post.archive` / `user.archive` in effect
  at it (before: also to any `admin.true` holder), and `include_deleted` lists archived posts and users only where
  `X.archive` is in effect.
- `GET /posts/{post_id}/observation-stats` follows `observation.view` at the post (403 with `missing`
  `["observation.view"]`): an `admin.true` holder no longer counts posts outside their data scope; holders of the
  built-in `admin` role (or `post.access_all`) still count every post.
- `GET /statistics/` covers the posts where `statistics.view` is in effect (`admin.true` holders: every post, as
  before).
- `GET /media/uploads`: other users' sessions only at the posts where `media.manage_any` is in effect (`admin.true`
  no longer widens the list to every post); the caller's own sessions are always listed.
- The admin gate is removed from every route: a route requires only its listed permissions, held at some node (403
  `permission_denied` with `required` and `missing`). It was on the dictionary writes (`/categories`, `/signal-types`,
  `/tags`: create, update, archive, restore), the `/media-formats` writes, every `/roles` route and `GET /search/roles`,
  every `/scope-groups` route, the user writes (`POST /users/`, `PATCH /users/{user_id}`, post access, archive,
  restore, ending sessions), `GET /users/{user_id}/roles`, `/post-access` and `/sessions`, `POST /observations/report`,
  `GET /media/statistics`, `GET /media/posters/status`, `POST /media/posters/reconcile` and
  `POST /media/{media_id}/thumbnail/regenerate`. A permission that did nothing without `admin.true` is held nowhere,
  and `admin.true` alone passes no route. One route opens to users who could not call it before:
  `GET /users/{user_id}/sessions` needs `user.view` covering the user (before: administrators only, behind the gate),
  and `user.view` was live without `admin.true`, so a holder of `user.view` at a post now sees the sessions of that
  post's users. The new `GET /users/{user_id}/assignments` follows the same rule (the routes it replaces,
  `/users/{user_id}/roles` and `/post-access`, were administrators only).
- `POST /observations/report` needs `observation.view` + `export.create` and covers the posts where both are in effect
  (before: every readable post, behind the admin gate). A `post_ids` entry outside them answers 403
  (`post_access_denied`, or `post_write_denied` with `missing` `["export.create"]`). With `include_deleted`, archived
  bands and observations are included only where `observation.archive` is in effect.
- `GET /media/statistics` and `GET /media/posters/status` need `media.monitor` (before: `media.view` behind the admin
  gate; administrators who held `media.view` hold `media.monitor` at the root). `POST /media/posters/reconcile` acts
  on every post: it needs `media.view` + `media.update` + `media.monitor` (before: `media.view` + `media.update`
  behind the admin gate), so `media.update` held at a group or post is not enough.
- Observations and media follow the permission at the post. Lists and searches (`GET /observations/list-all`,
  `GET /search/observations`, `GET /media/`, `GET /search/media`) cover the posts where `observation.view` /
  `media.view` is in effect; with `include_deleted`, archived rows only where `observation.archive` / `media.archive`
  is in effect (before: archived rows of every readable post, read-only access rows included); the band list of one
  observation likewise. A change checks `X.view` at the post, then the permission of the change there: create
  `observation.create`; update, disappeared, band add and band update `observation.update`; archive, restore and the
  band archive / restore `observation.archive`; media archive / restore `media.archive`; thumbnail regenerate
  `media.update`; uploads and upload sessions `media.create` (before: write access to the post, which any of these
  permissions gave). 403 `post_access_denied` without `X.view` there, `post_write_denied` naming the permission
  otherwise; both now carry `required` and `missing`. Media info, download, stream, thumbnail, storyboard, share and
  the media of an observation check `media.view` at the post.
- `observation.manage_any` and `media.manage_any` apply at the posts where they are in effect (before: wherever the
  caller could write); another user's upload session needs `media.manage_any` at its post.
- Archiving or restoring an observation of an archived post needs `post.archive` in effect at the post (before:
  `admin.true` with `post.access_all`); everyone else gets 409 `post_archived`.
- `GET /users/{user_id}/sessions`, `/roles` and `/post-access` need `user.view` covering the user (the caller, or
  `user.view` in effect at the user's home post, at the root for a user without one), otherwise 403 `user_self_only`.
  The sessions of an archived user, like `GET /users/{user_id}`, only with `user.archive` covering them (404
  `user_not_found` otherwise).
- Regenerating the thumbnail of a media file without an observation needs `media.update` at the root (403
  `permission_required_for_action`).
- `POST /users/` takes a required `user_type` (form field) and gives the new user one assignment: the built-in role of
  the type at the home post, or at the root without a home post or when the role holds system permissions (`admin`).
  The caller needs `user.create` covering that node (403 `permission_required_for_action`, `action` `create_user`)
  and every permission of the role there (403 `grant_exceeds_own_permissions`). An unknown type answers 422
  (`#/user_type`, `enum`). The audit row records `user_type` and `assignments` instead of `role_ids`.
- Changing a user (`PATCH /users/{user_id}`, `POST /users/{user_id}/sessions/end` and
  `/sessions/{session_id}/end` with `user.update`; `POST /users/{user_id}/archive` and `/restore` with
  `user.archive`) needs that permission covering the user (their home post, the root for a user without one) and,
  for another user, every assignment of the user grantable by the caller at its node, assignments of archived roles
  included (they apply again when the role is restored); otherwise 403 `target_user_more_privileged` with `missing`.
  Moving the home post (`post_id`) needs `user.update` covering the new post too (403
  `permission_required_for_action`, `action` `move_user`); a move no longer touches access rows.
- Check order of `POST /users/` and of a move in `PATCH /users/{user_id}`: the scope checks answer before the post is
  looked up, so a `post_id` outside the caller's scope answers the same 403 `permission_required_for_action`
  whether the post is unknown, archived or live (before: 404 `post_not_found` / 409 `post_archived`, which told an
  outsider whether an id exists and whether it is archived). 404 and 409 now answer only for a post inside the
  caller's scope.
- The last administrator is an active, non-archived user holding the built-in `admin` role at the root:
  deactivating or archiving them answers 409 `last_admin_required`. Role edits can no longer take it away (the
  built-in role is immutable), so `PATCH /roles/{role_id}`, `POST /roles/{role_id}/archive` and
  `DELETE /roles/{role_id}/permissions/{permission_id}` no longer declare `last_admin_required` /
  `cannot_remove_own_admin`.
- `DELETE /roles/{role_id}` removes the role's assignments (the holders are read from `role_assignments`); the audit
  copy lists them under `assignments`, each with every column of the removed row (`id`, `user_id`, `role_id`,
  `scope_group_id`, `scope_post_id`, `scope_key`, `created_at`, `created_by`). It also removes the role's rows of `user_roles_v1` (the
  legacy holders 023 keeps, with their foreign key to `roles.id`, until a cleanup revision drops the table): on MySQL
  the permanent delete of an archived legacy role with such rows answered 500. The audit copy lists them under
  `user_roles_v1` with every column (empty without the table). Such a role and its legacy rows do not come back with
  a downgrade.
- `DELETE /roles/{role_id}` answers 409 `last_assignment_required` when an archived holder's only assignment is of
  the role (a restore would bring the user back without any assignment); nothing is removed. Give the user another
  assignment first. Answered after `role_has_active_users`.
- `/auth/me` and the login response: `permissions` are the permissions held at some node (see Added for the other
  auth fields).
- Role edits are bounded by the role's holders: permissions added by `PATCH /roles/{role_id}` (`permission_ids`) or
  `PUT /roles/{role_id}/permissions/{permission_id}` apply at once to every assignment of the role, those of archived
  users included (restoring a user gives the role back as it is). A system permission needs every assignment at the
  root (409 `role_requires_root_scope`, `system_permissions`), and the type of every holder must allow the added
  permissions (409 `role_holders_exceed_user_type`, `users`: [{`id`, `username`, `user_type`,
  `excess_permissions`}], each holder once, archived holders listed too); answered after the 403
  `grant_exceeds_own_permissions`, the role stays unchanged.
- Role edits are bounded by where the caller holds the permissions: a permission added to a role (`PATCH
  /roles/{role_id}` `permission_ids`, `PUT /roles/{role_id}/permissions/{permission_id}`) must be held by the caller
  at every node the role is assigned at, assignments of archived users included, and `POST /roles/{role_id}/restore`
  needs every permission of the role at each of these nodes (a role assigned nowhere: held at some node, as before).
  Before, a permission held at one post could be added to a role held at the root or at another group, which put it
  in effect there. 403 `grant_exceeds_own_permissions` (`missing`: the permissions lacking at any of these nodes),
  answered before the 409s, nothing changed. Removing permissions and archiving a role still need them held at some
  node. The descriptions of both edits in the OpenAPI document state the rule (they said archived holders did not
  count).
- `PATCH /users/{user_id}`: the check of the caller's reach (403 `target_user_more_privileged`) answers before the
  archived state of the user (404 `user_not_found`), so an outsider gets the same 403 for an archived and a live user.
  The same order now holds for `POST /users/{user_id}/archive`, `/sessions/end` and `/sessions/{session_id}/end`
  (404 `user_not_found` for an archived user only inside the caller's reach) and `POST /users/{user_id}/restore` (409
  `user_not_archived` only inside it); before, they answered the state first.
- `RoleResponse.builtin_key`, `is_builtin`, `level` and `PermissionResponse.level` are required in the schema (they
  were always present; openapi-typescript typed them as optional).
- The permission catalog no longer has `admin.true` and `post.access_all` (migration 023 removes the rows and their
  grants; `POST /auth/check-permission` with them answers 422 like any unknown permission).
- `cli/init_user`: `--user-type` (the base role of the type at the root) instead of `--role-ids`, `--list-types`
  instead of `--list-roles`. The development admin seeded at start is of type `admin` with the `admin` role at the
  root.
- Scope groups follow `scope_group.view` at its node. `GET /scope-groups/` lists the groups inside the subtrees where
  the caller holds it (every group with it at the root); `GET /scope-groups/{group_id}` answers 404
  `scope_group_not_found` for a group outside them, like an unknown id, and so do `PATCH`, `/archive` and `/restore`
  of such a group and a `parent_id` outside them on create or move. `GET /scope-groups/tree` shows the subtrees
  where the caller holds `scope_group.view`, with only the posts where `post.view` is in effect: its top level is
  the topmost groups the caller sees (the groups directly under the root with `scope_group.view` at the root) and,
  in `posts`, the posts directly under the root (with `scope_group.view` at the root) and the posts where it is held
  on the post itself. A post or group below an archived group is left out (a post restored while its group is
  archived was shown as a post of the root).
- `group_id` in the path of `GET` / `PATCH /scope-groups/{group_id}`, `/archive` and `/restore` is a positive
  integer (`minimum` 1 in the schema): 0 or a negative id answers 422 `validation_error` (`greater_than_equal`,
  `parameter` `group_id`) instead of 500 `internal_error`.
- Moving a scope group (`PATCH /scope-groups/{group_id}` with a `parent_id` other than the current one) takes every
  post below it along, so it also needs `post.update` covering the old and the new parent location (the group or
  above it, the root for a group directly under it), like a post move: otherwise 403
  `permission_required_for_action` (`action` `move_scope_group`, `permission` `post.update`), answered before the
  new parent's existence and the tree rules (cycle, depth, name), nothing moved. Before, `scope_group.update` alone
  moved posts into the reach of the caller's group assignments.
- `POST /posts/{post_id}/restore` of a post whose group is archived answers 404 `scope_group_not_found` (restore the
  group first), like a group restored under an archived parent; before, the post came back live inside an archived
  group. The post scope (403) and the post state (404, 409) answer first.
- `PATCH /users/{user_id}`: a deactivation answers only `last_admin_required` (deactivating oneself is refused with
  `cannot_deactivate_self` before); `cannot_remove_own_admin` is declared for the type change.
- Texts of the OpenAPI document that still described the admin gate: `include_deleted` of the post, user,
  observation and media lists (and the description of `GET /search/posts`) states the rule (`X.archive` held
  anywhere; archived rows only where it is in effect); `GET /roles/list-all-permissions` and `GET /roles/{role_id}`
  no longer say "admin only" / "administration area"; the title of `poster_failed` reads "Poster extraction failed;
  a holder of media.update can regenerate it" (the code and params are unchanged).

### Removed

- `is_admin`, `accessible_post_ids` and `roles` of `/auth/me` and the login and refresh responses, with the schema
  `RoleBriefResponse`: pages follow `user_type`, buttons `root_permissions` plus `post_permissions`, the roles are in
  `assignments`. Nothing in the API answers who is "the administrator" by a flag.
- 403 `admin_required`: the problem type and every declaration of it.
- The admin flag of a requirement: `required` in 403 bodies and in `GET /auth/route-access` entries is `{all, any}`;
  `POST /auth/check-permission` no longer takes `admin` and no longer answers `admin_required`.
- `GET /users/{user_id}/roles`, `GET /users/{user_id}/post-access` and `PUT` / `DELETE
  /users/{user_id}/post-access/{post_id}` (role assignments replace roles and access rows; their API follows), with
  the schemas `UserRoleResponse`, `UserPostAccessResponse` and `UserPostAccessUpsert`.
- `role_ids` of the user forms (`UserCreateForm`, `UserUpdateForm`) and its field code `role_ids_duplicate`.
- Problem types `post_access_home_post`, `post_access_not_found` and `role_archived_not_assignable`.
- Tables `user_roles` and `user_post_access` (kept as `*_v1` by migration 023 until a later cleanup revision).

### Migration guide for the web client

Regenerate the types from `api-contract/v1/openapi.json` (`WEB_TOOLING.md`); `tsc` then points at every use of a
removed field or code. What replaces each (API.md, "Authorization: pages, buttons, scope", has the details):

| Removed | Use instead |
|---------|-------------|
| `is_admin` (login, refresh, `/auth/me`) | Pages by `user_type` (the catalog: `GET /user-types/`), buttons by permissions: `permissions` (held at some node) for the menu, `root_permissions` + `post_permissions` at a post. The administration pages belong to the `admin` type; no flag says "administrator". |
| `accessible_post_ids` | `root_permissions` (in effect at every post) + `post_permissions` (`{"7": [...]}`): the permissions in effect at post 7 are `root_permissions` + `post_permissions["7"]`. Lists are already limited by the API; a post picker uses `GET /posts/` or `GET /scope-groups/tree`. |
| `roles` (auth responses, schema `RoleBriefResponse`) | `assignments`: each a role (`id`, `name`, `display_name`, `is_builtin`, `is_deleted`) at a node (`scope`: `kind` root / group / post, `id`, `name`). |
| `GET /users/{user_id}/roles` | `GET /users/{user_id}/assignments` |
| `GET /users/{user_id}/post-access`, `PUT` / `DELETE /users/{user_id}/post-access/{post_id}` | `GET` / `POST /users/{user_id}/assignments`, `DELETE /users/{user_id}/assignments/{assignment_id}`: a role at a post (or a group, or the root). A read-only access row is an assignment of a role holding only `*.view` permissions; the home post (`post_id`) grants nothing by itself. |
| `role_ids` in the user forms (`POST /users/`, `PATCH /users/{user_id}`) | `user_type` (required on create: the type's built-in role is assigned at the home post, at the root without one or for `admin`; on `PATCH` it changes the type), then the assignment routes for any other role. |
| `admin` in `POST /auth/check-permission`, the admin flag of `required` (403 bodies, `GET /auth/route-access`) | `post_id` in `check-permission` (in effect at that post); `required` is `{all, any}`. |
| 403 `admin_required` | 403 `permission_denied` (with `required` and `missing`). |
| `admin_role_not_renamable`, `admin_role_permissions_fixed`, `admin_role_not_archivable`, `admin_role_not_deletable` | `builtin_role_not_renamable`, `builtin_role_permissions_fixed`, `builtin_role_not_archivable`, `builtin_role_not_deletable` (every built-in role; clone one to edit it). |
| `post_access_home_post`, `post_access_not_found` | The assignment codes: `assignment_not_found`, `assignment_exists`, `last_assignment_required`, `role_requires_root_scope`, `role_exceeds_user_type`. |
| `role_archived_not_assignable` | Assigning an archived role answers 404 `role_not_found`. |
| Field code `role_ids_duplicate` | Gone with `role_ids`; the assignment body has `scope_id_required` and `scope_id_not_allowed`. |
| Permissions `admin.true`, `post.access_all` | Administration is the granular permissions held at the root (the built-in `admin` role at `/`); access to every post is an assignment at the root. `check-permission` with them answers 422. |

New translations: every code of API.md, "Problem codes of authorization and scope" (`assignment_*`,
`last_assignment_required`, `role_requires_root_scope`, `role_exceeds_user_type`, `user_type_ceiling_exceeded`,
`role_holders_exceed_user_type`, `builtin_role_*`, `scope_group_*`) and the field codes `scope_id_required`,
`scope_id_not_allowed`. Drop the removed ones above.

New in the forms: `user_type` on user create and edit, `group_id` on post create and edit, the scope groups pages
(`/scope-groups`), the assignments of a user, `POST /roles/{role_id}/clone`. A type change ends the user's sessions
(`revoke_cause` `user_type_changed`).

## Post archiving and certificate name hash

### Fixed

- Two certificates whose names differ only by case, dashes or colons (`Post-Kyiv` and `postkyiv`) are two different
  certificates: `POST /users`, the certificate replace in `PATCH /users/{id}` and `cli/init_user` no longer refuse the
  second one with `certificate_taken`. The name hash is now computed on the name as written (Unicode NFC, surrounding
  whitespace stripped); serial and fingerprint hashing do not change. A column `users.pki_certificate_cn_hash_scheme`
  says which rule made a stored hash (1 = the old rule, 2 = the new one); login and the duplicate checks compare each
  row under its own scheme. A new certificate is still refused when its name collides with a certificate stored before
  the change (scheme 1, by design: the old hash cannot be recomputed). Uploading the same certificate again through
  `PATCH /users/{id}` moves that user to the new rule; the fingerprint is unchanged, so their sessions are not ended.
- A certificate subject with several CNs: the login reads the same CN the certificate upload stores (the first in the
  certificate), from nginx's RFC 2253 form and from the legacy `/CN=` form. OpenSSL prints every entry last first,
  the attributes of a multi-valued RDN included (`CN=bbb+CN=aaa` for a certificate that has `aaa` first); the login
  takes the last CN of the string.

### Changed

- Posts are archived like every other entity: `POST /posts/{post_id}/archive` and `POST /posts/{post_id}/restore`
  (administration: `post.view` and `post.archive` plus `admin.true`; `post.archive` was seeded but had no route).
  Archiving an archived or unknown post answers 404 `post_not_found`, restoring a live post 409 `post_not_archived`;
  audit rows `archive` / `restore`. `PUT /posts/{post_id}` answers 404 for an archived post and `is_deleted` is never
  read from a request body. `PostResponse` gained `is_deleted`. `GET /posts/` and `GET /search/posts` hide archived
  posts unless `include_deleted=true` (requires `post.archive`, otherwise 403 `permission_required_for_action`, now
  declared on both); `GET /posts/{post_id}` answers 404 for an archived post unless the caller holds `post.archive` or
  is an administrator.
- Data scope: an archived post leaves the scope of its home users and of its `user_post_access` rows, so every list,
  search, report, statistics, `observation-stats` and single-resource check follows (403 for the data of the post,
  `accessible_post_ids` of login and `GET /auth/me` leaves it out). Only `post.access_all` still reads its data; an
  administrator without `post.access_all` does not (observations, media and reports have no administrator
  exception for them). Aggregates keep the administrator exception of CLAUDE.md: `GET /statistics`,
  `observation-stats` and the `media.manage_any` upload list still cover every post for administrators. Archiving
  changes no user row: home posts and access rows stay and apply again after a restore.
- New problem code `post_archived` (409, param `post_id`): the data of an archived post is read-only. Answered after
  the 403 checks by observation create, update (tags included), mark disappeared, every band change, media upload
  (multipart, nginx, resumable create and complete; a session waits open and completes after a restore, UPLOADS.md
  lists it), media
  archive and restore, and poster regenerate. Observation archive and restore work in an archived post only for a caller
  with `admin.true` AND `post.access_all` (and ownership or `observation.manage_any`, plus the route's
  `observation.view` and `observation.archive`): an archived post is in no data scope except `post.access_all`, so the
  403 checks come first. A `post.access_all` holder without `admin.true` gets 409 `post_archived`; a home-post or
  access-row user gets 403 (`no_post_assigned` / `post_access_denied`). `POST /users/`, `PATCH /users/{user_id}` (moving a
  user onto the post) and `PUT /users/{user_id}/post-access/{post_id}` answer it too. `post_archived` and
  `post_not_archived` are new keys for the web localization package; the routes declare them and
  `api-contract/v1/openapi.json` was rewritten (the two routes, `PostArchivedProblem`, `PostNotArchivedProblem`,
  `PostResponse.is_deleted`, `include_deleted` on the post lists, descriptions).
- `GET /statistics`: `posts.total`, `posts.active` and `posts.online` count live posts only (an archived post is neither
  active nor online); no field changed.
- A resumable upload session that is aborted or expired answers 410 `upload_session_closed` on `complete` also when its
  post is archived (the closed check runs before `post_archived`).

### Changed (operators)

- Migration `019_certificate_cn_hash_scheme` adds `users.pki_certificate_cn_hash_scheme` (small integer, NOT NULL, server
  default 1) and runs at startup. Certificates already in the database stay scheme 1 and keep working; they are not
  upgraded automatically (the name itself is not stored) - a user moves to scheme 2 when their certificate is uploaded
  again through `PATCH /users/{id}`, the same file included (an unchanged fingerprint ends no session). A new
  certificate whose name collides with a scheme 1 row is still refused with `certificate_taken` (by design).
  Every certificate stored from now on, the first admin from the configuration included, is scheme 2. Downgrading drops
  the column: users of scheme 2 cannot log in with the older code until their certificate is replaced. A fresh install
  creates the same SMALLINT column (the model declares it now).
- Migration `020_post_archive` adds `posts.is_deleted` (boolean, NOT NULL, server default false, index
  `ix_posts_is_deleted`) and runs at startup; it archives no post, and a fresh install creates the same column from the
  model. Downgrading drops the column and its index: archived posts become live again.

## API audit fixes

### Fixed

- Archive and restore of media and observations check the post scope and ownership before the state of the row:
  an outsider gets the same 403 whatever the id is (archived, live), and only a caller in scope learns 404
  (archive of an archived row) or 409 (restore of a live one). `POST /observations/create` checks write access to the
  post before its existence: an unknown post id and a foreign one both answer 403 `post_access_denied` (or
  `no_post_assigned`); a caller with `post.access_all` still gets 404 `post_not_found`.
- `GET /users/{id}` answers like `GET /users/` for `post.access_all`: users without a post are visible (it was 403
  `user_self_only`). An archived user answers 404 unless the caller holds `user.archive` or `admin.true`; visibility is
  checked first, so an outsider gets 403 `user_self_only` for an archived user as for a live one.
- `PATCH /users/{id}` with a `post_id` the user already has a `user_post_access` row for deletes that row in the same
  transaction; the audit row lists it as `removed_post_access` in `new_values`.
- `PATCH /roles/{id}` with `permission_ids` and `PATCH /users/{id}` with `role_ids` replace the rows by difference: rows
  that stay are kept, removed ones are deleted, new ones are inserted. A set that kept an existing id used to answer
  500 (roles) or 400 `certificate_taken` (users) because the flush wrote the INSERTs before the DELETEs.
- `PATCH /users/{id}` maps a unique violation to `username_taken` only for `users.username` and to `certificate_taken`
  only for the certificate hash columns; any other `IntegrityError` is no longer reported as a taken certificate.
- Repeated ids in `permission_ids` of `POST /roles/` and `PATCH /roles/{id}` answer 422 with the new field code
  `permission_ids_duplicate` (they answered 500). The `FieldErrorCode` schema in `api-contract/v1/openapi.json` gained
  that value.
- The built-in admin role keeps its name: a new `name` for the role named `admin` in `PATCH /roles/{id}` answers 409
  `admin_role_not_renamable` (the unchanged name and the other fields stay editable). After a rename the role could be
  archived, every administrator lost access and seeding created a second, empty `admin` role.
- The built-in admin role keeps its permissions: `permission_ids` of `PATCH /roles/{id}` that differ from its current
  set, `PUT /roles/{id}/permissions/{permission_id}` of a permission it lacks and `DELETE` of one it holds answer 409
  `admin_role_permissions_fixed`; seeding still grants it every permission at start. A limited administrator could
  remove `admin.true` (or any permission they hold) from the admin role and lock every full administrator out until
  the next restart.
- Nobody grants more than they hold: assigning roles (`POST /users/`, `role_ids` of `PATCH /users/{id}`), creating a
  role with `permission_ids`, adding or removing permissions of a role (`permission_ids` of `PATCH /roles/{id}`,
  `PUT` and `DELETE /roles/{id}/permissions/{permission_id}`), archiving and restoring a role answer 403
  `grant_exceeds_own_permissions` when the change grants or revokes a permission the caller does not hold; `missing`
  lists them. Only what the change adds or removes counts: a permission the caller lacks may stay on a role they edit.
  A holder of `user.update` or `role.update` with `admin.true` could give themselves the admin role or any permission.
- Every write to another user answers 403 `target_user_more_privileged` when that user holds a permission the caller
  lacks (`missing` lists them): `PATCH /users/{id}` (any field), archiving and restoring a user, `PUT` and
  `DELETE /users/{id}/post-access/{post_id}`, `POST /users/{id}/sessions/end` and
  `POST /users/{id}/sessions/{session_id}/end`. A caller acting on their own account is not limited by it. Holders of
  the seeded admin role hold every permission and are not affected. A limited administrator could replace a full
  administrator's certificate, deactivate, archive or log them out.
- An active administrator always remains: a role change or deactivation of a user, archiving a user, archiving a role
  or removing `admin.true` from a role answer 409 `last_admin_required` when no active, non-archived user would hold
  `admin.true` through a role that is not archived, and 409 `cannot_remove_own_admin` when the change takes
  `admin.true` from the caller. The only administrator could remove their own `admin.true`.
- The audit rows of `POST /users/` and `PATCH /users/{id}` record `role_ids` (before and after) and
  `certificate_replaced`; a role change left no trace in the audit values.
- An explicit `null` for a NOT NULL column answers 422 `validation_error` with field code `value_null` (pointer on the
  field) instead of 500 (or a misleading 400 for `media_type`): `PUT /observations/{id}` (`signal_type_id`,
  `observed_at`, `confidence_level`), `PUT /tags/{id}` (`name`), `PUT /categories/{id}` (`name`, `alias`),
  `PUT /signal-types/{id}` (`code`, `name`, `is_active`, `sort_order`), `PUT /media-formats/{id}` (`media_type`,
  `content_type`, `label`, `extensions`, `aliases`, `max_file_size_bytes`, `is_active`, `sort_order`) and
  `PUT /observations/{id}/frequencies/{frequency_id}` (`kind`, `frequency_min`, `frequency_max`, `frequency_center`;
  the pointer used to be the body). Nullable fields keep accepting `null`. One shared validator, `not_null()` in
  `utils/validators.py`.
- `POST /observations/create` without `observed_at` stores the current UTC time (it answered 500). `observed_at` of
  the request is no longer nullable in `api-contract/v1/openapi.json`; an explicit `null` there answers 422.
- Upload file names: the extension is read from the original name and only the stem is reduced to ASCII. A name such
  as `foto.png` written in Cyrillic used to lose its extension and every upload path answered 415
  `media_extension_not_accepted`; it is now stored as `upload_<8 hex>.png` (`file_extension` `.png`). ASCII names are
  stored as before.
- Production login reads the CN from nginx's `X-SSL-Client-DN` (`$ssl_client_s_dn`, OpenSSL RFC 2253 form) as OpenSSL
  writes it: RDNs are split on unescaped `,` (attributes on unescaped `+`) and the value is unescaped (`\XX` bytes
  decoded as UTF-8, `\,` and the other specials as the character). A certificate with a non-ASCII CN, such as a
  Cyrillic name (sent as `CN=\D0\86\D0\B2...`), or a CN with an escaped comma answered 401
  `certificate_not_recognized`. A DN whose escaped bytes are not UTF-8 answers `certificate_data_missing`. The
  legacy `/C=.../CN=...` form is read as before.
- A session bound to a client certificate that is no longer the user's ends on its next request or refresh (401
  `token_certificate_mismatch`; the session is recorded `revoked` with `revoke_cause` `certificate_changed`, audit
  `force_logout`). A login racing a certificate change could store its session after the change had revoked the old
  certificate's sessions, and that session kept working with the old certificate.
- `is_online` and `last_activity_at` of users (`UserResponse`, the nested `user` projections, `/auth/me`) and
  `last_user_activity_at` of posts count live sessions only, the same condition as the `is_online` filter and
  `online_user_count`: a session past its idle timeout or hard end no longer counts before anything records its end.
  A user whose sessions all ended has `last_activity_at` `null`, as after a logout.
- An access token without a session id (`sid`) answers 401 `invalid_token`; it used to skip every session and
  certificate check. The login never issues one.
- `GET /problems/{code}` for an unknown code no longer echoes the submitted value: `problem_type_not_found` has no
  params (the `problem_code` member and the code in `detail` are gone from the body and from its schema in
  `api-contract/v1/openapi.json`).
- Uploads over 2 GiB no longer answer 500 on MySQL: `media_files.file_size` is BIGINT (it was INT, uploads allow 10 GB;
  migration `018_media_file_size_bigint`). `upload_sessions` and `media_formats` already used BIGINT for sizes.
- A long request URL or User-Agent no longer fails the audit INSERT (and with it the request) on strict MySQL:
  `request_url` (500) and `user_agent` (255) of `audit_logs` and `user_agent` of `user_sessions` are cut to their column
  lengths (`fit_column`, in `client_info`, `create_audit_log` and `create_session`).
- `link_group` of the frequency bands and `duration_seconds` of observations accept at most 2147483647 (a MySQL INT);
  a larger value answers 422 `validation_error` (it answered 500). `POST /observations/{id}/disappeared` answers 422
  with field code `value_too_large` on `disappeared_at` when the duration it computes does not fit an INT. The
  `maximum` of these fields is in `api-contract/v1/openapi.json`.
- `GET /search/media` no longer returns archived media, and `GET /media` and `GET /search/media` no longer list media of
  an archived observation (their thumbnail URLs were signed although `GET /media/{id}/info` answers 404), in the items
  and in `total`. Both take `include_deleted` (archived media only, never media of an archived observation), which needs
  `media.archive` (403 `permission_required_for_action`, declared on both operations).
- `GET /media` and `GET /search/media` no longer list media without an observation (orphans): the listing always joins
  the observation now (for its archived state and its post), so such a row is left out of the items and of `total` for
  every caller; before, callers with `post.access_all` (no post scope) got them.
- `GET /media?has_thumbnail=true` (and search) no longer returns images above `storage.imgproxy.max_src_resolution_mp`
  (`thumbnail_status` `unsupported`); `has_thumbnail=false` returns them.
- `POST /media/{id}/thumbnail/regenerate` checks write access to the post of the media like archive and restore: an
  administrator of another post answers 403 `post_access_denied` / `post_write_denied` (`no_post_assigned` for one
  with no post at all) and the poster is left alone; media of an archived observation answers 404
  `media_observation_not_found`. `api-contract/v1/openapi.json` is rewritten for the new codes and the
  `include_deleted` query parameter.
- Every list and search orders by the requested field and then by the primary key (without `sort_by`, by the primary
  key), so pages of a non-unique field no longer repeat or skip rows on MySQL.
- `sort_order=*_nulls_first` / `*_nulls_last` answered 500 on MySQL and MariaDB (`NULLS FIRST/LAST` is not their
  syntax); the order is now emulated with an `IS NULL` key in front of the column and means the same.
- `*_contains` filters match `%`, `_` and `\` literally (`name_contains=%` no longer matches every row).
- `page` is at most 1000000 on every list and search (422 above it); a huge `page` answered 500.
- `POST /tags/create`, `/categories/create` and `/signal-types/create` no longer restore an archived row with the same
  name or code (and without `X.archive`): they answer `tag_name_archived`, `category_name_archived` and
  `signal_type_code_archived`, as rename does; restore stays on `POST /{id}/restore`. Media formats keep their
  restore-through-create.
- `POST /categories/{id}/archive` answers 409 `category_has_signal_types` while the category has non-archived signal
  types; `POST /signal-types/{id}/restore` answers 409 `signal_type_category_archived` while its category is archived;
  `POST /observations/{id}/restore` answers 409 `observation_signal_type_archived` while its signal type is archived.
- `PUT /observations/{id}` skips the existence and active checks of the signal type when `signal_type_id` equals the
  current one, so an observation of a deactivated or archived type can still be edited.
- OpenAPI contract: the four new codes and the archived-name codes on the three create routes are declared
  (`observation_signal_type_archived` on `POST /observations/{id}/restore` only; archive never answers it).
- A datetime with an offset is stored and compared as its UTC instant: `10:00+03:00` is stored as `07:00Z`. The
  drivers drop the offset, so it used to be stored and read as `10:00Z`, and range filters (`*_from` / `*_to` of every
  list and search, the report body), `POST /observations/{id}/disappeared` durations and `GET /statistics` were off by
  the offset (`/posts/{id}/observation-stats`, which converted, disagreed with `/statistics`). A value without an
  offset is UTC, as before. One shared input type, `UtcDatetime` in `utils/validators.py`, for every datetime of a
  request body, query model and query parameter; the filters convert their datetime bounds too. Rows stored before
  this fix from a non-UTC offset keep the shifted time (the offset was never stored).
- Every datetime in a response carries an offset; values read from the database are UTC and written with `Z`
  (observations, users, posts, tags, roles, media and the rest used to come without one, while create responses had
  it), and `Upload-Expires` of the resumable uploads is written with `+00:00`. Bucket times of
  `/posts/{id}/observation-stats` keep the offset of the requested `tz`. One shared response type,
  `ResponseDatetime`. The session times (`GET /auth/sessions`, `GET /users/{id}/sessions`) now end in `Z` instead of
  `+00:00`, and `last_login_at` / `last_activity_at` of `GET /auth/me` have the offset they lacked; these fields are
  `format: date-time` in `api-contract/v1/openapi.json` now (the type stays a string).
- Unique-violation races: a double click (two requests passing the same uniqueness check) answered 500 on tag, category,
  signal type, role and media format writes and on user creation. A unique violation at the commit now answers the code
  the check gives (`tag_name_taken`, `category_name_taken`, `signal_type_code_taken`, `role_name_taken`,
  `media_format_exists`, `username_or_certificate_taken`). `PUT /users/{id}/post-access/{post_id}` and
  `PUT /roles/{id}/permissions/{permission_id}` are idempotent: when a concurrent request created the row first they
  answer 200 with the stored row. `POST /users/` writes the user and its roles in one commit, so a failed role insert no
  longer leaves a user without roles. No new codes; the OpenAPI contract is unchanged.
- Resumable uploads: two concurrent `POST /media/uploads/{upload_id}/complete` both checked, hashed and stored the
  file, and the loser could mark the session `aborted` after the winner had completed it. `complete` now claims the
  session with a conditional UPDATE before it reads the file (status `completing`); a concurrent `complete`, chunk or
  abort answers 409 `upload_session_completing` and changes nothing. A refused file still aborts the session;
  `media_uploads_busy` and unexpected errors, a failed database flush or commit included (the request session is
  rolled back first), put it back to `open`. A claim whose request died is taken over after one hour
  (`COMPLETION_STALE_SECONDS`).
- A chunk request (`PATCH /media/uploads/{upload_id}`) that stalled past the writer stale time (180 s) kept writing
  after another request had taken the session over: both appended to the part file, the first one's error path
  truncated the second one's bytes and the next chunk filled the gap with zeros, so without the optional `sha256` the
  stored file was silently corrupt. A writer now renews its claim every 30 s while bytes arrive and checks it before
  every write, before truncating and before releasing; one that lost the session writes, truncates and releases
  nothing and answers 400 `upload_chunk_not_stored` (`offset` and `Upload-Offset` are the session's offset). A part
  file shorter than `received_bytes` is never extended: the session is aborted and the chunk answers 410
  `upload_bytes_missing`, as `complete` already did. A database error while a chunk streams rolls the request session
  back before the cleanup, so the bytes are truncated and the session is free at once (it stayed held for 180 s).
- A repeated `complete` on a completed upload session returns the stored result without another `create` audit row
  (and without probing the file again).
- `error` of the upload session bodies (`GET /media/uploads`, `GET /media/uploads/{upload_id}`, `POST .../abort`)
  carried the stored internal reason (for example the Python repr of the refused file's problem). It is now the code
  of the problem that aborted the session (`upload_checksum_mismatch`, `upload_bytes_missing`,
  `media_content_invalid`, ...) and `null` after a client abort or an expiry; the reason goes to the log. Rows written
  before this change answer `null`.
- `HEAD /media/uploads/{upload_id}` applies the expiry like `GET`: a session past `expires_at` answers
  `Upload-Status: expired` (it answered `open`) and loses its part file.
- A video whose poster or storyboard extraction takes the media worker down (out of memory, a crash) is no longer
  retried forever: an expired claim is taken again only while attempts are left (`storage.poster.max_attempts`,
  `storage.storyboard.max_attempts`). On its last attempt it becomes `failed` (`thumbnail_status` `failed`, 409
  `poster_failed`) with the error "the worker stopped during processing on the last attempt"; the worker records this
  before every claim (`fail_exhausted_posters`, `fail_exhausted_storyboards`) and so do both reconciliations.
  `POST /media/posters/reconcile` reports them as `failed_abandoned` (new required field of
  `PosterReconcileResponse` in `api-contract/v1/openapi.json`); `media_tools reconcile-posters` and
  `reconcile-storyboards` print it, and `--retry-failed` queues them again.
- An uploaded video is no longer claimable before its file is in storage: the row is created `pending` with a hold
  (`poster_locked_until` one hour ahead, `UPLOAD_HOLD`) that the commit after the move releases. The worker could
  claim it during a long move (a copy across filesystems) and use up every attempt on "source file missing". Clients
  see `thumbnail_status` `pending` as before. When the API stops before the release, the worker takes the row after
  the hold.
- The move of an upload into storage (the rename, or the copy across filesystems) and the walk of the storage
  directory of `GET /media/statistics` run in a thread instead of on the event loop; a copy of a large file to a
  network share blocked every other request. `GET /media/statistics` counts and sums in SQL instead of loading every
  media row; the response is unchanged. The copy across filesystems writes a temporary name in the destination
  directory and replaces it into place; a copy that fails removes it (still `media_store_failed`), so a partial
  file never sits under the stored name.
- Startup seeding of the default media formats skips a default whose extensions or MIME spellings already belong to a
  live row (the conflict check of `/media-formats`), so a renamed default is not added again next to it and two active
  rows never own `.jpg`; the skip is logged. The registry cache no longer stores a read that began before an invalidate,
  so a disabled format stops being accepted at once in the process that disabled it. The server ceiling
  `storage.max_file_size_gb` caps every format limit when it is read, not only when a row is written: session create,
  upload validation, the 413 answer and `GET /media/formats` all use min(format limit, ceiling).
- Video poster URLs carry imgproxy's cache buster `cb:` from `poster_generated_at` (as storyboard sheets carry
  `generated_at`): after `POST /media/{id}/thumbnail/regenerate` the new poster has new URLs and nginx no longer serves
  the render of the old one until its max-age. Image URLs are unchanged.
- A share link (`POST /media/{id}/share`) never expires later than now + `ttl_seconds` (itself capped by
  `storage.thumbnail.share_max_ttl_seconds`). It used to reach up to twice that. The expiry is
  floor(now / w) * w + ttl with w = max(1, ttl // 10), so links issued in one window are byte-identical (stable nginx
  cache key) and live more than ttl - w, that is more than 0.9 * ttl (more than 54 s for the smallest `ttl_seconds`,
  60). The thumbnail URLs in media responses keep `quantised_expiry`.
- Without nginx (`enable_nginx` off) `GET /media/{id}/download` and `/stream` follow RFC 9110 for `Range`: a single
  range `a-b`, `a-` or the suffix `-n` answers 206 with `Content-Range`; an invalid header, another unit or several
  ranges are ignored (200, whole file); an unsatisfiable range answers 416 `range_not_satisfiable` as a problem with
  `Content-Range: bytes */size` (Starlette answered text/plain 400/416 and refused suffix ranges). The file is
  streamed in chunks. New problem code `range_not_satisfiable` (416, param `size_bytes`) for the web localization
  package, declared on both routes; `api-contract/v1/openapi.json` gained it and the schema
  `RangeNotSatisfiableProblem`.
- `GET /media/{id}/thumbnail` behind nginx checks that the source (the original image or the poster) is on disk and
  answers 404 `media_file_missing` otherwise (declared on the route; it handed the path to imgproxy and nginx cached
  imgproxy's 404).
- Archiving a band reads the other bands of the observation with `FOR UPDATE` after the observation row is locked, so
  two concurrent archives can no longer leave an observation with no active band (the band list loaded with the
  observation was a plain read that the row lock does not cover on MySQL).
- A band's `frequency_center` must lie between `frequency_min` and `frequency_max` (both inclusive):
  `POST /observations/create` and `POST /observations/{id}/frequencies` answer 422 `frequency_center_out_of_range` on
  `frequency_center`, and `PUT /observations/{id}/frequencies/{frequency_id}` checks the merged band (stored values plus
  the request, a recalculated center included). New `FieldErrorCode` value; `api-contract/v1/openapi.json` gained it.
- `POST /observations/{id}/disappeared` with `disappeared_at` before `observed_at` answers 422
  `disappeared_before_observed` (the duration used to become negative). `PUT /observations/{id}` with a new
  `observed_at` on a disappeared observation recomputes `duration_seconds` (unless the request sets it) and answers 422
  `observed_after_disappeared` on `observed_at` when the new start is after `disappeared_at`. Two new `FieldErrorCode`
  values in the contract.
- Observation reports write user text (comment, signal type, post, user name and alias, tag names, filter values)
  unchanged and always as a string cell with the `quotePrefix` style: a value starting with `=` is no longer stored as a
  formula (in xlsx only a leading `=` is one) and `#N/A` and the other error names no longer become error cells; the
  spreadsheet shows the text as written (`-80 dBm`, `+380...`) and keeps it text when the cell is edited. Numbers and
  times stay typed.
- `GET /posts/{id}/observation-stats` limits `tz` to 64 characters (422 `validation_error` above that) and an
  `OSError` from the time zone database answers 400 `unknown_time_zone` instead of 500. The `tz` parameter in
  `api-contract/v1/openapi.json` gained `maxLength`.

### Changed

- New problem codes for the web localization package: `admin_role_not_renamable`, `admin_role_permissions_fixed`,
  `last_admin_required`, `cannot_remove_own_admin` (409) and `grant_exceeds_own_permissions`,
  `target_user_more_privileged` (403). The role and user routes above declare them; `api-contract/v1/openapi.json`
  gained their schemas.
- `POST /media/nginx-upload` answers 400 `nginx_file_name_invalid` when `X-File-Name` is not a regular file inside
  `storage.nginx_upload_temp_path` (paths outside it, `..`, links leading out, directories, missing files); the file
  is not touched. The route declares the code and `api-contract/v1/openapi.json` gained it. New problem code for the
  web localization package.
- `POST /auth/logout` has no request body: it ends the session of the access token. With only the Authorization header
  it answered 422; a body that is still sent is ignored. The `session_id` member (used only for tokens without a
  session, which are refused now) and the `LogoutRequest` schema are gone from `api-contract/v1/openapi.json`, and so
  is the problem code `no_active_session` (it can no longer occur): remove its translation from the web localization
  package.
- `GET /categories/{category_id}/signal-types` takes `page` and `page_size` (1 to 200, default 50, like the other
  lists) instead of `skip` and `limit` (contract change: `skip` and `limit` are gone from
  `api-contract/v1/openapi.json`), and orders by `sort_order`, then `id`. `limit=-1` answered 500 on MariaDB.
- Resumable uploads: new session status `completing` (in `status`, `Upload-Status` and the `status` filter of
  `GET /media/uploads`) and new problem code `upload_session_completing` (409) for the web localization package.
  `PATCH /media/uploads/{upload_id}` declares `upload_session_completing` and `upload_bytes_missing`,
  `POST .../complete` declares `upload_session_completing` and `upload_writer_busy`, `POST .../abort` declares
  `upload_session_completing`; `api-contract/v1/openapi.json` gained these, the schema `UploadSessionCompletingProblem`
  and the description of `error`. UPLOADS.md lists the session states.

### Changed (operators)

- Deployment defaults are closed: `nginx-proxy.conf` sets `X-Forwarded-For $remote_addr` (replace, not append; reload
  nginx and re-install the snippet), the image no longer starts uvicorn with `--forwarded-allow-ips '*'` (it trusts
  `127.0.0.1`, or `FORWARDED_ALLOW_IPS` when nginx connects from another address) and the image sets
  `MYSETTINGS_APP__ENVIRONMENT=production` (`app/config.toml`, used by local runs, stays `development`). A forged
  `X-Forwarded-For: 127.0.0.1` passed the `/health` host check and a forged session IP was stored. The test stack
  sets `FORWARDED_ALLOW_IPS=*` because its nginx is a container.
- The API refuses to start in production when `security.secret_key` is empty, `your-secret-key-change-this-in-production`
  or `CHANGE_ME` (case ignored); set `MYSETTINGS_SECURITY__SECRET_KEY`. Outside production one warning line is logged at
  start. `health.enable_host_check` defaults to on in production (off in development; set it to decide), and the
  committed `app/config.toml` no longer lists `"*"` in `health.allowed_hosts`: `/health` answers only requests from
  the host itself. ENV.md and DEPLOYMENT.md state the defaults and why the API binds `127.0.0.1`.
- Run the migration `018_media_file_size_bigint` (it runs at startup): on MySQL it alters `media_files.file_size` to
  BIGINT, keeps every row and is skipped when the column is already BIGINT (sqlite needs no change). The downgrade turns
  the column back into INT; it reads `MAX(file_size)` first and refuses with a clear error, changing nothing, while a
  file over 2 GiB is stored (a non-strict `sql_mode` would otherwise clamp those sizes to 2147483647).
- Every offloaded upload the API refuses after the path check (415, 413, 403, 404, busy store, invalid content) now
  deletes nginx's body file; before, nginx (`client_body_in_file_only`) left up to 10 GB behind for each. Requests
  rejected before the handler runs (401) still leave their file: `python -m app.backend.cli.media_tools
  sweep-nginx-temp [--max-age-hours N]` deletes files in `storage.nginx_upload_temp_path` older than
  `storage.nginx_upload_temp_max_age_hours` (new setting, default 24); run it from cron (DEPLOYMENT.md). The setting
  must name the same directory as nginx's `client_body_temp_path` (`tests/infra/test_nginx_conf.py` checks the default).
  A body file the API cannot delete (`OSError`, for example a permission error) is logged and the upload keeps its
  answer; the sweep skips such a file, logs it and goes on, and prints `skipped N file(s)` after the removed count.

## Backend layout: auth, errors, bootstrap and cli packages

### Changed (operators)

- The command-line tools moved to `app/backend/cli/`; the old module paths are gone, update scripts, cron jobs and
  runbooks (DEPLOYMENT.md, `systemd/` and WEB_TOOLING.md already use the new ones):
  `python -m app.backend.migrations_manager` -> `python -m app.backend.cli.migrations_manager`,
  `python -m app.backend.media_tools` -> `python -m app.backend.cli.media_tools`,
  `python -m app.backend.init_user` -> `python -m app.backend.cli.init_user`,
  `python -m app.backend.api_contract` -> `python -m app.backend.cli.api_contract`.
  The API and the media worker (`python -m app.backend.workers.media_worker`) start as before.

### Changed

- Code only, no route, status or field changes: the authentication chain moved into `app/backend/auth/`
  (`dependencies.py`, `require.py` from `services/permissions.py`, `context.py` from `services/auth_context.py`,
  `service.py` from `services/auth.py`, `certificates.py` from `helpers/certeficates_helper.py`, plus
  `access_control.py`, `access_errors.py`, `route_access.py`, `sessions.py`, `presence.py` from `services/`).
- Contract rewritten on purpose for one description: the `SessionStatus` schema no longer names a source file.
- `app/main.py`, `init_user.py` and `migrations_manager.py` no longer add the project root to `sys.path`: run them
  as modules from the project root (`python -m app.main`, `python -m app.backend.init_user ...`).
- A successful authentication logs at DEBUG instead of INFO (one line per request).
- Code only: the error machinery moved into `app/backend/errors/`: `coded.py` (`CodedError`, `invalid()`, no FastAPI),
  `problems.py` (`ApiError`, from `services/api_errors.py`), `handlers.py` (from `error_handlers.py`), `openapi.py`
  (from `openapi_problems.py`). A route converts a service failure with `ApiError.from_coded(exc, ...)`, which replaces
  `exc.to_api_error(...)`. `services/observation_counts.py` raised `ApiError` and now raises `CodedError` (same codes and
  statuses). A test keeps services, filters, models, workers, enums, `bootstrap/` and `utils/` away from FastAPI and
  Starlette, also through other modules.
- Code only: startup and seeding moved out of `database.py` into `app/backend/bootstrap/` (`startup.py` schema lock and
  migrations, `seed.py`, `permissions.py` with `PERMISSION_META` and `ADMIN_ROLE_NAME`); `database.py` keeps the engine
  and sessions.
- Code only: `helpers/` is gone. `create_audit_log` moved to `services/audit.py`, `client_info(request, auth)` (used by
  routes only) to `api/shared/helpers/audit_helper.py`, `truncate_for_logging` to its one user, `auth/service.py`.

## Media that cannot be rendered; sizes as displayed (found by the live format matrix)

### Added (API clients)

- New problem codes (web translations need both): `image_too_large_for_thumbnails` (422, params `megapixels`,
  `max_megapixels`) from `GET /media/{id}/thumbnail` and `POST /media/{id}/share`; `no_video_stream` (422) from
  those two and from `GET /media/{id}/storyboard`. Contract rewritten on purpose (three operations, two schemas).

### Fixed

- Photos of 108 and 200 MP phone cameras got no thumbnails: imgproxy's resolution limit was 60 megapixels. It is now
  250 (`IMGPROXY_MAX_SRC_RESOLUTION` in `.env`, one variable for imgproxy and the API's new
  `storage.imgproxy.max_src_resolution_mp`); measured, a 200 MP source costs imgproxy 63 MB (JPEG) to 124 MB (PNG)
  per render. The limit stays as the guard against small files holding gigapixels (a 274 KB PNG of 1.6 GP: 3.5 s of
  CPU per render).
- An image above that limit was reported `thumbnail_status: ready` with signed URLs that always answered
  imgproxy's `422 text/plain`. It is now stored with `thumbnail_status: unsupported`, no `thumbnail_urls`, no
  pre-warm, and the thumbnail and share routes answer `image_too_large_for_thumbnails`. The size is read from the
  header at upload; images stored without a size are rendered as before.
- A video upload with only audio was tried three times by the worker and ended `409 poster_failed` ("an
  administrator can regenerate it", which never helps). The probe at upload, or the worker's own, now marks it
  `poster_status = unsupported` (new value; never claimed): `thumbnail_status` and `storyboard_status` are
  `unsupported`, the routes answer `no_video_stream`. Poster counts (`GET /media/posters/status`, `GET /statistics`)
  get an `unsupported` key.
- `width` and `height` of a vertical phone video (stored as a landscape frame plus a display rotation) and of an
  EXIF-rotated photo were the stored frame size, so a player sized from them was landscape. They are now the size
  as displayed, as posters, storyboards and browsers show it. Existing rows: `media_tools probe-missing --all`
  (DEPLOYMENT.md, "Upgrades").
- Every 4xx answered in a route with a database session was also logged as `ERROR Database session error`, and an
  unhandled error got a second line without its `error_id`. `get_session` now only rolls back.

### Backend

- `tests/docker/formats.py`: live format matrix against the e2e stack (JPEG, PNG, WebP, GIF in their variants;
  MP4 H.264 / H.265 / MPEG-4, WebM VP8 / VP9 / AV1, MOV H.264 / ProRes, MKV H.264 / HEVC / VP9; rotation, odd
  sizes, 4K, sparse keyframes, multi-sheet storyboards, files without a video stream, truncated files).

## Video storyboards: seek previews (route and field)

### Added

- `GET /media/{media_id}/storyboard` (`media.view` plus the post scope): WebVTT (`text/vtt`) with one cue per
  frame, each pointing at a tile of a signed sheet URL (`#xywh=x,y,w,h`). `202` + `Retry-After` +
  `X-Storyboard-Status` while the worker has not produced it, `409 storyboard_failed` (`attempts`; also for a ready
  row whose layout or video duration is unusable, never a 500), `422 storyboard_unsupported`
  (`min_duration_seconds`): not a video, too short, or storyboards turned off. The answer follows the
  `video_storyboards` row the route loads. `Cache-Control: private, max-age` is at most the lifetime of the URLs
  inside.
- Sheet URLs are absolute: `storage.imgproxy.public_base_url`, else the request origin (behind nginx: the Host and
  scheme nginx passes), because a player resolves cue URLs against the track, a `blob:` URL. They carry imgproxy's
  cache buster `cb:` from the row's `generated_at`, so a regenerated storyboard never comes from the nginx cache of
  the previous one.
- `storyboard_status` (`ready`, `pending`, `processing`, `failed`, `unsupported`) in `MediaFileInfo` (media info,
  lists, observation media). New problem codes `storyboard_failed`, `storyboard_unsupported` (web translations
  need both). web-kit: `storyboardTrack()` in `client.ts` (`null` for `202`, `409`, `422`; an `ApiFailure` for any
  other answer).
- Media worker: builds the storyboards (an ffmpeg pass over the keyframes, a full decode only when that writes
  nothing; adaptive frame step; both passes repeat the last decoded frame up to the duration and stop at the planned
  frame count, so no cue points at a black tile) into `MEDIA_ROOT/_derived/storyboards/`, after the poster is
  ready. Never delays a poster: a storyboard is claimed only when no poster was claimed, `storyboard.slots` (1, per
  worker process) must stay below `poster.concurrency` or the worker refuses to start; the newest video is claimed
  first. Stop cancels a running storyboard and gives the attempt back; at start it reconciles and removes leftover
  temporary directories (a filesystem error there is logged, posters go on), and every
  `upload.sweep_interval_seconds` it queues videos that became eligible meanwhile. State: new table
  `video_storyboards` (migration `017_video_storyboards`).
- Upgrade note: storyboards are on by default and need `poster.concurrency` of at least 2; a worker with
  `MYSETTINGS_STORAGE__POSTER__CONCURRENCY=1` refuses to start. Raise it to `2` or set
  `MYSETTINGS_STORAGE__STORYBOARD__ENABLED=false` (DEPLOYMENT.md, "Storyboards").
- Operations: `media_tools storyboard-status` and `media_tools reconcile-storyboards [--retry-failed]`.
- Configuration: `[storage.storyboard]` in `app/config.toml` (`enabled`, `slots`, `min_duration_seconds`,
  `max_frames`, `min_step_seconds`, tile and grid, `jpeg_qscale`, `threads`, `nice`, timeouts, leases, retries,
  `retry_after_seconds`). The sheets are served through `/media-images/`; nginx needs no change.
- Docs: CLAUDE.md (media pipeline), DEPLOYMENT.md (worker resources, commands), API.md, WEB_TOOLING.md section 9.

## API errors and infrastructure errors; one request id from nginx to the API log

### Changed (API clients)

- Errors come in two kinds, told apart by `Content-Type` (API.md, "Errors"): `application/problem+json` is the
  API's, handled by `code`; any other error response comes from the infrastructure in front of the API (nginx:
  client certificate, body size, API not reachable or too slow, file serving) and is handled by status only. The
  OpenAPI document is unchanged. web-kit: `apiFailure()` and `infrastructureText()` in `client.ts`; `Messages`
  gets a required `infrastructure` section (`http_error`, `network_error`, optional `by_status`), so every locale
  needs those texts.
- Every response carries `X-Request-ID` (behind nginx: nginx's `$request_id`, also in its access log), nginx's own
  error pages included. The `error_id` of a 500 is the request id.

### Breaking

- Public image URLs (`thumbnail_urls` in media responses, `POST /media/{id}/share`) move from `/t/` to
  `/media-images/` (`storage.imgproxy.public_prefix`, nginx `location ^~ /media-images/`): a name that says what
  it serves (every image made from a media file, not only thumbnails) and that a route of the web client at the
  same origin cannot take by accident. No transition: links issued before the deploy (at most 7 days for shared
  ones) stop working; clients take the new URLs from the API.

### Fixed

- Public thumbnail links stop working at their `exp:`. Once rendered, nginx served them from its cache for 30 days
  whatever their expiry: only imgproxy checks `exp:`, and the cache ignored the max-age imgproxy caps at it. The
  `/media-images/` cache now follows imgproxy's `Cache-Control` and serves no stale copies. Thumbnail answers carry
  one `Cache-Control` (imgproxy's own is hidden).
- `GET /media/{id}/download` and `/stream` behind nginx: a file missing on disk is `media_file_missing` (404
  problem), as without nginx; the API handed the path over unchecked and nginx answered its own HTML 404.
- nginx `client_max_body_size` sits above the API's limits (65m for chunks of 64 MB, 11G for files of 10 GB):
  at equal limits nginx answered its own HTML 413 first, and clients never got `upload_chunk_too_large` /
  `media_file_too_large` with their params.
- web-kit `contract-check.ts` handles the 401 `token_certificate_mismatch` (log in again): `npm run api:check`
  failed since that code was added. `session_expired` now leads to a new login, as API.md says, not to a refresh:
  a refresh of an ended session answers `session_expired` again.

- An unhandled error was logged twice: once with its `error_id`, then again by uvicorn without it (Starlette
  re-raises after the `Exception` handler answers). `UnhandledErrorMiddleware` answers the 500 and logs it once.
- Tracebacks in the log carried the values of every variable (loguru's `diagnose`), request bodies with their
  tokens included. Every log sink now has `diagnose=False`.
- Started with `python app/main.py`, the server went silent after the migrations: Alembic's `fileConfig` disabled
  uvicorn's loggers (`disable_existing_loggers=False` now), and uvicorn's default `log_config` dropped the handler
  of `uvicorn.error` ("Uvicorn running on ..."; `log_config=None` now: uvicorn logs through the app's loguru).

### Backend

- `RequestIdMiddleware` (`request_id.py`): every log line carries the request id (`{extra[request_id]}`, "-"
  outside a request). nginx passes `$request_id` (`nginx-proxy.conf`), answers it on every response and writes it
  to `/var/log/nginx/watch_web.access.log` (`log_format watch_web` in nginx-http.conf).
- The test client checks that every error the API answers is a problem (`errors_are_problems`).

## Tag filter: any or all of the tags

### Added

- `tag_match` next to `tag_ids` in `GET /observations/list-all`, `GET /search/observations` (query) and
  `POST /observations/report` (body): `any` (default, the behaviour so far) keeps observations with at least one
  of the tags, `all` keeps observations with every one of them (a repeated id counts once, archived tags count).
  New component schema `TagMatch`. The Excel report header names the mode: "Теги (будь-який)" or "Теги (усі)".

### Fixed

- The descriptions of `tag_ids` said "all required" (list, search) and "ALL of these tag IDs" (report), while
  every one of them matched any of the tags. They now describe `tag_match`.

### Backend

- One condition for lists, searches and reports: `filters/observation_tag_filter.py`
  (`ObservationTagFilter.observation_has_tags`), instead of three copies.

## Each API version has its own OpenAPI document; the contract of a version lives in its folder

### Breaking changes for API clients

- The OpenAPI document and its viewers moved under the version: `/api/v1/openapi.json`, `/api/v1/docs`,
  `/api/v1/redoc` (`/openapi.json`, `/docs`, `/redoc` are gone). Each later version serves its own document
  (`/api/v2/openapi.json`); type names and operation ids are unique within a version, so a new version never
  renames a type of v1 (one document for every version would have).
- The committed contract moved to `api-contract/v1/openapi.json` (was `api-contract/openapi.json`). Its paths,
  bodies, problems and schemas are unchanged; only the API description names the new document URLs. Web: point
  `api:types` at the new file (WEB_TOOLING.md, section 2) and drop `/docs`, `/redoc`, `/openapi.json` from the dev
  server proxy (section 8).

### Backend (no change to the v1 contract)

- Request, response and query models live in the version that publishes them:
  `app/backend/api/v1/models/{request,response,query}/<resource>.py`, response builders next to their models
  (`post_to_response`, the auth builders, `upload_result`). `api/shared` keeps version-neutral helpers only,
  health models are in `api/system/health_checks.py`.
- Services and filters never depend on the API: the observation counters return dataclasses, and every filter
  service declares its criteria as a dataclass (`TagCriteria`, ..., `ObservationReportCriteria`) that the query
  model of a version converts into. `filters/params/` is gone; `SortOrder` and `ObservationReportType` are in
  `enums/general.py`.
- Tests: no component name carries a module path, import rules of the API layers, every v1 query model converts
  into its service's criteria, the document and viewers of each version, no nginx location without a route.

## Sessions live while used, bound to the client certificate; state computed when read; no CORS in the API

### Breaking changes for API clients

- A session lives while it is used: it ends after `session_idle_timeout_minutes` (default 30) without a request,
  and every request and every `POST /auth/refresh` moves that end. Before, it ended exactly 8 hours after the login
  whatever the activity, and the 7-day refresh token was cut by it. `session_max_hours` can add a hard limit since
  the login (default 0: none). Every refresh issues a new access and refresh token; a refresh token stays usable
  for the access token lifetime plus the idle timeout.
- A session opened through nginx with a client certificate is bound to it (RFC 8705 style): every request and
  refresh must present the same certificate, otherwise 401 `token_certificate_mismatch` (new code, in the 401 set
  of every authenticated operation). A copied token is useless without the certificate's private key; a refused
  attempt does not end the owner's session. Development logins (JSON body) are not bound.
- `POST /auth/refresh` with a refresh token that belongs to no session answers 401 `invalid_refresh_token` (every
  token from `POST /auth/login` has one).
- `session_expired` means the session ended (logout, idle timeout, hard limit, revoked): a refresh cannot help,
  log in again (API.md, "Authentication"); with a client certificate that needs no user input.
- `GET /auth/sessions`: only live sessions (before: also sessions idle for hours), each with `status` (`online` /
  `idle`), newest first; `expires_at` is when the session ends unless a request comes. Times carry the UTC offset
  (`2026-10-03T08:00:00+00:00`); they were naive, which JavaScript reads as local time.
- The API sends no CORS headers any more (it allowed `*` with credentials). The web client comes from the same
  nginx and origin; in development the dev server proxies the API paths (WEB_TOOLING.md, section 8). A browser
  application on another origin gets CORS at nginx (DEPLOYMENT.md, "Web client and other clients").

### Added

- `GET /users/{id}/sessions` (`user.view`, administration): a user's sessions, newest first, live only unless
  `include_ended=true`. Each has `status` (`online` / `idle` / `ended`), computed when read, and for ended ones
  `end_reason` (`logout`, `expired`, `idle_timeout`, `revoked`) and, for revoked ones, `revoke_cause`
  (`account_deactivated`, `account_archived`, `certificate_changed`, `ended_by_admin`). The cause describes what
  made the server end the session; the account itself can be unchanged (a new certificate, an administrator).
- `POST /users/{id}/sessions/end` and `POST /users/{id}/sessions/{session_id}/end` (`user.view` + `user.update`,
  administration): revoke all live sessions / one session (`ended_by_admin`); the account stays as it is.
  New codes: `session_not_found` (404), `session_already_ended` (409, `end_reason`).

### Fixed

- `PATCH /users/{id}` validated `role_ids` after committing the other fields: `role_not_found` or
  `role_archived_not_assignable` left the rest of the PATCH saved. Roles are now checked before anything is written
  and replaced in the same transaction.
- `POST /users/{id}/archive` ends the user's sessions in the transaction of the archive flag, like deactivation.

### Database

- Migration `015_session_end_state`: `user_sessions.end_reason`, `user_sessions.revoke_cause`, index on
  `ended_at`; `user_sessions.is_active` is dropped (it duplicated `ended_at` and read like a row lock). Inactive
  rows without `ended_at` get `ended_at = last_activity`; their `end_reason` stays null.
- Migration `016_session_certificate_binding`: `user_sessions.certificate_fingerprint_hash` (SHA-256 of the
  certificate fingerprint). Sessions opened before stay unbound until they end.
- `user_sessions.expires_at` is now when the session ends unless a request comes; requests move it.
- Settings: `security.session_expire_hours` and `security.refresh_token_expire_days` are replaced by
  `security.session_idle_timeout_minutes` (30) and `security.session_max_hours` (0: no hard limit) (ENV.md).
  `security.allowed_origins` is gone with CORS. `app/config.toml` and `.env.example` carry the new keys only.
- Startup reports every setting no model declares, from `config.toml` or a `MYSETTINGS_*` variable:
  `WARNING: unknown setting security.session_expire_hours is ignored`; remove such keys from deployed `.env` files.
- `.env.example`: the admin certificate fingerprint is SHA-1 (`openssl x509 -fingerprint -sha1`), as nginx reports it;
  the SHA-256 the template asked for could never match, and the admin could not log in through nginx.

### Deployment

- `nginx-app.conf` claims only the paths the API publishes (`/api/`, `/docs`, `/redoc`, `/openapi.json`,
  `/problems`, `/health`); `/` belongs to the server block in `nginx.conf`, where the web client build is
  configured (`root`, client-side routes fall back to `index.html`, 404 without a build).
  `tests/infra/test_nginx_conf.py` fails when an API route has no location.

## Client certificates checked by nginx; certificate replacement ends sessions

### Security

- `nginx.conf` had no client certificate verification and did not set the `X-SSL-Client-*` headers that
  `POST /auth/login` trusts in production: nginx passed the client's own headers through, so anyone could send
  `X-SSL-Client-Verify: SUCCESS` with the DN, serial and fingerprint of another user's certificate (public data)
  and log in as that user. Now port 443 requires a client certificate (`ssl_verify_client on`,
  `ssl_client_certificate`, `ssl_crl`), port 80 only redirects, and every location that proxies to the API sets
  the four headers from nginx's variables, replacing whatever the client sent. Verified against nginx 1.27:
  a forged header arrives as the real certificate's value, no certificate or a revoked one gets 400.
- nginx files: `nginx.conf` (server blocks), `nginx-app.conf` (locations, new, shared with the e2e stack),
  `nginx-proxy.conf` (API proxy headers, new). DEPLOYMENT.md: install steps, "Client certificates (mTLS)".
  `tests/infra/test_nginx_conf.py` fails when an API location misses the headers or mTLS is off.
- nginx keepalive to the API and imgproxy works in every location (`proxy_set_header Connection ""` was set at
  server level, which nginx does not copy into locations that set their own headers). The unused WebSocket
  `Upgrade` lines are gone.

### Changed for API clients

- `PATCH /users/{id}` with a different certificate ends every session of the user (`end_reason` `revoked`,
  `revoke_cause` `certificate_changed`; audit `force_logout`), like deactivation: the old certificate's tokens
  answer 401 `session_expired`; the user stays as is and logs in with the new certificate. The
  same certificate uploaded again changes nothing. An administrator replacing their own certificate ends their
  own session as well.
- `POST /auth/login` (production) matches the certificate serial as nginx writes it: OpenSSL prints two hex
  digits per byte, so serial `0x0A1B2C` arrives as `0A1B2C` while the upload stored `a1b2c`. Every certificate
  with an odd number of hex digits in its serial was refused with `certificate_not_recognized`.

## Unexpected failures are 500 `internal_error`, not a domain code

A blanket `except Exception` turned every failure, bugs included, into a code that told the client something it
could act on. Those clauses are gone or catch only the failure they are about; the rest is the global 500
`internal_error` with an `error_id` in the server log.

### Breaking changes for API clients

- `PATCH /media/uploads/{upload_id}`: `upload_chunk_not_stored` (400) now means only that the transfer broke (client
  disconnected) or the disk refused the bytes. Any other failure answers 500 `internal_error`; the part file is
  truncated back to the offset in both cases, so resending from `GET`'s offset still works. Before, a server bug was
  a 400 and a client retrying on 400 looped forever.
- `POST /media/uploads/{upload_id}/complete`: `upload_complete_failed` is gone; an unexpected failure is 500
  `internal_error` (the session stays open, retry later). `media_store_failed` is unchanged.
- `POST /media/upload` and `POST /media/nginx-upload`: `media_upload_failed` is gone (500 `internal_error`).
- `POST /users/` and `PATCH /users/{id}`: `certificate_processing_failed` is gone. A file that is not a PEM or DER
  certificate is still 400 `certificate_invalid`; any other failure is 500 `internal_error`.
- `POST /auth/login` (mTLS / PKI): a database failure while looking up the certificate answered 401
  `certificate_not_recognized`; it is now 500 `internal_error`. `POST /auth/logout`: a database failure answered
  `session_already_invalidated`; it is now 500. `POST /users/{id}/archive` no longer reports success when ending
  the user's sessions failed (the user is archived either way; a session left live is ended the first time its
  token is used).
- `/search/*`: a failure to write the search audit entry fails the request (500) instead of being only logged.
- `database_constraint_violation` and `database_error` are gone (create / update of categories, signal types, tags,
  observations, media formats and users): an unexpected database error is 500 `internal_error` with its `error_id`.
  The status was 500 before too; only the code changes. Known constraints keep their codes:
  `username_or_certificate_taken`, `username_taken`, `certificate_taken`, `post_code_taken`, `data_too_long`.
- `post_code_taken` answers only when the unique index on the code refused the row; any other constraint failure of
  a post write was reported as "code taken" and is now 500.

### Backend

- Startup: a failing Alembic migration stops the startup. The `create_all` fallback, which created the missing tables
  and left the schema half migrated, is gone. It hid a real failure: `alembic.ini` resolved `script_location` and
  `prepend_sys_path` against the working directory, so a start from `app/` (the IDE run configuration) never ran a
  migration and got its tables from `create_all`. Both are now relative to `alembic.ini` (`%(here)s`) with
  `path_separator = os` (the legacy split on `:` cut `E:\...` in two). The first start after this applies every
  migration such a database missed, the data migrations included (`007` HTML entities, `010` permission renames).
  `001` no longer reads `media_files.thumbnail_path` when the table has no such column (built by `create_all` from
  the current models).
- Unique and length violations are recognised by the driver's error number (`api/shared/helpers/db_errors.py`:
  MySQL 1062 / 1406, sqlite message) instead of `str(exc)`, which carries the SQL and its parameters and depends on
  the server's message language. Seeding stops when the admin PKI credentials cannot be generated
  instead of silently skipping the admin user.
- Best-effort blocks catch only their own failure: `OSError` in the media manager (integrity check, cleanup,
  storage statistics), `ImportError` / `RuntimeError` for the optional `imageio_ffmpeg`,
  `NoInspectionAvailable` in the filter engine. A failed file move still removes the new media record whatever the
  error is; only an `OSError` becomes `media_store_failed`.
- The health check logs why the database check failed (the response still carries no error text).
- Removed unused code: `AuthService.cleanup_expired_sessions`, `CertificateParser.validate_certificate`,
  `app/backend/utils/security.py` (nothing imported it), the re-exports of `app/backend/utils/__init__.py`.

## API versions as folders, errors declared on the routes, FastAPI built-ins instead of workarounds

### Breaking changes for API clients

- Security: the `/search/*` routes returned raw table rows; `/search/users` exposed `pki_certificate_cn_hash`, `pki_certificate_serial_hash` and `pki_certificate_fingerprint_hash`. Each search now returns the response model of the entity's list route (`SearchResponse[UserResponse]`, `SearchResponse[TagResponse]`, ...): items have exactly the fields of `GET /users/`, `GET /tags/list-all`, and so on. OpenAPI: `SearchResponse` becomes one schema per entity (`SearchResponse_UserResponse_`, ...).
- `POST /categories/create`, `PUT /categories/{id}`, `POST /signal-types/create`, `PUT /signal-types/{id}` are documented with `CategoryResponse` / `SignalTypeResponse` instead of the table models `Category` / `SignalType` (same fields; `id` is no longer nullable).
- The 10 `GET .../filter-schema` routes are gone (users, posts, roles, observations, media, media-formats, categories, signal-types, tags, search). OpenAPI describes every filter: each list and search route now documents its query parameters with descriptions and types (they are FastAPI query models), and `sort_by` is an enum of the sortable fields of the entity.
- `sort_by` with a field that is not sortable answers 422 `validation_error` (it was silently ignored).
- `status_in` and `tag_ids` (observations list and search) are repeated query parameters: `?tag_ids=1&tag_ids=2` instead of `?tag_ids=1,2`. A non-numeric tag id answers 422 instead of 500.
- An id below 1 in a path (`/users/{user_id}`, `/users/{user_id}/roles`, every `/roles/{role_id}...` and `.../permissions/{permission_id}`) answers 422 `validation_error` (item code `greater_than_equal`, `parameter` + `location: path`) instead of 400 `user_id_invalid` / `role_id_invalid` / `permission_id_invalid`; those three codes are gone.
- Ids in bodies (`role_ids`, `permission_ids`, observation `tag_ids`) are positive integers in the schema; a value below 1 is the pydantic item code `greater_than` instead of `role_ids_invalid`, `permission_ids_invalid`, `tag_id_invalid`. Field codes gone with them: `role_ids_required` and `permission_ids_not_list` (never reachable: `min_length` and the list type are checked first) and the unused `end_before_start`.
- Unexpected failures of `GET /users/`, `GET /roles/`, `GET /roles/list-all-permissions`, `POST /auth/login`, `/auth/refresh`, `/auth/logout` and `GET /auth/sessions` answer 500 `internal_error` (with `error_id`) like every other route; the codes `users_list_failed`, `roles_list_failed`, `permissions_list_failed`, `authentication_unavailable`, `token_refresh_failed`, `logout_failed`, `sessions_list_failed` are gone. Fixed with it: `GET /roles/?include_deleted=true` without `role.archive` answered 500 instead of 403 `permission_required_for_action`.
- `POST /users/` and `PATCH /users/{id}`: `role_ids` is sent as one form field per role (`role_ids=1`, `role_ids=2`), the standard way to send a list in a form, instead of one field holding a JSON array (`"[1, 2]"`). The code `role_ids_not_json_array` is gone; an invalid id is a `validation_error` item at `#/role_ids/<index>`. OpenAPI documents the forms as `UserCreateForm` / `UserUpdateForm` (FastAPI form models) instead of `Body_create_user` / `Body_update_user`. Unknown form fields are still ignored.

### Changed for API clients

- 18 operations without inputs (`GET /auth/me`, `/auth/sessions`, `/auth/route-access`, the `filter-schema` routes, `/media/formats`, `/media/statistics`, `/media/posters/status`, `/observations/report/types`, `/roles/list-all-permissions`) now also list 422 `validation_error`: the version router declares it for all of its routes. Only their error union widens.
- `FieldError.pointer`, `.parameter` and `.location` are optional members in OpenAPI (absent when not set) instead of nullable ones; the bodies never carried `null`. The generated type becomes `pointer?: string`.
- `PATCH /media/uploads/{upload_id}` documents its `Upload-Offset` header as a parameter.
- `GET /auth/route-access` lists the routes of the API version it is called through (all of them today).
- No path, method, tag or operationId changed.

### Web tooling: stock FastAPI + openapi-typescript + TypeScript only

- The contract is one file, FastAPI's OpenAPI document: `api-contract/openapi.json` (committed) or `GET /openapi.json`. Gone: `problems.json`, `python -m app.backend.api_contract export|check|lock`, `api-contract/problems.lock.json`, `scripts/check-i18n.mjs`. `python -m app.backend.api_contract` only writes `openapi.json`.
- OpenAPI no longer injects the `Problem` and `ProblemCode` schemas: every problem type is still a component `<Code>Problem`, and `api-contract/web-kit/src/api/client.ts` derives `Problem` / `ProblemCode` from them with plain TypeScript. `FieldErrorCode` is generated from the model (`FieldError.code` is `FieldErrorCode | string`).
- Translations are checked by `tsc`: a locale `satisfies Messages` (`web-kit/src/i18n/messages.ts`) fails on a missing code (TS2741) and on a code the API no longer has (TS2353). Verified with openapi-typescript 7.13, TypeScript 5 and openapi-fetch 0.17 on a clean project. The placeholder check of the old script is not replaced; see WEB_TOOLING.md section 5.

### Backend

- `tests/api/test_parallel_versions.py` proves the version model: a second version with its own module on its own prefix runs next to v1, operationIds stay unique (FastAPI's `generate_unique_id_function` per include), each handler returns URLs of its own version, `/auth/route-access` lists the caller's version only, a route published twice in one version is rejected.
- Layout: `app/backend/api/v1/` holds the v1 handler modules (the folder is the version), `api/shared/` the request / response models and helpers, `api/system/` health and the problem pages; `app/backend/routes/` is gone. `api/v1/__init__.py`: `V1 = PublishedVersion(APIVersionRoutes.V1, auth, users, ...)` (`api/versioning.py`) builds the version router, rejects a route or operation published twice and gives full paths: `V1.path(PostRoutes.POST_BY_ID, post_id=7)`. Versions are self-contained and run in parallel; CLAUDE.md, "Routes and API versions".
- `enums/routes.py`: plain `str` Enums; collection roots are `ROOT` members of their own group; `/docs`, `/docs/oauth2-redirect`, `/redoc`, `/openapi.json` come from `DocsRoutes`. Removed members no route used: `MediaRoutes.MEDIA_BY_ID`, `SystemRoutes.ROOT`, `STATIC`, `FAVICON`.
- Errors in OpenAPI: every route declares its problems with `responses=problems(...)`; internal_error is declared on the app, the 401 set and validation_error on the version router. The static call graph of `openapi_problems.py` is gone; the `openapi()` hook only moves error content to `application/problem+json` and adds framework problems. A session fixture fails the test run on any problem the app answered that its operation does not declare.
- `require()` returns a `Require` that is the FastAPI dependency itself (no closure with a marker attribute). `AuthContext.session_id` replaces `request.state.session_id`; the logout fallback to the body's `session_id` works again. One JWT check (`AuthService.verify_token`). `helpers.audit_helper.client_info(request, auth)` replaces 7 copies of the audit fields; the client address is `request.client.host` (uvicorn `--proxy-headers`).
- Framework errors are mapped by status, the route access map is built on first use, request headers are `Header()` parameters, the report is a plain `Response`, upload helpers live in `api/shared/helpers/upload_helper.py`.
- Search audit entries store the real request path (it was hard-coded as `/api/v1/search/<entity>`, wrong for `signal_types` and `media_formats`).
- Removed dead code: `filters/base.py`, `search_request.py`, a second `ObservationFilterParams`, unused validator models, unused audit contextvars, `AuditedSession`, the `SELECT 1` on every request (the engine has `pool_pre_ping`), commented-out routes, unused imports.
- Fixed imports of `AuthErrorCode` / `AccessErrorCode` from `enums.general` (they live in `enums/errors.py`); the app did not start.

## Locked error contract and web tooling

### Changed for API clients

- `GET /media/statistics` no longer returns `storage_path` (the absolute path of the media directory on the server).

### Added for API clients

- `python -m app.backend.api_contract export --out <dir>` writes `openapi.json` and `problems.json` (every problem code with status, title, detail and typed params, the field error codes, pydantic's built-in codes) for the web tooling, without a running server.
- `WEB_TOOLING.md` with starter files in `api-contract/web-kit/`: openapi-typescript 7 + TypeScript 5 strict + openapi-fetch 0.17 setup, compile-time contract checks, a translation check (`check-i18n.mjs`: missing translations, placeholders that are not params, `--fill`). Every step was run on a clean project.

### Backend

- `api-contract/problems.lock.json` locks the error contract: codes, their status and params, the codes of every operation (by operationId, never Python names). `tests/api/test_api_contract.py` fails on any difference with a report of what breaks the web client; `python -m app.backend.api_contract check` prints it, `lock` accepts an intended change.

## Errors as RFC 9457 Problem Details, documented in OpenAPI

Error bodies had four shapes under `detail`: a string (most 400 / 404 / 409), a FastAPI list (422), `{code, message, ...}` (401 / 403) and `{message, ...}` without a code (media, uploads, role delete). The web client could only tell most errors apart by their English text, and `/docs` documented none of them.

### Breaking changes for API clients

- Every error, whatever the status, is an RFC 9457 problem with `Content-Type: application/problem+json` and the members at the top level of the body (no `detail` wrapper any more):
  - `type`: URI of the problem type, `<origin>/problems/<code>` (or `settings.app.problem_base_url` + `/<code>`); it opens the documentation of the type;
  - `title`: fixed summary of the problem type; `status`: the HTTP status; `detail`: English text of this occurrence; `instance`: path of the request;
  - `code`: the key of exactly one message in the web localization package, never a category;
  - every other member is a param of the message (`post_id`, `name`, `offset`, `max_file_size_bytes`, ...), typed per code in OpenAPI. An optional param is left out, never `null`. 403 keeps `required` / `missing`.
- 422 (any request validation: body, query, path, form, JSON syntax, and the checks the routes make on single values) is the `validation_error` problem with `error_count` and `errors: [{code, detail, pointer | parameter + location, <params>}]` instead of FastAPI's list `[{type, loc, msg, input, ctx}]`. `pointer` is a JSON Pointer into the body (`#/username`); query, path, header and cookie values come as `parameter` + `location`. The submitted value is never echoed back. Built-in checks keep pydantic's codes (`missing`, `string_too_short`, `int_parsing`, `json_invalid`, ...); the rules of the API have their own (`username_reserved`, `value_null`, `role_ids_duplicate`, ...), without the "Value error, " prefix.
- Unknown route: 404 `route_not_found`; wrong method: 405 `method_not_allowed` (with `Allow`); unparsable form body: 400 `body_parse_error`; any other framework status: `type: about:blank` with the status phrase as `title`; any unhandled exception: 500 `internal_error` with an `error_id` that is in the server log, never the exception text. Every 401 carries `WWW-Authenticate: Bearer`.
- 403 codes split so that each names one message: `not_owner` becomes `observation_not_owner`, `media_not_owner` or `upload_session_not_owner`; the `include_deleted` check answers `permission_required_for_action` (`permission`, `action`) instead of `permission_denied`. `admin_required` reads "Administrator access required". `post_access_denied` / `post_write_denied` carry `post_id` and `resource_type`. 401 codes are unchanged (a refresh token sent as bearer still answers `invalid_token`); `session_not_found` was never sent and is gone.
- Params renamed where they clashed with RFC 9457 members or were shorter than 3 characters: `status` became `session_status` (closed upload session), `observation_status` (media of an inactive observation) and `thumbnail_status` (failed poster); `tz` became `time_zone`.
- No response carries server internals any more: uploads no longer return the service error text (it could name the temp file path or the storage error), a closed upload session no longer returns `error`, the health endpoint no longer names the client host.
- Media uploads: the 415 codes tell the reason apart (`media_type_unknown`, `media_extension_not_accepted`, `media_extension_dangerous`, `media_content_type_not_accepted`, `media_content_type_extension_mismatch`), always with `media_type`, `accepted_content_types`, `accepted_extensions`. A chunk 413 answers `upload_chunk_too_large` (`max_chunk_bytes`) or `upload_chunk_overrun` (`expected_size`) with the `offset`. A storage failure answers 500 `media_store_failed` instead of 400; too many concurrent stores answers 503 `media_uploads_busy` instead of 400 and no longer aborts a resumable session (retry `complete`). `UPLOADS.md` lists the codes per step.

### Documentation for API clients

- `/docs`, `/redoc` and `/openapi.json` document, for every operation and status, the exact problem types it can answer (`oneOf` with discriminator `code`, one component schema per problem type with its params typed, `title` / `status` / `code` as constants). They are derived from the code of the route, its helpers and its dependencies, so they cannot drift. `components.schemas.ProblemCode` and `FieldErrorCode` list every code for the localization package; `Problem` is the union of all problem types.
- `/problems` and `/problems/{code}`: HTML documentation of every problem type (status, title, detail template, params, operations that answer it); this is what `type` points to.
- operationId is the endpoint name (`update_post`) instead of `update_post_api_v1_posts__post_id__put`, so generated client functions get readable names.
- Success responses documented as they really are: `/media/{id}/download` and `/stream` (the file, 206 for Range), `/media/{id}/thumbnail` (image, or 202 with `Retry-After`), `/media/{id}/share` (202), `/observations/report` (xlsx), `PATCH /media/uploads/{id}` (204 with `Upload-*` headers), `Upload-*` and `Location` headers of the upload sessions; `UploadResultResponse` for the three upload routes, `StorageStatisticsResponse` for `/media/statistics`, `ReportTypeChoice` for `/observations/report/types`. No response is documented as JSON without a schema any more.
- `API.md`: the contract for the web client (errors, localization keys, validation pointers, 401 handling, openapi-typescript and openapi-fetch). The generated types were checked with openapi-typescript 7 and TypeScript 5 in strict mode: errors of an operation narrow by `code`, wrong params and codes fail to compile.
- New setting `app.problem_base_url` (`MYSETTINGS_APP__PROBLEM_BASE_URL`, `ENV.md`).

### Database

- No migration. Tests: `tests/api/test_error_contract.py` (catalog against RFC 9457, static rules, handler bodies), `tests/api/test_openapi.py` (generated document, real bodies validate against their problem schema), plus the updated route tests.

## Username and post code: validation errors, case, silent no-ops and 500s

### Changed for API clients

- `PATCH /users/{id}` with a body that is not `multipart/form-data` or `application/x-www-form-urlencoded` (JSON included) answers 415 with `Accept-Patch: multipart/form-data, application/x-www-form-urlencoded`. It used to answer 200 and change nothing, because the fields are form fields.
- `POST /users/`, `PATCH /users/{id}`: an empty certificate file answers 400 "Certificate file is empty" and a file over 5 MB answers 413, as documented; both answered 500 "Failed to process certificate file". `PATCH /users/{id}` with a certificate that belongs to another user answers 400 "Certificate already exists for another user" instead of 500.
- `PUT /posts/{id}`: `null` for `name`, `code` or `is_active` answers 422 ("Value cannot be null, omit the field to keep the current value") instead of 500; omit the field to keep its value. `description`, `region`, `city` still accept `null`.
- `POST /posts/`, `PUT /posts/{id}`: a `name` or `code` of spaces only answers 422 ("Value cannot be empty"); it was stored as an empty string.
- `POST /posts/`, `PUT /posts/{id}`: post code uniqueness ignores case on every database, as the MySQL unique index already did (`abc` answers 400 when `ABC` exists; a post can change only the case of its own code). A code taken by a concurrent request answers 400 "Post with this code already exists" instead of 500.
- `PUT /posts/{id}` sets `updated_at`; it kept the creation time.

- `POST /users/`, `PATCH /users/{id}`: a request that passes the form checks but fails the model rules (reserved username, characters outside `a-z A-Z 0-9 . _ -`, a value that gets too short once spaces are trimmed, duplicate or non-positive `role_ids`) used to answer 422 `{"detail": "Server side error"}`. It now answers the `validation_error` problem (see "Errors as RFC 9457 Problem Details"), e.g. `errors: [{"code": "username_reserved", "pointer": "#/username", ...}]`. A one-letter username answers `string_too_short` with `min_length: 3`.
- `POST /users/`, `PATCH /users/{id}`: `role_ids` that is valid JSON but not an array (`"5"`) answers 400 `role_ids_not_json_array` instead of 500.
- `username` keeps the case the client sent (`Ivan.Petrenko` is stored and returned as is); it was lowercased before. Existing usernames are unchanged. Uniqueness ignores case: `ivan.petrenko` answers 400 "User with this username already exists" when `Ivan.Petrenko` exists. A user can change only the case of their own username. Reserved names are rejected in any case (`ADMIN`).
- `PATCH /users/{id}`: a username taken by a concurrent request (unique index) answers 400 "User with this username already exists" instead of "Certificate already exists for another user" (MySQL) or 500 (sqlite).

### Database

- No migration. Tests: `tests/users/test_username_validation.py`, `tests/users/test_user_form_errors.py`, `tests/units/test_post_update.py`.

## Post presence without a stored connection status

Nothing kept the post connection fields up to date: `posts.last_connection_at` was never written, and `posts.connection_status` was only a manual value set through `PUT /posts/{id}`. Presence of a post is its home users' activity.

### Breaking changes for API clients

- Post responses (`GET /posts/`, `GET /posts/{id}`, `POST /posts/`, `PUT /posts/{id}`, `GET /search/posts`): `connection_status` and `stored_connection_status` are removed; a post has users online now when `online_user_count > 0`. `last_connection_at` is renamed `last_user_activity_at`: the latest activity of any home user (users whose `users.post_id` is the post), `null` when none has an active session.
- `PUT /posts/{id}` no longer accepts `connection_status`; the field is ignored like any unknown field.
- Post list and search filters: `connection_status` is replaced by `has_online_users` (`true`: posts with at least one home user online now, `false`: posts without); `last_connection_from` / `last_connection_to` are renamed `last_user_activity_from` / `last_user_activity_to`. `sort_by=connection_status` is removed and `sort_by=last_connection_at` is renamed `last_user_activity_at`.

### Database

- Migration `014_drop_post_connection_columns`: drops `posts.connection_status` and `posts.last_connection_at` with their indexes. Manually set values (`maintenance`, `error`) are lost; downgrade adds the columns back empty.
- Tests: `tests/auth/test_presence.py::test_post_presence_is_derived_from_home_users`, `tests/migrations/test_migrations.py::test_014_drops_post_connection_columns`.

## Observation counters of a post

### Added for API clients

- New `GET /posts/{post_id}/observation-stats` (`post.view` + `observation.view`), the only source of observation counters of a post; post responses carry none. Everything counts by `created_at`. Response: `all_time`, `last_24h` (the 24 hours before `generated_at`) and `period` with `date_from`, `date_to`, `group_by`, `tz` and `buckets`. Every figure is a pair `not_archived` / `archived`; the two never overlap (all observations = `not_archived` + `archived`). `archived` is `null` unless `include_archived=true`. It needs no `observation.archive`: the route returns counts, never archived rows, so `observation.view` is enough.
- Query: `date_from` / `date_to` (default the last 30 days, naive values are UTC), `group_by` = `day` (default, period up to 366 days) or `hour` (up to 31 days), `tz` (IANA zone of the buckets, default the server setting `settings.timezone.timezone`, UTC unless configured), `include_archived`. `buckets` lists every bucket of the period, empty ones included, with `start` / `end` in the zone; day buckets are calendar days of the zone. 400 for a reversed or too long period or an unknown zone, 404 for a missing post.
- Scope: administrators (`admin.true`) count any post, like `GET /statistics`; everyone else needs the post in their data scope (403 `post_access_denied`).
- `last_observation_at`: `created_at` of the latest not archived observation of the post (archived ones never count, `include_archived` or not). `days_without_observations`: calendar days in the zone `tz` between the date of `last_observation_at` and the date of `generated_at` (0 today, 1 yesterday, whatever the hour). Both `null` when the post has no observation.

### Changed for API clients

- `GET /statistics/`: observations are counted by `created_at` instead of `observed_at` (`total_in_period`, `deleted_in_period`, `by_status`, `by_post`).

### Database

- Migration `013_observation_count_index`: index `ix_observations_post_deleted_created` on `observations(post_id, is_deleted, created_at)`.
- Tests: `tests/observations/test_observation_counts.py`.

## Member count on posts

### Added for API clients

- Post responses (`GET /posts/`, `GET /posts/{id}`, `PUT /posts/{id}`, `GET /search/posts`) have a new `user_count` field: the number of active, not archived users whose home post (`users.post_id`) is the post. Users who only reach the post through `user_post_access` are not counted. `sort_by=user_count` is accepted on the post list. No database change (computed by a subquery).
- Test: `tests/auth/test_presence.py::test_post_status_is_derived_from_home_users`.

## Post and user records for administrators; statistics and upload sessions by scope

### Changed for API clients

- Post records (`GET /posts/`, `GET /posts/{id}`, `GET /search/posts`): an administrator (`admin.true`, the routes require `post.view`) sees every post, whatever their data scope. Everyone else still sees only the posts of their data scope. This covers the post record itself (name, code, status, presence); observations, media and reports of a post keep the data scope (`post.access_all`, home post, `user_post_access`). `PUT /posts/{id}` was already open to administrators for every post and now matches what they can read.
- `GET /statistics/` no longer requires `admin.true`, only `statistics.view`. Administrators get figures over every post as before. Everyone else gets them over their data scope: posts in scope, users whose home post is in scope, observations and media (and the poster queue) of those posts. The response has a new `post_ids` field: the posts the figures cover, `null` for every post. The description of `statistics.view` is updated by seeding.
- User records (`GET /users/`, `GET /users/{id}`, `GET /search/users`): the same rule. An administrator with `user.view` sees users of every post; `post_id` filters of an administrator never answer 403. Everyone else keeps the post scope. The user management routes (`PATCH /users/{id}`, archive / restore, roles, post access) were already open to administrators for every user.
- `GET /media/uploads` with `media.manage_any`: administrators list the sessions of every post, everyone else only the sessions opened for posts of their data scope (it used to list every post). Without `media.manage_any` the list stays limited to the caller's own sessions. Working on a session (status, chunks, complete, abort) keeps requiring write access to its post.
- `POST /media/{id}/thumbnail/regenerate` is an administration route (`admin.true`), so it keeps working for media of every post.
- Tests: `tests/auth/test_scope3.py::test_statistics_endpoint`, `tests/units/test_post_access.py::test_administrators_see_every_post_record_but_not_its_data`, `tests/units/test_post_access.py::test_administrators_see_every_user_record`, `tests/media/test_media_uploads.py::test_session_list_scope`.

## Several frequency bands per observation

An observation had one fixed rc set and one video set of frequency columns. Bands are now rows of `observation_frequencies` (`kind` = `rc` / `video`), any number per observation. No compatibility layer: the flat fields are gone from requests, responses, filters and reports.

### Breaking changes for API clients

- `POST /observations/create`: `frequency_min`, `frequency_max`, `frequency_center`, `video_frequency_min`, `video_frequency_max`, `video_frequency_center` are replaced by `frequencies: [{kind, frequency_min, frequency_max, frequency_center?, link_group?}]`, at least one band of any kind (422 otherwise). Per band: `frequency_min > 0`, `frequency_max > frequency_min`, 3 decimals; `frequency_center` defaults to the middle of the band (rounded to 3 decimals); `bandwidth` is always `frequency_max - frequency_min`, generated by the database. `link_group` (optional, >= 1) marks bands of one emitter inside the observation, e.g. rc and video of one drone.
- `PUT /observations/{id}` no longer changes frequencies; the removed fields are ignored like any unknown field. Use the band routes below.
- Observation responses (`/observations/*`, `/search/observations`): the eight flat fields `frequency_*`, `bandwidth`, `video_frequency_*`, `video_bandwidth` are replaced by `frequencies: [{id, observation_id, kind, link_group, frequency_min, frequency_max, frequency_center, bandwidth, is_deleted, created_at, updated_at}]`, active bands only, in creation order.
- List and search filters: `video_frequency_center_from` / `video_frequency_center_to` are removed; new `frequency_kind` (`rc` / `video`). `frequency_center_from/to`, `bandwidth_from/to` and `frequency_kind` must all hold for the same active band. `sort_by=video_frequency_center` is removed. `sort_by=frequency_center` sorts observations by the lowest center among their active bands that match the band filters (with `frequency_kind=video` it sorts by video bands). It is a correlated subquery per observation that no index can serve, so it is expensive on a large table: use it with narrowing filters and pagination.
- Report (`POST /observations/report`): one row per band; the observation columns repeat for each band. `rc_freq_part` lists rc bands, `video_freq_part` video bands, `all_fields` every band with the new columns "Тип частоти" and "Група" instead of the separate video columns. `video_frequency_center_from/to` are removed; `frequency_center_from/to` and `bandwidth_from/to` apply to the bands of the report's kind. The record counter shows bands and observations. `include_deleted` also includes archived bands.
- Report data scope: the report now applies the caller's post scope (`post.access_all` or home post plus `user_post_access`) like every other read; `post_ids` outside the scope answer 403 `post_access_denied`. It used to return every post to any administrator.

### Added

- `GET /observations/{id}/frequencies` (observation.view, post view access): bands of one observation. `include_deleted=true` (requires `observation.archive`) adds archived bands and allows an archived observation.
- `POST /observations/{id}/frequencies` (observation.view + observation.update): adds one band.
- `PUT /observations/{id}/frequencies/{frequency_id}` (observation.view + observation.update): partial update; `link_group: null` clears the group; when min or max changes without `frequency_center`, the center is recalculated. 422 when the result has `frequency_max <= frequency_min`.
- `POST /observations/{id}/frequencies/{frequency_id}/archive` and `/restore` (observation.view + observation.archive). Archive of an unknown or already archived band: 404; of the last active band: 409; restore of a band that is not archived: 409.
- All band routes follow the observation rules: owner or `observation.manage_any`, write access to the post, archived observation 404. Band changes lock the observation row (MySQL) and touch `observations.updated_at`. Audit `resource_type=observation_frequency`, actions `create`, `update`, `archive`, `restore`; observation audit rows carry the active bands in `frequencies`.
- Tests: `tests/observations/test_observation_frequencies.py`, `tests/migrations/test_migration_012_observation_frequencies.py`.

### Database migrations

- `012_observation_frequencies`: creates `observation_frequencies` (generated `bandwidth`, CHECK constraints, indexes `(observation_id, is_deleted)`, `(kind, frequency_center)`, `(frequency_center)`), copies every rc and video set of `observations` into one band each (`link_group = 1` when an observation had both), then drops the eight columns and their indexes. It stops before any change and lists the observation ids when a set cannot become a band (a center or one bound without the min/max pair, min <= 0, max <= min). Downgrade restores the columns from the first active band of each kind; further bands are lost.
- CHECK constraints are enforced from MySQL 8.0.16 (older versions parse and ignore them; the API validates the same rules).
- Rollout: deploy API and clients together, the old request shape is rejected.

## Sessions of deactivated users expire at once

Deactivating (`PATCH /users/{id}` with `is_active=false`) or archiving a user already ended their sessions. The check is now the same wherever the flag was changed, and the client learns the real reason.

### Changed for API clients

- Every authenticated request and `POST /auth/refresh` reject a deactivated account with 401 `account_deactivated` and an archived one with 401 `account_deleted` before looking at the session, so a client sees the account status instead of `session_expired` (which used to come first when the session had been ended). A refresh attempt with those tokens fails with the same codes: do not retry, send the user to login.
- A session still live for such an account (flag changed directly in the database, restored backup) is ended on the first request or refresh carrying its token, so it stops counting towards presence (`is_online`, `online_user_count`). Audit action `force_logout` with `details.reason` `account_deactivated` / `account_deleted`. (Since Audit log: the row is event `session.end`, action `end`, params `cause`.)
- `PATCH /users/{id}` with `is_active=false` ends the user's sessions in the same transaction as the flag change, after every validation of the request (certificate, roles): a rejected update no longer leaves the user logged out. Re-sending `is_active=false` for an inactive user is a no-op. Deactivating your own account answers 400, like archiving it.
- Reactivation (`is_active=true`, or `POST /users/{id}/restore`) does not revive ended sessions: old tokens keep answering 401 `session_expired`, the user logs in again.
- Tests: `tests/users/test_user_deactivation.py`.

## Resumable uploads (bad connections)

The one-shot upload routes fail as a whole when the connection drops. A new session-based upload sends the file in chunks at explicit offsets and continues from the last stored byte after any failure. Client contract with every status and what to do on it: `UPLOADS.md`.

### Added

- `POST /media/uploads` (media.view + media.create, post write access): opens a session for `{observation_id, media_type, original_filename, expected_size, content_type?, sha256?}`; format, declared type and per-format size are checked here (415 with `Accept-Post`, 413, 404, 403). 201 with the session (`id`, `received_bytes`, `expected_size`, `max_chunk_bytes`, `expires_at`, `urls`) and headers `Upload-Offset`, `Upload-Length`, `Location`.
- `PATCH /media/uploads/{id}`: one raw chunk (`Content-Type: application/offset+octet-stream`, `Upload-Offset` must equal the session's `received_bytes`). 204 with the new `Upload-Offset`; 409 with the real offset when it disagrees or another chunk is in flight; 413 above `storage.upload.max_chunk_bytes` (64 MB) or past `expected_size`; 410 when the session is completed, aborted or expired; 400 when the transfer broke mid-chunk (the file is truncated back to the previous offset). One writer per session, enforced with a database token.
- `GET` / `HEAD /media/uploads/{id}`: current offset and status (`Upload-Offset`, `Upload-Length`, `Upload-Status` headers; JSON on GET). `GET /media/uploads?status=&observation_id=`: the caller's sessions (media.manage_any: everyone's) for resuming after a reload.
- `POST /media/uploads/{id}/complete`: size check (409 with the missing bytes), optional sha256 (422, session aborted), then the same storage, format and probe path as the other uploads (415 / 413 abort the session). 200 with the usual upload response plus `upload_id`; idempotent for completed sessions.
- `POST /media/uploads/{id}/abort`: drops the bytes (409 for completed sessions).
- Sessions belong to their creator; `media.manage_any` may operate on any. Post write access is re-checked on every call. Open, abort and completion are audited (`resource_type=upload_session`).
- Expiry: `storage.upload.session_ttl_hours` (24) after creation; the media worker sweeps every `storage.upload.sweep_interval_seconds` (600), `python -m app.backend.media_tools expire-uploads` does it on demand. Part files live under `<upload_path>/_tmp/uploads/`.
- nginx: new location for `/api/v1/media/uploads` with `proxy_request_buffering off` and `client_max_body_size 64m` (`nginx.conf`).
- Upload responses of all three routes carry `upload_id` (`null` for the one-shot routes).
- Tests: `tests/media/test_media_uploads.py`; the Docker e2e uploads a video through a session with a simulated interruption.

### Database migrations

- `011_upload_sessions`: creates `upload_sessions` (guarded for fresh installs).

## Archive instead of delete; one permanent delete for roles

Nothing in the API removed data, but the permissions and routes were called "delete". They are now called what they do. The single operation that really removes rows is new, applies to roles only, and has its own permission.

### Breaking changes for API clients

- Permissions renamed: `user.delete`, `post.delete`, `observation.delete`, `role.delete`, `category.delete`, `signal_type.delete`, `tag.delete`, `media.delete`, `media_format.delete` are now `user.archive`, `post.archive`, `observation.archive`, `role.archive`, `category.archive`, `signal_type.archive`, `tag.archive`, `media.archive`, `media_format.archive`. Every role keeps exactly the grants it had (migration `010_archive_permissions` renames the rows in place). `include_deleted=true` on lists, searches and the report needs the matching `X.archive`. Display names and descriptions (`GET /roles/list-all-permissions`) now say "Архівування ..." and explain that data is kept.
- `role.delete` changed meaning: it is the permanent delete of roles (display name "Остаточне видалення ролей"). The old soft-delete row is renamed to `role.archive` by the migration, so no role keeps the new permission by accident; seeding creates the new row and grants it to the admin role only.
- Removed routes: `DELETE /users/{id}`, `DELETE /observations/{id}`, `DELETE /media/{id}`, `DELETE /categories/{id}`, `DELETE /signal-types/{id}`, `DELETE /tags/{id}`, `DELETE /media-formats/{id}` (405 now). Use the archive routes below.
- `DELETE /roles/{id}` is now the PERMANENT delete (see below). Clients that used it to hide a role must call `POST /roles/{id}/archive` instead.
- `is_deleted` is no longer accepted in any request body: removed from `PATCH /users/{id}` (form field), `PATCH /roles/{id}`, `PUT /observations/{id}` and `PUT /media-formats/{id}`. Roles and media formats answer 422 (unknown field), observations ignore it. Archived rows answer 404 on update until restored.
- Audit `action` for hiding a row is `archive` (was `delete`), for bringing it back `restore`; `delete` is written only by the permanent delete of roles (with `details.permanent = true`). Old audit rows are not rewritten.
- `MediaFileInfo` gained `observation_id` and `is_deleted`. Archiving a media file no longer unlinks it from its observation (needed for restore); `media_ids` of an observation leaves archived files out, `GET /media` never lists them.

### Added

- `POST /{entity}/{id}/archive` and `POST /{entity}/{id}/restore` for users, roles, observations, media, categories, signal types, tags and media formats. Requirements: `X.view` + `X.archive`; users, roles and the dictionaries are administration routes (`admin.true`); observations and media follow the ownership rules (owner or `observation.manage_any` / `media.manage_any`, write access to the post). Both answer the entity (`is_deleted` shows the new state). Archive of an unknown or already archived row: 404. Restore of a row that is not archived: 409. Archiving your own user: 400. The admin role cannot be archived (409). A signal type with live observations cannot be archived (400). Restoring a media format re-checks extension and alias collisions (400).
- `DELETE /roles/{id}` (`role.view` + `role.delete`, `admin.true`): permanently removes a role together with its `role_permissions` rows and its `user_roles` rows. Preconditions, each 409: the role is archived; no active user holds it (`detail.assigned_users` lists them; assignments of archived users are removed with the role); the built-in `admin` role is never deletable. 204 on success; the audit row keeps the role, its permission names and the removed assignments. The name becomes free for reuse.
- Seeding refreshes `display_name` / `description` of every permission from the code on each start.
- Tests: `tests/auth/test_roles_soft_delete.py` (archive lifecycle, permission split, permanent delete), `tests/migrations/test_migration_010_archive_permissions.py`, updated `tests/auth/test_scope3.py`, `tests/media/test_media_formats.py`, `tests/observations/test_observation_ownership.py`, `tests/observations/test_tags_on_observations.py`.

### Database migrations

- `010_archive_permissions`: renames the nine `X.delete` permission rows to `X.archive` in place (grants preserved). If a target name already exists, the grants of the old row are merged into it and the old row is dropped. Downgrade drops the permanent `role.delete` row with its grants and renames back.

## Observation Excel report: duration in minutes

- `GET /observations/report`, report type `all_fields`: the column `Тривалість (сек)` is now `Тривалість (хв)` and holds a numeric value in minutes with one decimal (150 s -> 2.5, 45 s -> 0.8). The filter summary rows `Тривалість від/до` show the same unit. The API still stores and filters `duration_seconds` / `duration_from` / `duration_to` in seconds; only the spreadsheet presentation changed.
- Tests: `tests/observations/test_observation_report.py`.

## Playback metadata for video and audio

A page needs to know whether the browser can play a file before it builds a player. The container type alone does not tell (an MP4 with H.265 has the same `video/mp4` as one with H.264), so the API now reads the stream headers with ffprobe and exposes the codec string `HTMLMediaElement.canPlayType()` expects.

### Added for API clients

- `MediaFileInfo` (media info, media lists, `media_files` inside observations, upload responses) gains `duration_seconds`, `video_codec`, `audio_codec` and `playback_type`. `playback_type` is the RFC 6381 string, for example `video/mp4; codecs="avc1.64001F, mp4a.40.2"` or `audio/ogg; codecs="opus"`; until a file has been probed it falls back to the bare `mime_type`, and for images it is `null`. `width` and `height` are now filled for video too. Recommended client flow: `video.canPlayType(playback_type)` before showing a player; when the answer is empty show the poster and a download button.
- Probing happens at upload (headers only, bounded, never fails the upload), during poster extraction for rows that lack it, and for existing files with `python -m app.backend.media_tools probe-missing`. Without ffprobe (Windows development with imageio-ffmpeg) the ffmpeg banner is parsed instead, which yields codecs and duration but no H.264 level.
- Tests: `tests/media/test_media_probe.py`; the Docker e2e checks the probed fields after a video upload.

### Database migrations

- `009_media_playback_metadata`: adds `media_files.duration_seconds`, `video_codec`, `audio_codec`, `playback_type` (all nullable, guarded for fresh installs).

## Accepted media formats (managed dictionary)

The upload allowlist is a table, `media_formats`, managed through the API like the other dictionaries. Each row is one Content-Type with its extensions, alias spellings and its own size limit in bytes. Uploads read the active rows; nothing is hard-coded any more.

### Breaking changes for API clients

- Uploads (`POST /media/upload`, `POST /media/nginx-upload`) accept only the active rows of `media_formats`. Seeded defaults: images `image/jpeg` (.jpg .jpeg), `image/png`, `image/webp`, `image/gif`, 50 MB each; video `video/mp4` (.mp4 .m4v), `video/webm`, `video/quicktime` (.mov), `video/x-matroska` (.mkv), limit `storage.max_file_size_gb`; audio `audio/mpeg` (.mp3), `audio/wav`, `audio/flac`, `audio/ogg` (.ogg .oga .opus), `audio/mp4` (.m4a), 1 GB each. Dropped from the old code list: bmp, tiff, avi, wmv, flv, raw aac, and `media_type=document`.
- A rejected format answers **415 Unsupported Media Type** (was 400) with `detail: {message, media_type, accepted_content_types, accepted_extensions}` and an `Accept-Post` header listing the accepted `Content-Type` values for that media type. Checked: the declared `Content-Type` (multipart part, or the request header on the nginx route; `application/octet-stream` means "detect from the bytes"; a declared type that belongs to another format than the extension is rejected too), the file extension, and the MIME type detected from the content.
- A file above the format's limit answers **413** with `detail: {message, content_type, max_file_size_bytes, file_size_bytes}`. `storage.max_file_size_gb` is now the server ceiling (nginx `client_max_body_size` must match); no per-format limit can exceed it.

### Added

- `GET /media/formats` (media.view): active formats grouped by media type (`id`, `content_type`, `extensions`, `label`, `aliases`, `max_file_size_bytes`), `media_types`, and `max_file_size_bytes` (the ceiling); the response also carries `Accept-Post`.
- Administration dictionary `/media-formats` (new permissions `media_format.view`, `media_format.create`, `media_format.update`, `media_format.delete`, held by the admin role): `GET /list-all` (filters `id`, `media_type`, `content_type`, `content_type_contains`, `label_contains`, `is_active`, `include_deleted` with media_format.delete; sortable by id, media_type, content_type, label, max_file_size_bytes, sort_order, is_active), `GET /filter-schema`, `POST /create`, `GET|PUT|DELETE /{format_id}`. Writes are administration routes (admin.true plus the granular permission), audited as `resource_type=media_format`. Validation: `content_type` must be lower-case `type/subtype` and start with `media_type/` (other spellings go into `aliases`); extensions are normalised to `.ext`; no extension or MIME spelling may belong to two live formats; `max_file_size_bytes` is capped by the ceiling. Soft delete; `POST /create` with a deleted `content_type` restores it, `PUT` with `is_deleted=false` (media_format.delete) too. `is_active=false` keeps a row but stops accepting it.
- `GET /search/media-formats` (media_format.view) with the same filters.
- Seeding inserts any missing default format at startup and never edits existing rows, so a fresh install and an upgraded one both get the list; changes made by administrators persist.
- Tests: `tests/media/test_media_formats.py`.

### Database migrations

- `008_media_formats`: creates `media_formats` (guarded for fresh installs). Rows are seeded by the application, not by the migration.

## Plain text in the API (no HTML entities)

Request validation used to run `html.escape` on every string, so names, descriptions, comments and aliases were stored and returned as `кур&#x27;єр`, `AT&amp;T`, `&quot;Північ&quot;`. The API speaks JSON: escaping for display is the client's job.

### Changed for API clients

- Every string in every response is plain text: `'`, `"`, `&`, `<`, `>` arrive as the characters the user typed. Rows that still hold entities from before this change are decoded on the way out (`PlainTextModel`, base of `SecureBaseModel`, `PostResponse`, `ObservationWithMedia`, `MediaFileInfo`, `SearchResponse`, auth responses), including nested projections and search `items`.
- `SecurityValidators.sanitize_string` no longer HTML-escapes input. Entities a client sends anyway (`&#x27;`, `&#39;`, `&amp;`, the malformed `&x27;`) are decoded before validation, so the SQL and script pattern checks see the real text. Clients must stop unescaping API values themselves, otherwise a legitimate `&amp;` typed by a user turns into `&`.

### Database migrations

- `007_unescape_html_entities`: data repair, decodes entities in `users.username_alias`, `posts.name/code/description/region/city`, `tags.name`, `categories.name/alias`, `signal_types.code/name/description`, `observations.comment`, `roles.name/display_name/description`, `media_files.original_filename`. Handles double-escaped values. A row whose decoded value would collide on a unique column is skipped and logged. No downgrade action.

### Tests

- `tests/api/test_plain_text.py`: decoding rules, validator behaviour, escaped rows through post, tag, observation list and search endpoints, new input stored without entities. `tests/migrations/test_migrations.py` covers the 007 repair and the unique-clash skip.

## Scope 4: media pipeline (thumbnails on demand, video posters, containers)

Thumbnails are no longer generated by the API or by the inotify + systemd watcher. imgproxy renders every size on demand from the original (images) or from a poster frame (videos) and nginx caches the result; a small media worker extracts the poster frames with ffmpeg.

### Breaking changes for API clients

- `GET /media/{id}/thumbnail` gained `size` (`small`, `medium`, `large`, `preview`; default `medium`) and `format` (`auto`, `jpeg`, `webp`; default `auto`, WebP when the client accepts it). A 202 answer (video poster not extracted yet) has an empty body, `Retry-After: 2` and an `X-Thumbnail-Status` header, and no longer triggers generation. A video whose poster extraction failed returns 409 with `{status, attempts, message}` instead of retrying forever; audio and documents return 422 as before. Images are always ready.
- `MediaFileInfo` (media info, media lists, `media_files` inside observations): `thumbnail_id` removed; added `thumbnail_status` (`ready`, `pending`, `processing`, `failed`, `unsupported`), `thumbnail_urls` (`small`, `medium`, `large`, `preview`: signed public URLs valid for `storage.thumbnail.url_ttl_seconds`, `null` until ready) and `poster_generated_at`. Put `thumbnail_urls` straight into `<img src>`: no bearer token and no per-thumbnail API call are needed.
- Upload responses (`POST /media/upload`, `POST /media/nginx-upload`) gain `thumbnail_status` and `thumbnail_urls`. Validation failures now return the real reason in `detail` (400). The multipart upload limit is `storage.max_file_size_gb` like the nginx path.
- `GET /media/{id}/download` lost the `validate_integrity` and `stream` query parameters; the file is served by nginx (X-Accel-Redirect) or a Range-capable `FileResponse`. `GET /media/{id}/stream` works for every media type and no longer returns 501 when nginx is disabled.
- `POST /media/{id}/thumbnail/regenerate` returns `{media_id, thumbnail_status, message}`; for images it is a no-op.
- `has_thumbnail` filter on media lists: images always match `true`; videos match `true` once the poster is ready.
- `GET /statistics/`: `media.posters` with counts by poster status.

### Added

- `POST /media/{id}/share` (media.view, post scope): `{size, format, ttl_seconds}` returns `{url, expires_at}`, a signed public thumbnail or preview URL that expires (capped by `storage.thumbnail.share_max_ttl_seconds`). Audited.
- `GET /media/posters/status` (administration, media.view): poster queue depth by status, worker heartbeats, `worker_alive`.
- `POST /media/posters/reconcile` (administration, media.view + media.update): `{retry_failed}` re-queues videos whose poster is missing or untracked, optionally the failed ones. Audited.
- Media worker `python -m app.backend.workers.media_worker`: claims pending videos, runs ffmpeg with a timeout, writes posters atomically, retries with backoff, reconciles on start, heartbeats to `worker_heartbeats`, stops cleanly on SIGTERM.
- Maintenance commands `python -m app.backend.media_tools cleanup-legacy-thumbnails | reconcile-posters | poster-status`.
- Deployment: `Dockerfile` (API and worker from one image), `docker-compose.yml` (application services only: api, media-worker, imgproxy on the host network; MySQL, nginx and the media directory stay on the host), `nginx-http.conf` (cache zone and upstreams) and rewritten `nginx.conf` for the host nginx (`/_thumb/` internal and `/t/` public cached locations), `systemd/watch-web-media-worker.service`, `DEPLOYMENT.md`.
- `requirements.txt` is now plain ASCII (it was UTF-16 with a corrupted tail) and no longer lists PyAV; `imageio-ffmpeg` added for Windows development.
- Settings: `storage.temp_path`, `storage.ffmpeg_path`, `storage.ffprobe_path`, `storage.imgproxy.*`, `storage.poster.*`; `storage.thumbnail` gained `preview_size`, `url_ttl_seconds`, `share_max_ttl_seconds`, `prewarm`. See `ENV.md`.
- Tests: `tests/media/test_imgproxy_signing.py`, `tests/media/test_media_thumbnails.py`, `tests/media/test_poster_jobs.py`, `tests/media/test_posters_ffmpeg.py` (skips without ffmpeg), legacy upgrade check in `tests/migrations/test_migrations.py`.
- End-to-end stack `tests/docker/compose.test.yml` with `tests/docker/e2e.py`: uploads through multipart and nginx offload, thumbnails through nginx (cache MISS then HIT, WebP negotiation), signed public URLs and tamper rejection, video poster extraction by the worker, Range downloads, the nginx-less proxy path.

### Removed

- `app/backend/services/thumbnail_generator.py`, `thumbnail_worker.py`, `systemd/media-watcher.*`, `systemd/thumbnailgen@.service`, `NGINX_THUMBNAIL_GUIDE.md`, the nginx symlink directory (`/protected_media`) and PyAV.
- Settings `storage.external_thumbnail_generation`, `storage.nginx_symlink_path`, `storage.thumbnail.enabled`, `max_concurrent`, `format`, `video_frame_position` (now `storage.poster.frame_position`).

### Changed

- Startup migrations and seeding are serialised across uvicorn workers with a MySQL advisory lock (`GET_LOCK('watch_web_schema_init')`). Before this, two workers ran Alembic at once and MySQL rejected one with a concurrent DDL error, which surfaced as a failed worker start.
- The application image sets `USER`, `LOGNAME` and `HOME` so the containers can run as any uid (the media directory owner) without an `/etc/passwd` entry; aiomysql otherwise fails on `getpass.getuser()`.

### Database migrations

- `005_video_posters`: adds `media_files.poster_status`, `poster_attempts`, `poster_locked_until`, `poster_worker`, `poster_generated_at`, `poster_error`, index `ix_media_files_poster_status`, table `worker_heartbeats`; queues every existing video (`poster_status = pending`). Guarded for fresh installs.
- `006_drop_legacy_thumbnails`: drops `media_files.thumbnail_path` and `thumbnail_error`.

### Rollout order

1. Install the new host nginx configuration (`nginx-http.conf` + `nginx.conf`, see `DEPLOYMENT.md`); set `IMGPROXY_KEY` / `IMGPROXY_SALT` and the matching `MYSETTINGS_STORAGE__IMGPROXY__*` values; start the imgproxy container.
2. Migrate (`python -m app.backend.migrations_manager migrate`), or let the API apply migrations on start.
3. Start the media worker (compose service `media-worker` or the systemd unit); it regenerates posters for every existing video.
4. Deploy the API. Remove the old `media-watcher` and `thumbnailgen@` units.
5. Run `python -m app.backend.media_tools cleanup-legacy-thumbnails` to delete the old `*_thumb_*.jpg` files.

## Scope 3: session expiry, soft delete of observations and users, statistics, dead routes

### Breaking changes for API clients

- Sessions now expire: a request or refresh with a session older than `security.session_expire_hours` (8 h) returns 401 `session_expired` and the session is closed. Previously the session lifetime was never enforced and a session lived as long as its refresh token.
- `include_deleted=true` on list and search endpoints (observations, report, users, roles, categories, tags, signal types) requires the matching delete permission (`observation.delete`, `user.delete`, ...), otherwise 403 `permission_denied` with the missing permission.
- Removed never-implemented route members: `AuthRoutes.CHANGE_PASSWORD`, `AuthRoutes.CERTIFICATE_VALIDATE`, the whole `ExportRoutes` and `SignalRoutes` groups, `PostRoutes` status/bulk/location/statistics/activity/regions/maintenance members and `ObservationRoutes` bulk-update/statistics. The `ExportJob` table stays untouched.
- `UserResponse` and the nested creator projections gain `is_deleted`.

### Added

- `DELETE /observations/{id}`: soft delete (observation.view + observation.delete, write access to the post, owner or observation.manage_any). Media stay attached. Restore with `PUT /observations/{id}` and `is_deleted=false`; changing `is_deleted` through the update requires observation.delete, and deleted observations cannot be edited otherwise (404).
- `DELETE /users/{id}` (administration, user.view + user.delete): soft delete, deactivation and session invalidation; own account cannot be deleted. Restore with `PATCH /users/{id}` form field `is_deleted=false` (re-activates the user); changing `is_deleted` requires user.delete.
- `PUT` and `DELETE /roles/{id}/permissions/{permission_id}`: grant or revoke a single permission (administration, role.view + role.update), audited, returning the role's permissions.
- `GET /statistics/` (administration, new permission `statistics.view`, held by the admin role): posts total/active/online, users total/active/online/deleted, observations in a period (default last 30 days) by status and by post, deleted observations in the period, media count and total size. Optional `date_from` / `date_to`.
- Tests: `tests/auth/test_scope3.py`.

### Security

- Session lifetime is enforced on every authenticated request and on refresh.

## Scope 2: presence, role soft delete, deleted tags, assignment uniqueness

### Breaking changes for API clients

- Posts are returned as `PostResponse` instead of the raw row: `connection_status` is now the effective status (`online` while at least one home user is online, otherwise the stored value), `stored_connection_status` carries the stored value, `last_connection_at` is the latest of the stored value and the home users' activity, and `online_user_count` is new. Search results for posts use the same shape.
- `PUT /posts/{id}` accepts `connection_status` with `offline`, `maintenance` or `error` only; `online` is rejected (422) because it is derived from presence.
- Filtering posts by `connection_status=online` matches posts with online users; other values match the stored status of posts without online users.
- `DELETE /roles/{id}` is a soft delete: the role disappears from lists, stops granting permissions immediately, cannot be assigned (400) and cannot be deleted again (404). `GET /roles/{id}`, `PATCH /roles/{id}` and `GET /roles/{id}/permissions` still work for deleted roles so they can be inspected and restored. Creating a role with the name of a deleted role returns 409.
- `GET /users/{id}/roles` and `/auth/me` no longer list deleted roles.
- Observation responses gain `tags: [{id, name, is_deleted}]` next to `tag_ids`. Updating an observation may keep already attached deleted tags; adding a deleted tag that was not attached is still rejected.
- Duplicate rows in `role_permissions` and `user_roles` are rejected by unique indexes.

### Added

- User presence: every authenticated request refreshes the session's `last_activity` (at most once per `security.activity_touch_interval_seconds`, default 60). A user is online when an active session was touched within `security.online_threshold_seconds` (default 300). Exposed as `is_online` and `last_activity_at` on `UserResponse` and on the nested `user` / `disappeared_by_user` projections of observations and media; `last_activity_at` and `online_threshold_seconds` on `/auth/me`.
- `GET /users?is_online=true|false` filter (also in the users search entity) and sorting by `last_activity_at`.
- Post presence: `online_user_count`, effective `connection_status`, derived `last_connection_at`; sorting by `online_user_count`.
- `GET /roles?include_deleted=true` and `PATCH /roles/{id}` with `is_deleted` to soft-delete or restore a role. `RoleResponse.is_deleted`.
- Observation report: deleted tags are marked with " (видалено)" in the tags column, and the header lists tag filters as names with ids instead of bare ids.
- Tests: `tests/auth/test_presence.py`, `tests/auth/test_roles_soft_delete.py`, `tests/observations/test_tags_on_observations.py`, migration 004 checks in `tests/migrations/test_migrations.py`.

### Changed

- Seeding restores the `admin` role if it was soft-deleted.
- `SimpleFilterEngine` accepts mapper-level column properties (presence values) as sortable fields.

### Database migrations

- `004_role_soft_delete`: adds `roles.is_deleted` (default false, indexed), removes duplicate `role_permissions` / `user_roles` rows keeping the oldest, and creates unique indexes `uq_role_permissions_role_permission` and `uq_user_roles_user_role`. Every step is guarded so it is a no-op on fresh installs where `002_sync_schema` already created these objects.


### Breaking changes for API clients

- `admin.true` no longer satisfies other permission checks. A user holding only `admin.true` is rejected on every route that requires a granular permission (403 `permission_denied` with the missing list). The seeded admin role holds every permission, so seeded admins are unaffected; custom roles must be reviewed.
- Administration routes (roles, permission catalogue, user create/update/roles/post-access, create/update/delete of categories, tags, signal types and posts, media storage statistics, thumbnail regenerate, observation report) now require `admin.true` in addition to the granular permissions (403 `admin_required` otherwise).
- Write routes require the matching view permission as well: `X.view` plus `X.create` / `X.update` / `X.delete`.
- Cross-post visibility now comes from the `post.access_all` permission and the `user_post_access` table, not from `admin.true`. Roles that relied on the admin bypass need `post.access_all` granted explicitly.
- Posts list and `GET /posts/{post_id}` are limited to the caller's post scope; other posts return 403 `post_access_denied`.
- A `post_id` filter outside the caller's scope on list and search endpoints returns 403 `post_access_denied` instead of being silently replaced by the caller's own post.
- `PUT /observations/{id}` and `POST /observations/{id}/disappeared` require ownership or `observation.manage_any` (403 `not_owner`). `DELETE /media/{id}` requires ownership or `media.manage_any`; deleting media of a non-active observation returns 403 `observation_not_active` unless `media.manage_any` is held.
- `GET /users/{user_id}` is allowed for the user itself and for users whose post is inside the caller's scope (403 `user_self_only` otherwise). `GET /roles/{role_id}` is administration only.
- 403 bodies are structured: `{"detail": {"code", "message", "required": {"all", "any", "admin"} | null, "missing": [...]}}`. Free-text 403 strings are gone.
- Refresh tokens are rejected as bearer tokens (401 `invalid_token`).
- Login, refresh and `GET /auth/me` responses gained `permissions`, `roles`, `is_admin`, `post_id` and `accessible_post_ids` (`null` means every post).
- `POST /observations/create` and `PUT /observations/{id}` return the same shape as the list (`ObservationWithMedia`) instead of the bare row, including `media_ids`, `tag_ids`, `user` and `disappeared_by_user`.
- Observation and media responses embed the creator as `user: {id, username, username_alias}` (`disappeared_by_user` on observations).
- Category DELETE requires `category.delete` (was `category.create`), signal type DELETE requires `signal_type.delete` (was `signal_type.update`), media search requires `media.view` (was `observation.view`).

### Added

- Step 5: `AuthContext` (permissions, roles, readable and writable post ids) loaded once per request by `get_auth_context`; all checks read it, no per-check queries.
- Step 6: `require(all=[...], any=[...], admin=True)` FastAPI dependency and `Require` specification (`app/backend/services/permissions.py`).
- Step 6: route access map generated at startup from the `require()` dependencies (`app/backend/services/route_access.py`).
- Step 7: context based `AccessControlService`: `resolve_post_scope`, `check_post_view`, `check_post_write`, `check_observation_ownership`, `check_media_ownership`, `check_user_visibility`.
- Step 9: `POST /api/v1/auth/check-permission` evaluates a requirement for the caller (`allowed`, `missing`, `admin_required`).
- Step 9: `GET /api/v1/auth/route-access` lists only the routes the caller may call, with their requirements.
- Step 9: `GET /api/v1/users/{user_id}/post-access`, `PUT` and `DELETE /api/v1/users/{user_id}/post-access/{post_id}` manage extra post access (`can_write`).
- Step 9: `UserPublicResponse` projection (`id`, `username`, `username_alias`) embedded as `user` / `disappeared_by_user` on observations and `user` on media.
- Step 11: pytest suite under `tests/` (in-memory sqlite, no MySQL needed): Require unit tests, auth contract, route access map, table-driven access matrix over every guarded route, post scope, ownership, seed re-grant, migration chain. Run with `venv\Scripts\python -m pytest`.
- Step 1: permissions `post.access_all` (cross-post data scope), `observation.manage_any` (edit observations of other users), `media.manage_any` (delete media of other users or of non-active observations).
- Step 1: `AccessErrorCode` enum for HTTP 403 bodies: `permission_denied`, `admin_required`, `post_access_denied`, `post_write_denied`, `no_post_assigned`, `not_owner`, `user_self_only`, `observation_not_active`.
- Step 1: route enum members `AuthRoutes.ROUTE_ACCESS`, `UserRoutes.USER_POST_ACCESS`, `UserRoutes.USER_POST_ACCESS_BY_POST` and literal `SearchRoutes` members for every search entity.
- Step 2: `UserPostAccess` model (`user_post_access` table): extra posts a user may read, optionally write (`can_write`).

### Changed

- Step 4: 401 and 403 bodies share the `ErrorResponse` schema (`detail.code`, `detail.message`, `detail.required`, `detail.missing`) and are documented on every router in OpenAPI.
- Step 5: `get_current_user` rejects tokens whose `type` is not `access`.
- Step 8: filter services take `access_post_ids` (a set of post ids) instead of a single `access_post_id`; observation and media filters eager-load the creator relationships.
- Step 9: every route declares its requirement with `Depends(require(...))`; the per-route table lives in the plan and in the route files themselves.
- Step 9: search routes use `SearchRoutes` enum members instead of string literals and share their requirement with the search filter schema endpoint.
- Step 3: seeding extracted into `seed_roles_and_permissions(session)`. On every startup (and `migrations_manager seed`) the admin role is re-granted every permission it does not hold, so administrative control cannot be lost permanently through role edits.

### Fixed

- Step 9: category DELETE, signal type DELETE and media search checked the wrong permission.
- Step 9: observation update and mark-disappeared had no ownership check.
- Step 3: the admin role could permanently lose permissions removed through `PATCH /roles/{id}`.

### Removed

- Step 10: `PermissionService` and its decorators (`require_permission`, `require_permissions`, ...), the admin-bypass methods of `AccessControlService` (`check_post_membership`, `check_resource_access`, `check_ownership_or_admin`, `check_combined_access`, `filter_query_by_post_access`, `check_role_membership`, `check_user_self_or_admin`, `get_user_post_filter`, `is_post_member`), and the unused `get_current_active_user` dependency.
- Step 1: unused `SearchRoutes.ENTITY` (`/{entity}`), replaced by explicit members.

### Database migrations

- Step 0: `001_relativize_media_paths` now skips itself when the `media_files` table does not exist yet (fresh installs).
- Step 0: new revision `002_sync_schema` reconciles any database with the current models: creates missing tables, adds missing columns (NOT NULL columns without a server default are added as NULLABLE and reported), creates missing indexes and unique indexes. It never drops or alters existing objects; downgrade is a no-op. Verified on the development MySQL database (no missing objects) and on an empty sqlite database (full schema created, second run is a no-op).
- Step 2: new revision `003_add_user_post_access` creates the `user_post_access` table with unique (user_id, post_id).
- Step 0: `migrations/env.py` honours the `WATCH_WEB_ALEMBIC_URL` environment variable so migrations can be run against another database (used by tests).

### Security

- `admin.true` is a gate for the administration area only. Data scope and ownership are separate permissions, so a role can be given administration access without cross-post data access and the other way round.
- Refresh tokens can no longer be used as access tokens.
- 403 responses no longer leak internal enum names in free-text messages.

### Production rollout

1. Back up the database.
2. Deploy the code and run `python -m app.backend.migrations_manager migrate` (applies `002_sync_schema` then `003_add_user_post_access`; both are additive). Starting the application does the same.
3. Run `python -m app.backend.migrations_manager seed` (or rely on startup) so the three new permissions exist and the admin role is re-granted everything.
4. Review custom roles: grant `post.access_all`, `observation.manage_any` or `media.manage_any` where the old admin bypass was relied on.
5. Verify `GET /api/v1/auth/me` for an administrator shows `is_admin: true` and the full permission list.
