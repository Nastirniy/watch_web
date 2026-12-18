# Database backups

How the database of watch_web is backed up, checked and rolled back. Design:
`docs/superpowers/specs/2026-10-22-db-backups-design.md` (local). Settings: `ENV.md`, "Database backups".

## What it is

- **The tool:** `mariadb-dump --single-transaction`, the standard logical dump. It takes a consistent snapshot while
  the API keeps running (all tables are InnoDB) on MariaDB 11.6+ (the only database server; DEPLOYMENT.md, "MariaDB on the host").
- **The wrapper:** our command around it, `python -m app.backend.cli.db_backup`. It keeps a catalog of the backups,
  applies retention, checks backups, copies them off the host, and restores safely, with undo.
- **Where it runs:** the one-off compose service `db-backup` (the `watch-web` image, which carries `mariadb-client`
  11.8). A systemd timer runs it daily.
- **What the API does:** it only reads. `GET /api/v1/database/status` (`database.view`) and
  `GET /api/v1/database/backups` (`backup.view`) report, and `/health` has a `backups` part. Nothing in the API starts
  a backup or a restore.
- **What it never does:** change rows by hand. The database is changed only by the API, migrations, seeding and this
  tool's restore; a restored backup at an older revision is upgraded by the migrations at the next start.
- **What it covers:** the database only. Media files (`MEDIA_ROOT`), the PKI directory and the token keyring
  (`JWT_KEYS_DIR`) need their own backup (see "What a rollback does not bring back").

Recovery point: at most a day with the daily timer (6 hours with the 6-hour timer below). For a point in time
(minutes), see "Bigger databases, point in time".

## Layout

```
BACKUP_DIR/
  20261022T031500Z-scheduled/   dump.sql.gz (gzip of the dump) + manifest.json (written last; id, label, times,
                                server and tool version, migration revision, tables, size, sha256)
  .tmp-<id>/                    a run in progress (removed by the next run once older than the timeout)
  .state/last-run.json          outcome of the last run: ok / failed + error code
  .state/lock                   one writer at a time (a second command answers `refused: busy`)
```

A folder is a backup only with a valid `manifest.json`. The catalog is these files, never the database, so a
restore cannot erase the list of backups. Labels:

| Label | Made by | Kept |
|-------|---------|------|
| `scheduled` | the timer | the newest per day for 7 days, per ISO week for 4 weeks, per month for 6 months |
| `manual` | an operator | 90 days |
| `pre-upgrade` | `deploy/release.sh deploy` before it migrates (RELEASE.md) | 90 days |

The newest backup is never deleted, whatever its age. Retention runs after every `create` and on `prune`.

## Setup

1. Create a user and a group of their own, and the directory outside the project directory (the build context).
   Backups hold password and token hashes. `MEDIA_UID` / `MEDIA_GID` are often the nginx user itself
   (`www-data`), so never use them here. The tool runs as `BACKUP_UID:BACKUP_GID`, and the api joins `BACKUP_GID`
   to read the folders (0750) and manifests (0640), never a dump (0600).

   ```bash
   sudo groupadd --system watch-web-backup
   sudo useradd --system --no-create-home --shell /usr/sbin/nologin -g watch-web-backup watch-web-backup
   sudo install -d -m 0750 -o watch-web-backup -g watch-web-backup /srv/watch_web/backups
   ```

2. Grant the application database user what the tool needs, besides its own database:
   - the staging, verify and kept schemas (`radio_monitoring_restore`, `_verify`, `_before_*`);
   - `PROCESS`, so the restore sees other connections. The api and the worker connect as the same user, so they
     are counted even without it.

   ```sql
   GRANT ALL ON `radio\_monitoring\_%`.* TO 'radio_user'@'127.0.0.1';
   GRANT PROCESS ON *.* TO 'radio_user'@'127.0.0.1';
   ```

3. `.env`:

   ```bash
   COMPOSE_FILE=docker-compose.yml:docker-compose.backup.yml          # + :docker-compose.pki.yml with PKI
   BACKUP_DIR=/srv/watch_web/backups
   BACKUP_UID=<id -u watch-web-backup>
   BACKUP_GID=<getent group watch-web-backup | cut -d: -f3>
   ```

