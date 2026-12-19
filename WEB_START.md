# Start here: the backend for the web team

The web client talks to one backend API, versioned as v1, on the same origin as the client. This page says what to
read, in which order, and where the reference lives.

## Read in this order

1. **WEB_START.md** (this page): the map.
2. **WEB_TOOLING.md**: take the contract, generate the types, set up the typed client, the translations and their
   checks, the dev server proxy, the starters of the web kit (service worker for video, events).
3. **API.md**: what the contract cannot express: errors and retries, authentication and refresh, building menus and
   buttons from `GET /auth/me`, workspaces, real-time events, the observation form, moves during work, certificates,
   the audit log, files and media URLs.
4. **UPLOADS.md**: resumable uploads, step by step, with what the client does on every answer.
5. **WEB_DEV_AND_RELEASE.md**: the whole backend of a release on your machine, and publishing to production.

## The reference: the OpenAPI document

Every operation, field, parameter and problem code is in the OpenAPI document; the documents above do not repeat
it. The permissions each route requires are not in the document: `GET /api/v1/auth/route-access` lists them (and
whether the caller holds them), `GET /api/v1/auth/me` what the caller holds where (API.md "Authorization: pages,
buttons, scope").

| URL | What |
|-----|------|
| `/api/v1/docs` | Swagger UI: every operation, its request, success responses and every problem it answers |
| `/api/v1/redoc` | The same, as a reading-friendly page |
| `/api/v1/openapi.json` | The document for generators; committed in this repository as `api-contract/v1/openapi.json` |
| `/problems` | Every problem type (code, status, title, params) and the operations that answer it |

Generate the types from the committed file of the release you build against (WEB_TOOLING.md section 1), never from
another branch.

## The web kit

`api-contract/web-kit/` holds starter files to copy into the web project: the typed client and error helpers
(`src/api/client.ts`), compile-time contract checks, the `Messages` type of the translations and the Ukrainian texts
of the audit log, the stream of events (`src/api/events.ts`) and the service worker that lets `<video>` send the token.
WEB_TOOLING.md says what each does.

## Rules that hold everywhere

- **Same origin.** The API sends no CORS headers: the client is served by the same nginx and calls relative URLs
  (`/api/v1/...`); in development the dev server proxies them (WEB_TOOLING.md section 8).
- **Errors** of the API are RFC 9457 problems whose `code` is the translation key; anything else is the
  infrastructure's and is handled by status (API.md "Errors").
- **Request id.** Every response carries `X-Request-ID`: show it with any error and put it in every bug report; the
  backend team finds the log lines by it.
- **Changes.** `CHANGELOG.md` groups the backend's changes by release tag; every entry starts with
  `Client: breaking | additive | none`. Read the entries of the tag you build against that are not `none`, then
  regenerate the types: the compiler shows every place to adapt.
