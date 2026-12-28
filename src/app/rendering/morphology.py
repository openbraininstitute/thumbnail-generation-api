"""Cell morphology (SWC) → a 2D projection of the neuron, no axes.

The look is ``neurom.view.matplotlib_impl.plot_morph``'s: its colours, its widths, its soma. Its
loops made a few Python objects per segment, so a 50 000 point neuron took 0.5 s. Here the segments
stay in MorphIO's arrays.
"""

from types import SimpleNamespace

import morphio
import numpy as np
from matplotlib.colors import to_rgba
from matplotlib.patches import Circle, Patch
from matplotlib.transforms import Bbox
from neurom import NeuriteType
from neurom.core.soma import SomaCylinders, make_soma
from neurom.view.matplotlib_impl import TREE_COLOR
from neurom.view.matplotlib_utils import project_cylinder_onto_2d

from app.domain.preview import RenderSpec
from app.rendering.canvas import Canvas
from app.rendering.common import parsed, text_of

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
    """The soma: the outline of each of its cylinders, or one circle."""
    soma = make_soma(morphology.soma)
    black = {"color": TREE_COLOR[NeuriteType.soma], "alpha": ALPHA}
    if not isinstance(soma, SomaCylinders):
        return [Circle(soma.center[[*XY]], soma.radius, **black)]
    patches: list[Patch] = []
    axes = SimpleNamespace(add_patch=patches.append)
    for start, end in zip(soma.points, soma.points[1:], strict=False):
        project_cylinder_onto_2d(axes, XY, start[:3], end[:3], start[3], end[3], **black)
    return patches


def render(content: bytes, spec: RenderSpec) -> bytes:
    """Draw the morphology in ``content`` (an SWC file).

    Raises:
        DomainError: ``ASSET_UNREADABLE`` when the file is not a readable SWC morphology.
    """
    # From memory: neurom's own loader writes a temporary file and never deletes it.
    morphology = parsed(lambda: morphio.Morphology(text_of(content), "swc"), "SWC")
    points = morphology.points[:, XY].astype(np.float64)
    radii = morphology.diameters / 2
    # Every point starts a segment, except the last of its section.
    sizes = np.diff(morphology.section_offsets)
    first = np.delete(np.arange(len(points)), np.cumsum(sizes) - 1)
    starts, ends = points[first], points[first + 1]
    patches = soma_patches(morphology)

    boxes = [patch.get_extents() for patch in patches]
    if len(first):  # not all points: a section of one point draws nothing
        drawn = np.concatenate([starts, ends])
        boxes.append(Bbox([drawn.min(axis=0), drawn.max(axis=0)]))
    x, y, width, height = Bbox.union(boxes).bounds
    limits = Bbox(
        [
            [x - WHITE_SPACE, y - WHITE_SPACE],
            [x + width + WHITE_SPACE, y + height + WHITE_SPACE],
        ]
    )
    canvas = Canvas(spec, limits, equal=True)
    for patch in patches:
        canvas.draw(patch)
    canvas.segments(
        starts,
        ends,
        2 * ((radii[first] + radii[first + 1]) / 2),  # float32, rounded as neurom does
        COLORS[np.repeat(morphology.section_types, sizes - 1)],
    )
    return canvas.encoded()