4. Use a release image that has the client (any release of this repository does) and restart the api so it mounts
   `BACKUP_DIR` read-only: compose builds nothing, so a new image comes from `deploy/release.sh build` and
   `deploy/release.sh deploy <tag>` (RELEASE.md); with the release already running, `docker compose up -d api` is
   enough. The api refuses to start if the directory cannot be read.
5. First backup and check:

   ```bash
   docker compose run --rm db-backup create --label manual
   docker compose run --rm db-backup verify latest --deep
   ```

6. The timer (edit `WorkingDirectory` in the service first):

   ```bash
   sudo cp deploy/systemd/watch-web-db-backup.service deploy/systemd/watch-web-db-backup.timer /etc/systemd/system/
   sudo systemctl daemon-reload && sudo systemctl enable --now watch-web-db-backup.timer
   systemctl list-timers watch-web-db-backup.timer
   ```

   Every 6 hours instead of daily: set `OnCalendar=*-*-* 00/6:15:00` in the timer and
   `MYSETTINGS_BACKUP__STALE_AFTER_HOURS=8` in `.env`.

### Off-host copy

A backup on the same disk is lost with the disk. In production, mount a network share (NFS or SMB, ideally
encrypted and on another machine) on the host before docker starts, with a directory writable by
`watch-web-backup` and readable by its group, then:

```bash
COMPOSE_FILE=docker-compose.yml:docker-compose.backup.yml:docker-compose.backup-copy.yml
BACKUP_COPY_DIR=/mnt/backup-share/watch_web
```

Mount the share with `soft` and a timeout (NFS: `soft,timeo=50,retrans=2`), so a share that stops answering
fails reads instead of blocking them. The api reads the catalog with a 5 s limit either way and answers
`backup_directory_unavailable` (503); `/health` turns degraded.

How the copy works:
- Every `create` copies the new backup there through `.tmp-<id>/`, checks the checksum from the copy, then renames
  it. A failed copy keeps the local backup, records `copy_failed` and exits 1.
- Retention runs on the share too, on its own.
- `GET /database/backups` shows `copied` per backup, and `/health` is degraded while the newest backup has no copy.

## Commands

All of them run as `docker compose run --rm db-backup <command>`.

| Command | Does |
|---------|------|
| `create [--label manual\|pre-upgrade] [--no-copy]` | a backup; prints its id |
| `list [--json]` | backups newest first: id, size, age, revision, copy |
| `verify <id\|latest> [--deep]` | checksum and gzip. `--deep` also loads the backup into `<db>_verify`, compares its tables and revision with the manifest, then drops it |
| `restore <id\|latest> [--yes] [--force-connections]` | roll the database back (below) |
| `undo-restore [<schema>] [--yes] ...` | swap the newest (or the named) kept schema back in |
| `prune [--dry-run]` | retention, plus kept schemas older than `keep_previous_days` (7) |
| `status [--json]` | what the API reports |

Exit codes:

| Code | Meaning |
|------|---------|
| 0 | ok |
| 1 | failed (`failed: <code>`) |
| 2 | not configured or bad usage |
| 3 | refused, nothing was changed (`refused: <code>`) |

Error codes:

| Code | Cause |
|------|-------|
| `no_space` | free space below 1.5 x the last backup + `min_free_mb`, or the disk (or quota) filled during the dump (nothing is kept) |
| `busy` | another command holds the lock |
| `unsupported_objects` | the database holds a view, trigger, routine, event or non-InnoDB table; the names are in the log |
| `dump_failed` | the dump tool failed; its message is in the log |
| `timeout` | the dump or load ran past `dump_timeout_seconds` |
| `copy_failed` | the copy to the share failed or did not match its checksum |
| `tools_missing` | the client tools are not in the image |
| `load_failed` | the loaded backup did not match its manifest |

The restore and undo refusals are listed under "Restore (rollback)" below.

Daily check: `status`, or `GET /api/v1/database/backups`, or `/health` on the host (`backups.status`).

## Restore (rollback)

Runbook:

