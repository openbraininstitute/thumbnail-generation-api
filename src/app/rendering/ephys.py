"""Electrical cell recording (NWB) → one sweep of the response, in mV or pA over ms."""

from typing import Any, cast

import h5py
import numpy as np
from matplotlib.lines import Line2D
from numpy.typing import NDArray
from pydantic import ConfigDict

from app.domain.guards import ensure, match_error
from app.domain.preview import RenderSpec
from app.domain.types import Value
from app.rendering.canvas import Axis, LabelledCanvas, autoscaled
from app.rendering.common import parsed, unreadable
from app.rendering.nwb import (
    Source,
    attribute,
    opened,
    read_array,
    select_element,
    select_protocol,
    select_response,
)

FIGSIZE = (6, 4)
FONTSIZE = 16
# Points drawn at most. matplotlib costs ~90 B per point (3 GB for a 32M-sample sweep); an image is
# at most 3600 px wide (6 in x 600 dpi), so more points add memory, not pixels. Real sweeps (12k-30k
# samples) stay under it and are drawn as they are.
MAX_POINTS = 100_000
# A y range under this many mV or pA is drawn flat: 3-decimal labels are up to 0.0005 off, within
# 2% of the span (see _labels) only from here.
FLAT = 0.025
# Seconds. A longer trace (a sampling rate of 1e-300) has no ticks: np.arange fails on a step over
# 64 bits, and the step is a fifth of the axis, in ms.
LONGEST = 2**64 / 200


class Trace(Value):
    """One response trace, already multiplied by its conversion factor."""

    model_config = ConfigDict(frozen=True, extra="forbid", arbitrary_types_allowed=True)

    data: NDArray[Any]
    unit: str
    rate: float


def read_trace(content: Source) -> Trace:
    """The trace to draw, from an LNMC data-organization NWB file or a generic one.

    Raises:
        DomainError: ``ASSET_UNREADABLE`` when an expected group or attribute is missing.
    """
    with opened(content) as h5:
        try:
            response = _lnmc_response(h5)
        except KeyError as error:  # no LNMC group: the generic layout
            response = match_error(error, {KeyError: lambda _: _generic_response(h5)})
        unit = str(attribute(response, "data", "unit"))
        rate = float(cast("float", attribute(response, "starting_time", "rate")))
        conversion = float(cast("float", attribute(response, "data", "conversion")))
        data = read_array(response, "data", np.float64) * conversion
    return Trace(data=data, unit=unit, rate=rate)


def _lnmc_response(h5: h5py.File) -> h5py.Group:
    """LNMC layout: cell / protocol / repetition / sweep / response."""
    cells = cast("h5py.Group", h5["data_organization"])
    cell = cells[select_element(list(cells.keys()), n=0, what="cell")]
    protocol = cell[select_protocol(list(cell.keys()))]
    repetition = protocol[select_element(list(protocol.keys()), n=0, what="repetition")]
    sweep = repetition[select_element(list(repetition.keys()), n=-3, what="sweep")]
    return sweep[select_response(list(sweep.keys()))]


def _generic_response(h5: h5py.File) -> h5py.Group:
    """Generic layout: acquisition / response."""
    acquisition = cast("h5py.Group", h5["acquisition"])
    return acquisition[select_element(list(acquisition.keys()), n=-3)]


def _ticks(start: float, end: float, axis: str, flat: float = FLAT) -> NDArray[Any]:
    """Tick positions: on x, even steps of whole hundreds then the end; on y, five, min to max.

    A range under ``flat`` gets the whole numbers around it.

    Examples:
        >>> _ticks(-72.0, -72.0, "y").tolist()
        [-72.0]
        >>> len(_ticks(-74.2, -70.6, "y"))  # np.arange gave a 6th tick past the max here
        5
        >>> _ticks(-72.0003, -71.9997, "y").tolist()  # too narrow for 3 decimals: flat
        [-73.0, -71.0]
        >>> _ticks(-72.0, -71.99, "y").tolist()
        [-72.0, -71.0]
        >>> _ticks(-0.25, 0.25, "y", flat=0.0).tolist(), _ticks(0.5, 0.5, "y", flat=0.0).tolist()
        ([-0.25, -0.125, 0.0, 0.125, 0.25], [0.0, 1.0])
        >>> _ticks(0.0, 200.0, "x").tolist()  # no rounded tick on top of the end
        [0.0, 100.0, 200.0]
        >>> _ticks(0.0, 650.0, "x").tolist()  # even steps (rounding each one skipped 200)
        [0.0, 100.0, 200.0, 300.0, 400.0, 500.0, 650.0]
        >>> _ticks(0.0, 1379.0, "x").tolist()  # 1200 is 13% from the end: "1200" touched "1379"
        [0.0, 300.0, 600.0, 900.0, 1379.0]
    """
    if end == start or end - start < flat:
        return np.unique([np.floor(start), np.ceil(end)])
    if axis == "x":
        step = 100 * max(1, round((end - start) / 500))  # about 5 steps of whole hundreds
        # no tick within 15% of the end: its label would touch (or equal) the end's (13% did)
        return np.append(np.arange(start, end - 0.15 * (end - start), step), end)
    return np.linspace(start, end, 5)


