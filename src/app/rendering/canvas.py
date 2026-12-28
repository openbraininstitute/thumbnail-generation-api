"""An image drawn with matplotlib's Agg renderer and artists, without its ``Figure`` and ``Axes``.

Building an axes, its ticks and its layout took 10-18 ms of a thumbnail's 20-30. Here the same
artists get the same transforms directly, so the image is the same, pixel for pixel
(``tests/rendering/test_canvas.py`` draws both ways). matplotlib stays pinned: this file follows how
3.10 places things. One exception is known: of a line of over 1000 points, all NaN but under 128,
some pixels may differ by one color level (matplotlib then stops simplifying the path).
"""

from collections.abc import Sequence
from typing import Any, NamedTuple

import matplotlib as mpl
import numpy as np
from matplotlib.artist import Artist
from matplotlib.backends.backend_agg import RendererAgg
from matplotlib.figure import Figure
from matplotlib.lines import Line2D
from matplotlib.markers import TICKDOWN, TICKLEFT
from matplotlib.patches import PathPatch
from matplotlib.path import Path
from matplotlib.text import Text
from matplotlib.transforms import (
    Affine2D,
    Bbox,
    BboxTransformFrom,
    BboxTransformTo,
    IdentityTransform,
    TransformedBbox,
    blended_transform_factory,
    nonsingular,
)
from numpy.typing import NDArray

from app.domain.preview import RenderSpec
from app.rendering.common import image_bytes

UNIT_SEGMENT = Path([[0.0, 0.0], [1.0, 0.0]])
MARGIN = 0.05  # of the data's span, on each side of it (axes.xmargin)
TIGHT_PAD = 1.08  # tight layout's border, in font sizes
# In points (1/72 inch), matplotlib's defaults.
TICK_LENGTH, TICK_WIDTH, TICK_PAD, NAME_PAD = 3.5, 0.8, 7.0, 4.0


def autoscaled(x: NDArray[np.floating], y: NDArray[np.floating]) -> Bbox:
    """The limits matplotlib picks for lines ``y`` (samples x traces) over increasing ``x``.

    The points that are drawn (finite), and 5% more on each side.

    Examples:
        >>> autoscaled(np.array([0.0, 1.0, 2.0]), np.array([[0.0], [np.nan], [10.0]])).extents
        array([-0.1, -0.5,  2.1, 10.5])
        >>> autoscaled(np.array([0.0]), np.array([[np.nan]])).extents  # nothing to draw
        array([-0.055, -0.055,  0.055,  0.055])
    """
    finite = np.isfinite(y)
    drawn = np.flatnonzero(finite.any(axis=1))
    spans = (
        (x[drawn[0]], x[drawn[-1]]) if drawn.size else (-np.inf, np.inf),
        (y.min(where=finite, initial=np.inf), y.max(where=finite, initial=-np.inf)),
    )
    limits = []
    for low, high in spans:
        start, end = nonsingular(float(low), float(high), expander=0.05)
        margin = (end - start) * MARGIN
        # Again, wider: a line flat to 13 digits (MaxNLocator.view_limits).
        limits.append(nonsingular(start - margin, end + margin, expander=1e-12, tiny=1e-13))
    (x0, x1), (y0, y1) = limits
    return Bbox.from_extents(x0, y0, x1, y1)


