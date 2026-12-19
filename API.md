# API for the web client

The OpenAPI document is the reference for every operation, field, parameter and problem code (Swagger at
`/api/v1/docs`); the permissions of each route are `GET /auth/route-access`. This file holds only what that document cannot express: flows, order, retries, state machines,
what to show when, and the duties of the client. Start with `WEB_START.md`; the typed client, the `Problem` union and
the translation checks are `WEB_TOOLING.md` (sections 2 to 5).

| URL | What |
|-----|------|
| `/api/v1/docs`, `/api/v1/redoc` | Every operation of v1: request, success responses, every problem it answers |
| `/api/v1/openapi.json` | The OpenAPI 3.1 document of v1 for generators (committed as `api-contract/v1/openapi.json`) |
| `/problems` | Every problem type (code, status, title, params) and the operations that answer it |

Every API version has its own document (`/api/v2/openapi.json` once v2 exists); a type name is unique within a version.

## Errors: RFC 9457 Problem Details

Two kinds of error reach the client, told apart by `Content-Type`:

| Response | Who answered | Handle it by |
|----------|--------------|--------------|
| `application/problem+json` | the API | its `code` and params (below) |
| any other content type with a 4xx / 5xx status | the infrastructure in front of the API (nginx: client certificate, request size, the API not reachable or too slow, file serving, too many logins or refreshes of one certificate) | the HTTP status only: a generic message per status; never parse the body |
| no response | the network | a generic connection message |

Every error the API makes is a problem, and the infrastructure never answers one. Where nginx and the API check the
same thing (body size, whether a file exists) the API decides, so the client gets the problem with its params.

Every response carries `X-Request-ID`, the infrastructure's own errors included: one id per request, in the nginx and
API logs. Show it with any error so a report can be matched; for a 500 it is also the body's `error_id`.

| Member | Use it for |
|--------|------------|
| `code` | The translation key. One code is exactly one message, never a group of messages |
| other members | Values for the translation (`post_id`, `max_file_size_bytes`, ...) and for client logic; typed per code. An optional member is left out, never `null` |
| `detail` | English text of this occurrence: the fallback when a translation is missing |
| `status`, `title`, `type`, `instance` | The HTTP status, the fixed English title, a link to the code's page, the request path |

The localization package needs one entry per code of:

- every problem: the `code` constant of each component schema `<Code>Problem` (`Problem["code"]` in TypeScript);
  `body_parse_error` (400) is declared on every operation with a request body;
- `components.schemas.FieldErrorCode`: codes of invalid values inside `validation_error`;
- pydantic's codes for built-in checks inside `validation_error` (`missing`, `string_too_short`, `int_parsing`,
  `enum`, ...; https://docs.pydantic.dev/latest/errors/validation_errors/); their params (`min_length`,
  `expected`, ...) are members of the item.

### Invalid input (422 `validation_error`)

```json
{"code": "validation_error", "status": 422, "error_count": 1,
 "errors": [{"code": "string_too_short", "detail": "String should have at least 3 characters", "pointer": "#/username", "min_length": 3}]}
```

- `pointer` is a JSON Pointer into the body (`#/frequencies/0/frequency_min`): map it to the form field.
- Query, path, header and cookie values come as `parameter` + `location` instead (`{"parameter": "page", "location": "query"}`).
- The submitted value is never echoed back.

### Free text

