# Deployment

## Topology

Docker runs the application only. Everything stateful stays outside the containers.

Install layout: the project directory, with the release files, `docker-compose*.yml`, `.env` and `deploy/`, is
`/opt/watch_web`; the systemd units in `deploy/systemd/` run in it (`WorkingDirectory=/opt/watch_web`). The
application's own data directories live outside it, under `/srv/watch_web/<part>`: `pki` (`PKI_DIR`), `jwt`
(`JWT_KEYS_DIR`, the token keyring) and `backups` (`BACKUP_DIR`). Never put the keyring, `PKI_DIR` or the backup
directory inside the project directory. The media directory (`MEDIA_ROOT`) and nginx's upload temp directory
(`NGINX_UPLOAD_TEMP`) are the operator's choice (the media directory is often a mounted network share); the examples
use `/var/www/radio_monitoring/uploads` and `/var/www/nginx_uploads`, the paths written in `nginx-app.conf` and
`.env.example`.

```
                     +----------------------- host --------------------------+
  clients  --443-->  |  nginx (entry point, TLS, upload offload, media,     |
                     |         thumbnail cache /var/cache/nginx/thumbs)      |
                     |     |  proxy 127.0.0.1:8000        |  /_thumb/,       |
                     |     |                              |  /media-images/  |
                     |     v                              v                  |
                     |  [api container]            [imgproxy container]      |
                     |  [media-worker container]                             |
                     |     |  127.0.0.1:3306    \  PKI_DIR/run/signer.sock   |
                     |     v                     \-> [pki-signer container]  |
                     |  MariaDB (host service)        (no network)            |
                     |                                                       |
                     |  MEDIA_ROOT  (local disk, or NFS/SMB share mounted    |
                     |               on the host) bind-mounted at the same   |
                     |               path into api, media-worker, imgproxy   |
                     |  PKI_DIR     (client CA, CRL, issued certificates)    |
                     |               bind-mounted into api and pki-signer    |
                     +-------------------------------------------------------+
```

- Containers use the host network, so the database, nginx and imgproxy are all reached on `127.0.0.1` and nothing on the host needs to be reconfigured. A bridge-network variant is described at the bottom of `docker-compose.yml`. The exception is `pki-signer` (client certificates, `docker-compose.pki.yml`): it has no network at all and answers only on a Unix socket; the guide is `PKI.md`.
- The media directory is mounted at the same absolute path inside and outside the containers. The database stores paths relative to it, so the directory can move as long as `MEDIA_ROOT` and the nginx `alias` move with it.
- The API applies migrations on start and seeds the admin user; the worker only needs the database and the media directory.

## Media storage

Any filesystem mounted on the host works: a local disk, an NFS export, an SMB share, or a block volume from the cloud. Mount it on the host, point `MEDIA_ROOT` at it, and give the mount to the containers through `docker-compose.yml` (already done: a bind mount at the same path with `create_host_path: false`, so Docker never creates a missing `MEDIA_ROOT` as an empty folder).

**The media root must be there** (owner decision 2026-12-13). In production (`MYSETTINGS_APP__ENVIRONMENT=production`) the api and the media worker refuse to start on a media directory that is not the real one: one `MEDIA ROOT CHECK FAILED (api|worker): ...` line, exit 3, the restart policy tries again (an unmounted share is mounted later and the service comes up). The rule (`app/backend/bootstrap/media_root.py`):

- `MEDIA_ROOT` (`storage.upload_path`) is an absolute path of an existing directory; the app never creates it in production (development still does). Reading it has a 10 s deadline: a hung hard NFS mount is refused with "did not answer" instead of hanging the start.
- The marker `MEDIA_ROOT/.watch-web-media-root` is a regular file that lives on the share itself, so an empty mount point never has it (a directory of that name is refused). With the marker the start goes on and the database is not asked.
- No marker, but the directory holds data (any entry that is not hidden, `_tmp` or `lost+found`): an install from before this check, or an unmounted mount point with leftovers, or a stale local copy. The start writes the marker (0640, one WARNING) ONLY when the database proves it is the real root: of the newest live `media_files` and `user_guide_files` rows (5 of each kind, older than 15 minutes: a row is committed before its file is moved into place, and a copy to a share takes minutes) at least one file is on disk at its path and more are there than are not (a deploy that stopped an upload mid-copy leaves one row without its file and does not block the adoption). An empty or stale folder has none of them and never proves. Data without proving rows, a folder that holds few of those files, and no rows at all are refused, with the line telling what to do. Rows that are ALL archived count as no rows (only live rows are sampled): such an install needs `init-media-root --force` after you checked the folder. `media_tools check-media-root --prove` runs the proof alone and writes nothing; `release.sh deploy` runs it with the target image before switching when the probe found files without the marker, and a refused proof stops the deploy.
- No marker and nothing but `_tmp` / `lost+found` / hidden names: refused.
- A directory that cannot be read (permissions, a stale network share) is refused with the errno name.

Which command writes the marker (only these two ever do):

- a service start (api, media worker; the api image runs `media_tools check-media-root --if-production --adopt` before uvicorn): adoption as above, only with the database's proof;
- `init-media-root`, run by a person for a NEW install, after the directory or share is mounted: `docker compose run --rm api python -m app.backend.cli.media_tools init-media-root`. It refuses (exit 3) when the database holds media rows and the newest are not on disk under the directory (mount the share first); `--force` writes it anyway, after you checked that this really is the media root. A new install (no rows) is allowed, empty folder or not.

`media_tools check-media-root` alone is read-only (exit 0 or 3). In production the maintenance commands that work on the media directory (`cleanup-legacy-thumbnails`, `reconcile-posters`, `reconcile-storyboards`, `probe-missing`, `expire-uploads`) run the same read-only check and refuse on a missing or unmarked root; they never adopt. `restore_reconcile --apply` refuses while the marker is missing (BACKUPS.md). A missing marker is a strong sign of an unmounted share, not proof: the marker can also be lost with the files, which is why the cross-check with the rows exists.

