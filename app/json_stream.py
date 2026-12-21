"""Encode a read-only JSON snapshot without duplicating it into large buffers."""

import json
from collections.abc import Iterator

from starlette.responses import StreamingResponse


def json_chunks(payload: dict, chunk_chars: int = 65536) -> Iterator[str]:
    # The normal dict response copies the object through jsonable_encoder,
    # then builds complete JSON str and bytes buffers. Avoid overlapping
    # copies of large dossiers without removing any report or reordering cards.
    encoder = json.JSONEncoder(ensure_ascii=False, allow_nan=False, separators=(",", ":"))
    parts: list[str] = []
    size = 0
    for token in encoder.iterencode(payload):
        parts.append(token)
        size += len(token)
        if size >= chunk_chars:
            yield "".join(parts)
            parts.clear()
            size = 0
    if parts:
        yield "".join(parts)


def snapshot_json_response(payload: dict) -> StreamingResponse:
    return StreamingResponse(json_chunks(payload), media_type="application/json",
                             headers={"Cache-Control": "no-store"})
