"""The figure is drawn once, and is the one matplotlib's tight layout gives."""

import io

import pytest
from matplotlib.figure import Figure

from app.domain.preview import ImageFormat
from app.rendering.common import encode, new_figure

from tests.support import same_pixels


def figure(dpi: int | None) -> Figure:
    fig, ax = new_figure(dpi, (6, 4))
    ax.plot([0, 1, 2], [-70.5, 20, -65])
    ax.set_ylabel("mV", fontsize=16)
    return fig


@pytest.mark.parametrize("dpi", [None, 33, 72, 100, 157, 300])
def test_same_pixels_as_the_tight_layout_engine(dpi: int | None) -> None:
    buffer, fig = io.BytesIO(), figure(None)
    fig.set_layout_engine("tight")
    fig.savefig(buffer, dpi=dpi)
    assert same_pixels(encode(figure(dpi), ImageFormat.PNG), buffer.getvalue())


def test_the_figure_is_drawn_once(monkeypatch: pytest.MonkeyPatch) -> None:
    """With a layout engine set, savefig draws it twice."""
    draws, draw = [], Figure.draw
    monkeypatch.setattr(Figure, "draw", lambda *args: (draws.append(1), draw(*args)))
    encode(figure(100), ImageFormat.PNG)
    assert len(draws) == 1
