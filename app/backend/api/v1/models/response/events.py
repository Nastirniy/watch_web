"""Messages of GET /events/stream in v1, and their renderer.

Every message is one text/event-stream block: `id:` the position (send it back as Last-Event-ID), `event:` the type,
`data:` one line of this JSON, `retry:` when the server sets it. StreamMessage is the union of every message,
discriminated by `type`: openapi-typescript gives an exact type, and a new event type is a compile error in an
exhaustive switch. A new EventType needs its member here (tests/events/test_event_stream_route.py).

V1Renderer builds the bytes from a row once per event (never per subscriber) without a pydantic round trip; a test
validates its output against StreamMessage.
"""
import json
from datetime import datetime
from typing import TYPE_CHECKING, Annotated, Any, Dict, Literal, Optional, Union

from pydantic import ConfigDict, Field, RootModel

from app.backend.enums.events import (
    MOVE_STATUSES,
    Dictionary,
    MediaChange,
    ObservationChange,
    StreamCloseReason,
    StreamMessageType,
)
from app.backend.services.events.rights import parse_scope_key
from app.backend.utils.validators import AbsentModel, ResponseDatetime, ResponseModel

if TYPE_CHECKING:
    from app.backend.services.events.reader import OutboxRow

REFETCH = Field(description="Refetch what this event concerns after a random wait below this many milliseconds, never "
                            "at once: the server spreads the refetches of everyone who received it. A user's own action "
                            "is refetched at once by the page that made it")


class EventScope(AbsentModel):
    """Where the event happened: the root, a scope group or a post"""
    kind: Literal["root", "group", "post"]
    id: Optional[int] = Field(default=None, description="Id of the group or the post; absent at the root")


class EmptyData(ResponseModel):
    """No data: the type says everything"""
    model_config = ConfigDict(extra="forbid")


class MoveChangedData(ResponseModel):
    move_id: int = Field(description="Read GET /moves/{move_id}")
    move_status: MOVE_STATUSES


class CertificateMismatchData(ResponseModel):
    audit_log_id: int = Field(description="Read GET /audit-logs/{audit_log_id}")
    session_user_id: int = Field(description="The user whose session's token came with another client certificate")


class UserChangedData(ResponseModel):
    subject_user_id: int = Field(description="Read GET /users/{subject_user_id} and what the page shows of it (its "
                                             "assignments); your own id: reread GET /auth/me, your rights may have "
                                             "changed")


class CertificateChangedData(ResponseModel):
    subject_user_id: int = Field(description="The user the certificate belongs to: read GET "
                                             "/users/{subject_user_id}/certificates")
    certificate_id: int = Field(description="The certificate issued, uploaded or revoked")


class SessionChangedData(ResponseModel):
    subject_user_id: int = Field(description="The user whose sessions changed: read GET "
                                             "/users/{subject_user_id}/sessions (online state and last login of the "
                                             "user record too)")


class RoleChangedData(ResponseModel):
    role_id: int = Field(description="Read GET /roles/{role_id} and its permissions; 404 after a permanent delete")


class DictionaryChangedData(ResponseModel):
    dictionary: Dictionary = Field(description="The list to read again: categories, signal_types, tags, media_formats "
                                               "(GET /media-formats/list-all) or guides (GET /guides)")


class ObservationChangedData(ResponseModel):
    observation_id: int = Field(description="Read GET /observations/list-all?id={observation_id} (an array of zero "
                                            "or one) where the observation is on screen; a list that does not show "
                                            "this id treats it as new (a created may have been conflated into a "
                                            "later change)")
    observation_change: ObservationChange = Field(description="created, updated (any field, its tags, a band, a "
                                                              "disappearance), archived or restored")


class MediaChangedData(ResponseModel):
    media_id: int = Field(description="Read GET /media/{media_id}/info where the media is on screen; a list that does "
                                      "not show this id treats it as new")
    observation_id: int = Field(description="The observation the media belongs to: its media list (and its media_ids, "
                                            "present with media.view at the post) changed on created, archived and "
                                            "restored. Media without an observation (old data) sends no event")
    media_change: MediaChange = Field(description="created (stored, by any upload), archived, restored, or processed "
                                                  "(thumbnail_status or storyboard_status reached ready, failed or "
                                                  "unsupported)")


