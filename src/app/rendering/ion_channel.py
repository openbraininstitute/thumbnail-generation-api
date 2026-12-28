"""Ion channel recording (NWB) → every activation trace on one plot, one colour each, no axes.

Artifacts are smoothed in three passes so they do not crush the scale. Vectorised with numpy,
same pixels as the old loops (tests/rendering/test_ion_channel.py compares them).
"""

import io
import statistics
from fractions import Fraction
from typing import Any, cast

import h5py
import numpy as np
from matplotlib.lines import Line2D
from numpy.typing import NDArray
from palettable.cartocolors.sequential import TealGrn_7  # ty: ignore[import-not-found]

from app.domain.guards import ensure, match_error
from app.domain.preview import RenderSpec
from app.logs import get_logger
from app.rendering.canvas import Canvas, autoscaled
from app.rendering.common import parsed, unreadable
from app.rendering.nwb import read_array

log = get_logger("render.ion_channel")

FIGSIZE = (6, 4)
SUSPICION = 2  # a derivative over twice the mean is an artifact
PASSES = 3  # empiric: does not remove artifacts fully, but enough to keep the scale


def read_activation(content: bytes) -> NDArray[Any]:
    """The activation currents (samples x traces) of the first repetition."""
    with h5py.File(io.BytesIO(content), "r") as h5:
        repetition = cast(
            "h5py.Group", h5["acquisition/timeseries/Activation/repetitions/repetition1"]
        )
        data = read_array(repetition, "data", np.float32)
    ensure(data.ndim == 2, lambda: unreadable("The activation data is not samples x traces"))
    return data


def compute_derivatives(array: NDArray[np.float32]) -> NDArray[np.float32]:
    """Per point, the larger absolute difference to its two neighbours (0 past each end).

    Examples:
        >>> compute_derivatives(np.array([0, 1, 3, 2], dtype=np.float32)).tolist()
        [1.0, 2.0, 2.0, 1.0]
    """
    step = np.abs(np.diff(array))
    zero = np.zeros(1, dtype=array.dtype)
    return np.maximum(np.concatenate((zero, step)), np.concatenate((step, zero)))


def exact_mean(values: NDArray[np.float32]) -> np.float32:
    """``statistics.mean(list(values))`` for float32 values >= 0, exact, without their Fractions.

    A float64 sum is off by far less than 1e-12 of itself, as no value is negative: when both ends
    of that range round to one float32, it is the mean. Else (rare) the exact sum: each value is
    k * 2**e (integer k < 2**24); the k are summed per exponent in float64 (exact under 2**29
    values), then joined as one exact integer.

    Examples:
        >>> import statistics
        >>> values = np.array([0.1, 3e-8, 2.5, 7e5], dtype=np.float32)
        >>> bool(exact_mean(values) == statistics.mean(list(values)))
        True
    """
    if not np.isfinite(values).all() or values.size >= 2**29:
        # Rare case: the plain statistics path.
        return np.float32(statistics.mean(list(values)))  # ty: ignore[invalid-argument-type]
    mean = values.sum(dtype=np.float64) / values.size
    low, high = np.float32(mean * (1 - 1e-12)), np.float32(mean * (1 + 1e-12))
    if low == high:
        return low
    mantissa, exponent = np.frexp(values)
    k = np.ldexp(mantissa, 24)  # whole numbers, |k| < 2**24 (float32 has a 24-bit significand)
    exponent = exponent.astype(np.int64) - 24
    lowest = int(exponent.min())
    sums = np.bincount(exponent - lowest, weights=k.astype(np.float64))
    total = sum(int(part) << shift for shift, part in enumerate(sums) if part)
    exact = Fraction(total) * Fraction(2) ** lowest
    return np.float32(exact / len(values))  # as statistics._convert(value, float32)


def remove_suspicious_indexes(array: NDArray[Any], indexes: list[int]) -> NDArray[Any]:
    """Replace each point at ``indexes`` by the mean of its neighbours, in place, in order."""
    # memoryview: Python floats in and out, half the time of numpy's scalars. The same float32: a
    # float64 sum of two float32, halved then rounded, is the float32 result (but over 1.7e38,
    # where a float32 sum is infinite).
    cells, last = cast("memoryview[float]", memoryview(array)), len(array) - 1
    for index in indexes:
        cells[index] = (cells[max(index - 1, 0)] + cells[min(index + 1, last)]) / 2
    return array


def remove_artifacts(data: NDArray[Any], index: int) -> NDArray[Any]:
    """Trace ``index`` of ``data`` with its artifacts smoothed (in place)."""
    array = data[:, index]
    try:
        for _ in range(PASSES):
            derivatives = compute_derivatives(array)
            threshold = exact_mean(derivatives) * SUSPICION
            suspicious = np.flatnonzero(derivatives > threshold).tolist()
            if not suspicious:
                return array
            # A loop: each point uses its already replaced neighbours.
            remove_suspicious_indexes(array, suspicious)
    except Exception as error:  # noqa: BLE001 - best effort: the trace is drawn unsmoothed
        return match_error(error, {Exception: lambda e: _unsmoothed(array, index, e)})
    return array


def _unsmoothed(array: NDArray[Any], index: int, error: Exception) -> NDArray[Any]:
    log.warning("artifact removal failed", trace=index, exc_info=error)
    return array


def render(content: bytes, spec: RenderSpec) -> bytes:
    """Draw the activation traces in ``content`` (an NWB file).

    Raises:
        DomainError: ``ASSET_UNREADABLE`` when the file has no activation repetition.
    """
    data = parsed(lambda: read_activation(content), "NWB")
    colormap = TealGrn_7.mpl_colormap
    npoints, nb_traces = data.shape[0], data.shape[1]
    x = np.arange(npoints)
    lines = [
        # max(…, 1): a single trace gets colour 0 instead of dividing by zero.
        Line2D(
            x,
            remove_artifacts(data, trace),
            color=colormap(trace / max(nb_traces - 1, 1)),
            linewidth=0.5,
        )
        for trace in range(nb_traces)
    ]
    canvas = Canvas(spec, autoscaled(x, data), FIGSIZE)
    for line in lines:
        canvas.draw(line)
    return canvas.encoded()
