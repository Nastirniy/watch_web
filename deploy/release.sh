#!/bin/sh
# deploy/release.sh - build, deploy, check and roll back watch-web releases. The runbook is RELEASE.md.
#
# Run it from the project directory (where docker-compose.yml and .env are):
#
#   deploy/release.sh build                     build watch-web:<YYYY.MM.DD>-<sha7> from the checked-out commit
#   deploy/release.sh status                    the release in .env, the services, the schema, the history
#   deploy/release.sh deploy <tag>              backup, migrate, switch .env, restart, wait until healthy
#   deploy/release.sh rollback                  back to the release before the current one (no backup, no migration)
#   deploy/release.sh prune [--keep N]          remove old watch-web images (default: keep 3)
#   deploy/release.sh save <tag> <file>         write the release image and imgproxy to <file> (+ <file>.sha256)
#   deploy/release.sh load <file>               check <file>.sha256, then docker load
#
# Options: --yes (no question), --dry-run (every check and the plan, nothing changed), --no-backup (deploy without
# the backup service), --rebuild (build an existing tag again), --keep N (prune), --strict (status and deploy refuse,
# exit 2, when an installed nginx file differs from the repository copy).
#
# Exit codes: 0 done (or the dry run passed), 1 usage, 2 a check or a step before the switch failed (the running
# release is untouched), 3 the schema check refused, 4 the operator answered no, 5 switched but not healthy in time.
#
# POSIX sh, no bashisms: it runs on the server's /bin/sh (dash on Ubuntu).

set -eu

HISTORY=deploy/release-history.log
ENV_FILE=.env
POLL_SECONDS=${RELEASE_POLL_SECONDS:-5}
WAIT_SECONDS=${RELEASE_WAIT_SECONDS:-1200}     # the api's start_period (20 min): a long migration at its start
MIN_FREE_MB=${RELEASE_MIN_FREE_MB:-2048}        # free space the backup needs at least
SCHEMA_CHECK="compose run --rm -T --no-deps --entrypoint python migrate -m app.backend.cli.schema_check"
# The api service itself (its user, group_add and read-only keyring mount): the token keys are read as the api reads them
API_PYTHON="compose run --rm --no-deps -T --entrypoint python api"
TOKEN_KEYS_ENV="JWT_KEYS_DIR JWT_KEYS_UID JWT_KEYS_GID"
AUDIT_ENV="AUDIT_ARCHIVE_DIR AUDIT_UID AUDIT_GID"
# Every `docker compose run` below reads </dev/null: compose run stays interactive with -T and would read the answer
# meant for the Proceed? question (echo y | release.sh ...)

YES=0
DRY_RUN=0
NO_BACKUP=0
REBUILD=0
STRICT=0
KEEP=3
# The nginx files the host installs from this repository (DEPLOYMENT.md, "Host nginx"): repository copy, installed
# path. nginx.conf is not compared: every host keeps local values in it.
NGINX_HTTP_INSTALLED=${RELEASE_NGINX_HTTP:-/etc/nginx/conf.d/00-watch-web-http.conf}
NGINX_APP_INSTALLED=${RELEASE_NGINX_APP:-/etc/nginx/snippets/watch-web-app.conf}
NGINX_PROXY_INSTALLED=${RELEASE_NGINX_PROXY:-/etc/nginx/snippets/watch-web-proxy.conf}

# ---------------------------------------------------------------- output

say() { printf '%s\n' "$*"; }

# die <what failed> <what to do> [exit code]: one line on stderr, the form RELEASE.md's failure table lists
die() {
    printf 'release.sh: %s. Fix: %s.\n' "$1" "$2" >&2
    exit "${3:-2}"
}

usage() {
    sed -n '4,17p' "$0" | sed 's/^# \{0,1\}//' >&2
    exit 1
}

now() { date -u +%Y-%m-%dT%H:%M:%SZ; }

operator() { printf '%s' "${SUDO_USER:-${USER:-$(id -un 2>/dev/null || echo unknown)}}"; }

history_line() {
    mkdir -p "$(dirname "$HISTORY")"
    printf '%s %s by=%s\n' "$(now)" "$*" "$(operator)" >> "$HISTORY"
}

# confirm: --yes passes; any answer but y / yes stops with exit 4 and nothing changed
confirm() {
    if [ "$YES" -eq 1 ]; then
        return 0
    fi
    printf 'Proceed? [y/N] '
    answer=""
    read -r answer || answer=""
    answer=$(printf '%s' "$answer" | tr -d '\r')   # a terminal that sends CR LF
    case "$answer" in
        y|Y|yes|YES|Yes) return 0 ;;
    esac
    say "Nothing changed."
    exit 4
}

# dry_run_stop: after the checks and the plan of a dry run
dry_run_stop() {
    if [ "$DRY_RUN" -eq 1 ]; then
        say "Dry run: every check passed, nothing changed."
        exit 0
    fi
}

# ---------------------------------------------------------------- .env

# env_value KEY: the value of the last KEY= line of .env (surrounding quotes removed), empty when missing
env_value() {
    [ -f "$ENV_FILE" ] || return 0
    sed -n "s/^$1=//p" "$ENV_FILE" | tail -n 1 | sed "s/^[\"']//; s/[\"']\$//"
}

current_tag() { env_value WATCH_WEB_TAG; }

