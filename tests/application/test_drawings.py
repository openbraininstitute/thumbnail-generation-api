"""Drawings that go on after their request was told to ask again."""

import asyncio
from collections.abc import Callable, Coroutine
from typing import Any

import pytest

from app.application import drawings as module
from app.application.drawings import Drawings
from app.domain.errors import DomainError, ErrorCode


class Slow:
    """Counts its calls; each waits for ``finish``, then gives ``outcome``."""

    def __init__(self, outcome: bytes | Exception = b"image") -> None:
        self.outcome = outcome
        self.calls = 0
        self.finish = asyncio.Event()

    async def __call__(self) -> bytes:
        self.calls += 1
        await self.finish.wait()
        if isinstance(self.outcome, Exception):
            raise self.outcome
        return self.outcome


async def code_of(
    drawings: Drawings, draw: Callable[[], Coroutine[Any, Any, bytes]], key: str = "k"
) -> ErrorCode:
    with pytest.raises(DomainError) as caught:
        await drawings.image(key, draw)
    return caught.value.code


async def settle() -> None:
    """Let a finished drawing and its callback run."""
    for _ in range(5):
        await asyncio.sleep(0)


async def test_asking_again_joins_the_drawing_then_gets_its_image() -> None:
    drawings, slow = Drawings(answer_seconds=0.01), Slow()
    assert await code_of(drawings, slow) is ErrorCode.AssetNotReady
    assert await code_of(drawings, slow) is ErrorCode.AssetNotReady  # joined, not drawn again
    slow.finish.set()
    await settle()
    assert [await drawings.image("k", slow) for _ in range(2)] == [b"image", b"image"]
    assert slow.calls == 1


async def test_a_fast_image_is_drawn_once_for_all_and_not_kept() -> None:
    drawings, slow = Drawings(answer_seconds=5), Slow()
    asyncio.get_running_loop().call_later(0.01, slow.finish.set)
    assert await asyncio.gather(*(drawings.image("k", slow) for _ in range(3))) == [b"image"] * 3
    assert slow.calls == 1
    await drawings.image("k", slow)  # nginx has it: the app holds no copy
    assert slow.calls == 2


async def test_a_failure_is_told_to_who_asks_again_then_forgotten(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(module, "ERROR_SECONDS", 0.05)
    drawings = Drawings(answer_seconds=0.01)
    slow = Slow(DomainError(ErrorCode.EntitycoreUnavailable, "down"))
    assert await code_of(drawings, slow) is ErrorCode.AssetNotReady
    slow.finish.set()
    await settle()
    assert await code_of(drawings, slow) is ErrorCode.EntitycoreUnavailable
    assert slow.calls == 1
    await asyncio.sleep(0.06)
    slow.outcome = b"image"
    assert await drawings.image("k", slow) == b"image"


async def test_a_crash_in_the_background_is_told_as_internal_without_its_text() -> None:
    drawings, slow = Drawings(answer_seconds=0.01), Slow(RuntimeError("secret internals"))
    assert await code_of(drawings, slow) is ErrorCode.AssetNotReady
    slow.finish.set()
    await settle()
    with pytest.raises(DomainError) as caught:
        await drawings.image("k", slow)
    assert (caught.value.code, caught.value.message) == (ErrorCode.Internal, "Internal error")


async def test_a_refusal_of_one_caller_never_reaches_another() -> None:
    """The first caller's token expired in the queue: the second draws with their own."""
    drawings = Drawings(answer_seconds=1)
    first = Slow(DomainError(ErrorCode.Unauthenticated, "expired"))
    second = Slow()
    second.finish.set()
    asyncio.get_running_loop().call_later(0.01, first.finish.set)
    started, joined = await asyncio.gather(code_of(drawings, first), code_of(drawings, second))
    assert (started, joined) == (ErrorCode.Unauthenticated, ErrorCode.AssetNotReady)
    assert await drawings.image("k", second) == b"image"


async def test_too_many_drawings_are_refused_but_a_running_one_is_joined(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(module, "MAX_RUNNING", 1)
    drawings, slow = Drawings(answer_seconds=0.01), Slow()
    assert await code_of(drawings, slow) is ErrorCode.AssetNotReady
    assert await code_of(drawings, slow, "other") is ErrorCode.ServiceUnavailable
    assert await code_of(drawings, slow) is ErrorCode.AssetNotReady
    slow.finish.set()
    await settle()
    assert await drawings.image("other", slow) == b"image"


async def test_only_the_newest_images_are_kept(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(module, "MAX_KEPT", 2)
    drawings, slow = Drawings(answer_seconds=0.01), Slow()
    await asyncio.gather(*(code_of(drawings, slow, key) for key in "abc"))
    slow.finish.set()
    await settle()
    for key in "bca":  # "a", the oldest, is drawn again
        assert await drawings.image(key, slow) == b"image"
    assert slow.calls == 4


async def test_close_stops_what_is_running() -> None:
    drawings, slow = Drawings(answer_seconds=0.01), Slow()
    assert await code_of(drawings, slow) is ErrorCode.AssetNotReady
    async with asyncio.timeout(1):
        await drawings.close()
    slow.finish.set()
    assert await drawings.image("k", slow) == b"image"  # nothing left of the stopped one
    assert slow.calls == 2
