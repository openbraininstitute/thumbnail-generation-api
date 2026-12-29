"""Single-neuron simulation result (JSON) → the stimulus or the first recording.

Drawn with plotly + kaleido (a bundled headless Chromium), so the images stay the same. plotly sends
Chromium the figure as JSON: with orjson installed and arrays in the figure, it writes them in C.
"""

import numpy as np
import plotly.graph_objects as go
from pydantic import BaseModel

from app.domain.errors import ErrorCode
from app.domain.guards import ensure, match_error
from app.domain.preview import RenderSpec
from app.logs import get_logger
from app.rendering.common import parsed, text_of

log = get_logger("render")

MARGIN = 4


class PlotData(BaseModel):
    """One plotly trace (not ``Value``: extra keys are ignored)."""

    x: list[float]
    y: list[float]
    type: str = "scatter"
    name: str


class SimulationResult(BaseModel):
    """The simulation file: the stimulus traces, and recordings by name."""

    stimulus: list[PlotData]
    simulation: dict[str, list[PlotData]]


def start_chromium() -> None:
    """Start Chromium and draw once: 0.3 s that the first simulation of a process waited for.

    For a background thread at start-up. If it cannot start, simulations say so when asked for.
    """
    try:
        go.Figure().to_image(format="png")
    except (OSError, ValueError) as error:
        match_error(error, {OSError: _not_started, ValueError: _not_started})


def _not_started(error: Exception) -> None:
    log.warning("chromium did not start", exc_info=error)


def render(content: bytes, spec: RenderSpec) -> bytes:
    """Draw ``spec.target`` (stimulus, or the first simulation recording) of ``content``.

    Raises:
        DomainError: ``ASSET_UNREADABLE`` for a file that is not a simulation result;
            ``PLOT_DATA_NOT_FOUND`` when it has nothing for the target.
    """
    result = parsed(lambda: SimulationResult.model_validate_json(text_of(content)), "simulation")
    data = (
        result.stimulus if spec.target == "stimulus" else next(iter(result.simulation.values()), [])
    )
    ensure(data, ErrorCode.PlotDataNotFound, f"The simulation file has no {spec.target} data")
    fig = go.Figure(
        data=[
            {"x": np.array(d.x), "y": np.array(d.y), "type": d.type, "name": d.name} for d in data
        ],
        layout={"showlegend": False, "margin": dict.fromkeys("trlb", MARGIN)},
    )
    return fig.to_image(format=spec.image_format.value, width=spec.width, height=spec.height)
