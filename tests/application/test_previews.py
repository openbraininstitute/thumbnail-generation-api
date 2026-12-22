"""Files read in place: one deadline covers the wait for the worker and the drawing."""

import asyncio
from uuid import UUID

from app.application.admission import Admission
from app.application.previews import Previews
from app.domain.errors import DomainError, ErrorCode
from app.domain.preview import Asset, Caller, EntityRoute, RenderSpec
from app.rendering.nwb import RangedRender

from tests.support import DATA, MEMBER, FakeEntityCore

ROUTE = EntityRoute.ElectricalCellRecording
CALLER = Caller(token=MEMBER)


class StuckEntityCore(FakeEntityCore):
    """Never finishes a drawing in place until ``stuck`` is cleared."""

    stuck = True

    async def drawn_in_place(
        self,
        caller: Caller,
        route: EntityRoute,
        entity_id: UUID,
        asset: Asset,
        render: RangedRender,
        spec: RenderSpec,
        until: float,
    ) -> bytes:
        if self.stuck:
            await asyncio.sleep(60)
        return await super().drawn_in_place(caller, route, entity_id, asset, render, spec, until)


async def test_a_long_queue_ends_at_the_deadline_and_gives_everything_back() -> None:
    fake = StuckEntityCore()
    entity, asset = fake.add(ROUTE, (DATA / "correct_trace.nwb").read_bytes())
    admission = Admission(memory_bytes=10**9, downloads=4)
    previews = Previews(
        fake, concurrency=1, admission=admission, download_limit=1000, in_place_seconds=0.2
    )
    plan = await previews.plan(CALLER, ROUTE, entity, asset, RenderSpec(dpi=50))

    async with asyncio.timeout(2):  # together: a queued one does not start its own 0.2 s
        late = await asyncio.gather(
            *(previews.draw(CALLER, plan) for _ in range(20)), return_exceptions=True
        )
    codes = {error.code for error in late if isinstance(error, DomainError)}
    assert (len(late), codes) == (20, {ErrorCode.ServiceUnavailable})  # 503: worth retrying

    assert admission.in_use == 0
    fake.stuck = False
    assert (await previews.draw(CALLER, plan)).startswith(b"\x89PNG")
