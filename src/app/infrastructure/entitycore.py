"""entitycore over HTTP (implements ``application.ports.EntityCore``).

One pooled client per process. Every call carries the caller's token; entitycore decides access.
Its 4xx keep their meaning; a timeout, network error, 429 or 5xx is ``ENTITYCORE_UNAVAILABLE``.
"""

import asyncio
import time
from collections.abc import Callable, Mapping
from typing import Any
from uuid import UUID

import anyio.to_process
import httpx2

from app.domain.errors import DomainError, ErrorCode
from app.domain.guards import ensure, match_error, require
from app.domain.preview import Asset, Caller, EntityRoute, RenderSpec
from app.infrastructure import ranges
from app.infrastructure.errors import refused, unavailable
from app.logs import get_logger
from app.rendering.nwb import RangedRender

log = get_logger("http.entitycore")

THUMBNAIL_VALIDATION = "thumbnail"  # validation result holding a model's trace
MODEL_TRACE_MEDIA_TYPE = "image/png"
REDIRECTS = frozenset({301, 302, 303, 307, 308})


def asset_of(row: Mapping[str, Any]) -> Asset:
    """The fields of an entitycore ``AssetRead`` this service uses.

    Examples:
        >>> asset_of({"id": str(UUID(int=1)), "content_type": "a/b", "size": 3, "x": 1}).size
        3
    """
    return Asset(
        id=row["id"],
        content_type=row["content_type"],
        size=row["size"],
        sha256_digest=row.get("sha256_digest"),
    )


