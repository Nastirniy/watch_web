"""nginx is the control point for client certificates: the files must keep it that way.

POST /auth/login trusts X-SSL-Client-* in production. They are safe only because nginx verifies the certificate
(ssl_verify_client) and sets those headers itself in every location that reaches the API, replacing whatever the
client sent. nginx copies proxy_set_header from the server level only into locations that set none of their
own, so each API location must include the proxy snippet.
"""
import inspect
import re

import pytest
import yaml

from app.backend.api.v1 import V1
from app.backend.api.v1.auth import login
from app.backend.api.v1.models.request.observations import IDEMPOTENCY_KEY
from app.backend.config import EventsConfig, settings
from app.backend.enums.routes import AuthRoutes, EventRoutes, SystemRoutes
from app.backend.services.files.formats import hard_limit_bytes
from app.backend.services.files.serve import NGINX_ADDED_HEADERS
from app.backend.services.media.image_access import MEDIA_IMAGE_URI_HEADER
from app.main import fastapi_app
from tests.nginx_helpers import (
    MEDIA_IMAGE_MAP,
    NGINX_APP_CONF,
    media_image_id_of,
    nginx_blocks,
    nginx_directives,
    nginx_location_body,
)
from tests.paths import PROJECT_ROOT

ROOT = PROJECT_ROOT
PROXY = (ROOT / "nginx-proxy.conf").read_text(encoding="utf-8")
HTTP = (ROOT / "nginx-http.conf").read_text(encoding="utf-8")
SERVERS = (ROOT / "nginx.conf").read_text(encoding="utf-8")
E2E_HTTP = (ROOT / "tests/docker/nginx-http.test.conf").read_text(encoding="utf-8")
E2E_SERVER = (ROOT / "tests/docker/nginx-server.test.conf").read_text(encoding="utf-8")
E2E_COMPOSE = (ROOT / "tests/docker/compose.test.yml").read_text(encoding="utf-8")

APP_SNIPPET = "/etc/nginx/snippets/watch-web-app.conf"
PROXY_SNIPPET = "/etc/nginx/snippets/watch-web-proxy.conf"


def _certificate_headers() -> set[str]:
    """The headers the login route reads: FastAPI turns x_ssl_client_dn into x-ssl-client-dn"""
    return {name.replace("_", "-") for name in inspect.signature(login).parameters if name.startswith("x_ssl_client_")}


def test_proxy_snippet_sets_every_certificate_header_from_nginx_variables():
    expected = {
        "x-ssl-client-verify": "$ssl_client_verify",
        "x-ssl-client-dn": "$ssl_client_s_dn",
        "x-ssl-client-serial": "$ssl_client_serial",
        "x-ssl-client-fingerprint": "$ssl_client_fingerprint",
    }
    assert set(expected) == _certificate_headers(), "the login route reads other headers than nginx sets"
    found = {name.lower(): value for name, value in re.findall(r"proxy_set_header (X-SSL-Client-\S+) (\S+);", nginx_directives(PROXY))}
    assert found == expected


def test_the_api_location_passes_the_idempotency_key_through():
    """POST /api/v1/observations/create reads Idempotency-Key (API.md "Creating an observation"): nginx passes every
    request header of the client unless told otherwise; nothing here may drop or clear it (a header with an
    underscore would be dropped, this one has none)"""
    assert "_" not in IDEMPOTENCY_KEY
    body = nginx_location_body(NGINX_APP_CONF, "/api/")
    assert "proxy_pass http://watch_web_api" in body
    for text in (NGINX_APP_CONF, PROXY, HTTP, SERVERS):
        directives = nginx_directives(text).lower()
        assert "proxy_pass_request_headers off" not in directives
        assert f"proxy_set_header {IDEMPOTENCY_KEY.lower()}" not in directives


API_UPSTREAMS = ("proxy_pass http://watch_web_api", "proxy_pass http://watch_web_events")


def _api_locations() -> list[tuple[str, str]]:
    """The locations a client reaches that proxy to the API, the events upstream included (internal and named
    locations are reached only from another location)"""
    return [(header, body) for header, body in nginx_blocks(NGINX_APP_CONF, "location")
            if any(upstream in body for upstream in API_UPSTREAMS) and not header.startswith("@")
            and "internal;" not in body]


def _matches(header: str, path: str) -> bool:
    """nginx prefix, exact and regular expression locations"""
    parts = header.split()
    if parts[0] == "=":
        return path == parts[1]
    if parts[0] in ("~", "~*"):
        return re.search(parts[1], path, re.IGNORECASE if parts[0] == "~*" else 0) is not None
    return path.startswith(parts[-1])


