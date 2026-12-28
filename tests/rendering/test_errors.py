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
