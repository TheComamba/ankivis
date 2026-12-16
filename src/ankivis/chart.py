"""Render a deck's intervals on one day as a pie chart PNG.

Cards are sorted by interval so that the colours flow as a smooth gradient around the pie.
Cards with the same interval are merged into one wedge. Unlearned cards form a transparent
wedge at the end. Cards of the deck that were not created yet on the shown day count as
unlearned, or form a separate grey wedge after them if shading is requested. A legend below
the pie shows the colours of representative intervals; its entries do not depend on the data
(only on whether shading is requested). The image is square with a transparent background and a
fixed size (configurable, :data:`DEFAULT_SIZE` pixels by default), so that the frames of a
video all match. The whole layout, including text, scales with the size.
"""

from collections import Counter
from collections.abc import Mapping
from datetime import date
from pathlib import Path
from typing import Final, Literal

from matplotlib.backends.backend_agg import FigureCanvasAgg
from matplotlib.figure import Figure
from matplotlib.patches import Circle, Patch

from ankivis.colors import MAX_INTERVAL, MIN_INTERVAL, NOT_CREATED_COLOR, RGBA, interval_color

FIGSIZE = (8.0, 8.0)  # inches; the layout (font sizes, line widths) is designed for this
DPI = 100
DEFAULT_SIZE = round(FIGSIZE[0] * DPI)  # pixels (width = height)
MIN_SIZE = 100
TEXT_COLOR = "#333333"
OUTLINE_COLOR = "#999999"

# Representative intervals (days) shown in the legend; ``None`` = unlearned.
LEGEND_ENTRIES: tuple[tuple[float | None, str], ...] = (
    (MIN_INTERVAL, f"≤ {MIN_INTERVAL} day"),
    (7, "1 week"),
    (30, "1 month"),
    (90, "3 months"),
    (365, "1 year"),
    (MAX_INTERVAL, "≥ 2 years"),
    (None, "unlearned"),
)
NOT_CREATED: Final = "not created"
NOT_CREATED_LABEL = "not yet created"

SegmentKey = float | None | Literal["not created"]
Segment = tuple[SegmentKey, int]


def pie_segments(
    intervals: Mapping[int, float | None],
    not_created: int = 0,
    shade_not_created: bool = False,
) -> list[Segment]:
    """Group cards by interval: ``[(interval, card count), ...]`` sorted ascending.

    Unlearned cards (``None``) come last. *not_created* cards that do not exist yet are added
    to the unlearned ones, or form a final :data:`NOT_CREATED` segment if *shade_not_created*.
    """
    counts = Counter(intervals.values())
    segments: list[Segment] = sorted((ivl, n) for ivl, n in counts.items() if ivl is not None)
    unlearned = counts.get(None, 0)
    if not shade_not_created:
        unlearned += not_created
    if unlearned:
        segments.append((None, unlearned))
    if shade_not_created and not_created:
        segments.append((NOT_CREATED, not_created))
    return segments


def segment_color(key: SegmentKey) -> RGBA:
    """Colour of a pie segment."""
    return NOT_CREATED_COLOR if key == NOT_CREATED else interval_color(key)


def _title(
    intervals: Mapping[int, float | None], day: date, title: str | None, not_created: int = 0
) -> str:
    total = len(intervals) + not_created
    learned = sum(1 for ivl in intervals.values() if ivl is not None)
    heading = day.isoformat() if title is None else f"{title} – {day.isoformat()}"
    noun = "card" if total == 1 else "cards"
    percent = 100 * learned / total if total else 0.0
    return f"{heading}\n{total} {noun}, {learned} learned ({percent:.0f}%)"