def test_every_api_location_includes_the_proxy_snippet():
    api_locations = _api_locations()
    assert {header for header, _ in api_locations} >= {"/api/", "/api/v1/media/nginx-upload", "^~ /api/v1/media/uploads"}
    for header, body in api_locations:
        assert f"include {PROXY_SNIPPET};" in body, f"location {header} reaches the API without the certificate headers"


# Routes only nginx asks, from an internal location (a subrequest): no location a client reaches claims them
NGINX_ONLY_ROUTES = {SystemRoutes.MEDIA_IMAGE_ACCESS.value: "= /_media_image_auth"}


def test_every_api_route_reaches_the_api():
    """The locations claim the API's paths only, so "/" stays free for the web client; none may be missed"""
    headers = [header for header, _ in _api_locations()]
    assert "/" not in headers, "/ belongs to the server block (the web client), not to the API"
    for route in fastapi_app.routes:
        if route.path in NGINX_ONLY_ROUTES:
            continue
        path = re.sub(r"\{[^}]+\}", "1", route.path)
        assert any(_matches(header, path) for header in headers), f"no nginx location proxies {route.path} to the API"


def test_routes_only_nginx_asks_are_claimed_by_no_public_location():
    """GET /internal/media-images/{media_id} answers without a token: only the internal location reaches it"""
    paths = {route.path for route in fastapi_app.routes}
    headers = [header for header, _ in _api_locations()]
    for template, location in NGINX_ONLY_ROUTES.items():
        assert template in paths
        assert not any(_matches(header, re.sub(r"\{[^}]+\}", "1", template)) for header in headers), template
        body = nginx_location_body(NGINX_APP_CONF, location)
        assert "internal;" in body and f"include {PROXY_SNIPPET};" in body
        target = re.search(r"proxy_pass http://watch_web_api(\S+);", body).group(1)
        assert target == re.sub(r"\{[^}]+\}", "$media_image_id", template), target


def test_every_api_location_serves_a_route():
    """A location for a path the API no longer answers would hide that path from the web client"""
    paths = [re.sub(r"\{[^}]+\}", "1", route.path) for route in fastapi_app.routes]
    stale = [header for header, _ in _api_locations() if not any(_matches(header, path) for path in paths)]
    assert not stale, f"nginx locations without an API route: {stale}"


def test_production_server_requires_a_verified_client_certificate():
    servers = nginx_blocks(SERVERS, "server")
    tls = [body for _, body in servers if "listen 443 ssl" in body]
    assert len(tls) == 1
    for directive in ("ssl_verify_depth 1;", "ssl_crl ", "/etc/letsencrypt/live/"):
        assert directive in tls[0], directive
    for directive in ("ssl_verify_client on;", "ssl_client_certificate ", "ssl_crl ", f"include {APP_SNIPPET};"):
        assert directive in tls[0], directive
    # every other server only redirects to it: no location is ever served without TLS
    for _, body in servers:
        if "listen 443 ssl" not in body:
            assert "return 301 https://" in body and "include" not in body and "location" not in body


def test_production_compose_does_not_prewarm_through_nginx():
    """Pre-warming asks nginx for a thumbnail without a client certificate, and nginx.conf serves nothing without
    one: port 80 only redirects, 443 refuses the request. docker-compose.yml pointed it at http://127.0.0.1:80, so
    every upload made a request that could only answer 301 (found on the test server, 2026-10-19)"""
    api = yaml.safe_load((ROOT / "docker-compose.yml").read_text(encoding="utf-8"))["services"]["api"]["environment"]
    assert api.get("MYSETTINGS_STORAGE__THUMBNAIL__PREWARM") == "false"
    assert "MYSETTINGS_STORAGE__IMGPROXY__PREWARM_BASE_URL" not in api
    # the plain http e2e stack has a server pre-warming can reach, and keeps it on
    e2e = yaml.safe_load(E2E_COMPOSE)["services"]["api"]["environment"]
    assert e2e.get("MYSETTINGS_STORAGE__IMGPROXY__PREWARM_BASE_URL") == "http://nginx"
    assert e2e.get("MYSETTINGS_STORAGE__THUMBNAIL__PREWARM", "true") != "false"


def test_e2e_stack_runs_the_production_locations():
    assert f"include {APP_SNIPPET};" in nginx_directives(E2E_SERVER)
    assert f"../../nginx-app.conf:{APP_SNIPPET}:ro" in E2E_COMPOSE
    assert f"../../nginx-proxy.conf:{PROXY_SNIPPET}:ro" in E2E_COMPOSE


