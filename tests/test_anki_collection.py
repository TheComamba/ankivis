"""Tests against a real collection created by the official ``anki`` package.

The other tests use hand-written schemas (see ``conftest.py``). These tests build a collection
with Anki's own backend and scheduler, so a change in Anki's schema or in how it writes the
review log shows up here. ``anki`` is a dev dependency only; ankivis itself never imports it.
"""

from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path

import pytest
from anki.collection import Collection
from anki.consts import CARD_TYPE_NEW, CARD_TYPE_REV
from anki.decks import DeckId

from ankivis.db import open_collection
from ankivis.decks import deck_ids, find_deck, list_decks
from ankivis.export import daily_intervals
from ankivis.history import first_review_date, intervals_at

# Answer buttons of Anki's scheduler.
AGAIN, GOOD, EASY = 1, 3, 4


@dataclass(frozen=True)
class RealCollection:
    path: Path
    day: date  # local date of the reviews
    names_and_ids: dict[str, int]  # as reported by Anki
    spanish_tree_ids: set[int]  # "Spanish" and its children, as reported by Anki
    card_types: dict[int, int]  # card id → card.type
    card_ivls: dict[int, int]  # card id → card.ivl
    card_odids: dict[int, int]  # card id → card.odid
    ids: dict[str, int]  # card id by role, see the fixture


@pytest.fixture(scope="module")
def real(tmp_path_factory: pytest.TempPathFactory) -> RealCollection:
    """Build a collection with decks, a subdeck, a filtered deck and varied review histories."""
    path = tmp_path_factory.mktemp("anki") / "collection.anki2"
    col = Collection(str(path))
    try:
        spanish = col.decks.id("Spanish")
        verbs = col.decks.id("Spanish::Verbs")
        other = col.decks.id("other")  # lower case: sorting must be case-insensitive
        basic = col.models.by_name("Basic")

        def add(role: str, did: int) -> tuple[str, int]:
            note = col.new_note(basic)
            note["Front"], note["Back"] = role, "back"
            col.add_note(note, DeckId(did))
            return role, note.cards()[0].id

        ids = dict(
            add(role, did)
            for role, did in [
                ("review", spanish),
                ("due_date_set", spanish),
                ("reset", verbs),
                ("other_deck", other),
                ("learning", spanish),
                ("new", verbs),
            ]
        )

        def answer(role: str, ease: int) -> None:
            card = col.get_card(ids[role])
            card.start_timer()
            col.sched.answerCard(card, ease)

        for role in ("review", "due_date_set", "reset", "other_deck"):
            answer(role, EASY)
        answer("review", GOOD)
        answer("learning", AGAIN)
        col.sched.set_due_date([ids["due_date_set"]], "5!")  # manual revlog entry
        col.sched.schedule_cards_as_new([ids["reset"]])  # "Forget": manual entry with ivl 0

        # Move all Spanish cards into a filtered deck: they keep their home deck in odid.
        filtered = col.sched.get_or_create_filtered_deck(DeckId(0))
        filtered.name = "Cram"
        filtered.config.search_terms[0].search = '"deck:Spanish"'
        filtered.config.search_terms[0].limit = 100
        col.sched.add_or_update_filtered_deck(filtered)

        last_review_ms = col.db.scalar("SELECT max(id) FROM revlog")
        cards = [col.get_card(cid) for cid in col.find_cards("")]
        return RealCollection(
            path=path,
            day=datetime.fromtimestamp(last_review_ms / 1000).date(),
            names_and_ids={d.name: d.id for d in col.decks.all_names_and_ids()},
            spanish_tree_ids=set(col.decks.deck_and_child_ids(spanish)),
            card_types={c.id: c.type for c in cards},
            card_ivls={c.id: c.ivl for c in cards},
            card_odids={c.id: c.odid for c in cards},
            ids=ids,
        )
    finally:
        col.close()


@pytest.fixture
def conn(real: RealCollection):
    connection = open_collection(real.path)
    yield connection
    connection.close()


def test_list_decks_matches_anki(real: RealCollection, conn) -> None:
    decks = list_decks(conn)
    assert {d.name: d.id for d in decks} == real.names_and_ids
    assert [d.name for d in decks] == ["Cram", "Default", "other", "Spanish", "Spanish::Verbs"]


def test_deck_ids_match_anki_children(real: RealCollection, conn) -> None:
    decks = list_decks(conn)
    spanish = find_deck(decks, "spanish")
    assert spanish is not None
    assert set(deck_ids(decks, spanish)) == real.spanish_tree_ids


def test_intervals_today_match_current_card_state(real: RealCollection, conn) -> None:
    decks = list_decks(conn)
    ids = deck_ids(decks, find_deck(decks, "Spanish"))
    intervals = intervals_at(conn, ids, real.day)

    expected_cards = {cid for role, cid in real.ids.items() if role != "other_deck"}
    assert set(intervals) == expected_cards
    # The filtered deck must not hide cards from their home deck.
    assert all(real.card_odids[cid] != 0 for cid in expected_cards - {real.ids["new"]})

    for cid, ivl in intervals.items():
        if real.card_types[cid] == CARD_TYPE_REV:
            assert ivl == real.card_ivls[cid], cid
        elif real.card_types[cid] == CARD_TYPE_NEW:
            assert ivl is None, cid
        else:  # (re)learning: a step of less than a day
            assert ivl is not None and 0 < ivl < 1, cid


def test_intervals_of_specific_histories(real: RealCollection, conn) -> None:
    decks = list_decks(conn)
    ids = deck_ids(decks, find_deck(decks, "Spanish"))
    intervals = intervals_at(conn, ids, real.day)
    assert intervals[real.ids["due_date_set"]] == 5
    assert intervals[real.ids["reset"]] is None
    assert intervals[real.ids["new"]] is None
    assert intervals[real.ids["learning"]] == pytest.approx(60 / 86400)  # 1-minute step


def test_daily_intervals_agree_with_intervals_at(real: RealCollection, conn) -> None:
    decks = list_decks(conn)
    ids = deck_ids(decks, find_deck(decks, "Spanish"))
    [(day, replayed)] = list(daily_intervals(conn, ids, [real.day]))
    assert day == real.day
    assert replayed == intervals_at(conn, ids, real.day)


def test_first_review_date(real: RealCollection, conn) -> None:
    decks = list_decks(conn)
    ids = deck_ids(decks, find_deck(decks, "Spanish"))
    assert first_review_date(conn, ids) == real.day