class Canvas:
    """A white image and one axes box, which shows ``limits`` of the data. No frame, no labels.

    Args:
        spec: The resolution and format.
        limits: The data at the box's edges.
        figsize: Inches; matplotlib's default when omitted.
        equal: One data unit is as long on x as on y (``ax.set_aspect("equal")``).
    """

    def __init__(
        self,
        spec: RenderSpec,
        limits: Bbox,
        figsize: tuple[float, float] | None = None,
        *,
        equal: bool = False,
    ) -> None:
        """An empty canvas."""
        self._format = spec.image_format
        self._dpi = spec.dpi or mpl.rcParams["figure.dpi"]
        self._limits, self._equal = limits, equal
        self._inches = figsize or tuple(mpl.rcParams["figure.figsize"])
        width, height = (inch * self._dpi for inch in self._inches)
        self._figure = BboxTransformTo(Bbox.from_bounds(0, 0, width, height))
        # Any: matplotlib's stubs want sequences of tuples where Agg takes arrays.
        self._renderer: Any = RendererAgg(width, height, self._dpi)
        np.asarray(self._renderer.buffer_rgba())[:] = 255
        self._place(
            *(mpl.rcParams[f"figure.subplot.{side}"] for side in ("left", "bottom", "right", "top"))
        )
        self._tighten(self._around())

    def _place(self, left: float, bottom: float, right: float, top: float) -> None:
        """Put the axes in this box (figure fractions)."""
        # GridSpec.get_grid_positions, to the last bit: a tick on half a pixel rounds with it.
        self._box = Bbox.from_extents(left, top - (top - bottom), left + (right - left), top)
        box = self._box
        if self._equal:  # Axes.apply_aspect
            width, height = self._inches
            ratio = self._limits.height / self._limits.width
            box = box.shrunk_to_aspect(ratio, box, height / width).anchored("C", box)
        self._axes = TransformedBbox(box, self._figure)
        self._to_axes = Affine2D(BboxTransformTo(self._axes).get_matrix())
        self._to_pixels = Affine2D((BboxTransformFrom(self._limits) + self._to_axes).get_matrix())

    def _around(self) -> list[Bbox]:
        """The pixels taken by what is drawn around the axes: nothing here."""
        return []

    def _tighten(self, around: list[Bbox]) -> None:
        """Tight layout: as large as possible, with ``around`` and a border inside the image."""
        outer = self._figure.inverted().transform_bbox(Bbox.union([self._axes, *around]))
        pad = TIGHT_PAD * mpl.rcParams["font.size"] / 72
        width, height = self._inches
        left = max(self._box.x0 - outer.x0, 0) + pad / width
        bottom = max(self._box.y0 - outer.y0, 0) + pad / height
        right = max(outer.x1 - self._box.x1, 0) + pad / width
        top = max(outer.y1 - self._box.y1, 0) + pad / height
        if left + right < 1 and bottom + top < 1:  # else no room for the labels: stay
            self._place(left, bottom, 1 - right, 1 - top)

    def draw(self, artist: Artist) -> None:
        """Draw a line or a patch given in data coordinates, clipped to the axes."""
        artist.set_transform(self._to_pixels)
        artist.set_clip_box(self._axes)
        artist.draw(self._renderer)

    def segments(
        self,
        starts: NDArray[np.float64],
        ends: NDArray[np.float64],
        widths: NDArray[np.floating],
        colors: NDArray[np.float64],
    ) -> None:
        """Draw one line per row, in order, as a ``LineCollection`` does.

        A ``LineCollection`` makes a ``Path`` per segment: 80% of the time of a 50 000 point neuron.
        Here Agg draws one unit segment, moved by one matrix per row.
        """
        count = len(starts)
        placed = np.zeros((count, 3, 3))
        placed[:, :2, 0] = ends - starts
        placed[:, :2, 2] = starts
        placed[:, 2, 2] = 1
        gc = self._renderer.new_gc()
        gc.set_clip_rectangle(self._axes)
        self._renderer.draw_path_collection(
            gc,
            self._to_pixels,
            [UNIT_SEGMENT],
            placed,
            np.zeros((count, 2)),  # Agg draws as many paths as there are offsets
            IdentityTransform(),
            np.empty((0, 4)),  # no fill
            colors,
            widths,
            [(0, None)],  # solid
            [True],  # antialiased
            [None],
            "screen",
        )
        gc.restore()

    def encoded(self) -> bytes:
        """The image bytes."""
        return image_bytes(self._renderer.buffer_rgba(), self._dpi, self._format)


class Axis(NamedTuple):
    """The ticks of one axis, their labels, and the axis' name."""

    ticks: NDArray[np.floating]
    labels: Sequence[str]
    name: str


