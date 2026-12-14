"""The one response class of the stream of events (text/event-stream). Version-neutral: the messages are the
version's (api/vN/models/response/events.py), the bytes come from the hub (services/events/hub.py)."""
from collections.abc import AsyncGenerator
from typing import Any, Optional

import anyio
from loguru import logger
from starlette.responses import ContentStream, StreamingResponse
from starlette.types import Receive, Scope, Send

from app.backend.enums.media_types import ContentType


class EventStreamResponse(StreamingResponse):
    """text/event-stream. A Response subclass: FastAPI serialises anything else. A stock StreamingResponse holds up
    under slow readers, drain and disconnects (measured), and costs 5 KB per stream over a class of our own.
    no-store: what EventSource itself sends; X-Accel-Buffering: no, so nginx passes each block on as it is written.

    give_up_after (seconds): the hub closes a stream at the end of its lifetime, but a client that stopped reading
    (one HTTP/2 stream held by flow control, load test 13) never takes the close block, and the write waits for good
    once the socket buffers are full. After give_up_after the response stops waiting: the write is cancelled, the body
    generator closed (the hub forgets the stream) and the server closes the connection to nginx, as for any response
    that did not complete (uvicorn logs that line once more). None: no limit"""
    media_type = ContentType.EVENT_STREAM.value

    def __init__(self, content: ContentStream, status_code: int = 200, give_up_after: Optional[float] = None,
                 **kwargs: Any) -> None:
        # status_code in the signature: FastAPI reads the default status of a response class from it
        headers = {"Cache-Control": "no-store", "X-Accel-Buffering": "no"}
        super().__init__(content, status_code=status_code, headers=headers, **kwargs)
        self.give_up_after = give_up_after
        self._frames = content if isinstance(content, AsyncGenerator) else None

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if self.give_up_after is None:
            await super().__call__(scope, receive, send)
            return
        with anyio.move_on_after(self.give_up_after) as deadline:
            await super().__call__(scope, receive, send)
        if deadline.cancelled_caught:
            logger.warning(f"Event stream given up after {self.give_up_after:.0f} s: its client stopped reading")
            if self._frames is not None:
                await self._frames.aclose()
