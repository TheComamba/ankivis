"""Command line interface for ankivis."""

import sqlite3
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Annotated

import typer

from ankivis import __version__
from ankivis.chart import DEFAULT_SIZE, MIN_SIZE, render_pie
from ankivis.db import ProfileError, default_collection_path, open_collection
from ankivis.decks import Deck, deck_ids, find_deck, format_deck_list, list_decks, pick_deck
from ankivis.export import (
    ExportSettings,
    SettingsMismatchError,
    TotalMode,
    days_to_export,
    export_days,
    export_settings,
    prepare_output,
)
from ankivis.history import deck_card_count, format_interval, intervals_at, largest_intervals
from ankivis.video import (
    DEFAULT_BACKGROUND,
    DEFAULT_FPS,
    NoFramesError,
    VideoFormat,
    frame_paths,
    make_video,
    parse_color,
    resolve_format,
)

app = typer.Typer(
    help="Visualise learning progress for an Anki deck.",
    no_args_is_help=True,
)

CollectionOption = Annotated[
    Path | None,
    typer.Option(
        "--collection",
        "-c",
        help="Path to collection.anki2 (overrides --profile).",
        dir_okay=False,
    ),
]
ProfileOption = Annotated[
    str | None,
    typer.Option(
        "--profile",
        "-p",
        help="Anki profile name (a folder inside Anki's data folder, e.g. "
        "~/.local/share/Anki2 on Linux, ~/Library/Application Support/Anki2 on macOS, "
        "%APPDATA%\\Anki2 on Windows). Detected automatically if there is only one.",
    ),
]
DeckOption = Annotated[
    str | None, typer.Option("--deck", "-d", help="Select a deck by name or id.")
]
SubdecksOption = Annotated[
    bool, typer.Option("--subdecks/--no-subdecks", help="Include subdecks of the selection.")
]
DateOption = Annotated[
    datetime | None,
    typer.Option(
        "--date",
        help="Date (YYYY-MM-DD) whose end-of-day state is shown. Defaults to today.",
        formats=["%Y-%m-%d"],
        show_default=False,
    ),
]
SizeOption = Annotated[
    int,
    typer.Option(
        "--size",
        "-s",
        min=MIN_SIZE,
        help="Width and height of the square image in pixels. Everything scales with it.",
    ),
]

TotalOption = Annotated[
    TotalMode,
    typer.Option(
        "--total",
        help="What the whole pie stands for. deck: all cards that are in the deck now, so "
        "cards created later count as unlearned. created: only the cards created by the end "
        "of the shown day. Deleted cards and cards moved to other decks never count.",
        case_sensitive=False,
    ),
]
ShadeOption = Annotated[
    bool,
    typer.Option(
        "--shade-not-created",
        help="Show cards that were not created yet on the shown day as a grey wedge instead "
        "of as unlearned. Needs --total deck.",
    ),
]


def _settings_or_exit(total: TotalMode, shade: bool) -> None:
    try:
        ExportSettings(total=total, shade_not_created=shade)
    except ValueError as exc:
        raise typer.BadParameter(str(exc), param_hint="'--shade-not-created'") from exc


def _print_version(value: bool) -> None:
    if value:
        typer.echo(f"ankivis {__version__}")
        raise typer.Exit()


@app.callback()
def main(
    version: Annotated[
        bool,
        typer.Option(
            "--version",
            "-V",
            help="Show the version and exit.",
            callback=_print_version,
            is_eager=True,
        ),
    ] = False,
) -> None:
    """Visualise learning progress for an Anki deck."""


def _open(collection: Path | None, profile: str | None) -> sqlite3.Connection:
    try:
        path = collection if collection is not None else default_collection_path(profile)
        return open_collection(path)
    except (FileNotFoundError, ProfileError) as exc:
        typer.echo(f"Error: {exc}", err=True)
        raise typer.Exit(1) from exc


def _load_decks(collection: Path | None, profile: str | None) -> list[Deck]:
    conn = _open(collection, profile)
    try:
        return list_decks(conn)
    finally:
        conn.close()


def _today() -> date:
    """Today in the system's local timezone (separate function so tests can patch it)."""
    return date.today()


def select_deck(decks: list[Deck], deck: str | None) -> Deck:
    """Resolve ``--deck NAME|ID`` or prompt interactively when *deck* is ``None``."""
    if deck is None:
        try:
            return pick_deck(
                decks, prompt=lambda text: typer.prompt(text, type=str), echo=typer.echo
            )
        except ValueError as exc:
            typer.echo(f"Error: {exc}", err=True)
            raise typer.Exit(1) from exc
    found = find_deck(decks, deck)
    if found is None:
        typer.echo(f"Error: deck not found: {deck}", err=True)
        raise typer.Exit(1)
    return found