**The marker on the mount point itself.** If the share is not mounted and someone (a mistaken `init-media-root --force`, a service running as the mount directory's owner) writes the marker into the empty mount point directory, that local directory looks real for good, and the app would write uploads into it; when the share is mounted later the marker is hidden under the mount, and the files written meanwhile are on the local disk. Protect the mount point before mounting: `chattr +i /path/to/media_root` (as root, on the empty mount point directory, then mount the share on it). It needs a filesystem that supports the immutable flag (ext4, xfs, btrfs; `chattr` fails on others, tmpfs and many network filesystems included, and then the mount point must sit on a local ext4 or xfs directory). An immutable directory cannot be written to or filled while nothing is mounted on it (the mounted share is a different directory and is not affected), so neither the app nor a mistaken init can write into the unmounted directory. Undo with `chattr -i` when you need to change the mount point itself.

`deploy/release.sh deploy` and `rollback` probe the same rule before changing anything, from inside a container of the target release as `MEDIA_UID` with the real mount (the host user may not be able to read a share: `root_squash`, a group-only 0750 root): `ok   media root <dir>`. The probe has a timeout (`RELEASE_MEDIA_PROBE_SECONDS`, 60; `timeout -k 10`, and the named probe container is removed by `docker rm -f` when it did not end), uses only `sh` and coreutils, and so works with an older image on a rollback. On a rollback the database proof is skipped (an older image has no `--prove`) and the hint says how to create the marker without `init-media-root`; compose's own message is shown when the probe cannot run (it may name another missing bind source such as `JWT_KEYS_DIR` or `PKI_DIR`). An older image does not check the root at its own restarts afterwards (the check belongs to the release that brought it).

What the pipeline needs from the filesystem:

| Need | Why |
|------|-----|
| POSIX rename on the same filesystem | uploads are moved from `MEDIA_ROOT/_tmp` into place; posters are written as `.tmp-xxxx` then renamed, storyboards as a `.tmp-` directory renamed into place |
| Readable by the nginx worker user | nginx serves originals with `alias`; imgproxy reads originals and posters |
| Writable by `MEDIA_UID:MEDIA_GID` | the API writes uploads, the worker writes `MEDIA_ROOT/_derived/posters/` and `MEDIA_ROOT/_derived/storyboards/` |
| Reasonable read latency | imgproxy reads the whole original on a cache miss; the nginx cache keeps that to once per thumbnail |

Notes for network shares:

- NFS: mount with `hard,intr` (or `hard` on modern kernels); keep the nginx cache on local disk, never on the share.
- SMB/CIFS: mount with `uid=MEDIA_UID,gid=MEDIA_GID,file_mode=0644,dir_mode=0755` so the containers and nginx agree on ownership. Rename is atomic on CIFS.
- Object storage (S3 and similar) is not a filesystem. Mount it with rclone or s3fs on the host if it must be used; native S3 support (imgproxy can read `s3://` sources, the API and nginx cannot yet) is a separate change.

Ownership: run `id -u <owner>` and `id -g <owner>` of `MEDIA_ROOT` and put the numbers in `MEDIA_UID` / `MEDIA_GID`. The containers run as that user. nginx only reads, so it needs group or world read (`chmod -R g+rX` or `o+rX`). The uid does not need an account inside the image: the image sets `USER`, `LOGNAME` and `HOME` so libraries that look up the current user keep working.

User guide files (`MEDIA_ROOT/_guides/<guide_id>/<file_id>/`) are written 0640 in 0750 folders: nginx reads them through the group only, so the nginx user must be a member of `MEDIA_GID` (world read, `o+rX`, is not enough there). A share mounted with a fixed `file_mode` / `dir_mode` keeps its own modes.

## Host nginx

Install the four files on the host:

```bash
sudo cp nginx-http.conf /etc/nginx/conf.d/00-watch-web-http.conf     # cache zone, upstreams (http context)
sudo mkdir -p /etc/nginx/snippets
sudo cp nginx-app.conf /etc/nginx/snippets/watch-web-app.conf         # locations (server context)
sudo cp nginx-proxy.conf /etc/nginx/snippets/watch-web-proxy.conf     # API proxy headers, certificate headers
sudo cp nginx.conf /etc/nginx/sites-available/watch_web               # server blocks: 80 -> 443, TLS + client certificates
sudo ln -s /etc/nginx/sites-available/watch_web /etc/nginx/sites-enabled/
sudo mkdir -p /var/www/nginx_uploads /var/cache/nginx/thumbs /var/cache/nginx/stream_auth /var/cache/nginx/media_image_auth
sudo chown www-data:www-data /var/www/nginx_uploads /var/cache/nginx/thumbs /var/cache/nginx/stream_auth /var/cache/nginx/media_image_auth
sudo chmod 755 /var/cache/nginx      # the workers (www-data) reach thumbs/, stream_auth/ and media_image_auth/ through it; at 0700 every thumbnail answers 200 with 0 bytes
sudo nginx -t && sudo systemctl reload nginx
```

Edit before reloading:

| In file | Line | Set to |
|---------|------|--------|
| nginx-app.conf | `alias /var/www/radio_monitoring/uploads/;` | `MEDIA_ROOT` with a trailing slash |
| nginx-app.conf | `root /var/www/radio_monitoring/uploads;` (stream location) | `MEDIA_ROOT` without a trailing slash: the same directory as the alias, or every seek of a player asks the API twice |
| nginx-app.conf | `client_body_temp_path /var/www/nginx_uploads 1 2;` | `NGINX_UPLOAD_TEMP` |
| nginx.conf | `server_name` (both servers) | your domain |
| nginx.conf | `ssl_certificate` / `ssl_certificate_key` | the server certificate (with its chain) and key: Let's Encrypt's `fullchain.pem` / `privkey.pem` for your name (PKI.md, section 2) |
| nginx.conf | `ssl_client_certificate` / `ssl_crl` | `PKI_DIR/ca/nginx-client-cas.pem` (the client CA, plus the existing root while old certificates live) and `PKI_DIR/crl/nginx.crl` (published by the API) (PKI.md, sections 3, 4 and 6) |
| nginx.conf | `root /var/www/watch_web_client;` in `location /` | the web client build (`index.html` and assets) |
| nginx-http.conf | `server 127.0.0.1:8000;` / `server 127.0.0.1:8080;` | `API_PORT` / `IMGPROXY_PORT` |
| nginx-http.conf | `proxy_cache_path /var/cache/nginx/thumbs ... max_size=20g` | local disk, sized for the box |
| nginx-http.conf | `proxy_cache_path /var/cache/nginx/stream_auth ... max_size=100m` | small as it is: one entry per token and video, kept 30 s (API.md, "Video and audio in a player") |
| nginx-http.conf | `proxy_cache_path /var/cache/nginx/media_image_auth ... max_size=100m` | small as it is: one entry per URI, kept 30 s ("Public media images" below) |
| nginx-app.conf | `client_max_body_size 65m;` in the `/api/v1/media/uploads` location | above `storage.upload.max_chunk_bytes`, never equal: the API answers an oversized chunk itself (`upload_chunk_too_large`) |
| nginx-app.conf | `client_max_body_size 11G;` (server level) | above `storage.max_file_size_gb`, never equal: the API answers an oversized file itself (`media_file_too_large`) |

The API container mounts `NGINX_UPLOAD_TEMP` at the same path, so the temp file nginx names in `X-File-Name` is the file the API moves. The directory must be writable by nginx and readable by `MEDIA_UID`; the simplest arrangement is `MEDIA_UID` = the nginx worker user (`www-data`). With PKI that is why nothing secret is owned by `MEDIA_UID`: `PKI_DIR/issued/` (the packages) belongs to root and the group `PKI_SOCKET_GID`, which only the api container joins (PKI.md, section 3).

If another nginx or a load balancer sits in front of this host, keep this server block as is and pass TLS through to it (TCP, no TLS termination in front): this nginx must see the client certificate. The cache and the internal locations must live on the nginx that can read `MEDIA_ROOT`.

### Public media images

`/media-images/` (thumbnails and previews in list responses, share links, storyboard sheets) is served by nginx from
imgproxy and its `thumbs` cache, without a token: the signed, expiring URL is the capability. A link stops with its
media (owner, 2026-12-15): the URL carries the media id as its first signed option (`cb:<media_id>`), nginx reads it
(the `map $request_uri $media_image_id` in nginx-http.conf) and asks the API with `auth_request` whether that media is
live (`GET /internal/media-images/{media_id}` through the internal location `/_media_image_auth`, the URI in the
header `X-Media-Image-Uri`, no location a client reaches claims the path). The API checks the URI's signature first,
without the database: a forged URI answers 404 like a gone media and never reaches imgproxy, so nobody learns which
media ids are live without holding a link. The answer (204, or 404 for a forged URI or an archived or unknown media)
is kept 30 s per URI in the cache zone `media_image_auth`: one API request per URI per 30 s, an archive stops every link of the media within
about 30 s (also a render already in the `thumbs` cache: the check runs in the access phase, before the cache is
read), a restore lets unexpired links work again within about 30 s. A refused link answers nginx's 404; a URI of
another shape answers 404 without asking anyone; the API not reachable answers 500. Who handed the link out and
whether they still may is not checked: a link lives until it expires. Checked live (nginx 1.27.5, imgproxy 3.31.4,
2026-12-16). The zone and the map live in `nginx-http.conf`: install it together with `nginx-app.conf`, create
`/var/cache/nginx/media_image_auth` (above), `nginx -t`, reload.

nginx answers some requests itself, in its own format: no or an invalid client certificate, a body above its limits, the API not reachable or too slow, a file it cannot serve. Those are the infrastructure's errors; clients handle them by status (API.md, "Errors"). Every response carries `X-Request-ID` (nginx's `$request_id`): the access log `/var/log/nginx/watch_web.access.log` (format `watch_web` in nginx-http.conf; rotated with the other `/var/log/nginx/*.log` by the distribution's logrotate) records it, the API logs it on every line of the request and returns it as the `error_id` of a 500. `grep <id>` in both logs (`docker compose logs api`) finds both sides of a request.

### Web client and other clients

- The web client is served by this server block at `/` (`location /` in `nginx.conf`, its `root` is deployment configuration); `nginx-app.conf` claims only the paths the API publishes (`/api/`, the OpenAPI document and viewers of each version included, `/problems`, `/health`). Same origin, so the API sends no CORS headers and needs none.
- Integrations that call the API from their servers (another system's backend, scripts) need no CORS either: they connect with a client certificate issued by the CA in `ssl_client_certificate`, like users.
- A browser application on another origin is the only case for CORS. Add it at this nginx, not in the API, so nginx's own responses (413, 502, 504) carry the headers too: an allowlist `map $http_origin $cors_origin` in the http context, `add_header Access-Control-Allow-Origin $cors_origin always`, `Access-Control-Allow-Credentials true` (the browser must present the client certificate), `Access-Control-Expose-Headers` for `Location, Retry-After, Upload-Offset, Upload-Length, Upload-Expires, X-Thumbnail-Status, Content-Disposition, Accept-Post, WWW-Authenticate, X-Request-ID`, and `Vary: Origin`. Browsers send the CORS preflight (`OPTIONS`) without a client certificate, which `ssl_verify_client on` refuses: such an origin needs `ssl_verify_client optional` with the certificate enforced per location for everything but `OPTIONS`. Design it with the first concrete integration.

### Client certificates (mTLS)

nginx is the control point for user certificates. `ssl_verify_client on` makes every request (API, thumbnails, `/api/v1/docs`) present a certificate issued by `ssl_client_certificate`, inside its validity period and not on `ssl_crl`; anything else gets an nginx 400 page ("No required SSL certificate was sent" / "The SSL certificate error") and never reaches the API. Port 80 only redirects to 443.

- The API binds `127.0.0.1` (`MYSETTINGS_SERVER__HOST`, set by `docker-compose.yml`). With host networking `0.0.0.0` would publish the port: a client reaching it directly could send `X-SSL-Client-*` headers nginx never checked and log in with public certificate data. uvicorn trusts `X-Forwarded-For` only from `FORWARDED_ALLOW_IPS` (default `127.0.0.1`, where host nginx connects from; the image no longer passes `*`), and `nginx-proxy.conf` sets `X-Forwarded-For $remote_addr` (replaces what the client sent), so `request.client.host` is the real peer and a forged header is not believed.
- The API sees the certificate only through four headers nginx sets in `nginx-proxy.conf`: `X-SSL-Client-Verify`, `-DN`, `-Serial`, `-Fingerprint`. `POST /auth/login` maps them to a user. nginx replaces any header of these names the client sends, but only in locations that include the snippet: every location with `proxy_pass http://watch_web_api` must include it (`tests/infra/test_nginx_conf.py` fails otherwise).
- Certificates are issued, listed and revoked in the application (PKI.md). Revoking one through the API ends its sessions at once and publishes a new CRL; `deploy/systemd/watch-web-crl.path` reloads nginx when the file changes, and nginx refuses the certificate from then on. A resumed TLS session is not checked again, for at most `ssl_session_timeout` (10 minutes). The CRL is signed again every day (`watch-web-crl-refresh.timer`) and is valid 7 days: a CRL past its `nextUpdate` makes nginx refuse every certificate of its CA (`/health` turns `degraded` 2 days before).
- `ssl_verify_depth 1`: a user certificate is signed directly by a CA of the bundle; there are no intermediates.
- Servers run with `MYSETTINGS_APP__ENVIRONMENT=production` (the Docker image sets it; `app/config.toml` says `development`, so a venv run must set it). The API refuses to start in production without a usable token keyring (`JWT_KEYS_DIR`, "Token keys" below). In `development` the login takes the certificate fields from a JSON body without any check.
- Excel reports: the rows are read into memory, then the workbook is written as a stream (XlsxWriter `constant_memory`) into a temporary file in a directory of the report under `TMPDIR` (the container's `/tmp` unless set; removed when the report is done or fails); only the zipped result is held in memory (about 2 MB for 20000 `all_fields` rows; the same build with every cell in memory would peak at about 120 MB), and the build runs in a worker thread, off the event loop. End to end, database load included, 19 500 rows took 9 s on the test server with the earlier 17-column layout and the earlier writer, about 0.45 ms per band row. The workbook build alone of the 24-column `all_fields` layout is about 0.19 ms per row, 20000 rows in 3.85 s in-process (measured 2026-11-28, best of 3, on the development machine); the `rc_freq_part` / `video_freq_part` build about 0.08 ms per row, 20000 rows in 1.5 s. `MYSETTINGS_REPORTS__MAX_ROWS` (default 20000) limits the band rows of one `POST /observations/report`; a larger result answers `422 report_too_large`. A 20000-row `all_fields` export needs about 50 MB of `TMPDIR` while it runs (the row file plus the sheet file XlsxWriter's packager writes before zipping; 52 MB measured 2026-11-28). Raise it only together with the memory of the api container (the rows) and the room in `TMPDIR`. The finished workbook is written to `<MEDIA_ROOT>/_tmp/reports/report_<id>.xlsx` (`storage.temp_path`; the folder 0700, the file 0600), streamed and removed with the answer; a worker killed in the middle leaves its file, which the media worker removes once it is older than an hour (every sweep interval; `docker compose exec api python -m app.backend.cli.media_tools sweep-report-temp [--max-age-hours N]` does the same by hand). It needs room for one workbook per running report (the zipped result).
- The first administrator on a server: `init_user` without a certificate, then `python -m app.backend.cli.pki issue` for them (PKI.md, "The first administrator"). `MYSETTINGS_ADMIN__PKI_CERTIFICATE_CN` / `_SERIAL` / `_FINGERPRINT` only serve the development seed; credentials generated on first start have no private key anyone can install.
- `/health` is limited to loopback in production (`MYSETTINGS_HEALTH__ENABLE_HOST_CHECK` defaults to on there): run the check on the host (`curl --resolve <name>:443:127.0.0.1 --cert-type P12 --cert user.p12:'<password>' https://<name>/health`); from another machine it answers 403.
- Check: the same `curl` answers on the host; without `--cert` it gets 400 (PKI.md, section 7).

## MariaDB on the host

The containers connect to `MYSETTINGS_DATABASE__HOST=127.0.0.1` over the host network, so MariaDB only needs to listen on TCP `127.0.0.1:3306` (the default) and the application user needs `'radio_user'@'127.0.0.1'` or `'radio_user'@'localhost'` grants over TCP. A socket-only MariaDB (`skip-networking`) does not work from a container.

MariaDB 11.6 or newer is the only supported database server: its snapshot isolation (`innodb_snapshot_isolation`) is what the row locks of the routes are written for. Every process that connects (api, `migrate`, media worker, `audit-purge`, `cli/schema_check`) reads `SELECT VERSION()` at its start and refuses another server (MySQL, older MariaDB) with one `SCHEMA CHECK FAILED (<role>)` line and exit 3. SQLite (tests, development) is allowed.

Two server settings to decide before production (the application does not set either):

- `innodb_buffer_pool_size`. The test server of the load tests ran MariaDB with the default 128 MB and 349,000
  observations; it served those tests, but that is a test figure, not a production recommendation, and no other size
  has been measured with this application. Set it from the host's memory and the size of the database (the data and
  indexes that are read often should fit), leaving room for the api workers, the media worker, imgproxy, ffmpeg and
  nginx when they share the host; then watch the hit rate of the pool and resize it.
- `max_connections` (default 151) against the application's pools: every api worker and the media worker open up to
  `MYSETTINGS_DATABASE__POOL_SIZE + MYSETTINGS_DATABASE__MAX_OVERFLOW` connections (10 + 10 by default), the event
  hub up to two more (1 + 1) per api worker, and the read of the audit settings one more in every process that writes
  audit rows (each api worker, the media worker). With `MYSETTINGS_SERVER__WORKERS` api workers the total must stay under
  `max_connections`; the pool settings are the way to lower it.

### Upgrading MariaDB (runbook)

Tried on the test server on 2026-12-15 (Ubuntu packages, 11.8.6 reinstalled: no newer package was offered, so
every step ran but the version did not change; the services were down about 1 minute). The target is MariaDB 11.6 or newer (the start
refuses anything older, above). The application is down for the length of the upgrade: pick a quiet hour.

1. Back up and check the backup: `docker compose run --rm db-backup create --label pre-upgrade`, then
   `docker compose run --rm db-backup verify latest --deep` (BACKUPS.md). Copy it off the host if the copy service
   is not scheduled. Note the current server version: `mariadb -e "SELECT VERSION()"`.
2. Stop the services that connect: `docker compose stop api media-worker` (`pki-signer` has no database).
   Stop the backup timer meanwhile (`systemctl stop watch-web-db-backup.timer`) so no dump starts against a server
   being upgraded.
3. Upgrade the MariaDB packages with the host's package manager. Within one series install the new packages and
   let the service restart; for a change of series read MariaDB's upgrade notes for it first (changed defaults,
   `innodb_snapshot_isolation` among them).
