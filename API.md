# API for the web client

Everything below is generated from the code of the API, so it is always current for the deployment you open.

| URL | What |
|-----|------|
| `/api/v1/docs` | Swagger UI of v1: every operation, its request, every success response and every error it can answer |
| `/api/v1/redoc` | The same, as a reading-friendly page |
| `/api/v1/openapi.json` | OpenAPI 3.1 document of v1 for generators |
| `/problems` | Every error type (code, status, title, params) and the operations that answer it |

Every API version has its own document next to its routes (`/api/v2/openapi.json` once v2 exists): a type
name is unique within a version, so a new version never renames a type of v1.

## Typed client

Setup, contract checks and translation checks step by step: `WEB_TOOLING.md` (starter files in `api-contract/web-kit/`).

```bash
npx openapi-typescript https://<api-origin>/api/v1/openapi.json --default-non-nullable false -o src/api/schema.ts
```

`--default-non-nullable false` is required: openapi-typescript 7 otherwise makes every request field with a default
(`force` of `PUT /posts/{id}`) a field the body must send. A response field with a default is listed in `required` by
the API itself, so it stays typed as present.

With [openapi-fetch](https://openapi-ts.dev/openapi-fetch/) the paths, bodies, success responses and errors are typed:

```ts
import createClient from "openapi-fetch";
import type { paths, components } from "./api/schema";

type Schemas = components["schemas"];
// Every problem type is a component schema <Code>Problem; together they are the union of all problems
type Problem = { [K in keyof Schemas]: K extends `${string}Problem` ? Schemas[K] : never }[keyof Schemas];

const api = createClient<paths>({ baseUrl: "" });   // same origin as the web client: relative URLs

const { data, error } = await api.PUT("/api/v1/posts/{post_id}", {
  params: { path: { post_id: 7 } },
  body: { code: "NEW-01" },
});
if (error) {
  switch (error.code) {                  // narrowed to the problems of this operation
    case "post_code_taken": /* ... */ break;
    case "validation_error": showFieldErrors(error.errors); break;
  }
}
```

Operation ids are the endpoint names (`update_post`, `create_user`, ...), so generators that name functions
after them (orval, openapi-generator) produce readable names.

## Errors: RFC 9457 Problem Details

Two kinds of error reach the client, told apart by `Content-Type`:

| Response | Who answered | Handle it by |
|----------|--------------|--------------|
| `Content-Type: application/problem+json` | the API | its `code` and params (below) |
| any other content type with a 4xx / 5xx status | the infrastructure in front of the API (nginx: TLS client certificate, request size, the API not reachable or too slow, file serving, too many logins or refreshes of one client certificate) | the HTTP status only (RFC 9110): a generic message per status; never parse the body |
| no response (the request failed) | the network | a generic connection message |

Every error the API makes is a problem; the API never answers an error in another format, and the infrastructure never answers in this one. Where nginx and the API check the same thing (body size, whether a file exists), the API decides, so the client gets the problem with its params.

Every response carries `X-Request-ID`, the infrastructure's own errors included: one id per request, in the nginx access log and in the API log. Show it with any error so a report can be matched; for a 500 it is also the `error_id` of the body.

A problem looks like this:

```json
{
  "type": "https://<api-origin>/problems/post_not_found",
  "title": "Post not found",
  "status": 404,
  "detail": "Post not found",
  "instance": "/api/v1/posts/7",
  "code": "post_not_found",
  "post_id": 7
}
```

| Member | Use it for |
|--------|------------|
| `code` | The translation key. One code is exactly one message, never a group of messages. |
| other members | Values for the translation (`post_id`, `name`, `offset`, `max_file_size_bytes`, ...) and for client logic. Typed per code in the schema; an optional member is left out, never `null`. |
| `status` | Same as the HTTP status. |
| `title` | English summary, fixed per code. |
| `detail` | English text of this occurrence (`title` with the values filled in). Fallback when a translation is missing. |
| `type` | Link to the documentation of the code. |
| `instance` | Path of the request that failed. |

The localization package needs one entry per code:

- every problem code: the `code` constant of each component schema `<Code>Problem` in `/api/v1/openapi.json` (`Problem["code"]` in TypeScript, see `WEB_TOOLING.md`);
- `body_parse_error` (400, the framework could not read the body) is declared on every operation with a request body, next to its own 400 problems; operations without a body do not declare it;
- `components.schemas.FieldErrorCode`: codes of invalid values inside `validation_error`;
- pydantic's codes for built-in checks inside `validation_error` (`missing`, `string_too_short`, `string_too_long`, `int_parsing`, `enum`, `json_invalid`, ...; see https://docs.pydantic.dev/latest/errors/validation_errors/). Their params (`min_length`, `max_length`, `expected`, ...) are members of the item.

### Invalid input (422 `validation_error`)

```json
{
  "type": "https://<api-origin>/problems/validation_error",
  "title": "Request validation failed",
  "status": 422,
  "detail": "The request has 1 invalid value(s)",
  "instance": "/api/v1/users/",
  "code": "validation_error",
  "error_count": 1,
  "errors": [
    {"code": "string_too_short", "detail": "String should have at least 3 characters", "pointer": "#/username", "min_length": 3}
  ]
}
```

- `pointer` is a JSON Pointer into the body: `#/username` is the `username` field of the form, `#/frequencies/0/frequency_min` a nested one. Map it to the form field that shows the message.
- Query, path, header and cookie values come as `parameter` + `location` instead (`{"parameter": "page", "location": "query"}`).
- The submitted value is never echoed back.

### Free text

Every free-text field follows one rule, natural plain text: names, aliases, codes, labels and descriptions of posts,
scope groups, corps, brigades, tags, categories, signal types, roles and media formats, a user's `username_alias`,
an observation's `comment`, and a guide's `title` and `description`.

- Leading and trailing spaces are trimmed; HTML entities a client sends anyway (`&#x27;`, `&amp;`) are decoded
  first, so the value is stored and returned as the characters the user typed. Render it as text, never as HTML.
- The field's length limit counts the decoded text (`string_too_long` with `max_length`).
- Control characters and lone surrogates answer `text_control_character`. Descriptions and the observation comment
  are multi-line: they keep line breaks and tabs. Every other field is single-line and also refuses line breaks,
  U+2028 / U+2029 and the bidi controls (U+202A-202E, U+2066-2069, U+200E, U+200F, U+061C); ZWJ and ZWNJ stay.
- Script patterns (`<script`, `javascript:`, `vbscript:`, `onload=`, `onerror=`, `onclick=`, any case) answer
  `text_script_pattern`.
- There is no keyword list: "Select the post, then create the observation" or "drop" is ordinary text (every value
  reaches the database as a bound parameter). The code `text_sql_pattern` no longer exists.
- Fields with a grammar of their own keep it: `username` (`username_invalid`, `username_reserved`), certificate
  labels (`certificate_label_invalid`), Content-Types, extensions and the login certificate values.

### Lists and filters

- Filters are query parameters, combined with AND. A parameter the list does not know answers 422 (item code
  `extra_forbidden`, `parameter` = its name), so a misspelt filter never widens the result unnoticed. Statuses,
  confidence levels and media types accept only the values of their enum in the OpenAPI document (item code `enum`).
- Send a parameter that takes one value once: a repeated one keeps its last value. Lists (`statuses`, `tag_ids`)
  are repeated: `?statuses=active&statuses=disappeared`.
- Filters by the ids of related records take several values and are plurals (`post_ids`, `observation_ids`, ...;
  `statuses` on the observation lists, `events` / `categories` on the audit log); the singles they replaced
  (`post_id`, `observation_id`, `status`, `disappeared_by`, `event`, ...) answer 422 `extra_forbidden` like any
  unknown parameter. `id` stays an exact single on every list, and so do exact identifiers such as `request_id` and
  `session_id` of the audit log (the upload session list of UPLOADS.md keeps its `observation_id` too).
- Observation lists (`/observations/list-all`, `/search/observations`) take `user_ids`, `post_ids`,
  `signal_type_ids`, `corps_ids`, `brigade_ids`, `statuses` and `disappeared_by_ids` (who marked the disappearance;
  any of the values), the names of the report body. `post_ids`, `corps_ids` and `brigade_ids` follow "Filters outside
  your rights" (rights: `observation.view`); `user_ids` and `disappeared_by_ids` only narrow.
- Media lists (`/media/`, `/search/media`) take `observation_ids`, `post_ids`, `user_ids` (the uploader), `corps_ids`
  and `brigade_ids` (any of the values). `post_ids`, `corps_ids` and `brigade_ids` follow "Filters outside your
  rights" (rights: `media.view`); `observation_ids` only narrows. They also take `duration_from` / `duration_to`
  (seconds; a file without a duration is outside any range), `video_codec` / `audio_codec` (exact; the ffprobe codec
  name, `^[a-z0-9_]{1,64}$`, anything else answers 422 `string_pattern_mismatch`), `thumbnail_status` (the value of
  the items' `thumbnail_status`; `has_thumbnail` is `thumbnail_status` = `ready` or not) and `file_hash` (SHA-256, 64
  hex digits in either case), and sort by `duration_seconds`.
- Post lists (`/posts/`, `/search/posts`, `/corps/{id}/posts`, `/brigades/{id}/posts`) take `group_ids` (posts at or
  below any of these groups, of any kind), `corps_ids` and `brigade_ids` (any of the values), every one given
  holding. The three follow "Filters outside your rights": a group is within the caller's rights inside a subtree
  where it holds `scope_group.view`, or on one path with a node where `post.view` is in effect (the posts it reads
  name their group and units). They also take `user_count_from` / `user_count_to` (inclusive bounds on
  `user_count`); their `*_contains` filters follow the free-text rule (single line).
- User lists (`/users/`, `/search/users`) take `post_ids`, `group_ids` (any kind), `corps_ids` and `brigade_ids` (any
  of the values; `membership` as in "Corps and brigades"), every one given holding. The four follow "Filters outside
  your rights" (rights: `user.view`). `role_ids` lists users holding any of the roles (a tree role at a node that is
  not archived, or a system role; the role not archived; an archived or unknown role matches nothing, never 403); it
  is a condition of its own, not "the role at that node" of the node fields. `last_activity_from` /
  `last_activity_to` are inclusive bounds on `last_activity_at` (a user without a live session is outside any range).
- The role lists (`/roles/`, `/search/roles`) take `permissions` (roles holding any of them; the values of
  `Permissions`, never 403).
- The signal type lists (`/signal-types/list-all`, `/search/signal-types`) take `category_ids` (any of the
  categories; only narrows).
- The certificate list (`/certificates/`) takes `user_ids` (owners), `post_ids`, `corps_ids` and `brigade_ids` (the
  owner's home node now: the home post in the unit, or the unit itself or a group below it as the home group; any
  of the values, every one given holding). The three scope fields follow "Filters outside
  your rights" (rights: `certificate.view` and `user.view`, the rights the list reads its rows by). It also takes
  `label_contains` (the label grammar: trimmed, no control or format characters, `certificate_label_invalid`
  otherwise; at most 64 characters, the length of a label), `serial` (hex in either form: as nginx writes it, `0A1B`
  or `0a:1b`, or as stored, `a1b`; leading zeros ignored) and `revoked_from` / `revoked_to` (inclusive bounds on
  `revoked_at`).
- The scope group list (`/scope-groups/`) takes `parent_ids` (direct children of any of these groups; it follows
  "Filters outside your rights", rights: `scope_group.view`, the records the list reads), `description_contains` (the
  free-text rule, at most 100 characters) and `created_at_from` / `created_at_to` (inclusive bounds).
- The brigade list (`/brigades/`) takes `corps_ids` (the brigades of any of the corps). It follows "Filters outside
  your rights" (rights: `scope_group.view`, the records the list reads). The corps list keeps `id` (exact) and
  `name_contains`.
- The audit log (`/audit-logs/`) takes `events`, `categories`, `user_ids`, `resource_types`, `resource_ids`,
  `post_ids`, `group_ids`, `corps_ids` and `brigade_ids` (any of the values, every one given holding). The four scope
  fields follow "Filters outside your rights" for every reader (see "Audit log").
- Exact text filters (`name`, `code`, `username`, ...) and `*_contains` ignore case (the database collation):
  `name=tag_b` finds `Tag_B`. `*_contains` matches `%`, `_` and `\` literally.
- `last_n_days` (observations) is a period of its own: together with `observed_at_from` / `observed_at_to` it answers
  422 `date_filters_conflict`.
- Observation lists also take `updated_at_from` / `updated_at_to` and `disappeared_at_from` / `disappeared_at_to`
  (inclusive bounds); an observation that has not disappeared is outside any disappeared range.

### Filters outside your rights

A list filter that names scope entities (`post_ids`, `group_ids`, `corps_ids`, `brigade_ids`; `parent_ids` of the
scope group list) on the observation lists, the report, the media lists, the post lists, the user lists, the
certificate list, the brigade list, the scope group list and the audit log:

- Ids within the caller's rights stay, the others are dropped silently: the answer equals the request with only the
  allowed ids. A client that keeps an old selection after the user's rights shrank gets the part still allowed.
- A field none of whose ids is within answers 403 `filter_outside_scope` (`filter_name`: the field, `required` /
  `missing`: the permissions that decide). Foreign, unknown, 0 and negative ids count alike, for every caller (an
  administrator at the root and an `audit.view` reader too), and the body is the same whatever the ids: it never
  confirms that a post or a group exists, and it never names the ids. Only the body is promised identical, not the
  time: under `placement` `recorded` a known unit of the field's kind may take one database round trip longer (the
  check below).
- Each field stands alone: `corps_ids` inside does not carry a `brigade_ids` wholly outside (dropping every id of a
  field would widen the list).
- Within the rights means: a post where the list's permission is in effect (`observation.view` for observations,
  `observation.view` and `export.create` for the report, `media.view` for media, `user.view` for users,
  `certificate.view` and `user.view` for certificates; for the audit log `audit.view`, which is in effect at every
  post, or else `audit.view_scope`); a group (any kind) the caller may be told of: inside a subtree where it holds
  `scope_group.view`, or on one path with a node where the list's permission is held (for posts `post.view`, for
  users `user.view`, for brigades and scope groups `scope_group.view`, for the audit log `audit.view`, held at the
  root, so every group, or else `audit.view_scope`; for the report and the certificates each of their two
  permissions). A known group of another kind than the field stays and matches nothing.
- With `placement` `recorded` (observation lists, the report, media lists) a unit of `corps_ids` / `brigade_ids` is
  also within when it is recorded on an observation the list could show: of a post where the list's permissions are
  in effect (for the report both, at the same post), not archived, or archived where the list shows archived rows
  (`include_deleted`; never for media). On the media lists the observation must also have a media row the list
  shows (not archived, or archived where `include_deleted` shows archived media): a caller with `media.view` learns
  a past unit of its post only from media it could list. A post that left a brigade keeps its old observations
  findable by that brigade, while the brigade itself stays as hidden as before. With `placement` `current` only the
  current tree counts.
- What is recorded: the report's audit row names only the kept ids in `new_values.filters` and counts the dropped
  ones in the param `dropped_count` (every field together; absent when nothing was dropped). A search audit row
  (`search.observations`, `search.media`, `search.posts`, `search.users`) records the request as asked, dropped ids
  included: those rows are system-wide, read only with `audit.view`.
- Filters on column values only narrow the rows already in scope, never 403: `user_ids` of the author or uploader,
  `disappeared_by_ids` of the observation lists and the report, `statuses`, codecs and the like, `observation_ids` of
  the media lists, `role_ids` of the user lists, `permissions` of the role lists, `category_ids` of the signal type
  lists, `user_ids` of the certificate list (and its `serial` and `label_contains`), and `events`, `categories`,
  `user_ids`, `resource_types`, `resource_ids` of the audit log. Routes of one record (`GET /posts/{id}`,
  `GET /users/{id}`, ...) keep their own answers.

### Observation report filters (`POST /observations/report`)

- The body takes every filter of the observation list (the same plurals; no `id`, no paging or sort), plus
  `observation_ids`, `report_type` and `band_rows`; a field the body does not know answers 422 `extra_forbidden`. The same values select the same observations as the list (one condition builder), with the
  exceptions below. `last_n_days` with `observed_at_from` / `observed_at_to` answers 422 `date_filters_conflict` on
  `#/last_n_days`.
