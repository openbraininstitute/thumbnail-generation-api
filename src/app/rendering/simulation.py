"""Single-neuron simulation result (JSON) → the stimulus or the first recording.

Drawn with plotly + kaleido (a bundled headless Chromium), so the images stay the same.
"""

from pathlib import Path
from typing import Any

import plotly
import plotly.graph_objects as go
from kaleido.scopes.plotly import PlotlyScope
from pydantic import BaseModel
from pydantic_core import to_json

from app.domain.errors import ErrorCode
from app.domain.guards import ensure, match_error
from app.domain.preview import RenderSpec
from app.logs import get_logger
from app.rendering.common import parsed, text_of

log = get_logger("render")

MARGIN = 4


class _Chromium(PlotlyScope):
    """plotly's kaleido process, with a faster JSON writer.

    plotly's own writer visits each number four times in Python: half the time of a large file, with
    the GIL held.
    """

    def _json_dumps(self, val: Any) -> str:  # noqa: ANN401 - the figure
        return to_json(val, inf_nan_mode="null").decode()  # NaN is null, as plotly writes it


CHROMIUM = _Chromium(plotlyjs=str(Path(plotly.__file__).parent / "package_data" / "plotly.min.js"))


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


def figure_of(data: list[PlotData]) -> dict[str, Any]:
    """Plotly's figure as JSON-ready data, points included.

    plotly checks and completes it without the points: it would copy each one, twice.
    """
    figure = go.Figure(
        data=[{"x": [], "y": [], "type": d.type, "name": d.name} for d in data],
        layout={"showlegend": False, "margin": dict.fromkeys("trlb", MARGIN)},
    ).to_dict()
    for trace, d in zip(figure["data"], data, strict=True):
        trace.update(x=d.x, y=d.y)
    return figure


def start_chromium() -> None:
    """Start Chromium and draw once: 0.3 s that the first simulation of a process waited for.

    For a background thread at start-up. If it cannot start, simulations say so when asked for.
    """
    try:
        CHROMIUM.transform(figure_of([PlotData(x=[0, 1], y=[0, 1], name="")]), format="png")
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
    return CHROMIUM.transform(
        figure_of(data), format=spec.image_format.value, width=spec.width, height=spec.height
    )
