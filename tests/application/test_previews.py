"""Files read in place: a queue of them answers fast, and every image is drawn in the end."""

import asyncio
from uuid import UUID

import pytest

from app.application.admission import Admission
from app.application.previews import Plan, Previews
from app.domain.errors import DomainError, ErrorCode
from app.domain.preview import Asset, Caller, EntityRoute, RenderSpec
from app.rendering.nwb import RangedRender

from tests.support import DATA, MEMBER, FakeEntityCore

ROUTE = EntityRoute.ElectricalCellRecording
CALLER = Caller(token=MEMBER)


class SlowEntityCore(FakeEntityCore):
    """Each drawing in place takes 50 ms; counts how many run at once."""

    at_once = most_at_once = 0

    async def drawn_in_place(
        self,
        caller: Caller,
        route: EntityRoute,
        entity_id: UUID,
        asset: Asset,
        render: RangedRender,
        spec: RenderSpec,
    ) -> bytes:
        self.at_once += 1
        self.most_at_once = max(self.most_at_once, self.at_once)
        await asyncio.sleep(0.05)
        self.at_once -= 1
        return await super().drawn_in_place(caller, route, entity_id, asset, render, spec)


async def test_a_queue_of_large_files_answers_fast_and_draws_them_all() -> None:
    fake = SlowEntityCore()
    admission = Admission(memory_bytes=10**9, downloads=4)
    previews = Previews(
        fake, concurrency=1, admission=admission, download_limit=1000, answer_seconds=0.01
    )
    content = (DATA / "correct_trace.nwb").read_bytes()
    plans: list[Plan] = []
    for _ in range(5):
        entity, asset = fake.add(ROUTE, content)
        plans.append(await previews.plan(CALLER, ROUTE, entity, asset, RenderSpec(dpi=50)))

    async def ask(plan: Plan) -> bytes | None:
        try:
            return await previews.draw(CALLER, plan)
        except DomainError as error:
            if error.code is not ErrorCode.AssetNotReady:
                raise
            return None

    assert await asyncio.gather(*map(ask, plans)) == [None] * 5
    async with asyncio.timeout(20):
        images = list(await asyncio.gather(*map(ask, plans)))
        while not all(images):
            await asyncio.sleep(0.05)
            images = list(await asyncio.gather(*map(ask, plans)))
    assert all(image and image.startswith(b"\x89PNG") for image in images)
    assert (fake.in_place_calls, fake.most_at_once) == (5, 1)  # each once, one at a time
    assert admission.in_use == 0


async def test_close_gives_the_slot_and_the_memory_back() -> None:
    fake = SlowEntityCore()
    admission = Admission(memory_bytes=10**9, downloads=4)
    previews = Previews(
        fake, concurrency=1, admission=admission, download_limit=1000, answer_seconds=0.01
    )
    entity, asset = fake.add(ROUTE, (DATA / "correct_trace.nwb").read_bytes())
    plan = await previews.plan(CALLER, ROUTE, entity, asset, RenderSpec(dpi=50))
    with pytest.raises(DomainError):
        await previews.draw(CALLER, plan)
    assert admission.in_use > 0
    await previews.close()
    assert admission.in_use == 0