- Report types (`GET /observations/report/types` lists them with label and description): the presets
  `rc_freq_part`, `video_freq_part`, `rc_freq_grouped`, `video_freq_grouped` and the composed `all_fields`.
- Band conditions: the kind (the report type's: `rc` for `rc_freq_part` and `rc_freq_grouped`, `video` for
  `video_freq_part` and `video_freq_grouped`; else `frequency_kind`) and the center and bandwidth ranges, all on the
  same band. `frequency_kind` other than the report type's kind answers 422 `report_kind_conflict` on
  `#/frequency_kind`; the same kind is accepted.
- `band_rows`: `matching` (the default) makes the rows the bands meeting every band condition; `all` lets an
  observation in when one band it may show meets them all, and makes every band it may show a row (of the report
  type's kind for a preset, of every kind for `all_fields`). Without a band condition beyond the report type's kind
  both give the same file. Example: bands rc 100-110 and rc 400-410, `frequency_center_from=300`: `matching` gives
  the 400-410 row, `all` both rows.
- `include_deleted` (requires `observation.archive`): archived observations and archived bands appear at the posts
  where `observation.archive` is in effect, and there archived bands match the band conditions too (and are rows
  under `all`). The list matches active bands only, with or without `include_deleted`: an observation found in the
  report through an archived band may be missing from the list.
- The filter block of the file names every filter given (Ukrainian copy); `Смуги:` says which bands are shown,
  only when a band condition beyond the report type's kind is given. Its first line, `Охоплення:`, is every post of
  the system or the number of posts the caller's rights cover with their units; that count leaves out archived
  posts, also under `include_deleted`.
- An empty list answers 422 (item code `too_short`, `min_length` 1, on its pointer, for example `#/statuses`), for
  every list filter of the body: `observation_ids`, `user_ids`, `post_ids`, `corps_ids`, `brigade_ids`,
  `signal_type_ids`, `tag_ids`, `statuses`. Leave the field out for no filter.

### Observation report file (`POST /observations/report`)

The file is for people (Ukrainian copy, Kyiv time); a client only offers the download. What it holds:

- One row per frequency band; the observation columns repeat for each of its bands. Rows are ordered by observed
  time, then observation, then band id (two rc bands of one observation are two rows in `rc_freq_part`). The row
  fill alternates per observation, not per band.
- `rc_freq_part` / `video_freq_part`: observed date ("Дата спостереження", from `observed_at`), start time,
  disappear time, signal type, frequency min / max, comment.
- `rc_freq_grouped` / `video_freq_grouped`: the same columns with the emitter group ("Група", the band's
  `link_group`, empty without one) after frequency max; everything else as in the other two presets (archive
  marks, day count, fill per observation).
- `all_fields`: user, post, post code, corps, brigade, signal type, category, status, confidence level, band kind,
  emitter group, frequency min / max / center, bandwidth, observed date, observed time, disappear time, duration
  (minutes), disappearance marked by, comment, creation date, tags, archived.
- Status and confidence are shown as words ("Активне", "Зникло"; "Низький", "Середній", "Високий"), in the rows and
  in the filter block; any other stored value is shown as stored.
- A disappear time on a later Kyiv day than the observed one carries the day count, for example `00:01:00 (+1 д)`
  for 23:59 to 00:01.
- Archived rows (the band or its observation, only with `include_deleted`): "Так" in the `all_fields` column
  "Архів"; grey italics in the presets, whose header then says "Сірим курсивом - архівні записи". An archived tag,
  signal type, category or unit is marked " (архівовано)".
- The filter block prints names as `name (#id)`: the posts of `post_ids` (the kept ids only: an id outside the
  report's rights was dropped before, "Filters outside your rights", and appears nowhere in the file or the audit
  row), the units of `corps_ids` / `brigade_ids` as kept by the same rule (a unit on one path with the caller's
  rights, such as the brigade and corps of its post, is named as the coverage row "Охоплення:" names it; a known group
  of another kind than the field is printed as `#id`), a signal type of `signal_type_ids` where `signal_type.view` is
  held anywhere or the type is in the rows, a tag of `tag_ids` where `tag.view` is held anywhere or the tag is on a
  row of the report, a user of `user_ids` / `disappeared_by_ids` only where the caller is that user, `user.view`
  covers the user's home, or the user wrote or marked the disappearance of a row of the report. Any other id is
  printed as `#id`, never a name. An archived post, signal type, tag or unit there is marked " (архівовано)". A row
  whose post or signal type is not loaded shows `#id` too.
- The file names its export: the meta row "Ідентифікатор вивантаження: <id>" and the custom document property
  `export_id` (Excel: File, Info, Properties, Advanced Properties, Custom) hold the request id of the response
  (`X-Request-ID`), which is the `request_id` of its audit row `observation_report.export`.

### Authentication (401)

Send `Authorization: Bearer <access token>` from `POST /api/v1/auth/login`.

- `invalid_token` (the access token expired): refresh with `POST /api/v1/auth/refresh`, then repeat the request.
- `session_expired`: the session itself ended (logout, no request for `session_idle_timeout_minutes`, the optional hard limit `session_max_hours`, or revoked by the server, for example because its certificate was revoked: `revoke_cause` `certificate_revoked`); a refresh cannot bring it back: log in again. With a client certificate the login needs no user input, so the client can do it by itself.
- `token_certificate_mismatch`: the token belongs to a session opened with another client certificate (the browser presented a different one, or the token was copied), or the certificate of the session stopped being an active certificate of the user without the session being ended for it (it expired; the session ends now); log in again with a current certificate.
- `refresh_token_reused` (only from `POST /auth/refresh`): a refresh token that was used already came again, and the session ended for it (`revoke_cause` `refresh_token_reused`): someone else may hold a copy of its tokens. Log in again; the newest tokens of the session answer `session_expired` as well.
- `credentials_required`, `account_not_found`, `account_deactivated`, `account_deleted`, `invalid_refresh_token`: log in again.
- At login: `certificate_revoked` (the certificate is registered but revoked: the person needs a new one), `certificate_not_recognized` (no user has this certificate, or it expired).
- `429` without a problem body from `POST /api/v1/auth/login` or `POST /api/v1/auth/refresh`: nginx, one client certificate sent more logins or refreshes than its limit (set well above what a client does: a page load refreshes at most once per tab). An infrastructure answer ("Errors"): handle it by status, wait a few seconds plus a random part and try again; never loop on it. Nothing was done: a refresh token sent with a refused refresh is still the current one.

Session lifetime: a session lives while it is used. It ends after `security.session_idle_timeout_minutes` (30) without a request; every request and every refresh moves that end (`expires_at` of the session). `security.session_max_hours` can add a hard limit since the login (0, the default: none). Every refresh issues a new access and refresh token; a refresh token stays usable for the access token lifetime plus the idle timeout, so a client that refreshes when its access token expires never loses an active session. A refresh token works once: the refresh that uses it retires it. A used token presented again (RFC 9700 section 4.14):

- the token the last refresh replaced, within `security.refresh_reuse_grace_seconds` (30) of that refresh: `invalid_refresh_token`, and the session goes on with the newest token (two tabs refreshed at the same moment: exactly one gets 200, the other a 401, and the winner's tokens work);
- that token later, or any older token of the session: `refresh_token_reused`, and the session ends (`revoke_cause` `refresh_token_reused`, audit `session.end`); every token of it answers `session_expired` from then on;
- a used token with another client certificate than the session's: `token_certificate_mismatch`, and the session ends as well (`refresh_token_reused`), whatever the window; the current token with another certificate answers the same code, the session and the token stay as they were, and an audit row `session.certificate_mismatch` records the attempt;
- a session opened before this rule that has not refreshed since records no previous token: a used token answers `invalid_refresh_token` and the session stays.

Keep only the latest refresh token and never refresh twice in parallel with the same one (two tabs: share the refresh through one place, the grace window only forgives the race); a client that lost the answer of a refresh logs in again.

A session opened through nginx with a client certificate is bound to it: every request and refresh must present the same certificate, so a copied token is useless elsewhere (`token_certificate_mismatch`). Every such refused attempt with a valid token, on an ordinary request or a refresh, is recorded: audit event `session.certificate_mismatch` (`token_kind` `access` or `refresh`, the presenter's address), at most one row per session in 5 minutes. The session stays: a browser that picked another certificate of the user looks the same. `GET /auth/sessions` lists the caller's live sessions with `status` (`online` / `idle`); holders of `user.view` covering a user see that user's sessions, ended ones with `end_reason` / `revoke_cause`, under `/users/{id}/sessions`. Only the user themself sees the device of a session in clear: for any other caller `ip_address` is masked to its network (CIDR, IPv4 `/16` such as `192.168.0.0/16`, IPv6 `/48`; null when the stored value is no address), `user_agent` is null and `device_masked` is `true`; `id`, `status` and the times stay, so an administrator can still end the session. `GET /auth/sessions` is always in clear.

### Not allowed (403)

The body adds `required` (`{all, any, at_root}`) and `missing` (permissions the user lacks). `all` and `any` count permissions held anywhere; `at_root` lists those a route needs in effect at the root, because it acts on the whole system: `POST /media/posters/reconcile` (`media.view`, `media.update`, `media.monitor`) and the writes of `/users/{user_id}/system-assignments` (`user.update`). A grant further down the tree does not count for them, and `GET /api/v1/auth/route-access`, which tells in advance which routes the user may call, leaves them out for such a caller.

| Code | When |
|------|------|
| `permission_denied` | The route's permissions are held nowhere (no assignment gives them; an assignment on an archived post or at an archived group gives nothing), or those of `at_root` are not held at the root |
| `post_access_denied` / `post_write_denied` | The permission is held, but not in effect at this post (`post_id`; `*.view` / any other permission). The routes of one media file answer it as the routes of one observation do (see "One media file by id") |
| `no_post_assigned` | The permission is held, but in effect at no post at all (for example only at a scope group without posts) |
| `filter_outside_scope` | A list filter naming scope entities (`filter_name`: `post_ids`, `group_ids`, `corps_ids`, `brigade_ids`, `parent_ids`) has no id within the caller's rights; `missing`: the permissions that decide, fixed per list (on the audit log per reader class: `audit.view` for the system view, `audit.view_scope` for a scoped reader) and the same whatever the ids, so a client must not present them as "you lack X" for this code (say that the selection is outside the user's access); the same body whatever the ids (see "Filters outside your rights") |
| `permission_required_for_action` | A permission a part or a target of the request needs (`permission`, `action`): `include_deleted`, the group a post is created in or moved to and the one it leaves (`post.create` / `post.update`, `post.view`), the old and the new parent of a moved scope group or brigade (`post.update`, `post.view`), the parent of a group created, renamed, moved, archived or restored (`scope_group.create` / `.update` / `.archive`), a corps or brigade archived with or without cascade (`post.archive` / `post.update`, `post.view`), the home post of a new or moved user, a media file without an observation (`media.view` at the root for every route of it, `view_media`; `media.update` at the root to regenerate, `media.archive` at the root to archive or restore) |
| `user_self_only` | A user record outside the caller's `user.view` |
| `target_user_more_privileged` | A change to a user the caller's `user.*` does not cover, or who holds an assignment the caller could not grant |
| `grant_exceeds_own_permissions` | Granting or revoking permissions the caller does not hold (at the node, for an assignment; at every node the role is assigned at, for permissions added to a role and the restore of a role) |

### Server errors (500 `internal_error`)

The body carries `error_id`, the request id of the response (`X-Request-ID`); the server log has it once, with the details. Show it to the user so a report can be matched.

### Overload (503 `database_busy`)

Any route may answer `503` `database_busy` with `Retry-After` (seconds) when the server had no free database
connection within a few seconds: nothing was done. Wait at least `Retry-After` (plus a random part, so the tabs
of many users do not come back together) and repeat; a write is safe to repeat. Show a short "busy, retrying"
note rather than an error after the second try.

### Concurrent change (503 `database_conflict`)

Any route may answer `503` `database_conflict` with `Retry-After` (1 second), a `GET` included (every request of
a logged-in user may write: it keeps the session alive), when the database stopped the request's change because it
crossed another change made at the same moment (a deadlock; the database undid that change whole). It is rare and
no sign of load; the server logs and counts each one. Nothing of the change was stored: repeat the same request after
`Retry-After` plus a random part of up to a second, and show an error only after the third answer in a row. The
repeat is the request as sent, with the same `Idempotency-Key` where the route takes one; a form that states where
it saw a record (a move, "A move during work") gets the ordinary answer of a stale form if the other change won.
The server does not repeat the request itself (only `POST /observations/create` does, once). Uploads: a chunk
that answers it was truncated back, ask `GET` for the offset and resend; after `complete` retry `complete` (the
session is open again or already completed, UPLOADS.md). The response carries `X-Request-ID`, which the server log
has in one warning line; `/health` counts them per api process (`database.deadlocks`, with the rare stored upload
whose audit row a deadlock kept from being written).

## Authorization: pages, buttons, scope

Access is role assignments: a user holds a role at one node of the scope tree, the root (`/`, the whole system), a
scope group (a group of posts, groups nest) or a post, and it applies to that node and everything below it.
Assignments add up. Every route checks its own permissions where it acts; there is no administrator flag.
A write needs the view permission of the record next to the write permission, both in effect where it acts. Posts:
update, archive and restore need `post.view` and `post.update` / `post.archive` at the post (a post the caller cannot
see answers 403 `post_access_denied`, as `GET` does, before the write permission); a create needs `post.create` and
`post.view` covering the group (the root for a post directly under it), a move `post.update` and `post.view`
covering the old and the new location (403 `permission_required_for_action`, `create_post` / `move_post`).

The login, the refresh and `GET /api/v1/auth/me` carry what the interface is built from:

| Field | Use it for |
|-------|------------|
| `user_type` | Which pages the web shows: a position (`viewer`, `operator`, `senior_operator`, `analyst`, `administrator`, `system_administrator`), never a place. The catalog is `GET /api/v1/user-types/` (`key`, `display_name`, `description`, `base_roles` with `kind` and `at_root`, `tree_boundary`, `system_boundary`: the most a user of the type can ever have in effect). The API never authorizes by type: a page still checks its buttons. |
| `permissions` | Permissions held at some node or through a system role (an assignment on an archived post or at an archived group counts nowhere): the menu (an entry whose route the user can call somewhere). |
| `root_permissions` | Tree permissions held at the root: in effect at every post. |
| `system_permissions` | Permissions of the system roles: administration of the whole system (roles, dictionaries, formats, audit, monitoring, backups, certificate export). |
| `post_permissions` | `{"7": ["observation.create", ...]}`: per post (key: the post id as a string), the permissions that assignments at groups and at the post put in effect there, for every post they reach. |
| `group_permissions` | `{"3": ["scope_group.update", ...]}`: per group (key: the group id as a string), the permissions that assignments at groups put in effect there (the group of the assignment and every group below it, archived ones too), for every group they reach; assignments at the root and at posts are not in it, an assignment at an archived group reaches nothing. In effect at a group = `root_permissions` plus its entry. |
| `assignments` | The user's tree assignments, as `GET /users/{user_id}/assignments` lists them. |
| `system_assignments` | The user's system assignments, as `GET /users/{user_id}/system-assignments` lists them. |
| `post_id` | Home post: membership (who manages the user); it grants nothing by itself. |

Buttons: the permissions in effect at post 7 are `root_permissions` plus `post_permissions["7"]` (a post missing from
`post_permissions` has `root_permissions` only). Show an action on the data of a post (create an observation, upload,
archive) when its permission is in effect there. Lists need no filtering in the client: the API answers only the
posts and rows where the permission is in effect. `POST /api/v1/auth/check-permission` with `{all, any, post_id}`
answers the same question on the server (`allowed` when in effect at that post; without `post_id`: held at some node).

Media of an observation follow `media.view`, not `observation.view`. Every answer with `ObservationWithMedia`
(`GET /observations/list-all`, `GET /search/observations`, and the answers of create, update, archive and restore)
carries `media_ids` only where `media.view` is in effect at the observation's post; elsewhere the member is absent
from the body (never null, and never `[]`, which means an observation without files). A list decides per row: the
same page may hold rows with and without it. Show the media part of an observation only when the member is there.
Two places still name an observation's media to a reader without `media.view`, by their own permission (known,
pending an owner decision): the audit log (`media.*` and `upload_session.*` rows carry `observation_id`,
`file_name`, `media_type` and the media id, read with `audit.view` / `audit.view_scope`) and `GET /statistics` (the
`media` aggregates over the posts where `statistics.view` is in effect).

An assignment change applies to the user's next request; the fields above are as fresh as the last login, refresh or
`/auth/me`, so read `/auth/me` again after changing the current user's access. A type change ends every session of
the user (`session_expired`, `revoke_cause` `user_type_changed`): the new pages come with the next login.

### One media file by id

Every route that takes a media id (`GET /media/{id}/info`, `/download`, `/stream`, `/thumbnail`, `/storyboard`,
`POST /media/{id}/share`, `/thumbnail/regenerate`, `/archive`, `/restore`) answers as a route of one observation
does (owner decision 2026-12-10), in this order:

1. Whether the id exists: an unknown id is 404 `media_not_found`.
2. Where the caller's permissions are in effect, whatever the state of the media (archived or not) and whatever the
   request headers (`Range`, `If-None-Match`): `media.view` at the post of the media's observation, then the write
   permission of the route (`media.update`, `media.archive`) there, then ownership. The 403 is the one the
   observation routes answer, with the same members. `POST /media/{id}/share` hands out a public link, so it needs
   `media.view` and `media.create` (owner decision 2026-12-15): `media.create` in effect at the post (403
   `post_write_denied`), at the root for media without an observation (403 `permission_required_for_action`).
3. The state: 409 `post_archived`, then what is archived (404), then the route's own answers.

| The media | Answer |
|-----------|--------|
| Unknown id | 404 `media_not_found` |
| At a post where `media.view` is not in effect for the caller (another post; a grant at an archived post or group counts nowhere), live or archived, its observation live or archived | 403 `post_access_denied` (`post_id`, `resource_type` `media`, `required`, `missing` `["media.view"]`) |
| The caller's `media.view` is in effect at no post at all (for example only at a scope group without posts) | 403 `no_post_assigned` |
| Old data without an observation (it has no post: its node is the root), without `media.view` at the root | 403 `permission_required_for_action` (`permission` `media.view`, `action` `view_media`) |
| `media.view` in effect at the post, `media.update` (`/thumbnail/regenerate`) or `media.archive` (`/archive`, `/restore`) not | 403 `post_write_denied` (`post_id`), or `no_post_assigned`; without an observation 403 `permission_required_for_action` (`regenerate_thumbnail`, `archive_media`: the permission at the root) |
| `/archive`, `/restore` of a file of another uploader without `media.manage_any` | 403 `media_not_owner`, `observation_not_active` |
| Archived, on a read route (anyone) and on `/archive` | 404 `media_not_found` |
| Archived, on `/thumbnail/regenerate`, without `media.archive` in effect at its post | 404 `media_not_found` (with it the poster is queued again) |
| Not archived, on `/restore` | 409 `media_not_archived` |
| Of an archived observation, the caller without `observation.view` and `observation.archive` in effect at its post | 404 `media_not_found` |
| Of an archived observation, the caller with both in effect there | 404 `media_observation_not_found` |
| Old data without an observation, on a read route, with `media.view` at the root | 404 `media_observation_not_found` |

The 403 `permission_denied` of a caller who holds the route's permissions nowhere comes before any lookup and is the
same for every id. An id carries no information: a 404 says only that there is nothing to show for it (unknown or
archived; never present it as "deleted"), a 403 that the media is outside the caller's access, exactly as for an
observation of that post (`post_access_denied` names the post in `post_id`).

The media routes that take an observation or an upload session follow the same order:

- `POST /media/list-all-attached`: an unknown observation 404 `observation_not_found`; `media.view` not in effect
  at its post 403 `post_access_denied` (`resource_type` `observation media`) or `no_post_assigned`, archived or
  not; then an archived observation 404 `observation_not_found`.
- Upload sessions (`/media/uploads/{upload_id}`, `/complete`, `/abort`): an unknown session 404
  `upload_session_not_found`; `media.view`, then `media.create` at the post of the session (403
  `post_access_denied` / `post_write_denied` / `no_post_assigned`); then ownership (403 `upload_session_not_owner`
  without `media.manage_any` there); then the state of the session (409, 410, an archived observation 404).
- `POST /media/upload`, `/nginx-upload` and `POST /media/uploads`: an unknown observation 404
  `observation_not_found`; `media.view`, then `media.create` at its post (403 `post_access_denied` /
  `post_write_denied` / `no_post_assigned`), archived or not; then 409 `post_archived`; then an archived
  observation 404 `observation_not_found` (UPLOADS.md).

### Scope picker and assignments

- `GET /api/v1/scope-groups/tree` (`scope_group.view`): the part of the tree the caller sees, for choosing a node:
  `{groups: [{id, name, description, groups: [...], posts: [{id, name, code}]}], posts: [...]}`; posts only where
  `post.view` is in effect; archived groups and posts, and everything below an archived group, are left out. The
  root itself is not in the tree: offer it when the caller holds the permissions at the root (`root_permissions`).
- `GET /api/v1/users/{user_id}/assignments`: `[{id, role: {id, name, display_name, is_builtin, is_deleted}, scope:
  {kind: "root" | "group" | "post", id, name}, node_visible, created_at}]` (`id` is null at the root; an assignment of
  an archived role, `role.is_deleted`, grants nothing).
- Node names of other units do not show there. An assignment at a node the caller cannot see stays in the list with
  the node hidden: `scope` is null, `node_visible` is false, `id`, `role` and `created_at` stay. A group is visible
  inside a subtree where the caller holds `scope_group.view`, or on one path with a node where the caller holds
  `user.view` (the brigade and corps of a post it reads users at: the user records name them anyway), a post where
  `post.view` is in effect, the root always; an archived node follows the same rule. `GET /scope-groups/{id}` and
  `GET /posts/{id}` keep their own rule (`scope_group.view`, `post.view`).
  The caller's own assignments, here and in `/auth/me` and the login answer, are always in full. Show a hidden entry
  as "another unit" with its role; it can still be removed when the caller's permissions cover it.
- `POST /api/v1/users/{user_id}/assignments` (201): `{"role_id": 5, "scope": {"kind": "post", "id": 7}}`; `id` is
  left out for `{"kind": "root"}`. The answer follows the same rule: a node the caller may assign at but cannot see
  comes back with `scope` null and `node_visible` false.
  `DELETE /api/v1/users/{user_id}/assignments/{assignment_id}` (204).
- Roles have a `kind` (`RoleResponse.kind`): `tree` roles hold tree permissions and are assigned at a node through the
  routes above; `system` roles hold system permissions and are assigned without a node:
  `GET /api/v1/users/{user_id}/system-assignments` (`[{id, role, created_at}]`),
  `POST /api/v1/users/{user_id}/system-assignments` (201) with `{"role_id": 5}`,
  `DELETE /api/v1/users/{user_id}/system-assignments/{assignment_id}` (204). The two writes need `user.update` at
  the root (`required.at_root`), the read `user.view` covering the user. Each route refuses the other kind (409
  `role_is_system` / `role_is_tree`). `POST /api/v1/roles/` takes `kind` (required, never changed); a role holds
  permissions of its kind's level only (409 `permission_level_mismatch`). `GET /api/v1/roles/?kind=system` lists one
  kind.
- The caller may assign only a role whose permissions they hold at that node, the root for a system role (and
  `user.update` there); a role must fit the boundary of the user's type for its kind (`tree_boundary`,
  `system_boundary`). Offer only roles that pass these checks. A grant outside the boundary never acts, even if some
  other path wrote it.