```bash
docker compose run --rm db-backup list
docker compose run --rm db-backup verify <id> --deep
docker compose stop api media-worker
docker compose run --rm db-backup restore <id>           # shows the plan, asks for "yes"
docker compose up -d
docker compose exec api python -m app.backend.cli.pki crl   # with PKI: publish the CRL now
docker compose exec api python -m app.backend.cli.restore_reconcile           # dry run: files without rows (media, guides, PKI)
docker compose exec api python -m app.backend.cli.restore_reconcile --apply   # move them aside
```

What `restore` does:

1. It checks the checksum, that the backup is of this database (`other_database`), and that this version of the
   code knows the backup's migration revision. A backup newer than the code is refused (`unknown_revision`); an
   older one is fine, because the api migrates forward when it starts. It checks the free space of the MariaDB
   datadir (`DB_DATADIR`, mounted read-only): the copy needs about 1.2 x the database; a full datadir stops the live
   server too (`no_space`; `space_unknown` when the datadir cannot be checked; `--skip-space-check` overrides).
2. It refuses while other connections use the database (`connections`). Stop api and media-worker first.
   `--force-connections` exists for a stuck connection you have checked.
3. It loads the backup into `<db>_restore` and checks its tables and revision against the manifest. The live
   database is untouched until step 5. Any failure drops the staging schema.
