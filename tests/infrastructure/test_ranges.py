"""NWB files over the download limit: read with range requests, drawn in a worker process."""

import asyncio
import re
import threading
import time
from collections.abc import Callable, Generator
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from uuid import UUID, uuid4

import anyio.to_process
import httpx2
import pytest

from app.domain.errors import DomainError, ErrorCode
from app.domain.preview import Asset, Caller, EntityRoute, RenderSpec
from app.infrastructure import ranges
from app.infrastructure.entitycore import WORKER_START_SECONDS, HttpEntityCore
from app.rendering.registry import RANGED, RENDERERS

from tests.support import DATA, same_pixels

NWB = (DATA / "correct_trace.nwb").read_bytes()
ROUTE = EntityRoute.ElectricalCellRecording
SPEC = RenderSpec(dpi=100)
STORAGE = "https://storage.test/presigned?sig=secret"
CALLER = Caller(token="tok", virtual_lab_id=UUID(int=1), project_id=UUID(int=2))
ENTITY = uuid4()
FAR = float("inf")  # no deadline
ASSET = Asset(id=uuid4(), content_type="application/x-hdf5", size=len(NWB))


def partial(body: bytes, range_header: str) -> tuple[int, bytes, dict[str, str]]:
    """Storage's answer to a ``Range`` header, as S3 gives it (206 and ``Content-Range``)."""
    match = re.fullmatch(r"bytes=(\d+)-(\d+)", range_header)
    if match is None:
        return 200, body, {}
    first, last = int(match[1]), min(int(match[2]), len(body) - 1)
    return 206, body[first : last + 1], {"content-range": f"bytes {first}-{last}/{len(body)}"}


def storage(
    body: bytes, *, fail_after: int | None = None
) -> tuple[Callable[[httpx2.Request], httpx2.Response], list[httpx2.Request]]:
    seen: list[httpx2.Request] = []

    def handle(request: httpx2.Request) -> httpx2.Response:
        seen.append(request)
        if fail_after is not None and len(seen) > fail_after:
            raise httpx2.ReadError("reset", request=request)
        status, content, headers = partial(body, request.headers.get("range", ""))
        return httpx2.Response(status, content=content, headers=headers)

    return handle, seen


def drawn(handle: Callable[[httpx2.Request], httpx2.Response], size: int = len(NWB)) -> bytes:
    with (
        httpx2.Client(transport=httpx2.MockTransport(handle)) as client,
        ranges.RangeFile(client, STORAGE, size) as file,
    ):
        return RANGED[ROUTE](file, SPEC)


def test_a_range_file_draws_the_pixels_of_the_whole_file() -> None:
    handle, seen = storage(NWB)
    assert same_pixels(drawn(handle), RENDERERS[ROUTE](NWB, SPEC))
    assert all("range" in request.headers for request in seen)
    assert all("authorization" not in request.headers for request in seen)  # presigned


def test_storage_that_sends_whole_files_is_too_large() -> None:
    with pytest.raises(DomainError) as caught:
        drawn(lambda _: httpx2.Response(200, content=NWB))
    assert caught.value.code is ErrorCode.AssetTooLarge


def test_a_network_error_while_drawing_is_unavailable_not_unreadable() -> None:
    handle, _ = storage(NWB, fail_after=2)
    with pytest.raises(DomainError) as caught:
        drawn(handle)
    assert caught.value.code is ErrorCode.EntitycoreUnavailable


@pytest.mark.parametrize("content_range", ["bytes 1-10/99", f"bytes 0-9/{len(NWB) + 1}", None])
def test_an_answer_of_another_range_or_file_is_unavailable(content_range: str | None) -> None:
    headers = {"content-range": content_range} if content_range else {}
    with pytest.raises(DomainError) as caught:
        drawn(lambda _: httpx2.Response(206, content=NWB[:10], headers=headers))
    assert caught.value.code is ErrorCode.EntitycoreUnavailable


def test_the_cache_keeps_at_most_blocks(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ranges, "BLOCK", 4096)
    monkeypatch.setattr(ranges, "BLOCKS", 3)
    handle, _ = storage(NWB)
    with (
        httpx2.Client(transport=httpx2.MockTransport(handle)) as client,
        ranges.RangeFile(client, STORAGE, len(NWB)) as file,
    ):
        cached = 0
        for offset in range(0, len(NWB), 100_000):
            file.seek(offset)
            assert file.read(10) == NWB[offset : offset + 10]
            cached = max(cached, len(file._blocks))  # noqa: SLF001 - the bound under test
    assert cached == 3