def _add_legend(fig: Figure, shade_not_created: bool = False) -> None:
    """Add the fixed interval → colour legend at the bottom of *fig*.

    With *shade_not_created*, it has an extra entry for cards that do not exist yet.
    """
    entries: list[tuple[SegmentKey, str]] = list(LEGEND_ENTRIES)
    if shade_not_created:
        entries.append((NOT_CREATED, NOT_CREATED_LABEL))
    handles = [
        Patch(
            facecolor=segment_color(key),
            edgecolor=OUTLINE_COLOR if key is None or key == NOT_CREATED else segment_color(key),
            label=label,
        )
        for key, label in entries
    ]
    fig.legend(
        handles=handles,
        loc="lower center",
        ncol=4,
        frameon=False,
        fontsize=11,
        labelcolor=TEXT_COLOR,
        bbox_to_anchor=(0.5, 0.0),
    )


def size_dpi(size: int) -> float:
    """DPI that renders the :data:`FIGSIZE` figure as a *size* × *size* pixel image.

    Scaling the DPI instead of the figure keeps all proportions, including text. The figure
    is 8 inches wide, so ``size / 8`` is exact in floating point and no pixel is lost.
    """
    if size < MIN_SIZE:
        raise ValueError(f"Image size must be at least {MIN_SIZE} px, got {size}")
    return size / FIGSIZE[0]


def build_figure(
    intervals: Mapping[int, float | None],
    day: date,
    title: str | None = None,
    size: int = DEFAULT_SIZE,
    not_created: int = 0,
    shade_not_created: bool = False,
) -> Figure:
    """Build (without saving) the *size* × *size* px pie chart figure for *intervals* on *day*.

    *not_created* is the number of the deck's cards that did not exist yet on *day*; they
    count towards the total. With *shade_not_created* they get their own grey wedge.
    """
    fig = Figure(figsize=FIGSIZE, dpi=size_dpi(size))
    FigureCanvasAgg(fig)
    fig.patch.set_alpha(0.0)
    fig.suptitle(_title(intervals, day, title, not_created), color=TEXT_COLOR, fontsize=16)

    # Pie centred at the figure centre, leaving room for the title above and legend below.
    ax = fig.add_axes((0.1, 0.12, 0.8, 0.76))
    ax.set_aspect("equal")
    ax.set_xlim(-1.05, 1.05)
    ax.set_ylim(-1.05, 1.05)
    ax.axis("off")
    ax.patch.set_alpha(0.0)

    segments = pie_segments(intervals, not_created, shade_not_created)
    if segments:
        wedges, _ = ax.pie(
            [count for _, count in segments],
            colors=[segment_color(key) for key, _ in segments],
            startangle=90,
            counterclock=True,
            wedgeprops={"linewidth": 0.5, "antialiased": True},
        )
        # A thin edge in the wedge's own colour hides antialiasing seams between neighbours.
        # Translucent wedges get none: their edge would be darker than their face.
        for wedge in wedges:
            face = wedge.get_facecolor()
            wedge.set_edgecolor(face if face[3] in (0.0, 1.0) else "none")
        # Restore the fixed limits (pie() may change them) so every frame has the same scale.
        ax.set_xlim(-1.05, 1.05)
        ax.set_ylim(-1.05, 1.05)
    # Outline of the whole pie, so that transparent (unlearned) parts remain visible.
    ax.add_patch(Circle((0, 0), 1.0, fill=False, edgecolor=OUTLINE_COLOR, linewidth=1))
    _add_legend(fig, shade_not_created)
    return fig


def render_pie(
    intervals: Mapping[int, float | None],
    day: date,
    path: Path | str,
    title: str | None = None,
    size: int = DEFAULT_SIZE,
    not_created: int = 0,
    shade_not_created: bool = False,
) -> Path:
    """Render the pie chart for *intervals* on *day* to the PNG file *path* and return it.

    The image is *size* × *size* pixels. *not_created* and *shade_not_created* work as for
    :func:`build_figure`.
    """
    path = Path(path)
    dpi = size_dpi(size)
    path.parent.mkdir(parents=True, exist_ok=True)
    fig = build_figure(intervals, day, title, size, not_created, shade_not_created)
    fig.savefig(path, dpi=dpi, transparent=True, format="png")
    return path