4. Carry-over: the restored data keeps what the project treats as final.
   - **Revocations:** a certificate revoked in the live data stays revoked.
   - **Certificates issued after the backup:** they come back as revoked (`cessation_of_operation`), so the next
     CRL still lists them.
   - **CRL number:** it never goes backwards.
   - **Sessions:** every session of the backup is ended (`database_restored`), so users log in again.
   - **Waiting moves:** every move that was waiting in the backup is cancelled: the uploads it waited for are gone with
     that moment, and it must not run behind the restore.
   - **Events to the web client:** the rows of `outbox_events` in the backup are deleted (with `DELETE`, so the id
     counter is raised like every other below): they describe a past the restored data contradicts and must not be
     replayed. The live rows are not carried either. A backup from before migration 037 has no such table: the api
     creates it at its next start with ids from 1, below the positions clients held. That is safe: every session of
     the backup is ended, so no stream survives the restore, a new login starts without a position, and a position
     the server cannot answer for gets `reload`. `outbox_events` needs no rule in `restore_reconcile` (no files).
   - **Audit purges:** audit rows the retention tool removed after the backup was taken are removed again
     (DEPLOYMENT.md "Audit retention"): they were removed for good and lie in an archive. Every `audit.purge` row
     of the live data the backup lacks (matched by the sha256 of its archive) is applied to the backup's rows (its
     category, older than its cutoff, ids up to its last id; never an `audit.purge` row; the last id is that of
     the rows the purge had removed, also when its run was killed half way: what it had not removed yet stays) and
     comes along itself; a purge the backup caught half way (its row is there with an earlier last id) is taken
     on to where the live data has it, and its row with it,
     so the log still says what was removed and where the archive is. The summary and the restore's audit row
     count them (`reapplied_purge_count`). Audit rows written after the backup and never purged are lost with the
     rest of the newer data ("What a rollback does not bring back"). A backup from before migration 031 has no
     event categories: nothing is applied to it (0), the restore goes on.
   - **Audit settings:** the switches and retentions of the audit categories stay as they are now (the rows of
     `audit_settings` replace the backup's): a restore never switches a category back on or off and never brings
     back a retention that was changed. The rows are taken as they are: a live `audit_settings` table with no
     rows (emptied by hand, or a migration that created it and broke off before seeding) leaves the restored one
     with no rows too, and a category without a row is on and kept for ever, so every category is on again and no
     retention applies; set them again (`PATCH /audit-logs/settings`). A live database without the table (older
     than migration 040, or empty) changes nothing: the backup's settings stay. A backup from before migration 040 has no such table: the migration
     creates it at the next start and seeding fills it with the defaults (every category on, no retention); set
     the retentions again (`PATCH /audit-logs/settings`), the nightly run removes nothing until then.
   - **Right before the swap** the connections are checked again (`connections` if a client connected during the
     load) and the carry-over runs a second time, so a revocation made during the load is not lost.
   - **Users created after the backup** who have a certificate come back archived (`is_deleted`, inactive, no
     roles, no post the backup lacks; a username taken meanwhile gets `~<id>`), so their certificates can come back
     revoked and go on the CRL. An administrator can restore such a user and give it roles again.
   - **Ids:** the id counter of every table the backup has is raised past the replaced data, so no id is handed
     out twice (posters, storyboards, the thumbnail cache and certificate folders are keyed by id). A table the
     backup does not have (one a later migration adds, such as `user_guides` and `user_guide_files` in a backup
     from before migration 033) is created empty when the api starts, and its ids start again at 1: run
     `restore_reconcile --apply` (below), which moves the folders of its files aside.
5. Swap: one atomic `RENAME TABLE` moves every live table to `<db>_before_<YYYYMMDD_HHMMSS>` and every restored
   table into `<db>`.
6. It writes an audit row (`restore`, resource `database`) and prints the next steps, the carry-over counts, and the
   users whose active or archived state differs between the replaced data and the backup. Those users are left as
   restored: decide on them yourself.

Undo does not bring back certificates issued after the backup. The restore revoked them (step 4), and that
revocation is final: an undo keeps them revoked, and their users need new certificates. Choose the backup with care
before restoring.

Undo: stop api and media-worker, run `undo-restore`, start them again. The kept schema is swapped back with the same
carry-over: a revocation made after the restore survives the undo. The replaced tables are kept again, so an undo
can itself be undone. `prune` drops kept schemas after `keep_previous_days`. They take as much space as the
database, so on a small disk drop them earlier with `prune` and `MYSETTINGS_BACKUP__KEEP_PREVIOUS_DAYS=0`.

Refusals (exit 3):

| Code | Cause |
|------|-------|
| `not_found` | no such backup |
| `checksum_mismatch` | the file does not match its manifest |
| `unknown_revision` | the backup is newer than this version of the code |
| `connections` | other connections use the database (checked at the start and again before the swap) |
| `other_database` | the backup is of another database |
| `no_grant` | the database account lacks the grant on the staging and kept schemas (`radio\_monitoring\_%`, Setup step 2) |
| `no_space` / `space_unknown` | the MariaDB datadir lacks the room for the copy / cannot be checked |
| `unsupported_objects` | the database holds objects the swap cannot move |
| `nothing_to_undo` | no kept schema to swap back |
| `backup_too_old` | the backup has no table to carry a final state into (a certificate revoked or issued by our CA in the live data, a backup from before migration 024) |
| `live_data_incomplete` | the live database has a certificate the backup does not have, whose user the backup does not have either, and the live database has no `users` table to copy that user from (damaged, tables dropped by hand): the certificate cannot come back revoked. Nothing else about a live database with missing tables is refused: a certificate whose user the backup holds is carried, a missing table has nothing to carry, and a database with no tables at all is fine (below). Look at the live tables: the tool does not guess what to do with damaged live data, and nothing was changed |

### Restore into an empty database (disaster recovery)

The datadir is lost, MariaDB is installed again, the database and its account exist (Setup, with the grant on
`<db>\_%`) and the database holds no tables: restore straight into it, no `migrate` first. The api and the
worker stay stopped until the last step: the reconcile runs before any user or worker can create a row.

```bash
docker compose stop api media-worker
docker compose run --rm db-backup restore <id>     # the plan says "revision none" and that the database holds no tables
docker compose run --rm migrate                    # forward from the backup's revision; the reconcile reads the current tables
docker compose run --rm api python -m app.backend.cli.restore_reconcile           # dry run: read it
docker compose run --rm api python -m app.backend.cli.restore_reconcile --apply   # id counters first, then the files
docker compose up -d                               # only now: the api and the worker start
docker compose exec api python -m app.backend.cli.pki crl                         # with PKI
```

The media directory comes back with its marker file `.watch-web-media-root`: it lives on the share (or the disk), so
the files and the marker are restored or remounted together. After a restore onto a NEW empty disk create the marker
(`docker compose run --rm api python -m app.backend.cli.media_tools init-media-root`) only once the files are back:
in production `restore_reconcile --apply` refuses (exit 3, nothing moved) while `MEDIA_ROOT/.watch-web-media-root` is
missing, which is a strong sign of a share that is not mounted (not proof: the marker is lost with the files too),
and so do the api and the worker at their start. An unmarked folder with files is adopted at a start only when the
newest media and guide file rows are on disk under it (the cross-check with the restored rows), and `init-media-root`
refuses when the rows are there and their newest files are not (`--force` after checking).

`docker compose run --rm api python -m ...` starts a one-off container of the api image with the api's mounts
(the media directory, the PKI store) and runs only that command: no uvicorn, nothing listens, nobody can log in.

- There is nothing to carry over: no revocation, certificate, CRL number, purge or audit setting of the lost data
  can be read (the backup's audit settings stay), and the restore can raise no id counter: it reads them from the
  replaced data, and there is none. The rules about the backup's own rows still run (its sessions end, its
  waiting moves are cancelled, its event rows go). The summary says "the database held no tables" and names the
  step below; the kept schema `<db>_before_<time>` is created empty (`prune` drops it; `undo-restore` refuses it,
  `unknown_revision`).
- **Id counters.** The tables come back with the backup's counters, so the next media file, guide or certificate
  would get the id of a lost row whose files are still on disk: the same stored name, an old poster under the new
  video, another person's package folder. `restore_reconcile` reads what the files say: the highest id in the
  names the application itself writes (originals `<date>/obs_<observation>/<media id>_<hash>`, posters and
  storyboards, `_guides/<guide>/<file>/`, `issued/<user>/<certificate>/`, and the same under `_orphaned/` and
  `issued/.quarantine/`), and with `--apply` raises the counter of `media_files`, `observations`, `user_guides`,
  `user_guide_files`, `users` and `user_certificates` past it, before it moves anything (`N id counter(s) below an
  id found on disk`; a counter is only ever raised). An id of a lost row that left no such name (an image has no
  poster, a user without a package) cannot be known and may be handed out again; no file is keyed by it. Run it
  before `up -d`: once a row has been created with the id of files on disk, the tool cannot tell them apart from
  the row's own. After an ordinary rollback the restore has raised the counters and this step finds none.
  It refuses with exit 3 and a `REFUSED: ...` line, and moves nothing (the dry run says
  `--apply WOULD BE REFUSED`):
  - **Another `--apply` is running.** Only one runs at a time: it holds an exclusive lock on the hidden file
    `MEDIA_ROOT/.restore-reconcile.lock` (0600, left in place, released when the process ends, so a crash never
    leaves it held) from before the plan is made. A second one prints `restore_reconcile: another --apply is
    running (<path>); nothing changed` and exits 3 at once; run it again when the first has finished. The dry run
    takes no lock. A lock file that cannot be opened is refused the same way (exit 3, nothing changed).
  - **A directory that is not there.** The media directory or the PKI store missing or unreadable: mount it.
    No flag overrides this.
  - **A share that is not mounted.** Its mount point is an empty folder, and so is the folder Docker creates when
    the host path of the media mount does not exist: it lists fine and holds nothing, and would read as "no ids on
    disk, nothing to raise". The database gives it away: when it holds media files, guide files or certificate
    packages and not one of a kind is where its row says (`none of the N media file(s) the database holds is on
    disk under ...`), the run is refused. Mount the share and run again. Only when the files are really lost with
    the server: `--allow-missing-files` (the counters are then raised past whatever is on disk, which may be
    nothing).
  - **A folder that cannot be listed** (permissions, a stale handle): each is a WARNING and a line of the report
    (`N folder(s) could not be listed`), and the run is refused, because an id may hide in it. Fix it and run
    again; `--allow-unreadable` goes on with what could be read.
  - **A raise of more than 1 000 000 ids at once.** One file with a wrong or planted name such as
    `2000000000_<hash>.jpg` would spend the ids of the table, and a counter cannot be lowered again: look at the
    file of the id the line names, remove it if it is not ours, or run with `--allow-large-id-jump` if it is. An
    id that would leave none above it is never accepted.
  - **The database does not raise a counter within 5 s** (a running api holds the table: stop it). Here something
    has changed: the counters of the tables before the refused one are raised already and stay so, which is
    harmless (a counter only goes up). No file was moved; run again.
- **Room in the datadir.** With an empty live database the space check knows only the dump: it requires 1.2 x the
  dump's SQL text (`uncompressed_bytes` of the manifest; for a backup made before that was counted, 1.2 x the
  compressed file, far too little) plus `min_free_mb`. That is a floor, not the size: the tables take more than
  their SQL text once the indexes are built. Leave 2 to 3 x the uncompressed dump free in the datadir
  (`gzip -l <backup>/dump.sql.gz` shows it for a dump under 4 GB, else `zcat ... | wc -c`), and as much again
  if the binary log is on.
