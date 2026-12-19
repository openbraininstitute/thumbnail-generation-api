"""NWB files read with range requests: same image, no size limit, a bounded cache, clear errors."""

import re
from collections.abc import Callable
from uuid import UUID, uuid4

import anyio.to_thread
import httpx2
import pytest

from app.domain.errors import DomainError, ErrorCode
from app.domain.preview import Asset, Caller, EntityRoute, RenderSpec
from app.infrastructure import ranges
from app.infrastructure.entitycore import HttpEntityCore
from app.rendering import RANGED, RENDERERS

from tests.support import DATA, same_pixels

NWB = (DATA / "correct_trace.nwb").read_bytes()
ROUTE = EntityRoute.ElectricalCellRecording
STORAGE = "https://storage.test/presigned?sig=secret"
CALLER = Caller(token="tok", virtual_lab_id=UUID(int=1), project_id=UUID(int=2))
ENTITY = uuid4()
ASSET = Asset(id=uuid4(), content_type="application/x-hdf5", size=len(NWB))


def storage(
    body: bytes, *, fail_after: int | None = None
) -> tuple[Callable[[httpx2.Request], httpx2.Response], list[httpx2.Request]]:
    """entitycore's redirect, then storage answering ``Range`` as S3 does (206 + Content-Range)."""
    seen: list[httpx2.Request] = []

    def handle(request: httpx2.Request) -> httpx2.Response:
        if request.url.host != "storage.test":
            return httpx2.Response(307, headers={"location": STORAGE})
        seen.append(request)
        if fail_after is not None and len(seen) > fail_after:
            raise httpx2.ReadError("reset", request=request)
        match = re.fullmatch(r"bytes=(\d+)-(\d+)", request.headers.get("range", ""))
        if match is None:
            return httpx2.Response(200, content=body)
        first, last = int(match[1]), min(int(match[2]), len(body) - 1)
        return httpx2.Response(
            206,
            content=body[first : last + 1],
            headers={"content-range": f"bytes {first}-{last}/{len(body)}"},
        )

    return handle, seen


def adapter(handle: Callable[[httpx2.Request], httpx2.Response]) -> HttpEntityCore:
    client = httpx2.AsyncClient(transport=httpx2.MockTransport(handle))
    return HttpEntityCore(
        client, base_url="https://entitycore.test", max_asset_bytes=100, ranged=frozenset(RANGED)
    )


async def drawn(core: HttpEntityCore) -> bytes:
    source = await core.reader(CALLER, ROUTE, ENTITY, ASSET)
    assert source is not None
    with source:  # reads fetch on the event loop: the render runs on a worker thread, as in draw
        return await anyio.to_thread.run_sync(RANGED[ROUTE], source, RenderSpec(dpi=100))


async def test_a_ranged_file_draws_the_pixels_of_the_downloaded_file() -> None:
    handle, seen = storage(NWB)
    image = await drawn(adapter(handle))
    assert same_pixels(image, RENDERERS[ROUTE](NWB, RenderSpec(dpi=100)))
    assert all("authorization" not in request.headers for request in seen)  # presigned
    assert all("range" in request.headers for request in seen)  # never the whole file


async def test_a_ranged_route_has_no_size_limit_but_others_keep_it() -> None:
    row = {"id": str(ASSET.id), "content_type": "x/y", "size": 10**12}
    core = adapter(lambda _: httpx2.Response(200, json=row))
    assert (await core.asset(CALLER, ROUTE, ENTITY, ASSET.id)).size == 10**12
    with pytest.raises(DomainError) as caught:
        await core.asset(CALLER, EntityRoute.CellMorphology, ENTITY, ASSET.id)
    assert caught.value.code is ErrorCode.AssetTooLarge


async def test_storage_that_ignores_ranges_gives_no_reader() -> None:
    def whole(request: httpx2.Request) -> httpx2.Response:
        if request.url.host != "storage.test":
            return httpx2.Response(307, headers={"location": STORAGE})
        return httpx2.Response(200, content=NWB)

    assert await adapter(whole).reader(CALLER, ROUTE, ENTITY, ASSET) is None


async def test_a_network_error_while_drawing_is_unavailable_not_unreadable() -> None:
    handle, _ = storage(NWB, fail_after=2)
    with pytest.raises(DomainError) as caught:
        await drawn(adapter(handle))
    assert caught.value.code is ErrorCode.EntitycoreUnavailable


async def test_a_wrong_range_is_unavailable() -> None:
    def shifted(request: httpx2.Request) -> httpx2.Response:
        if request.url.host != "storage.test":
            return httpx2.Response(307, headers={"location": STORAGE})
        return httpx2.Response(206, content=NWB[1:11], headers={"content-range": "bytes 1-10/99"})

    with pytest.raises(DomainError) as caught:
        await adapter(shifted).reader(CALLER, ROUTE, ENTITY, ASSET)
    assert caught.value.code is ErrorCode.EntitycoreUnavailable


async def test_the_cache_keeps_at_most_blocks(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ranges, "BLOCK", 4096)  # the 6.8 MB fixture: many blocks
    monkeypatch.setattr(ranges, "BLOCKS", 3)
    handle, _ = storage(NWB)
    core = adapter(handle)
    source = await core.reader(CALLER, ROUTE, ENTITY, ASSET)
    assert isinstance(source, ranges.RangeFile)

    def read_everywhere() -> int:
        cached = 0
        for offset in range(0, len(NWB), 100_000):
            source.seek(offset)
            assert source.read(10) == NWB[offset : offset + 10]
            cached = max(cached, len(source._blocks))  # noqa: SLF001 - the bound under test
        return cached

    assert await anyio.to_thread.run_sync(read_everywhere) == 3


async def test_an_empty_asset_is_content_empty() -> None:
    handle, _ = storage(b"")
    with pytest.raises(DomainError) as caught:
        await adapter(handle).reader(CALLER, ROUTE, ENTITY, ASSET.model_copy(update={"size": 0}))
    assert caught.value.code is ErrorCode.ContentEmpty