class HttpEntityCore:
    """entitycore over HTTP.

    Args:
        client: The process's HTTP client (the caller owns and closes it).
        base_url: Root of the entitycore API.
        max_asset_bytes: Largest asset downloaded.
        download_seconds: Deadline of one whole download, or of one drawing in place (httpx's
            timeout is per read).
        ranged: Routes drawn in place (:meth:`drawn_in_place`): no size limit, as a file is not
            loaded whole.
    """

    def __init__(
        self,
        client: httpx2.AsyncClient,
        *,
        base_url: str,
        max_asset_bytes: int,
        download_seconds: float = 300.0,
        ranged: frozenset[EntityRoute] = frozenset(),
    ) -> None:
        """Store the configuration."""
        self._ranged = ranged
        self._client = client
        self._base = base_url.rstrip("/")
        self._max = max_asset_bytes
        self._deadline = download_seconds

    async def asset(
        self, caller: Caller, route: EntityRoute, entity_id: UUID, asset_id: UUID
    ) -> Asset:
        """The asset's metadata (size, sha256), read with the caller's token.

        Raises:
            DomainError: ``ASSET_TOO_LARGE`` over the limit, before it waits for memory (not for
                a ranged route: :func:`ranges.draw` raises it if storage ignores ranges).
        """
        row = await self._json(caller, f"/{route}/{entity_id}/assets/{asset_id}", what="Asset")
        asset = self._parsed(lambda: asset_of(row))
        if route not in self._ranged:
            self._within_limit(asset.size)
        return asset

    async def drawn_in_place(
        self,
        caller: Caller,
        route: EntityRoute,
        entity_id: UUID,
        asset: Asset,
        render: RangedRender,
        spec: RenderSpec,
    ) -> bytes:
        """``render`` of the asset, read with range requests in a worker process (no size limit).

        The deadline (or a cancel) kills the worker. It starts here, not in the queue: anyio,
        cancelled while a worker process starts (up to 1.6 s, measured), leaves it running for good.

        Raises:
            DomainError: ``CONTENT_EMPTY`` for no bytes; ``ASSET_TOO_LARGE`` if storage sends only
                whole files; entitycore or storage refused; ``ENTITYCORE_UNAVAILABLE`` on a
                network error; ``SERVICE_UNAVAILABLE`` past the deadline; the renderer's.
        """
        ensure(asset.size > 0, ErrorCode.ContentEmpty, "The asset has no content")
        location = await self._location(caller, route, entity_id, asset)
        try:
            async with asyncio.timeout(self._deadline):
                image, requests, fetched = await anyio.to_process.run_sync(
                    ranges.draw,
                    render,
                    location,
                    asset.size,
                    spec,
                    self._client.timeout.read,  # per step: a dead connection ends early
                    cancellable=True,
                )
        except TimeoutError as error:
            message = "The file was not drawn in time, try again later"
            late = DomainError(ErrorCode.ServiceUnavailable, message, seconds=self._deadline)
            match_error(error, {TimeoutError: lambda _: late})
        except DomainError as error:  # the 4xx says what; the log, why
            why = getattr(error, "__notes__", [])
            log.warning("drawing in place failed", code=error.code.value, why=why, size=asset.size)
            raise
        log.debug("drawn in place", requests=requests, fetched=fetched, size=asset.size)
        return image

    async def content(
        self, caller: Caller, route: EntityRoute, entity_id: UUID, asset: Asset
    ) -> bytes:
        """The asset's bytes: entitycore redirects to a presigned storage URL, read in a stream.

        Raises:
            DomainError: ``ASSET_TOO_LARGE`` over the limit (checked from the metadata, then
                while reading); ``CONTENT_EMPTY`` for no bytes.
        """
        self._within_limit(asset.size)
        location = await self._location(caller, route, entity_id, asset)
        chunks: list[bytes] = []
        total = 0
        try:
            # A slow storage stream would hold its slot and memory for good.
            async with asyncio.timeout(self._deadline):
                # No Authorization: the URL is presigned (storage refuses two auths).
                async with self._client.stream("GET", location) as stored:
                    status = stored.status_code
                    ensure(
                        stored.is_success, lambda: refused(status, ErrorCode.ContentEmpty, "File")
                    )
                    async for chunk in stored.aiter_bytes():
                        total += len(chunk)
                        self._within_limit(total)
                        chunks.append(chunk)
        except (httpx2.HTTPError, TimeoutError) as error:
            match_error(error, {httpx2.HTTPError: unavailable, TimeoutError: unavailable})
        ensure(total > 0, ErrorCode.ContentEmpty, "The asset has no content")
        return b"".join(chunks)

    async def _location(
        self, caller: Caller, route: EntityRoute, entity_id: UUID, asset: Asset
    ) -> str:
        """The presigned storage URL that entitycore redirects the download to."""
        path = f"/{route}/{entity_id}/assets/{asset.id}/download"
        response = await self._send(caller, path)
        if response.status_code not in REDIRECTS:
            raise refused(response.status_code, ErrorCode.AssetNotFound, "Asset")
        location = require(
            response.headers.get("location"), ErrorCode.ContentEmpty, "No download location"
        )
        # Follow only a web URL, never file:// or similar.
        ensure(
            location.startswith(("https://", "http://")), lambda: unavailable(ValueError(location))
        )
        return location

    async def model_trace(self, caller: Caller, entity_id: UUID) -> tuple[UUID, Asset]:
        """The latest ``thumbnail`` validation result of ``entity_id`` and its PNG asset."""
        page = await self._json(
            caller,
            f"/{EntityRoute.ValidationResult}",
            params={
                "name": THUMBNAIL_VALIDATION,
                "validated_entity_id": str(entity_id),
                # A re-run adds a row: entitycore returns only the latest one.
                "order_by": "-creation_date",
                "page_size": "1",
            },
            what="Validation result",
            not_found=ErrorCode.ValidationResultNotFound,
        )
        rows = self._parsed(lambda: list(page["data"]))
        latest = require(
            next(iter(rows), None),
            ErrorCode.ValidationResultNotFound,
            "No thumbnail validation result for this entity",
        )
        result_id = self._parsed(lambda: UUID(latest["id"]))
        # One call: each listed result carries its assets (entitycore's ValidationResultRead).
        assets = self._parsed(lambda: [asset_of(row) for row in latest["assets"]])
        png = require(
            next((a for a in assets if a.content_type == MODEL_TRACE_MEDIA_TYPE), None),
            ErrorCode.AssetNotFound,
            "The validation result has no PNG asset",
        )
        self._within_limit(png.size)
        return result_id, png

    async def _json(
        self,
        caller: Caller,
        path: str,
        *,
        what: str,
        params: Mapping[str, str] | None = None,
        not_found: ErrorCode = ErrorCode.AssetNotFound,
    ) -> Any:  # noqa: ANN401 - JSON
        response = await self._send(caller, path, params=params)
        ensure(response.is_success, lambda: refused(response.status_code, not_found, what))
        return self._parsed(response.json)

    async def _send(
        self, caller: Caller, path: str, *, params: Mapping[str, str] | None = None
    ) -> httpx2.Response:
        headers = {"Accept": "application/json", "Authorization": f"Bearer {caller.token}"}
        if caller.virtual_lab_id:
            headers["virtual-lab-id"] = str(caller.virtual_lab_id)
        if caller.project_id:
            headers["project-id"] = str(caller.project_id)
        started = time.perf_counter()
        try:
            response = await self._client.get(f"{self._base}{path}", headers=headers, params=params)
        except httpx2.HTTPError as error:
            match_error(error, {httpx2.HTTPError: unavailable})
        log.debug(
            "http request",
            path=path,  # never the query or a redirect URL: they can hold data
            status=response.status_code,
            duration_ms=round((time.perf_counter() - started) * 1000, 2),
        )
        return response

    def _within_limit(self, size: int) -> None:
        ensure(
            size <= self._max,
            ErrorCode.AssetTooLarge,
            "The asset is too large to draw",
            limit=self._max,
        )

    @staticmethod
    def _parsed[T](read: Callable[[], T]) -> T:
        """``read()``; an answer of the wrong shape means entitycore is not what we expect."""
        try:
            return read()
        except (KeyError, TypeError, ValueError) as error:
            return match_error(
                error, {KeyError: unavailable, TypeError: unavailable, ValueError: unavailable}
            )
