"""Chromium starts with the app, and gets its figures fast (pixels: tests/image/smoke.py)."""

from threading import Event

import orjson
import plotly.graph_objects as go
import plotly.io as pio
import pytest
from structlog.testing import capture_logs

from app.rendering import simulation
from app.rendering.registry import warm_up
from app.rendering.simulation import start_chromium


def test_plotly_writes_its_json_with_orjson(monkeypatch: pytest.MonkeyPatch) -> None:
    """No code here imports orjson: plotly picks it when it is installed."""
    written, dumps = [], orjson.dumps
    monkeypatch.setattr(orjson, "dumps", lambda *a, **k: written.append(1) or dumps(*a, **k))
    pio.to_json(go.Figure())
    assert written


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

    monkeypatch.setattr(go.Figure, "to_image", fail)
    with capture_logs() as logs:
        start_chromium()
    assert [log["event"] for log in logs] == ["chromium did not start"]
