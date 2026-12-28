"""Cell morphology (SWC) → a 2D projection of the neuron, no axes.

The look is ``neurom.view.matplotlib_impl.plot_morph``'s: its colours, its widths, its soma. Its
loops made a few Python objects per segment, so a 50 000 point neuron took 0.5 s. Here the segments
stay in MorphIO's arrays.
"""

from contextlib import suppress
from itertools import pairwise
from types import SimpleNamespace
from typing import Any

import morphio
import numpy as np
from matplotlib.colors import to_rgba
from matplotlib.patches import Circle, Patch
from matplotlib.transforms import Bbox
from neurom import NeuriteType
from neurom.view.matplotlib_impl import TREE_COLOR
from neurom.view.matplotlib_utils import project_cylinder_onto_2d
from numpy.typing import NDArray
from scipy.spatial import QhullError

from app.domain.guards import ensure
from app.domain.preview import RenderSpec
from app.rendering.canvas import Canvas
from app.rendering.common import parsed, text_of, unreadable

type Points = NDArray[np.float64]  # (n, 2): x, y

WHITE_SPACE = 0.05
ALPHA = 0.8
XY = (0, 1)
COLORS = np.array(  # by section type; neurom draws one it has no colour for in green
    [
        to_rgba(TREE_COLOR.get(NeuriteType(kind), "green"), ALPHA)
        for kind in range(int(morphio.SectionType.custom19) + 1)
    ]
)


def soma_patches(morphology: morphio.Morphology) -> list[Patch]:
    r"""The soma: the outline of each of its cylinders, or one circle. None without soma points.

    From the points, not neurom's ``make_soma``: it refuses three points of different radii.

    Raises:
        DomainError: ``ASSET_UNREADABLE`` when the soma has an infinite position or radius.

    Examples:
        >>> def kinds(swc):
        ...     return [type(p).__name__ for p in soma_patches(morphio.Morphology(swc, "swc"))]
        >>> kinds("1 1 0 0 0 5 -1\n"), kinds("1 1 0 0 0 5 -1\n2 1 0 9 0 5 1\n")
        (['Circle'], ['Polygon'])
        >>> kinds("1 1 0 0 0 5 -1\n2 1 0 0 0 5 1\n")  # a cylinder of no length
        ['Circle']
    """
    points = np.column_stack([morphology.soma.points, morphology.soma.diameters / 2])
    if not len(points):
        return []
    used = points if len(points) > 1 else points[:, [*XY, 3]]  # a circle does not use its z
    ensure(
        np.isfinite(used).all(),
        lambda: unreadable("The soma has an infinite position or radius"),
    )
    black = {"color": TREE_COLOR[NeuriteType.soma], "alpha": ALPHA}
    patches: list[Patch] = []
    axes = SimpleNamespace(add_patch=patches.append)
    for start, end in pairwise(points):
        # No outline, skipped: a cylinder of no length (its direction is 0 / 0) or of no width, or
        # one too long for float32.
        with suppress(ValueError, QhullError), np.errstate(all="ignore"):
            project_cylinder_onto_2d(axes, XY, start[:3], end[:3], start[3], end[3], **black)
    return patches or [Circle((points[0, 0], points[0, 1]), points[:, 3].max(), **black)]


def segments_of(
    morphology: morphio.Morphology,
) -> tuple[Points, Points, NDArray[Any], NDArray[Any]]:
    r"""The start, end, width and colour of each segment, in drawing order.

    Every point starts a segment, except the last of its section.

    Examples:
        >>> swc = "1 1 0 0 0 5 -1\n2 3 5 0 0 1 1\n3 3 9 0 0 2 2\n"
        >>> starts, ends, widths, _ = segments_of(morphio.Morphology(swc, "swc"))
        >>> starts.tolist(), ends.tolist(), widths.tolist()
        ([[5.0, 0.0]], [[9.0, 0.0]], [3.0])
    """
    points = morphology.points[:, XY].astype(np.float64)
    radii = morphology.diameters / 2
    sizes = np.diff(morphology.section_offsets)
    first = np.delete(np.arange(len(points)), np.cumsum(sizes) - 1)
    widths = 2 * ((radii[first] + radii[first + 1]) / 2)  # float32, rounded as neurom does
    colors = COLORS[np.repeat(morphology.section_types, sizes - 1)]
    return points[first], points[first + 1], widths, colors


def limits_of(soma: list[Patch], starts: Points, ends: Points) -> Bbox:
    """The data to show: all that is drawn, and ``WHITE_SPACE`` around it.

    Raises:
        DomainError: ``ASSET_UNREADABLE`` when nothing is drawn (an empty file), or too far away.
    """
    boxes = [patch.get_extents() for patch in soma]
    corners = np.concatenate([starts, ends])  # not all points: a section of one draws nothing
    corners = corners[np.isfinite(corners).all(axis=1)]  # nor does a point at infinity
    if len(corners):
        boxes.append(Bbox([corners.min(axis=0), corners.max(axis=0)]))
    ensure(boxes, lambda: unreadable("The morphology has nothing to draw"))
    x, y, width, height = Bbox.union(boxes).bounds
    limits = Bbox(
        [
            [x - WHITE_SPACE, y - WHITE_SPACE],
            [x + width + WHITE_SPACE, y + height + WHITE_SPACE],
        ]
    )
    # At 1e20, the size of a soma is lost in float64's rounding: no height to scale.
    ensure(limits.height > 0, lambda: unreadable("The morphology is too far away to draw"))
    return limits


def render(content: bytes, spec: RenderSpec) -> bytes:
    """Draw the morphology in ``content`` (an SWC file).

    Raises:
        DomainError: ``ASSET_UNREADABLE`` when the file is not a readable SWC morphology.
    """
    # From memory: neurom's own loader writes a temporary file and never deletes it.
    morphology = parsed(lambda: morphio.Morphology(text_of(content), "swc"), "SWC")
    soma = soma_patches(morphology)
    starts, ends, widths, colors = segments_of(morphology)
    canvas = Canvas(spec, limits_of(soma, starts, ends), equal=True)
    for patch in soma:
        canvas.draw(patch)
    canvas.segments(starts, ends, widths, colors)
    return canvas.encoded()
