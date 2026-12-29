"""A file that is not what a renderer reads is ASSET_UNREADABLE (422), not a crash (500)."""

import json

import numpy as np
import pytest

from app.domain.errors import DomainError, ErrorCode
from app.domain.preview import EntityRoute, RenderSpec
from app.rendering import nwb
from app.rendering.registry import RENDERERS

from tests.support import DATA, nwb_file


@pytest.mark.parametrize(
    "route",
    [
        EntityRoute.CellMorphology,
        EntityRoute.ElectricalCellRecording,
        EntityRoute.IonChannelRecording,
        EntityRoute.SingleNeuronSimulation,
    ],
)
def test_garbage_is_unreadable(route: EntityRoute) -> None:
    with pytest.raises(DomainError) as caught:
        RENDERERS[route](b"\x00 not a file", RenderSpec(target="stimulus"))
    assert caught.value.code is ErrorCode.AssetUnreadable


def test_ion_channel_file_given_to_ephys_is_unreadable() -> None:
    with pytest.raises(DomainError) as caught:
        RENDERERS[EntityRoute.ElectricalCellRecording](
            (DATA / "ion_channel_recording.nwb").read_bytes(), RenderSpec()
        )
    assert caught.value.code is ErrorCode.AssetUnreadable


@pytest.mark.parametrize("shape", [(5,), (5, 2, 2)])
def test_activation_data_of_another_shape_is_unreadable(shape: tuple[int, ...]) -> None:
    name = "acquisition/timeseries/Activation/repetitions/repetition1"
    with pytest.raises(DomainError) as caught:
        RENDERERS[EntityRoute.IonChannelRecording](nwb_file(name, np.zeros(shape)), RenderSpec())
    assert caught.value.code is ErrorCode.AssetUnreadable


@pytest.mark.parametrize(
    "swc",
    [
        "",
        "1 3 0 0 0 1 -1",
        "1 3 1e39 0 0 1 -1\n2 3 1e39 5 0 1 1",
        "1 1 1e39 0 0 5 -1\n2 3 9 9 0 1 1\n3 3 20 9 0 1 2",
        "1 1 0 0 0 1e39 -1\n2 3 9 9 0 1 1\n3 3 20 9 0 1 2",
        "1 1 0 0 0 5 -1\n2 1 0 0 1e39 5 1",
        "1 1 0 0 0 5 -1\n2 1 4 0 0 1e39 1",
        "1 1 0 1e20 0 5 -1",
        "1 1 1e20 0 0 5 -1",
    ],
    ids=[
        "empty",
        "one-point-no-soma",
        "all-at-infinity",
        "soma-at-infinity",
        "infinite-soma",
        "cylinder-to-infinity",
        "infinite-cylinder",
        "too-far-in-y",
        "too-far-in-x",
    ],
)
def test_a_morphology_with_nothing_to_draw_is_unreadable(swc: str) -> None:
    with pytest.raises(DomainError) as caught:
        RENDERERS[EntityRoute.CellMorphology](swc.encode(), RenderSpec())
    assert caught.value.code is ErrorCode.AssetUnreadable


@pytest.mark.parametrize("rate", [0.0, np.nan, 1e-320, 1e-300, -1e-300])
def test_a_recording_without_a_usable_rate_is_unreadable(rate: float) -> None:
    content = nwb_file("acquisition/ic", np.ones(50), rate=rate, unit="volts", conversion=1.0)
    with pytest.raises(DomainError) as caught:
        RENDERERS[EntityRoute.ElectricalCellRecording](content, RenderSpec())
    assert caught.value.code is ErrorCode.AssetUnreadable


def test_simulation_without_the_target_is_plot_data_not_found() -> None:
    empty = json.dumps({"stimulus": [], "simulation": {}}).encode()
    with pytest.raises(DomainError) as caught:
        RENDERERS[EntityRoute.SingleNeuronSimulation](empty, RenderSpec(target="simulation"))
    assert caught.value.code is ErrorCode.PlotDataNotFound


def test_a_decompression_bomb_is_refused_before_reading(monkeypatch: pytest.MonkeyPatch) -> None:
    """A small compressed NWB file can hold a huge dataset: refused from its declared size."""
    monkeypatch.setattr(nwb, "MAX_DECODED_BYTES", 1024)  # the fixture's sweep is far larger
    with pytest.raises(DomainError) as caught:
        RENDERERS[EntityRoute.ElectricalCellRecording](
            (DATA / "correct_trace.nwb").read_bytes(), RenderSpec()
        )
    assert caught.value.code is ErrorCode.AssetTooLarge
