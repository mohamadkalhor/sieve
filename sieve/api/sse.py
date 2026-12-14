"""`GET /v1/events` — server-sent events for `pull`, `ranking`, `decision`,
`apply` and `connector`.

An in-process fan-out: every subscriber gets its own bounded queue, and a slow
reader drops events rather than holding the publisher up.

Every event says whose it is (review L3). One that names a person's seat,
decision or connector goes only to readers signed in as that person; one about
the box as a whole, a source pull, goes to every reader. A second person
watching the stream never learns what the first one named their seats.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncGenerator
from datetime import UTC, datetime
from typing import Any, Literal

#: `connector` carries a router being added, changed or forgotten, so a
#: screen showing them learns about it without polling.
EventKind = Literal["pull", "ranking", "decision", "apply", "connector", "ping"]

QUEUE_SIZE = 64


class Everyone:
    """The owner of an event about the box itself rather than one person's rows."""

    def __repr__(self) -> str:
        return "EVERYONE"


#: Pass as `owner_id` for an event every reader may see.
EVERYONE = Everyone()


class Events:
    """The bus. One per application."""

    def __init__(self) -> None:
        self._subscribers: dict[asyncio.Queue[str], str | None] = {}

    def publish(
        self, kind: EventKind, data: dict[str, Any], *, owner_id: str | Everyone | None
    ) -> None:
        """Send one event. `owner_id` is required so no call site can forget it:
        the person whose rows it names, or `EVERYONE` for box-wide news."""
        payload = json.dumps({"at": datetime.now(UTC).isoformat(), **data})
        frame = f"event: {kind}\ndata: {payload}\n\n"
        for queue, reader in list(self._subscribers.items()):
            if owner_id is not EVERYONE and owner_id != reader:
                continue
            try:
                queue.put_nowait(frame)
            except asyncio.QueueFull:
                continue

    async def stream(
        self, *, owner_id: str | None = None, ping_seconds: float = 20.0
    ) -> AsyncGenerator[str]:
        """Every event this reader may see. `owner_id` is the reader's own id;
        None is the unowned rows, which on a box nobody has signed in to is
        every row."""
        queue: asyncio.Queue[str] = asyncio.Queue(maxsize=QUEUE_SIZE)
        self._subscribers[queue] = owner_id
        try:
            yield "event: ping\ndata: {}\n\n"
            while True:
                try:
                    yield await asyncio.wait_for(queue.get(), timeout=ping_seconds)
                except TimeoutError:
                    yield ": keep-alive\n\n"
        finally:
            self._subscribers.pop(queue, None)

    @property
    def subscribers(self) -> int:
        return len(self._subscribers)


events = Events()