@app.command("decks")
def decks_command(
    collection: CollectionOption = None,
    profile: ProfileOption = None,
    pick: Annotated[
        bool, typer.Option("--pick", help="Interactively pick a deck from the list.")
    ] = False,
    deck: DeckOption = None,
    subdecks: SubdecksOption = True,
) -> None:
    """List decks as a numbered list, or select one with --pick / --deck."""
    all_decks = _load_decks(collection, profile)
    if not pick and deck is None:
        for line in format_deck_list(all_decks):
            typer.echo(line)
        return
    selected = select_deck(all_decks, deck)
    ids = deck_ids(all_decks, selected, include_subdecks=subdecks)
    typer.echo(f"Selected: {selected.name} ({selected.id})")
    typer.echo("Deck ids: " + ", ".join(str(i) for i in ids))


def _deck_intervals(
    collection: Path | None,
    profile: str | None,
    deck: str | None,
    subdecks: bool,
    target: date,
) -> tuple[Deck, dict[int, float | None], int]:
    """Selected deck, its intervals on *target*, and the number of cards in the deck now."""
    conn = _open(collection, profile)
    try:
        all_decks = list_decks(conn)
        selected = select_deck(all_decks, deck)
        ids = deck_ids(all_decks, selected, include_subdecks=subdecks)
        return selected, intervals_at(conn, ids, target), deck_card_count(conn, ids)
    finally:
        conn.close()


@app.command("intervals")
def intervals_command(
    collection: CollectionOption = None,
    profile: ProfileOption = None,
    deck: DeckOption = None,
    subdecks: SubdecksOption = True,
    top: Annotated[int, typer.Option("--top", "-n", min=1, help="Number of cards to show.")] = 10,
    on: DateOption = None,
) -> None:
    """Print the cards with the largest intervals on a specific date (default: today)."""
    target = on.date() if on is not None else _today()
    selected, intervals, _ = _deck_intervals(collection, profile, deck, subdecks, target)
    day = target.isoformat()
    largest = largest_intervals(intervals, top)
    if not largest:
        typer.echo(f"No learned cards in {selected.name} on {day}.")
        return
    typer.echo(f"Largest intervals in {selected.name} on {day}:")
    width = len(str(len(largest)))
    for rank, (cid, ivl) in enumerate(largest, start=1):
        typer.echo(f"{rank:>{width}}. card {cid}: {format_interval(ivl)}")


@app.command("chart")
def chart_command(
    collection: CollectionOption = None,
    profile: ProfileOption = None,
    deck: DeckOption = None,
    subdecks: SubdecksOption = True,
    on: DateOption = None,
    out: Annotated[
        Path | None,
        typer.Option(
            "--out",
            "-o",
            help="Output PNG file. Defaults to YYYY-MM-DD.png in the current directory.",
            dir_okay=False,
            show_default=False,
        ),
    ] = None,
    size: SizeOption = DEFAULT_SIZE,
    total: TotalOption = TotalMode.DECK,
    shade_not_created: ShadeOption = False,
) -> None:
    """Render the deck's intervals on a date (default: today) as a pie chart PNG."""
    _settings_or_exit(total, shade_not_created)
    target = on.date() if on is not None else _today()
    selected, intervals, deck_cards = _deck_intervals(collection, profile, deck, subdecks, target)
    not_created = max(deck_cards - len(intervals), 0) if total == TotalMode.DECK else 0
    path = out if out is not None else Path(f"{target.isoformat()}.png")
    render_pie(
        intervals,
        target,
        path,
        title=selected.name,
        size=size,
        not_created=not_created,
        shade_not_created=shade_not_created,
    )
    typer.echo(f"Wrote {path}")