Every free-text field (names, codes, labels, descriptions, comments, a guide's title) follows one rule:

- It is stored and returned as the characters the user typed (trimmed; HTML entities a client sends are decoded
  first). Render it as text, never as HTML.
- Multi-line fields keep line breaks and tabs: every `description` and the observation `comment` (a textarea).
  Every other field is single-line (an input): it also refuses line breaks, U+2028 / U+2029 and the bidi controls.
- Control characters and lone surrogates answer `text_control_character` (ZWJ / ZWNJ are allowed); the length
  limit counts the decoded text. Script patterns (`<script`, `javascript:`, `onload=`, ...) answer `text_script_pattern`.
- There is no keyword list: "drop" or "select" is ordinary text. Fields with a grammar of their own (`username`,
  certificate labels) keep it.

### Lists and filters

- Filters are query parameters, combined with AND. A parameter the list does not know answers 422 (item code
  `extra_forbidden`), so a misspelt filter never widens the result unnoticed. Enum values outside the enum answer
  item code `enum`.
- A list value is a repeated parameter (`?statuses=active&statuses=disappeared`); a parameter that takes one value
  keeps its last value when repeated.
- Filters by the ids of related records are plurals (`post_ids`, `observation_ids`, ...); the singles they replaced
  (`post_id`, `status`, ...) answer 422 `extra_forbidden`. `id` and exact identifiers (`request_id`, `session_id`) stay
  single.
- Exact text filters and `*_contains` ignore case (`name=tag_b` finds `Tag_B`); `*_contains` matches `%`, `_` and
  `\` literally.

### Filters outside your rights

A list filter that names scope entities (`post_ids`, `group_ids`, `corps_ids`, `brigade_ids`; `parent_ids` of the
scope group list), on every list that takes one:

- Ids within the caller's rights stay, the others are dropped silently: the answer equals the request with only the
  allowed ids. A client that keeps an old selection after the user's rights shrank gets the part still allowed.
- A field none of whose ids is within answers 403 `filter_outside_scope` (`filter_name`: the field). Foreign,
  unknown, 0 and negative ids count alike, for every caller, and the body is the same whatever the ids: it never
  confirms that a post or group exists. Say that the selection is outside the user's access, not "you lack X".
- Each field stands alone: a `corps_ids` inside does not carry a `brigade_ids` wholly outside.
- With `placement` `recorded` (observation lists, the report, media lists) a unit is also within when it is recorded
  on an observation the list could show: a post that left a brigade keeps its old observations findable by that
  brigade, while the brigade itself stays hidden. With `placement` `current` only the current tree counts.
- Filters on column values (authors, statuses, codecs, `observation_ids`, `role_ids`, the audit log's `events`, ...)
  only narrow the rows already in scope, never 403. Routes of one record keep their own answers.

### Observation report filters (`POST /observations/report`)

- The body takes the filters of the observation list (the same plurals; no `id`, paging or sort) plus
  `observation_ids`, `report_type` and `band_rows`; the same values select the same observations as the list. An
  empty list answers 422 (item `too_short` on its pointer, `#/statuses`): leave the field out for no filter.
- `frequency_kind` other than the report type's kind (`rc` for `rc_*`, `video` for `video_*`) answers 422
  `report_kind_conflict`; `all_fields` takes any.
- `band_rows`: `matching` (default) makes the rows the bands meeting every band condition; `all` lets an observation
  in when one of its bands meets them all and makes every band it may show a row. Example: bands rc 100-110 and rc
  400-410, `frequency_center_from=300`: `matching` gives the 400-410 row, `all` both rows.
- With `include_deleted` archived bands match the band conditions too; the list matches active bands only, so an
  observation found in the report through an archived band may be missing from the list.

### Observation report file

The file is for people (Ukrainian, Kyiv time): offer the download. Its meta row "Ідентифікатор вивантаження" and its
custom document property `export_id` hold the response's `X-Request-ID`, the `request_id` of its audit row
`observation_report.export`. More than `reports.max_rows` (20000) band rows answer 422 `report_too_large`: narrow
the filters.

### Authentication (401)

Send `Authorization: Bearer <access token>` from `POST /api/v1/auth/login`.

- `invalid_token` (the access token expired): refresh with `POST /api/v1/auth/refresh`, then repeat the request.
- `session_expired`: the session ended (logout, idle timeout, the optional hard limit, revoked by the server); a
  refresh cannot bring it back: log in again. With a client certificate the login needs no user input, so the client
  can do it by itself.
- `token_certificate_mismatch`: the token belongs to a session opened with another client certificate, or its
  certificate stopped being active; log in again with a current certificate.
- `refresh_token_reused` (only from refresh): a used refresh token came again and the session ended: someone else may
  hold a copy. Log in again.
- `credentials_required`, `account_not_found`, `account_deactivated`, `account_deleted`, `invalid_refresh_token`: log
  in again. At login: `certificate_revoked` (the person needs a new certificate), `certificate_not_recognized`.
- `429` without a problem body from login or refresh: nginx, one client certificate sent more than its limit. Wait a
  few seconds plus a random part and try again, never in a loop. Nothing was done: the refresh token is still current.

**Session lifetime.** A session lives while it is used: it ends after `security.session_idle_timeout_minutes` (30)
without a request, and an optional hard limit since login may apply. Every refresh issues a new access and refresh
token, and a refresh token works once. A used token presented again (RFC 9700 section 4.14):

- the token the last refresh replaced, within `security.refresh_reuse_grace_seconds` (30) of that refresh:
  `invalid_refresh_token`, the session goes on with the newest token (two tabs refreshed at once: one gets 200);
- later, or any older token: `refresh_token_reused`, and the session ends for every tab;
- with another client certificate than the session's: `token_certificate_mismatch`, and the session ends.

Keep only the latest refresh token and make the refresh single-flight across the app's tabs (one refresh at a time,
the others wait for its tokens, e.g. with `navigator.locks.request`): the grace window only forgives the race. A
client that lost the answer of a refresh may retry within that window, then logs in again.

### Not allowed (403)

The body adds `required` (`{all, any, at_root}`) and `missing` (permissions the user lacks). `all` and `any` count
permissions held anywhere; `at_root` lists those the route needs in effect at the root (it acts on the whole system),
where a grant further down does not count. `GET /auth/route-access` tells in advance which routes the user may call.
`post_access_denied` / `post_write_denied` name the post (`post_id`): the permission is held, but not in effect there.
For `filter_outside_scope` the `missing` list is fixed per list, whatever the ids: never present it as the reason.
`no_post_assigned`: the permission is held, but in effect at no post (for example only at a scope group without
posts); word it as "no post in your reach", not as a missing assignment.

### Server errors (500 `internal_error`)

The body carries `error_id`, the request id; the server log has it once, with the details. Show it to the user.

### Overload (503 `database_busy`)

Any route may answer 503 `database_busy` with `Retry-After` when no database connection was free within a few
seconds: nothing was done. Wait at least `Retry-After` plus a random part (so many tabs do not come back together) and
repeat; a write is safe to repeat. Show a short "busy, retrying" note rather than an error after the second try.

### Concurrent change (503 `database_conflict`)

Any route, a `GET` included, may answer 503 `database_conflict` with `Retry-After` (1 s) when the database stopped the
change because it crossed another one made at the same moment (a deadlock): nothing was stored. It is rare and no sign
of load. Repeat the same request after `Retry-After` plus a random part of up to a second, and show an error only after
the third answer in a row. Repeat it as sent, with the same `Idempotency-Key` where the route takes one; a form that
states where it saw a record ("A move during work") gets the ordinary answer of a stale form if the other change won.
The server never repeats a request itself (only `POST /observations/create`, once). Uploads: UPLOADS.md.

