"""The canvas draws matplotlib's pixels: each renderer against its old code, on random files.

The references below are the old renderers, with matplotlib's ``Figure`` and ``Axes``.
"""

import io
import timeit
from collections.abc import Callable

import neurom
import numpy as np
import pytest
from matplotlib.axes import Axes
from matplotlib.figure import Figure
from neurom.view import matplotlib_impl
from palettable.cartocolors.sequential import TealGrn_7  # ty: ignore[import-not-found]

from app.domain.preview import RenderSpec
from app.rendering import ephys, ion_channel, morphology
from app.rendering.canvas import autoscaled
from app.rendering.ephys import _labels, _ticks

from tests.support import DATA, nwb_file, same_pixels

DPIS = (None, 100, 72, 33, 157, 300)  # 72: half the ticks and frames fall on half a pixel


def drawn(
    draw: Callable[[Axes], None], spec: RenderSpec, figsize: tuple[float, float] | None = None
) -> bytes:
    fig = Figure(figsize=figsize)
    draw(fig.add_subplot(1, 1, 1))
    fig.set_layout_engine("tight")
    buffer = io.BytesIO()
    fig.savefig(
        buffer, dpi=spec.dpi or "figure", format="png", pil_kwargs={"compress_level": 2}
    )  # the canvas's level: only the drawing differs
    return buffer.getvalue()


def old_morphology(content: bytes, spec: RenderSpec) -> bytes:
    def draw(ax: Axes) -> None:
        swc = neurom.load_morphology(io.StringIO(content.decode()), reader="swc")
        matplotlib_impl.plot_morph(swc, ax)
        ax.set_title("")
        ax.set_aspect("equal")
        ax.set_axis_off()
        x, y, width, height = ax.dataLim.bounds
        ax.set_xlim(x - 0.05, x + width + 0.05)
        ax.set_ylim(y - 0.05, y + height + 0.05)

    return drawn(draw, spec)


def old_ion_channel(content: bytes, spec: RenderSpec) -> bytes:
    def draw(ax: Axes) -> None:
        data = ion_channel.read_activation(content)
        traces = data.shape[1]
        for trace in range(traces):
            color = TealGrn_7.mpl_colormap(trace / max(traces - 1, 1))
            values = ion_channel.remove_artifacts(data, trace)
            ax.plot(np.arange(len(data)), values, color=color, linewidth=0.5)
        ax.set_axis_off()

    return drawn(draw, spec, (6, 4))


def old_ephys(content: bytes, spec: RenderSpec) -> bytes:
    def draw(ax: Axes) -> None:
        trace = ephys.read_trace(content)
        factor, name = {"volts": (1e3, "mV"), "amperes": (1e12, "pA")}.get(trace.unit, (1.0, ""))
        data = trace.data * factor
        times = 1000 * np.linspace(0, len(data) / trace.rate, len(data))
        ax.tick_params(labelsize=16)
        ax.plot(times, data, color="black")
        ax.set_xlabel("ms", fontsize=16)
        ax.set_ylabel(name, fontsize=16)
        ax.xaxis.set_ticks(_ticks(times.min(), times.max(), "x"))
        ax.set_xticklabels(_labels(ax.get_xticks()))
        flat = ephys.FLAT if name else 0.0
        ax.yaxis.set_ticks(_ticks(np.nanmin(data), np.nanmax(data), "y", flat))
        ax.set_yticklabels(_labels(ax.get_yticks()))

    return drawn(draw, spec, (6, 4))


def swc_file(rng: np.random.Generator) -> bytes:
    """A soma of one point or a stack of cylinders, and branching neurites of every type."""
    rows = [(1, *rng.normal(size=3) * 100, 1 + rng.random() * 5, -1)]

    def add(kind: int, step: np.ndarray, radius: float, parent: int) -> int:
        x, y, z = np.add(rows[parent - 1][1:4], step)
        rows.append((kind, x, y, z, radius, parent))
        return len(rows)

    for _ in range(rng.integers(0, 5)):
        add(1, rng.normal(size=3) * 4, 1 + rng.random() * 5, len(rows))
    for kind in (2, 3, 4, *rng.integers(5, 9, size=2)):
        tips = [1]
        for _ in range(rng.integers(1, 7)):
            tip = tips.pop(rng.integers(len(tips)))
            for _ in range(rng.integers(1, 15)):
                step = rng.normal(size=3) * 10
                step[rng.integers(3)] *= rng.integers(2)  # horizontal and vertical ones too
                tip = add(int(kind), step, abs(rng.normal()) + 0.01, tip)
            tips += [tip, tip]
    lines = (" ".join(map(str, (i, *row))) for i, row in enumerate(rows, start=1))
    return "\n".join(lines).encode()


