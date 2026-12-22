"""An NWB file over the download limit, drawn in a worker process from HTTP range requests.

h5py runs every HDF5 call under one lock per process, and a read of a Python file runs inside
that call. A read over the network holds the lock for a whole round trip: in the service process,
one large file made every other NWB drawing wait for it (0.02 s became 2.7 s, measured). So
:func:`draw` runs in anyio's process pool, where the lock is its own (Bulkhead).

h5py opens a file with many small, scattered reads (36 reads and 85 KB to open one sweep of a
3.7 MB file). :class:`RangeFile` fetches whole blocks and keeps the last few (an LRU cache), so
memory stays near ``BLOCK * BLOCKS`` whatever the file size. A read of a block or more (a dataset
chunk) skips the cache and streams into h5py's buffer.

Measured on a 288 MB file of 400 sweeps: about 100 requests whatever the block size (h5py lists
the sweep groups, whose metadata is spread over the file); 64 KiB blocks fetch 7 MB, 1 MiB blocks
98 MB. A larger cache saved under 5% of the requests.
"""

import io
from collections import OrderedDict
from collections.abc import Buffer

import httpx2

from app.domain.errors import DomainError, ErrorCode
from app.domain.guards import ensure, match_error, require
from app.domain.preview import RenderSpec
from app.infrastructure.errors import refused, unavailable
from app.rendering.nwb import RangedRender

BLOCK = 64 * 1024  # metadata pieces are small: larger blocks fetch more bytes, not fewer times
BLOCKS = 8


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


class RangeFile(io.RawIOBase):
    """A read-only, seekable file over a presigned storage URL, which h5py opens.

    Args:
        client: The HTTP client of the requests.
        url: The presigned storage URL.
        size: The file's size, from its metadata.

    Attributes:
        requests: Range requests sent.
        fetched: Bytes received.
    """

    def __init__(self, client: httpx2.Client, url: str, size: int) -> None:
        """At byte 0, nothing fetched."""
        super().__init__()
        self._client, self._url, self._size = client, url, size
        self._blocks: OrderedDict[int, bytes] = OrderedDict()
        self._position = 0
        self.requests = self.fetched = 0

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
        """Fill ``buffer`` from the current position; 0 at the end of the file.

        Raises:
            DomainError: As :meth:`_fetch`.
        """
        view = memoryview(buffer).cast("B")
        wanted = min(len(view), self._size - self._position)
        if wanted <= 0:
            return 0
        if wanted >= BLOCK:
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
                self._blocks.popitem(last=False)
        self._blocks.move_to_end(index)
        return block

    def _fetch(self, start: int, target: memoryview) -> None:
        """Fill ``target`` with the file's bytes from ``start``.

        Raises:
            DomainError: ``ASSET_TOO_LARGE`` if storage sends only whole files; storage refused;
                ``ENTITYCORE_UNAVAILABLE`` on a network error or an answer of the wrong range.
        """
        headers = {"Range": f"bytes={start}-{start + len(target) - 1}"}
        try:
            # No Authorization: the URL is presigned (storage refuses two auths).
            with self._client.stream("GET", self._url, headers=headers) as stored:
                status = stored.status_code
                ensure(
                    status != httpx2.codes.OK,
                    ErrorCode.AssetTooLarge,
                    "Storage sends only whole files, and this one is too large to download",
                )
                ensure(
                    status == httpx2.codes.PARTIAL_CONTENT,
                    lambda: refused(status, ErrorCode.ContentEmpty, "File"),
                )
                answered = require(
                    content_range(stored.headers.get("content-range")),
                    lambda: unavailable(ValueError("no Content-Range")),
                )
                ensure(
                    answered == (start, self._size), lambda: unavailable(ValueError("other range"))
                )
                filled = 0
                for chunk in stored.iter_bytes():
                    end = filled + len(chunk)
                    ensure(end <= len(target), lambda: unavailable(ValueError("too many bytes")))
                    target[filled:end] = chunk
                    filled = end
                ensure(filled == len(target), lambda: unavailable(ValueError("too few bytes")))
        except httpx2.HTTPError as error:
            match_error(error, {httpx2.HTTPError: unavailable})
        self.requests += 1
        self.fetched += len(target)


def draw(
    render: RangedRender, url: str, size: int, spec: RenderSpec, timeout: float
) -> tuple[bytes, int, int]:
    """In a worker process: ``render`` the file at ``url``, read with range requests.

    Args:
        render: A renderer that reads a file in place (:data:`app.rendering.registry.RANGED`).
        url: The presigned storage URL.
        size: The file's size.
        spec: The drawing parameters.
        timeout: Seconds per step of each request (connect, read).

    Returns:
        The image, the requests sent and the bytes received.

    Raises:
        DomainError: As :meth:`RangeFile._fetch`, or the renderer's; its cause is a note, as neither
            the cause nor a log line leaves the worker (anyio sends its output to devnull).
    """
    try:
        with httpx2.Client(timeout=timeout) as client, RangeFile(client, url, size) as file:
            return render(file, spec), file.requests, file.fetched
    except DomainError as error:
        if error.__cause__ is not None:
            error.add_note(f"{type(error.__cause__).__name__}: {error.__cause__}")
        raise