- What the lost data knew and the backup does not is gone, and this differs from a rollback: a certificate revoked
  after the backup is active again in the database (revoke it again, then publish the CRL; until then the last
  published CRL file, if it survived, still refuses it at nginx); a certificate issued after the backup has no row,
  so login refuses it and `restore_reconcile` moves its package aside; the CRL number continues from the backup's
  (nginx may hold a CRL file with a higher number: publish with `pki crl` and reload, the file is replaced whole).
- A database that holds only some tables (a migration that broke off) restores the same way: the tables that are
  there are carried and kept, a missing one has nothing to carry.
- The database itself must exist: the tool never creates or drops `<db>`.

## What a rollback does not bring back

- **Media files:** files uploaded after the backup have no rows. `restore_reconcile` (api container, dry run
  first) finds them and, with `--apply`, moves them to `MEDIA_ROOT/_orphaned/<time>/<same path>`: nothing serves
  them there, and an operator can bring one back by hand. It deletes posters and storyboards of ids without a row
  (they are rebuilt from the original), moves back an original a row names again (an undo after an `--apply`), and
  lists rows whose original is missing (only after manual deletion: archiving never removes files). Files younger
  than 10 minutes and `_tmp` are never touched. One audit row (`reconcile`) per `--apply`.
- **Places:** the places dictionary and the posts bound to it (`posts.place_id`) are in the same database, so a restore
  brings both back to the backup. A place added by hand after the backup disappears with the restore, and so does the
  post that was bound to it: nothing dangles and no carry-over rule is needed. Editions of the codifier loaded after the
  backup are gone with the rows they wrote; load them again (`cli places import`, DEPLOYMENT.md "Places"), an edition
  that is recorded as loaded but whose places are missing cannot happen, the two come back together.
