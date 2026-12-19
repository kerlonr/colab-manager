from __future__ import annotations

import asyncio
import contextlib


class EventHub:
    """Debounced in-memory pub/sub hub for Server-Sent Events subscribers."""

    def __init__(self, debounce_sec: float = 0.25, max_queue_size: int = 20) -> None:
        self.debounce_sec = debounce_sec
        self.max_queue_size = max_queue_size
        self.subscribers: set[asyncio.Queue[str | None]] = set()
        self._notify_pending = False
        self._pending_handle: asyncio.TimerHandle | None = None
        self._closed = False

    @property
    def is_closed(self) -> bool:
        """Return True after ``close_all`` has been called."""
        return self._closed

    def _put_replacing_oldest(
        self,
        queue: asyncio.Queue[str | None],
        item: str | None,
    ) -> None:
        if queue.full():
            with contextlib.suppress(asyncio.QueueEmpty):
                queue.get_nowait()
        with contextlib.suppress(asyncio.QueueFull):
            queue.put_nowait(item)

    def subscribe(self) -> asyncio.Queue[str | None]:
        """Register and return a bounded subscriber queue."""
        q: asyncio.Queue[str | None] = asyncio.Queue(maxsize=self.max_queue_size)
        if self._closed:
            with contextlib.suppress(asyncio.QueueFull):
                q.put_nowait(None)
            return q
        self.subscribers.add(q)
        return q

    def unsubscribe(self, queue: asyncio.Queue[str | None]) -> None:
        """Remove a subscriber queue from active broadcasts."""
        self.subscribers.discard(queue)

    def notify(self) -> None:
        """Schedule a debounced update notification for all active subscribers."""
        if self._closed or not self.subscribers or self._notify_pending:
            return
        self._notify_pending = True

        def _flush() -> None:
            self._notify_pending = False
            self._pending_handle = None
            if self._closed:
                return
            for q in list(self.subscribers):
                self._put_replacing_oldest(q, "update")

        try:
            loop = asyncio.get_running_loop()
            self._pending_handle = loop.call_later(self.debounce_sec, _flush)
        except RuntimeError:
            self._notify_pending = False

    def close_all(self) -> None:
        """Close the hub, cancel any pending flush, and send ``None`` to subscribers."""
        self._closed = True
        self._notify_pending = False
        if self._pending_handle is not None:
            self._pending_handle.cancel()
            self._pending_handle = None
        for q in list(self.subscribers):
            self._put_replacing_oldest(q, None)
