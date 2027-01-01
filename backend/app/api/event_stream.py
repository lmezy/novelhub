"""Server-sent events for streamed AI answers and book source searches."""

import json
from collections.abc import AsyncIterable

from fastapi.responses import StreamingResponse


def event_stream(events: AsyncIterable[dict]) -> StreamingResponse:
    async def frames():
        async for event in events:
            yield f"data: {json.dumps(event, ensure_ascii=False)}\n\n"
        yield 'data: {"type": "end"}\n\n'

    return StreamingResponse(
        frames(),
        media_type="text/event-stream",
        # nginx otherwise buffers the whole response until the last event.
        headers={"Cache-Control": "no-cache", "Connection": "keep-alive", "X-Accel-Buffering": "no"},
    )