def entitycore(location: str) -> HttpEntityCore:
    """entitycore over a mock transport: a 1 TB asset, downloaded from ``location``."""
    row = {"id": str(ASSET.id), "content_type": "x/y", "size": 10**12}

    def handle(request: httpx2.Request) -> httpx2.Response:
        if request.url.path.endswith("/download"):
            return httpx2.Response(307, headers={"location": location})
        return httpx2.Response(200, json=row)

    client = httpx2.AsyncClient(transport=httpx2.MockTransport(handle))
    return HttpEntityCore(
        client,
        base_url="https://entitycore.test",
        max_asset_bytes=100,
        ranged=frozenset(RANGED),
    )


async def test_a_ranged_route_has_no_size_limit() -> None:
    assert (await entitycore(STORAGE).asset(CALLER, ROUTE, ENTITY, ASSET.id)).size == 10**12


@pytest.mark.parametrize("route", [EntityRoute.CellMorphology, EntityRoute.IonChannelRecording])
async def test_other_routes_keep_the_size_limit(route: EntityRoute) -> None:
    """Ion channels (NWB too): every sample is plotted, so memory follows the file's size."""
    with pytest.raises(DomainError) as caught:
        await entitycore(STORAGE).asset(CALLER, route, ENTITY, ASSET.id)
    assert caught.value.code is ErrorCode.AssetTooLarge


async def test_an_empty_asset_is_content_empty() -> None:
    empty = ASSET.model_copy(update={"size": 0})
    with pytest.raises(DomainError) as caught:
        await entitycore(STORAGE).drawn_in_place(
            CALLER, ROUTE, ENTITY, empty, RANGED[ROUTE], SPEC, FAR
        )
    assert caught.value.code is ErrorCode.ContentEmpty


async def test_no_worker_starts_just_before_the_deadline(monkeypatch: pytest.MonkeyPatch) -> None:
    """anyio leaves a worker process running when it is cancelled during its start."""
    started: list[object] = []

    async def run_sync(*args: object, **_: object) -> tuple[bytes, int, int]:
        started.append(args)
        return b"image", 1, 1

    monkeypatch.setattr(anyio.to_process, "run_sync", run_sync)
    now = asyncio.get_running_loop().time()
    draw = entitycore(STORAGE).drawn_in_place
    with pytest.raises(TimeoutError):
        await draw(CALLER, ROUTE, ENTITY, ASSET, RANGED[ROUTE], SPEC, now + WORKER_START_SECONDS)
    assert not started
    late = now + WORKER_START_SECONDS + 30
    assert await draw(CALLER, ROUTE, ENTITY, ASSET, RANGED[ROUTE], SPEC, late) == b"image"


@contextmanager
def served(body: bytes, delay: float = 0.0) -> Generator[str]:
    """``body`` over real HTTP with ``Range`` support: a worker process cannot use a mock."""

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            time.sleep(delay)
            status, content, headers = partial(body, self.headers.get("Range", ""))
            self.send_response(status)
            for name, value in {**headers, "content-length": str(len(content))}.items():
                self.send_header(name, value)
            self.end_headers()
            self.wfile.write(content)

        def log_message(self, format: str, *args: object) -> None:  # noqa: A002
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        yield f"http://127.0.0.1:{server.server_port}/file"
    finally:
        server.shutdown()
        server.server_close()


async def test_a_worker_process_draws_says_why_it_cannot_and_stops_when_cancelled() -> None:
    """One test: anyio kills its workers when the root task ends, and each test is one."""
    with served(NWB) as url:
        image = await entitycore(url).drawn_in_place(
            CALLER, ROUTE, ENTITY, ASSET, RANGED[ROUTE], SPEC, FAR
        )
    assert same_pixels(image, RENDERERS[ROUTE](NWB, SPEC))

    broken = ASSET.model_copy(update={"size": 1000})
    with served(b"x" * 1000) as url, pytest.raises(DomainError) as caught:
        await entitycore(url).drawn_in_place(
            CALLER, ROUTE, ENTITY, broken, RANGED[ROUTE], SPEC, FAR
        )
    assert caught.value.code is ErrorCode.AssetUnreadable
    assert "OSError" in caught.value.__notes__[0]  # h5py's reason, for the log

    with served(NWB, delay=5.0) as url:
        started = time.perf_counter()
        with pytest.raises(TimeoutError):
            async with asyncio.timeout(1.0):
                await entitycore(url).drawn_in_place(
                    CALLER, ROUTE, ENTITY, ASSET, RANGED[ROUTE], SPEC, FAR
                )
    assert time.perf_counter() - started < 4  # not the 5 s the storage takes
