# Releases: build, deploy, verify, roll back

This is the one runbook for putting a new version of watch-web on a server and taking it back. Every step is a
plain command; nothing here needs anything but `docker`, `docker compose`, `sh` and the project's own commands.
Database backups in depth: BACKUPS.md. Server setup (nginx, MariaDB, PKI): DEPLOYMENT.md and PKI.md. The web team's
side of a release (local testing against a release, publishing the web client): WEB_DEV_AND_RELEASE.md.

## What a release is

- **One image per commit**, used by every watch-web service: `api`, `media-worker`, `pki-signer`, the tools
  `db-backup`, `migrate`, `jwt-keys` and `audit-purge`. Its tag is `<YYYY.MM.DD>-<sha7>`: the commit's date (UTC) and the first 7 characters of
  its hash, for example `watch-web:2026.11.24-2a8c1e7`. Building the same commit again gives the same tag.
- **`.env` names the release** with one line, `WATCH_WEB_TAG=2026.11.24-2a8c1e7`. `deploy/release.sh` changes that line
  and nothing else in `.env`. `docker compose` never builds or downloads a watch-web image (`pull_policy: never`):
  an image is built with `release.sh build` and, on a server without internet, brought with `release.sh load`.
- **imgproxy is pinned** in `.env` (`IMGPROXY_IMAGE`, `IMGPROXY_IMAGE_ID`), see "Pin imgproxy".
- **The image knows its version**: `/health` shows `version` (the tag) and `revision` (the commit); so do
  `docker image inspect` (OCI labels) and `release.sh status`.
- **A rollback by one release never needs a database restore**: the previous release always runs on the new schema
  (it neither migrates nor seeds then). A release that breaks this on purpose (a "contract" migration) makes older
  code refuse to start with one line, and `release.sh rollback` says so before it changes anything. See "Release
  rules for developers".

## Quick reference

Run every command from the project directory on the server (the folder with `docker-compose.yml` and `.env`), as a
user allowed to use docker (`sudo` on most servers: `sudo deploy/release.sh status`).

```
deploy/release.sh build                    # build machine: build watch-web:<tag> from the checked-out commit
deploy/release.sh save <tag> <file>        # build machine: image + imgproxy into <file> and <file>.sha256
deploy/release.sh load <file>              # server: check the checksum, docker load
deploy/release.sh status                   # server: release in .env, services, schema, history
deploy/release.sh deploy <tag>             # server: backup, migrate, switch, restart, wait
deploy/release.sh rollback                 # server: back to the release before the current one
deploy/release.sh prune --keep 3           # server: remove old watch-web images
```

Options: `--dry-run` (every check and the plan, nothing changed), `--yes` (no question; for scripts),
`--no-backup` (deploy where the backup service is not set up; take a backup yourself first), `--rebuild` (build an
existing tag again), `--keep N` (prune), `--strict` (see "The installed nginx files").

### The installed nginx files

