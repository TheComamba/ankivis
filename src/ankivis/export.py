"""Export one pie chart PNG per day, skipping days whose image already exists.

Files are named ``YYYY-MM-DD.png``, so a directory of exports can be resumed at any time: a
second run only renders the days that are still missing. The intervals of all requested days
are computed in a single pass over the review log instead of one query per day.

How the total is counted (:class:`TotalMode`) changes every image. A marker file
(:data:`MARKER_FILE`) in the output directory therefore records the settings the images were
made with, so that a later run does not mix frames made with different settings.
"""

import json
import re
import sqlite3
from collections.abc import Callable, Iterable, Iterator, Sequence
from dataclasses import dataclass
from datetime import date, timedelta, tzinfo
from enum import StrEnum
from pathlib import Path

from ankivis.chart import DEFAULT_SIZE, render_pie
from ankivis.history import (
    REVLOG_MANUAL,
    deck_card_count,
    deck_filter,
    end_of_day_ms,
    first_review_date,
    revlog_interval_days,
)

Renderer = Callable[..., Path]
Intervals = dict[int, float | None]

MARKER_FILE = ".ankivis-export.json"


class TotalMode(StrEnum):
    """Which cards make up the whole pie."""

    DECK = "deck"
    """All cards that are in the deck now, including those created after the shown day."""
    CREATED = "created"
    """Only the cards of the deck that had been created by the end of the shown day."""


@dataclass(frozen=True)
class ExportSettings:
    """Settings that change the content of every exported image."""

    total: TotalMode = TotalMode.DECK
    deck_cards: int | None = None
    """Number of cards in the deck now; only recorded (and only relevant) for ``DECK``."""
    shade_not_created: bool = False

    def __post_init__(self) -> None:
        if self.shade_not_created and self.total != TotalMode.DECK:
            raise ValueError("Shading cards that were not created yet needs --total deck.")

    def describe(self) -> str:
        text = f"--total {self.total.value}"
        if self.total == TotalMode.DECK:
            text += f" ({self.deck_cards} cards in the deck)"
        if self.shade_not_created:
            text += " with --shade-not-created"
        return text

    def to_json(self) -> dict:
        return {
            "total": self.total.value,
            "deck_cards": self.deck_cards,
            "shade_not_created": self.shade_not_created,
        }

    @classmethod
    def from_json(cls, data: dict) -> "ExportSettings":
        return cls(
            total=TotalMode(data["total"]),
            deck_cards=data.get("deck_cards"),
            shade_not_created=bool(data.get("shade_not_created", False)),
        )


LEGACY_SETTINGS = ExportSettings(total=TotalMode.CREATED)
"""Settings of images exported before the marker existed (ankivis 1.0)."""


class SettingsMismatchError(Exception):
    """The output directory has images made with other settings."""


def export_settings(
    conn: sqlite3.Connection,
    deck_ids: Sequence[int],
    total: TotalMode = TotalMode.DECK,
    shade_not_created: bool = False,
) -> ExportSettings:
    """Settings for exporting *deck_ids* with *total*; counts the deck's cards if needed."""
    deck_cards = deck_card_count(conn, deck_ids) if total == TotalMode.DECK else None
    return ExportSettings(total, deck_cards, shade_not_created)


def has_images(out_dir: Path | str) -> bool:
    """Whether *out_dir* contains at least one ``YYYY-MM-DD.png`` image."""
    out_dir = Path(out_dir)
    if not out_dir.is_dir():
        return False
    return any(re.fullmatch(r"\d{4}-\d{2}-\d{2}", p.stem) for p in out_dir.glob("*.png"))


def read_marker(out_dir: Path | str) -> ExportSettings | None:
    """Settings recorded in *out_dir*; ``None`` without a (readable) marker file."""
    path = Path(out_dir) / MARKER_FILE
    try:
        return ExportSettings.from_json(json.loads(path.read_text(encoding="utf-8")))
    except (OSError, ValueError, KeyError, TypeError):
        return None


def write_marker(out_dir: Path | str, settings: ExportSettings) -> Path:
    """Record *settings* in *out_dir* (created if missing) and return the marker path."""
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / MARKER_FILE
    path.write_text(json.dumps(settings.to_json(), indent=2) + "\n", encoding="utf-8")
    return path


def check_settings(out_dir: Path | str, settings: ExportSettings) -> None:
    """Raise :class:`SettingsMismatchError` if *out_dir* has images made with other settings.

    Images without a marker file are from ankivis 1.0 (:data:`LEGACY_SETTINGS`). A marker
    without images does not matter: there is nothing to mismatch.
    """
    if not has_images(out_dir):
        return
    recorded = read_marker(out_dir)
    if recorded is None:
        recorded = LEGACY_SETTINGS
    if recorded != settings:
        raise SettingsMismatchError(
            f"The images in {out_dir} were made with {recorded.describe()}, "
            f"but this export uses {settings.describe()}. Mixing them would make the video "
            "jump. Delete the images to re-render them, or export into another directory."
        )


def prepare_output(out_dir: Path | str, settings: ExportSettings) -> None:
    """Check *settings* against the images in *out_dir*, then record them in its marker."""
    check_settings(out_dir, settings)
    write_marker(out_dir, settings)