# write_env_tag TAG: only the WATCH_WEB_TAG line changes (appended when missing). The old file is kept as .env.bak;
# the new one is written to .env.tmp (same directory, same mode) and renamed over .env, so .env is never half written
write_env_tag() {
    cp -p "$ENV_FILE" "$ENV_FILE.bak"
    cp -p "$ENV_FILE" "$ENV_FILE.tmp"
    awk -v tag="$1" '
        /^WATCH_WEB_TAG=/ { if (!done) { print "WATCH_WEB_TAG=" tag; done = 1 } next }
        { print }
        END { if (!done) print "WATCH_WEB_TAG=" tag }
    ' "$ENV_FILE" > "$ENV_FILE.tmp"
    mv "$ENV_FILE.tmp" "$ENV_FILE"
}

# ---------------------------------------------------------------- checks

check_docker() {
    docker_version=$(docker version --format '{{.Server.Version}}' 2>/dev/null) ||
        die "docker does not answer" "start docker (systemctl start docker) and run release.sh as a user allowed to use it (sudo)"
    compose_version=$(docker compose version --short 2>/dev/null) ||
        die "docker compose v2 is missing" "install the docker compose plugin"
    say "  ok   docker $docker_version, docker compose $compose_version"
}

check_project_dir() {
    [ -f docker-compose.yml ] ||
        die "no docker-compose.yml in $(pwd)" "run release.sh from the project directory (cd /path/to/watch_web)" 1
}

# check_token_keys_env TAG: the token keyring lines of .env and its host directory, before any compose command (every
# one of them stops on a missing ${JWT_KEYS_DIR:?...}, and refuses a missing directory: create_host_path false).
# The keyring's ids are its own: the key files are 0640 for JWT_KEYS_GID, owned by JWT_KEYS_UID
check_token_keys_env() {
    init="WATCH_WEB_TAG=$1 docker compose run --rm jwt-keys init"
    for name in $TOKEN_KEYS_ENV; do
        [ -n "$(env_value "$name")" ] ||
            die "$name is not set in .env" "create the token keyring and set $(printf '%s' "$TOKEN_KEYS_ENV" | sed 's/ /, /g') as DEPLOYMENT.md, Token keys, says, then $init"
    done
    keys_dir=$(env_value JWT_KEYS_DIR)
    [ -d "$keys_dir" ] ||
        die "the token keyring directory JWT_KEYS_DIR=$keys_dir does not exist" "create it as DEPLOYMENT.md, Token keys, says (install -d -m 0750 -o <JWT_KEYS_UID> -g <JWT_KEYS_GID> $keys_dir), then $init"
    check_own_id JWT_KEYS_UID "MEDIA_UID BACKUP_UID PKI_SIGNER_UID" "the token keyring" watch-web-jwt "Token keys"
    check_own_id JWT_KEYS_GID "MEDIA_GID PKI_SOCKET_GID BACKUP_GID" "the token keyring" watch-web-jwt "Token keys"
}

# check_media_root TAG MODE: the media directory (MEDIA_ROOT in .env) is the real one, never an empty mount point (the
# services refuse to start otherwise, bootstrap/media_root.py). Probed INSIDE a container of release TAG, as MEDIA_UID
# with the real mount (the host may not be able to read a share: root_squash, a group-only 0750 root), with sh and
# coreutils only so that an older image works on a rollback. Same rule as the app: a regular marker file, or files
# other than hidden names, _tmp and lost+found. MODE deploy: for such files without the marker the database's proof is
# run with the TARGET image (media_tools check-media-root --prove, read-only) before anything is switched; MODE
# rollback: an older image has no such mode, the proof is skipped. A hung hard mount ends at the timeout: timeout
# sends TERM, then KILL after 10 s (-k), and the named probe container is removed whatever the exit code was.
MEDIA_PROBE='trap "exit 143" TERM INT; d=$1; m=.watch-web-media-root
[ -d "$d" ] || { echo missing; exit 0; }
[ -f "$d/$m" ] && { echo marker; exit 0; }
{ [ -e "$d/$m" ] || [ -L "$d/$m" ]; } && { echo notfile; exit 0; }
e=$(ls -A "$d" 2>/dev/null) || { echo unreadable; exit 0; }
x=$(printf "%s\n" "$e" | grep -v -e "^\." -e "^_tmp$" -e "^lost+found$" | head -n 1)
if [ -n "$x" ]; then echo data; else echo empty; fi'
MEDIA_PROBE_SECONDS=${RELEASE_MEDIA_PROBE_SECONDS:-60}

# media_proof TAG: the database's proof of an unmarked media root, with the target image; skipped for an image that
# predates the mode
media_proof() {
    set +e
    output=$(WATCH_WEB_TAG="$1" docker $API_PYTHON -m app.backend.cli.media_tools check-media-root --prove </dev/null 2>&1)
    code=$?
    set -e
    if [ "$code" -eq 0 ]; then
        say "  ok   media root proof: the newest media rows are on disk under $media"
        return 0
    fi
    if printf '%s' "$output" | grep -q -e "invalid choice" -e "unrecognized arguments"; then
        say "  --   media root proof skipped: watch-web:$1 predates it"
        return 0
    fi
    printf '%s\n' "$output" >&2
    die "the media directory MEDIA_ROOT=$media has files but no marker, and the database does not prove it is the media root (exit $code)" "read the MEDIA ROOT CHECK FAILED line above: mount the media share first. Only for a new install with an empty database, or after checking that this really is the media root: WATCH_WEB_TAG=$1 docker compose run --rm api python -m app.backend.cli.media_tools init-media-root [--force]"
}