- **User guide files:** they live under `MEDIA_ROOT/_guides/<guide_id>/<file_id>/<stored name>` and are not media:
  the media walk skips `_guides`, and `restore_reconcile` compares them with the `user_guide_files` rows, live or
  archived (archiving a file never removes it). A file no row names by its guide, file id and stored name (uploaded
  after the backup) moves, with `--apply`, to `MEDIA_ROOT/_orphaned/<time>/_guides/<same path>`. A file's folder
  (`_guides/<guide_id>/<file_id>`) no row names moves there as a whole, even empty, and so does a guide's folder
  no row names, so a new row with the same id never meets an old folder. So does a folder whose name is no id (a
  copy made by hand). Hidden and NAS names (`.x`, `.snapshot`, `.AppleDouble`, `@eaDir`, `#recycle`, `lost+found`)
  and Windows folder metadata (`Thumbs.db`, `desktop.ini`) are never listed nor moved, as in the media walk, and a
  folder holding one is not moved whole: its own files move one by one and the folder stays with the NAS name in
  it. That folder does not block a new row of its id: an upload takes over an empty folder at its place and moves
  anything else there (such a folder, a stray file) to `MEDIA_ROOT/_orphaned/<time>/_guides/<same path>` itself,
  logged as a warning, never deleted. On a NAS that keeps per-folder index folders (Synology `@eaDir`), delete the
  index folders under `_orphaned` with the rest once checked. A `.tmp-` folder
  of an interrupted upload (`_guides/<guide_id>/.tmp-...`) moves there as a whole once it and everything in it is
  older than 10 minutes (younger: an upload on its way, left alone). A guide file counts as old only when its folder
  is old too. A row whose file is missing is listed (`guide <id> file <id>: <file name>`); one whose file sits under
  `_orphaned` (an undo after an `--apply`) gets it back. Nothing is deleted. The audit row counts guide files with the
  media ones (`orphan_files`, `missing_originals`).