- A new user (`POST /api/v1/users/`, form fields `user_type` and an optional home: `post_id` or `home_group_id`)
  gets the base roles of the type: the tree base role at the home node (the home post or the home group; at the root
  without a home, or for `system_administrator`), and the system base roles; add more with the assignment routes. `PATCH /api/v1/users/{user_id}` with `user_type` changes the type
  and replaces the old base roles with the new ones (tree ones at the same nodes, or at the root for an `at_root`
  base role; system ones added and removed). A home move (`post_id` or `home_group_id` that changes the home) takes
  the tree base role from the old home node to the new one ("Users by unit" below).
- Built-in roles (`is_builtin`, `builtin_key`): tree `viewer`, `operator`, `senior_operator`, `analyst`,
  `administrator` (every tree permission: at a post, the administrator of the post; at a brigade, of the brigade; at
  the root, of all data), system `system_administrator`, `auditor`, `dictionary_editor`, `tag_editor`. They are
  read-only; `POST /api/v1/roles/{role_id}/clone` makes an editable copy (of the same kind).

### Problem codes of authorization and scope

| Code | Status | When |
|------|--------|------|
| `assignment_not_found` | 404 | The assignment is not one of this user's |
| `assignment_exists` | 409 | The user already holds this role at this node |
| `last_assignment_required` | 409 | The user's last assignment (of a live role) cannot be removed; also the permanent delete of a role that is the only assignment of an archived holder |
| `permission_level_mismatch` | 409 | A role gets a permission of the other level (`role_kind`, `permissions`) |
| `role_is_system`, `role_is_tree` | 409 | A system role on the tree assignment routes, a tree role on the system ones (`role_id`) |
| `role_exceeds_user_type` | 409 | The role holds permissions the boundary of the user's type does not allow (`user_type`, `excess_permissions`) |
| `user_type_ceiling_exceeded` | 409 | A type change while other assignments exceed the new type (`user_type`, `assignments`: `kind` (`tree` or `system`: the table of the `id`), `role`, `scope`, `node_visible`, `excess_permissions`; each assignment against the boundary of its kind; `scope` is null and `node_visible` false for a node the caller cannot see, as in `GET /users/{user_id}/assignments`) |
| `role_holders_exceed_user_type` | 409 | Permissions added to a role that the type of a holder does not allow (`users`) |
| `builtin_role_not_renamable`, `builtin_role_permissions_fixed`, `builtin_role_not_archivable`, `builtin_role_not_deletable` | 409 | Built-in roles cannot change (clone one) |
| `scope_group_not_found` | 404 | Unknown, archived or outside the caller's `scope_group.view` |
| `scope_group_not_archived` | 409 | Restore of a group that is not archived |
| `scope_group_not_empty` | 409 | Archive of a group that still has live groups or posts |
| `scope_group_cycle` | 409 | A group moved into its own subtree |
| `scope_group_depth_exceeded` | 409 | Groups nested deeper than `max_depth` (6) |
| `scope_group_name_taken` | 409 | The name is used under the same parent |
| `scope_group_parent_not_allowed` | 409 | A group of this kind cannot sit there (`group_kind`, `parent_kind`; `root` for none) |
| `corps_has_brigades` | 409 | Archive without cascade of a corps that still has active brigades |
| `last_admin_required`, `cannot_remove_own_admin` | 409 | The change would take the last effective administrator away, or the caller would stop being one (see "The last administrator") |

Field codes inside `validation_error`: `scope_id_required` (a group or post scope without `id`),
`scope_id_not_allowed` (the root with an `id`).

### The last administrator

One **effective administrator** must remain, someone who can log in and act as the administrator: an active, not
archived user holding the built-in `system_administrator` system role and the built-in `administrator` role at the
root, whose user type puts every permission of both in effect (only the type `system_administrator` does: holding the
roles under another type does not count), and, where login requires a client certificate (every environment but
development), with at least one active certificate (not revoked, not expired).

- A change that takes the last one away answers 409 `last_admin_required` and changes nothing: deactivating
  (`PATCH /users/{user_id}`) or archiving (`POST /users/{user_id}/archive`) them, changing their `user_type`
  (`PATCH /users/{user_id}`), removing their `administrator` assignment at the root
  (`DELETE /users/{user_id}/assignments/{assignment_id}`) or their `system_administrator` assignment
  (`DELETE /users/{user_id}/system-assignments/{assignment_id}`), or revoking their last active certificate
  (`POST /users/{user_id}/certificates/{certificate_id}/revoke`).
- An effective administrator cannot stop being one by taking a role or their type from themselves, whoever else
  remains: 409 `cannot_remove_own_admin`, answered first. Revoking one's own last certificate is allowed while another
  effective administrator remains.
- A change to a user who is not an effective administrator is never refused by this rule. Time is not guarded: when
  the certificate of the last one expires, nobody is refused, `GET /health` shows `system_administrators` 0 and
  `degraded`, and the operator issues a new certificate on the server (PKI.md).

### Corps and brigades

Corps > brigade > post. A brigade is optional: a post sits in a brigade, directly in a corps, or outside any corps
(in a plain scope group or under the root). Corps and brigades are scope groups with a `kind` (`corps`, `brigade`;
plain groups are `group`): a role assigned at a corps or brigade (`{"kind": "group", "id": ...}`) covers everything
below it, and `GET /scope-groups/tree` shows them with their `kind`. No new permissions: `scope_group.*` for the
units, `post.*` for what happens to their posts.

Who manages what: `scope_group.create`, `.update` and `.archive` are tree permissions (assignable at the root, a corps, a
brigade or a plain group; the built-in `administrator` role holds them, the operator types may not; a holder at the root manages
every corps, brigade and plain group). A write on a group needs
its permission covering the group's parent, the root for a corps or a root plain group:

| Holder of `scope_group.*` at | Manages |
|---|---|
| the root | every corps, brigade and plain group (as before) |
| a corps | the brigades of that corps: create, rename, archive, restore, move between corps it covers; not the corps itself |
| a brigade | nothing of the structure (a brigade holds no groups); not the brigade itself |
| a plain group | the plain groups inside it; not the group itself |

A move (`PATCH` with a new `corps_id` / `parent_id`) needs `scope_group.view` and `scope_group.update` covering the old
and the new parent (the current `corps_id` / `parent_id` sent back is no move). A rename without a move needs `scope_group.view` at the
parent too (the root for a corps or a root group), checked before the name: 403, never 409. Creating at the root (a corps, a root plain group) or
moving a group to the root also needs `scope_group.view` at the root (X.view AND X.create / X.update where it acts),
checked before the name: a holder of `scope_group.create` at the root who cannot see it gets 403, never 409.
A refusal is 403 `permission_required_for_action` with `action` `create_corps`, `update_corps`, `archive_corps`,
`restore_corps` (the same with `brigade` and `scope_group`), `move_brigade` or `move_scope_group`; a group outside the
caller's `scope_group.view` answers 404 first. Show the buttons of a group when the permission is in effect at its
parent: for a corps (parent: the root) or a plain group directly under the root that is `root_permissions` only (no parent entry), for a
brigade or a plain group inside another group `root_permissions` plus `group_permissions[<parent id>]` (the corps of a
brigade, the group a plain group sits in).

A move is an access change for the people at the destination: whoever holds a role at the new corps, brigade or group
gains it over the moved posts and their home users, and loses nothing it had at the old place except what it held
there; restoring a post or group makes the assignments made at it apply again. Who may move is decided by the
mover's own rights only.

- Where each kind sits: a corps directly under the root, a brigade directly in a corps, a plain group under the root
  or another plain group. The kind is fixed at create (`POST /corps/`, `POST /brigades/`; `POST /scope-groups/`
  makes plain groups). Anything else answers 409 `scope_group_parent_not_allowed` on every route.
- `GET/POST /api/v1/corps/`, `GET/PATCH /api/v1/corps/{corps_id}`, `GET /corps/{corps_id}/brigades`,
  `GET /corps/{corps_id}/posts` (posts at any depth); the same for `/api/v1/brigades/` with `corps_id` in the body,
  `corps_ids` as a list filter (the brigades of any of the corps; the single `corps_id` answers 422
  `extra_forbidden`; it follows "Filters outside your rights" with `scope_group.view`), and
  `GET /brigades/{brigade_id}/posts`. The corps list filters by `id` (exact) and `name_contains` only. Answers:
  `CorpsResponse` (`brigade_count`, `post_count`: active ones the caller sees), `BrigadeResponse` (`corps_id`,
  `post_count`). An id of another kind, an archived or invisible one: 404 `scope_group_not_found`. Names are unique within a parent (corps share the root
  with root plain groups). Names compare by the database collation: case, accents and trailing spaces do not make a
  different name (409 `scope_group_name_taken`).