def ion_channel_file(rng: np.random.Generator) -> bytes:
    shape = int(rng.choice([1, 2, 50, 3000])), int(rng.integers(1, 9))
    data = rng.normal(size=shape).cumsum(axis=0) * 10.0 ** rng.integers(-12, 3)
    data[rng.integers(shape[0], size=3)] *= 30  # artifacts
    name = "acquisition/timeseries/Activation/repetitions/repetition1"
    return nwb_file(name, data.astype(np.float32))


def ephys_file(rng: np.random.Generator) -> bytes:
    samples = int(rng.choice([1, 2, 50, 6500, 30_000]))
    data = rng.normal(size=samples).cumsum() * 10.0 ** rng.integers(-7, 0) - 0.07
    return nwb_file("acquisition/ic", data, unit="volts", conversion=1.0)


@pytest.mark.parametrize("exponent", range(-20, 6))
def test_same_limits_as_matplotlib(exponent: int) -> None:
    """From a line that is flat to the last digits to a steep one, with and without gaps."""
    rng = np.random.default_rng(exponent + 20)
    x = np.arange(50.0)
    for middle in (0.0, -0.07, 3e5):
        for gaps in (0, 10, 50):
            y = middle + rng.normal(size=50) * 10.0**exponent
            y[:gaps] = np.nan
            ax = Figure().add_subplot()
            ax.plot(x, y)
            (x0, x1), (y0, y1) = ax.get_xlim(), ax.get_ylim()
            assert list(autoscaled(x, y[:, np.newaxis]).extents) == [x0, y0, x1, y1]


@pytest.mark.parametrize("seed", range(18))
@pytest.mark.parametrize(
    ("file", "render", "reference"),
    [
        (swc_file, morphology.render, old_morphology),
        (ion_channel_file, ion_channel.render, old_ion_channel),
        (ephys_file, ephys.render, old_ephys),
    ],
    ids=["morphology", "ion-channel", "ephys"],
)
def test_same_pixels_as_matplotlib(
    file: Callable[[np.random.Generator], bytes],
    render: Callable[[bytes, RenderSpec], bytes],
    reference: Callable[[bytes, RenderSpec], bytes],
    seed: int,
) -> None:
    content, spec = file(np.random.default_rng(seed)), RenderSpec(dpi=DPIS[seed % len(DPIS)])
    assert same_pixels(render(content, spec), reference(content, spec))


WAVE = np.sin(np.linspace(0, 20, 2000))


@pytest.mark.filterwarnings("ignore:Tight layout not applied")  # the reference, on wide labels
@pytest.mark.parametrize(
    ("values", "unit"),
    [
        (WAVE * 1e-10, "amperes"),
        (WAVE * 1e-10, "unknown"),  # no axis name
        (np.where(abs(WAVE) < 0.5, np.nan, WAVE), "volts"),
        (np.full(50, 0.0003), "volts"),  # 0.3 mV: the ticks, 0 and 1, are outside its limits
        (np.array([-0.070002, -0.07]), "volts"),  # the line lies on the frame
        (WAVE * 1e60, "volts"),  # the labels are wider than the image
    ],
    ids=["current", "unknown-unit", "gaps", "flat", "on-the-frame", "wide-labels"],
)
def test_same_pixels_on_an_odd_recording(values: np.ndarray, unit: str) -> None:
    content = nwb_file("acquisition/ic", values, unit=unit, conversion=1.0)
    spec = RenderSpec(dpi=100)
    assert same_pixels(ephys.render(content, spec), old_ephys(content, spec))