check_media_root() {
    mode=${2:-deploy}
    media=$(env_value MEDIA_ROOT)
    if [ "$mode" = rollback ]; then
        # watch-web:$1 may predate init-media-root: say what to do on such an image
        create="Mount the media share FIRST. An older image has no init-media-root: once the share is mounted and holds the files, create the marker with a newer release's tool (WATCH_WEB_TAG=<a newer tag> docker compose run --rm api python -m app.backend.cli.media_tools init-media-root) or by hand as the owner of the directory: install -m 0640 -o <MEDIA_UID> -g <MEDIA_GID> /dev/null $media/.watch-web-media-root (DEPLOYMENT.md, Media storage)"
    else
        create="Mount the media share FIRST (an init on an unmounted mount point makes the empty folder look real for good); for a new install with an empty database only: WATCH_WEB_TAG=$1 docker compose run --rm api python -m app.backend.cli.media_tools init-media-root (DEPLOYMENT.md, Media storage)"
    fi
    [ -n "$media" ] || die "MEDIA_ROOT is not set in .env" "set it to the media directory (DEPLOYMENT.md). $create"
    case "$media" in
        /* | [A-Za-z]:/*) ;;   # a drive path: the tests run this script in Git for Windows
        *) die "MEDIA_ROOT=$media is not an absolute path" "set it to the absolute path of the media directory" ;;
    esac
    limit=""
    if command -v timeout >/dev/null 2>&1; then
        limit="timeout -k 10 $MEDIA_PROBE_SECONDS"
    fi
    probe_name="watch-web-media-probe-$$"
    probe_err=$(mktemp)
    set +e
    state=$(WATCH_WEB_TAG="$1" $limit docker compose run --rm --no-deps -T --name "$probe_name" --entrypoint sh api -c "$MEDIA_PROBE" sh "$media" </dev/null 2>"$probe_err")
    code=$?
    set -e
    if [ "$code" -ne 0 ]; then
        docker rm -f "$probe_name" >/dev/null 2>&1 || true     # a killed timeout may leave the container behind
    fi
    case "$code" in
        0) ;;
        124 | 137) rm -f "$probe_err"
            die "the media directory MEDIA_ROOT=$media did not answer in $MEDIA_PROBE_SECONDS s (a hung network mount?)" "check the share and its mount, then run release.sh again" ;;
        *) sed 's/^/  compose: /' "$probe_err" >&2
            rm -f "$probe_err"
            die "the media probe in a container of watch-web:$1 failed (exit $code)" "compose's message above says what: a missing bind source (MEDIA_ROOT, but also JWT_KEYS_DIR or PKI_DIR: 'bind source path does not exist' names it), a missing image or a docker error. For a missing media directory: $create" ;;
    esac
    rm -f "$probe_err"
    state=$(printf '%s\n' "$state" | tail -n 1)
    case "$state" in
        marker) say "  ok   media root $media" ;;
        data)
            say "  ok   media root $media (holds files, no marker yet: the api checks them against the database and writes it at its start)"
            if [ "$mode" = deploy ]; then
                media_proof "$1"
            else
                say "  --   media root proof skipped on a rollback (an older image has no such mode)"
            fi ;;
        empty) die "the media directory MEDIA_ROOT=$media is empty and has no .watch-web-media-root file: the share is probably not mounted" "$create" ;;
        missing) die "the media directory MEDIA_ROOT=$media does not exist" "create or mount it (compose never creates it). $create" ;;
        notfile) die "$media/.watch-web-media-root exists and is not a regular file" "remove it and mount the right directory" ;;
        unreadable) die "the media directory MEDIA_ROOT=$media cannot be read by MEDIA_UID" "check the mount (a stale network share) and the permissions" ;;
        *) die "the media directory probe of watch-web:$1 gave no answer (got: ${state:-nothing})" "run the probe by hand: WATCH_WEB_TAG=$1 docker compose run --rm --no-deps --entrypoint sh api -c 'ls -A $media'" ;;
    esac
}

# check_audit_env: the audit retention lines of .env and the archive directory, when the audit-purge tool service is
# enabled (COMPOSE_FILE names docker-compose.audit.yml, or one of its lines is set). The archives hold what was
# removed from the audit log: a directory and ids of their own, shared with no other service
check_audit_env() {
    enabled=0
    case "$(env_value COMPOSE_FILE)" in
        *docker-compose.audit.yml*) enabled=1 ;;
    esac
    for name in $AUDIT_ENV; do
        [ -z "$(env_value "$name")" ] || enabled=1
    done
    [ "$enabled" -eq 1 ] || return 0
    for name in $AUDIT_ENV; do
        [ -n "$(env_value "$name")" ] ||
            die "$name is not set in .env" "set $(printf '%s' "$AUDIT_ENV" | sed 's/ /, /g') as DEPLOYMENT.md, Audit retention, says (or remove docker-compose.audit.yml from COMPOSE_FILE and these lines)"
    done
    archive_dir=$(env_value AUDIT_ARCHIVE_DIR)
    [ -d "$archive_dir" ] ||
        die "the audit archive directory AUDIT_ARCHIVE_DIR=$archive_dir does not exist" "create it as DEPLOYMENT.md, Audit retention, says (install -d -m 0700 -o <AUDIT_UID> -g <AUDIT_GID> $archive_dir)"
    case "$archive_dir/" in
        "$(pwd)"/*) die "the audit archive directory AUDIT_ARCHIVE_DIR=$archive_dir is inside the project directory" "use a directory outside $(pwd) as DEPLOYMENT.md, Audit retention, says" ;;
    esac
    check_own_id AUDIT_UID "MEDIA_UID BACKUP_UID PKI_SIGNER_UID JWT_KEYS_UID" "the audit archive" watch-web-audit "Audit retention"
    check_own_id AUDIT_GID "MEDIA_GID PKI_SOCKET_GID BACKUP_GID JWT_KEYS_GID" "the audit archive" watch-web-audit "Audit retention"
}

# numeric_id VALUE: VALUE without leading zeros when it is a number (digits only), else empty (033 and 33 are one id)
numeric_id() {
    case "$1" in
        ''|*[!0-9]*) return 0 ;;
    esac
    printf '%s' "$1" | sed 's/^0*//; s/^$/0/'
}

