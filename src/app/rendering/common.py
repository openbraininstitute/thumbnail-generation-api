"""Shared by renderers: a thread-safe figure, the encoder, the parse boundary.

Figures use the object API (``Figure`` + Agg), not ``pyplot``, which is not thread-safe.
"""

import io
from collections.abc import Callable
from typing import NoReturn

import matplotlib as mpl
from matplotlib.axes import Axes
from matplotlib.backends.backend_agg import FigureCanvasAgg
from matplotlib.figure import Figure
from matplotlib.layout_engine import TightLayoutEngine

from app.domain.errors import DomainError, ErrorCode
from app.domain.guards import match_error
from app.domain.preview import ImageFormat
from app.logs import get_logger

log = get_logger("render")

mpl.use("agg")  # neurom imports pyplot; on a server there is no display backend to pick

# Both lossless: the pixels do not depend on these. Measured on the fixtures and on large files:
# PNG level 2 takes level 1's time and makes files 25-50% smaller. WebP: 1.5-3x faster than Pillow's
# defaults (quality 80, method 4) for files within 1.5% of their size; method 0 doubles the size.
_PIL_KWARGS: dict[ImageFormat, dict[str, object]] = {
    ImageFormat.PNG: {"compress_level": 2},
    ImageFormat.WEBP: {"lossless": True, "quality": 40, "method": 1},
}


def new_figure(
    dpi: int | None = None, figsize: tuple[float, float] | None = None
) -> tuple[Figure, Axes]:
    """A standalone figure with one axes, not registered with pyplot (safe on any thread).

    ``dpi=None`` is matplotlib's own resolution.
    """
    fig = Figure(figsize=figsize, dpi=dpi)
    FigureCanvasAgg(fig)  # so savefig can rasterize without pyplot
    return fig, fig.add_subplot(1, 1, 1)


def encode(fig: Figure, image_format: ImageFormat) -> bytes:
    """The figure as image bytes, its axes as large as their labels allow (tight layout)."""
    # Here, not with set_layout_engine: savefig then draws the whole figure twice.
    TightLayoutEngine().execute(fig)
    buffer = io.BytesIO()
    fig.savefig(buffer, format=image_format.value, pil_kwargs=dict(_PIL_KWARGS[image_format]))
    return buffer.getvalue()


def text_of(content: bytes) -> str:
    """The file as UTF-8 text; a bad byte is replaced, not fatal."""
    return content.decode("utf-8", errors="replace")


def parsed[T](parse: Callable[[], T], what: str) -> T:
    """Run ``parse``; any failure means the file is not the format this renderer reads.

    A ``DomainError`` raised by the parser (a missing NWB group) keeps its own message.

    Raises:
        DomainError: ``ASSET_UNREADABLE``.

    Examples:
        >>> parsed(lambda: int("7"), "number")
        7
        >>> try:
        ...     parsed(lambda: int("x"), "number")
        ... except DomainError as error:
        ...     error.code.value, error.message
        ('ASSET_UNREADABLE', 'The number file could not be read')
    """
    try:
        return parse()
    except Exception as error:  # any parser error; the table decides
        if not isinstance(error, DomainError):  # the 422 says "could not be read"; the log, why
            log.warning("asset unreadable", what=what, exc_info=error)
        return match_error(
            error,
            {
                DomainError: _keep,
                Exception: lambda _: DomainError(
                    ErrorCode.AssetUnreadable, f"The {what} file could not be read"
                ),
            },
        )


def _keep(error: DomainError) -> NoReturn:
    """A parser's own ``DomainError`` (a missing NWB group) goes on with its message."""
    raise error


def unreadable(message: str) -> DomainError:
    """The error of a file that parses but lacks what the renderer needs."""
    return DomainError(ErrorCode.AssetUnreadable, message)
