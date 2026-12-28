"""The renderer of each entity type (Strategy registry).

A new entity type is one module and one line in :data:`RENDERERS`. Model traces are stored PNGs.
"""

from collections.abc import Callable, Mapping

import numpy as np

from app.domain.preview import EntityRoute, RenderSpec
from app.rendering import ephys, ion_channel, morphology, simulation
from app.rendering.canvas import Axis, LabelledCanvas, autoscaled
from app.rendering.nwb import RangedRender

type Render = Callable[[bytes, RenderSpec], bytes]

RENDERERS: Mapping[EntityRoute, Render] = {
    EntityRoute.CellMorphology: morphology.render,
    EntityRoute.ElectricalCellRecording: ephys.render,
    EntityRoute.IonChannelRecording: ion_channel.render,
    EntityRoute.SingleNeuronSimulation: simulation.render,
    EntityRoute.SingleNeuronSynaptomeSimulation: simulation.render,
}


# Renderers that open a ranged file in place: they read one sweep and thin it, so their memory does
# not follow the file's size. Not ion channels: every sample of every trace is read and plotted.
RANGED: Mapping[EntityRoute, RangedRender] = {
    EntityRoute.ElectricalCellRecording: ephys.render,
}


def warm_up() -> None:
    """Draw one tiny labelled image, so the first caller does not pay for the font cache."""
    ends = np.array([0.0, 1.0])
    axis = Axis(ends, ["0", "1"], "ms")
    LabelledCanvas(
        RenderSpec(), autoscaled(ends, ends[:, np.newaxis]), (2, 2), axis, axis, ephys.FONTSIZE
    ).encoded()