# ------------------------------------------------------------------ the API decides, nginx is the safety net

def _without_blocks(text: str, keyword: str) -> str:
    """The configuration without its `keyword ... { ... }` blocks: what applies at the level of the file"""
    text = nginx_directives(text)
    for header, body in nginx_blocks(text, keyword):
        text = text.replace(f"{keyword} {header} {{{body}}}", "")
    return text


def _size(value: str) -> int:
    number, unit = re.fullmatch(r"(\d+)([kKmMgG]?)", value).groups()
    return int(number) * {"": 1, "k": 1024, "m": 1024 ** 2, "g": 1024 ** 3}[unit.lower()]


def _body_limit(text: str) -> int:
    return _size(re.search(r"client_max_body_size (\S+);", text).group(1))


def test_nginx_body_limits_sit_above_the_api_limits():
    """Where nginx and the API check the same size, an equal limit let nginx answer first with its own HTML 413:
    the client never got the API's upload_chunk_too_large / media_file_too_large with their params"""
    assert _body_limit(_without_blocks(NGINX_APP_CONF, "location")) > hard_limit_bytes()
    uploads = dict(nginx_blocks(NGINX_APP_CONF, "location"))["^~ /api/v1/media/uploads"]
    assert _body_limit(uploads) > settings.storage.upload.max_chunk_bytes


def test_resumable_chunks_are_not_held_to_a_small_http2_window():
    """Over HTTP/2 nginx opens an unbuffered body's window by client_body_buffer_size per round trip: the default
    (16k) held a chunk to about 2 MB/s at 30 ms of latency (L1, 2026-12-15). The chunk location reads its body
    unbuffered with a buffer of at least 1 MB, and no larger than a chunk"""
    uploads = dict(nginx_blocks(NGINX_APP_CONF, "location"))["^~ /api/v1/media/uploads"]
    assert "proxy_request_buffering off;" in uploads
    size = _size(re.search(r"client_body_buffer_size (\S+);", uploads).group(1))
    assert 1024 ** 2 <= size <= settings.storage.upload.max_chunk_bytes


# ------------------------------------------------------------------ one request id from nginx to the API log

REQUEST_ID_ANSWER = "add_header X-Request-ID $request_id always;"


def test_nginx_hands_its_request_id_to_the_api():
    proxy = nginx_directives(PROXY)
    assert "proxy_set_header X-Request-ID $request_id;" in proxy, "replaces whatever the client sent"
    assert "proxy_hide_header X-Request-ID;" in proxy, "one X-Request-ID in a response: the one nginx adds"


def test_every_response_of_nginx_carries_the_request_id():
    """nginx's own errors too (always): an HTML 413 or 502 belongs to the infrastructure, and its request id is
    what finds it in the access log"""
    assert REQUEST_ID_ANSWER in _without_blocks(NGINX_APP_CONF, "location")
    for header, body in nginx_blocks(NGINX_APP_CONF, "location"):
        if "add_header" in body:   # a location with add_header of its own inherits none of the server's
            assert REQUEST_ID_ANSWER in body, f"location {header} answers without X-Request-ID"


def _imgproxy_locations() -> dict[str, str]:
    return {header: body for header, body in nginx_blocks(NGINX_APP_CONF, "location") if "proxy_pass http://imgproxy" in body}


def _public_thumbnails_location() -> str:
    return f"^~ {settings.storage.imgproxy.public_prefix.rstrip('/')}/"


def test_public_thumbnail_urls_have_their_location():
    """The API builds public URLs from settings.storage.imgproxy.public_prefix; nginx must serve exactly that path"""
    assert _public_thumbnails_location() in _imgproxy_locations()


def test_public_thumbnail_links_stop_working_at_their_expiry():
    """Public thumbnail URLs carry exp:, which only imgproxy checks, on a cache miss: a cached copy kept answering
    for 30 days after the expiry. imgproxy caps the max-age of such a response at exp:, so the cache follows that
    header and never serves a stale copy (a stale copy is an expired link)"""
    public = _imgproxy_locations()[_public_thumbnails_location()]
    ignored = re.search(r"proxy_ignore_headers ([^;]+);", public)
    assert ignored is None or "Cache-Control" not in ignored.group(1).split()
    for args in re.findall(r"proxy_cache_valid ([^;]+);", public):
        codes = args.split()[:-1]   # no code means 200 301 302
        assert codes and not {"200", "any"} & set(codes), f"proxy_cache_valid {args} outlives exp:"
    assert "proxy_cache_use_stale" not in public