- **PKI:** the CA key and the CRL file live in `PKI_DIR` (PKI.md, offline encrypted backup of `private/`). Package
  folders of certificates no row names (made after the backup for users the backup lacks) hold private keys:
  `restore_reconcile --apply` moves them to `PKI_DIR/issued/.quarantine/<time>/`; delete them once checked.
- **Ids:** the restore raises the id counter of every table the backup has past the replaced data, so the moved
  files and folders never meet a new row with the same id. The counters of a table the backup does not have (the
  guide tables in a backup from before migration 033, or after a downgrade of 033 and an upgrade again) start at 1:
  there `restore_reconcile --apply` is what keeps the old folders of those ids out of the way.
- **Token keyring:** `JWT_KEYS_DIR` is not in the dump, and a restore does not touch it. Keep its own copy, as a whole
  with owners and modes (DEPLOYMENT.md, "Token keys": `tar -p` of the directory). Without a copy of the keyring a lost
  disk means `jwt-keys init` and every user logging in again; an older copy is valid, and tokens signed with a key made
  after the copy answer 401.
- **Sessions:** everyone logs in again.
- **Users:** a user deactivated or archived after the backup is active again in the restored data. The restore lists
  such users; deactivate them again if needed.
- **Idempotency keys** (`idempotency_keys`, a day of observation creates sent with `Idempotency-Key`): the restored
  table holds the keys of the backup only, and no carry-over rule keeps newer ones (they named observations the
  restore took away). A client retrying across the restore a create whose key was younger than the backup creates
  it once more. Accepted: the keys are delivery data (API.md "Creating an observation").

## Known limits

- **No point-in-time recovery.** A backup is a logical dump taken at one moment (`--single-transaction`); there is no
  binary log in this setup. A restore returns the database to that moment, and everything the API accepted after it
  is gone from the database. The recovery point is the age of the newest good backup: up to a day with the daily timer
  (`/health` and `GET /database/backups` call a backup older than `MYSETTINGS_BACKUP__STALE_AFTER_HOURS`, 26 by
  default, stale).
- **Sessions:** every session of the backup is ended (`database_restored`); everyone logs in again. A session created
  after the backup does not exist in the restored data at all, and its tokens answer 401.
- **Certificates:** a revocation made after the backup is kept; a certificate issued after the backup comes back
  revoked, and a user created after it with such a certificate comes back archived (step 4 above, and "Undo does not
  bring back certificates"). The CRL must be published again by hand (the runbook above).
- **Uploads in flight:** the rows of `upload_sessions` are those of the backup. A resumable upload that started after
  the backup has no row, so the client's next chunk is refused and it starts the upload again; its part file lies in
  `_tmp`, which `restore_reconcile` never touches. A finished upload after the backup leaves a file without a row,
  which `restore_reconcile --apply` moves to `_orphaned`. How a resumable upload that the backup does hold behaves
  when its part file changed since was not measured.
- **Events and waiting moves:** the event rows (`outbox_events`) are deleted and every waiting move of the backup is
  cancelled (step 4); the restore summary prints both counts. Clients reload what they show after they log in.
- **Files newer than the backup:** media, guide files and certificate packages made after the backup have no rows;
  `restore_reconcile` moves them aside, it never deletes them (and an old `_orphaned` folder is cleaned by hand).
  Derived files (posters, storyboards) of ids without a row are the exception: it deletes them, they are rebuilt.
- **Idempotency keys** of the last day are those of the backup (see above); **users** changed after the backup are as
  the backup had them.
- **Not measured:** a database of the size expected in a year, a network share as `copy_dir`, and a kill at each stage
  of a backup or restore were not tested on a real server at the time of writing; the sizes and times in this guide
  are those of the test server.

## Bigger databases, point in time

- A logical dump fits this database: 233 MB on the test server, a few minutes to dump and load. At tens of GB,
  switch to `mariadb-backup`. It makes physical, hot, incremental copies, but a restore replaces the whole data
  directory of the server and needs MariaDB stopped.
- A recovery point of minutes needs the binary log (`log_bin`, off on the test server) plus a full backup, and a
  restore replays the log up to a moment. That is a server configuration change and more disk; it is not part of
  this tool.