@app.command("export")
def export_command(
    out: Annotated[
        Path,
        typer.Option(
            "--out",
            "-o",
            help="Output directory for the YYYY-MM-DD.png images (created if missing).",
            file_okay=False,
        ),
    ],
    collection: CollectionOption = None,
    profile: ProfileOption = None,
    deck: DeckOption = None,
    subdecks: SubdecksOption = True,
    until: Annotated[
        datetime | None,
        typer.Option(
            "--until",
            help="Last date (YYYY-MM-DD, inclusive) to export. Defaults to yesterday.",
            formats=["%Y-%m-%d"],
            show_default=False,
        ),
    ] = None,
    size: SizeOption = DEFAULT_SIZE,
    total: TotalOption = TotalMode.DECK,
    shade_not_created: ShadeOption = False,
) -> None:
    """Render one pie chart per day, from the first review up to --until (default: yesterday).

    Days whose image already exists are skipped, so the export can be resumed or updated.
    Existing images keep their size; delete them to re-render them with a different --size.
    The --total mode, the deck's card count (for --total deck) and --shade-not-created are
    recorded in the directory; if they change, the export stops instead of mixing images.
    """
    _settings_or_exit(total, shade_not_created)
    today = _today()
    last = until.date() if until is not None else today - timedelta(days=1)
    if last > today:
        typer.echo(f"Error: --until {last.isoformat()} lies in the future.", err=True)
        raise typer.Exit(1)
    conn = _open(collection, profile)
    try:
        all_decks = list_decks(conn)
        selected = select_deck(all_decks, deck)
        ids = deck_ids(all_decks, selected, include_subdecks=subdecks)
        settings = export_settings(conn, ids, total, shade_not_created)
        days = days_to_export(conn, ids, out, last)
        if days is None:
            typer.echo(f"No reviews in {selected.name}; nothing to export.")
            return
        try:
            prepare_output(out, settings)
        except SettingsMismatchError as exc:
            typer.echo(f"Error: {exc}", err=True)
            raise typer.Exit(1) from exc
        if not days:
            typer.echo(f"All images in {out} are up to date.")
            return
        paths = export_days(conn, ids, out, days, title=selected.name, size=size, settings=settings)
        with typer.progressbar(paths, length=len(days), label="Rendering") as bar:
            for _ in bar:
                pass
    finally:
        conn.close()
    noun = "image" if len(days) == 1 else "images"
    typer.echo(f"Wrote {len(days)} {noun} to {out}")


def _parse_background(value: str) -> tuple[int, int, int]:
    try:
        return parse_color(value)
    except ValueError as exc:
        raise typer.BadParameter(str(exc)) from exc


@app.command("video")
def video_command(
    img_dir: Annotated[
        Path,
        typer.Option(
            "--in",
            "-i",
            help="Directory with the YYYY-MM-DD.png images (see the export command).",
            file_okay=False,
        ),
    ],
    out: Annotated[
        Path | None,
        typer.Option(
            "--out",
            "-o",
            help="Output file. Defaults to progress.mp4 (or progress.gif with --format gif) "
            "in the --in directory.",
            dir_okay=False,
            show_default=False,
        ),
    ] = None,
    fmt: Annotated[
        VideoFormat | None,
        typer.Option(
            "--format",
            "-f",
            help="Output format: H.264 MP4 or looping animated GIF. "
            "Defaults to the --out extension, otherwise mp4.",
            case_sensitive=False,
            show_default=False,
        ),
    ] = None,
    fps: Annotated[
        float, typer.Option("--fps", min=0.01, help="Frames (days) per second.")
    ] = DEFAULT_FPS,
    background: Annotated[
        str,
        typer.Option(
            "--background",
            "-b",
            help="Colour behind transparent areas (name or #rrggbb); "
            "the output has no transparency.",
        ),
    ] = DEFAULT_BACKGROUND,
    start: Annotated[
        datetime | None,
        typer.Option(
            "--from",
            help="First date (YYYY-MM-DD, inclusive). Defaults to the first image.",
            formats=["%Y-%m-%d"],
            show_default=False,
        ),
    ] = None,
    end: Annotated[
        datetime | None,
        typer.Option(
            "--until",
            help="Last date (YYYY-MM-DD, inclusive). Defaults to the last image.",
            formats=["%Y-%m-%d"],
            show_default=False,
        ),
    ] = None,
) -> None:
    """Combine the daily images into an MP4 video or animated GIF, in chronological order."""
    bg = _parse_background(background)
    try:
        video_format = resolve_format(out, fmt)
    except ValueError as exc:
        raise typer.BadParameter(str(exc), param_hint="'--format'") from exc
    if out is None:
        out = img_dir / f"progress.{video_format.value}"
    first = start.date() if start is not None else None
    last = end.date() if end is not None else None
    try:
        total = len(frame_paths(img_dir, first, last))
        with typer.progressbar(length=total, label="Encoding") as bar:
            count = make_video(
                img_dir,
                out,
                fps=fps,
                background=bg,
                start=first,
                end=last,
                on_frame=lambda _: bar.update(1),
                fmt=video_format,
            )
    except (NoFramesError, ValueError) as exc:
        typer.echo(f"Error: {exc}", err=True)
        raise typer.Exit(1) from exc
    noun = "frame" if count == 1 else "frames"
    typer.echo(f"Wrote {count} {noun} to {out}")