- Moving a brigade (`PATCH /brigades/{id}` with `corps_id`) takes its posts along and needs `scope_group.update`,
  `post.update` and `post.view` covering the old and the new corps.
- `POST /corps/{id}/archive` and `POST /brigades/{id}/archive` take `?cascade=true|false` (default false):

  | | cascade=false | cascade=true |
  |---|---|---|
  | brigade | its active posts move into its corps (`post.update` and `post.view` at the brigade and the corps) | the brigade and its active posts are archived (`post.archive` and `post.view` at the brigade) |
  | corps | 409 `corps_has_brigades` while it has an active brigade; its active posts leave it, directly under the root (`post.update` and `post.view` at the corps and the root) | the corps, its active brigades and every active post below are archived (`post.archive` and `post.view` at the corps) |

  `scope_group.archive` must cover the parent of the node too (the root for a corps, the corps for a brigade; also
  for restore), and `post.view` wherever posts change (the unit, and the destination of a detach). The post
  permissions are asked only when an active post would change: none for an empty unit (cascade or not), and a corps
  detach counts only the posts directly in the corps (one with an active brigade answers 409 `corps_has_brigades`
  without asking them). A missing permission answers 403 `permission_required_for_action` and nothing changes. Moving posts out changes access: holders of a role at the archived unit lose those posts.
  Restore (`POST /{id}/restore`) brings back the node only; list the archived brigades and posts below with
  `include_deleted=true` and restore them one by one. A brigade whose corps is archived: restore the corps first
  (404 `scope_group_not_found`).
- `PostResponse.corps` and `.brigade` (`{id, name}` or null) are where the post sits now. Posts (lists and search)
  filter by `corps_ids` / `brigade_ids` (any of the values) and `group_ids`; `corps_ids` includes the posts of their
  brigades; an id of another kind gives an empty list. A unit filter narrows what the caller sees, never widens it;
  ids outside the caller's rights are dropped, and only a field with none inside answers 403 `filter_outside_scope`
  (see "Filters outside your rights").
- The home node of a user is a post (`post_id`) or a scope group of any kind (`home_group_id`: the staff of a
  corps, a brigade or a plain group), never both, or none. It says who manages the user and grants nothing by
  itself. A permission "covers" a user by the home: in effect at the home post; held at the home group or above it
  (a grant at a brigade or a post below a corps does not cover the staff of the corps); held at the root for a user
  without a home. Every route about one user (the record, changes, sessions, assignments, certificates), the user
  lists, the certificate list and the user figures of `GET /statistics/` read this one rule. Set the home with the
  form fields `post_id` or `home_group_id` of `POST /users/` and `PATCH /users/{user_id}`: both at once answer 422
  (`home_node_conflict` on `home_group_id`), setting one clears the other, a home cannot be removed. The caller
  needs `user.create` (create) or `user.update` (a move; the user's current home too) covering the new home: 403
  `permission_required_for_action`, the same body for an unknown or archived post or group outside the caller's
  scope; inside it an unknown one answers 404 (`post_not_found`, `scope_group_not_found`) and an archived one 409
  (`post_archived`, `scope_group_archived`); the current home sent again is accepted. A group with a waiting move
  ("A move during work") can become a home.
- The base role follows the home. A home move (post to post, post to group, group to group, group to post) removes
  the user's assignment of the tree base role of their type at the old home node and gives that role at the new
  home, in the transaction of the move: the new assignment has a new `id`, `created_at` and the caller as its
  author; when the user already holds the role at the new home that assignment is kept and the old one is only
  removed. Nothing else changes: roles given by hand stay where they are (another role at the old home, and the
  base role itself at any other node: the API cannot tell it from one given by hand, so a user moved before this
  rule keeps the base role at the earlier home until it is removed there), a base role that acts at the root
  (`system_administrator`) and the system roles stay. A user without a home has the base role at the root: the
  first home takes it from the root to the home node (an `administrator` without a home is the administrator of all
  data, with a home post of that post). Moving the base role is granting it: besides `user.update` covering both
  homes the caller needs `user.update` and every permission of the base role at the new home, as
  `POST /users/{user_id}/assignments` asks (403 `grant_exceeds_own_permissions` with `missing`; answered before
  the state of the new node, and nothing of the request is written: no half move). With `user_type` in the same
  request the answer is that of two requests, the type change and then the home move: the base role that moves,
  and that the caller must be able to grant at the new home, is the new type's (operator to viewer with a move
  needs the viewer role there, not the operator role), and the user ends with it at the new home once. Two
  cases end at the root instead: a new type whose base role acts at the root (`system_administrator`) puts it
  there, and a change away from `system_administrator` leaves `administrator` at the root, because a type change
  keeps the node of the role it replaces and the move takes along only what sits at the old home (so only a user
  who had no home takes it to the new home); give it at the home and remove it at the root with the assignment
  routes if the user is to administer the home only. Users moved before this rule (2026-12-10) kept the base
  role at an earlier home and their next move moves nothing: the operator lists them with
  `python -m app.backend.cli.authz_report --base-roles` and move them with `python -m app.backend.cli.base_roles [--apply]` (DEPLOYMENT.md; its audit rows carry `via` `base_roles` and no `user_id`). The audit log gets `role_assignment.delete` at the old node and `role_assignment.create`
  at the new one next to `user.update` (whose `new_values.moved_assignments` holds `before` and `after` or
  `merged_into`); the events are the two `user.changed` of the move (refetch `/assignments`).
- Nothing counts the users homed at a group: `PostResponse.user_count` and the presence figures of a post count the
  users homed at that post only, and groups have no such counter. List them with `group_ids` / `corps_ids` /
  `brigade_ids` and `membership=home` (the home side also matches the home posts below the unit).
- User records carry `post_id`, `home_group_id`, `home` (`{kind: "post" | "group", id, name, ...}`: the home post's
  name and code, or the home group's name and kind), `post`, `brigade` and `corps` (for a home group: the group
  itself when it is a brigade or a corps, and the corps above it). `post_ids`, `group_ids`,
  `brigade_ids` and `corps_ids` on `GET /users/` and `/search/users` match users whose home is the node or below it
  (a home post there, or a home group that is the node or lies below it),
  or who hold an assignment (a tree role, not archived, on a node not archived) at the node or below it; `membership`
  selects `any` (default), `home` or `assigned`. `post_ids` therefore does not mean the home post only: for the home
  post alone (what `PostResponse.user_count` counts) pass `membership=home`. The base role of a user sits at its home
  node and follows it when the user is moved, so after a move `post_ids=<old post>` lists the user only through a
  role given by hand there (assigned); in production `assigned` usually includes the home users too. These
  filters keep, with every `membership`, the nodes within the caller's rights ("Filters outside your rights", rights
  `user.view`): a post where `user.view` is in effect, a group inside a subtree where the caller holds
  `scope_group.view` or on one path with a node where it holds `user.view` (the user records name those units); the
  other ids are dropped, and a field with none inside answers 403 `filter_outside_scope`. The assigned side
  (`assigned`, and `any`) counts only assignments at nodes the caller may name, the rule of
  `GET /users/{user_id}/assignments`: a post where `post.view` is in effect, a group as above; an assignment those
  answers hide (`scope` null, `node_visible` false) never matches, also when the filter names a unit above it.
  Offer a unit filter from `GET /scope-groups/tree` or from the `brigade` / `corps` of the user records the caller
  reads.
- `ObservationWithMedia.corps` and `.brigade` are where the post was when the observation was created, recorded at
  create and never changed (a later move of the post or the brigade does not change them); the names are today's.
  An observation created while its post moves may record the place from just before the move.
  An observation that had no saved unit at all (created before its post was put into a unit) has the units the post
  was in when the operator ran `cli.units fill-history` (DEPLOYMENT.md): that run is part of the recorded history,
  and `placement=current` is not affected by it. The command may be run again after later placements; it adds rows
  only to observations that still have none, and existing rows never change.
- Unit names on posts and observations are shown to anyone who sees the post or observation, without
  `scope_group.view`; user records show the home's name (the home post's name and code, the home group's name and
  kind) and its units the same way: whoever sees a user homed at a group holds `user.view` at that group or above
  it, or is that user.
