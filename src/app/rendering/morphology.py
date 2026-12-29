"""Cell morphology (SWC) → a 2D projection of the neuron, no axes."""

from contextlib import suppress
from itertools import pairwise

import morphio
import neurom as nm
import numpy as np
from matplotlib.axes import Axes
from matplotlib.collections import LineCollection
from matplotlib.colors import to_rgba_array
from matplotlib.patches import Circle
from neurom.core.soma import SomaCylinders, SomaSinglePoint
from neurom.view.matplotlib_impl import TREE_COLOR, plot_soma
from neurom.view.matplotlib_utils import project_cylinder_onto_2d
from numpy.typing import NDArray

from app.domain.guards import ensure
from app.domain.preview import RenderSpec
from app.rendering.common import encode, new_figure, parsed, text_of, unreadable

WHITE_SPACE = 0.05
# neurom's look (plot_morph), by section type: one it has no colour for is green.
COLORS = to_rgba_array(
    [
        TREE_COLOR.get(nm.NeuriteType(kind), "green")
        for kind in range(int(morphio.SectionType.custom19) + 1)
    ],
    alpha=0.8,
)
# neurom on a cylinder of no length, of no width (scipy's QhullError, a RuntimeError), or too long
# for float32.
NO_OUTLINE = (ValueError, RuntimeError)


def draw_soma(soma: morphio.Soma, ax: Axes) -> None:
    r"""Draw the soma: neurom's ``plot_soma``, or if it fails, the cylinders with an outline.

    Raises:
        DomainError: ``ASSET_UNREADABLE`` when the soma has an infinite position or radius.

    Examples:
        >>> def patches(swc):
        ...     _, ax = new_figure()
        ...     draw_soma(morphio.Morphology(swc, "swc").soma, ax)
        ...     return [type(patch).__name__ for patch in ax.patches]
        >>> patches("1 1 0 0 0 5 -1\n"), patches("1 1 0 0 0 5 -1\n2 1 0 9 0 5 1\n")
        (['Circle'], ['Polygon'])
        >>> patches("1 1 0 0 0 5 -1\n2 1 0 0 0 5 1\n")  # a cylinder of no length
        ['Circle']
    """
    points = np.column_stack([soma.points, soma.diameters / 2])
    if not len(points):
        return
    single = len(points) == 1
    ensure(
        np.isfinite(points[:, [0, 1, 3]] if single else points).all(),  # a circle has no z
        lambda: unreadable("The soma has an infinite position or radius"),
    )
    with np.errstate(all="ignore"):  # a cylinder of no length: its direction is 0 / 0
        try:
            # Not make_soma: it refuses three points of different radii, which are drawn as well.
            plot_soma(SomaSinglePoint(soma) if single else SomaCylinders(soma), ax)
        except NO_OUTLINE:
            for patch in list(ax.patches):
                patch.remove()
            look = {"color": TREE_COLOR[nm.NeuriteType.soma], "alpha": 0.8}
            for start, end in pairwise(points):
                with suppress(*NO_OUTLINE):
                    project_cylinder_onto_2d(
                        ax, (0, 1), start[:3], end[:3], start[3], end[3], **look
                    )
            if not ax.patches:
                ax.add_patch(Circle((points[0, 0], points[0, 1]), points[:, 3].max(), **look))


def segments_of(
    morphology: morphio.Morphology,
) -> tuple[NDArray[np.float64], NDArray[np.float32], NDArray[np.float64]]:
    r"""The segments (n x 2 points x 2), widths and colours that neurom's ``plot_tree`` draws.

    From MorphIO's arrays: ``plot_tree`` loops over the segments in Python, half the time of a
    50 000 point neuron.

    Examples:
        >>> swc = "1 1 0 0 0 5 -1\n2 3 5 0 0 1 1\n3 3 9 0 0 2 2\n"
        >>> segments, widths, _ = segments_of(morphio.Morphology(swc, "swc"))
        >>> segments.tolist(), widths.tolist()
        ([[[5.0, 0.0], [9.0, 0.0]]], [3.0])
    """
    points, diameters = morphology.points[:, :2].astype(np.float64), morphology.diameters
    # Every point starts a segment, except the last of its section.
    sizes = np.diff(morphology.section_offsets)
    start = np.delete(np.arange(len(points)), np.cumsum(sizes) - 1)
    return (
        np.stack([points[start], points[start + 1]], axis=1),
        (diameters[start] + diameters[start + 1]) / 2,
        COLORS[np.repeat(morphology.section_types, sizes - 1)],
    )


def render(content: bytes, spec: RenderSpec) -> bytes:
    """Draw the morphology in ``content`` (an SWC file).

    Raises:
        DomainError: ``ASSET_UNREADABLE`` when the file is not a readable SWC morphology, or has
            nothing to draw.
    """
    # From memory: neurom's own loader writes a temporary file and never deletes it.
    morphology = parsed(lambda: morphio.Morphology(text_of(content), "swc"), "SWC")
    fig, ax = new_figure(spec.dpi)
    draw_soma(morphology.soma, ax)
    segments, widths, colors = segments_of(morphology)
    lines = LineCollection(list(segments), colors=colors)
    # Two steps matplotlib does once per segment, saved (80 ms of a 50 000 point neuron): given to
    # the constructor, the widths are processed twice; autolim measures each segment on its own.
    lines.set_linewidth(widths.tolist())
    ax.add_collection(lines, autolim=False)
    ax.update_datalim(segments.reshape(-1, 2))
    ax.set_aspect("equal")
    ax.set_axis_off()
    low, high = ax.dataLim.padded(WHITE_SPACE).get_points()
    # Not so for an empty file, nor at 1e20: float64 rounds the white space away, all is blank.
    ensure((low < high).all(), lambda: unreadable("The morphology has nothing to draw"))
    x, y, width, height = ax.dataLim.bounds
    ax.set_xlim(x - WHITE_SPACE, x + width + WHITE_SPACE)
    ax.set_ylim(y - WHITE_SPACE, y + height + WHITE_SPACE)
    return encode(fig, spec.image_format)
