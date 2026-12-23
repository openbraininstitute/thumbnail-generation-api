"""Drawings that outlive the request that started them.

A request waits a few seconds, then is told to ask again while the drawing goes on (asynchronous
request-reply). Asking again joins it (single flight) or gets its image, so no work is lost.

Per app process: nginx sends one image to one process (nginx.conf, ``upstream app``).
shortcut: two ECS tasks may each draw the same slow file; share the outcomes if that shows in the
logs ("drawn in the background").
"""

import asyncio
import math
import time
from collections.abc import Callable, Coroutine
from functools import partial
from typing import Any

from app.domain.errors import DomainError, ErrorCode
from app.domain.guards import ensure
from app.logs import get_logger

log = get_logger("drawings")

# Drawings running or queued. Requests no longer hold a connection while they wait, so nginx's
# connection limit does not bound them: refused above (load shedding).
MAX_RUNNING = 1000
# Outcomes nobody waited for, oldest dropped first: a grid image is 2-16 KB. nginx stores an image
# once it is asked for.
MAX_KEPT = 256
# A failure is told to who asks again, then forgotten: storage may be back.
ERROR_SECONDS = 30.0
# About the caller who started the drawing, not the file: never told to another caller.
OF_THE_CALLER = frozenset({ErrorCode.Unauthenticated, ErrorCode.Forbidden, ErrorCode.AssetNotFound})


def _pending() -> DomainError:
    return DomainError(
        ErrorCode.AssetNotReady, "The preview is being drawn, ask again in a few seconds"
    )


class Drawings:
    """The process's drawings by content key: running ones, and outcomes not asked for yet.

    Examples:
        >>> async def demo() -> list[str]:
        ...     async def slow() -> bytes:
        ...         await asyncio.sleep(0.05)
        ...         return b"image"
        ...
        ...     drawings, answers = Drawings(answer_seconds=0.01), []
        ...     for pause in (0.1, 0):
        ...         try:
        ...             answers.append((await drawings.image("key", slow)).decode())
        ...         except DomainError as error:
        ...             answers.append(error.code.value)
        ...         await asyncio.sleep(pause)
        ...     return answers
        >>> asyncio.run(demo())
        ['ASSET_NOT_READY', 'image']
    """

    def __init__(self, *, answer_seconds: float) -> None:
        """``answer_seconds``: how long a request waits for its image."""
        self._answer_seconds = answer_seconds
        self._running: dict[str, asyncio.Task[bytes]] = {}
        self._late: set[str] = set()  # running, and a request was told to ask again
        self._kept: dict[str, tuple[float, bytes | DomainError]] = {}  # with its expiry

    async def image(self, key: str, draw: Callable[[], Coroutine[Any, Any, bytes]]) -> bytes:
        """The image of ``key``: kept, being drawn, or drawn now by ``draw``.

        Raises:
            DomainError: ``ASSET_NOT_READY`` after ``answer_seconds``, the drawing goes on;
                ``SERVICE_UNAVAILABLE`` over :data:`MAX_RUNNING`; as ``draw``.
        """
        until, kept = self._kept.get(key, (0.0, b""))
        if until > time.monotonic():
            if isinstance(kept, DomainError):  # a new one: a raised error collects tracebacks
                raise DomainError(kept.code, kept.message, **kept.details)
            return kept
        drawing = self._running.get(key)
        joined = drawing is not None
        if drawing is None:
            ensure(
                len(self._running) < MAX_RUNNING,
                ErrorCode.ServiceUnavailable,
                "Too many previews are being drawn, try again later",
            )
            drawing = self._running[key] = asyncio.create_task(draw())
            drawing.add_done_callback(partial(self._finished, key, time.monotonic()))
        await asyncio.wait({drawing}, timeout=self._answer_seconds)  # never cancels the drawing
        if not drawing.done():
            self._late.add(key)
            raise _pending()
        try:
            return drawing.result()
        except DomainError as error:
            if joined and error.code in OF_THE_CALLER:
                raise _pending() from error  # asking again draws with this caller's own token
            raise

    def _finished(self, key: str, started: float, drawing: asyncio.Task[bytes]) -> None:
        """Keep the outcome if a request was told to ask again for it."""
        del self._running[key]
        late = key in self._late
        self._late.discard(key)
        if drawing.cancelled():
            return
        error = drawing.exception()
        if not late:
            return
        seconds = round(time.monotonic() - started, 2)
        if error is None:
            log.info("drawn in the background", seconds=seconds)
            self._keep(key, math.inf, drawing.result())
        elif isinstance(error, DomainError):
            log.warning("background drawing failed", seconds=seconds, code=error.code.value)
            if error.code not in OF_THE_CALLER:  # else the access check answers who asks again
                # A copy: the traceback of ``error`` holds the file's bytes.
                copy = DomainError(error.code, error.message, **error.details)
                self._keep(key, time.monotonic() + ERROR_SECONDS, copy)
        else:  # no request is left to report the crash
            log.error("background drawing crashed", seconds=seconds, exc_info=error)
            crash = DomainError(ErrorCode.Internal, "Internal error")
            self._keep(key, time.monotonic() + ERROR_SECONDS, crash)

    def _keep(self, key: str, until: float, outcome: bytes | DomainError) -> None:
        self._kept.pop(key, None)  # to the end: the newest
        self._kept[key] = until, outcome
        if len(self._kept) > MAX_KEPT:
            del self._kept[next(iter(self._kept))]

    async def close(self) -> None:
        """Cancel what is running (at shutdown, before the HTTP client closes)."""
        running = list(self._running.values())
        for drawing in running:
            drawing.cancel()
        await asyncio.gather(*running, return_exceptions=True)
