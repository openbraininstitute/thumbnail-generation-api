"""The renderer of each entity type (Strategy registry).

A new entity type is one module and one line in :data:`RENDERERS`. Model traces are stored PNGs.
"""

from collections.abc import Callable, Mapping

from app.domain.preview import EntityRoute, ImageFormat, RenderSpec
from app.rendering import ephys, ion_channel, morphology, simulation
from app.rendering.common import encode, new_figure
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
    """Draw one tiny figure at start-up, so the first caller does not pay for the font cache."""
    fig, ax = new_figure()
    ax.plot([0, 1], [0, 1])
    encode(fig, None, ImageFormat.PNG)
