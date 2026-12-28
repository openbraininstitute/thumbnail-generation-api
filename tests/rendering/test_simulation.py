"""Chromium gets the figure plotly itself would send (its pixels: tests/image/smoke.py)."""

import json
import timeit
from threading import Event

import plotly.graph_objects as go
import plotly.io as pio
import pytest
from structlog.testing import capture_logs

from app.rendering import simulation
from app.rendering.registry import warm_up
from app.rendering.simulation import CHROMIUM, PlotData, figure_of, start_chromium

NAN, INF = float("nan"), float("inf")


def sent(traces: list[PlotData]) -> str:
    return CHROMIUM._json_dumps(figure_of(traces))  # noqa: SLF001


def plotly_sends(traces: list[PlotData]) -> str:
    figure = go.Figure(
        data=[{"x": t.x, "y": t.y, "type": t.type, "name": t.name} for t in traces],
        layout={"showlegend": False, "margin": dict.fromkeys("trlb", 4)},
    )
    return pio.to_json(figure, validate=False, remove_uids=False)


@pytest.mark.parametrize(
    "traces",
    [
        [PlotData(x=[0, 0.1, 1e-320], y=[-0.0, 1 / 3, 1.7e308], name="soma[0]")],
        [PlotData(x=[0, 1, 2], y=[NAN, INF, -INF], name="é <b>&\u2028")],
        [PlotData(x=[], y=[], name=""), PlotData(x=[1], y=[2, 3], name="b", type="bar")],
    ],
)
def test_same_figure_as_plotly_sends(traces: list[PlotData]) -> None:
    assert json.loads(sent(traces)) == json.loads(plotly_sends(traces))


def test_the_warm_up_starts_chromium(monkeypatch: pytest.MonkeyPatch) -> None:
    started = Event()
    monkeypatch.setattr(simulation, "start_chromium", started.set)
    warm_up()
    assert started.wait(timeout=5)


@pytest.mark.parametrize("error", [OSError("no such file"), ValueError("it stopped")])
def test_a_chromium_that_cannot_start_does_not_stop_the_app(
    monkeypatch: pytest.MonkeyPatch, error: Exception
) -> None:
    def fail(*_: object, **__: object) -> bytes:
        raise error

    monkeypatch.setattr(CHROMIUM, "transform", fail)
    with capture_logs() as logs:
        start_chromium()
    assert [log["event"] for log in logs] == ["chromium did not start"]


def test_faster_than_plotly() -> None:
    """A ratio on one machine, as in test_canvas.py. Measured: 13."""
    traces = [PlotData(x=[i / 7 for i in range(20_000)], y=[i / 3 for i in range(20_000)], name="")]
    new, old = (
        min(timeit.repeat(lambda write=write: write(traces), number=1, repeat=7))
        for write in (sent, plotly_sends)
    )
    assert old / new > 4
