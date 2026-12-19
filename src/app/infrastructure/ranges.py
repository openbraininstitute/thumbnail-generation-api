"""A stored file read with HTTP range requests, for h5py on a render thread (lazy loading).

h5py opens an NWB file with many small, scattered reads (36 reads and 85 KB to open one sweep of
a 3.7 MB file). So this file fetches whole blocks and keeps the last few (an LRU cache): memory
stays about ``BLOCK * BLOCKS`` whatever the file size. A read of a block or more (a dataset
chunk) is not cached: it streams straight into h5py's buffer.

Measured on a 288 MB file of 400 sweeps: about 100 requests (h5py lists the sweep groups, whose
metadata is spread over the file), whatever the block size; 64 KiB blocks fetch 7 MB, 1 MiB
blocks 98 MB. A larger cache saved under 5% of the requests.
"""

import asyncio
import io
from collections import OrderedDict
from collections.abc import Buffer

import httpx2
from anyio import from_thread

from app.domain.errors import ErrorCode
from app.domain.guards import ensure, match_error, require
from app.infrastructure.errors import refused, unavailable
from app.logs import get_logger

log = get_logger("http.storage")

BLOCK = 64 * 1024  # a group's metadata is small: larger blocks fetch more, not fewer times
BLOCKS = 8  # 512 KiB per drawing


def content_range(header: str | None) -> tuple[int, int] | None:
    """``(first byte, file size)`` of a ``Content-Range`` header (RFC 9110 §14.4).

    Examples:
        >>> content_range("bytes 0-1023/5000"), content_range("bytes */5000"), content_range(None)
        ((0, 5000), None, None)
    """
    unit, _, rest = (header or "").partition(" ")
    span, _, size = rest.partition("/")
    first, _, _ = span.partition("-")
    if unit != "bytes" or not first.isdigit() or not size.isdigit():
        return None
    return int(first), int(size)


async def fetch(
    client: httpx2.AsyncClient, url: str, start: int, target: memoryview, deadline: float
) -> int | None:
    """Fill ``target`` with the bytes of ``url`` from ``start``; the file's size.

    ``None`` when storage ignores ``Range`` (it answers 200, the whole file): nothing is read.

    Raises:
        DomainError: storage refused or answered another range; ``ENTITYCORE_UNAVAILABLE`` on a
            network error, a short answer, or past ``deadline`` seconds.
    """
    headers = {"Range": f"bytes={start}-{start + len(target) - 1}"}
    try:
        async with asyncio.timeout(deadline):
            # No Authorization: the URL is presigned (storage refuses two auths).
            async with client.stream("GET", url, headers=headers) as stored:
                status = stored.status_code
                if status == httpx2.codes.OK:
                    return None
                ensure(
                    status == httpx2.codes.PARTIAL_CONTENT,
                    lambda: refused(status, ErrorCode.ContentEmpty, "File"),
                )
                first, size = require(
                    content_range(stored.headers.get("content-range")),
                    ErrorCode.EntitycoreUnavailable,
                    "Storage answered without a range",
                )
                ensure(first == start, lambda: unavailable(ValueError("another range")))
                filled = 0
                async for chunk in stored.aiter_bytes():
                    end = filled + len(chunk)
                    ensure(end <= len(target), lambda: unavailable(ValueError("too many bytes")))
                    target[filled:end] = chunk
                    filled = end
                # the last block of a file is shorter than asked
                ensure(
                    filled == min(len(target), size - start),
                    lambda: unavailable(ValueError("short")),
                )
                return size
    except (httpx2.HTTPError, TimeoutError) as error:
        return match_error(error, {httpx2.HTTPError: unavailable, TimeoutError: unavailable})


class RangeFile(io.RawIOBase):
    """A read-only, seekable file over a presigned storage URL (what h5py opens).

    Reads run on a worker thread (``anyio.to_thread``) and fetch on the event loop, so they share
    the process's pooled HTTP client.

    Args:
        client: The process's HTTP client.
        url: The presigned storage URL.
        size: The file's size.
        first: The file's first bytes, already fetched (h5py starts there).
        deadline: Seconds allowed for each request.
    """

    def __init__(
        self, client: httpx2.AsyncClient, url: str, *, size: int, first: bytes, deadline: float
    ) -> None:
        """Start at byte 0, with ``first`` cached."""
        super().__init__()
        self._client, self._url, self._size, self._deadline = client, url, size, deadline
        self._blocks: OrderedDict[int, bytes] = OrderedDict({0: first})
        self._position = 0
        self.requests, self.fetched = 1, len(first)

    def readable(self) -> bool:
        """Always."""
        return True

    def seekable(self) -> bool:
        """Always."""
        return True

    def seek(self, offset: int, whence: int = io.SEEK_SET) -> int:
        """Move to ``offset`` from the start, the current position or the end."""
        base = {io.SEEK_SET: 0, io.SEEK_CUR: self._position, io.SEEK_END: self._size}[whence]
        self._position = max(0, base + offset)
        return self._position

    def tell(self) -> int:
        """The current position."""
        return self._position

    def readinto(self, buffer: Buffer) -> int:
        """Fill ``buffer`` from the current position; 0 at the end of the file."""
        view = memoryview(buffer).cast("B")
        wanted = min(len(view), self._size - self._position)
        if wanted <= 0:
            return 0
        if wanted >= BLOCK:  # a dataset chunk: straight into the buffer, not cached
            self._fetch(self._position, view[:wanted])
        else:
            done = 0
            while done < wanted:
                index, offset = divmod(self._position + done, BLOCK)
                block = self._block(index)
                take = min(wanted - done, len(block) - offset)
                view[done : done + take] = block[offset : offset + take]
                done += take
        self._position += wanted
        return wanted

    def close(self) -> None:
        """Drop the cached blocks."""
        if not self.closed:
            log.debug("ranged read", requests=self.requests, fetched=self.fetched, size=self._size)
            self._blocks.clear()
        super().close()

    def _block(self, index: int) -> bytes:
        block = self._blocks.get(index)
        if block is None:
            start = index * BLOCK
            target = bytearray(min(BLOCK, self._size - start))
            self._fetch(start, memoryview(target))
            block = self._blocks[index] = bytes(target)
            if len(self._blocks) > BLOCKS:
                self._blocks.popitem(last=False)  # the least recently used
        self._blocks.move_to_end(index)
        return block

    def _fetch(self, start: int, target: memoryview) -> None:
        size = from_thread.run(fetch, self._client, self._url, start, target, self._deadline)
        # ranges were honoured for the first block: a 200 now means storage changed its mind
        ensure(size is not None, lambda: unavailable(ValueError("Range ignored")))
        self.requests += 1
        self.fetched += len(target)