# check_own_id NAME OTHERS WHAT ACCOUNT SECTION: the id in NAME is a number, not root, and not the id of another
# service named in OTHERS (where set; MEDIA_UID / MEDIA_GID unset are compose's default 10001), compared as numbers.
# WHAT is what the id owns ("the token keyring"), ACCOUNT the host account the runbook creates for it, SECTION the
# section of DEPLOYMENT.md that says how
check_own_id() {
    raw=$(env_value "$1")
    own=$(numeric_id "$raw")
    [ -n "$own" ] ||
        die "$1=$raw in .env is not a number" "set the numeric id of the own user or group of $3 (id -u $4, getent group $4) as DEPLOYMENT.md, $5, says"
    [ "$own" != 0 ] ||
        die "$1=$raw in .env: $3 would belong to root" "give it a user and group of its own ($4) as DEPLOYMENT.md, $5, says"
    for other in $2; do
        other_raw=$(env_value "$other")
        case "$other" in
            MEDIA_UID|MEDIA_GID) other_raw=${other_raw:-10001} ;;   # docker-compose.yml: ${MEDIA_UID:-10001}
        esac
        if [ -n "$other_raw" ] && [ "$(numeric_id "$other_raw")" = "$own" ]; then
            die "$1=$raw and $other=$other_raw in .env are one id: $3 must not share its ids with another service" "give it a user and group of its own ($4) as DEPLOYMENT.md, $5, says"
        fi
    done
}

check_compose_config() {
    if ! output=$(docker compose config -q 2>&1); then
        printf '%s\n' "$output" >&2
        die "docker compose config failed" "correct .env (the lines above name the variable), see RELEASE.md, Preconditions"
    fi
    say "  ok   docker compose config"
}

# check_image TAG: the image exists here; prints its revision and creation time
check_image() {
    if ! labels=$(docker image inspect "watch-web:$1" --format '{{index .Config.Labels "org.opencontainers.image.revision"}} {{index .Config.Labels "org.opencontainers.image.created"}}' 2>/dev/null); then
        die "image watch-web:$1 is not on this machine" "build it (deploy/release.sh build) or bring it with deploy/release.sh load <file>; docker image ls watch-web lists what is here"
    fi
    set -- "$1" $labels
    say "  ok   image watch-web:$1 (revision ${2:-unknown}, created ${3:-unknown})"
}

# schema_check TAG ROLE: the schema check of release TAG for ROLE, run from that image. Exit 3 when it refuses.
# An image older than the check (no schema_check module) is compared by its alembic head instead.
schema_check() {
    set +e
    output=$(WATCH_WEB_TAG="$1" docker $SCHEMA_CHECK check --role "$2" </dev/null 2>&1)
    code=$?
    set -e
    line=$(printf '%s\n' "$output" | grep -E '^(Schema check|SCHEMA CHECK FAILED)' | tail -n 1)
    case "$code" in
        0)
            say "  ok   schema: ${line:-passed}"
            return 0 ;;
        3)
            printf '%s\n' "$line" >&2
            return 3 ;;
    esac
    if printf '%s' "$output" | grep -q "No module named app.backend.cli.schema_check"; then
        legacy_schema_check "$1"
        return $?
    fi
    printf '%s\n' "$output" >&2
    die "the schema check of watch-web:$1 failed (exit $code)" "read the lines above; the database must be reachable with the values in .env"
}

# legacy_schema_check TAG: a release from before the schema check runs only on its own head
legacy_schema_check() {
    target_head=$(WATCH_WEB_TAG="$1" docker compose run --rm -T --no-deps --entrypoint python migrate -c \
        "from alembic.config import Config; from alembic.script import ScriptDirectory; print(ScriptDirectory.from_config(Config('alembic.ini')).get_current_head())" \
        </dev/null 2>/dev/null | tail -n 1)
    database=$(schema_status "$(current_tag)" | sed -n 's/^database_revision=//p')
    if [ -n "$target_head" ] && [ "$target_head" = "$database" ]; then
        say "  ok   schema: watch-web:$1 predates the schema check; its head $target_head is the database revision"
        return 0
    fi
    printf 'SCHEMA CHECK FAILED: watch-web:%s predates the schema check and knows %s; the database is at %s.\n' \
        "$1" "${target_head:-nothing}" "${database:-unknown}" >&2
    return 3
}

# schema_status TAG: the key=value lines of cli/schema_check status, run from that image
schema_status() {
    WATCH_WEB_TAG="$1" docker $SCHEMA_CHECK status </dev/null 2>/dev/null | grep -E '^[a-z_]+=' || true
}

# has_token_keys_tool TAG: release TAG has the token keyring tool (a release without it never reads the keyring)
has_token_keys_tool() {
    answer=$(WATCH_WEB_TAG="$1" docker $API_PYTHON -c "import importlib.util; print('token_keys_tool=' + ('yes' if importlib.util.find_spec('app.backend.cli.jwt_keys') else 'no'))" </dev/null 2>/dev/null | grep '^token_keys_tool=' | tail -n 1) || true
    case "$answer" in
        token_keys_tool=yes) return 0 ;;
        token_keys_tool=no) return 1 ;;
    esac
    die "watch-web:$1 did not say whether it has the token keyring tool" "run WATCH_WEB_TAG=$1 docker compose run --rm --no-deps -T --entrypoint python api -c 'import app' and read its error"
}

