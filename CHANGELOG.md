# Changelog

Changes to the API and the database, newest first.

How to read it:

- Entries are grouped by the release they ship in: new entries go under `## Unreleased`; when a release is built
  (`deploy/release.sh build`, RELEASE.md "Build"), the next commit renames `## Unreleased` to the release tag
  (`## <YYYY.MM.DD>-<sha7>`) and opens a new, empty `## Unreleased` above it.
- Every entry is a `###` heading, and its first line says what it means for the web client:
  `Client: breaking`, `Client: additive` or `Client: none`. A line that is not `none` adds a one-line summary of the
  contract diff (`api-contract/v1/openapi.json`: operations, schemas, problem codes, events). The web team reads the
  entries that are not `none`; the operators read the rest (migrations, settings, tools).
- History before the hand-over to the web team: `docs/history/CHANGELOG-to-2026-12.md` (unchanged).

## Unreleased

## 2026.12.19-986b53e

### Descriptions in the contract: dictionary operations, backup error codes, three events

Client: none

Descriptions only, no type changes: the 13 operations of categories, signal types and tags that had none now say
their filters, conflicts and 404 rules; `BackupLastRunResponse.error_code` lists every code; `scope.changed` names a
create, `user.changed` a home group, `dictionary.changed` places (to every stream).

### Hand-over to the web team (2026-12-19)

Client: none

The baseline: the contract is `api-contract/v1/openapi.json` of the release that ships this entry. Every later entry
is a change against it. The history before it is `docs/history/CHANGELOG-to-2026-12.md`. The web documentation was
cut down to what the OpenAPI document cannot say: start with `WEB_START.md`.