@pytest.mark.filterwarnings("ignore:Tight layout not applied")  # the reference, on wide labels
@pytest.mark.parametrize("rate", [-1000.0, np.inf, 5.5e-16])  # the last: its axis is 9e19 ms long
def test_same_pixels_at_an_odd_sampling_rate(rate: float) -> None:
    content = nwb_file("acquisition/ic", WAVE[:50], rate=rate, unit="volts", conversion=1.0)
    spec = RenderSpec(dpi=100)
    assert same_pixels(ephys.render(content, spec), old_ephys(content, spec))


def test_a_point_at_infinity_does_not_hide_the_neuron() -> None:
    rows = "1 1 0 0 0 5 -1", "2 3 9 9 0 1 1", "3 3 20 9 0 1 2", "4 3 1e39 5 0 1 3"
    content, spec = "\n".join(rows).encode(), RenderSpec(dpi=100)
    assert same_pixels(morphology.render(content, spec), old_morphology(content, spec))


NEURITE = "8 3 9 9 0 1 1\n9 3 20 9 0 1 8\n"


def test_neurites_without_a_soma_are_drawn(monkeypatch: pytest.MonkeyPatch) -> None:
    content, spec = b"1 3 0 0 0 1 -1\n2 3 5 5 0 1 1\n3 2 -4 9 0 1 1", RenderSpec(dpi=100)
    monkeypatch.setattr(matplotlib_impl, "plot_soma", lambda *_, **__: None)  # crashes without one
    assert same_pixels(morphology.render(content, spec), old_morphology(content, spec))


@pytest.mark.parametrize(
    ("soma", "drawn_as"),  # neurom fails on the first, and draws the second
    [
        ("1 1 0 0 0 5 -1\n2 1 0 0 0 5 1\n", "1 1 0 0 0 5 -1\n"),
        ("1 1 0 0 0 2 -1\n2 1 0 0 0 5 1\n", "1 1 0 0 0 5 -1\n"),
        ("1 1 0 0 0 5 -1\n2 1 0 0 0 5 1\n3 1 0 6 0 4 2\n", "1 1 0 0 0 5 -1\n3 1 0 6 0 4 1\n"),
        ("1 1 0 0 0 0 -1\n2 1 5 0 0 0 1\n", "1 1 0 0 0 0 -1\n"),
        ("1 1 0 0 0 5 -1\n2 1 3e38 3e38 0 5 1\n", "1 1 0 0 0 5 -1\n"),
        (
            "1 1 0 0 0 5 -1\n2 1 0 -5 0 5 1\n3 1 0 5 0 3 1\n",
            "1 1 0 0 0 5 -1\n2 1 0 -5 0 5 1\n3 1 0 5 0 3 2\n",
        ),
    ],
    ids=[
        "same-place",
        "same-place-largest",
        "repeated-point",
        "no-width",
        "over-float32",
        "three-points-two-radii",
    ],
)
def test_an_odd_soma_is_drawn(soma: str, drawn_as: str) -> None:
    spec = RenderSpec(dpi=100)
    drawn = morphology.render((soma + NEURITE).encode(), spec)
    assert same_pixels(drawn, old_morphology((drawn_as + NEURITE).encode(), spec))


@pytest.mark.parametrize(
    ("file", "render", "reference", "times"),
    [
        ("morphology.swc", morphology.render, old_morphology, 2.2),  # measured: 3.2
        ("ion_channel_recording.nwb", ion_channel.render, old_ion_channel, 1.4),  # 1.9
        ("correct_trace.nwb", ephys.render, old_ephys, 1.6),  # 2.3
    ],
)
def test_faster_than_matplotlib(
    file: str,
    render: Callable[[bytes, RenderSpec], bytes],
    reference: Callable[[bytes, RenderSpec], bytes],
    times: float,
) -> None:
    """A ratio on one machine, not milliseconds: the same on a laptop and on a busy CI runner."""
    content, spec = (DATA / file).read_bytes(), RenderSpec(dpi=100)
    new, old = (
        min(timeit.repeat(lambda draw=draw: draw(content, spec), number=1, repeat=7))
        for draw in (render, reference)
    )
    assert old / new > times