# check_token_keys TAG: release TAG reads the token keyring as its api will; a keyring the api would refuse at its
# start (missing, not initialised, unreadable for JWT_KEYS_GID, writable by others) stops here, before any change.
# A release without the tool never reads the keyring: nothing to check (deploy after a restore, rollback)
check_token_keys() {
    has_token_keys_tool "$1" || return 0
    keys_dir=$(env_value JWT_KEYS_DIR)
    set +e
    output=$(WATCH_WEB_TAG="$1" docker $API_PYTHON -m app.backend.cli.jwt_keys check </dev/null 2>&1)
    code=$?
    set -e
    if [ "$code" -ne 0 ]; then
        printf '%s\n' "$output" >&2
        die "watch-web:$1 cannot use the token keys in $keys_dir (exit $code)" "read the jwt_keys line above; DEPLOYMENT.md, Token keys (once: WATCH_WEB_TAG=$1 docker compose run --rm jwt-keys init; directory 0750 and files 0640, owner JWT_KEYS_UID, group JWT_KEYS_GID)"
    fi
    say "  ok   token keys: $keys_dir"
}

check_imgproxy() {
    image=$(env_value IMGPROXY_IMAGE)
    expected=$(env_value IMGPROXY_IMAGE_ID)
    [ -n "$image" ] || die "IMGPROXY_IMAGE is not set in .env" "set it as RELEASE.md, Pin imgproxy, says"
    [ -n "$expected" ] || die "IMGPROXY_IMAGE_ID is not set in .env" "set it as RELEASE.md, Pin imgproxy, says"
    actual=$(docker image inspect --format '{{.Id}}' "$image" 2>/dev/null) ||
        die "imgproxy image $image is not on this machine" "load it (deploy/release.sh load <file>) or docker pull $image on a connected machine"
    [ "$actual" = "$expected" ] ||
        die "imgproxy image $image has id $actual, .env says IMGPROXY_IMAGE_ID=$expected" "bring the pinned image (RELEASE.md, Pin imgproxy) or, after checking the new one, set IMGPROXY_IMAGE_ID to its id"
    say "  ok   imgproxy image id matches IMGPROXY_IMAGE_ID"
}

# same_bytes A B: the two files are byte for byte equal (cmp; cksum, which is POSIX, where cmp is missing)
same_bytes() {
    if command -v cmp >/dev/null 2>&1; then
        cmp -s "$1" "$2"
    else
        [ "$(cksum < "$1")" = "$(cksum < "$2")" ]
    fi
}

# host_values A B: A without the lines DEPLOYMENT.md, "Host nginx" ("Edit before reloading") makes per host, written to
# B: alias, root, client_body_temp_path, client_max_body_size, proxy_cache_path and the upstream servers on
# 127.0.0.1. The same sed runs on both sides of a comparison, so only another line differs.
HOST_VALUES='^[[:space:]]*(alias|root|client_body_temp_path|client_max_body_size|proxy_cache_path|server[[:space:]]+127\.0\.0\.1:)'
host_values() {
    sed -E "/$HOST_VALUES/d" "$1" > "$2"
}

