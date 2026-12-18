"""Sweeps padded with NaN (VU datasets) are drawn over their own time, not the padded length."""

import io

import h5py
import numpy as np
import pytest

from app.domain.errors import DomainError, ErrorCode
from app.domain.preview import EntityRoute, RenderSpec
from app.rendering import RENDERERS

from tests.support import same_pixels

RATE = 10_000.0  # Hz


def nwb(volts: np.ndarray) -> bytes:
    """A generic-layout NWB file (acquisition / response) holding one sweep."""
    buffer = io.BytesIO()
    with h5py.File(buffer, "w") as h5:
        response = h5.create_group("acquisition/ic_1")
        data = response.create_dataset("data", data=volts)
        data.attrs["unit"], data.attrs["conversion"] = "volts", 1.0
        response.create_dataset("starting_time", data=0.0).attrs["rate"] = RATE
    return buffer.getvalue()


def sweep() -> np.ndarray:
    """0.65 s around -72 mV: a narrow range, so whole-number labels would repeat."""
    return -0.072 + 0.0015 * np.sin(np.linspace(0, 6, 6_500))


def render(volts: np.ndarray) -> bytes:
    return RENDERERS[EntityRoute.ElectricalCellRecording](nwb(volts), RenderSpec(dpi=50))


def test_a_nan_tail_draws_the_same_image_as_the_trace_alone() -> None:
    padded = np.concatenate([sweep(), np.full(29_500, np.nan)])  # padded to 3.6 s
    assert same_pixels(render(padded), render(sweep()))


def test_a_trace_without_samples_is_unreadable() -> None:
    with pytest.raises(DomainError) as caught:
        render(np.full(100, np.nan))
    assert caught.value.code is ErrorCode.AssetUnreadable