MEDIA_IMAGE_AUTH = "= /_media_image_auth"


def test_a_public_media_image_is_served_only_while_its_media_is_live():
    """The owner's rule (2026-12-15): a link stops when its media is archived. auth_request runs in the access phase,
    before proxy_cache looks up the render in the content phase, so a cached image too is served only after the
    check; a URI without the media id is refused before any request"""
    public = _imgproxy_locations()[_public_thumbnails_location()]
    assert public.index('if ($media_image_id = "") { return 404; }') < public.index("auth_request /_media_image_auth;")
    assert "error_page 403 = @media_image_gone;" in public
    assert nginx_location_body(NGINX_APP_CONF, "@media_image_gone").strip() == "return 404;"
    assert "proxy_intercept_errors" not in public, "imgproxy's own refusals (signature, expiry) pass as they are"
    names = re.findall(r"add_header (\S+) ", public)
    assert len(names) == len(set(names)), names
    assert REQUEST_ID_ANSWER in public


def test_the_media_image_check_gets_the_uri_and_is_cached_30_s_per_uri():
    """The API checks the URI's signature before the database: keyed by the media id alone, a forged URI would get
    the cached answer of a signed one (and imgproxy's 403 would tell a live id from a gone one)"""
    body = nginx_location_body(NGINX_APP_CONF, MEDIA_IMAGE_AUTH)
    assert "internal;" in body and f"include {PROXY_SNIPPET};" in body
    assert "proxy_cache media_image_auth;" in body and "proxy_cache_lock on;" in body
    assert "proxy_cache_key $request_uri;" in body, "per URI: a forged URI never shares the answer of a signed one"
    assert f"proxy_set_header {MEDIA_IMAGE_URI_HEADER} $request_uri;" in body
    assert re.findall(r"proxy_cache_valid [^;]+;", body) == ["proxy_cache_valid 204 404 30s;"]
    assert "proxy_pass_request_body off;" in body and 'proxy_set_header Content-Length "";' in body
    assert 'proxy_set_header Authorization "";' in body
    assert "proxy_ignore_headers Cache-Control Expires Set-Cookie;" in body
    assert "proxy_intercept_errors on;" in body and "error_page 404 = @media_image_refused;" in body
    assert nginx_location_body(NGINX_APP_CONF, "@media_image_refused").strip() == "return 403;"
    assert "add_header" not in body


def test_the_media_image_map_and_cache_zone_live_at_http_level_in_both_stacks():
    maps = []
    for name, text in (("nginx-http.conf", HTTP), ("nginx-http.test.conf", E2E_HTTP)):
        flat = nginx_directives(text)
        assert "keys_zone=media_image_auth:" in flat, name
        maps.append(dict(nginx_blocks(text, "map"))[MEDIA_IMAGE_MAP])
    assert maps[0] == maps[1], "the e2e stack reads the id like production"
    assert settings.storage.imgproxy.public_prefix.rstrip("/") == "/media-images", "the map names the prefix"


@pytest.mark.parametrize("uri", [
    "/media-images/SIG/rs:fit:300:300:0:0/q:85/exp:1/c291cmNl.webp",               # no id: the old shape
    "/media-images/SIG/rs:fit:300:300:0:0/cb:5/c291cmNl.webp",                      # the id not first
    "/media-images/SIG/cb:5/rs:fit:300:300:0:0/c291cmNl.webp?x=1",                  # a query
    "/media-images/SIG/cb:5/rs:fit:300:300:0:0/c291%63mNl.webp",                    # percent-encoding
    "/media-images/SIG/cb:5/../../OTHER/cb:6/rs:fit:300:300:0:0/c291cmNl.webp",     # dot segments
    "/media-images/SIG/cb:5/./rs:fit:300:300:0:0/c291cmNl.webp",
    "/media-images/SIG/cb:5//rs:fit:300:300:0:0/c291cmNl.webp",                     # an empty segment
    "/media-images/SIG/cb:5/rs:fit:300:300:0:0/c291cmNl..webp",
    "/media-images/SIG/cb:x5/rs:fit:300:300:0:0/c291cmNl.webp",
    "/media-images//SIG/cb:5/rs:fit:300:300:0:0/c291cmNl.webp",
    "/media-images/SIG/cb:5",
])
def test_nginx_reads_a_media_id_only_from_the_strict_shape(uri):
    """Read from the request line: with %, dot segments or empty segments the URI nginx serves (normalised) could
    differ from the one the id was read from, and name one media while rendering another"""
    assert media_image_id_of(uri) is None