## Authorization: pages, buttons, scope

Access is role assignments: a user holds a role at one node of the scope tree (the root, a scope group, a post), and
it applies to that node and everything below it. Assignments add up; there is no administrator flag. A write needs the
view permission of the record next to the write permission, both in effect where it acts.

The login, the refresh and `GET /api/v1/auth/me` carry what the interface is built from (each field is described in
the schema):

- **Pages** follow `user_type` (a position, never a place). The API never authorizes by type: a page still checks
  its buttons.
- **Menu**: `permissions` (held at some node) and `system_permissions` (administration of the whole system).
- **Buttons at post 7**: `root_permissions` plus `post_permissions["7"]` (a post missing there has `root_permissions`
  only). **At group 3**: `root_permissions` plus `group_permissions["3"]`. Show an action on the data of a post
  (create an observation, upload, archive) when its permission is in effect there.
- Lists need no filtering in the client: the API answers only the rows where the permission is in effect.
  `POST /auth/check-permission` answers the same question on the server.

Media of an observation follow `media.view`, not `observation.view`. Every `ObservationWithMedia` carries `media_ids`
only where `media.view` is in effect at the observation's post; elsewhere the member is absent (never null, and never
`[]`, which means an observation without files). A list decides per row. Show the media part only when it is there.

An assignment change applies to the user's next request; the fields above are as fresh as the last login, refresh or
`/auth/me`, so read `/auth/me` again after changing the current user's access (events: `rights_changed`). A type
change ends every session of the user (`session_expired`): the new pages come with the next login.

### One media file by id

Every route that takes a media id answers as a route of one observation does, in this order: whether the id exists
(404 `media_not_found`); then where the caller's permissions are in effect, whatever the state of the media and
whatever the request headers (`media.view` at the post of its observation, then the route's write permission there,
then ownership; the 403 is the one the observation routes answer); then the state (409 `post_archived`, then archived:
404). The upload and attached-media routes follow the same order (UPLOADS.md).

An id carries no information: a 404 says only that there is nothing to show for it (unknown or archived: never present
it as "deleted"), a 403 that the media is outside the caller's access, exactly as for an observation of that post.

### Scope picker and assignments

- `GET /scope-groups/tree` is the part of the tree the caller sees. The root itself is not in it: offer the root when
  the caller holds the permissions there (`root_permissions`).
- An assignment at a node the caller cannot see stays in `GET /users/{user_id}/assignments` with the node hidden
  (`scope` null, `node_visible` false). Show it as "another unit" with its role; it can still be removed when the
  caller's permissions cover it. The caller's own assignments are always shown in full.
- Offer only roles the caller may grant: a role whose permissions they hold at that node (the root for a system role,
  with `user.update` there) and that fits the boundary of the user's type (`tree_boundary`, `system_boundary` of
  `GET /user-types/`). Tree roles go through `/assignments`, system roles through `/system-assignments`.
- Built-in roles are read-only: `POST /roles/{role_id}/clone` makes an editable copy.

### The last administrator

One effective administrator (an active user of the type `system_administrator` holding its built-in roles and, where
login needs a certificate, an active one) must remain. A change that would take the last one away answers 409
`last_admin_required` and changes nothing: say that another administrator must exist first. An administrator taking a
role or their type from themselves answers 409 `cannot_remove_own_admin`, whoever else remains.

### Corps and brigades

Corps > brigade > post; a brigade is optional. Corps and brigades are scope groups with a `kind` (`corps`, `brigade`;
plain groups are `group`): a role at a corps or brigade covers everything below it. `scope_group.*` manages the units,
`post.*` what happens to their posts. A write on a group needs its permission covering the group's parent:

| Holder of `scope_group.*` at | Manages |
|---|---|
| the root | every corps, brigade and plain group |
| a corps | the brigades of that corps (create, rename, archive, restore, move between corps it covers); not the corps itself |
| a brigade | nothing of the structure; not the brigade itself |
| a plain group | the plain groups inside it; not the group itself |

Show the buttons of a group when the permission is in effect at its parent: for a corps or a plain group directly under
the root that is `root_permissions` only; for a brigade or a nested plain group `root_permissions` plus
`group_permissions[<parent id>]`.

A move is an access change for the people at the destination: whoever holds a role at the new corps, brigade or group
gains it over the moved posts and their home users, and those at the old place lose it. An archive with
`cascade=false` moves the unit's posts up, which changes access the same way. Who may move is decided by the mover's
own rights only.

A user's home node is a post or a scope group of any kind, never both (the rules: `PATCH /users/{user_id}`). Nothing
counts the users homed at a group: `PostResponse.user_count` counts the home users of that post only.