def _thin(data: NDArray[Any], points: int) -> tuple[NDArray[Any], NDArray[Any]]:
    """Sample indices and values to draw: all, or each bin's min and max (min-max decimation).

    Bins are far narrower than a pixel, so the line covers the same pixels; the trace's min, max
    and the first and last sample's positions are kept, so the axes do not change.

    Examples:
        >>> index, values = _thin(np.array([0.0, 5.0, 1.0, 4.0, 2.0, 3.0]), points=4)
        >>> index.tolist(), values.tolist()
        ([0, 2, 3, 5], [0.0, 5.0, 2.0, 4.0])
        >>> nan = np.nan  # skipped in a bin; a bin of only NaN stays a gap
        >>> _thin(np.array([0.0, nan, nan, nan, nan, 9.0, 3.0, 4.0]), points=6)[1].tolist()
        [0.0, 0.0, nan, nan, 3.0, 9.0]
        >>> _thin(np.array([1.0, 2.0]), points=4)[1].tolist()  # short: as it is
        [1.0, 2.0]
    """
    if data.size <= points:
        return np.arange(data.size), data
    starts = np.linspace(0, data.size, points // 2, endpoint=False).astype(np.intp)
    index = np.column_stack([starts, np.append(starts[1:], data.size) - 1]).ravel()
    # fmin/fmax skip NaN, so the y range stays exact; a bin of only NaN stays a gap
    values = np.column_stack([np.fmin.reduceat(data, starts), np.fmax.reduceat(data, starts)])
    return index, values.ravel()


def _duration(npoints: int, rate: float) -> float:
    """When the last of ``npoints`` samples is drawn, in seconds. One sample needs no rate.

    Raises:
        DomainError: ``ASSET_UNREADABLE`` when ``rate`` gives no time axis (0, NaN, nearly 0).

    Examples:
        >>> _duration(500, 1000.0), _duration(1, 0.0)
        (0.5, 0.0)
    """
    if npoints == 1:
        return 0.0
    duration = npoints / rate if rate else np.inf
    ensure(
        abs(duration) < LONGEST,  # False for NaN too
        lambda: unreadable("The recording has no usable sampling rate"),
    )
    return duration


def _labels(ticks: NDArray[Any]) -> list[str]:
    """Tick labels with the fewest decimals (up to 3) that keep them apart and on their ticks.

    A label may be off its tick by 2% of the axis span: about a pixel on a thumbnail.

    Examples:
        >>> _labels(np.array([0.0, 600.0, 1200.0]))
        [' 0', '600', '1200']
        >>> _labels(np.array([-74.2, -73.4, -72.6, -71.8]))
        ['-74.2', '-73.4', '-72.6', '-71.8']
        >>> _labels(np.array([-73.6, -72.6, -71.6]))  # apart as whole numbers, but 0.4 off
        ['-73.6', '-72.6', '-71.6']
        >>> _labels(np.array([-0.4, 50.0, 100.0, 150.0, 200.0]))  # no "-0"
        [' 0', '50', '100', '150', '200']
    """
    span = np.ptp(ticks)
    for digits in range(3):
        rounded = np.round(ticks, digits) + 0.0  # -0.0 + 0.0 is 0.0: no "-0" label
        labels = [f"{tick:2.{digits}f}" for tick in rounded]
        if len(set(labels)) == len(labels) and np.abs(rounded - ticks).max() <= 0.02 * span:
            return labels
    return [f"{tick:2.3f}" for tick in np.round(ticks, 3) + 0.0]


def render(content: Source, spec: RenderSpec) -> bytes:
    """Draw the response trace in ``content`` (an NWB file).

    Raises:
        DomainError: ``ASSET_UNREADABLE`` when the file is not a readable recording.
    """
    trace = parsed(lambda: read_trace(content), "NWB")
    data, y_unit = trace.data, ""
    if trace.unit == "volts":
        data *= 1e3
        y_unit = "mV"
    elif trace.unit == "amperes":
        data *= 1e12
        y_unit = "pA"
    finite = np.isfinite(data)  # a 1-byte mask, not 8-byte indices: it lives through the plot
    ensure(finite.any(), lambda: unreadable("The trace has no samples"))
    data[~finite] = np.nan  # an infinite sample is a gap too: no axis can reach it
    # Some datasets (VU) pad short sweeps with NaN: end the time axis at the trace's last sample.
    data = data[: finite.size - int(finite[::-1].argmax())]
    npoints = data.shape[0]
    index, data = _thin(data, MAX_POINTS)
    # np.linspace(0, duration, npoints)[index] bit for bit (as its pixels), without its 8 B a sample
    duration = _duration(npoints, trace.rate)
    seconds = index * (duration / max(npoints - 1, 1))
    seconds[-1] = duration  # linspace ends exactly on its stop
    timestamps = 1000 * seconds

    # Any other unit is drawn as it is (a current in "A" spans 1e-10): FLAT would hide its shape.
    flat = FLAT if y_unit else 0.0
    x_ticks = _ticks(timestamps.min(), timestamps.max(), "x")
    y_ticks = _ticks(np.nanmin(data), np.nanmax(data), "y", flat)
    canvas = LabelledCanvas(
        spec,
        autoscaled(timestamps, data[:, np.newaxis]),
        FIGSIZE,
        Axis(x_ticks, _labels(x_ticks), "ms"),
        Axis(y_ticks, _labels(y_ticks), y_unit),
        FONTSIZE,
    )
    canvas.draw(Line2D(timestamps, data, color="black"))
    return canvas.encoded()