def test_nginx_reads_the_media_id_of_the_shape_the_api_builds():
    assert media_image_id_of("/media-images/SIG_-x/cb:42/rs:fit:300:300:0:0/q:85/exp:1/c291cmNl.webp") == 42
    assert media_image_id_of("/media-images/unsafe/cb:42-1700000000/rs:fit:0:0:0:0/exp:1/c291cmNl.jpg") == 42
    assert media_image_id_of("/media-images/SIG/cb:42/rs:fit:300:300:0:0/q:85/exp:1/c291cmNl") == 42


def test_a_thumbnail_answer_carries_one_cache_control():
    """imgproxy's own Cache-Control (public, its max-age) came next to the one nginx adds: two conflicting headers"""
    for header, body in _imgproxy_locations().items():
        assert "proxy_hide_header Cache-Control;" in body, f"location {header} passes imgproxy's Cache-Control on"


def test_a_thumbnail_answer_carries_one_request_id():
    """imgproxy answers an X-Request-Id of its own: next to nginx's the client got two ids, the second found in no
    log of ours (live, nginx 1.27.5 and imgproxy 3.31.4, 2026-12-16)"""
    for header, body in _imgproxy_locations().items():
        assert "proxy_hide_header X-Request-ID;" in body, f"location {header} passes imgproxy's X-Request-Id on"


def test_the_access_log_records_the_request_id():
    formats = [re.search(r"log_format watch_web (.*?);", nginx_directives(text)) for text in (HTTP, E2E_HTTP)]
    assert all(found and "$request_id" in found.group(1) for found in formats)
    assert formats[0].group(1) == formats[1].group(1), "the e2e stack logs like production"
    assert re.search(r"access_log \S+ watch_web;", _without_blocks(NGINX_APP_CONF, "location"))


def test_offloaded_upload_bodies_are_deleted_by_nginx_after_the_api_answered():
    """A body refused before the handler runs (401, 422, API down) is deleted by nginx (`clean`), never left for a
    sweep; nginx waits for the API's answer even when the client leaves, so a running store keeps its file"""
    [(_, body)] = [b for b in nginx_blocks(NGINX_APP_CONF, "location") if b[0].endswith("/api/v1/media/nginx-upload")]
    assert re.search(r"client_body_in_file_only clean;", body)
    assert re.search(r"proxy_ignore_client_abort on;", body)


def test_upload_temp_path_agrees_with_the_api_setting():
    """The API accepts X-File-Name only inside storage.nginx_upload_temp_path: nginx must write there"""
    declared = re.findall(r"client_body_temp_path\s+(\S+)", nginx_directives(NGINX_APP_CONF))
    assert declared == [settings.storage.nginx_upload_temp_path]
    assert f"{settings.storage.nginx_upload_temp_path}" in E2E_COMPOSE
    assert "NGINX_UPLOAD_TEMP" in (ROOT / "docker-compose.yml").read_text(encoding="utf-8")


def test_nginx_replaces_the_client_forwarded_for_with_the_peer_address():
    """$proxy_add_x_forwarded_for appends to what the client sent, and uvicorn takes the leftmost entry as the
    client: a forged X-Forwarded-For would become request.client.host"""
    proxy = nginx_directives(PROXY)
    assert "proxy_set_header X-Forwarded-For $remote_addr;" in proxy
    assert "$proxy_add_x_forwarded_for" not in proxy


def test_nginx_errors_keep_their_status():
    """error_page to /50x.html answered 404 on the host whenever the API was down (live crash test of 2026-10-19): the
    Ubuntu package has no 50x.html. The client reads only the status of an infrastructure error (API.md, "Errors").
    A handoff to a named location that proxies to the API is allowed: the API answers with its status."""
    named = {header: body for header, body in nginx_blocks(NGINX_APP_CONF, "location") if header.startswith("@")}
    for name, text in (("nginx-app.conf", NGINX_APP_CONF), ("nginx.conf", SERVERS)):
        for target in re.findall(r"error_page [^;]*?(\S+);", nginx_directives(text)):
            # the only error_page allowed hands the request to the API, which answers with its own status; inside
            # /_stream_auth a refusal becomes the 403 that sends the stream request to the API
            if target == "@stream_auth_refused":
                continue
            # a public media image whose media is archived or unknown: the API's 404 becomes a refusal of the
            # subrequest (403), and that refusal the 404 of a link that is gone (the API down stays a 500)
            if target in ("@media_image_refused", "@media_image_gone"):
                continue
            assert target in named and "proxy_pass http://watch_web_api" in named[target], f"{name}: error_page {target}"