- Observations (lists, search and the report) and media lists filter by `corps_ids` / `brigade_ids` (any of the
  values), with `placement`: `recorded` (the
  default: where the post was when the observation was created) or `current` (where the post is now; posts archived
  since are left out). `placement` only chooses which unit an observation belongs to; both read today's data, and the
  period is always its own filter (`observed_at_*`, `created_at_*`). Example: a post moved from brigade 10 to
  brigade 20 in June; for March, `brigade_ids=10` finds its March observations with `recorded` and not with
  `current`. Access still follows today's tree: a caller with a role at brigade 10 only does not see that post any
  more, whatever the placement. The other way round, a caller with a role at the post (now in brigade 20) may still
  filter by `brigade_ids=10` with `recorded`, because its own observations record that brigade ("Filters outside your
  rights"); with `current` brigade 10 is outside its rights.
- `POST /observations/report`: `corps_ids`, `brigade_ids`, `placement`; the `all_fields` report has the columns
  "Корпус" and "Бригада" (as the placement says; a unit archived today is marked " (архівовано)").
- `GET /corps/{id}/observation-stats`, `GET /brigades/{id}/observation-stats` (`observation.view`): the counters of
  `GET /posts/{id}/observation-stats` over the unit (`placement`, the same period parameters), counting the posts
  where `observation.view` is in effect. The unit must lie where the caller holds `scope_group.view` or
  `observation.view`, or have a post under it now where `observation.view` is in effect (so the commander of a brigade
  counts its corps, and the viewer of one post its brigade, each only for the posts they see); otherwise 404
  `scope_group_not_found`, like an unknown id. An archived unit keeps answering its history.
- The stats routes (corps, brigade, post and `GET /statistics`) answer 422 `stats_period_out_of_range` for a period whose
  buckets or default start (`date_to` minus 30 days) would leave the calendar (years 1 to 9999, e.g.
  `date_to=9999-12-31T23:00:00Z`); a future period of ordinary dates is fine. Any
  datetime parameter or body time whose UTC instant leaves the calendar (`0001-01-01T00:00:00+01:00`) is a field error
  `time_out_of_range` (params `earliest`, `latest`), as for `observed_at` out of its bounds.

## Workspaces

A workspace is the node of the scope tree the web is working in: a post, a scope group (corps, brigade, plain
group) or the root. It is a convenience of the screen, never a right: it grants nothing and filters nothing.
Every request is checked by the caller's own permissions exactly as without it.

### The switcher: `GET /api/v1/auth/workspaces`

Needs only an authenticated user. It lists the nodes the caller can open, one level at a time:

- Query: `parent` (`root`, `g:<id>` or `p:<id>`; without it, or with `root`, the top level: both answer the same),
  `q` (name or code), `kind` (`post`, `group`), `include_archived`, `page`, `page_size` (at most 200), `sort_order`.
- Answer: `{items, count_total, page, page_size, switcher}`. An item has `key` (`g:<id>` / `p:<id>`, the value for
  `X-Workspace`), `kind`, `id`, `name`, `code` (posts), `group_kind` (`corps`, `brigade`, `group`; null for a post),
  `is_archived`, `is_home` (the caller's home post or home group), `has_children` (something openable below it: show
  an expander) and `permissions`.
- `switcher` is true when the caller has a choice of workspace (a tree grant at the root, or more than one node with a
  permission of their own). When it is false, do not show the switcher; the home node is the workspace.
- Order is by name (case-insensitive), then kind, then id; `q` and the order apply to every child of the parent and the
  page is cut after them, so `count_total` is the number of matches. A group is listed when `scope_group.view` is
  covered there, or as a folder when an openable post or group lies below it (a brigade administrator without
  `scope_group.view` still sees the brigade). An archived node is listed only with `include_archived` and its archive
  permission in effect there; a folder that leads only to archived nodes is not listed without it.
- `permissions` are hints for the screen (what to show as enabled): the tree permissions in effect at that node (system
  permissions are not bound to a node and are not listed). Never decide access from them: the route answers 403 where
  a permission lacks.
- A `parent` that cannot be opened (unknown, archived without the archive permission, foreign, out of range) is 403
  `workspace_access_denied`, one body for every reason; a malformed one (`p:0`, `p:007`, `g:-1`) is 422
  `workspace_invalid`.

### The headers

Two optional request headers on every operation behind authentication (not on login, refresh or the event stream,
which ignore them):

| Header | Value | Meaning |
|--------|-------|---------|
| `X-Workspace` | `root`, `g:<id>`, `p:<id>` | The node the client works in. Recorded in the audit rows the request writes |
| `X-Workspace-Mode` | `work` (default), `view` | `view` refuses writes (below); it needs `X-Workspace` |

- A malformed value is 422 `workspace_invalid` / `workspace_mode_invalid` (`location: header`); `view` without
  `X-Workspace` is 422 `workspace_required`.
- A node the caller cannot open is 403 `workspace_access_denied`, with one body whatever the reason, so it confirms
  nothing about a hidden node. `workspace_access_denied` is declared by every operation that takes the headers.
- Once a stored workspace stops being openable (rights changed, the node archived) every authenticated request answers
  403 `workspace_access_denied` as long as the header is sent: `GET /auth/me`, `GET /auth/workspaces` and logout
  included. The web must drop the header (and choose a workspace again from `GET /auth/workspaces`) when it sees that
  code. Event messages `rights_changed` and `scope.changed` are the hint to check.
- Never infer a filter from the workspace. The API does not narrow a list, a count or a report by it: a screen that
  shows one post sends `post_ids` itself (a list filter, checked by the owner rule of "Filters outside your rights"),
  and a screen that shows everything the caller may see sends nothing.
- nginx: the `/_stream_auth` check of media streams caches a 200 for 30 s on a key that does not include these
  headers, so a stream request with a malformed or foreign `X-Workspace` may be served from that cache. It is a GET
  with the same token; do not build anything on a header being checked there.

### View mode

`X-Workspace-Mode: view` makes the screen read-only: a request whose method is not GET, HEAD or OPTIONS is refused
with 403 `workspace_read_only` before any handler code runs, so nothing is written (no row, no audit entry), unless
its operation carries `x-workspace-read: true` in the OpenAPI document (a POST that only reads). The marked ones:

- `POST /auth/check-permission`, `POST /auth/logout`
- `POST /observations/report` (an export; its audit row is still written)
- `POST /media/list-all-attached` (a list; the observation id is in the body)
- `POST /users/{user_id}/certificates/{certificate_id}/export` (the `.p12` package: owner decision, view mode allows
  it; `certificate.export` and every other check still run, and its audit row is written)

`workspace_read_only` is declared only by the operations that can answer it (not by GET operations or the marked
ones). A signed share link (`POST /media/{id}/share`) is not a read: it hands out a URL that works without a token, so
view mode refuses it (and it needs `media.create` besides `media.view`). `GET /moves/{id}` runs no due move in view mode.

openapi-typescript marks a read POST by the extension on the operation; the web reads the marker from the document
(for example to keep a button of a marked POST enabled in view mode) and treats `workspace_read_only` as "this screen is
read-only", not as a missing permission.

### In the audit log

An audit row written in a request with `X-Workspace` records the node as `workspace` (`kind`, `id`, `name`), next to
`scope` (where the event happened; the workspace is where the client was working). The log filters with
`workspace_post_ids` and `workspace_group_ids` (the exact node, narrowed like `post_ids` and `group_ids`: 403
`filter_outside_scope` when none is within the reader's rights). A reader is told of a workspace only where they may
be told of the node (the rights of the rows of the list; for the export, of its rows and filters); otherwise
`workspace` is null. The CSV export ends with `workspace_kind`, `workspace_id`, `workspace_name`.

## Real-time events

`GET /api/v1/events/stream` tells the web client, within about a second, that something it shows has changed. It is a
hint to refetch through the REST routes: never data, never history. Everything keeps working without it (a server
with events off, HTTP/1.1, a lost stream): the client then refetches as it does today.

### The route

Any authenticated user. One stream per tab, read with `fetch` (`Authorization: Bearer`, `Accept: text/event-stream`;
`EventSource` cannot send the token), and only over HTTP/2: on HTTP/1.1 a browser holds 6 connections per server,
and at 6 tabs every request of the app hangs. The starter `api-contract/web-kit/src/api/events.ts` does all of the
below (WEB_TOOLING.md section 11).

| Answer | Meaning | Client does |
|---|---|---|
| `200` `text/event-stream` | The stream | Read it |
| `204` | Events are off on this server | Stop until the page reloads; keep working on refetch |
| `401` problem | As any request | Stop; the normal authentication flow decides. Never reconnect in a loop on a 401 |
| `503` problem `event_stream_capacity`, `Retry-After` | This server holds as many streams as it can (`Retry-After` 5 to 30 s), it is stopping, or its event hub has not started yet: the server retries the start in the background (`Retry-After` 30 to 120 s) | Back off, at least `Retry-After`; keep working on refetch meanwhile |
| `429`, `502`, `503`, `504`, no problem body | nginx ("Errors"): too many streams of one client certificate (32), too many connects, the API restarting | Back off by status |

### Messages

Every message is one block: `id:` the position, `event:` the type, `data:` one line of JSON, `retry:` when the server
sets it. All are one union, `components["schemas"]["StreamMessage"]`, discriminated by `type`.

| `type` | When | Fields |
|---|---|---|
| `ready` | First message of a connection | none |
| `heartbeat` | About every 20 s | none |
| `reload` | The server cannot replay from the position sent (unknown, too old, too far behind, from before a restore): refetch what is on screen, your own rights (`GET /auth/me`) included | `refetch_within_ms` |
| `rights_changed` | Your own rights in effect changed (see "Your own rights" below): reread `GET /auth/me` | `refetch_within_ms` |
| `close` | The server ends the stream; the connection then ends | `data.reason`: `token_expired`, `session_ended`, `restart`, `lifetime` |
| `move.changed` | A queued move changed state (waiting, done, cancelled, failed) | `data.move_id`, `data.move_status` |
| `scope.changed` | The scope tree changed around this node: a move (the node and its old place), an archive or a restore (the node), a create (the new node's parent: the group of a new post, the parent of a new group, the corps of a new brigade, the root for a new corps or a post or group directly under it) | none |
| `security.certificate_mismatch` | A valid token of a session came with another client certificate: refused, the session stays, an audit row records it (at most one per session in 5 minutes, this event exactly as often). Only to holders of `audit.view`, never to the user of the session | `data.audit_log_id` (`GET /audit-logs/{audit_log_id}`), `data.session_user_id` |
| `user.changed` | A user record changed (see "The administration" below) | `data.subject_user_id` |
| `certificate.changed` | A certificate of a user was issued, uploaded or revoked | `data.subject_user_id`, `data.certificate_id` |
| `session.changed` | A login, a logout or a session ended by the server | `data.subject_user_id` |
| `role.changed` | A role, its permissions or its state changed | `data.role_id` |
| `dictionary.changed` | An entry of a dictionary changed | `data.dictionary`: `categories`, `signal_types`, `tags`, `media_formats`, `guides`, `places` |
| `observation.changed` | An observation was created, updated, archived or restored (see "Observations and media" below) | `data.observation_id`, `data.observation_change`: `created`, `updated`, `archived`, `restored` |
| `media.changed` | A media file was stored, archived, restored, or its poster or storyboard was processed | `data.media_id`, `data.observation_id`, `data.media_change`: `created`, `archived`, `restored`, `processed` |

A domain event (every type but `ready`, `heartbeat`, `reload`, `rights_changed`, `close`) also carries `id`, `v`, `occurred_at`,
`scope` (`{kind, id}`; `id` absent at the root; absent when the event has no place: an event of one user, a role, a
dictionary) and `refetch_within_ms`. A new type is added to the union: the exhaustive `switch` of the web client then
fails to compile until it handles it.

### The administration

Every page of the administration (users, their roles, certificates and sessions, roles, dictionaries, guides) is built
on these events plus a refetch through REST, never on polling alone. An event names ids and enum values only: read
what it names, if it is on screen, after the random wait of `refetch_within_ms`. One event per operation (a user
created with its base roles is one `user.changed`), published in the transaction of the change, so a refused or failed
write sends nothing. Each type is conflated by what it names: while a stream is behind, only the latest event of one
user, certificate, role or dictionary waits in its queue.

| Type | When | Who receives it | Refetch |
|---|---|---|---|
| `user.changed` | A user is created, updated (name, alias, home post or group, activation, user type), archived or restored; a tree or system role assignment is added or removed (directly, by a type change, or by a home move, which removes the base role at the old home and gives it at the new one) | Holders of `user.view` covering the user by the home node (`scope`: the home post; the home group, `{kind: "group", id}`, delivered to holders at the group and above it only, never below it; the root for a user without a home), as `GET /users/{user_id}` decides; and the user themself. A home move sends a second event at the old home, for those who just lost sight of the user | `GET /users/{subject_user_id}` and what the page shows of it (`/assignments`, `/system-assignments`); your own id: `GET /auth/me` (your rights may have changed) |
| `certificate.changed` | A certificate is issued, uploaded or revoked (by the API or the CLI); never an export | Holders of `certificate.view` covering the user by the home node (as `user.changed`), and the user | `GET /users/{subject_user_id}/certificates` |
| `session.changed` | A login, a logout, a session ended by an administrator, by a revocation of its certificate, by a deactivation, archive or type change, by a refresh token used again. Never a session that only went idle or expired (computed when read), never a touch | Holders of `user.view` covering the user by the home node (as `user.changed`), and the user (their own devices) | `GET /users/{subject_user_id}/sessions`; the online state and last login of the user record |
| `role.changed` | A role is created, cloned, updated, archived, restored or deleted permanently, or a permission is added to it or removed from it | Holders of `role.view` at any node in effect (no `scope`) | `GET /roles/{role_id}` and `/permissions` (404 after a permanent delete); assignment lists that show the role |
| `dictionary.changed` | An entry of a dictionary is created, updated, archived or restored (a guide's files too) | `categories`, `signal_types`, `tags`, `media_formats`: holders of `category.view`, `signal_type.view`, `tag.view`, `media_format.view` at any node in effect; `guides` and `places`: every stream (reading them needs only a login). No `scope` | The list named, and the pickers that use it |

### Observations and media

The work screens that show observations or media of a post (lists, an observation with its bands and media, a media
viewer) are built on these events plus a refetch through REST, never on polling alone. The same rules as for the
administration: ids and enum values only, one event per operation in the transaction of the change (a refused or
failed write sends nothing), read what it names if it is on screen after the random wait of `refetch_within_ms`.
Both types come at the post (`scope`: `{kind: "post", id}`) and go to the holders of the view permission in effect
there, exactly as the REST read decides (inherited from a group or the root; a grant on an archived post no longer
counts).

| Type | When | Who receives it | Refetch |
|---|---|---|---|
| `observation.changed` | `created`: `POST /observations/create`. `updated`: `PUT /observations/{id}` (any field, its tags), `POST /observations/{id}/disappeared`, and every band change (`/observations/{id}/frequencies`: add, update, archive, restore). `archived` / `restored`: those routes | Holders of `observation.view` in effect at the post | The observation: there is no `GET /observations/{observation_id}`; read it with `GET /observations/list-all?id=<observation_id>` (an array of zero or one: an empty one means the caller no longer sees it, and an `archived` one is read with `include_deleted=true`, which needs `observation.archive`). A list: refetch the page it shows (an `archived` one leaves a list without `include_deleted`) |
| `media.changed` | `created`: a file stored by any upload (`POST /media/upload`, `/media/nginx-upload`, the `complete` of a resumable upload), once, at the end. `archived` / `restored`: those routes. `processed`: the media worker ended a video's poster or storyboard ready, failed or unsupported (`thumbnail_status` / `storyboard_status` changed) | Holders of `media.view` in effect at the post of the media's observation; media of old data without an observation (listed nowhere) sends none | The media: `GET /media/{media_id}/info`. On `created`, `archived`, `restored` also the media list of that observation (`?observation_ids=<observation_id>`) (and `media_ids` of that observation, present only with `media.view` at the post) |

- **Conflated per observation and per media.** While a stream is behind only the latest event of one observation or
  one media waits in its queue, so a `created` may arrive as the `updated` (or `processed`) that followed it. A list
  that receives an event for an id it does not show treats it as new: refetch the list, never drop the event.
- **Coarse, never progress.** No event per chunk, per upload session (create, abort) or per percent: a page that shows
  an upload in progress reads `GET /media/uploads/{upload_id}` as it does today. A poster that failed and waits for a
  retry is still `pending` and sends nothing; `processing` sends nothing either.
- **Not on events:** a share link (`POST /media/{id}/share`, nothing on the media changes), `POST
  /media/{id}/thumbnail/regenerate` (the page that asked refetches itself; the worker's outcome comes as
  `processed`), the observation counters (`observation-stats`: refetch
  them on an `observation.changed` of a post on screen if the page shows them). An archive of a post or of a unit
  above it sends no event per observation: its `scope.changed` tells the tree, and the page reloads what it shows.
- A user's own write is refetched at once by the page that made it (its answer already holds the new state); the
  event of it arrives too and may be skipped by `id` or refetched once more, harmless either way.

### Your own rights: `rights_changed`

The menu and the buttons come from `GET /auth/me` (`permissions`, `system_permissions`, `root_permissions`,
`post_permissions`, `group_permissions`). When what is in effect for the user changes, every stream of that user gets
`rights_changed`, also when no event names them: a permission added to or removed from a role they hold (they may not
hold `role.view`, so `role.changed` is not theirs), a role they hold archived or restored, a node where they hold a role
archived or restored, a post or group moved into or out of a group where they hold a role, their own assignments or
user type. The client rereads `GET /auth/me` with `X-Activity: background` after a random wait below
`refetch_within_ms` and rebuilds the menu and the buttons from it; a page the user can no longer open answers `403` on
its next request as before.

- It carries no `id` (no event of the outbox) and is never sent at a first connect: read `GET /auth/me` on every page
  load as today. A stream that reconnects with its position is told of a change it missed while it was away; a
  `reload` asks for everything on screen, the menu (`GET /auth/me`) included. While a stream is behind only one waits
  in its queue.
- The server compares what is in effect, not what changed: a permission removed from a role that the user still holds
  through another role, or one their user type never put in effect, sends nothing. A rare refetch finds nothing new.
- A `user.changed` about the user themself or a `scope.changed` may come in the same moment: one refetch of
  `GET /auth/me` serves them all.
- Through events (a role, an assignment, an archive, a move) it comes within about a second; anything else (a change
  made with events off) within 30 s, at the server's rights refresh.

Not on events: audit log rows, backups and the database status, statistics. A database restore sends none of these
(it is no request of the API): it ends the sessions of the backup (`close` `session_ended`), and a position from
before it gives `reload`.

### Two ids, both opaque

- The `id:` line of a block is a **position**: store what it gives, from every block (heartbeats included), and send
  it back as `Last-Event-ID` when reconnecting. Never compare, compute or parse it. Keep it in memory per tab and per
  login, never in `localStorage`; after a new login start without one.
- The `id` in the JSON is the **identity** of an event: ignore one already seen. It may be lower than a position
  already seen (a late commit).

A position the server cannot answer for gives `reload`, never an error.

### Delivery

- **At least once**: a repeat is possible; skip an `id` already seen (a bounded set of the last 2,000 is enough).
- **Order holds within one resource only.** Two changes of one resource arrive in the order they were made; changes
  of different resources may arrive in any order. A refetch reads the latest state anyway.
- **A stream may end at any time.** Reconnect with the position after `retry` (sent at the start of each connection,
  3 to 15 s); after a network error or a `429` / `502` / `503` / `504` wait a random time between `retry` and
  `min(60 s, retry x 2^n)`, and at least `Retry-After` when the answer has one. `close` `restart` carries its own
  `retry` (1 to 60 s): wait that long.
- **A stream lives about 10 minutes.** After at most `events.max_stream_seconds` (600 s by default; each stream up to
  10 percent earlier at random, so streams opened together do not end together) the server sends `close` `lifetime`
  with a `retry` of 1 to 3 s and ends the stream. Reconnect with the position of that block after its `retry`: what
  happened meanwhile is replayed, nothing is lost (a position the server can no longer answer for gives `reload`, as
  after any reconnect). The token still works: no refresh. It bounds what a stream the client stopped reading holds
  on the server (one HTTP/2 stream held by flow control: neither nginx nor the server notices it otherwise); such a
  response is given up 60 s after its lifetime. Handle every `close` reason you do not know as `lifetime`.
- **`close` `token_expired`**: refresh (`X-Activity: background`), then reconnect with the position. A refresh
  answered `429` (nginx) did nothing: the refresh token is still the current one, so try the refresh again after a
  random back-off, at least its `Retry-After`, for as long as it takes. A refresh answered `502` / `503` / `504` or the
  API's `503`, or one that threw (a lost answer), may have rotated the tokens all the same (a late commit): the old
  refresh token is then forgiven for `security.refresh_reuse_grace_seconds` (30 s) only, and a retry after that ends
  the session for every tab (`refresh_token_reused`). So retry such a refresh only within 25 s of the first failure
  (the back-off capped to fit; the web kit's `REFRESH_RETRY_WINDOW_MS`), then stop the stream and log in again. Never
  connect with the old token meanwhile. A refusal of the API (`401`) stops the stream at once.
- **A `retry` on a `close` block is for that one reconnect.** The back-off base is the `retry` of the stream's other
  blocks (`ready`): after `close` `lifetime` (1 to 3 s) or `restart` the next failure still backs off from that base.
- **Watchdog**: a connect may take over a minute (nginx delays connects after a deploy): allow 120 s for the answer,
  and 65 s without a byte once connected, then abort and reconnect.

### `refetch_within_ms`: never refetch at once

A client that refetches because of an event waits a random time below `refetch_within_ms`. The server computes it
so that one event never asks the API for more than about 30 requests per second, whoever receives it. It is not
optional: one event to 1,000 clients refetching at once took the normal API to p95 5.6 s; spread over 30 s, 126 ms.
Refetch only what is on screen; a hidden tab marks itself stale and refetches when it is shown. A user's own action
is refetched at once by the page that made it.

### Background requests: `X-Activity: background`

Send `X-Activity: background` with every request the user did not cause: the refetches events ask for, pollers
(`GET /moves/{id}`), the refresh a tab makes for its stream. It is authorized as any other request and does not
count as activity: the session's idle end does not move. `POST /auth/refresh` with it still rotates the tokens.
Opening and holding a stream is not activity either. So a session ends when the user leaves, whatever the tab
receives.

### When what shows

- A right lost stops the events of that place within 30 s (the same bound as `/stream`); a right lost or gained
  through the user's own assignments, user type or a role they hold applies at once, with the `user.changed` or
  `role.changed` that tells of it; the tab learns of its own new rights from `rights_changed`.
- A session that ends (logout, idle timeout, a revocation, an account or certificate change) closes its streams with
  `session_ended` within 10 s: stop and leave the page to the normal flow.
- The access token's expiry closes the stream with `token_expired`: refresh with `X-Activity: background`, then
  reconnect.
- A server stopping closes every stream with `restart`.

What a thin event can tell is no more than REST shows: ids and timing where the permission is in effect. Positions
rise with every event of the system, so the global event rate is visible, as it is through sequential ids in REST.

## Creating an observation

`POST /api/v1/observations/create` takes an optional request header `Idempotency-Key` (in the spirit of the IETF
draft "The Idempotency-Key HTTP Header Field"), so a submit whose answer was lost (a timeout, a closed tab, a
dropped connection, a 5xx from the infrastructure) can be sent again without storing the observation twice:

- **The key belongs to the form's content, not to a click.** The user never sees or types it. Make it the first
  time a filled form is sent (`newSubmitKey()` in the web kit: a UUID; 16 to 64 letters, digits, `-` and `_`) and
  keep it with the draft (in `localStorage` too, so a reload or a crashed tab sends the same key). Every further
  press of "Send" with the fields unchanged sends the same key, however often the user presses it and whatever the
  last answer was. Drop it in exactly two cases: the user changes a field (that is another request: the next send
  makes a new key), or an answer 200 arrives and the form is cleared for a new draft. Never use one key for two
  different observations.
- **A repeat answers the first result.** The same key with the same request (the members the body sets, read as the
  API reads them: their order, repeated tag ids and the time zone of `observed_at` do not count; a value sent as a
  string in another form, `"433.9"` against `"433.900"`, does: send the retry byte for byte as the first) answers 200
  with the observation the first request created, as it is now (`is_deleted` shows if it was archived since), with
  the response header `Idempotency-Replayed: true`. Nothing is written
  again: no second observation, audit row or `observation.changed`. A body without `observed_at` replays too, with
  the time of the first request.
- **An observation archived since is still answered (200, `is_deleted: true`), never 404** (owner decision
  2026-12-09). The form is cleared only on a 200; a 404 would keep the fields, the user would press "Send" again and
  the observation an administrator archived would come back as a new one. The repeat shows the observation as it was
  stored when archived (an archived observation cannot be edited), which the user could read before.
- **A post archived since** replays only for a user whose rights reach the post from a group above it. A grant at
  the archived post itself no longer applies (the usual operator, whose base role sits at the home post): the repeat
  answers 403 like any create there. No duplicate can follow: a new key answers 403 too.
- **Another request with the key** answers 422 `idempotency_key_reused`. With the rule above it does not happen (a
  changed field drops the key): it is a fault of the client, not a message for the user; make a new key and send
  again.
- **A malformed key** answers 422 `validation_error` with the item `idempotency_key_invalid`, `parameter`
  `Idempotency-Key`, `location` `header`.
- **The access checks run first.** A repeat by a user who lost `observation.view` or `observation.create` at the
  post answers 403 like any create. A key belongs to its user: another user's same key is another key.
- **Two sends at once** (a double click): one observation; one answer carries `Idempotency-Replayed: true`.
- A key answers for at least 24 hours (the media worker removes older ones in its sweep). Without the header the route behaves as it always did. After a database restore keys
  younger than the backup are gone, so a retry across a restore may create once more (BACKUPS.md).

What the form does with each answer:

| Answer | The form |
|---|---|
| 200, no `Idempotency-Replayed` | clear the fields and the key, show the new observation |
| 200, `Idempotency-Replayed: true`, `is_deleted: false` | the same: the first send arrived, only its answer was lost |
| 200, `Idempotency-Replayed: true`, `is_deleted: true` | clear the fields and the key; tell the user "your observation was received earlier and has been archived since"; never send it again by itself |
| 422 `idempotency_key_reused` | keep the fields; a fault of the client: new key, send again |
| 422 `validation_error`, 403, 404, 409 | keep the fields and the key; show the problem (the user fixes a field: that drops the key) |
| 5xx, an infrastructure error, a timeout, no answer | keep the fields and the key; the next "Send" (or an automatic retry) uses the same key |

A send whose answer was lost and whose fields the user then changed before sending again creates a second
observation with the changed content (accepted: the user sent two different observations).

## A move during work

Three requests change where data sits in the scope tree: `PUT /posts/{id}` with `group_id`,
`PATCH /scope-groups/{id}` with `parent_id`, `PATCH /brigades/{id}` with `corps_id`. The moved subtree is the node and
everything below it; "uploads below it" are the resumable upload sessions (`open` or `completing`) of its posts.

**A move states where it thinks the node is.** Every move carries the value the client read: `expected_group_id`,
`expected_parent_id`, `expected_corps_id`. Presence counts: `null` is a value (directly under the root), a field left
out is none. So two administrators, or a form left open, never overwrite each other. Checked under the lock of the
row, `force` or not, in this order:

| The request | Answer | What happens |
|-------------|--------|--------------|
| The node already sits at the target and the expected value is another one | 200 with the record and `already_there: true` | The move has happened (another administrator, a retry). Nothing is written, no audit row, and the other fields sent are not applied either: show the record, ask the user again if they changed something |
| The target differs and the expected value is missing or not the current one | 409 `move_conflict` with the current place | Nothing moves. Read the record, tell the user, let them decide again |
| The target is the current value, with no expected value or with that same value | 200, `already_there: false` | No move was asked: an ordinary edit, the other fields apply |
| The target differs and the expected value is the current one | One of the answers below | The move goes on |

`already_there` is on the answer of these three routes only, and it is `false` on every ordinary answer.

**A client that sends the whole record must send the expected value it read.** Sending the whole record without one
works for as long as the place is unchanged, because the current value sent back is an ordinary edit. The moment the node
has moved, an old form names the old place: that answers 409 `move_conflict`, and neither the place nor the other fields
of the form are changed. Before this rule such a save silently moved the node back.

`move_conflict` says where the node is in `current_place`: `root` (directly under the root), `group` with
`current_group_id`, or `hidden`, a group outside the caller's `scope_group.view`, whose id stays out of the answer (read
the record, its route decides what it shows). A value of `expected_*` sent without the field it belongs to is not read.

| Situation, once the move goes on | The move answers | What happens |
|-----------|------------------|--------------|
| No upload holding it below the node | 200, the usual body | It runs at once, as always; a quiet upload below it stays and goes on after the move |
| Uploads holding it below the node | **202**, a move operation, `Location: /api/v1/moves/{id}`, `Retry-After` | Nothing moves yet; the move waits |
| The same node to the same target while that move waits, from anyone allowed to make it | **202** with that same move | Nothing changes; it stays the first requester's move |
| Uploads holding it, `force: true` in the body | 200, the usual body | It runs at once; the uploads continue at the new place |
| A node on the way is busy (below), `force` or not | 409 `move_pending` with `move_id`, `Retry-After` | Nothing happens; a move forced over a waiting one needs that one cancelled first, a repeat with `force` included |
| It would have to wait and the request changes anything else | 422 `move_not_alone` with `changed_fields` | Nothing happens |

**A node on the way is busy.** While a move waits, these all answer 409 `move_pending`, `force` included: a move of its
node, of anything below it or of a group above it; a move of anything into its subtree; a move of its target or of a
group that holds the target. So nothing joins a node that waits, two moves never wait to go below each other, and the
target stays where the requester saw it. Everything else moves as usual, another node to the same target included.

**Send a move as its own request.** A waiting operation never holds half an update, so a rename in the same `PATCH` is
refused when the move would wait. A field sent with its current value changes nothing and does not count; when the move
does not wait, a request with other fields works as before.

While a move waits:

- New uploads below the node, by all three routes (`POST /media/uploads`, `POST /media/upload`,
  `POST /media/nginx-upload`), answer 409 `move_pending` with `move_id` and `Retry-After`. Say clearly that a move is
  waiting; try again after `Retry-After` seconds.
- Uploads already running continue: chunks and `complete` work as usual.
- Everything else (observations, bands, users, reads, a rename of the post) is not blocked.
- An upload holds the move while it receives bytes, a `complete` for the same time after it began. One that received
  none for `moves.upload_stale_seconds` (300 by default) no longer holds it, and that is all that happens to it: the
  upload is **not cancelled**, its bytes stay, it may go on and complete at the post's new place, and
  `storage.upload.session_ttl_hours` (24) removes one that was abandoned. Its next chunk simply goes on (and while the
  move still waits, it holds the move again).
- When nothing holds the move any more it runs: at once at the end of the last upload, otherwise when the first request
  meets it (a refused upload, a refused move, `GET /moves/{id}`), otherwise at the media worker's next look (every
  `moves.check_interval_seconds`, 15 by default). All of them go through one claim, so a move runs once. The upload that
  met a due move goes on, asked again for its rights at the post's new place.
- The permission checks run again at that moment, for the user who asked: `post.*` and `scope_group.*` at both ends,
  the rule on what the destination adds (`grant_exceeds_own_permissions`), the target (archived or gone), the tree rules
  and the name. A refused move ends `failed` with the problem code in `error`, nothing moves, and no upload is touched.

`GET /moves/{id}` follows it: `status` (`waiting`, `done`, `cancelled`, `failed`), `node_kind` (`post`, `group`),
`node_id`, `target_group_id` (null: directly under the root, or hidden), `target_visible`, `requested_by`,
`requested_at`, `finished_at`, `force`, `error`, `waiting_seconds`, and while it waits `uploads`: per upload `upload_id`,
`post_id`, `received_bytes`, `total_bytes`, `last_chunk_at` (null: no chunk yet), `holding` (false: it no longer keeps
the move waiting). Enough for "waiting for 3 uploads, 120 MB left, 2 min 10 s". A move nothing holds any more runs
before this answers, so polling it is enough. It needs the permissions of a move in effect at the node (`post.view` and
`post.update` for a post, plus `scope_group.view` and `scope_group.update` for a group). The user who asked may always
read their own move, without `uploads` once they lost those. The target is shown to the user who asked and to readers
who see that group: for anyone else `target_group_id` is null and `target_visible` false, which is how to tell it from a
move to the root. Anyone else, and an unknown id, gets 404 `move_not_found`: an operator refused with `move_pending`
cannot poll the move and simply tries again after `Retry-After`, which runs the move too when it is due.

`POST /moves/{id}/cancel`: the user who asked, or anyone who could make the same move now (else 403
`permission_required_for_action`, or `grant_exceeds_own_permissions` with `missing` when the destination would put in
effect at the node what the caller could not grant there, as the move itself answers). The block lifts at once; running uploads are untouched. A move that has ended: 409
`move_not_waiting` with `move_status`. An archive of the node (or of a unit with it) cancels its waiting move; an
archive of the target fails the move when it runs (`scope_group_not_found`). A restore of the database cancels every
move that was waiting in the backup.

What a client working at the moved place should expect (a user is filling an observation and uploading when the post
or the user is moved):

- **The session and its tokens stay valid.** A move ends no session, and neither does a new home post. Rights at the
  new place apply from the next request, because grants are read per request. Nothing needs a new login (a change of
  user type is what ends sessions, not a move).
- **An upload keeps its `upload_id`.** The client goes on sending chunks and completes, also after a pause long enough
  for the move to run without it; the session has no token of its own to renew. Every chunk and `complete` asks for
  `media.view` and `media.create` at the post where it sits now.
- **Events tell, polling stays the fallback.** With the stream of events ("Real-time events"), `move.changed` says
  a move changed state: read `GET /moves/{move_id}` (the requester receives it whatever it lost meanwhile); and
  `scope.changed` says the tree changed around a node: reread what is listed below. Without events the client learns
  of a move from an answer: 202 and 409 `move_pending` carry the move id, 409 `move_conflict` the place, 200
  `already_there`, and a move that ran shows only in later answers: a 403 on a post or a 404 on a group the user no
  longer reaches, or a different `group_id` and unit in the post. Poll `GET /moves/{id}` with
  `X-Activity: background`.
- **What to refresh then:** `GET /auth/me` (permissions per post and group), `GET /scope-groups/tree`, the post and its
  unit shown on the form, and the lists the client holds. A form open during a move holds the old place: after
  `move_conflict` or `already_there` read the record and fill `expected_*` again.
- **An upload refused at the new place cannot be saved by the client.** After a move that took the right away, chunks
  and `complete` answer 403 (`post_access_denied`, `post_write_denied`), abort too. The session stays `open` until it
  expires, or until the right comes back or someone with `media.manage_any` at the post finishes or aborts it; the
  bytes go with it. Tell the user; the observation itself may already exist.

## Client certificates

People log in with a client certificate the server issues (server side: `PKI.md`). A user may hold several, each
listed and revoked on its own, so a renewal can overlap the old one.

| Operation | Permissions | Purpose |
|-----------|-------------|---------|
| `GET /api/v1/users/{user_id}/certificates` | `certificate.view` | The user's certificates, oldest first; filter `state` |
| `POST /api/v1/users/{user_id}/certificates` | `certificate.view` + `certificate.create` | Issue: `{label, validity_days?}`, 201 with the package |
| `POST /api/v1/users/{user_id}/certificates/upload` | `certificate.view` + `certificate.create` | Register a certificate file (multipart `file` + `label`), 201 with the record |
| `GET /api/v1/users/{user_id}/certificates/{certificate_id}` | `certificate.view` | One certificate |
| `POST /api/v1/users/{user_id}/certificates/{certificate_id}/revoke` | `certificate.view` + `certificate.revoke` | Revoke for good, body `{reason}` optional |
| `POST /api/v1/users/{user_id}/certificates/{certificate_id}/export` | `certificate.view` + `certificate.export` | The stored package again (a system permission: only holders at the root); counted and audited |
| `GET /api/v1/certificates/` | `certificate.view` | Across users (renewals): filters `state`, `source`, `user_ids`, `post_ids`, `corps_ids`, `brigade_ids`, `label_contains`, `serial`, `expires_within_days`, `revoked_from`, `revoked_to` (see "Lists and filters"); sort `id`, `label`, `not_after`, `created_at`; `page`, `page_size` |
| `GET /api/v1/certificates/authority` | any logged-in user | The client CA (`subject`, `not_after`, `fingerprint_sha256`, `certificate_pem`) and the published CRL (`crl.this_update`, `next_update`, `revoked_count`). The PEM is for showing or checking the CA: never offer it for installing, only nginx trusts this CA and the login does not need it on the client |

The routes of one user check, in this order: the user exists and is visible as `GET /users/{user_id}` shows it (404
`user_not_found`, 403 `user_self_only`), `certificate.view` covers the user (403 `permission_denied`: a user does not
see their own certificates here without it), a change also needs its permission covering the user and every
assignment of the user grantable by the caller (403 `target_user_more_privileged`), then the certificate (404
`certificate_not_found`, also for another user's id) and its state. `GET /certificates/` lists users both
`certificate.view` and `user.view` cover by their home node (a home post where both are in effect, a home group
with both held at it or above it); its `post_ids`, `corps_ids`, `brigade_ids` follow
"Filters outside your rights".

**A record** (`CertificateResponse`): `label` (the readable name: the CN and the name browsers show in the
certificate picker), `source` (`issued` here, `uploaded` file, `legacy` from before the upgrade, `configured` by the
development seed; `legacy` and `configured` have only hashes, so `subject_cn`, `serial`, `not_before`, `not_after`
are null), `state` (`active`, `expired`, `revoked`; computed when read), `ca_issued` (signed by this server's CA:
listed on its CRL once revoked), `has_package` (issued here with a stored package: export can download it again while
active), `revoked_at`, `revoked_by`, `revocation_reason`, `export_count`, `last_exported_at`, `created_at`,
`created_by`.

**Issuing and the `.p12`.** The label is 1 to 64 characters, no control characters; suggest one from the person's
name, post and device (`Petrenko I. - post 2 - laptop`). `validity_days` defaults to the server's 365 and is at most
its `max_validity_days` (730). The answer (201, `Cache-Control: no-store`) is `{certificate, p12_base64, password,
filename}`: the key and the certificate under the label, protected by a password of four groups of five characters.
Save the file and show the password once; never keep either in storage, state that outlives the dialog, or logs:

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

Export answers the same JSON from the stored package (same file, same password). Upload registers a certificate
made elsewhere (PEM or DER); an already expired file is accepted and listed as `expired`.

**Revoking** is final: a certificate is never archived, restored or deleted. `reason` is `unspecified` (default),
`key_compromise`, `affiliation_changed`, `superseded` (replaced by a new one) or `cessation_of_operation`. The
sessions opened with it end at once: that device's next request answers 401 `session_expired` (`revoke_cause`
`certificate_revoked` in the session lists), the user's other devices stay logged in. A certificate this server
issued then goes on the CRL, and nginx refuses it within seconds (an infrastructure 400, not a problem). The answer
is 200 once the revocation is stored, even when that CRL cannot be published at once (the server publishes it
later). Revoking a user's last certificate leaves the account in place: they log in again once a new one is issued.

**`GET /auth/me`** carries `certificate`: `id`, `label`, `not_after`, `state` of the certificate the session was
opened with (null for a session without one, the development login). Warn the person when `not_after` is near.

**Users.** `POST /api/v1/users/` takes the certificate file as optional, with an optional `certificate_label`
(default: its CN cut to 64 characters); without one the user exists but cannot log in until a certificate is issued
or uploaded. `PATCH /api/v1/users/{user_id}` takes no certificate: replace one by issuing or uploading a new one and
revoking the old one.

| Code | Status | When |
|------|--------|------|
| `certificate_not_found` | 404 | No such certificate for that user |
| `certificate_authority_not_configured` | 503 | Issue, export or the authority on a server without PKI |
| `certificate_authority_unavailable` | 503 | The signing service did not answer: nothing was issued, try again later |
| `certificate_already_revoked` | 409 | Revoking twice |
| `certificate_not_active` | 409 | Export of a revoked or expired certificate |
| `certificate_not_exportable` | 409 | Export of a certificate this server did not issue (`has_package` false) |
| `certificate_files_missing` | 410 | Export after the package was removed on the server |
| `certificate_taken` | 400 | Upload or `POST /users/` of a certificate already registered for any user |
| `certificate_invalid`, `certificate_file_empty` | 400 | Upload or `POST /users/` of an unusable file |
| `certificate_file_too_large` | 413 | Upload or `POST /users/` of a file above `max_bytes` |
| `certificate_revoked` | 401 | Login with a revoked certificate |

Field codes inside `validation_error`: `certificate_label_invalid` (the label), `validity_days_too_long` (param
`max_days`).

## Server health (`GET /health`)

For monitoring and the operators, not for pages of the web: the server answers it only to the hosts of
`health.allowed_hosts` (in production by default the server itself; any other caller gets 403
`health_host_not_allowed`) and limits its rate (429 `health_rate_limited`). `GET /health/ready` says only whether
the process may take requests (database and schema); the parts below never change it.

- `status`: `healthy`, `degraded` (a part is not healthy) or `unhealthy` (the report itself failed).
- `token_keys`: the keys that sign the tokens. `status` (`healthy`, or `degraded` when the rotation is overdue or
  the keyring on disk can no longer be read) and `rotation_overdue` (the active key is older than
  `security.token_key_rotation_days` plus 7 days: the scheduled rotation has not run). A keyring that can no longer
  be read leaves `rotation_overdue` as it was: the process goes on signing with the keyring it loaded, but a restart
  would fail; the server log has one warning line per distinct error (`Token keyring re-read failed, keeping the
  last good keyring: <reason>`). Nothing else (no kid, date, age or count of keys). Null only when this process
  never loaded a keyring, which production never answers (the api does not start without one).

## Database and backups (status only)

A page for administrators. Backups are made, checked and restored on the server (`BACKUPS.md`); the API only
reports. Both permissions are system permissions (held through a system role, `system_administrator` among the
built-in ones); only the `system_administrator` user type may hold them.

| Operation | Permissions | Purpose |
|-----------|-------------|---------|
| `GET /api/v1/database/status` | `database.view` | Server (`product`, `version`, uptime, connections) and schema (`migration_revision` against `code_revision`, `up_to_date`, size, tables largest first with estimated rows) |
| `GET /api/v1/database/backups` | `backup.view` | `summary` (newest good backup, `age_seconds`, `stale`, `last_run`, sizes, free space, off-host `copy`), `backups` newest first (`copied`: has a valid off-host copy, null without one), `previous_states` (what a restore kept for undo) |

- Show a warning when `summary.stale` is true (no good backup for `stale_after_hours`), when `last_run.outcome` is
  `failed` (`last_run.error_code`: `no_space`, `dump_failed`, `timeout`, `copy_failed`, `unsupported_objects`,
  `tools_missing`, `busy`, `error`), and when `summary.copy.configured` and the newest backup has `copied: false`.
- 503 `backups_not_configured`: the server makes no backups this API knows of (hide the page or say so). 503
  `backup_directory_unavailable`: the directory cannot be read (a share is not mounted); retry later.
- Values the database does not give (sqlite in development) are null; `rows_estimate` is InnoDB's estimate, not a
  count.

## Audit log

A page for administrators: `audit.view` (system) reads every entry and every field; `audit.view_scope` (tree, in
the built-in `administrator` role) reads the entries of the nodes where it is in effect, never a system-wide one.

| Operation | Permissions | Purpose |
|-----------|-------------|---------|
| `GET /api/v1/audit-logs/` | `audit.view` or `audit.view_scope` | Entries newest first; the next page with `before_id` = the id of the last entry |
| `GET /api/v1/audit-logs/{audit_id}` | `audit.view` or `audit.view_scope` | One entry; 404 `audit_entry_not_found`, 403 `audit_entry_access_denied` (outside the caller's scope) |
| `GET /api/v1/audit-logs/events` | `audit.view` or `audit.view_scope` | The event catalog: `code`, `category`, `switchable`, `always_written`, English `title` |
| `GET /api/v1/audit-logs/export` | `audit.view` or `audit.view_scope`, plus an export right (below) | The entries matching the list's filters as one file (JSON lines or CSV) |
| `GET /api/v1/audit-logs/settings` | `audit.view` | The switch and the retention of every category |
| `PATCH /api/v1/audit-logs/settings` | `audit.view` and `audit.manage` | Change them; answers every category |

- `event` is the key of exactly one message in the localisation package, like a problem `code`: the message takes
  the entry's `params` (typed per event in the OpenAPI document, `<CamelCode>AuditParams`; openapi-typescript
  narrows `params` by `event`). An optional param is absent, never null. The web must ship a message for every
  code of `GET /audit-logs/events` before it shows the page. The web kit types these messages (`Messages["audit"]`, nested like the code: `audit.events.user.login`),
  builds the text with `auditText()` and ships the Ukrainian texts (`api-contract/web-kit/src/i18n/uk-audit.ts`;
  WEB_TOOLING.md, section 5).
- `legacy.unknown` is an entry the catalog cannot describe, every row written before the event catalog among them
  (all rows from before the deploy of migration 031): `params` `{action, resource_type, message?, stored_event?,
  details?}`. `message` is the old English sentence, `stored_event` the code the row holds (only when it is
  another one), `details` the old details object as stored (the facts the row kept, keys in English): show them
  as they are.
- Params whose values come from a fixed list are plain strings (a value may be dropped from the list later, the
  old entries keep it): localise the known values and show an unknown one as it is.

  | Param | Events | Values |
  |-------|--------|--------|
  | `cause` | `session.end` | `account_deactivated`, `account_archived`, `certificate_changed` (old rows only), `ended_by_admin`, `user_type_changed`, `certificate_revoked`, `database_restored`, `refresh_token_reused` |
  | `reason` | `user_certificate.revoke` | `unspecified`, `key_compromise`, `affiliation_changed`, `superseded`, `cessation_of_operation` |
  | `role_kind` | `role.*` | `tree`, `system` |
  | `group_kind` | `scope_group.*` | `group`, `corps`, `brigade` |
  | `frequency_kind` | `observation_frequency.*` | `rc`, `video` |
  | `user_type` | `user.create` | `viewer`, `operator`, `senior_operator`, `analyst`, `administrator`, `system_administrator` |
  | `media_type` | `media.create`, `upload_session.*` | `image`, `video`, `audio`, `document` |
  | `via` | `user.create`, `user_certificate.issue` | `cli` (made on the server's command line) |
  | `via` | `role_assignment.create`, `role_assignment.delete` | `base_roles` (the base role moved to the user's home by the server's command line, no `user_id`) |
  | `via` | `post.update` | `match_posts` (a post bound to a place by the server's command line, no `user_id`) |
  | `via` | `media.create` | `multipart`, `nginx_offload`, `resumable` (how the file came) |
  | `node_kind` | `move.*` | `post`, `group` |
  | `cause` | `move.cancelled` | `requested`, `node_archived` |
  | `failure_code` | `move.failed` | a problem code (the codes of the move routes): show it as such an error |
  | `report_type` | `observation_report.export` | `rc_freq_part`, `video_freq_part`, `rc_freq_grouped`, `video_freq_grouped`, `all_fields` |
  | `coverage` | `observation_report.export` | `all` (the caller's scope covers every post), `limited` |

- `migration.table_drop` (category `system`, no user): a migration dropped a table; `old_values` holds a full copy
  of its rows (`columns`, `rows`: every column, dates as ISO 8601 text), `params` name the table, the `revision`,
  its `row_count` and, for a table too large for one entry, `part` of `part_count` (each part holds its share of
  the rows). Written by `043_drop_legacy_tables` for the tables of the old authorization models and `export_jobs`.

- `dropped_count` of `observation_report.export` is the number of ids of `post_ids`, `corps_ids` and `brigade_ids`
  the scope rule dropped ("Filters outside your rights"), absent when none was; `new_values.filters` holds only the
  kept ids. Search entries (`search.*`) keep the parameters as the caller sent them, dropped ids included (they are
  system-wide entries, read only with `audit.view`).

- Settings (the administration page of the log). Every category but `audit` can be switched off
  (`enabled: false`): its events are then not written, except the events the catalog marks `always_written`
  (the settings answer lists them per category in `always_written`; show them as "always recorded"): the alert for
  a token presented with another certificate, every role assignment and its removal, and the events whose entry is
  the only record of rows removed for good (`role.delete`, `role.permission_remove`, `role.update`, `user.update`,
  `migration.table_drop`),
  and the two writes that widen rights like a grant (`role.permission_add`, `user.create`).
  For an event `switchable` is true only when a switch can silence it. The category `audit` (settings changes,
  purges, exports of the log, database restores) answers 422 `audit_category_not_switchable`. `retention_days`
  (null: keep) is how long the rows of a category stay: the server's daily retention run removes older ones after
  writing them to an archive file; never below `min_purge_age_days` (422 `audit_purge_too_recent` with
  `category_name` and `min_days`: show the minimum next to the field). No route removes a row. `PATCH` changes only
  the categories and members sent and answers all categories; a change is one `audit.settings_update` entry
  (`params.category_names`, the values in `old_values` / `new_values` keyed by category). The settings are cached
  per server process for `cache_seconds` (15): after a change another process may write by the old settings for up
  to that long, so the page should say "takes effect within 15 seconds", and it refetches on open (no event of the
  stream announces a change). The real-time events are published whatever the switches say.
- Export. `GET /audit-logs/export` takes the filters of the list (the same names and meaning, the scope filters
  under "Filters outside your rights") plus `sort_order` and `format`, and no paging: every matching entry in one
  streamed file, `Content-Disposition: attachment`, `Cache-Control: no-store`. `format=jsonl` (the default,
  `application/x-ndjson`): one JSON object per line, each exactly an entry of the list, so the types of the list
  read it. `format=csv` (`text/csv`, RFC 4180, UTF-8, a header line): `id`, `created_at`, `event`, `category`,
  `resource_type`, `resource_id`, `success`, `actor_id`, `actor_username`, `scope_kind`, `scope_id`, `scope_name`,
  `request_id`, `ip_address`, `user_agent`, `session_id`, `request_url`, then `params`, `old_values` and
  `new_values` as JSON texts; a text that a spreadsheet would run as a formula (it begins with `=`, `+`, `-`, `@`,
  a tab or a carriage return) gets a leading apostrophe. The route is for the readers of the log (`audit.view` or
  `audit.view_scope`, as the list: anyone else answers 403 `permission_denied`, and `GET /auth/route-access` offers
  the route to the readers only) who also hold an export right: `audit.view` with `audit.export` (system; the
  built-in `auditor` and `system_administrator` roles hold both) gives every entry with the device fields;
  otherwise the file holds the entries of the posts and groups where `audit.view_scope` and `export.create` are
  both in effect, the device fields empty, system entries never. A reader whose rights meet nowhere answers 403
  `permission_required_for_action` (`permission`: `audit.export` for a holder of `audit.view`, else
  `export.create`; `action`: `audit log export`) and nothing is written: route-access cannot tell this, so handle
  the 403 of the button (or show it only to users who hold one of the two rights).
  Every export writes one `audit.export` entry (category `audit`: `params.export_format`, `row_count`,
  `coverage` `all` or `limited`; `new_values.filters` are the filters as narrowed) before the first byte; the file
  holds exactly the entries counted then, so an entry written meanwhile, the export's own included, is in the next
  export. The entry of a `limited` export lies at the lowest node holding what the caller may export, so it is
  read by the readers of that whole node; an exporter whose nodes lie in several branches (two brigades of a
  corps) does not see the entry of the own export, which lies at their common ancestor. Fetch the
  file with the access token like any other request (a plain link cannot send it) and save the stream.
- Purges. No route removes an entry. The server's retention tool removes the entries of a category older than its
  `retention_days` (or, run by hand, older than a number of days), after writing them to an archive file on the
  server, and records each removal as one `audit.purge` entry (category `audit`, never removed itself):
  `params.category_name`, `older_than_days`, `cutoff` (ISO 8601, UTC: the removed entries are older),
  `row_count`, `min_id`, `max_id` (the entries removed: the entry is written with the first batch and moved on by
  every later one, so it never names an entry that is still stored), `archive_name`, `archive_sha256` and `via`
  (`retention` or `cli`). The entry has no user. A list that ends earlier than expected is explained by the `audit.purge` entries of its category
  (`events=audit.purge`).
- Report exports (`observation_report.export`) are the category `exports`, switchable like every category but
  `audit`. The entry's scope is the lowest node holding the posts of the result, the requested `post_ids` and the
  requested `corps_ids` / `brigade_ids` that exist, all of them as kept by "Filters outside your rights" (with none
  of them: the caller's coverage), so a reader of that node sees no post or unit id outside it in
  `new_values.filters`. User ids (`user_ids`, `disappeared_by_ids`) have no node and do not move the scope.
- Device fields: `ip_address`, `user_agent`, `session_id` and `request_url` identify a device and are null without
  `audit.view` (the `session_id` filter then matches nothing). The param `ended_session_id` of `session.end` is not
  one of them: it is the id of the session that was ended, which holders of `user.view` already see in the
  sessions of the user (`GET /users/{user_id}/sessions`), so every reader of the entry gets it.
- Filters: `events`, `categories`, `user_ids` (who acted), `resource_types` (each exact), `resource_ids`, `post_ids`,
  `group_ids` (any kind; the node or below it, the tree as it is now), `corps_ids`, `brigade_ids` (their brigades and
  posts included; an id of another kind matches nothing): lists, any of the values, every field given holding;
  `success`, `created_from` / `created_to`, `request_id`, `session_id` (exact identifiers, single), `before_id`
  (`page_size` at most 200). The singles `event`, `category`, `user_id`, `resource_type`, `resource_id`, `post_id`,
  `group_id`, `corps_id`, `brigade_id` answer 422 `extra_forbidden`. `events`, `categories`, `user_ids`,
  `resource_types` and `resource_ids` only narrow, never 403. `post_ids`, `group_ids`, `corps_ids` and `brigade_ids`
  follow "Filters outside your rights" for every reader. With `audit.view` every known post and group is within. For a
  scoped reader (`audit.view_scope` without `audit.view`) a post is within where `audit.view_scope` is in effect, a
  group inside a subtree where it holds `scope_group.view` or on one path with a node where it holds
  `audit.view_scope` (a corps above its brigade narrows to the rows of that brigade); the rows stay the ones it may
  read. An unknown, 0 or negative id is outside for every reader: dropped next to a known one, 403
  `filter_outside_scope` alone.

## The place of a post

**BREAKING (v1, owner decision 2026-12-13): `POST /posts` needs a place.** Send exactly one of:

| Field | Meaning |
|---|---|
| `place_id` | a place of the dictionary (`GET /places`, a later part of this contract) |
| `place_text` | a name to look up: apostrophes (`'`, U+2019, U+02BC, a backtick) and case are ignored, nothing is transliterated |
| `place_parent_id` | with `place_text` only: a hromada or a raion that limits the lookup |

- One live place matches `place_text`: it is bound. Several match (same name under different hromadas): 409
  `place_ambiguous` with `candidates` (`id`, `name`, `level`, `path`: the names above it); send again with
  `place_parent_id` of the one you mean (or `place_id`). None matches: a settlement is created and bound (`source`
  `manual`), which needs `place.create` where the post is (403 `permission_required_for_action`, nothing written).
  The create is audited (`place.create`) and `dictionary.changed` (`places`) follows.
- Neither field: 422 `place_required`; both: 422 `place_conflict`; `place_parent_id` alone: 422
  `place_parent_needs_text`. An archived place: 409 `place_archived` (a post bound to it before keeps it).
- `PUT /posts/{id}` accepts the same fields, all optional (absent keeps the place; `place_id: null` is 422
  `value_null`). Send the place alone or with ordinary fields, never together with a move that waits for uploads:
  422 `move_not_alone` (`changed_fields` names `place_id`).
- `PostResponse.place` is the place with the names above it; `region` and `city` are derived from it while one is
  bound (the request fields `region` and `city` are deprecated; a post without a place keeps its stored text).

## Places

`GET /places` (search), `GET /places/{id}`, `GET /places/{id}/children` and `GET /places/editions` need only a login.
Search `q` has at least 2 characters and ranks by prefix, then by level (settlement first); `path` is the list of
`{id, name}` above a place, from the oblast down. `place_ids` limits the answer to those places and what is under
them; an unknown id only narrows. Archived places (`is_deleted`) appear only with `include_deleted` (`place.archive`),
`GET /places/{id}` answers them always (a post keeps its archived place).

Writes touch only places added by hand (`source: "manual"`); a codifier place is 409 `place_from_codifier`.
`POST /places` creates a settlement under a hromada or a raion (422 `place_parent_level` otherwise), `PATCH` renames or
moves it or sets `latitude` and `longitude` together, `POST /{id}/archive` and `/restore` switch `is_deleted`, `POST
/{id}/merge` with `{target_id}` moves the posts to the target and archives the source. Refusals: 404
`place_not_found`, 409 `place_name_taken` (same name under the parent), `place_archived`, `place_not_archived`,
`place_merge_target`. `dictionary.changed` with `dictionary: "places"` tells the screens to refetch.

### Post lists by place

`place_ids` and `has_place` narrow `GET /posts` and `GET /search/posts`: an oblast id gives every post in it, a
hromada its villages, Kyiv its districts (archived places count: a post keeps its place). Ids that are not places
only narrow the answer. `region*` and `city*` compare what the response shows (the place's names while a place is
bound), ignoring case and apostrophe forms; the `city` sort does the same.

### Places on units, observations, media, statistics and the export

`place_ids` (same meaning as on the post lists) is accepted by the unit lists (units with a visible active post
in the area), the observation and media lists and searches (the current place of the post), `GET /statistics` and the
report body. It only narrows: an id that is no place, or a place nothing is bound to, gives an empty answer, never
403; rights are applied first, so a statistics reader still sees only its own posts. Units show `places`:
`[{id, name, post_count}]`, the oblasts of the posts the caller may read. The `all_fields` export has the four place
columns.

### The match-posts backfill

Posts created before places existed carry only the typed `region` and `city`. The operator runs
`cli places match-posts` (DEPLOYMENT.md "Places") to bind each post whose text names exactly one settlement; the
audit row of each bind is `post.update` with the param `via: "match_posts"` and no user. Posts it leaves (several
candidates, none, no text) keep `place_id` null and are bound through `PUT /posts/{id}`.

The help section: every authenticated user reads `GET /api/v1/guides/` and `GET /api/v1/guides/{guide_id}`
(there is no `guide.view`); create, edit, archive and restore need the system permissions `guide.create`,
`guide.update`, `guide.archive` (`include_deleted` too).

- Who sees a guide: a guide without an `audience` is for everyone. A guide for a node (a corps, a brigade, a post)
  is for the users related to it: their home node (the home post or the home group), or a node where they hold a
  tree role, lies on one path with the
  node (inside it or above it). A guide for a brigade is seen at its posts and by the administrators of the
  brigade, of its corps and of the root, not at a sibling brigade; a guide for a post is not seen at the other posts
  of its brigade. System roles do not count, and a user without a home and tree roles sees only guides
  without an audience. Managers (`guide.update`) see every guide. An archived audience node hides the guide from
  everyone but managers.
- A guide the caller does not see is simply absent: left out of the list, and 404 `guide_not_found` on
  `GET /guides/{guide_id}` and on every file route, the same answer as for a guide that does not exist. Show it as
  "not found", never as "access denied".
- List: `GET /api/v1/guides/` answers a JSON array of `GuideResponse` (no envelope), in the guides' order
  (`sort_order`, then `title`; `sort_by=title` the other way round), `page` / `page_size` (50, at most 200), `q`
  (title contains). Each guide carries its `files`, so the help page needs one call.
- Get: `GET /api/v1/guides/{guide_id}` answers one `GuideResponse` (404 `guide_not_found` as above).
- Download: `GET` the file's `download_url` (`/api/v1/guides/{guide_id}/files/{file_id}/download`) with the token,
  as any download: always `attachment` under `file_name`, `Content-Type` the file's format (text types with their
  charset), `Range` supported. The file's sha256 is `GuideFileResponse.sha256` in the guide listing, and the download
  carries it like every stored file (`ETag`, `Repr-Digest`, `If-None-Match`: "Stored files" under "Responses that are
  not JSON"). A file gone or archived is 404
  `guide_file_not_found`.
- Render as text: a guide's text and the content of its text files are shown as text. A `.txt` or `.csv` file is
  shown as text (`textContent`, a `<pre>`) or offered as the download. A Markdown file (`text/markdown`) is rendered
  only through a Markdown renderer with raw HTML off (markdown-it `html: false`) whose output goes through an HTML
  sanitiser (DOMPurify) before it reaches the page, links limited to `http`, `https` and `mailto`; never pass it to
  `v-html` / `innerHTML` as it is. Every other format (PDF, office documents) is only offered as the download.

- A guide's `title` and `description` are untrusted text: render them as text, never as HTML (no `v-html`, no
  `innerHTML`, no markdown-to-HTML without a sanitiser). They follow the free-text rule ("Free text" under
  "Errors"): script patterns (`text_script_pattern`) and control characters (`text_control_character`) are refused,
  any other natural text, SQL words included, is accepted.
- `description` keeps its line breaks (show them with `white-space: pre-line`); an empty one is null.
- Files: `POST /api/v1/guides/{guide_id}/files` (multipart `file`, optional `language`, needs `guide.update`) adds
  one, of a format of media type `document`; refusals are the media upload ones (415 with `Accept-Post`, 413
  `media_file_too_large` with `max_file_size_bytes`), plus 415 `document_text_invalid` for a Markdown, text or CSV
  file that is not UTF-8. `language` is a short tag (`uk`, `en-US`, at most 8 characters) or empty. Each file of
  `GuideResponse.files` has a `download_url`: open it with the token as any download (`attachment`, the file's own
  `Content-Type`, sandboxed). Archived files are left out and answer 404 unless `include_deleted=true`
  (`guide.archive`). The stored `file_name` is the sanitised upload name (ASCII stem, see `sanitize_filename`).

## Media types

Every media type the API names is the IANA-registered one where IANA has one (RFC 6838: lower case, case-insensitive
when compared); where IANA has none, the de facto name (`audio/wav`, `video/webm`). `GET /media/formats` lists each
format's canonical `content_type` and its `aliases`.

- **Stored and served:** a file is stored under its format's canonical name, whatever name the client declared or the
  server's detector reported; `mime_type` in media responses, the base of `playback_type`, and the `Content-Type` of
  `/download` and `/stream` are that name. Files stored before migration 032 under an alias of a default format were
  rewritten to it (when the file's extension belongs to that format; any other row keeps its type).
- **Accepted on upload** (declared `Content-Type`, `content_type` of a resumable upload): the canonical name or an
  alias of the format (table below). `application/octet-stream` (or no `Content-Type`) means "detect from the
  bytes". Administrators may add formats and aliases (`/media-formats`); `application/octet-stream` and
  `binary/octet-stream` are never a format's type or alias (`422` item `content_type_opaque`). A malformed
  `Content-Type` is refused like an unknown one (`media_content_type_not_accepted`, `form_content_type_required`)
  without the `content_type` param: it is present only when the header parsed.
- **Filters:** `mime_type` of `GET /media` and the media search takes any of these names, in any case, with or
  without parameters, and finds the rows stored under that name and under its canonical one (`Video/X-Matroska`
  finds `video/matroska` and `video/x-matroska` rows).
- **Charset:** text types are served with `charset=utf-8` (`text/markdown` with `charset=UTF-8`, which RFC 7763
  requires); `text/vtt` (storyboards) carries no parameter: WebVTT is always UTF-8.
- **Names to use in the web client:** `application/pkcs12` for a `.p12` blob (not `application/x-pkcs12`),
  `video/matroska; codecs="..."` from `playback_type` for `canPlayType()`; resumable chunks are
  `application/offset+octet-stream` (the tus protocol's name, not an IANA registration; `UPLOADS.md`).
- **Playback:** the API states the format (`mime_type`, `playback_type`) and takes no view on what a browser plays.
  Whether to show a player is the web's decision: ask `canPlayType()`, then try, and offer the download on an error.
  Seen on 2026-10-29: Firefox plays no Matroska at all; Chromium answers `""` for Matroska and plays it anyway.

| Canonical | Also accepted |
|-----------|---------------|
| `image/jpeg` | `image/pjpeg` |
| `video/mp4` | `video/x-m4v` |
| `video/matroska` (RFC 9559) | `video/x-matroska` (the name before the RFC) |
| `audio/mpeg` | `audio/mp3` |
| `audio/wav` | `audio/x-wav`, `audio/wave`, `audio/vnd.wave` |
| `audio/flac` (RFC 9639) | `audio/x-flac` |
| `audio/ogg` | `audio/opus`, `application/ogg` |
| `audio/mp4` | `audio/x-m4a`, `audio/aac` |
| `application/rtf` | `text/rtf` |
| `text/markdown`, `text/csv` | `text/plain` (what a detector reports for them) |

## Responses that are not JSON

| Operation | Response |
|-----------|----------|
| `GET /api/v1/media/{media_id}/download`, `/stream` | The file in its stored type (the canonical name, see Media types); `206` for a single `Range`; an unsatisfiable one is `416` `range_not_satisfiable` with `Content-Range: bytes */size`; `304` for `If-None-Match` with its `ETag` |
| `GET /api/v1/media/{media_id}/thumbnail` | The image; `202` with `Retry-After` while a video poster is being extracted |
| `GET /api/v1/media/{media_id}/storyboard` | WebVTT (`text/vtt`) for seek previews; `202` with `Retry-After` and `X-Storyboard-Status` while the worker has not produced it |
| `POST /api/v1/observations/report` | An `.xlsx` file with one row per frequency band (columns: "Observation report file"); at most `reports.max_rows` rows (20000 by default), a larger result is `422` `report_too_large` with `max_rows`: narrow the filters |
| `PATCH /api/v1/media/uploads/{upload_id}` | `204`, the result is in the `Upload-*` headers |

Resumable uploads step by step: `UPLOADS.md`.

### Stored files: `ETag`, `Repr-Digest`, `If-None-Match`

`/media/{id}/download`, `/media/{id}/stream` and `/guides/{id}/files/{id}/download`, behind nginx and without it:

- `ETag` is the file's sha256 in quotes (`"<64 hex digits>"`), `X-File-Hash` the same value without them, and
  `Repr-Digest: sha-256=:<base64 of the 32 digest bytes>:` (RFC 9530) the digest of the whole file, on a `206` as
  well: check a download with it, after joining the parts.
- `If-None-Match` with the `ETag` (`W/` is ignored, a list is read as a list) or `*` answers `304` with `ETag` and
  `Cache-Control` and no body, and the file is not read. Every access check comes first: a caller without access
  gets the same `401`, `403` or `404` as without the header (a media of a post where `media.view` is not in effect
  for the caller: 403 `post_access_denied`, see "One media file by id"), and a file gone from disk its `404`.
- `If-Range` with the `ETag` works behind nginx: the same file `206`, another one `200` with the whole file. Without
  nginx (development) it is ignored.
- `If-Match` is not supported on these routes: behind nginx it answers `412` even with the right `ETag`. Compare the
  `ETag` yourself.

### Video and audio in a player (`/stream`)

A player seeks with many `Range` requests. nginx asks the API about the first request of a token, client certificate
and media, keeps the API's yes for 30 seconds and serves the bytes itself until then; a refusal is always the API's
own problem (`401`, `403 permission_denied`, `403 post_access_denied` for a media of a post outside the caller's
access, `404 media_not_found` for an unknown media, ...). What follows for the client:

- Access taken away (logout, a revoked session or certificate, a removed permission, archived media) stops a stream
  within about 30 seconds, not at once (nginx counts whole seconds; measured 30.4 to 31.4 s).
- A request with `If-None-Match` goes to the API every time (that is the only place it can be answered), with the
  current access check instead of the 30 seconds; plain `Range` requests stay as above.
- An unsatisfiable `Range` on `/stream` or `/download` is answered by nginx (`416`, by status, like any
  infrastructure error); the `range_not_satisfiable` problem comes only from an API without nginx in front.
- A `<video>` or `<audio>` element cannot send the Bearer token: register the starter service worker of
  `api-contract/web-kit` (WEB_TOOLING.md, section 10) and use the plain stream URL as `src`.

### Thumbnails

Every media response carries `thumbnail_status` (`ready`, `pending`, `processing`, `failed`, `unsupported`) and,
while it is `ready`, signed `thumbnail_urls`. `GET /media/{id}/thumbnail` and `POST /media/{id}/share` answer
`unsupported` with a `422` problem that says why:

| Code | When |
|------|------|
| `thumbnails_unsupported` | Audio: there is nothing to show |
| `image_too_large_for_thumbnails` | An image above the renderer's resolution limit (params `megapixels`, `max_megapixels`); the original is stored and downloads as usual |
| `no_video_stream` | A video upload with no video stream (only audio); also the answer of the storyboard route |

`width` and `height` are the size as displayed: a vertical phone video or an EXIF-rotated photo reports the
portrait size, so a player or an `<img>` box can be sized from them.

### Public image URLs

`thumbnail_urls`, the `url` of `POST /media/{id}/share` and the sheet URLs of a storyboard load without a token
(`<img src>`; the client certificate is still required). They are opaque: use them as given, never build, parse or
change one (the shape changed on 2026-12-16 and may change again; a URL of another shape answers 404). Each one
expires (`expires_at` of a share link; list URLs live between `url_ttl_seconds` and twice that), and it stops working
with its media: an archived media's URLs answer `404` within about 30 seconds, also those handed out before the
archive, and work again within about 30 seconds of a restore while they have not expired (owner, 2026-12-15). A link
whose sharer has since lost `media.create` keeps working until it expires. These answers are nginx's (infrastructure,
by status, API.md "Errors"): `404` a link that is gone (expired, archived, unknown shape) or was never signed by the
API, `500` the check could not reach the API. On a `404` refetch the media to get a new URL.

### Seek previews (storyboards)

Every media response (`MediaFileInfo`) carries `storyboard_status`: `ready`, `pending`, `processing`, `failed` or
`unsupported` (not a video, shorter than `min_duration_seconds`, or storyboards are turned off). Ask for the
track when it is `ready`; the route answers the same states:

| Status | Answer |
|--------|--------|
| ready | `200` WebVTT, one cue per frame, each cue an absolute signed `https://<origin>/media-images/...jpg#xywh=x,y,w,h` URL of a sheet (`public_base_url`, else the origin of the request) |
| pending, processing | `202`, `Retry-After`, `X-Storyboard-Status`, empty body |
| failed | `409` problem `storyboard_failed` (param `attempts`) |
| unsupported | `422` problem `storyboard_unsupported` (param `min_duration_seconds`), or `no_video_stream` for a video file with only audio |

The permission is `media.view` in effect at the post of the media (anywhere else the media answers 403
`post_access_denied`; an unknown id 404 `media_not_found`). The sheet URLs need no token (like thumbnails) and expire:
`Cache-Control: private, max-age` of the track is no longer than their lifetime, so fetch the track again after
it. Every problem code here needs a text in the web translations.
