"""Sweeps padded with NaN (VU datasets) end at their last sample; long sweeps are thinned."""

import io

import numpy as np
import pytest
from PIL import Image as PILImage

from app.domain.errors import DomainError, ErrorCode
from app.domain.preview import EntityRoute, RenderSpec
from app.rendering import ephys
from app.rendering.registry import RENDERERS

from tests.support import nwb_file, same_pixels

RATE = 10_000.0  # Hz


def sweep() -> np.ndarray:
    """0.65 s around -72 mV: a narrow range, so whole-number labels would repeat."""
    return -0.072 + 0.0015 * np.sin(np.linspace(0, 6, 6_500))


def render(volts: np.ndarray, unit: str = "volts") -> bytes:
    content = nwb_file("acquisition/ic_1", volts, rate=RATE, unit=unit, conversion=1.0)
    return RENDERERS[EntityRoute.ElectricalCellRecording](content, RenderSpec(dpi=50))


def gray(image: bytes) -> np.ndarray:
    return np.asarray(PILImage.open(io.BytesIO(image)).convert("L"), dtype=int)


def test_a_nan_tail_draws_the_same_image_as_the_trace_alone() -> None:
    padded = np.concatenate([sweep(), np.full(29_500, np.nan)])  # padded to 3.6 s
    assert same_pixels(render(padded), render(sweep()))


def test_a_trace_without_samples_is_unreadable() -> None:
    with pytest.raises(DomainError) as caught:
        render(np.full(100, np.nan))
    assert caught.value.code is ErrorCode.AssetUnreadable


def test_one_sample_needs_no_sampling_rate() -> None:
    known, missing = (
        nwb_file("acquisition/ic_1", sweep()[:1], rate=rate, unit="volts", conversion=1.0)
        for rate in (RATE, np.nan)
    )
    draw = RENDERERS[EntityRoute.ElectricalCellRecording]
    assert same_pixels(draw(missing, RenderSpec(dpi=50)), draw(known, RenderSpec(dpi=50)))


@pytest.mark.filterwarnings("ignore:Tight layout not applied")  # the last one's labels are wide
@pytest.mark.parametrize("rate", [-1000.0, np.inf, 5.5e-16])  # the last: its axis is 9e19 ms long
def test_an_odd_sampling_rate_is_still_drawn(rate: float) -> None:
    content = nwb_file("acquisition/ic", sweep()[:50], rate=rate, unit="volts", conversion=1.0)
    image = RENDERERS[EntityRoute.ElectricalCellRecording](content, RenderSpec(dpi=50))
    assert (gray(image) < 128).any()


def test_a_thinned_sweep_draws_what_the_full_sweep_draws(monkeypatch: pytest.MonkeyPatch) -> None:
    rng = np.random.default_rng(1)
    volts = sweep()[np.arange(400_000) % 6_500] + 0.002 * rng.standard_normal(400_000)
    thinned = render(volts)
    monkeypatch.setattr(ephys, "MAX_POINTS", volts.size)  # draw every sample
    full = render(volts)

    assert not same_pixels(thinned, full)  # the thinning ran (it bounds the memory)
    # only anti-aliasing at the band's edges differs (0.12% of pixels here)
    assert (np.abs(gray(thinned) - gray(full)) > 64).mean() < 0.005


def test_an_infinite_sample_is_a_gap() -> None:
    infinite, missing = sweep(), sweep()
    infinite[[0, 3_000, -1]] = np.inf, -np.inf, np.inf
    missing[[0, 3_000, -1]] = np.nan
    assert same_pixels(render(infinite), render(missing))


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