# ------------------------------------------------------------------ /stream: authorised by the API, served by nginx

STREAM = r"~ ^/api/v1/media/\d+/stream$"


def test_stream_is_authorised_by_the_api_and_served_by_nginx():
    body = nginx_location_body(NGINX_APP_CONF, STREAM)
    assert "auth_request /_stream_auth;" in body
    for header, var in (("x_accel_redirect", "stream_accel"), ("content_type", "stream_type"),
                        ("content_disposition", "stream_disposition"), ("x_file_hash", "stream_hash"),
                        ("etag", "stream_etag"), ("repr_digest", "stream_digest")):
        assert f"auth_request_set ${var} $upstream_http_{header};" in body
    assert "error_page 401 403 418 500 = @stream_api;" in body
    assert "try_files $stream_file @stream_api;" in body, "a missing file falls back to the API (media_file_missing)"
    assert "types { } default_type \"\";" in body and "add_header Content-Type $stream_type;" in body
    assert "etag off;" in body and "add_header X-Request-ID $request_id always;" in body
    root = re.search(r"\broot (\S+);", body).group(1)
    alias = re.search(r"\balias (\S+);", nginx_location_body(NGINX_APP_CONF, "^~ /protected_uploads/")).group(1)
    assert root.rstrip("/") + "/" == alias


def test_a_stream_request_with_if_none_match_goes_to_the_api():
    """Only the API can answer it (nginx's not_modified filter never sees the API's ETag): the rewrite phase hands it
    over before auth_request, so its answer never comes from the 30 s cache of the access answer"""
    body = nginx_location_body(NGINX_APP_CONF, STREAM)
    assert body.index("if ($http_if_none_match) { return 418; }") < body.index("auth_request /_stream_auth;")
    assert "418" in re.search(r"error_page ([^;]*) = @stream_api;", body).group(1)


def test_stream_authorisation_is_cached_30_s_per_token_certificate_and_uri():
    body = nginx_location_body(NGINX_APP_CONF, "= /_stream_auth")
    assert "internal;" in body and f"include {PROXY_SNIPPET};" in body
    assert "proxy_pass http://watch_web_api$request_uri;" in body
    assert 'proxy_cache_key "$http_authorization|$ssl_client_fingerprint|$request_uri";' in body
    assert re.findall(r"proxy_cache_valid [^;]+;", body) == ["proxy_cache_valid 200 30s;"]
    assert "proxy_cache stream_auth;" in body and "proxy_cache_lock on;" in body
    for header in ("Range", "If-None-Match", "If-Range", "Content-Length"):
        assert f'proxy_set_header {header} "";' in body
    assert "proxy_pass_request_body off;" in body
    assert "proxy_ignore_headers X-Accel-Redirect Cache-Control Expires Set-Cookie;" in body
    # auth_request copies the challenge of a 401 from the upstream answer itself (proxy_hide_header does not reach
    # it), then the fallback adds the API's: two WWW-Authenticate. A 401 is a plain 403 for auth_request instead,
    # and @stream_api answers the API's 401 with its one challenge.
    assert "proxy_intercept_errors on;" in body and "error_page 401 = @stream_auth_refused;" in body
    assert nginx_location_body(NGINX_APP_CONF, "@stream_auth_refused").strip() == "return 403;"


def test_stream_refusals_are_answered_by_the_api():
    body = nginx_location_body(NGINX_APP_CONF, "@stream_api")
    assert f"include {PROXY_SNIPPET};" in body and "proxy_pass http://watch_web_api;" in body


def test_stream_map_and_cache_zone_live_at_http_level_in_both_stacks():
    for name, text in (("nginx-http.conf", HTTP), ("nginx-http.test.conf", E2E_HTTP)):
        flat = nginx_directives(text)
        assert "keys_zone=stream_auth:" in flat, name
        assert "map $stream_accel $stream_file { ~^/protected_uploads(?<stream_rest>/.+)$ $stream_rest; default \"\"; }" in flat, name


def test_no_prefix_location_takes_the_stream_path_from_the_regex():
    """A ^~ or = location matching the path would be chosen before any regex location"""
    for header, _ in nginx_blocks(NGINX_APP_CONF, "location"):
        parts = header.split()
        if parts[0] == "^~":
            assert not "/api/v1/media/1/stream".startswith(parts[1]), header
        if parts[0] == "=":
            assert parts[1] != "/api/v1/media/1/stream", header


def test_download_is_not_cached():
    assert "/download" not in nginx_directives(NGINX_APP_CONF)