# check_nginx_files: nginx-http.conf, nginx-app.conf and nginx-proxy.conf of the project directory against the
# installed copies. nginx-proxy.conf is compared byte for byte; the other two without the per-host lines
# (host_values). A difference is a WARNING with the diff (the names only where diff is missing): the api of a new
# release may need a location or a header the installed file lacks. A file the project directory does not have is not
# compared. Returns 1 when something differs.
check_nginx_files() {
    differing=0
    for pair in "nginx-http.conf:$NGINX_HTTP_INSTALLED:1" "nginx-app.conf:$NGINX_APP_INSTALLED:1" \
                "nginx-proxy.conf:$NGINX_PROXY_INSTALLED:0"; do
        repo=${pair%%:*}
        rest=${pair#*:}
        installed=${rest%:*}
        strip=${rest##*:}
        [ -f "$repo" ] || continue
        if [ ! -f "$installed" ]; then
            say "  WARNING nginx: $repo is not installed at $installed"
            differing=1
            continue
        fi
        left=$installed
        right=$repo
        if [ "$strip" -eq 1 ]; then
            left=$(mktemp)
            right=$(mktemp)
            host_values "$installed" "$left"
            host_values "$repo" "$right"
        fi
        if ! same_bytes "$left" "$right"; then
            say "  WARNING nginx: $installed differs from $repo"
            if command -v diff >/dev/null 2>&1; then
                diff -u "$left" "$right" | sed -n '1,80p' | sed 's/^/    /' || true
            fi
            differing=1
        fi
        if [ "$strip" -eq 1 ]; then
            rm -f "$left" "$right"
        fi
    done
    if [ "$differing" -eq 0 ]; then
        say "  ok   nginx files match the repository copy (per-host values ignored)"
        return 0
    fi
    say "  (install the repository copies and reload nginx: DEPLOYMENT.md, Host nginx; --strict refuses instead)"
    return 1
}

# nginx_files_gate: the check as a pre-flight line; --strict stops on a difference
nginx_files_gate() {
    if ! check_nginx_files && [ "$STRICT" -eq 1 ]; then
        die "an installed nginx file differs from the repository copy (--strict)" "copy the repository files to the host and reload nginx (DEPLOYMENT.md, Host nginx), or leave out --strict"
    fi
}

check_env_writable() {
    [ -f "$ENV_FILE" ] || die "no .env in $(pwd)" "copy .env.example to .env and fill it (DEPLOYMENT.md)"
    [ -w "$ENV_FILE" ] && [ -w . ] ||
        die ".env or its directory is not writable by $(operator)" "run release.sh as the owner of the project directory (sudo)"
    say "  ok   .env writable"
}

# check_backup: sets BACKUP (1: back up first); refuses without the service unless --no-backup
check_backup() {
    BACKUP=0
    if docker compose --profile tools config --services 2>/dev/null | grep -qx db-backup; then
        backup_dir=$(env_value BACKUP_DIR)
        free_mb=""
        if [ -n "$backup_dir" ]; then
            free_mb=$(df -Pk "$backup_dir" 2>/dev/null | awk 'NR == 2 { print int($4 / 1024) }')
        fi
        if [ -n "$free_mb" ] && [ "$free_mb" -lt "$MIN_FREE_MB" ]; then
            die "only $free_mb MB free in $backup_dir, the backup needs at least $MIN_FREE_MB MB" "free space (docker builder prune -af; old backups: docker compose run --rm db-backup prune) or set RELEASE_MIN_FREE_MB"
        fi
        say "  ok   backup service configured, ${free_mb:-unknown} MB free in ${backup_dir:-BACKUP_DIR}"
        BACKUP=1
    elif [ "$NO_BACKUP" -eq 1 ]; then
        say "  --   no backup service (--no-backup): the deploy makes no backup"
    else
        die "the backup service db-backup is not configured" "enable docker-compose.backup.yml in COMPOSE_FILE (BACKUPS.md), or deploy with --no-backup after taking a backup yourself"
    fi
}

# ---------------------------------------------------------------- waiting

# wait_healthy TAG: every service running, healthy where it has a healthcheck, watch-web services on TAG
wait_healthy() {
    deadline=$(( $(date +%s) + WAIT_SECONDS ))
    while :; do
        states=$(docker compose ps --format '{{.Service}}|{{.Image}}|{{.State}}|{{.Health}}' 2>/dev/null || true)
        pending=$(printf '%s\n' "$states" | awk -F'|' -v image="watch-web:$1" '
            NF < 3 { next }
            { seen = 1 }
            $3 != "running" || ($4 != "" && $4 != "healthy") { print $1 " " $3 ($4 != "" ? " " $4 : ""); next }
            $2 ~ /^watch-web:/ && $2 != image { print $1 " still on " $2 }
            END { if (!seen) print "no services" }
        ')
        if [ -z "$pending" ]; then
            printf '%s\n' "$states" | awk -F'|' 'NF >= 3 { printf "  %-14s %-40s %s %s\n", $1, $2, $3, $4 }'
            return 0
        fi
        if [ "$(date +%s)" -ge "$deadline" ]; then
            say "Not ready after ${WAIT_SECONDS} s:"
            printf '%s\n' "$pending" | sed 's/^/  /'
            return 1
        fi
        sleep "$POLL_SECONDS"
    done
}

# ---------------------------------------------------------------- commands

cmd_build() {
    git rev-parse HEAD >/dev/null 2>&1 || die "$(pwd) is not a git checkout" "run build in the source checkout on the build machine"
    if [ -n "$(git status --porcelain)" ]; then
        die "the working tree has uncommitted changes" "commit or stash them: a tag names exactly one commit"
    fi
    revision=$(git rev-parse HEAD)
    short=$(printf '%s' "$revision" | cut -c1-7)
    day=$(TZ=UTC git show -s --date=format-local:%Y.%m.%d --format=%cd HEAD)
    created=$(TZ=UTC git show -s --date=format-local:%Y-%m-%dT%H:%M:%SZ --format=%cd HEAD)
    tag="$day-$short"
    if [ "$REBUILD" -eq 0 ] && docker image inspect "watch-web:$tag" >/dev/null 2>&1; then
        say "watch-web:$tag exists already (built from $revision); --rebuild builds it again."
        return 0
    fi
    say "Building watch-web:$tag from $revision (committed $created)"
    if [ "$DRY_RUN" -eq 1 ]; then
        say "Dry run: docker build --build-arg WATCH_WEB_VERSION=$tag ... -t watch-web:$tag ."
        return 0
    fi
    docker build --build-arg "WATCH_WEB_VERSION=$tag" --build-arg "WATCH_WEB_REVISION=$revision" \
        --build-arg "WATCH_WEB_CREATED=$created" -t "watch-web:$tag" . ||
        die "docker build failed" "read the build output above"
    say "Built watch-web:$tag"
    say "Next: deploy/release.sh save $tag watch-web-$tag.tgz (air-gapped server) or deploy/release.sh deploy $tag"
}

cmd_status() {
    check_project_dir
    tag=$(current_tag)
    say "Release in .env: WATCH_WEB_TAG=${tag:-<not set>}"
    say "Services:"
    docker compose ps --all --format '{{.Service}}|{{.Image}}|{{.State}}|{{.Health}}' 2>/dev/null |
        awk -F'|' 'NF >= 3 { printf "  %-14s %-40s %s %s\n", $1, $2, $3, $4 }' || true
    if [ -n "$tag" ]; then
        say "Schema (from watch-web:$tag):"
        status_lines=$(schema_status "$tag")
        if [ -n "$status_lines" ]; then
            printf '%s\n' "$status_lines" | sed 's/^/  /'
        else
            say "  (no answer: watch-web:$tag predates the schema check, or the database is unreachable)"
        fi
    fi
    if [ -n "$(env_value IMGPROXY_IMAGE)" ]; then
        ( check_imgproxy ) || true
    fi
    say "nginx files:"
    nginx_files_gate
    say "History (last 5):"
    if [ -f "$HISTORY" ]; then
        tail -n 5 "$HISTORY" | sed 's/^/  /'
    else
        say "  (none yet)"
    fi
}

cmd_deploy() {
    tag=$1
    check_project_dir
    old=$(current_tag)
    say "Checks:"
    check_docker
    check_token_keys_env "$tag"
    check_audit_env
    check_compose_config
    nginx_files_gate
    check_image "$tag"
    check_media_root "$tag"
    schema_check "$tag" migrate || exit 3
    check_token_keys "$tag"
    check_imgproxy
    check_env_writable
    check_backup
    say "Plan (running release ${old:-none}):"
    if [ "$BACKUP" -eq 1 ]; then
        say "  1. back up the database (label pre-upgrade, kept 90 days), a few minutes"
    else
        say "  1. back up the database: skipped (--no-backup)"
    fi
    say "  2. migrate the database with the new release while the old one keeps serving"
    say "  3. set WATCH_WEB_TAG=$tag in .env (old file kept as .env.bak)"
    say "  4. restart the services on the new release (about 30 s without service)"
    say "  5. wait until every service is healthy (up to $WAIT_SECONDS s while the api finishes its start)"
    dry_run_stop
    confirm

    backup_id=none
    if [ "$BACKUP" -eq 1 ]; then
        say "1. Backing up the database..."
        if ! backup_out=$(docker compose run --rm -T db-backup create --label pre-upgrade </dev/null); then
            printf '%s\n' "$backup_out" >&2
            history_line "deploy ${old:-none} -> $tag failed step=backup"
            die "the backup failed, nothing was changed" "read the line above (BACKUPS.md lists the codes), correct it and deploy again"
        fi
        backup_id=$(printf '%s\n' "$backup_out" | tail -n 1)
        say "   backup $backup_id"
    fi
    say "2. Migrating the database with watch-web:$tag..."
    if ! WATCH_WEB_TAG="$tag" docker compose run --rm -T migrate </dev/null; then
        history_line "deploy ${old:-none} -> $tag failed step=migrate backup=$backup_id"
        die "the migration failed; the running release keeps serving" "read the migration log above; the database is at the last revision that completed (deploy/release.sh status), restore $backup_id only if the release cannot run on it (RELEASE.md, Restore the database)"
    fi
    say "3. Setting WATCH_WEB_TAG=$tag in .env"
    write_env_tag "$tag"
    say "4. Restarting the services on watch-web:$tag..."
    if ! docker compose up -d; then
        history_line "deploy ${old:-none} -> $tag failed step=up backup=$backup_id"
        die "docker compose up failed on the new release" "roll back with deploy/release.sh rollback, then read docker compose logs" 5
    fi
    say "5. Waiting until every service is healthy..."
    if ! wait_healthy "$tag"; then
        history_line "deploy ${old:-none} -> $tag failed step=wait backup=$backup_id"
        die "the new release is not healthy after $WAIT_SECONDS s" "roll back with deploy/release.sh rollback, then read docker compose logs api media-worker" 5
    fi
    history_line "deploy ${old:-none} -> $tag ok backup=$backup_id"
    say "Deployed watch-web:$tag (backup $backup_id). Verify: RELEASE.md, Verify."
}

cmd_rollback() {
    check_project_dir
    current=$(current_tag)
    [ -n "$current" ] || die "WATCH_WEB_TAG is not set in .env" "set it to the release that runs (RELEASE.md, Adopt release.sh)"
    [ -f "$HISTORY" ] || die "no $HISTORY: release.sh never deployed here" "deploy the wanted release with deploy/release.sh deploy <tag>"
    # The last deploy that switched to the current release from another one, ok or failed while starting (a failed
    # deploy has set .env already and its Fix line says rollback); a redeploy of the same tag (B -> B) is skipped
    found=$(awk -v cur="$current" '$2 == "deploy" && $5 == cur && $3 != cur { line = $0 } END { print line }' "$HISTORY")
    [ -n "$found" ] || die "no deploy to $current from another release in $HISTORY" "deploy the wanted release with deploy/release.sh deploy <tag>"
    target=$(printf '%s\n' "$found" | awk '{ print $3 }')
    backup_id=$(printf '%s\n' "$found" | sed -n 's/.* backup=\([^ ]*\).*/\1/p')
    [ "$target" != "none" ] ||
        die "$current was deployed over a release release.sh did not know" "follow RELEASE.md, Adopt release.sh on a running server, or restore backup ${backup_id:-of that deploy}"
    say "Checks:"
    check_docker
    check_token_keys_env "$current"
    check_audit_env
    check_compose_config
    check_image "$target"
    check_media_root "$target" rollback
    if ! schema_check "$target" api; then
        die "watch-web:$target does not run on the database's schema (a contract migration came after it): a rollback needs the database restore" "RELEASE.md, Restore the database; the backup of that deploy is ${backup_id:-none}" 3
    fi
    # A rollback never migrates: a target that would migrate at its start is newer than the database (after a restore)
    case "$line" in
        *" migrates it to "*)
            die "watch-web:$target would migrate the database at its start, and a rollback never migrates" "deploy/release.sh deploy $target (it backs up first) if that is what you want" 3 ;;
    esac
    check_token_keys "$target"
    check_env_writable
    say "Plan (running release $current):"
    say "  1. set WATCH_WEB_TAG=$target in .env (old file kept as .env.bak); no backup, no migration"
    say "  2. restart the services on watch-web:$target (about 30 s without service)"
    say "  3. wait until every service is healthy (up to $WAIT_SECONDS s)"
    dry_run_stop
    confirm
    say "1. Setting WATCH_WEB_TAG=$target in .env"
    write_env_tag "$target"
    say "2. Restarting the services on watch-web:$target..."
    if ! docker compose up -d; then
        history_line "rollback $current -> $target failed step=up"
        die "docker compose up failed on $target" "deploy/release.sh deploy $current goes back to the release before the rollback" 5
    fi
    say "3. Waiting until every service is healthy..."
    if ! wait_healthy "$target"; then
        history_line "rollback $current -> $target failed step=wait"
        die "watch-web:$target is not healthy after $WAIT_SECONDS s" "read docker compose logs api media-worker; deploy/release.sh deploy $current goes back" 5
    fi
    history_line "rollback $current -> $target ok"
    say "Rolled back to watch-web:$target."
}

cmd_prune() {
    check_project_dir   # without .env and the history nothing protects the release in use or the rollback target
    tags=$(docker image ls watch-web --format '{{.Tag}}' | grep -v '^<none>$' || true)
    keep_list=$(
        printf '%s\n' "$tags" | head -n "$KEEP"
        current_tag
        if [ -f "$HISTORY" ]; then
            tail -n "$KEEP" "$HISTORY" | awk '{ print $3; print $5 }'
        fi
    )
    remove=""
    for tag in $tags; do
        if ! printf '%s\n' "$keep_list" | grep -qx "$tag"; then
            remove="$remove $tag"
        fi
    done
    if [ -z "$remove" ]; then
        say "Nothing to remove (kept: the newest $KEEP, the tag in .env, the last $KEEP history lines)."
        return 0
    fi
    say "Plan: remove these images (kept: the newest $KEEP, the tag in .env, the last $KEEP history lines):"
    for tag in $remove; do
        say "  watch-web:$tag"
    done
    dry_run_stop
    confirm
    for tag in $remove; do
        docker image rm "watch-web:$tag" || say "  could not remove watch-web:$tag (a container uses it?)"
    done
}

cmd_save() {
    tag=$1
    file=$2
    image=${IMGPROXY_IMAGE:-$(env_value IMGPROXY_IMAGE)}
    [ -n "$image" ] || die "IMGPROXY_IMAGE is not set (environment or .env)" "IMGPROXY_IMAGE=ghcr.io/imgproxy/imgproxy:<version> deploy/release.sh save $tag $file"
    docker image inspect "watch-web:$tag" >/dev/null 2>&1 ||
        die "image watch-web:$tag is not on this machine" "build it first (deploy/release.sh build)"
    say "Writing watch-web:$tag and $image to $file..."
    if [ "$DRY_RUN" -eq 1 ]; then
        say "Dry run: nothing written."
        return 0
    fi
    docker image inspect "$image" >/dev/null 2>&1 ||
        die "imgproxy image $image is not on this machine" "docker pull $image, then save again"
    # A pipeline answers gzip's status: a failure of docker save is written down beside the archive instead
    rm -f "$file.failed"
    { docker save "watch-web:$tag" "$image" || : > "$file.failed"; } | gzip > "$file" || : > "$file.failed"
    if [ -e "$file.failed" ]; then
        rm -f "$file" "$file.failed" "$file.sha256"
        die "docker save failed, nothing was written" "check that $image is pulled (docker pull $image) and that there is room for $file"
    fi
    ( cd "$(dirname "$file")" && sha256sum "$(basename "$file")" > "$(basename "$file").sha256" )
    say "Wrote $file and $file.sha256. Copy both to the server, then: deploy/release.sh load $(basename "$file")"
}

cmd_load() {
    file=$1
    [ -f "$file" ] || die "no file $file" "copy the archive and its .sha256 next to each other"
    [ -f "$file.sha256" ] || die "no $file.sha256 next to $file" "copy the .sha256 file written by deploy/release.sh save too"
    ( cd "$(dirname "$file")" && sha256sum -c "$(basename "$file").sha256" >/dev/null 2>&1 ) ||
        die "the checksum of $file does not match $file.sha256" "copy the archive again (it was damaged on the way)"
    say "Checksum ok; loading $file..."
    if [ "$DRY_RUN" -eq 1 ]; then
        say "Dry run: nothing loaded."
        return 0
    fi
    gunzip -c "$file" | docker load || die "docker load failed" "read the lines above; check free space with df -h /var/lib/docker"
    say "Loaded. Image ids: docker image ls watch-web; imgproxy: docker image inspect --format '{{.Id}}' <IMGPROXY_IMAGE>"
}

# ---------------------------------------------------------------- arguments

command=""
args=""
while [ $# -gt 0 ]; do
    case "$1" in
        --yes|-y) YES=1 ;;
        --dry-run) DRY_RUN=1 ;;
        --no-backup) NO_BACKUP=1 ;;
        --rebuild) REBUILD=1 ;;
        --strict) STRICT=1 ;;
        --keep)
            [ $# -ge 2 ] || usage
            KEEP=$2
            shift
            case "$KEEP" in ''|*[!0-9]*) usage ;; esac ;;
        -h|--help) usage ;;
        -*) usage ;;
        *)
            if [ -z "$command" ]; then
                command=$1
            else
                args="$args $1"
            fi ;;
    esac
    shift
done

# shellcheck disable=SC2086
set -- $args
case "$command" in
    build) [ $# -eq 0 ] || usage; cmd_build ;;
    status) [ $# -eq 0 ] || usage; cmd_status ;;
    deploy) [ $# -eq 1 ] || usage; cmd_deploy "$1" ;;
    rollback) [ $# -eq 0 ] || usage; cmd_rollback ;;
    prune) [ $# -eq 0 ] || usage; cmd_prune ;;
    save) [ $# -eq 2 ] || usage; cmd_save "$1" "$2" ;;
    load) [ $# -eq 1 ] || usage; cmd_load "$1" ;;
    *) usage ;;
esac
