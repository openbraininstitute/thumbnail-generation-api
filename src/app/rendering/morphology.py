"""Cell morphology (SWC) → a 2D projection of the neuron, no axes."""

import morphio
import neurom as nm
import numpy as np
from matplotlib.collections import LineCollection
from matplotlib.colors import to_rgba_array
from neurom.view.matplotlib_impl import TREE_COLOR, plot_soma
from numpy.typing import NDArray

from app.domain.preview import RenderSpec
from app.rendering.common import encode, new_figure, parsed, text_of

WHITE_SPACE = 0.05
# neurom's look (plot_morph), by section type: one it has no colour for is green.
COLORS = to_rgba_array(
    [
        TREE_COLOR.get(nm.NeuriteType(kind), "green")
        for kind in range(int(morphio.SectionType.custom19) + 1)
    ],
    alpha=0.8,
)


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
        DomainError: ``ASSET_UNREADABLE`` when the file is not a readable SWC morphology.
    """
    # From memory: neurom's own loader writes a temporary file and never deletes it.
    morphology = parsed(
        lambda: nm.load_morphology(morphio.Morphology(text_of(content), "swc")), "SWC"
    )
    fig, ax = new_figure(spec.dpi)
    plot_soma(morphology.soma, ax)
    segments, widths, colors = segments_of(morphology.to_morphio())
    lines = LineCollection(list(segments), colors=colors)
    # Two steps matplotlib does once per segment, saved (80 ms of a 50 000 point neuron): given to
    # the constructor, the widths are processed twice; autolim measures each segment on its own.
    lines.set_linewidth(widths.tolist())
    ax.add_collection(lines, autolim=False)
    ax.update_datalim(segments.reshape(-1, 2))
    ax.set_aspect("equal")
    ax.set_axis_off()
    x, y, width, height = ax.dataLim.bounds
    ax.set_xlim(x - WHITE_SPACE, x + width + WHITE_SPACE)
    ax.set_ylim(y - WHITE_SPACE, y + height + WHITE_SPACE)
    return encode(fig, spec.image_format)
