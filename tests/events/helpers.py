"""Helpers of the event tests: a text renderer for the stream, hub auth contexts and grants"""
import json
from datetime import datetime, timedelta, timezone

from app.backend.auth.context import AuthContext
from app.backend.auth.tree.scope import Grant, Node
from app.backend.enums.general import Permissions as P
from app.backend.models.user import User


class TextRenderer:
    """event: <type>\\ndata: <json>\\n\\n with the fields the tests look at"""

    def _block(self, kind: str, data: dict) -> bytes:
        return b"event: %s\ndata: %s\n\n" % (kind.encode(), json.dumps(data).encode())

    def event(self, row, refetch_within_ms):
        return self._block(row.type, {"id": row.id, "refetch_within_ms": refetch_within_ms, **json.loads(row.payload)})

    def ready(self):
        return self._block("ready", {})

    def heartbeat(self):
        return self._block("heartbeat", {})

    def reload(self, refetch_within_ms):
        return self._block("reload", {"refetch_within_ms": refetch_within_ms})

    def rights_changed(self, refetch_within_ms):
        return self._block("rights_changed", {"refetch_within_ms": refetch_within_ms})

    def close(self, reason):
        return self._block("close", {"reason": reason.value})


def stream_messages(chunk: bytes) -> list:
    """(id, retry, event, data) of every block of a chunk"""
    result = []
    for text in chunk.decode().split("\n\n"):
        if not text:
            continue
        fields = dict(line.split(": ", 1) for line in text.split("\n"))
        result.append((int(fields["id"]), fields.get("retry"), fields["event"], json.loads(fields["data"])))
    return result


def queued_messages(connection) -> list:
    return stream_messages(b"".join(block for block, _ in connection.queue))


def make_auth_context(user_id: int, *grants: Grant, session_id: str = "s") -> AuthContext:
    return AuthContext(user=User(id=user_id, username=f"u{user_id}", username_alias="U"), grants=grants,
                       session_id=session_id)


def make_grant(node: Node, *permissions: P) -> Grant:
    return Grant(1, "role", "Role", False, node, frozenset(p.value for p in permissions), assignment_id=1)


def an_hour_ahead() -> float:
    return (datetime.now(timezone.utc) + timedelta(hours=1)).timestamp()