class CloseData(ResponseModel):
    reason: StreamCloseReason = Field(description="token_expired: refresh (X-Activity: background) and reconnect; "
                                                  "session_ended: stop; restart: reconnect after the retry it carries; "
                                                  "lifetime: the stream reached its maximum lifetime (about 10 "
                                                  "minutes), reconnect with the position after the retry it carries")


class EventEnvelope(AbsentModel):
    """The fields of every domain event"""
    id: str = Field(description="Identity of the event, for ignoring a repeat (at-least-once delivery). Opaque: never "
                                "compare, compute or parse it; it may be lower than a position already seen")
    v: int = Field(description="Version of data for this type")
    occurred_at: ResponseDatetime
    scope: Optional[EventScope] = Field(default=None, description="Where it happened; absent: no place, an event for this user "
                                                        "only or about a global object (a role, a dictionary)")
    refetch_within_ms: int = REFETCH


class MoveChanged(EventEnvelope):
    """A move changed state (waiting, done, cancelled, failed): read GET /moves/{move_id}; when it is done the tree
    changed too (a scope.changed follows)"""
    type: Literal["move.changed"]
    data: MoveChangedData


class ScopeChanged(EventEnvelope):
    """The scope tree changed around this node (a create, sent at the new node's parent; a move, an archive, a
    restore): reread GET /auth/me and the tree"""
    type: Literal["scope.changed"]
    data: EmptyData


class SecurityCertificateMismatch(EventEnvelope):
    """A valid token of a session was presented with another client certificate: the request was refused, the session
    stays, and an audit row session.certificate_mismatch records it (at most one per session in 5 minutes, and this
    event exactly as often). Sent to the holders of audit.view only, never to the user of the session"""
    type: Literal["security.certificate_mismatch"]
    data: CertificateMismatchData


class UserChanged(EventEnvelope):
    """A user record changed: created, updated (name, home, activation, type), archived, restored, or a role
    assignment added or removed. Sent to the holders of user.view covering the user's home node (scope: the home
    post; the home group, delivered to holders at the group and above it, never below; the root without a home) and
    to the user themself; a move of the home reaches the old home too"""
    type: Literal["user.changed"]
    data: UserChangedData


class CertificateChanged(EventEnvelope):
    """A certificate of a user was issued, uploaded or revoked. Sent to the holders of certificate.view in effect at
    the user's home node and to the user. Ids only, never a certificate value"""
    type: Literal["certificate.changed"]
    data: CertificateChangedData


class SessionChanged(EventEnvelope):
    """A login, a logout or a session ended by the server (an administrator, a revocation, an account change). Not
    sent for a session that only went idle or expired. Sent to the holders of user.view in effect at the user's home
    node and to the user (their own devices)"""
    type: Literal["session.changed"]
    data: SessionChangedData


class RoleChanged(EventEnvelope):
    """A role was created, cloned, updated, archived, restored, deleted permanently, or its permissions changed. Sent
    to the holders of role.view at any node; no scope"""
    type: Literal["role.changed"]
    data: RoleChangedData


class DictionaryChanged(EventEnvelope):
    """An entry of a dictionary was created, updated, archived or restored (a guide's files too). Sent to the holders
    of its view permission at any node (category.view, signal_type.view, tag.view, media_format.view); guides and
    places to every stream. No scope"""
    type: Literal["dictionary.changed"]
    data: DictionaryChangedData


class ObservationChanged(EventEnvelope):
    """An observation was created, updated (any field, its tags, a frequency band, marked as disappeared), archived or
    restored. Sent to the holders of observation.view in effect at its post (scope: the post). An archive of the post
    or of a unit above it sends none per observation (a scope.changed tells the tree)"""
    type: Literal["observation.changed"]
    data: ObservationChangedData


class MediaChanged(EventEnvelope):
    """A media file was stored (multipart, nginx or resumable upload: once, at the end, never upload progress),
    archived or restored, or the media worker ended its poster or storyboard in a state a page shows (processed:
    thumbnail_status or storyboard_status is ready, failed or unsupported now). Sent to the holders of media.view in
    effect at the post of its observation (scope: the post)"""
    type: Literal["media.changed"]
    data: MediaChangedData


class StreamReady(ResponseModel):
    """The first message of a connection"""
    type: Literal["ready"]


class StreamHeartbeat(ResponseModel):
    """About every 20 s. It carries the position too: store its id"""
    type: Literal["heartbeat"]