`release.sh status` and the pre-flight of `deploy` compare the three files the host installs from the repository
(`nginx-http.conf` as `/etc/nginx/conf.d/00-watch-web-http.conf`, `nginx-app.conf` as
`/etc/nginx/snippets/watch-web-app.conf`, `nginx-proxy.conf` as `/etc/nginx/snippets/watch-web-proxy.conf`;
DEPLOYMENT.md, "Host nginx") with the copies in the project directory. `nginx-proxy.conf` is compared byte for byte (a CRLF copy differs).
`nginx-http.conf` and `nginx-app.conf` are compared without the lines DEPLOYMENT.md, "Host nginx" ("Edit before
reloading"), tells every host to edit: `alias`, `root`, `client_body_temp_path`, `client_max_body_size`,
`proxy_cache_path` and the upstream `server 127.0.0.1:<port>;` lines (the same lines are removed from both sides, so
any other change still counts). A new directive of that kind needs the pattern in `deploy/release.sh`
(`HOST_VALUES`) extended.
A difference prints `WARNING nginx: <installed> differs from <repository file>` and the diff (the names only where
`diff` is missing); the deploy goes on. With `--strict` the same difference stops `status` and `deploy` with exit 2
and a `release.sh:` line. `nginx.conf` is never compared (every host keeps its own values there), and a file the
project directory lacks is skipped. The paths can be changed with `RELEASE_NGINX_HTTP`, `RELEASE_NGINX_APP` and
`RELEASE_NGINX_PROXY`.

Every command that changes something (deploy, rollback, prune) first runs all its checks, prints a numbered plan and
asks `Proceed? [y/N]`. Anything but `y` or `yes` stops it with nothing changed.

## Preconditions

On the server, before the first deploy (check each):

- [ ] `docker version` and `docker compose version` answer (compose v2).
- [ ] The project directory holds the deployment files of the release you deploy (see "Move a release to the
      server"); `deploy/release.sh` is executable (`chmod +x deploy/release.sh`).
- [ ] `.env` has `WATCH_WEB_TAG=<the running release>`, `IMGPROXY_IMAGE=` and `IMGPROXY_IMAGE_ID=` (see "Pin
      imgproxy"). First time on a running server: "Adopt release.sh on a running server".
- [ ] Backups are set up: `COMPOSE_FILE` in `.env` includes `docker-compose.backup.yml` (BACKUPS.md, Setup).
      `docker compose run --rm db-backup status` answers. Without them `deploy` refuses unless `--no-backup`.
- [ ] The token keyring is set up: `JWT_KEYS_DIR`, `JWT_KEYS_UID` and `JWT_KEYS_GID` in `.env`, the directory
      exists, and `docker compose run --rm jwt-keys status` names an active key (DEPLOYMENT.md, "Token keys"). The
      first time, while `.env` still names a release without the tool, run it from the new release:
      `WATCH_WEB_TAG=<new tag> docker compose run --rm jwt-keys status` (and `init` the same way). The deploy checks
      the keyring from the new release, as its api will read it.
- [ ] `docker compose config -q` prints nothing (it names any variable missing from `.env`).
- [ ] Free disk: the backup needs about the size of a compressed dump (`docker compose run --rm db-backup list`
      shows the last ones), the image about 1.2 GB (`df -h / /var/lib/docker <BACKUP_DIR>`). `release.sh` refuses
      below 2 GB free in `BACKUP_DIR` (`RELEASE_MIN_FREE_MB` changes it).

On the build machine: a git checkout of the source, docker, internet (the Python base image and the Python
packages are downloaded during the build).

## Pin imgproxy

imgproxy is not built here; it is the official image at an exact version. `.env` holds it in two lines:

```
IMGPROXY_IMAGE=ghcr.io/imgproxy/imgproxy:v3.31.4
IMGPROXY_IMAGE_ID=sha256:<the image id>
```

Read the id on the server after the image is there (pulled or loaded); never type it from memory:

```
docker image inspect --format '{{.Id}}' ghcr.io/imgproxy/imgproxy:v3.31.4
```

Put the printed `sha256:...` into `IMGPROXY_IMAGE_ID`. It is a digest of the image's content and stays
the same after `docker save` / `docker load`. `release.sh deploy` refuses when the image in `IMGPROXY_IMAGE` has
another id, so a different image under the same tag never runs unnoticed. `IMGPROXY_IMAGE` may also carry the digest
(`ghcr.io/imgproxy/imgproxy:v3.31.4@sha256:<digest>`, read with `docker image inspect --format '{{json .RepoDigests}}'
ghcr.io/imgproxy/imgproxy:v3.31.4`; after `docker load` that list may be empty) where that reference still resolves
after `docker load` (check: `docker image inspect '<IMGPROXY_IMAGE>'` answers); the plain version tag plus the id
check is enough.

To move to a newer imgproxy: pull it on a machine with internet, test it, carry it over with `release.sh save` /
`load`, change both lines in `.env`, then `docker compose up -d imgproxy`.

## Adopt release.sh on a running server

Once, on a server that runs a build from before release.sh (its image is `watch-web` or `watch-web:latest`, `.env`
has no `WATCH_WEB_TAG`). Nothing restarts.

1. Note the commit the server runs (from your deploy notes) and give its image a release tag:
   `docker tag watch-web:latest watch-web:<YYYY.MM.DD>-<sha7>` (the commit's date and hash; on the build machine:
   `TZ=UTC git show -s --date=format-local:%Y.%m.%d --format=%cd <commit>` and `git rev-parse --short=7 <commit>`).
2. Keep a copy of what is there (`tar -czf ~/watch_web-before-release.tgz -C <parent> watch_web` and
   `cp -p .env ~/env-before-release`), then unpack the deployment files and load the image of the first release
   with release.sh ("Move a release to the server", steps 3 and 4). The running containers are not touched.
3. In `.env`: add `WATCH_WEB_TAG=<the tag of step 1>`, `IMGPROXY_IMAGE=` and `IMGPROXY_IMAGE_ID=` ("Pin imgproxy"; the
   imgproxy of the release archive once it is loaded, or the one that runs: `docker compose ps imgproxy`), and make
   `COMPOSE_FILE` name every override the server uses, the backup ones included
   (`COMPOSE_FILE=docker-compose.yml:docker-compose.pki.yml:docker-compose.backup.yml[:docker-compose.backup-copy.yml]`;
   `:docker-compose.audit.yml` with the audit retention, DEPLOYMENT.md "Audit retention": `deploy` and `rollback`
   then check `AUDIT_ARCHIVE_DIR`, `AUDIT_UID` and `AUDIT_GID` before any change, exit 2).
4. Anything else that runs `docker compose` for this deployment must use the project directory and its `.env`: the
   backup timer (`deploy/systemd/watch-web-db-backup.service`: `WorkingDirectory=` the project directory and plain
   `docker compose run ...`), and any wrapper script with its own `-f` files (point it at the project directory or
   retire it). Otherwise the timer keeps running the old image with old compose files.
5. `docker compose config -q` prints nothing; `deploy/release.sh status` shows the tag and the services (its schema
   part says `no answer` for the old build: it predates the schema check).

`release.sh rollback` from the first release goes back to the tag of step 1: that image predates the schema check,
so release.sh compares its migration head with the database revision instead (the first release with release.sh
has no migration, so they match).

## Build

On the build machine, in the source checkout, at the commit to release (no uncommitted changes):

```
git checkout <commit or branch>
deploy/release.sh build
```

Output ends with `Built watch-web:<tag>`. Keep the tag: every later step names it. `build` refuses a working tree
with uncommitted changes (a tag must name exactly one commit) and skips a tag that exists already (`--rebuild`
builds it again). Check the image: `docker image inspect watch-web:<tag> --format '{{json .Config.Labels}}'` shows
version, revision and created.

Then name the release in `CHANGELOG.md`, in a commit of its own after the build (it changes no file of the
image, so the tag keeps naming the built commit): rename `## Unreleased` to `## <tag>` and open a new, empty
`## Unreleased` above it. The web team reads the entries under the tag it builds against (WEB_START.md).

## Move a release to the server

A release is the image plus the deployment files of the same commit (compose files, `deploy/`, nginx snippets,
`.env.example`, this file).

1. On the build machine, pull the pinned imgproxy once (`docker pull ghcr.io/imgproxy/imgproxy:v3.31.4`), then:
   ```
   IMGPROXY_IMAGE=ghcr.io/imgproxy/imgproxy:v3.31.4 deploy/release.sh save <tag> watch-web-<tag>.tgz
   git archive --format=tar.gz -o watch-web-<tag>-files.tar.gz HEAD
   ```
   `save` writes `watch-web-<tag>.tgz` and `watch-web-<tag>.tgz.sha256`. A server with internet and the source can
   instead build there (`deploy/release.sh build` in its checkout) and skip `save` / `load`.
2. Copy the three files to the server (scp, a USB disk), next to each other.
3. Before unpacking, give `.env` every variable the new compose files require (`.env.example` and CHANGELOG list
   them; for the release that brings the token keys: the `JWT_KEYS_DIR` directory and the lines `JWT_KEYS_DIR`,
   `JWT_KEYS_UID`, `JWT_KEYS_GID`, DEPLOYMENT.md "Token keys"). The old compose files ignore them; the new ones
   stop every compose command without them, also the ones that run while you are not deploying (the backup timer,
   the CRL refresh).
4. On the server:
   ```
   cd /opt/watch_web
   rm -rf app tests tools api-contract                   # code only: a file a release no longer has would stay
   tar -xzf /path/to/watch-web-<tag>-files.tar.gz        # updates the tracked files; .env, signer.env and
                                                         # deploy/release-history.log are not in it
   deploy/release.sh load /path/to/watch-web-<tag>.tgz
   ```
   The four folders hold only files of the archive (compose mounts none of them; the running containers use their
   image), so removing them first keeps the folder equal to the release; files outside them that a release
   dropped are listed by `tar -tzf` against `find` and removed by hand.
   `load` checks the `.sha256` first and refuses a damaged archive. It prints `Loaded image: watch-web:<tag>` and
   the imgproxy line. Unpacking the files does not restart anything; the running release keeps running, but every
   compose command from now on reads the new files (step 3).
5. Unpacking does not install the nginx files: the host reads its copies in `/etc/nginx` (DEPLOYMENT.md, "Host
   nginx"). When CHANGELOG names a change of them (the release that brings the token keys does: the login and
   refresh limits, a zone in `nginx-http.conf` and its locations in `nginx-app.conf`), install the changed files
   together, after the deploy, from a backup of the installed ones:
   ```
   ts=$(date +%Y%m%d-%H%M%S)
   sudo cp /etc/nginx/conf.d/00-watch-web-http.conf /etc/nginx/watch-web-http.conf.before-$ts
   sudo cp /etc/nginx/snippets/watch-web-app.conf /etc/nginx/watch-web-app.conf.before-$ts
   sudo cp nginx-http.conf /etc/nginx/conf.d/00-watch-web-http.conf
   sudo cp nginx-app.conf /etc/nginx/snippets/watch-web-app.conf
   sudo diff --strip-trailing-cr /etc/nginx/watch-web-http.conf.before-$ts /etc/nginx/conf.d/00-watch-web-http.conf
   sudo diff --strip-trailing-cr /etc/nginx/watch-web-app.conf.before-$ts /etc/nginx/snippets/watch-web-app.conf
   sudoedit /etc/nginx/conf.d/00-watch-web-http.conf /etc/nginx/snippets/watch-web-app.conf   # the server's values back
   sudo nginx -t && sudo systemctl reload nginx
   ```
   The diff shows this server's own values (the table in DEPLOYMENT.md "Host nginx": paths, ports, sizes); put them
   back before `nginx -t`. `--strip-trailing-cr` keeps a copy with CRLF line endings from marking every line.
   Login and refresh keep their paths, so this step may also come before the deploy. When `nginx -t` fails, copy both backups back: nothing changes before the reload.

The new compose files run the old release too (a rollback keeps them).

After a rollback to a release before the audit settings (migration 040; the database stays at the newer schema):

- every audit category is written again whatever the switches say, and the switches come back with the newer release;
- the audit retention removes nothing: an image without the tool skips the nightly unit, and the tool of any release
  refuses a schema that is not its own (`SCHEMA CHECK FAILED (audit-purge)`, exit 3, the unit shows as failed) until
  the release that migrated the database runs again;
- the older release serves audit rows it has no model for as `legacy.unknown`: the rows of the new events
  (`audit.settings_update`, `audit.purge`, `audit.export`) and the `database.restore` / `database.undo_restore` rows
  of a restore made by the newer release (their new param `reapplied_purge_count`). Nothing is lost: the newer
  release serves them by their events again.

## Deploy

```
deploy/release.sh deploy <tag> --dry-run      # checks and plan only
deploy/release.sh deploy <tag>
```

Example:

```
Checks:
  ok   docker 27.3.1, docker compose 2.29.7
  ok   media root /srv/media
  ok   docker compose config
  ok   image watch-web:2026.11.24-2a8c1e7 (revision 2a8c1e7..., created 2026-11-24T09:12:00Z)
  ok   schema: Schema check: database at 037_outbox_events; release 2026.11.24-2a8c1e7 migrates it to 038_x
  ok   token keys: /srv/watch_web/jwt
  ok   imgproxy image id matches IMGPROXY_IMAGE_ID
  ok   .env writable
  ok   backup service configured, 41000 MB free in /srv/watch_web/backups
Plan (running release 2026.11.20-73a93fa):
  1. back up the database (label pre-upgrade, kept 90 days), a few minutes
  2. migrate the database with the new release while the old one keeps serving
  3. set WATCH_WEB_TAG=2026.11.24-2a8c1e7 in .env (old file kept as .env.bak)
  4. restart the services on the new release (about 30 s without service)
  5. wait until every service is healthy (up to 1200 s while the api finishes its start)
Proceed? [y/N]
```

What each step does:

1. **Backup**: `docker compose run --rm -T db-backup create --label pre-upgrade`, with the running release's image.
   It prints the backup id (`20261124T101420Z-pre-upgrade`), which goes into the history line. Kept 90 days.
2. **Migrate**: `WATCH_WEB_TAG=<tag> docker compose run --rm -T migrate`: the new release migrates the database
   under the same lock the api takes at its start. The old release keeps serving meanwhile: it runs on the new
   schema, which is the promise every normal migration keeps.
3. **Switch**: `.env` gets the new `WATCH_WEB_TAG`; the previous file is kept as `.env.bak`. The file is written to
   `.env.tmp` and renamed, so it is never half written.
4. **Restart**: `docker compose up -d` recreates api, media-worker and pki-signer on the new image (graceful stop:
   open requests get 25 s, event streams are told to reconnect).
5. **Wait**: until every service runs, is healthy (api, media-worker, pki-signer and imgproxy have health checks),
   and runs the new image.

A failure in steps 1 to 3 leaves the running release as it was (exit 2): correct the cause and deploy again. A
failure in steps 4 or 5 prints the rollback command (exit 5).

## Verify

```
deploy/release.sh status
curl -s http://127.0.0.1:8000/health/ready    # {"ready": true, "version": "<tag>", "revision": ..., "schema_revision": ...}
curl -s http://127.0.0.1:8000/health          # "version": "<tag>", "status": "healthy", "schema": {..., "compatible": true}
docker compose ps                             # api, media-worker, pki-signer and imgproxy healthy
docker compose logs --since 15m api | grep -E "Schema check|SCHEMA CHECK|Server ready|ERROR"
docker compose logs --since 15m media-worker | grep -E "Schema check|SCHEMA CHECK|ERROR"
```

`/health` and `/health/ready` answer only from the allowed hosts (127.0.0.1 on the server); `/health` at most 10
times a minute per client, `/health/ready` 60. `/health/ready` answers 503 `service_not_ready` with `reason_code`
`database_unreachable` (MariaDB down or unreachable) or `schema_out_of_range` (this release does not run on the
database's schema: the `SCHEMA CHECK FAILED` line is in the api log). The health checks of the containers: the api
asks `/health/ready` every 30 s (an image from before it: `/health`), the media worker is healthy while it writes
its heartbeat (a file it touches, younger than 3 heartbeats), pki-signer while it answers on its socket.
Then open the web client and do one ordinary thing (log in, open a post, upload a small photo).

## Roll back

```
deploy/release.sh rollback --dry-run
deploy/release.sh rollback
```

It takes the release before the current one from `deploy/release-history.log` (the last `deploy <old> -> <current>`
line with another `<old>`, also one that failed while starting: after an exit 5 this is how you go back), runs that image's schema check against the database and, when the image has the token keys tool, its token keys check, then sets `.env`, restarts and waits. No backup, no
migration: the old release runs on the new schema without migrating or seeding, and logs
`Schema check: database at <new revision>, newer than this release (<its head>); allowed (min code head ...); not
migrating, not seeding`.

When a contract migration came after the old release, the check refuses and nothing changes (exit 3):
`release.sh: watch-web:<old> does not run on the database's schema (a contract migration came after it): a
rollback needs the database restore. Fix: RELEASE.md, Restore the database; the backup of that deploy is <id>.`
That backup was taken just before the newest deploy: restoring it goes back exactly one release (the database as the
old release left it). To go further back, use the `backup=` of an earlier deploy line in the history.

The release with migration `039_user_home_group` (a corps, a brigade or a group as the home of a user) is such a
release: the migration names itself as the minimum, so `release.sh rollback` to a release built before it stops
here with exit 3 and changes nothing. The older code would run on the column, but wrongly: it treats a user homed
at a group as a user without a home (the administrators of the corps lose sight of their staff, the audit rows of
those users are written at the root), its restore carry-over copies `home_group_id` without checking that the group
exists, and its event stream cannot read the `cg:<id>` keys in `outbox_events`. What to do instead:

- the release is faulty but the data is fine: fix forward, `deploy/release.sh deploy <a newer tag>` with the fix.
  Nothing is lost.
- the old release must run again: "Restore the database" with the backup the refusal names (taken just before the
  deploy), then deploy the old tag as that section says. Everything written since the deploy is lost, so decide
  quickly; users created and homes changed since then have to be entered again.

Never run the migration's downgrade on a server to make the old release start: it removes the homes of every user
homed at a group (they become users without a home, managed only from the root) and the waiting `cg:` events.

`SECRET_KEY` and the tokens: tokens are signed with the keyring (EdDSA); `MYSETTINGS_SECURITY__SECRET_KEY` is no
longer read by any release (no rollback to an HS256 release exists). A value left in `.env` is ignored with one
`WARNING: unknown setting` line. The keyring is left untouched by a rollback.

Rolling back twice goes one release further back each time. To return to the newer release:
`deploy/release.sh deploy <newer tag>` (it backs up and migrates, which is then nothing to do).

### The release that checks public image links (`/media-images/`, `auth_request`)

The release of the public image link change (docs/history/CHANGELOG-to-2026-12.md, "Public media images stop with their media") needs the API
and nginx changed in this order, because the new nginx files call a route only the new API has:

1. Deploy the new API (`release.sh deploy <tag>`).
2. Then install the nginx files: `nginx-http.conf` (the `map` and the `media_image_auth` cache zone) and
   `nginx-app.conf` (the internal location `/_media_image_auth`), and create the cache folder
   `/var/cache/nginx/media_image_auth`, owned by the nginx user (DEPLOYMENT.md, "Host nginx").
3. `nginx -t`, then reload nginx.

Links handed out before the change carry no media id: they answer 404 once the new nginx runs. A rollback to a release
without `GET /internal/media-images/{media_id}` needs that release's nginx files back first (install them, `nginx -t`,
reload, then `release.sh rollback`): the new nginx would ask a route the old API does not have and answer 500 for
every public image.

## Restore the database

Only when a rollback is not enough: the rollback refused (contract migration), or the data itself must go back.
The backup taken by the deploy is named in the history line (`backup=...`) and in `release.sh status`.

```
docker compose run --rm db-backup verify <id> --deep
docker compose stop api media-worker
docker compose run --rm db-backup restore <id>          # shows the plan, asks for "yes"
deploy/release.sh deploy <the release that ran when the backup was taken>
```

The release that ran when the backup was taken is the `<old>` of its history line
(`deploy <old> -> <new> ok backup=<id>`): the backup step runs before the switch, with the old release.

then the steps after a restore in BACKUPS.md ("Restore (rollback)": the CRL, `restore_reconcile`). The restore tool
of the running release knows every revision up to its own, so it restores a backup an older release took. A backup
a NEWER release took (after a rollback) needs that release's tool:
`WATCH_WEB_TAG=<newer tag> docker compose run --rm db-backup restore <id>`.

The token keyring (`JWT_KEYS_DIR`) is not in the database or its backups: a restore leaves it as it is. It is
backed up and restored on its own, as a whole (DEPLOYMENT.md, "Token keys").

## Prune

```
deploy/release.sh prune --keep 3 --dry-run
deploy/release.sh prune --keep 3
```

Removes `watch-web:*` images except the newest N, the one in `.env`, and every tag named by the last N history lines
(so a rollback target stays). Build cache is separate: `docker builder prune -af`.

## Exit codes

| Code | Meaning |
|------|---------|
| 0 | done, or the dry run passed |
| 1 | usage error (unknown command or option, missing argument) |
| 2 | a check or a step before the switch failed; the running release is untouched |
| 3 | the schema check refused (the release does not run on the database's schema) |
| 4 | the operator answered no; nothing changed |
| 5 | switched to the new release, but it was not healthy in time; the line names the rollback |

## What the output lines mean

| Line | Meaning |
|------|---------|
| `ok   docker ..., docker compose ...` | docker and compose v2 answer |
| `ok   docker compose config` | `.env` and the compose files resolve (no missing variable) |
| `ok   image watch-web:<tag> (revision ..., created ...)` | the image is on this machine; its commit and commit time |
| `ok   schema: Schema check: database at R; release T migrates it to H` | deploy: the new release knows the database and migrates it |
| `ok   schema: Schema check: database at H, the head of release T` | nothing to migrate |
| `ok   schema: Schema check: database at R, newer than this release (H); allowed ...` | rollback: the old release runs on the newer schema |
| `ok   schema: watch-web:<tag> predates the schema check; ...` | rollback to the build before release.sh: its head is the database revision |
| `ok   media root DIR` | probed inside a container of the target release as `MEDIA_UID` (sh and coreutils only, so an older image works on a rollback; timeout `RELEASE_MEDIA_PROBE_SECONDS`, 60): `MEDIA_ROOT` has the marker file `.watch-web-media-root`, or files the api checks against the database and marks at its start; an empty directory without the marker is a share that is not mounted: the deploy stops (DEPLOYMENT.md, "Media storage"). After a rollback the older image does not check the root at its own restarts: it has no such check |
| `ok   token keys: DIR` | the release reads the token keyring in DIR as its api will (user, group, read-only mount); a release without the token keys tool is not checked |
| `ok   imgproxy image id matches IMGPROXY_IMAGE_ID` | the pinned imgproxy is the one here |
| `ok   backup service configured, N MB free in DIR` | the deploy will back up first |
| `--   no backup service (--no-backup)` | deploy without a backup; you took one yourself |
| `1. Backing up ... / backup <id>` | the pre-upgrade backup and its id |
| `Not ready after N s:` followed by service lines | what was still starting, unhealthy or on the old image |
| `Dry run: every check passed, nothing changed.` | `--dry-run` ends here |
| `Nothing changed.` | you answered no |

In the logs of the services:

| Line | Meaning |
|------|---------|
| `Schema check: database at R; release T migrates it to H` | api start: migrating (long migrations: minutes, see DEPLOYMENT.md) |
| `Schema check: database at R, newer than this release (H); allowed (min code head M); not migrating, not seeding` | an older release runs on a newer schema (after a rollback): normal |
| `SCHEMA CHECK FAILED (api): ...` | see "Failures" below; the container exits 3 and Docker retries with a growing delay |
| `SCHEMA CHECK FAILED (worker): ...` | the worker started before the api migrated; it retries by itself |
| `Built-in role X holds permissions this release does not grant it: [...]` | an older release on a newer schema: the newer release added them; left as they are |

## Failures and what to do

Every error of release.sh is one line on stderr: `release.sh: <what failed>. Fix: <what to do>.`

| Line starts with | Cause | What to do |
|------------------|-------|------------|
| `release.sh: docker does not answer` | docker not running or no permission | `systemctl start docker`; run with `sudo` |
| `release.sh: docker compose v2 is missing` | old docker-compose v1 or no plugin | install the docker compose plugin |
| `release.sh: no docker-compose.yml in` | run from another directory | `cd` to the project directory |
| `release.sh: JWT_KEYS_DIR is not set in .env` (or `JWT_KEYS_UID`, `JWT_KEYS_GID`) | the token keyring is not set up | DEPLOYMENT.md, "Token keys": user, group, directory, the three lines, `jwt-keys init` |
| `release.sh: the token keyring directory JWT_KEYS_DIR=... does not exist` | the directory was not created (compose never creates it) | create it as DEPLOYMENT.md, "Token keys", says, then `WATCH_WEB_TAG=<tag> docker compose run --rm jwt-keys init` (the line names the tag) |
| `release.sh: JWT_KEYS_UID=<value> in .env is not a number` (or `JWT_KEYS_GID`) | the value is empty of digits or holds other characters (a name instead of an id) | the numeric id: `id -u watch-web-jwt`, `getent group watch-web-jwt` |
| `release.sh: JWT_KEYS_UID=0 in .env: the token keyring would belong to root` (or `JWT_KEYS_GID=0`) | the keyring would belong to root | a user and group of their own (`watch-web-jwt`), DEPLOYMENT.md "Token keys" |
| `release.sh: JWT_KEYS_UID=N and MEDIA_UID=N in .env are one id: the token keyring must not share its ids with another service` (`JWT_KEYS_UID` against `MEDIA_UID`, `BACKUP_UID`, `PKI_SIGNER_UID`; `JWT_KEYS_GID` against `MEDIA_GID`, `PKI_SOCKET_GID`, `BACKUP_GID`) | the keyring shares an id with the media user, the backup tool or the signer | a user and group of their own (`watch-web-jwt`), DEPLOYMENT.md "Token keys" |
| `release.sh: docker compose config failed` | a variable missing in `.env` (named above the line) | add it (`.env.example` lists them) |
| `release.sh: image watch-web:<tag> is not on this machine` | not built or not loaded here | `release.sh load <file>`; `docker image ls watch-web` |
| `release.sh: the schema check of watch-web:<tag> failed (exit N)` | database unreachable, or a broken image | read the lines above it; check MariaDB and `MYSETTINGS_DATABASE__*` |
| `jwt_keys: ...` followed by `release.sh: watch-web:<tag> cannot use the token keys in DIR` | the api of that release would refuse to start: no keyring (`init` not run), modes or owner wrong, the directory missing | the `jwt_keys:` line names it; DEPLOYMENT.md, "Token keys" (`jwt-keys init`, directory 0750, files 0640, owner `JWT_KEYS_UID`, group `JWT_KEYS_GID`) |
| `release.sh: watch-web:<tag> did not say whether it has the token keyring tool` | the container did not start (docker, the image, `.env`) | run the command the line names and read its error |
| `SCHEMA CHECK FAILED (migrate): ...` (deploy, exit 3) | the database is at a revision this release does not know and admits only newer code | deploy the newer release that migrated it, or restore |
| `release.sh: IMGPROXY_IMAGE is not set in .env` / `IMGPROXY_IMAGE_ID is not set` | not pinned yet | "Pin imgproxy" |
| `release.sh: imgproxy image ... is not on this machine` | not loaded | `release.sh load <file>` from a `save` that included it |
| `release.sh: imgproxy image ... has id ..., .env says IMGPROXY_IMAGE_ID=...` | another image under that tag | bring the pinned one; or, after testing the new one, update `IMGPROXY_IMAGE_ID` |
| `release.sh: no .env in` / `.env or its directory is not writable` | wrong directory or user | run as the owner of the project directory (`sudo`) |
| `release.sh: only N MB free in DIR, the backup needs at least M MB` | disk nearly full | `docker builder prune -af`, `release.sh prune`, `db-backup prune` |
| `release.sh: the backup service db-backup is not configured` | `docker-compose.backup.yml` not in `COMPOSE_FILE` | set up backups (BACKUPS.md) or take one yourself and use `--no-backup` |
| `release.sh: the backup failed, nothing was changed` | the backup tool refused or failed (its code is above) | BACKUPS.md, "Commands" and the refusal table; deploy again |
| `release.sh: the migration failed; the running release keeps serving` | a migration raised (the log above) | keep the old release; send the log to the developers; restore only if the old release cannot run on the partly migrated schema (`release.sh status`) |
| `release.sh: docker compose up failed on the new release` (exit 5) | a container could not be created | `deploy/release.sh rollback`, then `docker compose logs` |
| `release.sh: the new release is not healthy after N s` (exit 5) | the api or worker does not get healthy | `deploy/release.sh rollback`, then `docker compose logs api media-worker` |
| `release.sh: WATCH_WEB_TAG is not set in .env` | server not adopted yet | "Adopt release.sh on a running server" |
| `release.sh: no deploy/release-history.log` / `no deploy to <tag> from another release` | release.sh never deployed the current release | `release.sh deploy <tag>` of the release you want |
| `release.sh: watch-web:<old> would migrate the database at its start, and a rollback never migrates` (exit 3) | the target is newer than the database (after a restore and a deploy of an older release) | `release.sh deploy <that tag>` if you mean to go forward (it backs up first) |
| `release.sh: <tag> was deployed over a release release.sh did not know` | the deploy before had no tag in `.env` | tag the old image ("Adopt", step 1), or restore |
| `release.sh: watch-web:<old> does not run on the database's schema ...` (exit 3) | a contract migration after the old release | "Restore the database" with the backup the line names |
| `release.sh: docker compose up failed on <old>` / `watch-web:<old> is not healthy` (rollback, exit 5) | the old release does not start | `docker compose logs`; `release.sh deploy <newer>` goes back |
| `release.sh: the working tree has uncommitted changes` (build) | local edits | commit or stash them |
| `release.sh: <dir> is not a git checkout` (build) | build run outside the source | run build in the checkout |
| `release.sh: docker build failed` | the build output above says why | fix and build again |
| `release.sh: IMGPROXY_IMAGE is not set (environment or .env)` (save) | no imgproxy named | `IMGPROXY_IMAGE=... deploy/release.sh save ...` |
| `release.sh: imgproxy image ... is not on this machine` (save) | imgproxy not pulled on the build machine | `docker pull <imgproxy>`, save again |
| `release.sh: docker save failed, nothing was written` | an image could not be read, or no room | free space, save again |
| `release.sh: no file` / `no <file>.sha256 next to <file>` (load) | files not copied together | copy the archive and its `.sha256` |
| `release.sh: the checksum of <file> does not match` | damaged on the way | copy it again |
| `release.sh: docker load failed` | no room in `/var/lib/docker` | free space, load again |
| `SCHEMA CHECK FAILED (api): the database is at R, which release T (code head H) does not know, and the database admits only code at M or newer.` (api log, container restarting) | an older release started on a contract schema | `deploy/release.sh deploy <newer tag>` or restore the pre-upgrade backup |
| `SCHEMA CHECK FAILED (worker): the database is at R, release T needs H.` | worker started before the api migrated | wait; it retries. If it stays: `docker compose up -d api` |
| `SCHEMA CHECK FAILED (api): the database is unreachable` | MariaDB down or wrong credentials | start MariaDB; check `.env` |
| `Signer protocol mismatch: the api speaks 1, the signer supports [2]. Fix: run one release tag for api and pki-signer (deploy/release.sh status).` (api log; issue answers 503) | api and pki-signer run different images (one started by hand) | `deploy/release.sh status`; `docker compose up -d` puts every service on `WATCH_WEB_TAG` (PKI.md, Troubleshooting) |

## How long each step takes

Measured on the test server on 2026-11-27 (a VM on a developer machine, MariaDB 11.8, database dump about 53 MB
compressed, 4 api workers, events on), following this runbook; the build on the developer machine (Docker Desktop).

| Step | Time |
|------|------|
| build, Python packages cached / from scratch | 61 s / about 9 min |
| save (406 MB archive) / copy over the LAN / load | 25 s / 21 s / 10 s (layers already there) to 68 s |
| deploy checks (image, schema check from the new image, imgproxy, disk) | 6 s |
| backup (pre-upgrade) | 18 to 20 s |
| migrate: nothing to do / one small migration | 2 s / 3 s |
| restart (`up -d`): the services do not answer | 13 s |
| until every service is healthy after the restart | 10 s |
| a whole deploy, from the command to `Deployed` | 47 s |
| a whole rollback, from the command to `Rolled back` | 22 to 23 s |

## Where things are

- **Backups**: `BACKUP_DIR/<id>/` (`dump.sql.gz` + `manifest.json`), id `<time>-pre-upgrade`, kept 90 days by
  the backup retention (BACKUPS.md, "Layout"). `docker compose run --rm db-backup list` lists them.
- **History**: `deploy/release-history.log` in the project directory (not in git), one line per action:
  `2026-11-24T10:15:03Z deploy 2026.11.20-73a93fa -> 2026.11.24-2a8c1e7 ok backup=20261124T101420Z-pre-upgrade by=admin`;
  failures end with `failed step=backup|migrate|up|wait`. Rollback reads it; keep it.
- **`.env.bak`**: `.env` before the last deploy or rollback.

## Release rules for developers

- **Expand by default.** A migration adds (tables, nullable columns, indexes, new enum values the old code never
  reads) and declares `CONTRACT = False`. The release before it keeps running on the new schema; that is what makes
  `release.sh rollback` safe.
- **Contract later.** Removing or narrowing (drop a column, table or index, rename, `NOT NULL`, a type change)
  declares `CONTRACT = True` and calls `set_min_code_head(op, "<revision>")` in `upgrade()`
  (`app/backend/migrations/support/compat.py`). Name the previous release's head when that release no longer reads
  what you remove (ship the code that stops reading it one release earlier): the rollback still works. Name the
  migration's own revision when older code would break: older code then refuses to start, and a rollback needs the
  database restore. `downgrade()` puts back the value before (or `None`).
  `tests/migrations/test_migration_policy.py` refuses a narrowing statement without the marker.
- **What the test cannot see, mark by hand** (`CONTRACT = True`): a stored value older code cannot read (a new value
  of a status or reason column the old enum does not have: migration 034 is the example), and a change of a
  protocol shared through the database (job claims, the move claim and its lock order, status values another
  process acts on), a new `NOT NULL` column without a `server_default` (the old release's inserts fail), a new
  unique index or constraint (the old release's writes may fail on it), and a column an access rule reads or a new
  key form in a table several processes read (039: a nullable `users.home_group_id` the old code would ignore,
  reading those users as users without a home, and the `cg:<id>` scope keys of `outbox_events`).
- **A migration that changes the scope tree writes a version row.** A migration after 044 that changes
  `posts.group_id`, `posts.is_deleted`, `scope_groups.parent_id`, `scope_groups.is_deleted` or `scope_groups.kind` (or
  inserts or deletes posts or scope groups) must insert one row into `scope_tree_changes` in the same migration:
  nobody else writes it there, and without the row every api process keeps its cached tree until
  `security.scope_tree_cache_seconds` (60) has passed (`auth/tree/cache.py`, migration 044).
- **No migration in a release that must roll back to a build from before the schema check** (the first release with
  release.sh).
- **Base image**: the `FROM` line of the Dockerfile pins `python:3.13-slim` by digest. To update:
  `docker pull python:3.13-slim`, `docker image inspect python:3.13-slim --format '{{index .RepoDigests 0}}'`, put the
  digest there, commit, build, test.
- **One image, one tag**: never `docker build -t watch-web:<tag>` by hand for a server, never edit a running
  container; `release.sh build` is the only way a release tag is made.