class LabelledCanvas(Canvas):
    """A canvas with a frame, and ticks and labels on the left and at the bottom.

    The limits grow to hold every tick, as ``Axis.set_ticks`` does.
    """

    def __init__(
        self,
        spec: RenderSpec,
        limits: Bbox,
        figsize: tuple[float, float],
        x: Axis,
        y: Axis,
        fontsize: float,
    ) -> None:
        """The axes placed so that its labels fit, ticks and labels drawn."""
        self._x, self._y, self._fontsize = x, y, fontsize
        self._text_figure = Figure(figsize, dpi=spec.dpi)  # Text reads its dpi, nothing else
        corners = np.column_stack([x.ticks[[0, -1]], y.ticks[[0, -1]]])  # ticks go up
        super().__init__(spec, Bbox.union([limits, Bbox(corners)]), figsize)
        for artist in (*self._tick_marks(), *self._texts()):
            artist.draw(self._renderer)

    def _place(self, left: float, bottom: float, right: float, top: float) -> None:
        """Put the axes in this box (figure fractions)."""
        super()._place(left, bottom, right, top)
        # x in data and y in axes fractions, for what stands along the x axis; and the reverse.
        self._along_x = blended_transform_factory(self._to_pixels, self._to_axes)
        self._along_y = blended_transform_factory(self._to_axes, self._to_pixels)

    def _around(self) -> list[Bbox]:
        """The pixels taken by the labels, the names and the frame."""
        *labels, x_name, y_name = (text.get_window_extent(self._renderer) for text in self._texts())
        # A long name takes no room along its own axis.
        x, y = (x_name.x0 + x_name.x1) / 2 - 0.5, (y_name.y0 + y_name.y1) / 2 - 0.5
        x_name = Bbox.from_extents(x, x_name.y0, x + 1, x_name.y1)
        y_name = Bbox.from_extents(y_name.x0, y, y_name.x1, y + 1)
        inked = [box for box in (*labels, x_name, y_name) if box.width > 0 and box.height > 0]
        return [Bbox(self._to_pixels.transform(self._limits.get_points())), *inked]

    def encoded(self) -> bytes:
        """The image bytes; the frame goes over the lines."""
        (x0, y0), (x1, y1) = self._limits.get_points()
        for side, transform in (
            ([(0, y0), (0, y1)], self._along_y),
            ([(1, y0), (1, y1)], self._along_y),
            ([(x0, 0), (x1, 0)], self._along_x),
            ([(x0, 1), (x1, 1)], self._along_x),
        ):
            PathPatch(
                Path(side),
                facecolor="none",
                linewidth=TICK_WIDTH,
                capstyle="projecting",
                transform=transform,
            ).draw(self._renderer)
        return super().encoded()

    def _tick_marks(self) -> list[Line2D]:
        """The tick marks of each axis."""
        x, y = self._x.ticks, self._y.ticks
        marks = [
            Line2D(x, np.zeros(len(x)), transform=self._along_x),
            Line2D(np.zeros(len(y)), y, transform=self._along_y),
        ]
        for line, marker in zip(marks, (TICKDOWN, TICKLEFT), strict=True):
            line.set(
                color="black",
                linestyle="none",
                marker=marker,
                markersize=TICK_LENGTH,
                markeredgewidth=TICK_WIDTH,
            )
        return marks

    def _texts(self) -> list[Text]:
        """The tick labels, then the name of each axis (it clears the labels)."""
        pad, gap = -TICK_PAD / 72 * self._dpi, NAME_PAD * self._dpi / 72
        below = Affine2D((self._along_x + Affine2D().translate(0, pad)).get_matrix())
        beside = Affine2D((self._along_y + Affine2D().translate(pad, 0)).get_matrix())
        x_labels = [
            self._text(tick, 0, label, transform=below, va="top", ha="center")
            for tick, label in zip(self._x.ticks, self._x.labels, strict=True)
        ]
        y_labels = [
            self._text(0, tick, label, transform=beside, va="center_baseline", ha="right")
            for tick, label in zip(self._y.ticks, self._y.labels, strict=True)
        ]
        bottom = min(text.get_window_extent(self._renderer).y0 for text in x_labels)
        left = min(text.get_window_extent(self._renderer).x0 for text in y_labels)
        middle = self._to_axes.transform((0.5, 0.5))
        x_name = self._text(middle[0], bottom - gap, self._x.name, va="top", ha="center")
        y_name = self._text(
            left - gap,
            middle[1],
            self._y.name,
            va="bottom",
            ha="center",
            rotation="vertical",
            rotation_mode="anchor",
        )
        return [*x_labels, *y_labels, x_name, y_name]

    def _text(self, x: float, y: float, text: str, **style: Any) -> Text:  # noqa: ANN401 - Text's own
        drawn = Text(x, y, text, fontsize=self._fontsize, **style)
        drawn.set_figure(self._text_figure)
        return drawn