def test_deployment_lists_every_media_root_line_to_edit():
    """DEPLOYMENT.md "Edit before reloading" names each line of nginx-app.conf that holds the media root: an operator
    who edits only some of them gets /stream asking the API twice per Range request, silently (final review)"""
    deployment = (ROOT / "DEPLOYMENT.md").read_text(encoding="utf-8")
    lines = re.findall(r"^\s*((?:root|alias) /var/www/radio_monitoring/uploads/?;)", NGINX_APP_CONF, re.M)
    assert len(lines) == 2, lines
    for line in lines:
        assert f"`{line}`" in deployment, line


def test_stream_answers_cannot_be_framed_by_another_site():
    """/protected_uploads/ answered X-Frame-Options SAMEORIGIN; the stream location serves the same files"""
    assert "add_header X-Frame-Options SAMEORIGIN;" in nginx_location_body(NGINX_APP_CONF, STREAM)


# ------------------------------------------------------------------ file answers: every header once (X-Accel-Redirect)
# Checked live in nginx:1.27.5 (2026-10-29, the comment at /protected_uploads/ in nginx-app.conf): after an
# X-Accel-Redirect nginx passes on only Content-Type, Content-Disposition, Cache-Control, Expires, Accept-Ranges and
# Set-Cookie of the API's answer; any other header (nosniff, the CSP, ETag, X-File-Hash) is dropped. So nginx adds
# the safety headers where it serves the file, and the API leaves out of its X-Accel answer every header the
# location adds (services/files/serve.py NGINX_ADDED_HEADERS) and Accept-Ranges, which nginx's static module sends.
# Before: Cache-Control arrived twice and Accept-Ranges three times on a download, nosniff once, no CSP.
# ETag, Repr-Digest and X-File-Hash stay in the X-Accel answer and the locations copy them from it (2026-10-30).

FILE_LOCATIONS = ("^~ /protected_uploads/", STREAM)
# Without "always" (live check): with it nginx's own 416 (a Range past the end) carried both headers twice
SANDBOX = "add_header Content-Security-Policy \"sandbox; default-src 'none'\";"
NOSNIFF = "add_header X-Content-Type-Options nosniff;"


def test_nginx_protected_uploads_sets_csp():
    body = nginx_location_body(NGINX_APP_CONF, "^~ /protected_uploads/")
    assert body.count(SANDBOX) == 1 and body.count(NOSNIFF) == 1
    assert "Content-Security-Policy" not in body.replace(SANDBOX, "")


def test_nginx_stream_sets_csp():
    """The stream location serves the same files without the API's headers (auth_request): the same two headers"""
    body = nginx_location_body(NGINX_APP_CONF, STREAM)
    assert body.count(SANDBOX) == 1 and body.count(NOSNIFF) == 1
    assert "Content-Security-Policy" not in body.replace(SANDBOX, "")


def test_file_locations_add_no_header_the_api_or_nginx_already_sends():
    """Accept-Ranges comes from nginx's static module (an add_header made it two or three); Content-Type and
    Content-Disposition come from the API's answer on /protected_uploads/; one add_header per name"""
    protected = nginx_location_body(NGINX_APP_CONF, "^~ /protected_uploads/")
    assert "add_header Accept-Ranges" not in protected
    assert "add_header Content-Type" not in protected and "add_header Content-Disposition" not in protected
    for header in FILE_LOCATIONS:
        names = re.findall(r"add_header (\S+) ", nginx_location_body(NGINX_APP_CONF, header))
        assert len(names) == len(set(names)), (header, names)
        for name in NGINX_ADDED_HEADERS:
            assert name in names, (header, name)


def test_file_locations_send_the_api_etag_never_their_own():
    """nginx's ETag (mtime-size) is off where a stored file is served; the API's ETag (the sha256) and Repr-Digest
    arrive instead, without "always": they belong to the file answer, and an empty value sends no header"""
    protected = nginx_location_body(NGINX_APP_CONF, "^~ /protected_uploads/")
    assert "etag off;" in protected
    for directive in ("add_header ETag $upstream_http_etag;", "add_header Repr-Digest $upstream_http_repr_digest;",
                      "add_header X-File-Hash $upstream_http_x_file_hash;"):
        assert directive in protected, directive
    stream = nginx_location_body(NGINX_APP_CONF, STREAM)
    assert "etag off;" in stream
    for directive in ("add_header ETag $stream_etag;", "add_header Repr-Digest $stream_digest;",
                      "add_header X-File-Hash $stream_hash;"):
        assert directive in stream, directive


# ------------------------------------------------------------------ the stream of events