class StreamReload(ResponseModel):
    """Too far behind, a position this server cannot answer for, or from before a restore: refetch what is on screen,
    your own rights (GET /auth/me) included"""
    type: Literal["reload"]
    refetch_within_ms: int = REFETCH


class StreamRightsChanged(ResponseModel):
    """Your rights in effect changed, also when no event names you: a permission added to or removed from a role you
    hold, a role you hold archived or restored, a node where you hold a role archived or restored, a post or group
    moved into or out of a group where you hold a role, your own assignments or user type. Reread GET /auth/me
    (permissions, root_permissions, post_permissions, group_permissions, system_permissions) after a random wait
    below refetch_within_ms and rebuild the menu and the buttons from it. A user.changed about you or a scope.changed
    may come at the same time: one refetch serves them all. Never sent at a first connect (read GET /auth/me as on any
    page load); a stream that reconnects with its position is told of a change it missed while away"""
    type: Literal["rights_changed"]
    refetch_within_ms: int = Field(description="Reread GET /auth/me after a random wait below this many milliseconds, "
                                               "never at once: the server spreads the refetches of every tab told")


class StreamClose(ResponseModel):
    """The server ends the stream; the connection then ends"""
    type: Literal["close"]
    data: CloseData


class StreamMessage(RootModel[Annotated[Union[MoveChanged, ScopeChanged, SecurityCertificateMismatch, UserChanged,
                                              CertificateChanged, SessionChanged, RoleChanged, DictionaryChanged,
                                              ObservationChanged, MediaChanged, StreamReady, StreamHeartbeat,
                                              StreamReload, StreamRightsChanged, StreamClose],
                                        Field(discriminator="type")]]):
    """One message of the stream: event: is its type, data: this JSON"""


def _json(value: Dict[str, Any]) -> bytes:
    return json.dumps(value, separators=(",", ":"), ensure_ascii=True).encode()


def _message(kind: str, value: Dict[str, Any]) -> bytes:
    return b"event: " + kind.encode() + b"\ndata: " + _json(value) + b"\n\n"


def _occurred(value: datetime) -> str:
    """The database's UTC clock (naive) as ResponseDatetime writes it"""
    return value.strftime("%Y-%m-%dT%H:%M:%S.%fZ") if value.microsecond else value.strftime("%Y-%m-%dT%H:%M:%SZ")


ANYWHERE_KEY = "*"       # services/events/publish.py HELD_ANYWHERE, EVERY_STREAM: no place, no scope member


def _scope(scope_key: str) -> Dict[str, Any]:
    node, _covering = parse_scope_key(scope_key)        # cg:<id> names its group, as g:<id> does
    return {"kind": node.kind} if node.id is None else {"kind": node.kind, "id": node.id}


class V1Renderer:
    """The messages of v1 as bytes from "event:" to the empty line (services/events/hub.py Renderer)"""

    def event(self, row: "OutboxRow", refetch_within_ms: int) -> bytes:
        value: Dict[str, Any] = {"id": str(row.id), "type": row.type, "v": row.v, "occurred_at": _occurred(row.occurred_at)}
        if row.scope_key is not None and row.scope_key != ANYWHERE_KEY:
            value["scope"] = _scope(row.scope_key)
        value["data"] = json.loads(row.payload)
        value["refetch_within_ms"] = refetch_within_ms
        return _message(row.type, value)

    def ready(self) -> bytes:
        return _message(StreamMessageType.READY.value, {"type": StreamMessageType.READY.value})

    def heartbeat(self) -> bytes:
        return _message(StreamMessageType.HEARTBEAT.value, {"type": StreamMessageType.HEARTBEAT.value})

    def reload(self, refetch_within_ms: int) -> bytes:
        return _message(StreamMessageType.RELOAD.value, {"type": StreamMessageType.RELOAD.value,
                                                         "refetch_within_ms": refetch_within_ms})

    def rights_changed(self, refetch_within_ms: int) -> bytes:
        return _message(StreamMessageType.RIGHTS_CHANGED.value, {"type": StreamMessageType.RIGHTS_CHANGED.value,
                                                                 "refetch_within_ms": refetch_within_ms})

    def close(self, reason: StreamCloseReason) -> bytes:
        return _message(StreamMessageType.CLOSE.value, {"type": StreamMessageType.CLOSE.value,
                                                        "data": {"reason": reason.value}})


render_v1 = V1Renderer()
