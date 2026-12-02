import io
import json
from typing import NoReturn
from uuid import uuid4

import pytest

from app.api.access import PLAN_HEADER, PREFIX
from app.domain.errors import ErrorCode
from app.domain.preview import EntityRoute
from app.logs import configure_logging
from app.settings import ApiSettings, LogFormat, RenderSettings, Settings

from tests.support import DATA, OUTSIDER, FakeEntityCore, bearer, client

SWC = (DATA / "morphology.swc").read_bytes()
MORPHOLOGY = "/core/cell-morphology/preview"


@pytest.fixture
def fake() -> FakeEntityCore:
    return FakeEntityCore()


async def test_a_reader_gets_204_and_the_images_etag_without_a_download(
    fake: FakeEntityCore,
) -> None:
    entity, asset = fake.add(EntityRoute.CellMorphology, SWC)
    params = {"entity_id": str(entity), "asset_id": str(asset), "dpi": "100"}
    async with client(fake) as http:
        gate = await http.get(PREFIX + MORPHOLOGY, params=params, headers=bearer())
        image = await http.get(MORPHOLOGY, params=params, headers=bearer())
        other = await http.get(
            PREFIX + MORPHOLOGY, params={**params, "dpi": "50"}, headers=bearer()
        )
    assert gate.status_code == 204
    assert gate.content == b""
    assert gate.headers["etag"] == image.headers["etag"]
    assert other.headers["etag"] != gate.headers["etag"]
    assert fake.content_calls == 1


@pytest.mark.parametrize(
    ("headers", "params", "refusal"),
    [
        pytest.param(bearer(OUTSIDER), {}, None, id="entitycore-404"),
        pytest.param({}, {}, None, id="no-token-401"),
        pytest.param(bearer(), {"dpi": "5"}, None, id="bad-input-422"),
        pytest.param(bearer(), {}, ErrorCode.Unauthenticated, id="token-refused"),
    ],
)
async def test_everything_else_is_403(
    fake: FakeEntityCore, headers: dict[str, str], params: dict[str, str], refusal: ErrorCode | None
) -> None:
    entity, asset = fake.add(EntityRoute.CellMorphology, SWC)
    fake.refusal = refusal
    query = {"entity_id": str(entity), "asset_id": str(asset), **params}
    async with client(fake) as http:
        gate = await http.get(PREFIX + MORPHOLOGY, params=query, headers=headers)
    assert gate.status_code == 403
    assert fake.content_calls == 0


async def test_entitycore_down_is_503_so_nginx_does_not_ask_again(fake: FakeEntityCore) -> None:
    entity, asset = fake.add(EntityRoute.CellMorphology, SWC)
    fake.refusal = ErrorCode.EntitycoreUnavailable
    params = {"entity_id": str(entity), "asset_id": str(asset)}
    async with client(fake) as http:
        gate = await http.get(PREFIX + MORPHOLOGY, params=params, headers=bearer())
    assert gate.status_code == 503


async def test_a_miss_reads_the_metadata_once_with_the_checks_plan(fake: FakeEntityCore) -> None:
    entity, asset = fake.add(EntityRoute.CellMorphology, SWC)
    params = {"entity_id": str(entity), "asset_id": str(asset), "dpi": "100"}
    async with client(fake) as http:
        gate = await http.get(PREFIX + MORPHOLOGY, params=params, headers=bearer())
        plan = {PLAN_HEADER: gate.headers[PLAN_HEADER]}
        image = await http.get(MORPHOLOGY, params=params, headers=bearer(**plan))
    assert image.status_code == 200
    assert image.headers["etag"] == gate.headers["etag"]
    assert (fake.asset_calls, fake.content_calls) == (1, 1)


async def test_an_allowed_check_logs_entitycores_time_at_info(fake: FakeEntityCore) -> None:
    entity, asset = fake.add(EntityRoute.CellMorphology, SWC)
    params = {"entity_id": str(entity), "asset_id": str(asset)}
    stream = io.StringIO()
    configure_logging(level="INFO", fmt=LogFormat.Json, stream=stream, cache=False)
    try:
        async with client(fake) as http:
            gate = await http.get(PREFIX + MORPHOLOGY, params=params, headers=bearer())
    finally:
        configure_logging(level="DEBUG", fmt=LogFormat.Json, stream=io.StringIO(), cache=False)
    lines = [json.loads(line) for line in stream.getvalue().splitlines()]
    check = next(line for line in lines if line.get("path") == PREFIX + MORPHOLOGY)
    assert gate.status_code == 204
    assert check["level"] == "INFO"
    assert "meta_ms" in check


async def test_the_gate_follows_the_base_path_and_every_route(fake: FakeEntityCore) -> None:
    result_id, asset = fake.add(EntityRoute.ValidationResult, b"png", content_type="image/png")
    model = uuid4()
    fake.model_traces[model] = (result_id, asset)
    based = Settings(api=ApiSettings(base_path="/api/thumbs"), render=RenderSettings())
    async with client(fake, based) as http:
        gate = await http.get(
            f"{PREFIX}/api/thumbs/core/model-trace/preview",
            params={"entity_id": str(model)},
            headers=bearer(),
        )
        unknown = await http.get(f"{PREFIX}/api/thumbs/nothing-here", headers=bearer())
    assert gate.status_code == 204
    assert gate.headers["etag"].startswith('"')
    assert unknown.status_code == 403


async def test_a_crash_during_the_check_is_403_too(
    fake: FakeEntityCore, monkeypatch: pytest.MonkeyPatch
) -> None:
    entity, asset = fake.add(EntityRoute.CellMorphology, SWC)

    async def crash(*_: object) -> NoReturn:
        raise RuntimeError("odd AssetRead")

    monkeypatch.setattr(fake, "asset", crash)
    params = {"entity_id": str(entity), "asset_id": str(asset)}
    async with client(fake) as http:
        gate = await http.get(PREFIX + MORPHOLOGY, params=params, headers=bearer())
    assert gate.status_code == 403