EVENTS = f"= {V1.path(EventRoutes.STREAM)}"


def test_the_stream_of_events_has_a_location_of_its_own():
    body = nginx_location_body(NGINX_APP_CONF, EVENTS)
    assert f"include {PROXY_SNIPPET};" in body
    assert "proxy_pass http://watch_web_events;" in body
    assert "proxy_buffering off;" in body and "proxy_cache off;" in body and "gzip off;" in body
    assert "add_header" not in body, "X-Request-ID is inherited only by a location that sets no add_header"


def test_the_read_timeout_outlasts_three_heartbeats():
    seconds = int(re.search(r"proxy_read_timeout (\d+)s;", nginx_location_body(NGINX_APP_CONF, EVENTS)).group(1))
    assert seconds > 3 * EventsConfig().heartbeat_seconds


def test_streams_are_limited_per_certificate_and_delayed_overall():
    body = nginx_location_body(NGINX_APP_CONF, EVENTS)
    assert "limit_conn events_per_certificate 32;" in body
    assert "limit_req zone=events_connects_per_certificate burst=20 nodelay;" in body
    assert "limit_req zone=events_connects burst=3000;" in body       # delayed: no nodelay
    assert "limit_conn_status 429;" in body and "limit_req_status 429;" in body


def test_the_zones_live_at_http_level_in_both_stacks():
    for name, text in (("nginx-http.conf", HTTP), ("nginx-http.test.conf", E2E_HTTP)):
        flat = nginx_directives(text)
        assert "upstream watch_web_events" in flat and "zone=events_per_certificate:" in flat, name
        assert "zone=events_connects_per_certificate:" in flat and "zone=events_connects:" in flat, name
        upstream = dict(nginx_blocks(text, "upstream"))["watch_web_events"]
        assert "keepalive" not in upstream, f"{name}: a stream holds its upstream connection for its whole life"


LOGIN = f"= {V1.path(AuthRoutes.LOGIN)}"
REFRESH = f"= {V1.path(AuthRoutes.REFRESH)}"
AUTH_ZONES = {LOGIN: "auth_login_per_certificate", REFRESH: "auth_refresh_per_certificate"}


def test_login_and_refresh_are_rate_limited_per_certificate():
    for header, zone in AUTH_ZONES.items():
        body = nginx_location_body(NGINX_APP_CONF, header)
        assert re.search(rf"limit_req zone={zone} burst=\d+ nodelay;", body), header
        assert "limit_req_status 429;" in body, header
        assert "limit_req_log_level warn;" in body, f"{header}: a refused login is a client's, not a server error"
        assert "add_header" not in body, "X-Request-ID is inherited only by a location that sets no add_header"
        for name, text in (("nginx-http.conf", HTTP), ("nginx-http.test.conf", E2E_HTTP)):
            assert re.search(rf"limit_req_zone\s+\$ssl_client_fingerprint\s+zone={zone}:\d+m rate=\d+r/m;",
                             nginx_directives(text)), f"{name}: {zone}"


def test_auth_limit_locations_include_proxy_snippet():
    for header in AUTH_ZONES:
        body = nginx_location_body(NGINX_APP_CONF, header)
        assert f"include {PROXY_SNIPPET};" in body
        assert "proxy_pass http://watch_web_api;" in body


def test_production_speaks_http2():
    tls = [body for _, body in nginx_blocks(SERVERS, "server") if "listen 443 ssl" in body]
    assert "http2 on;" in tls[0]


def test_the_stream_location_comes_before_the_api_prefix():
    """An exact location wins over a prefix in nginx whatever the order; kept before /api/ for the reader"""
    headers = [header for header, _ in nginx_blocks(NGINX_APP_CONF, "location")]
    assert headers.index(EVENTS) < headers.index("/api/")


def test_idle_upstream_connections_are_closed_by_nginx_first():
    """nginx keeps idle upstream connections 60 s by default, uvicorn 5 s and imgproxy 10 s: a request sent on a
    connection the server is closing fails with a reset (a 502 on a POST, which nginx does not resend; seen on the test
    server). Every upstream with keepalive closes idle connections before its server does."""
    import re
    limits = {"watch_web_api": 5, "imgproxy": 10}
    for name, server_seconds in limits.items():
        block = re.search(r"upstream %s \{(.*?)\}" % name, HTTP, re.S).group(1)
        assert re.search(r"^\s*keepalive \d+;", block, re.M), name
        timeout = re.search(r"^\s*keepalive_timeout (\d+)s;", block, re.M)
        assert timeout and int(timeout.group(1)) < server_seconds, name
