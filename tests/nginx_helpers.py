"""The nginx configuration of the repository as text, and the readers of its blocks (infra and media tests)"""
import re

from tests.paths import PROJECT_ROOT

NGINX_APP_CONF = (PROJECT_ROOT / "nginx-app.conf").read_text(encoding="utf-8")


def nginx_directives(text: str) -> str:
    """The configuration without comments, one space between words"""
    return re.sub(r"\s+", " ", re.sub(r"#[^\n]*", "", text))


def nginx_blocks(text: str, keyword: str) -> list[tuple[str, str]]:
    """(header, body) of every `keyword ... { ... }` block, nested braces included"""
    text = nginx_directives(text)
    blocks = []
    for match in re.finditer(rf"\b{keyword}\b([^{{;]*)\{{", text):
        depth, position = 1, match.end()
        while depth:
            depth += {"{": 1, "}": -1}.get(text[position], 0)
            position += 1
        blocks.append((match.group(1).strip(), text[match.end():position - 1]))
    return blocks


def nginx_location_body(text, header):
    return next(body for h, body in nginx_blocks(text, "location") if h == header)


NGINX_HTTP_CONF = (PROJECT_ROOT / "nginx-http.conf").read_text(encoding="utf-8")
MEDIA_IMAGE_MAP = "$request_uri $media_image_id"


def media_image_map() -> re.Pattern:
    """The regular expression of `map $request_uri $media_image_id` in nginx-http.conf, as Python reads it (PCRE's
    named group `(?<name>` is Python's `(?P<name>`)"""
    block = dict(nginx_blocks(NGINX_HTTP_CONF, "map"))[MEDIA_IMAGE_MAP]
    pattern = re.search(r'"~(.+?)" \$media_image_digits;', block).group(1)
    return re.compile(pattern.replace("(?<", "(?P<"))


def media_image_id_of(uri: str):
    """The media id nginx reads from a public image URI (the request line's URI), None where it reads none and
    answers 404 without asking the API"""
    match = media_image_map().match(uri)
    return int(match.group("media_image_digits")) if match else None