`ObservationWithMedia.corps` and `.brigade` are where the post was when the observation was created (never changed;
the names are today's). Observation, report and media filters `corps_ids` / `brigade_ids` take `placement`:
`recorded` (default) or `current` (where the post is now). Example: a post moved from brigade 10 to brigade 20 in June;
for March, `brigade_ids=10` finds its March observations with `recorded` and not with `current`. Access still follows
today's tree: a caller with a role at brigade 10 only no longer sees that post, whatever the placement; a caller with
a role at the post may still filter by `brigade_ids=10` with `recorded` ("Filters outside your rights").

## Workspaces

A workspace is the node of the scope tree the web is working in: a post, a scope group or the root. It is a
convenience of the screen, never a right: it grants nothing and filters nothing. Every request is checked by the
caller's own permissions exactly as without it.

**The switcher.** `GET /api/v1/auth/workspaces` lists the nodes the caller can open, one level at a time (`parent`).
When `switcher` is false, show no switcher: the home node is the workspace. An item's `permissions` are hints for what
to show as enabled; never decide access from them, the route answers 403 where a permission lacks.

**The headers**, optional on every operation behind authentication (not login, refresh or the event stream):

| Header | Value | Meaning |
|--------|-------|---------|
| `X-Workspace` | `root`, `g:<id>`, `p:<id>` | The node the client works in; recorded in the audit rows the request writes |
| `X-Workspace-Mode` | `work` (default), `view` | `view` refuses writes (below); it needs `X-Workspace` |

- A malformed value is 422 (`workspace_invalid`, `workspace_mode_invalid`, `workspace_required`).
- A node the caller cannot open is 403 `workspace_access_denied`, one body whatever the reason. Once a stored workspace
  stops being openable (rights changed, the node archived) every request answers it while the header is sent,
  `GET /auth/me` and logout included: on that code drop the header and choose again from `GET /auth/workspaces`.
  `rights_changed` and `scope.changed` are the hint to check.
- Never infer a filter from the workspace. The API does not narrow a list, a count or a report by it: a screen that
  shows one post sends `post_ids` itself, and a screen that shows everything the caller may see sends nothing.
- The media stream (`/stream`) is authorised through a 30 s nginx cache whose key has no `X-Workspace`: build nothing
  on the header being checked there.

**View mode.** `X-Workspace-Mode: view` makes the screen read-only: a request that is not GET, HEAD or OPTIONS answers
403 `workspace_read_only` before anything is written, unless its operation carries `x-workspace-read: true` in the
OpenAPI document (a POST that only reads). Read the marker from the document (to keep such a button enabled in view
mode) and treat `workspace_read_only` as "this screen is read-only", not as a missing permission. A share link is not a
read: it hands out a URL that works without a token.

**In the audit log** an entry written with `X-Workspace` names the node as `workspace`, next to `scope` (where the event
happened), and only where the reader may be told of the node.

## Real-time events

`GET /api/v1/events/stream` tells the web client, within about a second, that something it shows has changed. It is a
hint to refetch through REST: never data, never history. Everything keeps working without it (events off, HTTP/1.1, a
lost stream): the client then refetches as it would anyway. The starter `api-contract/web-kit/src/api/events.ts` does
all of the below (WEB_TOOLING.md section 11).

### The route

One stream per tab, read with `fetch` (`Authorization: Bearer`, `Accept: text/event-stream`; `EventSource` cannot send
the token), and only over HTTP/2: on HTTP/1.1 a browser holds 6 connections per server, and at 6 tabs every request of
the app hangs.

| Answer | Meaning | Client does |
|---|---|---|
| `200` `text/event-stream` | The stream | Read it |
| `204` | Events are off on this server | Stop until the page reloads; keep working on refetch |
| `401` problem | As any request | Stop; the normal authentication flow decides. Never reconnect in a loop on a 401 |
| `503` problem `event_stream_capacity`, `Retry-After` | The server is full, stopping, or its event hub has not started yet | Back off, at least `Retry-After`; keep working on refetch |
| `429`, `502`, `503`, `504` without a problem body | nginx: too many streams of one certificate (32), too many connects, the API restarting | Back off by status |

Every message is one block (`id:`, `event:`, `data:` one line of JSON, `retry:`); all are one union,
`components["schemas"]["StreamMessage"]`, discriminated by `type`. Each member's schema says when it is sent and to
whom. A new type is added to the union: the exhaustive `switch` of the web client then fails to compile until it
handles it.

### The administration

Every page of the administration (users, their roles, certificates and sessions, roles, dictionaries, guides) is built
on these events plus a refetch, never on polling alone. An event names ids and enum values only; one event per
operation, sent in the transaction of the change, so a refused write sends nothing. While a stream is behind only the
latest event of one user, certificate, role or dictionary waits in its queue.

| Type | Refetch, if it is on screen |
|---|---|
| `user.changed` | `GET /users/{subject_user_id}` and what the page shows of it (`/assignments`, `/system-assignments`); your own id: `GET /auth/me` |
| `certificate.changed` | `GET /users/{subject_user_id}/certificates` |
| `session.changed` | `GET /users/{subject_user_id}/sessions`; the online state and last login of the user record |
| `role.changed` | `GET /roles/{role_id}` and its permissions (404 after a permanent delete); assignment lists that show the role |
| `dictionary.changed` | The list named in `dictionary`, and the pickers that use it |

### Observations and media

The work screens (observation lists, an observation with its bands and media, a media viewer) are built the same way.

| Type | Refetch, if it is on screen |
|---|---|
| `observation.changed` | There is no `GET /observations/{id}`: `GET /observations/list-all?id=<observation_id>` (zero or one item: empty means the caller no longer sees it; an `archived` one needs `include_deleted=true`). A list: the page it shows |
| `media.changed` | `GET /media/{media_id}/info`; on `created`, `archived`, `restored` also the media list of that observation (`?observation_ids=<observation_id>`) |

- **Conflated per observation and per media**: a `created` may arrive as the `updated` (or `processed`) that followed
  it. A list that receives an event for an id it does not show treats it as new: refetch the list, never drop it.
- **Coarse, never progress**: no event per chunk or upload session; a page that shows an upload reads the session.
- **Not on events**: share links, thumbnail regeneration (the page that asked refetches; the outcome comes as
  `processed`), the observation counters (refetch them on an `observation.changed` of a post on screen), audit log
  rows, backups, statistics. An archive of a post or unit sends `scope.changed`, not one event per observation.
- A user's own write is refetched at once by the page that made it; its event arrives too and may be skipped by `id`.

### Your own rights: `rights_changed`

When what is in effect for the user changes (a permission of a role they hold, a role or node archived or restored, a
post or group moved under a grant, their own assignments or type), every stream of that user gets `rights_changed`,
also when no other event names them. Reread `GET /auth/me` with `X-Activity: background` after a random wait below
`refetch_within_ms` and rebuild the menu and buttons; a page the user can no longer open answers 403 as before.

- It is never sent at a first connect: read `GET /auth/me` on every page load. A stream that reconnects with its
  position is told of a change it missed; a `reload` asks for everything on screen, `GET /auth/me` included.
- The server compares what is in effect, not what changed: a rare refetch finds nothing new. A `user.changed` about
  the user or a `scope.changed` in the same moment: one refetch of `GET /auth/me` serves them all.

### Two ids, both opaque

- The `id:` line of a block is a **position**: store it from every block (heartbeats included) and send it back as
  `Last-Event-ID` when reconnecting. Never compare, compute or parse it. Keep it in memory per tab and per login,
  never in `localStorage`; after a new login start without one. A position the server cannot answer for gives
  `reload`, never an error.
- The `id` in the JSON is the **identity** of an event: ignore one already seen. It may be lower than a position
  already seen (a late commit).

### Delivery

- **At least once**: skip an `id` already seen (a bounded set of the last 2,000 is enough).
- **Order holds within one resource only**; a refetch reads the latest state anyway.
- **A stream may end at any time.** Reconnect with the position after `retry` (3 to 15 s, sent at the start of each
  connection); after a network error or a `429` / `502` / `503` / `504` wait a random time between `retry` and
  `min(60 s, retry x 2^n)`, and at least `Retry-After`. A `retry` on a `close` block is for that one reconnect: the
  back-off base stays the stream's own `retry`.
- **A stream lives about 10 minutes**: then `close` `lifetime` with a `retry` of 1 to 3 s. Reconnect with its position:
  nothing is lost, and the token still works. Handle every `close` reason you do not know as `lifetime`.
- **`close` `token_expired`**: refresh (`X-Activity: background`), then reconnect with the position. A refresh answered
  `429` did nothing: retry it after a random back-off for as long as it takes. A refresh answered `502` / `503` / `504`
  or the API's 503, or one that threw, may have rotated the tokens anyway: retry it only within 25 s of the first
  failure (inside the 30 s grace), then stop the stream and log in again. Never connect with the old token meanwhile.
  A `401` stops the stream at once.
- **`close` `session_ended`** (within 10 s of logout, idle timeout, a revocation): stop and leave the page to the
  normal flow. **`close` `restart`**: wait its `retry` (1 to 60 s).
- **Watchdog**: allow 120 s for the answer of a connect (nginx delays connects after a deploy) and 65 s without a
  byte once connected, then abort and reconnect.

### `refetch_within_ms`: never refetch at once

A client that refetches because of an event waits a random time below `refetch_within_ms`; the server sizes it so that
one event never asks the API for more than about 30 requests per second, whoever receives it. It is not optional: one
event to 1,000 clients refetching at once took the API to p95 5.6 s; spread over 30 s, 126 ms. Refetch only what is on
screen; a hidden tab marks itself stale and refetches when it is shown.

### Background requests: `X-Activity: background`

Send `X-Activity: background` with every request the user did not cause: the refetches events ask for, pollers
(`GET /moves/{id}`), the refresh a tab makes for its stream. It is authorized as any other request but does not count
as activity, so the session's idle end does not move; a refresh with it still rotates the tokens. Opening and holding
a stream is not activity either. So a session ends when the user leaves, whatever the tab receives.

### When what shows

- A right lost stops the events of that place within 30 s; one lost or gained through the user's own assignments,
  type or roles applies at once, with the event that tells of it.
- A thin event tells no more than REST shows: ids and timing where the permission is in effect.

## Creating an observation

`POST /api/v1/observations/create` takes an optional header `Idempotency-Key`, so a submit whose answer was lost (a
timeout, a closed tab, a dropped connection, a 5xx from the infrastructure) can be sent again without storing the
observation twice:

- **The key belongs to the form's content, not to a click.** The user never sees it. Make it the first time a filled
  form is sent (`newSubmitKey()` in the web kit) and keep it with the draft, in `localStorage` too, so a reload or a
  crashed tab sends the same key. Every press of "Send" with the fields unchanged sends the same key. Drop it in
  exactly two cases: the user changes a field, or a 200 arrives and the form is cleared. Never use one key for two
  observations.
- **A repeat answers the first result**: 200 with the observation the first request created, as it is now, and the
  header `Idempotency-Replayed: true`; nothing is written again. Send the retry byte for byte as the first (a number
  sent as a string in another form, `"433.9"` against `"433.900"`, is another request). A body without `observed_at`
  replays with the time of the first request.
- **An observation archived since is answered 200 with `is_deleted: true`, never 404**: a 404 would keep the fields,
  and the user would send the archived observation again as a new one.
- **The access checks run first**: a user who lost the right at the post (also a post archived since, for a grant at
  the post itself) gets 403 for the repeat and for a new key alike, so no duplicate can follow. A key belongs to its
  user.
- **Another request with the same key** answers 422 `idempotency_key_reused`: a fault of the client (a changed field
  drops the key), not a message for the user; make a new key and send again.
- **Two sends at once** (a double click): one observation; one answer carries `Idempotency-Replayed: true`.
- A key answers for at least 24 hours. After a database restore keys younger than the backup are gone, so a retry
  across a restore may create once more.

| Answer | The form |
|---|---|
| 200, no `Idempotency-Replayed` | clear the fields and the key, show the new observation |
| 200, `Idempotency-Replayed: true`, `is_deleted: false` | the same: the first send arrived, only its answer was lost |
| 200, `Idempotency-Replayed: true`, `is_deleted: true` | clear the fields and the key; tell the user "your observation was received earlier and has been archived since"; never send it again by itself |
| 422 `idempotency_key_reused` | keep the fields; new key, send again |
| 422 `validation_error`, 403, 404, 409 | keep the fields and the key; show the problem (fixing a field drops the key) |
| 5xx, an infrastructure error, a timeout, no answer | keep the fields and the key; the next "Send" (or an automatic retry) uses the same key |

## A move during work

Three requests move a node in the scope tree: `PUT /posts/{id}` with `group_id`, `PATCH /scope-groups/{id}` with
`parent_id`, `PATCH /brigades/{id}` with `corps_id`. "Uploads below it" are the resumable upload sessions of the posts
of the node's subtree.

**A move states where it thinks the node is.** Every move carries the value the client read: `expected_group_id`,
`expected_parent_id`, `expected_corps_id`. Presence counts: `null` is a value (directly under the root), a field left
out is none. So two administrators, or a form left open, never overwrite each other. Checked on the locked row,
`force` or not:

| The request | Answer | What happens |
|-------------|--------|--------------|
| The node already sits at the target, the expected value is another one | 200, `already_there: true` | The move has happened (another administrator, a retry). Nothing is written, the other fields sent are not applied either: show the record, ask the user again if they changed something |
| The target differs, the expected value is missing or not the current one | 409 `move_conflict` | Nothing moves. Read the record, tell the user, let them decide again |
| The target is the current value | 200, `already_there: false` | No move: an ordinary edit, the other fields apply |
| The target differs, the expected value is the current one | one of the answers below | The move goes on |

**A client that sends the whole record must send the expected value it read.** Without one the save works while the
place is unchanged (the current value sent back is an ordinary edit); once the node has moved, an old form answers 409
`move_conflict` and nothing of it is changed. `move_conflict` says where the node is: `current_place` `root`, `group`
with `current_group_id`, or `hidden` (a group outside the caller's `scope_group.view`, whose id stays out).

| Once the move goes on | The move answers | What happens |
|-----------|------------------|--------------|
| No upload holds it | 200, the usual body | It runs at once; a quiet upload below stays and goes on after the move |
| Uploads hold it | **202**, a move, `Location: /api/v1/moves/{id}`, `Retry-After` | Nothing moves yet; the move waits |
| The same move while it waits, from anyone allowed to make it | **202** with that same move | Nothing changes |
| Uploads hold it, `force: true` | 200, the usual body | It runs at once; the uploads continue at the new place |
| A node on the way is busy, `force` or not | 409 `move_pending` with `move_id`, `Retry-After` | Nothing happens |
| It would wait and the request changes anything else | 422 `move_not_alone` with `changed_fields` | Nothing happens: send a move as its own request |

**A node on the way is busy** while a move waits: a move of its node, of anything below it or of a group above it, a
move into its subtree, a move of its target or of a group that holds the target all answer 409 `move_pending`. Other
nodes move as usual. Uploads while a move waits, and what holds it: UPLOADS.md "While a move waits".

When nothing holds the move any more it runs (at the end of the last upload, at a request that meets it, or at the
media worker's next look), with the permission checks run again for the user who asked; a refused move ends `failed`
with the problem code in `error`, and nothing moves. `GET /moves/{id}` follows it (enough for "waiting for 3 uploads,
120 MB left, 2 min 10 s"); a move nothing holds runs before that answers, so polling it is enough (not in view mode: a GET there runs
nothing, so a waiting move stays `waiting` until a request in work mode, an upload's end or the worker runs it). Someone refused with
`move_pending` who cannot read the move (404 `move_not_found`) simply tries again after `Retry-After`.
`POST /moves/{id}/cancel` lifts the block at once; running uploads are untouched.

What a client working at the moved place should expect:

- **The session and its tokens stay valid.** A move ends no session; rights at the new place apply from the next
  request. Nothing needs a new login.
- **An upload keeps its `upload_id`** and goes on at the post's new place, asked again for its rights there.
- **Events tell, polling stays the fallback**: `move.changed` says a move changed state (read `GET /moves/{move_id}`;
  the requester always receives it), `scope.changed` that the tree changed around a node. Without events the client
  learns from answers: 202 and 409 `move_pending` carry the move id, 409 `move_conflict` the place, 200
  `already_there`, and a move that ran shows in later answers (a 403 on a post or a 404 on a group the user no longer
  reaches, another `group_id` in the post). Poll with `X-Activity: background`.
- **Then refresh** `GET /auth/me`, `GET /scope-groups/tree`, the post and unit on the form and the lists held. After
  `move_conflict` or `already_there` read the record and fill `expected_*` again.
- **An upload refused at the new place cannot be saved by the client**: chunks, `complete` and abort answer 403. Tell
  the user; the observation itself may already exist.

## Client certificates

People log in with a client certificate the server issues (server side: `PKI.md`). A user may hold several, each
listed and revoked on its own, so a renewal can overlap the old one.

**Issuing and the `.p12`.** Suggest a label from the person's name, post and device (`Petrenko I. - post 2 -
laptop`): it is the name the browser's certificate picker shows. The answer (201, `Cache-Control: no-store`) holds the
key and certificate as `p12_base64` with its `password`. Save the file and show the password once; never keep either in
storage, in state that outlives the dialog, or in logs:

```ts
const { data, error } = await api.POST("/api/v1/users/{user_id}/certificates", {
  params: { path: { user_id: 7 } },
  body: { label: "Petrenko I. - post 2 - laptop" },
});
if (data) {
  const bytes = Uint8Array.from(atob(data.p12_base64), (c) => c.charCodeAt(0));
  const url = URL.createObjectURL(new Blob([bytes], { type: "application/pkcs12" }));
  Object.assign(document.createElement("a"), { href: url, download: data.filename }).click();
  URL.revokeObjectURL(url);
  showPasswordOnce(data.password);   // the person installs the file with it (PKI.md, section 5)
}
```

Export answers the same JSON from the stored package (same file, same password). `GET /certificates/authority` gives
the client CA for showing or checking only: never offer it for installing (only nginx trusts it).

**Revoking** is final: a certificate is never archived, restored or deleted. The sessions opened with it end at once
(that device's next request answers 401 `session_expired`), the user's other devices stay logged in, and nginx refuses
the certificate within seconds (an infrastructure 400, not a problem). Revoking a user's last certificate leaves the
account: they log in again once a new one is issued. To replace a certificate, issue or upload a new one and revoke the
old one.

**`GET /auth/me`** carries `certificate` (`id`, `label`, `not_after`, `state`) of the session's certificate (null for
the development login): warn the person when `not_after` is near.

## Database and backups (status only)

Backups are made and restored on the server (`BACKUPS.md`); `GET /database/status` and `GET /database/backups` only
report. Show a warning when `summary.stale` is true, when `last_run.outcome` is `failed` (with
`last_run.error_code`, whose values its schema lists: translate the known ones, show another as it is), and when `summary.copy.configured` and the newest backup has `copied: false`. 503
`backups_not_configured`: hide the page or say so; 503 `backup_directory_unavailable`: retry later.

## Audit log

A page for administrators: `audit.view` (system) reads every entry; `audit.view_scope` (tree) the entries of the nodes
where it is in effect.

- `event` is the key of exactly one message in the localization package, like a problem `code`: the message takes the
  entry's `params` (typed per event, `<CamelCode>AuditParams`; openapi-typescript narrows `params` by `event`). The web
  must ship a message for every code of `GET /audit-logs/events` before it shows the page. The web kit types them
  (`Messages["audit"]`, nested like the code: `audit.events.user.login`), builds the text with `auditText()` and ships
  the Ukrainian texts (`api-contract/web-kit/src/i18n/uk-audit.ts`; WEB_TOOLING.md section 5).
- `legacy.unknown` is an entry the catalog cannot describe (every row from before the event catalog among them):
  `params` `{action, resource_type, message?, stored_event?, details?}`; `message` is the old English sentence,
  `details` the old facts as stored. Show them as they are.
- Params whose values come from a fixed list are plain strings: `cause`, `reason`, `token_kind`, `role_kind`,
  `group_kind`, `frequency_kind`, `user_type`, `media_type`, `node_kind`, `via`, `report_type`, `coverage`,
  `export_format` (their known values: `param_values` of `uk-audit.ts`). Localize the known values and show an unknown
  one as it is (a value may be dropped later, old entries keep it). `failure_code` of `move.failed` is a problem code:
  show it as that error.
- **Settings**: a category switched off stops its events from being written, except those marked `always_written`
  (show them as "always recorded"). The settings are cached per server process for 15 s, so say "takes effect within
  15 seconds", and refetch the page on open (no event announces a change).
- **Export**: fetch `GET /audit-logs/export` with the access token like any other request (a plain link cannot send it)
  and save the stream. The 403 of a reader without an export right cannot be told in advance by route-access: handle
  it on the button.
- **Purges**: no route removes an entry; a list that ends earlier than expected is explained by the `audit.purge`
  entries of its category (`events=audit.purge`).

## The place of a post

`POST /posts` needs a place: `place_id`, or `place_text` (with an optional `place_parent_id`). With `place_text`:

- One live place matches: it is bound.
- Several match (the same name under different hromadas): 409 `place_ambiguous` with `candidates` (`id`, `name`,
  `level`, `path`). Let the user pick and send again with `place_parent_id` of the one meant (or its `place_id`).
- None matches: a settlement is created and bound (`source` `manual`), which needs `place.create` where the post is
  (403 `permission_required_for_action`, nothing written).

`PUT /posts/{id}` takes the same fields, all optional; never send a place together with a move that waits for uploads
(422 `move_not_alone`). `region` and `city` of a post are derived from its place while one is bound. Posts created
before places existed may have `place_id` null: bind them through `PUT /posts/{id}`.

## Places

`GET /places` (search), `/places/{id}`, `/places/{id}/children` and `/places/editions` need only a login. Writes touch
only places added by hand; a codifier place answers 409 `place_from_codifier`. `place_ids` on the post, unit,
observation and media lists, `GET /statistics` and the report only narrows, never 403. `dictionary.changed` with
`dictionary: "places"` tells the screens to refetch.

## User guides

Every authenticated user reads the help section (`GET /guides/`, `GET /guides/{guide_id}`, each guide with its
`files`, so the help page needs one call); writes need the system permissions `guide.*`.

- A guide the caller does not see is simply absent: left out of the list, and 404 `guide_not_found` on its routes,
  the same answer as for a guide that does not exist. Show it as "not found", never as "access denied".
- A guide's `title` and `description` are untrusted text: render them as text, never as HTML (no `v-html`, no
  `innerHTML`). `description` keeps its line breaks (`white-space: pre-line`).
- Files: open the file's `download_url` with the token, as any download. A `.txt` or `.csv` file is shown as text
  (`textContent`, a `<pre>`) or offered as the download. A Markdown file is rendered only through a Markdown renderer
  with raw HTML off (markdown-it `html: false`) whose output goes through an HTML sanitiser (DOMPurify), links limited
  to `http`, `https` and `mailto`; never pass it to `v-html` / `innerHTML` as it is. Every other format (PDF, office
  documents) is only offered as the download. The stored `file_name` is the upload name reduced to a safe ASCII form.

## Media types

Every media type the API names is the IANA-registered one where IANA has one (RFC 6838), else the de facto name
(`audio/wav`, `video/webm`). A file is stored and served under its format's canonical name, whatever name the client
declared; `GET /media/formats` lists each format's canonical `content_type` and the `aliases` accepted on upload.
`application/octet-stream` (or no `Content-Type`) on upload means "detect from the bytes".

- **Names to use in the web client**: `application/pkcs12` for a `.p12` blob (not `application/x-pkcs12`),
  `playback_type` (an RFC 6381 string such as `video/matroska; codecs="..."`) for `canPlayType()`; resumable chunks are
  `application/offset+octet-stream` (UPLOADS.md).
- **Playback**: the API states the format (`mime_type`, `playback_type`) and takes no view on what a browser plays.
  Whether to show a player is the web's decision: ask `canPlayType()`, then try, and offer the download on an error.
  Seen on 2026-10-29: Firefox plays no Matroska at all; Chromium answers `""` for Matroska and plays it anyway.
- Text types are served with their charset; `text/vtt` (storyboards) is always UTF-8.

## Responses that are not JSON

Each operation's success responses (files, `206`, `202` with `Retry-After`, `304`, empty bodies with headers) are
declared in the OpenAPI document; resumable uploads step by step: `UPLOADS.md`. What the document cannot say:

### Stored files: `ETag`, `Repr-Digest`, `If-None-Match`

`/media/{id}/download`, `/media/{id}/stream` and the guide file download:

- `ETag` is the file's sha256 in quotes, and `Repr-Digest: sha-256=:<base64>:` (RFC 9530) the digest of the whole
  file, on a `206` as well: check a download with it after joining the parts.
- `If-None-Match` with the `ETag` (or `*`) answers `304` without the file. Every access check comes first: a caller
  without access gets the same 401, 403 or 404 as without the header.
- `If-Range` with the `ETag` works behind nginx. `If-Match` is not supported (behind nginx it answers `412` even with
  the right `ETag`): compare the `ETag` yourself.

### Video and audio in a player (`/stream`)

A player seeks with many `Range` requests. nginx asks the API about the first request of a token, client certificate
and media, keeps the API's yes for 30 seconds and serves the bytes itself until then; a refusal is the API's own problem.

- Access taken away (logout, a revoked session or certificate, a removed permission, archived media) stops a stream
  within about 30 seconds, not at once.
- A request with `If-None-Match` goes to the API every time, with the current access check.
- An unsatisfiable `Range` is answered by nginx (`416`, by status, like any infrastructure error).
- A `<video>` or `<audio>` element cannot send the Bearer token: register the starter service worker
  (WEB_TOOLING.md section 10) and use the plain stream URL as `src`.

### Thumbnails

Every media response carries `thumbnail_status` and, while it is `ready`, signed `thumbnail_urls`. For an
`unsupported` one, `GET /media/{id}/thumbnail` and the share link answer a 422 whose code says why (audio, an image
above the renderer's limit, a video with only audio): show the reason; the original still downloads. `width` and `height` are the size as displayed (a vertical phone video or an
EXIF-rotated photo reports the portrait size), so a player or an `<img>` box can be sized from them.

### Public image URLs

`thumbnail_urls`, the `url` of `POST /media/{id}/share` and the sheet URLs of a storyboard load without a token
(`<img src>`; the client certificate is still required). They are opaque: use them as given, never build, parse or
change one (a URL of another shape answers 404). Each one expires (`expires_at` of a share link; list URLs live
between `url_ttl_seconds` and twice that), and it stops with its media: an archived media's URLs answer 404 within
about 30 seconds, and work again within about 30 seconds of a restore while they have not expired. These answers are
nginx's (by status): 404 a link that is gone or was never signed, 500 the check could not reach the API. On a 404
refetch the media to get a new URL.

### Seek previews (storyboards)

Ask for the track (`GET /media/{id}/storyboard`) when the media's `storyboard_status` is `ready`; while it is
`pending` or `processing` the route answers 202 with `Retry-After`. The cues are absolute signed sheet URLs, so the
track works from a blob URL (`storyboardTrack()`, WEB_TOOLING.md section 9). The sheet URLs expire: the track's
`Cache-Control: max-age` is no longer than their lifetime, so fetch the track again after it.
