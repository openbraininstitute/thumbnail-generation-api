"""Sweeps padded with NaN (VU datasets) are drawn over their own time, not the padded length."""

import io

import h5py
import numpy as np
import pytest
from PIL import Image as PILImage

from app.domain.errors import DomainError, ErrorCode
from app.domain.preview import EntityRoute, RenderSpec
from app.rendering import RENDERERS

from tests.support import same_pixels

RATE = 10_000.0  # Hz


def nwb(volts: np.ndarray, unit: str = "volts") -> bytes:
    """A generic-layout NWB file (acquisition / response) holding one sweep."""
    buffer = io.BytesIO()
    with h5py.File(buffer, "w") as h5:
        response = h5.create_group("acquisition/ic_1")
        data = response.create_dataset("data", data=volts)
        data.attrs["unit"], data.attrs["conversion"] = unit, 1.0
        response.create_dataset("starting_time", data=0.0).attrs["rate"] = RATE
    return buffer.getvalue()


def sweep() -> np.ndarray:
    """0.65 s around -72 mV: a narrow range, so whole-number labels would repeat."""
    return -0.072 + 0.0015 * np.sin(np.linspace(0, 6, 6_500))


def render(volts: np.ndarray, unit: str = "volts") -> bytes:
    return RENDERERS[EntityRoute.ElectricalCellRecording](nwb(volts, unit), RenderSpec(dpi=50))


def gray(image: bytes) -> np.ndarray:
    return np.asarray(PILImage.open(io.BytesIO(image)).convert("L"), dtype=int)


def test_a_nan_tail_draws_the_same_image_as_the_trace_alone() -> None:
    padded = np.concatenate([sweep(), np.full(29_500, np.nan)])  # padded to 3.6 s
    assert same_pixels(render(padded), render(sweep()))


def test_a_trace_without_samples_is_unreadable() -> None:
    with pytest.raises(DomainError) as caught:
        render(np.full(100, np.nan))
    assert caught.value.code is ErrorCode.AssetUnreadable


def test_nan_at_the_start_and_in_the_middle_keeps_the_y_axis() -> None:
    gaps = sweep()
    gaps[:40] = gaps[3_000:3_200] = np.nan
    drawn, whole = gray(render(gaps)), gray(render(sweep()))
    assert (drawn[:, :60] == whole[:, :60]).all()  # the y labels (300 px wide image)
    assert (drawn != whole).any()  # the gap


def test_a_trace_in_an_unknown_unit_keeps_its_shape() -> None:
    """Drawn unscaled: 1e-10 A is under the flat limit, which is in mV or pA."""
    current = 1e-10 * np.sin(np.linspace(0, 20, 6_500))
    inside = gray(render(current, unit="A"))[:, 100:250]  # no axis line at the sides
    assert (inside < 128).any(axis=1).sum() > 100  # of 200 rows; 4 when drawn flat