4. Run `mariadb-upgrade` as the administrative account (`sudo mariadb-upgrade` where root logs in through the Unix
   socket, as on Ubuntu; otherwise `mariadb-upgrade -u root -p`): it checks the tables and updates the system
   tables. "Already upgraded" is fine (`--force` runs it anyway). Restart the service once more if the packages did
   not (`systemctl show mariadb -p ActiveEnterTimestamp` tells).
5. Check with the backup edge suite (E2, `tests/backups/test_backup_mariadb.py`, throwaway database
   `radio_monitoring_edge`; the live data is not touched). `tests/` is in the release files but pytest is not in the
   image: run it in a throwaway container of the release image with `requirements-dev.txt` installed there, from the
   project directory as root:

   ```bash
   docker run --rm --network host --user root --env-file .env -e WW_TEST_MARIADB=1 \
     -v "$PWD":/srv/check:ro --entrypoint sh "watch-web:$(grep '^WATCH_WEB_TAG=' .env | cut -d= -f2)" -c \
     'cp -r /srv/check /tmp/check && cd /tmp/check && pip install -q -r requirements-dev.txt &&
      python -m pytest -p no:cacheprovider tests/backups/test_backup_mariadb.py --tb=short -q'
   ```

   (`MYSETTINGS_DATABASE__HOST` of `.env` must reach the server from the host network; `--tb=short` so a failure
   never prints a password; optionally `-e WW_TEST_DATADIR=<datadir>` with the datadir mounted read-only). Every
   test must pass; on 2026-12-15: 20 passed, 3 skipped (the datadir checks), in about a minute.
6. Start: `docker compose start api media-worker`, `systemctl start watch-web-db-backup.timer`. The start reads
   the server version first (`SCHEMA CHECK FAILED (<role>)`, exit 3 when it is refused), then the schema, which a
   server upgrade does not change.
7. Verify: `/health` is `ok` (run on the host, "Host nginx"), `docker compose logs api media-worker` show no
   error, `db-backup create` and `verify latest --deep` accept a new backup, one login and one list work in the
   web client.

If step 4 or 5 fails and the data is damaged, restore the backup of step 1 with the tool (BACKUPS.md, "Restore
(rollback)"); never edit the data by hand.

## Database backups

`docker-compose.backup.yml` adds the `db-backup` tool service (`mariadb-dump` in the `watch-web` image, run by `deploy/systemd/watch-web-db-backup.timer`) and mounts `BACKUP_DIR` read-only into the api; `docker-compose.backup-copy.yml` adds an off-host copy on a mounted share. Setup, the restore runbook and what a rollback does not bring back: `BACKUPS.md`. The database user needs `ALL` on `` `radio\_monitoring\_%`.* `` (staging and kept schemas) and `PROCESS`.

## Audit retention

Audit rows are kept until the retention of their category removes them. Nothing removes one unless this is set up,
and no route of the API ever does: the only delete of audit rows is the `audit-purge` tool service
(`docker-compose.audit.yml`, `python -m app.backend.cli.audit`), run by hand or by
`deploy/systemd/watch-web-audit-retention.timer`.

What it does. The retention of a category is data: `PATCH /api/v1/audit-logs/settings` sets `retention_days` per
category (the system permission `audit.manage`; null keeps the rows). Every night `retention` removes, for every
category with a retention, the rows older than that. `purge` removes the rows of one category older than a number of
days, by hand. Neither goes below `MYSETTINGS_AUDIT__MIN_PURGE_AGE_DAYS` (180 by default, one value for every
category; the settings route refuses a lower `retention_days` with `422 audit_purge_too_recent`, and the tool refuses
a purge or a stored retention below it, exit 3). Before a row is removed it is written to an archive folder, and the
removal is recorded in the log itself by an `audit.purge` row (category `audit`: the category, the cutoff, the first
and last id, the count, the archive name and the sha256 of its file). `audit.purge` rows are never removed.

Setup, once:

```bash
sudo useradd --system --no-create-home --shell /usr/sbin/nologin watch-web-audit
sudo install -d -m 0700 -o watch-web-audit -g watch-web-audit /srv/watch_web/audit-archive
id -u watch-web-audit; getent group watch-web-audit     # AUDIT_UID, AUDIT_GID
```

In `.env`: add `docker-compose.audit.yml` to `COMPOSE_FILE` and set `AUDIT_ARCHIVE_DIR`, `AUDIT_UID`, `AUDIT_GID`
(.env.example). The archive directory lies outside the project directory, belongs to a user and group of its own
(never `MEDIA_UID` / `MEDIA_GID`, often the nginx user; never the ids of the backups, the PKI or the token keyring)
and is mounted into `audit-purge` only: the api neither reads the removed rows nor can it write or remove an
archive. `deploy/release.sh` refuses, before any change, a half-set configuration, a missing directory, one inside
the project directory, root and ids shared with another service. Compose never creates the directory. The tool
itself refuses to purge as root.

```bash
docker compose run --rm audit-purge retention --dry-run      # what the nightly run would remove, per category
docker compose run --rm audit-purge retention                # remove it now
docker compose run --rm audit-purge purge --category reads --older-than-days 365 [--dry-run]
docker compose run --rm audit-purge list [--json]            # the archive folders
docker compose run --rm audit-purge verify <archive>         # the file is the one its manifest describes
```

Exit codes: 0 done, 1 failed (`verify`: mismatch), 2 the archive directory is not set, 3 refused (too recent, another
purge running, run as root; `retention` also when a category's stored retention is below the minimum: that category
is skipped, the others run, and the unit shows as failed until the retention or the minimum is corrected).

The timer (systemd 243 or newer, for `ExecCondition`):

```bash
sudo cp deploy/systemd/watch-web-audit-retention.{service,timer} /etc/systemd/system/
sudoedit /etc/systemd/system/watch-web-audit-retention.service     # WorkingDirectory
sudo systemctl daemon-reload
sudo systemctl enable --now watch-web-audit-retention.timer
```

It runs at 04:15, after the database backup of the night (03:15), so that backup still holds the rows; the unit is
ordered after `time-sync.target` (the age of a row is counted from the clock; see "Token keys" for the wait service
and its timeout) and is skipped where the image has no tool (after a rollback to an older release). Anything else
that keeps the tool from starting fails the unit (`systemctl --failed`, `journalctl -u watch-web-audit-retention`): a
compose file that cannot be read, a missing `AUDIT_UID` / `AUDIT_GID` / `AUDIT_ARCHIVE_DIR`, a missing image or
directory. So does a database that is not at the schema of the tool's release (`SCHEMA CHECK FAILED (audit-purge)`,
exit 3: after a rollback by tag the database stays at the newer schema, and the tool removes nothing until the
release that migrated it runs again, because its archive would leave out columns it does not know).

An archive is one folder, `<YYYYMMDDTHHMMSSZ>-<category>` (a second one of the same second ends in `-2`), 0700, with
two files, 0600:

- `rows.jsonl.gz`: one JSON object per removed row, every column as stored, in id order;
- `manifest.json`: category, cutoff, row count, first and last id, the sha256 and size of the rows file, the
  migration revision of the database.

A folder named `.tmp-...` is what a killed run left before its archive was complete: nothing was removed for it, and
it can be deleted. How a purge runs: the rows are read and the archive completed and flushed first; then the rows are
deleted by id in batches (`MYSETTINGS_AUDIT__PURGE_BATCH_SIZE`), each its own transaction, the `audit.purge` row in
the transaction of the first batch; every later batch moves the row's count and last id on, so the row always says
what is gone and never names a row that is still stored. A run killed between batches leaves rows that are already
in a finished archive (its `audit.purge` row then counts fewer rows than its manifest); the next run archives what
is left again (a second folder, a second `audit.purge` row), so a row can be in two archives, never in none. One run takes at most `MYSETTINGS_AUDIT__PURGE_MAX_ROWS` rows per archive and `retention`
repeats until nothing is left; `purge` says how many are left. Only one purge runs at a time (exit 3 for the second).
It is safe while the API runs.

The archives are the only copy of the removed rows once the database backups that still hold them have expired:
copy the directory off the host with the tools that copy the backups, and keep it as long as the rules of the
organisation ask. Nothing in the application reads an archive back; `zcat rows.jsonl.gz` shows the rows. Archives
written before sqlmodel 0.0.47 hold `created_at` without an offset, later ones with `+00:00`; both are UTC. A database
restore keeps purges: rows a purge removed after the backup was taken are removed again (BACKUPS.md).

The purge is checked live by `tests/docker/audit_purge.py` against a throwaway MariaDB 11.8 (its header has the
commands): the retention run while writers insert audit rows (no error 1020 on either side, the archives hold
exactly the removed ids), the lock against a second run, and the restore carry-over on two schemas. Run it after a
change to `services/audit/retention.py`, `services/audit/archive.py` or the audit part of
`services/backups/carry_over.py`; the SQLite tests cannot race.

## Token keys

