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
