"""The neuron is the one neurom's own ``plot_morph`` draws, pixel for pixel, in less time."""

import io
import timeit

import neurom
import numpy as np
import pytest
from neurom.view import matplotlib_impl
from neurom.view.matplotlib_impl import plot_morph

from app.domain.preview import ImageFormat, RenderSpec
from app.rendering import morphology
from app.rendering.common import encode, new_figure

from tests.support import same_pixels


def drawn_by_neurom(content: bytes, spec: RenderSpec) -> bytes:
    fig, ax = new_figure(spec.dpi)
    plot_morph(neurom.load_morphology(io.StringIO(content.decode()), reader="swc"), ax)
    ax.set_title("")
    ax.set_aspect("equal")
    ax.set_axis_off()
    x, y, width, height = ax.dataLim.bounds
    ax.set_xlim(x - 0.05, x + width + 0.05)
    ax.set_ylim(y - 0.05, y + height + 0.05)
    return encode(fig, ImageFormat.PNG)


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


@pytest.mark.parametrize("seed", range(18))
def test_same_pixels_as_neurom(seed: int) -> None:
    content, spec = swc_file(np.random.default_rng(seed)), RenderSpec(dpi=(None, 72, 157)[seed % 3])
    assert same_pixels(morphology.render(content, spec), drawn_by_neurom(content, spec))


def test_a_point_at_infinity_does_not_hide_the_neuron() -> None:
    rows = "1 1 0 0 0 5 -1", "2 3 9 9 0 1 1", "3 3 20 9 0 1 2", "4 3 1e39 5 0 1 3"
    content, spec = "\n".join(rows).encode(), RenderSpec(dpi=100)
    assert same_pixels(morphology.render(content, spec), drawn_by_neurom(content, spec))


NEURITE = "8 3 9 9 0 1 1\n9 3 20 9 0 1 8\n"


def test_neurites_without_a_soma_are_drawn(monkeypatch: pytest.MonkeyPatch) -> None:
    content, spec = b"1 3 0 0 0 1 -1\n2 3 5 5 0 1 1\n3 2 -4 9 0 1 1", RenderSpec(dpi=100)
    monkeypatch.setattr(matplotlib_impl, "plot_soma", lambda *_, **__: None)  # crashes without one
    assert same_pixels(morphology.render(content, spec), drawn_by_neurom(content, spec))


@pytest.mark.parametrize(
    ("soma", "drawn_as"),  # neurom fails on the first, and draws the second
    [
        ("1 1 0 0 0 5 -1\n2 1 0 0 0 5 1\n", "1 1 0 0 0 5 -1\n"),
        ("1 1 0 0 0 2 -1\n2 1 0 0 0 5 1\n", "1 1 0 0 0 5 -1\n"),
        ("1 1 0 0 0 5 -1\n2 1 0 0 0 5 1\n3 1 0 6 0 4 2\n", "1 1 0 0 0 5 -1\n3 1 0 6 0 4 1\n"),
        ("1 1 0 0 0 5 -1\n2 1 0 6 0 4 1\n3 1 0 6 0 4 2\n", "1 1 0 0 0 5 -1\n2 1 0 6 0 4 1\n"),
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
        "repeated-first-point",
        "repeated-last-point",
        "no-width",
        "over-float32",
        "three-points-two-radii",
    ],
)
def test_an_odd_soma_is_drawn(soma: str, drawn_as: str) -> None:
    spec = RenderSpec(dpi=100)
    drawn = morphology.render((soma + NEURITE).encode(), spec)
    assert same_pixels(drawn, drawn_by_neurom((drawn_as + NEURITE).encode(), spec))


def test_the_depth_of_a_round_soma_does_not_matter() -> None:
    flat, deep = (f"1 1 0 0 {z} 5 -1\n{NEURITE}".encode() for z in ("0", "1e39"))
    spec = RenderSpec(dpi=100)
    assert same_pixels(morphology.render(deep, spec), drawn_by_neurom(flat, spec))


def test_faster_than_neurom() -> None:
    """A ratio on one machine, not milliseconds: the same on a laptop and on a busy CI runner."""
    rows = [f"{i} 3 {i % 97} {i % 89} 0 0.5 {i - 1}" for i in range(2, 20_000)]
    content, spec = "\n".join(["1 1 0 0 0 5 -1", *rows]).encode(), RenderSpec(dpi=100)
    new, old = (
        min(timeit.repeat(lambda draw=draw: draw(content, spec), number=1, repeat=5))
        for draw in (morphology.render, drawn_by_neurom)
    )
    assert old / new > 1.5  # measured: 2.2