The API signs its tokens (JWS `EdDSA`, Ed25519) with the keys of a keyring on the host: `JWT_KEYS_DIR`, a directory
of its own, mounted read-only into the api container only (`docker-compose.yml`). The api reads it as a member of
the group `JWT_KEYS_GID` (`group_add`), never through `MEDIA_GID`: the api runs as `MEDIA_UID`, often the nginx user,
so files of that user or group would be readable by host nginx. Nothing else mounts it; it is kept apart from the
PKI (never inside `PKI_DIR`, never the signer's socket group). The api refuses to start in production without a
keyring it can use, and `deploy/release.sh deploy` checks it first (`ok   token keys: <dir>`).

The directory holds `keyring.json` (the list of keys and their times), `<kid>.key` (the private key, for the active
and the pending key), `<kid>.pub` (the public key of a retired key, which still verifies tokens until `prune`
removes it) and `.lock` (the lock the tool takes while it changes the keyring; empty, kept).

The tool is `python -m app.backend.cli.jwt_keys` in the one-off service `jwt-keys` (profile `tools`): no network,
no database, no `.env` (it gets `JWT_KEYS_DIR` only), user `JWT_KEYS_UID:JWT_KEYS_GID`, the directory read-write.

Setup, once per server:

```bash
sudo groupadd --system watch-web-jwt
sudo useradd --system --gid watch-web-jwt --no-create-home --shell /usr/sbin/nologin watch-web-jwt
sudo install -d -m 0750 -o watch-web-jwt -g watch-web-jwt /srv/watch_web/jwt   # a directory of its own (below)
# .env:
#   JWT_KEYS_DIR=/srv/watch_web/jwt
#   JWT_KEYS_UID=<id -u watch-web-jwt>
#   JWT_KEYS_GID=<getent group watch-web-jwt | cut -d: -f3>
docker compose run --rm jwt-keys init       # one active key: keyring.json, <kid>.key (0640)
docker compose run --rm jwt-keys status     # active=, pending=, key= lines; never key material
# the api's view (its user, group and read-only mount): exit 0 means the api can use the keyring
docker compose run --rm --no-deps -T --entrypoint python api -m app.backend.cli.jwt_keys check
```

The first time, on a server still running a release without the tool, run all three from the new release:
`WATCH_WEB_TAG=<new tag> docker compose run --rm jwt-keys init`, the same for `status`, and
`WATCH_WEB_TAG=<new tag> docker compose run --rm --no-deps -T --entrypoint python api -m app.backend.cli.jwt_keys check`
("Upgrading to token keys" below).
`docker compose run --rm jwt-keys check` runs as the owner: it finds a missing or broken keyring, but a file of
another group or mode 0600 passes it and fails the api; the api-side command above is the one `release.sh` runs.

Create the directory before `init`: compose never creates it (`create_host_path: false`), so `up`, `run` and
`release.sh` refuse while it is missing (`bind source path does not exist`; `release.sh`: `the token keyring
directory JWT_KEYS_DIR=... does not exist`). A directory Docker created would belong to root (0755) and the tool
could not write there. `docker compose` stops while `JWT_KEYS_DIR`, `JWT_KEYS_UID` or `JWT_KEYS_GID` is missing from
`.env` (`set JWT_KEYS_DIR in .env (see DEPLOYMENT.md)`), and `release.sh` names the missing line before it runs
anything.

Rules:

- Place and ids: a directory of its own, outside the project directory, `MEDIA_ROOT`, `NGINX_UPLOAD_TEMP`,
  `BACKUP_DIR` and `PKI_DIR`; a user and a group of their own. `release.sh` refuses a `JWT_KEYS_UID` or
  `JWT_KEYS_GID` that is not a number or is 0, `JWT_KEYS_UID` equal to `MEDIA_UID`, `BACKUP_UID` or `PKI_SIGNER_UID`,
  and `JWT_KEYS_GID` equal to `MEDIA_GID`, `PKI_SOCKET_GID` or `BACKUP_GID` (the group reads the keys: the nginx
  user, the signer or the backup tool would). Ids compare as numbers (`033` is `33`); `MEDIA_UID` / `MEDIA_GID`
  unset count as compose's default, 10001.
- Modes: the directory 0750, the files 0640, owner `JWT_KEYS_UID`, group `JWT_KEYS_GID`; the group may read, never
  write, other users get nothing. The tool writes every file that way; never `chmod` or `chown` them by hand. The
  api refuses a directory or file writable by its group or open to other users (`jwt_keys: ... writable by its
  group or open to other users`). A narrower mode (0700, 0600) or another group passes that check, but the api reads
  as a member of `JWT_KEYS_GID`, not as the owner: it cannot read the file and refuses to start as well (`cannot
  read ...`).
- Run the tool only as the keyring's owner, through the `jwt-keys` service. `init`, `rotate` and `prune` refuse
  uid 0 in the container: `docker compose run --user 0`, root in a rootless Docker and a user-namespace remapped
  root are refused alike.
- The directory holds the keyring and nothing else. Back it up and restore it as a whole, with owners and modes
  (`sudo tar -C /srv/watch_web -cpf jwt-keys.tar jwt`, back with `sudo tar -C /srv/watch_web -xpf jwt-keys.tar`):
  `keyring.json` and the key files belong together. The keys are not in the database or its backups, and a database
  restore does not touch them. A restored older copy is valid; tokens signed with a key made after the copy answer
  401 and their users sign in again.
- The clock must not step back more than 5 minutes after a rotation: a keyring whose times lie more than 5 minutes
  ahead of the clock is refused, so a new process (an api start, the tool) refuses until the clock catches up;
  running workers keep the keyring they have. Keep the clock synchronised (NTP). Both units are ordered after
  `time-sync.target` without pulling it in; it means a synchronised clock only where a wait service is enabled
  (below), otherwise it is reached at once.
- `prune` removes keys retired 7 days ago or more. Keep that age above `MYSETTINGS_SECURITY__ACCESS_TOKEN_EXPIRE_MINUTES`
  and `MYSETTINGS_SECURITY__SESSION_IDLE_TIMEOUT_MINUTES` (the lifetimes of the access and the refresh token): a token
  signed before a rotation must expire before its key is removed. With the defaults (30 minutes each) the margin is
  wide; `prune --retired-days D` takes another age.

Rotation: `deploy/systemd/watch-web-jwt-rotate.timer` runs `rotate` and then `prune` once a month,
`watch-web-jwt-prune.timer` runs `prune` every day (a key retired by the rotation is gone a week later; when both
catch up after the server was off, prune waits for the rotation, `After=`; a command that meets another one changing
the keyring waits up to 10 s for it before it refuses with `keyring is being changed`). `rotate`
adds a new key that only verifies, waits until every api worker has read it (15 s), then makes it the signing key;
the old key stays as a public key, so tokens signed before go on working until they expire. Signed-in users notice
nothing. Both units run only where the image has the tool (`ExecCondition`): after a rollback to a release without
it they are skipped, never failed. `/health` turns `degraded` (`token_keys.rotation_overdue`) when the signing key is
older than `MYSETTINGS_SECURITY__TOKEN_KEY_ROTATION_DAYS` (30) plus 7 days: the timer stopped, or skipped because it
could not start the tool (`journalctl -u watch-web-jwt-rotate`). Install (systemd 243 or newer, for `ExecCondition`):

```bash
sudo cp deploy/systemd/watch-web-jwt-rotate.{service,timer} deploy/systemd/watch-web-jwt-prune.{service,timer} /etc/systemd/system/
sudoedit /etc/systemd/system/watch-web-jwt-rotate.service /etc/systemd/system/watch-web-jwt-prune.service  # WorkingDirectory
sudo systemctl daemon-reload
sudo systemctl enable --now watch-web-jwt-rotate.timer watch-web-jwt-prune.timer
systemctl list-timers 'watch-web-jwt-*'
```

Waiting for the clock after a boot (a timer catching up with the clock still ahead would store key times from the
future): enable a wait service only with a reachable time source (an NTP server the host can reach; not on an
air-gapped host without one). Every `OnCalendar` timer of the host is ordered after `time-sync.target`, the database
backup and the CRL refresh included, and the wait services wait without a limit: always give the one you enable a
timeout, so a missing source releases the timers after 5 minutes. With systemd-timesyncd:

```bash
sudo mkdir -p /etc/systemd/system/systemd-time-wait-sync.service.d
printf '[Service]\nTimeoutStartSec=5min\n' | sudo tee /etc/systemd/system/systemd-time-wait-sync.service.d/timeout.conf
sudo systemctl daemon-reload
sudo systemctl enable systemd-time-wait-sync.service
```

The drop-in `/etc/systemd/system/systemd-time-wait-sync.service.d/timeout.conf` holds two lines, `[Service]` and
`TimeoutStartSec=5min`. With chrony use its own wait unit (`chrony-wait.service` on most distributions) with the same
drop-in under `/etc/systemd/system/chrony-wait.service.d/timeout.conf`. Without a wait service the timers do not
wait; a clock ahead at boot is then caught only by the 5 minute check above.

Emergency rotation (a key may have leaked): `docker compose run --rm jwt-keys rotate`, then
`docker compose run --rm jwt-keys prune --now`. Tokens signed with the old key answer 401 at once: everyone signs in
again (a client with a certificate logs in by itself). Without `prune --now` a rotation by hand is the ordinary
rotation and logs nobody out. An interrupted `rotate` (Ctrl-C, a reboot) is finished by running `rotate` again.
The pending key an interrupted rotation left keeps its creation time: the resumed `rotate` makes that key the
signing key as it is, so after a long interruption `/health` may turn `rotation_overdue` soon after. If it does, run
`rotate` once more (a fresh key).

Losing the keyring: create the directory again if it is gone (`install -d` above), then
`docker compose run --rm jwt-keys init`. When only `keyring.json` was lost, the api refuses to start and `init`
removes the old key files and creates a new key. Either way every user signs in again; no data is lost.

Upgrading to token keys (the release after the HS256 ones: built from commit 0a114dc or later), in this order:

```bash
# 1. before the new compose files arrive: user, group, directory (as above) and the three lines in .env. The new
#    files stop every compose command without them (the backup timer, the CRL refresh, a restore); the files of
#    the running release ignore them
sudo groupadd --system watch-web-jwt && sudo useradd --system --gid watch-web-jwt --no-create-home --shell /usr/sbin/nologin watch-web-jwt
sudo install -d -m 0750 -o watch-web-jwt -g watch-web-jwt /srv/watch_web/jwt
#    .env: JWT_KEYS_DIR=/srv/watch_web/jwt, JWT_KEYS_UID=..., JWT_KEYS_GID=...
# 2. the release files and the image (RELEASE.md, "Move a release to the server")
tar -xzf /path/to/watch-web-<new tag>-files.tar.gz
deploy/release.sh load /path/to/watch-web-<new tag>.tgz
# 3. the keyring, from the NEW release: .env still names the running one, which has no jwt_keys tool
WATCH_WEB_TAG=<new tag> docker compose run --rm jwt-keys init
WATCH_WEB_TAG=<new tag> docker compose run --rm jwt-keys status
#    the api's view (its user, group and read-only mount): exit 0 means the api can use the keyring
WATCH_WEB_TAG=<new tag> docker compose run --rm --no-deps -T --entrypoint python api -m app.backend.cli.jwt_keys check
# 4. the deploy; its check refuses until the keyring is there
deploy/release.sh deploy <new tag>
# 5. nginx: the login and refresh limits are a zone (nginx-http.conf) and its locations (nginx-app.conf); unpacking
#    installs neither. Back up the installed files, copy both together, carry this server's own values over (the
#    table in "Host nginx": the diff against the backup shows them), then check and reload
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

The backups stay outside `conf.d/` and `snippets/`, so nginx never loads them. When `nginx -t` fails, copy both
backups back: nothing changes before the reload. `--strip-trailing-cr` keeps an installed copy with CRLF line endings
from marking every line. Login and refresh keep their paths, so this step works before or after the deploy. The
limits answer 429 from nginx (API.md "Errors"); the previous release runs behind them unchanged, so a
`release.sh rollback` needs no nginx step. A refusal is the 429 line of the access log (`watch_web` format, upstream
status `-`); the error log shows it only when its level is `warn` or lower, and no change of the host's `error_log`
level is required.

Only this first upgrade needs `WATCH_WEB_TAG=<new tag>` in front of the tool: afterwards `.env` names a release
that has it. Every signed-in user logs in once again after the switch (the tokens of the previous release answer
401). Delete `MYSETTINGS_SECURITY__SECRET_KEY` from
`.env`: no release reads it any more (an HS256 release no longer exists to roll back to); left in place it only
prints one `WARNING: unknown setting security.secret_key is ignored` line at each start.

## Application containers

```bash
cp .env.example .env        # fill: database password, IMGPROXY_KEY/SALT, MEDIA_ROOT, MEDIA_UID/GID, JWT_KEYS_*; PKI (below)
                            # and the release lines WATCH_WEB_TAG, IMGPROXY_IMAGE, IMGPROXY_IMAGE_ID (RELEASE.md)
deploy/release.sh load watch-web-<tag>.tgz    # or deploy/release.sh build on a machine with the source (RELEASE.md)
docker compose run --rm jwt-keys init         # once: the token keyring ("Token keys" above)
# new install only (an empty database): with MEDIA_ROOT created and the share MOUNTED (never created by compose), once:
# the marker that tells the services the share is mounted ("Media storage"); an existing install gets it at its first
# start, when the database proves the folder
docker compose run --rm api python -m app.backend.cli.media_tools init-media-root
docker compose up -d
docker compose ps           # api, media-worker, pki-signer and imgproxy report healthy (RELEASE.md, "Verify")
docker compose logs -f media-worker
```

Releases (build, move to the server, deploy, verify, roll back, restore) follow RELEASE.md: one image
`watch-web:<YYYY.MM.DD>-<sha7>` per commit for every service, named in `.env` by `WATCH_WEB_TAG`, deployed with
`deploy/release.sh`. Compose never builds or pulls it.

Client certificates add the `pki-signer` container and the api's PKI mounts through the override `docker-compose.pki.yml`, enabled in `.env` with `COMPOSE_FILE=docker-compose.yml:docker-compose.pki.yml`, `PKI_DIR` (a host directory outside the project directory, bind-mounted at the same path) `PKI_SIGNER_UID` (the uid that owns `PKI_DIR/private` and runs the signer) and `PKI_SOCKET_GID` (a group of its own for the signer's socket, 0660 in `PKI_DIR/run/`: the signer runs with it and the api container joins it; not `MEDIA_GID`, which host accounts such as the nginx user may share, and they must never reach the signer). Its own environment is `signer.env` (from `signer.env.example`, 0600). Without the override `docker-compose.yml` runs as it is and the API has no PKI. Setup: `PKI.md`; order of the upgrade: "Upgrading to PKI client certificates" below.

Key and salt: `python3 -c "import secrets; print(secrets.token_hex(32))"` twice. The same values go to `IMGPROXY_KEY` / `IMGPROXY_SALT` (imgproxy container) and `MYSETTINGS_STORAGE__IMGPROXY__KEY` / `SALT` (API). Rotating them invalidates every issued public thumbnail URL at once.

Air-gapped hosts: `deploy/release.sh save <tag> <file>` on a connected machine, copy, `deploy/release.sh load <file>` (RELEASE.md, "Move a release to the server"). Nothing is downloaded at runtime. `pki-signer`, `db-backup`, `migrate` and `jwt-keys` run the same `watch-web:<tag>` image and are never pulled (`pull_policy: never`).

Upgrades: `deploy/release.sh deploy <tag>` (RELEASE.md): a pre-upgrade backup, the migration with the new release while the old one serves, the switch of `WATCH_WEB_TAG`, the restart, the wait until healthy; `deploy/release.sh rollback` goes back one release without a restore. The API still migrates at its start too (under the same lock), and every process checks at start that it may run on the database's schema. Upgrading to authorization v2: run the report on a copy first (see "Upgrading to authorization v2" below). Upgrading to PKI client certificates: the order of steps is in "Upgrading to PKI client certificates" below. Upgrading to storyboards with `MYSETTINGS_STORAGE__POSTER__CONCURRENCY=1`: see the upgrade note under "Storyboards" (the worker refuses to start until the concurrency is 2 or storyboards are off).

Upgrading to corps and brigades (migration 027): the API adds `scope_groups.kind` (every existing group becomes a plain group, `group`) and the table `observation_units` on start; nothing else to run. nginx needs no change (the routes live under `/api/`). Observations created before the upgrade have no recorded corps or brigade (none existed). Downgrade: `python -m app.backend.cli.migrations_manager downgrade 026_users_no_hot_columns` drops the column and the table: corps and brigades stay as plain scope groups with their posts, the recorded units are lost.

Base roles away from the home: since 2026-12-10 a home move of a user takes the base role of their type from the old home node to the new one. Users moved before that release kept the base role at an earlier home (and their next move moves nothing). `docker compose exec api python -m app.backend.cli.authz_report --base-roles` (add `--json` for a file) lists every user whose type's base role is not held at their home node: id, username, type, home node (`p:<post id>`, `g:<group id>`, `root`), the role and the nodes where it is held (`nowhere` when at none), `inactive` / `archived` where it applies. It reads the database of the settings, writes nothing and is safe while the API runs; exit code 0 whatever the count. For each listed user decide in the web client (the user's assignments): give the role at the home and remove it at the earlier node, or leave it when it was given there on purpose.

Moving them all (owner 2026-12-18): `docker compose exec api python -m app.backend.cli.base_roles` is a dry run (one line per listed user: id, username, type, home, role, where it is held and what would be done; nothing is written, exit code 0); `... base_roles --apply` fixes them. Per user, in its own transaction under the locks of a home move: the type's base role is given at the home node and removed at the one other node where the user held it (the earlier home); held at two or more other nodes it is given at the home and the others stay (the line carries a note naming them), held nowhere it is only given; a user whose home, type or role changed since the list is skipped with the reason, and so is a user whose home is archived (the assignment API refuses an archived node) or who is gone. A user without a home (the root) is skipped unless `--include-root` is given: the base role would act on every post. Archived and deactivated users are fixed too. Every change is audited as `role_assignment.create` / `role_assignment.delete` with `via` `base_roles` and no acting user, plus a `user.changed` event per user. The end prints `fixed`, `skipped` and `notes`; a second `--apply` finds nothing. Safe while the API runs; an error ends the run after the users done (committed one by one), and the next run continues.

Filling the unit history of old observations: observations created before their post was put into a corps or a brigade have no recorded unit, so `placement=recorded` (the default) leaves them out. After the corps and brigades are set up and the posts placed, run `docker compose exec api python -m app.backend.cli.units fill-history --dry-run` first, then `docker compose exec api python -m app.backend.cli.units fill-history`. Only an observation (archived ones included) with no recorded unit at all gets one row for every unit its post is in at the run, with the observation's own `created_at`; an observation that already has a row (corps only, brigade only, or both) is history and is left as it is, rows that exist are never changed, and posts in no unit are skipped. Run it again after posts are placed later (only observations still without a unit are filled). It is safe while the API runs and idempotent: a second run fills nothing. Work is done per post in chunks of 1000 observations, one transaction each, so a run stopped by a database error keeps the chunks it already committed (they carry no audit row); run the command again and it continues, because it fills only what is still missing. It prints a `--dry-run` notice when nothing is written, one line per unit (`kind id name: observations filled`) and the totals (`observations`, `rows`, `posts in no unit`). A run that wrote anything leaves one audit row (`fill_history`, per-unit counts). Without a container: `venv/bin/python -m app.backend.cli.units fill-history`.

Upgrading to sizes as displayed (vertical phone videos, EXIF-rotated photos): rows stored before keep the stored frame size until probed again. `docker compose exec media-worker python -m app.backend.cli.media_tools probe-missing --all` probes every video and audio file again and re-reads every image size (headers only; `--limit N` per run, default 1000). Video uploads that failed only because they have no video stream become `unsupported` after `media_tools reconcile-posters --retry-failed`: the worker sees the probed metadata and stops trying.

Offloaded uploads (`/api/v1/media/nginx-upload`): nginx keeps the request body in `NGINX_UPLOAD_TEMP` and deletes it when the request ends (`client_body_in_file_only clean`; it waits for the API's answer even when the client leaves, `proxy_ignore_client_abort on`). The API accepts `X-File-Name` only for a regular file inside that directory (`storage.nginx_upload_temp_path`, same path as `client_body_temp_path`), moves it on success and deletes it on every other outcome once the path is checked. A request refused before the handler runs (an expired token, 401) is deleted by nginx. Only a worker that stops in the middle of a request (killed, out of memory, the host goes down) leaves its file, so keep sweeping the directory from cron as a backstop (see "Scheduled cleanup" below): `docker compose exec api python -m app.backend.cli.media_tools sweep-nginx-temp` deletes files older than `storage.nginx_upload_temp_max_age_hours` (24 by default; `--max-age-hours N` overrides it). Keep the age above the longest upload, nginx may still be writing a younger file. A file the command cannot read or delete (permissions) is logged, left in place and counted (`skipped N file(s)` in its output); the sweep goes on with the others.

### Upgrading to authorization v2 (user types, scope groups, role assignments)

Migrations `021_scope_groups` (scope groups, `posts.group_id`), `022_builtin_roles` (`roles.builtin_key`; a custom
role named like a built-in key other than `admin` becomes `<key>_custom`) and `023_authorization_v2` convert every
user: roles, home post and access rows become role assignments (a role at the root or at a post) and a user type;
`admin.true` and `post.access_all` leave the catalog. Look at what the conversion will do on a copy first:

1. Copy the production database, for example:

   ```bash
   mysql -e "CREATE DATABASE radio_monitoring_copy CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci"
   mysqldump --single-transaction --routines --triggers radio_monitoring | mysql radio_monitoring_copy
   ```

2. Upgrade the copy to `022_builtin_roles` with the new code (the report reads a database at 022 only: it refuses an
   earlier revision with exit code 2 and answers `already converted` at 023 or later). From the project root of the
   new version, or in the new image:

   ```bash
   WATCH_WEB_ALEMBIC_URL=mysql+aiomysql://user:password@127.0.0.1:3306/radio_monitoring_copy \
     venv/bin/python -m alembic upgrade 022_builtin_roles
   docker compose run --rm --no-deps -e WATCH_WEB_ALEMBIC_URL=mysql+aiomysql://user:password@127.0.0.1:3306/radio_monitoring_copy \
     api python -m alembic upgrade 022_builtin_roles
   ```

3. Run the report on the copy (read-only: the session refuses writes; `--json` for a file to keep):

   ```bash
   python -m app.backend.cli.authz_report --url mysql+aiomysql://user:password@127.0.0.1:3306/radio_monitoring_copy
   python -m app.backend.cli.authz_report --json --url mysql+aiomysql://user:password@127.0.0.1:3306/radio_monitoring_copy > authz_report.json
   ```

4. Review it. The second line names the administrators after the conversion: the users who will hold the built-in
   `admin` role at the root and are active and not archived (`root_admins` in `--json`), the users the
   last-administrator rule counts. When there are none (for example the legacy administrator role was not the `admin`
   role), a `WARNING` line follows: after the upgrade, archiving or deactivating a user answers 409
   `last_admin_required` and nobody can assign the `admin` role. Recovery after the upgrade: create an administrator
   on the server (a user of type `admin` holding the `admin` role at the root), with the new version (in the image:
   `docker compose run --rm --no-deps api python -m ...`, the certificate in a directory mounted into the container):

   ```bash
   python -m app.backend.cli.init_user /path/to/cert.pem --username <name> --alias "<display name>" --user-type system_administrator
   ```

   Per user: the inferred `type`, the roles, home post and access rows before, the assignments after
   (`role @ root` or `role @ p:<post id>`), `dropped` (permissions that did nothing: the administration permissions of
   a role without `admin.true`, or scoped permissions of a user without any post) and `differences`, what the new
   model cannot express 1:1:
   - `upload_list_follows_manage_any`: the upload list of other users now follows `media.manage_any` at each post;
   - `observation_counters_follow_view`: post counters now need `observation.view` at the post (before `admin.true`
     counted every post);
   - `archived_records_need_archive`: archived posts and users, and archived rows of read-only posts, now need
     `X.archive` where they are;
   - `archived_post_observations_need_post_archive`: archiving observations of an archived post needs `post.archive`
     at the post;
   - `no_permissions`: the user gets no assignment (give them one after the upgrade).

   Then the derived roles: where a role's permissions land on different nodes, the conversion creates
   `<role>_system` (the part at the root), `<role>_posts` (home post and write rows) or `<role>_view` (the `*.view`
   part, for read-only rows), with the part (system, posts, view; in Ukrainian) added to the display name.
5. Deploy as usual (`deploy/release.sh build`, then `deploy/release.sh deploy <tag>`, RELEASE.md; compose builds nothing): the start applies 021 -
   023 and seeding creates the built-in role of every type. Every converted user gets an audit row (`action`
   `migrate`, `resource_type` `user`) with the record the report showed; the upgrade of a database that is converted
   already prints `already converted` and changes nothing.
6. Fix the reported differences through the API: the type of a user (`PATCH /users/{user_id}`, `user_type`), the
   assignments (`/users/{user_id}/assignments`), scope groups for the posts (`/scope-groups`, `group_id` of a post).
7. The web client moves to the new auth fields at the same deploy: `is_admin`, `accessible_post_ids`, `roles` and the
   post-access routes are gone (docs/history/CHANGELOG-to-2026-12.md, "Migration guide for the web client").

Downgrade (with the new code, before the old one starts): `python -m alembic downgrade 020_post_archive`. It undoes
what the migrations 021 - 023 and the seeding of the new version changed, and nothing else. This holds only for a
database that has not reached `043_drop_legacy_tables`: 043 drops `user_roles_v1`, `user_post_access_v1` and the logs
below after copying their rows into `migration.table_drop` audit rows, and its downgrade creates them again empty,
so a downgrade below 043 restores none of the legacy data (use the pre-upgrade backup, BACKUPS.md):

- 023, from the kept tables and its log: `user_roles` and `user_post_access` come back from `user_roles_v1` /
  `user_post_access_v1`, `admin.true`, `post.access_all` and their grants are inserted again with their ids, the
  derived roles, `role_assignments`, `users.user_type` and `authz_v2_migration_log` are dropped.
- 022, from its own log (`builtin_roles_migration_log`): the built-in roles seeding created are deleted with their
  grants (the `admin` role stays: on an upgraded database it existed before, and it gets its texts back), every role
  it renamed to `<key>_custom` gets its old name back (as stored, its case included), the permission texts seeding
  refreshed come back, `media.monitor` is deleted with its grants, then `roles.builtin_key` and the log are dropped.
- 021 deletes `scope_group.*` with their grants and drops `posts.group_id` and `scope_groups`: the groups are lost.

So when nothing was changed through the API, `permissions`, `roles`, `role_permissions`, `users`, `user_roles` and
`user_post_access` come back exactly as they were (same rows, ids and names; checked live on MariaDB 11),
and a later upgrade adds no stray roles. A line in the output names a built-in role kept because a `user_roles` row
refers to it, or a role that keeps `<key>_custom` because another role took the old name.

What was done through the API since the upgrade is not undone, it stays as it is:

- changes to roles and grants (permission sets of legacy roles, renames, archives and restores) and to users (home
  post, deactivation, archive, certificates, new users);
- a legacy role deleted permanently (`DELETE /roles/{role_id}`, an archived role) does not come back, and neither do
  its `user_roles` rows: the delete removed its rows of `user_roles_v1` too, before 043 (the audit row of the delete
  keeps a full copy of them);
- roles created through the API stay, as roles without holders;
- what lived only in the new model is lost with it: assignments, type changes, scope groups. Users created after the
  upgrade have no legacy roles and lose access on a downgrade.

### Upgrading to authorization v3 (tree and system roles, the type as a boundary)

Migrations `029_authz_v3_schema` (`permissions.level`, `roles.kind`, `system_role_assignments`, the conversion log)
and `030_authorization_v3` convert the v2 data (spec `docs/superpowers/specs/2026-10-26-authorization-v3-design.md`,
section 7): the user types `post_admin` and `admin` become `administrator` and `system_administrator`, the built-in
roles `post_admin` and `admin` become `administrator` (every tree permission) and the system role
`system_administrator`, a custom role mixing both levels gives its system permissions to a new `<name>_system` role,
system roles are assigned through `system_role_assignments`, and a custom role named like a new built-in key
(`administrator`, `system_administrator`, `auditor`, `dictionary_editor`, `tag_editor`) becomes `<name>_custom`.
Every user keeps every permission at every node; holders of the former `post_admin` role at a group or the root gain
`scope_group.create/update/archive` there (unit management). The new version refuses to start on a database at 029
without 030 (the permission levels are not written yet).

1. Make a backup first (`BACKUPS.md`).
2. On a copy of the production database at 028 or 029, run the dry run of 030, read-only:

   ```bash
   python -m app.backend.cli.authz_report --v3 --url mysql+aiomysql://user:password@127.0.0.1:3306/radio_monitoring_copy
   python -m app.backend.cli.authz_report --v3 --json --url mysql+aiomysql://user:password@127.0.0.1:3306/radio_monitoring_copy > authz_v3_report.json
   ```

   `unexpected differences` must be 0 (any line there is a user who would lose or gain more than unit management:
   stop and report it); `system administrators after the conversion` names the users who will hold
   `system_administrator`. With none, create one after the upgrade:
   `python -m app.backend.cli.init_user <certificate.pem> --username <name> --alias "<display name>" --user-type system_administrator`.
   `dropped grants` lists grants the conversion does not carry (a system permission below the root, a grant outside
   the boundary of the new type).
3. Deploy; the start migrates, seeds the new built-in roles (`auditor`, `dictionary_editor`, `tag_editor`) and logs
   a warning for every grant that leaves permissions out. Every user and role the conversion changes or creates gets
   an audit row (`action` `migrate`, `resource_type` `user` or `role`) saying what changed. `/health` shows `authorization`
   (`violations`, `system_administrators`).
4. The web client moves to the new contract: `user_type` values, `system_permissions` and `system_assignments` in
   `/auth/me`, `kind` on roles, the system assignment routes (`API.md`).

Rollback: `alembic downgrade 028_no_actor_foreign_keys` (with the new version: the previous one does not know 029)
restores the v2 data exactly from the log and drops the v3 columns and tables, then deploy the previous version.
Users created or retyped after the upgrade get their v2 type back (`administrator` -> `post_admin`,
`system_administrator` -> `admin`, holders of `system_administrator` get the `admin` role at the root); other system
assignments made after the upgrade are lost, and the built-in roles seeding added are deleted. Not from a database
that reached `043_drop_legacy_tables`: 043 dropped the log (its rows are in a `migration.table_drop` audit row) and
its downgrade gives it back empty, so 030 then restores nothing; restore the pre-upgrade backup instead.

The database is changed only by the API, migrations, seeding and the restore tool: never fix authorization rows with
hand-written SQL on a server (the start report and `/health` show what to fix through the API).

### Upgrading to PKI client certificates

The application issues the client certificates from now on, from a client CA of its own that only nginx trusts;
the server gets a public certificate (Let's Encrypt). Every certificate made by the scripts from the existing root
keeps logging in until it expires or is revoked. The steps, each explained in `PKI.md`:

1. Server certificate (PKI.md, section 2): a name under your domain in the internal DNS, certbot with DNS-01, nginx
   `ssl_certificate` / `ssl_certificate_key` switched, `nginx -t`, reload. Independent of the application; can go
   first.
2. Deploy the new version as usual. Migration `024_user_certificates` turns every user's certificate into a `legacy`
   row of `user_certificates` with the same hashes: everyone keeps logging in. The web client moves at the same
   deploy (docs/history/CHANGELOG-to-2026-12.md, "PKI client certificates": `PATCH /users/{user_id}` no longer takes a certificate).
3. `PKI_DIR` and the signer (PKI.md, section 3): create the folder with its owners and modes outside the project
   directory, `signer init`, `sign-crl` for the existing root with its key (PKI.md, section 4), then move that key
   offline; fill `.env` (`COMPOSE_FILE`, `PKI_DIR`, `PKI_SIGNER_UID`, `PKI_SOCKET_GID`,
   `MYSETTINGS_PKI__EXTRA_CRL_PATHS`) and
   `signer.env`; `docker compose up -d pki-signer`, `docker compose up -d api`: the first `PKI_DIR/crl/nginx.crl`
   appears (`docker compose exec api python -m app.backend.cli.pki status`).
4. nginx (PKI.md, section 6): `ssl_client_certificate` the bundle, `ssl_crl` the published file,
   `ssl_verify_depth 1`; `nginx -t`; reload.
5. systemd: install and enable `watch-web-crl.path` and `watch-web-crl-refresh.timer` (PKI.md, section 6); run the
   revocation test of PKI.md, section 7.
6. Remove the existing root from every client (`deploy/pki/remove-old-root.cmd`, PKI.md, section 4): login does not
   need it, and no client trusts it for websites any more.
7. Issue new certificates in the web client. Old ones keep working until they expire or are revoked; until then sign
   the existing root's CRL again before its `next_update` (`/health` warns). Then the existing root leaves the bundle
   and `MYSETTINGS_PKI__EXTRA_CRL_PATHS` (PKI.md, section 4, step 5).

Downgrade (with the new code, before the old one starts): `python -m alembic downgrade 023_authorization_v2`. The
users get their certificate columns back: the values of their `legacy` row exactly unless it was revoked (checked
live on MariaDB 11: the `users` data come back exactly), otherwise the hashes of their newest active certificate, otherwise a
placeholder that matches no certificate (`unassigned:<user_id>`). The schema differs from the old one only in form:
the unique indexes of the serial and fingerprint hashes come back as `uq_users_pki_certificate_serial_hash` and
`uq_users_pki_certificate_fingerprint_hash` (a database made by the old code names them after the column), and the
four columns come back at the end of the table; uniqueness, types and defaults are the same, and a later upgrade
handles either name. Certificates issued or uploaded since the upgrade, revocations and exports
are lost; the output counts them and names every user who got a placeholder. The old code knows no revocation, so a
`legacy` certificate revoked since the upgrade is not restored: its user gets the hashes of their newest active
certificate, otherwise the placeholder (the output names those users). Turn the PKI override off (`COMPOSE_FILE`)
and put the old `ssl_client_certificate` / `ssl_crl` back in nginx.

### Audit log (migration 031)

Migration `031_audit_events` adds `event`, `category`, `request_id`, `scope_key`, `scope_post_id`,
`scope_group_id` and `params` to `audit_logs`, six indexes, and backfills the existing rows (docs/history/CHANGELOG-to-2026-12.md, "Audit
log"). The start runs it.

1. Make a backup first (`BACKUPS.md`).
2. Stop the api (and anything else that writes, such as a running `restore_reconcile` or `init_user`) and let the
   start of the new version run the migration: `docker compose up -d` starts it, the api serves only after it.
   The backfill commits every statement on its own, so a writer that is still running is not blocked (measured:
   longest insert 0.07 s), but the rows it writes during the run keep no event (served as `legacy.unknown`) and its
   changes to posts, observations or assignments could make a backfill statement fail on MariaDB (error 1020). A run
   that stops halfway is finished by the next start (only rows without an event are filled).
3. Expected duration: about 3.5 minutes per million audit rows (MariaDB 11.8 in Docker on a workstation, 1 GB buffer
   pool, 1,000,000 rows / 462 MB: 201 s in all). Adding the columns is instant (no table copy, the JSON column
   included), each index takes under a second per million rows, the rest is the backfill (UPDATEs in batches of
   10,000 ids plus one UPDATE per old `legacy.unknown`, role assignment, restore and reconcile row). Count the rows
   first: `SELECT COUNT(*) FROM audit_logs`. While one worker migrates, the other workers wait for its schema lock
   as long as it holds it, logging `Schema lock watch_web_schema_init is held by connection N (migrating)` every 30
   s (a holder that stops frees the lock). The api health check allows a start of up to 20 minutes
   (`start_period` in `docker-compose.yml`), about 5 million audit rows; with more, run the migration on its own
   first, with the api stopped: `docker compose run --rm --no-deps api python -m
   app.backend.cli.migrations_manager migrate`, then `docker compose up -d` (the start finds nothing to migrate and
   seeds).
4. The web must ship a message for every event code (`GET /api/v1/audit-logs/events`) plus `legacy.unknown` before
   it shows the audit page: every row written before the deploy is served as `legacy.unknown` except the restores
   and reconciles, whose counts the backfill moved to `params`.

Rollback: `alembic downgrade 030_authorization_v3`, then deploy the previous version. The downgrade drops the seven
columns and the indexes, and with them the event, params, scope and request id of every row written since the
upgrade (those rows keep only `action`, `resource_type` and their values; `details` is empty on them). The
permission `audit.view_scope` is not owned by a migration (seeding inserts it): its `permissions` row and its grants
stay after the downgrade, and the previous version answers 500 on the permission and role lists that meet it (an
unknown permission name; seeding never deletes it). A rollback that must keep those lists working is the restore of
the backup of step 1 (`BACKUPS.md`), which loses everything written since; otherwise stay on the new version and fix
forward.

### Media types (migration 032)

Migration `032_canonical_media_types` rewrites stored media types to their canonical (IANA first) names through a
frozen map (`migrations/support/media_types_v1.py`; docs/history/CHANGELOG-to-2026-12.md, "Media types"): the aliases in
`media_files.mime_type` and at the start of `media_files.playback_type` (`video/x-matroska` -> `video/matroska`,
`audio/x-wav` -> `audio/wav`, `image/pjpeg` -> `image/jpeg`, ...), only on rows whose file extension belongs to the
target format, `text/plain` on `.md` / `.csv` files by the extension, `upload_sessions.declared_content_type`, the
seeded Matroska format row while it still holds `video/x-matroska`, and the trimmed alias lists of the seeded
document formats while they are still exactly as seeded. An administrator's own values and formats stay. No schema
change; `033_user_guides` after it only creates two empty tables.

1. Make a backup first (`BACKUPS.md`).
2. The start runs it, like every migration; coming from before 031 the start runs 031 and then 032 in the same
   start (see "Audit log (migration 031)" for 031's duration, which dominates). Stop the api and let the start of the
   new version migrate. Every statement commits on its own, so a run that stops halfway is finished by the next
   start (the version stays 031 until 032 ends; a second run changes only rows still holding an alias).
3. Expected duration: seconds per million media rows. 032 reads the distinct `mime_type` and `playback_type` values
   once (two full reads of `media_files`), then updates, in batches of 10,000 ids, only for the aliases that occur:
   with one alias present that is 100 batches of 2 UPDATEs over a primary-key range per million rows, none when no
   alias occurs. Estimated, not measured on MariaDB at that size: on SQLite (1,000,000 rows on a workstation, 1% of
   them `video/x-matroska`) the whole upgrade 031 -> 033 took 5.0 s (1.8 s with no alias, of which 1.3 s is
   Alembic's start); the previous form of 032 (29 UPDATEs per batch whatever occurred) took 10.8 s and 7.9 s there.
   On MariaDB count about 1 minute per million rows as an upper bound (the reads plus a few hundred range UPDATEs
   and the rewritten rows; the test server's 7,002 rows were done within its 14 s start). Count the rows first:
   `SELECT COUNT(*) FROM media_files`.

Rollback: the downgrade changes nothing (the canonical names are valid for the code before 032). Older code accepts
document uploads as observation media: see "Rollback" under "User guides and file formats" in
docs/history/CHANGELOG-to-2026-12.md before running it.

### Scheduled cleanup (cron)

Every installation that accepts offloaded uploads needs this job. nginx deletes every upload body when its request
ends (`client_body_in_file_only clean`), but a worker that stops in the middle of a request leaves the body (up to the
format limit, 10 GB by default) in `NGINX_UPLOAD_TEMP`; the job removes such leftovers. Add a cron entry on the host, for
example `/etc/cron.d/watch-web` (run as root or as a user in the `docker` group; `/opt/watch_web` is the project
directory that holds `docker-compose.yml`):

```cron
# minute hour day month weekday user command
15 * * * * root cd /opt/watch_web && docker compose exec -T api python -m app.backend.cli.media_tools sweep-nginx-temp >> /var/log/watch-web-sweep.log 2>&1
```

- `-T`: cron has no terminal, `docker compose exec` must not ask for one.
- Once an hour is enough: the command removes only files older than `storage.nginx_upload_temp_max_age_hours` (24 by
  default), so a younger file nginx is still writing is never touched. Set `--max-age-hours N` only above the longest
  upload you expect.
- Each run prints `removed N file(s), X MB` and, when it could not delete something, `skipped N file(s) ...`; check the
  log after the first runs (`tail /var/log/watch-web-sweep.log`). A skipped file is a permission problem: the API user
  (`MEDIA_UID`) must be able to delete files nginx wrote there (see "Host nginx": the simplest arrangement is
  `MEDIA_UID` = the nginx worker user; `PKI_DIR/issued/` then stays out of its reach, PKI.md section 3).
- The api container must be running; the command runs in it, so it has the same settings (`MYSETTINGS_*` from `.env` through compose) as the API.

## Places (the KATOTTG codifier)

The places dictionary (oblast down to village, and city districts) is loaded by a command in the api container from a
normalised snapshot the image carries: `/srv/app/data/places/` (`katottg-<edition date>.csv.gz`, optionally
`coordinates-<month>.csv.gz`; sources, order numbers, hashes and licences in `data/places/SOURCES.md`). The server has
no internet and never reads the official XLSX. Migration 041 creates the empty tables; nothing is loaded by itself.

First load (the api container must be up, the same settings as the API):

```bash
docker compose exec -T api python -m app.backend.cli.places import /srv/app/data/places/katottg-2026-07-07.csv.gz --order 1321 --date 2026-07-07 --dry-run
docker compose exec -T api python -m app.backend.cli.places import /srv/app/data/places/katottg-2026-07-07.csv.gz --order 1321 --date 2026-07-07
docker compose exec -T api python -m app.backend.cli.places coordinates /srv/app/data/places/coordinates-2026-12.csv.gz
docker compose exec -T api python -m app.backend.cli.places match-posts --report /tmp/match-posts.csv
docker compose exec -T api python -m app.backend.cli.places match-posts --apply --report /tmp/match-posts-applied.csv
docker compose exec -T api python -m app.backend.cli.places status
```

`match-posts` is the last step of the first load: it binds the posts that only carry the region and city typed before
places existed. Run it without `--apply` first (a dry run) and read the counts and the CSV; then with `--apply`.

- The load takes about 15 seconds on MariaDB (31,744 rows, batches of 2,000 rows, one transaction each) and does not
  block the API. The same file again prints `already loaded` and changes nothing; a load that stopped half way is
  finished by running the same command again.
- A new edition (the ministry republishes the codifier several times a year): on a machine with internet download the
  XLSX, convert it (`pip install -r requirements-dev.txt`, then `python -m tools.places.convert_codifier
  <kodifikator.xlsx> katottg-<date>.csv.gz`), copy the `.csv.gz` to the server, run `import --dry-run`, read the
  counts, then `import`. A rename or a move keeps the place (its id and the posts bound to it); a code that vanished is
  archived, never deleted; a code that comes back is restored; places added by hand are left as they are.
- Safety: two imports never run at once (a run holds a lease on its edition row, renewed after every batch; a second run
  answers exit 3 `being loaded by another run`; a lease whose run died ends after two minutes and the same file
  then finishes the edition, its counts being those of one run). Another file is refused (exit 2) while an edition is left
  half loaded: load its file again, or give it up with `import --abandon <edition id>` (the places it wrote stay, the next
  edition corrects them). An edition that would archive more than max(50, 1 percent) of the places, or any oblast, is
  refused (exit 2, nothing written; `--dry-run` prints the number and the refusal): repeat with `--allow-archive N`
  (N at least that number) only when the file is right. An edition dated before the latest loaded one needs
  `--allow-older`. The order number is at most 32 characters.
- `coordinates` sets the latitude and longitude of settlements and city districts and leaves everything else as it is;
  the file is made on a development machine with `python -m tools.places.wikidata_coordinates` (codes Wikidata
  does not know by their KATOTTH ID are tied to their items by hand in `data/places/wikidata-links.csv`). A newer
  file is loaded the same way: only the places whose values changed are updated.
- `match-posts` binds a post only when its normalised city equals the name of exactly one settlement whose oblast
  name contains the normalised region (a trailing "oblast" word, full or abbreviated, in Ukrainian is ignored), or
  exactly one special city (Kyiv, Sevastopol) of that name whose region is empty or starts with the city's name
  (so "Kyivska oblast" with the city Kyiv binds to Kyiv unless a settlement Kyiv also fits: then it is ambiguous);
  a settlement type before the city ("m.", "s.", "smt", "selo", "misto", "selyshche", in Ukrainian) is ignored.
  Several candidates, none, or a post without a city are never guessed: they are in the `--report` CSV (`post_id, post_name, post_code, region, city, status, place_id,
  candidates, note`; status `matched`, `ambiguous`, `unknown`, `no_text`; note `special city` for Kyiv and
  Sevastopol) for the owner to bind by hand
  (`PUT /posts/{id}` with `place_id`). Every bind is its own transaction with an audit row `post.update` (`via`
  `match_posts`, no user); a post bound meanwhile is skipped; a second run finds nothing left to bind. Safe while the
  API runs. The CSV is written inside the container: copy it out with `docker compose cp` or write it to a mounted
  directory.
- Each real load writes one audit row (`place.import`, `place.coordinates`) and sends one `dictionary.changed` event.

## Storyboards (seek previews)

The media worker also builds a storyboard (sprite sheets, one ffmpeg pass over the keyframes with the last frame
repeated up to the end; a second, full-decode pass only when that writes nothing, within the same time limit) for
every video of at least `storage.storyboard.min_duration_seconds`, after its poster is ready. It is the heaviest job
the worker does (a long video can take minutes of one CPU core and reads the whole file), so it is limited:

- Upgrade note: storyboards are on by default and need `poster.concurrency` of at least 2. A worker configured with
  `MYSETTINGS_STORAGE__POSTER__CONCURRENCY=1` refuses to start after this upgrade: raise it to `2`, or set
  `MYSETTINGS_STORAGE__STORYBOARD__ENABLED=false`.
- `storyboard.slots` (default 1) storyboards run at once per worker process (several worker containers run N x
  `slots`), and the value must stay below `poster.concurrency`: the worker refuses to start otherwise. A poster is
  always claimed first, a storyboard only when no poster was claimed, so a new upload gets its poster as fast as
  without storyboards. Among storyboards the newest video goes first, so a backfill of old videos does not hold a
  new upload back.
- ffmpeg runs with `storyboard.threads` (default 1) threads and, on POSIX, `storyboard.nice` (default 10); it is
  killed after `storyboard.timeout_seconds` (default 1800). Failures retry after `backoff_seconds`, and the
  storyboard is `failed` after `max_attempts`.
- Stopping the worker (`docker compose stop media-worker`) cancels a running storyboard and gives the attempt back; a
  running poster is allowed to finish.
- At start the worker reconciles: videos without a row get one, ready rows whose files are missing are queued again,
  and `.tmp-` / `.old-` directories under `_derived/storyboards/` older than `timeout_seconds` are removed. A
  filesystem error there (e.g. a wrong owner of `_derived/storyboards/`) is logged and the worker goes on: posters
  never depend on storyboards. Every `upload.sweep_interval_seconds` the worker also queues videos that became
  eligible while it runs (e.g. a duration filled in by `media_tools probe-missing`).
- `storyboard.enabled = false` stops claiming and the API answers `unsupported`; existing files stay.
- Queued moves do not depend on the worker. A move runs at the end of the last upload that held it, or when a request
  meets it after nothing holds it any more (a refused upload, a refused move, `GET /moves/{id}`); every
  `moves.check_interval_seconds` the worker does the same for a move nobody asks about (API.md, "A move during work"),
  through the same claim. With the worker down a due move only waits for its next request; `/health` shows the count
  and the age of the oldest (`moves.waiting`, `moves.oldest_waiting_seconds`).
- Disk: a 10 x 10 sheet of 160 px tiles is roughly 100-200 KB; a two-hour recording (3 sheets) takes about 0.5 MB.
- The sheets are served like thumbnails: signed URLs under `/media-images/` (imgproxy, nginx cache); no nginx change.

```bash
docker compose exec media-worker python -m app.backend.cli.media_tools storyboard-status
docker compose exec media-worker python -m app.backend.cli.media_tools reconcile-storyboards                 # queue missing, repair missing files
docker compose exec media-worker python -m app.backend.cli.media_tools reconcile-storyboards --retry-failed  # also re-queue failed ones
```

`storyboard-status` prints the counts per state (pending, processing, ready, failed) and the latest errors (media id, state, attempts, message). The worker heartbeat
details include `storyboards=<n>` running.

## Real-time events

`GET /api/v1/events/stream` (API.md, "Real-time events") is off until `EVENTS_ENABLED=true` in `.env` (it sets
`MYSETTINGS_EVENTS__ENABLED` on `api` and `media-worker`; restart both). Off, nothing is published, the route answers
204 and clients stop reconnecting. Migration 037 (table `outbox_events`) is applied by the normal start either way.

What the repository files already do: `nginx.conf` speaks HTTP/2 on 443 (`http2 on;`, required: on HTTP/1.1 a browser
with 6 tabs holding streams hangs every request of the app); `nginx-app.conf` has `location = /api/v1/events/stream`
(unbuffered, `proxy_read_timeout 70s`, 32 streams and 2 connects/s per client certificate, 40 connects/s overall,
delayed); `nginx-http.conf` has `upstream watch_web_events` (today the api port: moving streams to a separate process
is that one line) and the `limit_*_zone` lines. A zone's key cannot change on a reload: restart nginx after changing
one.

The host's main `/etc/nginx/nginx.conf` is not in this repository. Set there:

```nginx
worker_rlimit_nofile 16384;           # main context
worker_shutdown_timeout 35m;          # main context: each CRL publish reloads nginx, old workers stay while streams live
events { worker_connections 4096; }   # stock Ubuntu 768: 2,000 streams fit at 98% with nothing left for requests
```

On HTTP/2 a browser is one client connection and each stream one upstream connection: about 3,000 connections at the
target of 2,000 streams. Then `nginx -t`, reload, and read the error log: a failed reload keeps the old configuration
and says so only there. Check the open-file limit of the api container: `docker compose exec api sh -c 'ulimit -n'`
(65536 from `docker-compose.yml`; each stream is a file descriptor).

Before switching events on, check HTTP/2 against everything it touches, over real TLS: a resumable upload of a 2 GB
file, `nginx-upload` of a large file, `/download`, `/stream` with seeking in Chromium, thumbnails. Compare the upload
throughput with `http2 off;`; if uploads are slower, raise `http2_body_preread_size` and write the value down here.

Each api worker runs one hub with its own database engine (pool 1, overflow 1): budget 2 connections per worker on top
of the pool (ENV.md). `/health` has an `events` part while events are on. Rollback: `EVENTS_ENABLED=false` and restart
`api` and `media-worker`; clients fall back to refetching. Without HTTP/2 (`http2 on;` removed) the web client opens
no stream by itself (it checks the protocol).

## End-to-end test stack

`tests/docker/compose.test.yml` runs the whole pipeline on a developer machine, including Docker Desktop on Windows: MariaDB and nginx are containers there too (a bridge network, not the production layout), but the media path, the real locations and proxy headers (`nginx-app.conf`, `nginx-proxy.conf`) and the uid handling are the same as in production. Only the server block differs (`tests/docker/nginx-server.test.conf`: plain http, no client certificates, the API in development mode).

```bash
docker build -t watch-web:e2e .
docker compose -f tests/docker/compose.test.yml up -d
venv/Scripts/python tests/docker/e2e.py        # login, uploads, cache MISS/HIT, signed URLs, worker, Range
venv/Scripts/python tests/docker/formats.py    # every accepted image and video format, rotation, odd sizes, broken files
docker compose -f tests/docker/compose.test.yml down -v
```

The script exits non-zero when any check fails. Ports default to 18089 (nginx) and 18090 (API without nginx); Windows reserves large port ranges below 11000, override with `E2E_NGINX_PORT` / `E2E_DIRECT_PORT` if needed.

## Verification

```bash
# every request presents a user certificate (nginx refuses it otherwise)
CERT="--cert user.crt --key user.key"

# health through nginx
curl -s $CERT https://host/health | head -c 200

# originals: nginx must serve the body, the API only the redirect
curl -sI $CERT -H "Authorization: Bearer $TOKEN" https://host/api/v1/media/1/download | grep -i "x-served-by\|accept-ranges"

# thumbnails: first call MISS, second HIT
curl -sI $CERT -H "Authorization: Bearer $TOKEN" "https://host/api/v1/media/1/thumbnail?size=medium" | grep -i "x-cache\|content-type"

# public URL from a list response loads without a token (the certificate is still required); 404 once its media is archived
curl -sI $CERT "https://host/media-images/<signature>/cb:<media_id>/rs:fit:300:300:0:0/q:85/exp:.../<source>" | head -1

# queue and worker
docker compose exec media-worker python -m app.backend.cli.media_tools poster-status
docker compose exec media-worker python -m app.backend.cli.media_tools storyboard-status
```

`X-Cache: HIT` means nginx served from cache; `MISS` means imgproxy rendered. A 403 from `/media-images/` is an invalid signature, a 404 an expired link, an archived media or a URL of another shape (a link handed out before 2026-12-16 has no media id: ask the API for a new one), a 500 the API not reachable for the check; a 422 from imgproxy usually means the source is missing under `MEDIA_ROOT` or exceeds `IMGPROXY_MAX_SRC_RESOLUTION`. Images above that limit get `thumbnail_status: unsupported` from the API (it reads the size from the header at upload), as long as the API has the same limit: docker-compose.yml passes `IMGPROXY_MAX_SRC_RESOLUTION` from `.env` (default 250 megapixels, enough for 200 MP phone cameras) to both containers. The limit bounds CPU time, not memory: libvips decodes a JPEG at a reduced scale and a PNG line by line, so a 200 MP source peaked at 63 MB (JPEG) and 124 MB (PNG) per render, and four 1600 px previews of a 200 MP PNG at once at 431 MB, under the 1 GB container limit. What it stops is a crafted file: a 274 KB PNG holding 1.6 gigapixels took 3.5 s of CPU and 305 MB per render, and the per-format file size limit cannot catch it.

### What /health reports

`/health` is for monitoring and the operators, never for pages of the web client. It answers only the hosts of
`MYSETTINGS_HEALTH__ALLOWED_HOSTS` (in production by default the server itself; any other caller gets 403
`health_host_not_allowed`) and limits its rate (429 `health_rate_limited`). `/health/ready` says only whether the
process may take requests (database and schema); the parts of `/health` never change it.

- `status`: `healthy`, `degraded` (a part is not healthy) or `unhealthy` (the report itself failed). Each part has
  its own `status`.
- `token_keys`: `status` and `rotation_overdue` only (the active key is older than
  `MYSETTINGS_SECURITY__TOKEN_KEY_ROTATION_DAYS` plus 7 days). `degraded` also when the keyring on disk can no longer
  be read: the process goes on signing with the keyring it loaded, but a restart would fail; the api log has one
  warning line per distinct error (`Token keyring re-read failed, keeping the last good keyring: <reason>`).
- `database.deadlocks`: deadlocks the answering api process could not absorb since it started (each one answered 503
  `database_conflict` and is one WARNING line with the request id), plus the rare stored upload whose audit row a
  deadlock kept from being written. A count that keeps rising between the same routes is a lock order to report.
- `authorization.system_administrators`: the effective administrators. When the certificate of the last one expires
  nobody is refused, but this shows 0 and `degraded`: issue a new certificate on the server (PKI.md).

## Logs and their rotation

- The containers log to stdout; Docker keeps it as `json-file` with `max-size: 50m` and `max-file: 5` per service
  (every service of the compose files, `tests/infra/test_deployment_images.py`): at most 250 MB per container on the
  host's disk, the oldest part dropped first. Read them with `docker compose logs --since 30m api`. A deploy
  recreates the containers, which starts their logs afresh.
- Keep `MYSETTINGS_LOGGING__ENABLE_FILE_LOGGING=false` in the containers: a log file would land in the container's
  writable layer, outside Docker's rotation, written by every uvicorn worker at once (file logging is for a venv run).
- A container started by hand (`docker run`, not `docker compose`) gets Docker's default: `json-file` without a size
  limit. Set a default for the host in `/etc/docker/daemon.json`, then `systemctl restart docker` (every container
  restarts; do it in a quiet hour):
  ```json
  { "log-driver": "json-file", "log-opts": { "max-size": "50m", "max-file": "5" } }
  ```
  It applies to containers created afterwards; the compose files set their own limits anyway.
- Host logs: nginx rotates daily through logrotate (`/etc/logrotate.d/nginx`), journald keeps its default limit
  (`journalctl --disk-usage`). Check the totals with `du -sh /var/lib/docker/containers /var/log`.

## Troubleshooting

| Symptom | Cause |
|---------|-------|
| Thumbnail returns 502 through nginx | imgproxy container down, or `upstream imgproxy` points to the wrong port |
| Thumbnail returns 403 through nginx | key/salt mismatch between `.env` (`MYSETTINGS_STORAGE__IMGPROXY__*`) and the imgproxy container |
| imgproxy logs "permission denied" or 422 | `MEDIA_ROOT` not readable by `MEDIA_UID`, or mounted at a different path than `IMGPROXY_LOCAL_FILESYSTEM_ROOT` |
| Every request is `X-Cache: MISS` | cache directory not writable by nginx, or `nginx-http.conf` not loaded in the http context |
| Videos stay `pending` | media-worker container not running, or it cannot connect to MariaDB on 127.0.0.1 |
| Uploads through nginx fail with "temp file not found" | `NGINX_UPLOAD_TEMP` differs from `client_body_temp_path`, or the directory is not mounted into the api container |
| API cannot connect to MariaDB | MariaDB not listening on TCP 127.0.0.1, or grants only for the socket user |
| The api or the worker exits 3 with `MEDIA ROOT CHECK FAILED` | The media share is not mounted (an empty mount point), `MEDIA_ROOT` is missing or not absolute, an unmarked folder that the database does not prove, or a new install without the marker: mount the share first; `media_tools init-media-root` only for a new install with an empty database, or `--force` after checking ("Media storage") |
| `docker compose up` or `run` fails with `bind source path does not exist` for `MEDIA_ROOT` | The media directory is missing on the host and compose no longer creates it (`create_host_path: false`): create or mount it first, then `docker compose up -d`. Whether Docker starts the containers again by itself after a reboot when the share mounts late is NOT verified here (the restart policy `unless-stopped` retries a container that exited, but a bind source missing at the daemon's boot may leave it stopped): order the mount before docker (`RequiresMountsFor=<MEDIA_ROOT>` in a drop-in of `docker.service`; if the share then fails to mount at boot, Docker and everything on it stay down: that is the intent, an app on an unmounted share is worse) and run `docker compose up -d` after a boot where the share came late |
| Files written by containers unreadable by nginx | `MEDIA_UID`/`MEDIA_GID` do not match the owner of `MEDIA_ROOT`, or the share was mounted with restrictive `file_mode` |
| The API stops at start with "unit structure is broken" | A corps sits under a group or a brigade sits outside a corps (no API route creates one; hand-edited or old data). The message names the ids. Move a brigade into a corps: `UPDATE scope_groups SET parent_id = <corps id>, parent_key = <corps id> WHERE id = <brigade id>;` (a corps goes back under the root: `parent_id = NULL, parent_key = 0`), then start again |
| nginx 400 for a client certificate, browser certificate errors, 503 on issuing a certificate | see `PKI.md`, section 9 |

## Without Docker

The same image contents run from a venv: `python -m uvicorn app.main:fastapi_app --host 127.0.0.1 --port 8000 --workers 4 --proxy-headers --timeout-graceful-shutdown 25 --timeout-worker-healthcheck 30` for the API (the worker ping timeout: uvicorn's 5 s default kills healthy workers, with their requests, while a small host swaps) (with `uvloop` installed, as requirements.txt does on Linux: without it, asyncio leaves `TCP_NODELAY` off in `--workers` mode and every response waits about 40 ms for a delayed ACK), `deploy/systemd/watch-web-media-worker.service` for the worker, and imgproxy as a Podman or Docker container (it is distributed as an image only). The application never reads the `.env` file: `app/backend/config.py` reads `config.toml` and the `MYSETTINGS_*` variables of the process environment. Compose is what reads `.env`: it fills the `${...}` values of the compose files, and it passes the file as `env_file` to `api`, `media-worker`, `migrate` and `db-backup` (not to `imgproxy`, which gets only the variables written in its `environment`, nor to `jwt-keys`, which gets `JWT_KEYS_DIR` only; `pki-signer` reads `signer.env`). Outside Docker nothing reads `.env`, and a shell cannot source it either: `MYSETTINGS_HEALTH__ALLOWED_HOSTS=["127.0.0.1", "localhost", "::1"]` is a syntax error in a shell, and where quotes are stripped the JSON lists the settings parse (`config.py`, `_parse_json_sequence`, which refuses what is not JSON) are broken. So do not source `.env`: put the `MYSETTINGS_*` values into the process environment another way. For the api and the worker, write them into a file made for it, for a systemd unit `EnvironmentFile=` or a wrapper script, with each value in single quotes so that a JSON list keeps its double quotes, and `${...}` references written out (nothing expands them). Compose also derives values from other lines of `.env` and sets them on the `api` service (docker-compose.yml, `x-app` and `api`); a venv setup sets each itself: `MYSETTINGS_SERVER__HOST` and `MYSETTINGS_SERVER__PORT`, `MYSETTINGS_STORAGE__UPLOAD_PATH` (it must equal `MEDIA_ROOT`), `MYSETTINGS_STORAGE__TEMP_PATH` (`<MEDIA_ROOT>/_tmp`), `MYSETTINGS_STORAGE__ENABLE_NGINX` (`true`), `MYSETTINGS_STORAGE__NGINX_UPLOAD_TEMP_PATH` (it must equal `NGINX_UPLOAD_TEMP` and nginx's `client_body_temp_path`), `MYSETTINGS_STORAGE__IMGPROXY__URL` (`http://127.0.0.1:<IMGPROXY_PORT>`), `MYSETTINGS_STORAGE__THUMBNAIL__PREWARM` (`false`), `MYSETTINGS_STORAGE__IMGPROXY__MAX_SRC_RESOLUTION_MP` (the same value as `IMGPROXY_MAX_SRC_RESOLUTION`, default 250), `MYSETTINGS_EVENTS__ENABLED` (from `EVENTS_ENABLED`; the same value for the api and the worker) and `MYSETTINGS_SECURITY__JWT_KEYS_DIR`; the worker needs `MYSETTINGS_STORAGE__UPLOAD_PATH`, `MYSETTINGS_STORAGE__TEMP_PATH` and `MYSETTINGS_EVENTS__ENABLED`. The shipped `deploy/systemd/watch-web-media-worker.service` names `/opt/watch_web/.env` as its `EnvironmentFile=`; check that the values the worker reads from it survive the quoting rules of `systemd.exec(5)` on your systemd (a JSON list in it needs single quotes) and add the derived values above to the unit or to a second `EnvironmentFile=`. The scheduled cleanup runs from the venv instead of the container, through a wrapper that exports the same variables, for example `/opt/watch_web/deploy/watch-web-env.sh`, owned by the API's user with mode 0600 (it holds the database password):

```sh
#!/bin/sh
export MYSETTINGS_DATABASE__PASSWORD='<password>'
export MYSETTINGS_STORAGE__UPLOAD_PATH='/var/www/radio_monitoring/uploads'
export MYSETTINGS_STORAGE__NGINX_UPLOAD_TEMP_PATH='/var/www/nginx_uploads'
export MYSETTINGS_HEALTH__ALLOWED_HOSTS='["127.0.0.1", "localhost", "::1"]'
# ...every other MYSETTINGS_* line of .env, and the derived values above
exec "$@"
```

```
15 * * * * watch-web cd /opt/watch_web && deploy/watch-web-env.sh venv/bin/python -m app.backend.cli.media_tools sweep-nginx-temp >> /var/log/watch-web-sweep.log 2>&1
```

(as the user the API runs as, from the project root so `config.toml` is found: cron's environment is empty, and without the wrapper the job would read `config.toml`, the development settings.)