def image_path(out_dir: Path | str, day: date) -> Path:
    """Path of the image for *day* inside *out_dir*."""
    return Path(out_dir) / f"{day.isoformat()}.png"


def missing_days(out_dir: Path | str, start: date, end: date) -> list[date]:
    """Days from *start* to *end* (both inclusive) that have no image in *out_dir* yet."""
    count = (end - start).days + 1
    days = (start + timedelta(days=i) for i in range(max(count, 0)))
    return [day for day in days if not image_path(out_dir, day).exists()]


def daily_intervals(
    conn: sqlite3.Connection,
    deck_ids: Sequence[int],
    days: Iterable[date],
    tz: tzinfo | None = None,
) -> Iterator[tuple[date, Intervals]]:
    """Yield ``(day, {card_id: interval})`` for each of *days* in chronological order.

    The result for each day equals :func:`ankivis.history.intervals_at`, but cards and review
    log are read only once and replayed in order, which is much faster for long ranges.
    """
    days = sorted(set(days))
    if not days:
        return
    if not deck_ids:
        for day in days:
            yield day, {}
        return
    last_cutoff = end_of_day_ms(days[-1], tz)
    condition, params = deck_filter(deck_ids)
    cards = conn.execute(
        f"SELECT c.id FROM cards AS c WHERE c.id <= ? AND {condition} ORDER BY c.id",
        [last_cutoff, *params],
    ).fetchall()
    reviews = conn.execute(
        f"""
        SELECT r.id, r.cid, r.ivl, r.type
        FROM revlog AS r JOIN cards AS c ON c.id = r.cid
        WHERE r.id <= ? AND (r.ivl != 0 OR r.type = {REVLOG_MANUAL}) AND {condition}
        ORDER BY r.id
        """,
        [last_cutoff, *params],
    ).fetchall()

    latest: Intervals = {}  # newest interval per card, whether the card exists yet or not
    current: Intervals = {}  # cards that exist at the current cutoff
    card_pos = review_pos = 0
    for day in days:
        cutoff = end_of_day_ms(day, tz)
        while review_pos < len(reviews) and reviews[review_pos][0] <= cutoff:
            _, cid, ivl, rtype = reviews[review_pos]
            latest[cid] = revlog_interval_days(ivl, rtype)
            if cid in current:
                current[cid] = latest[cid]
            review_pos += 1
        while card_pos < len(cards) and cards[card_pos][0] <= cutoff:
            cid = int(cards[card_pos][0])
            current[cid] = latest.get(cid)
            card_pos += 1
        yield day, dict(current)


def export_days(
    conn: sqlite3.Connection,
    deck_ids: Sequence[int],
    out_dir: Path | str,
    days: Iterable[date],
    title: str | None = None,
    tz: tzinfo | None = None,
    render: Renderer | None = None,
    size: int = DEFAULT_SIZE,
    settings: ExportSettings | None = None,
) -> Iterator[Path]:
    """Render the *size* × *size* px image of each of *days* into *out_dir*, yielding each
    path once written.

    *settings* defaults to :func:`export_settings` of the deck; the marker file is not
    touched (see :func:`prepare_output`). Existing files are overwritten. If rendering fails
    or is interrupted, the incomplete image is removed so that a later run renders that day
    again.
    """
    render = render_pie if render is None else render
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    if settings is None:
        settings = export_settings(conn, deck_ids)
    for day, intervals in daily_intervals(conn, deck_ids, days, tz):
        path = image_path(out_dir, day)
        not_created = 0
        if settings.total == TotalMode.DECK and settings.deck_cards is not None:
            not_created = max(settings.deck_cards - len(intervals), 0)
        try:
            render(
                intervals,
                day,
                path,
                title=title,
                size=size,
                not_created=not_created,
                shade_not_created=settings.shade_not_created,
            )
        except BaseException:
            path.unlink(missing_ok=True)
            raise
        yield path


def days_to_export(
    conn: sqlite3.Connection,
    deck_ids: Sequence[int],
    out_dir: Path | str,
    last: date,
    tz: tzinfo | None = None,
) -> list[date] | None:
    """Missing days from the first review up to *last* (inclusive).

    Returns ``None`` if there are no reviews. Callers usually pass yesterday as *last*, because
    the state of today may still change.
    """
    first = first_review_date(conn, deck_ids, tz)
    if first is None:
        return None
    return missing_days(out_dir, first, last)


def export_missing(
    conn: sqlite3.Connection,
    deck_ids: Sequence[int],
    out_dir: Path | str,
    last: date,
    title: str | None = None,
    tz: tzinfo | None = None,
    render: Renderer | None = None,
    size: int = DEFAULT_SIZE,
    settings: ExportSettings | None = None,
) -> list[Path]:
    """Render every missing day from the first review up to *last*; return the new paths.

    *settings* defaults to :func:`export_settings` of the deck. Raises
    :class:`SettingsMismatchError` if *out_dir* has images made with other settings.
    """
    if settings is None:
        settings = export_settings(conn, deck_ids)
    check_settings(out_dir, settings)
    days = days_to_export(conn, deck_ids, out_dir, last, tz)
    if not days:
        return []
    write_marker(out_dir, settings)
    return list(export_days(conn, deck_ids, out_dir, days, title, tz, render, size, settings))
