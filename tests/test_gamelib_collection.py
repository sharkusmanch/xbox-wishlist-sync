import hashlib
import json
import logging
import re
from datetime import timedelta

import pytest

from test_collection_step import GAMES, cache, live, only_collection, owns, unconfirmed
from test_run import NOW
from wsync.deku import DekuNetworkError, OwnedDetail
from wsync.gamelib_collection import read_collection
from wsync.run import config_from


ABSENT = object()


def copy(game_id, title, platforms=("xbox-one",), fmt="digital", ta_id=None, released=None, release_year=ABSENT):
    row = {"game_id": game_id, "title": title, "platforms": list(platforms), "format": fmt,
           "released": released, "ta_id": ta_id}
    if release_year is not ABSENT:
        row["release_year"] = release_year
    return row


class Export:
    def __init__(self, rows, status=200):
        self.status = status
        self.payload = {"count": len(rows), "rows": rows}
        self.calls = 0

    def request(self, method, url, *, headers):
        assert (method, url) == ("GET", "http://library/v1/collection/xbox")
        assert headers == {"Authorization": "Bearer test-read"}
        self.calls += 1
        return self.status, self.payload


def harness(tmp_path, rows, overrides=None, **cfg):
    h = live(tmp_path, GAMES, [], overrides=overrides, collection_source="game-library",
             game_library_read_token="test-read", game_library_url="http://library/", **cfg)
    h.gamelib = Export(rows)
    return h


def test_console_generations_never_substituted_and_format_follows_the_copy(tmp_path):
    h = harness(tmp_path, [copy(7, "Alpha Quest", ("xbox-one",), "disc"),
                           copy(9, "Beta Saga", ("xbox-series",)),
                           copy(10, "Gamma Tale", ("xbox-one",), "disc"),
                           copy(10, "Gamma Tale", ("xbox-series",), "digital")])
    assert h.run() == 0 and h.gamelib.calls == 1
    assert "ta" not in h.made
    assert sorted(owns(h)) == [("own", "alpha-quest", "physical", "xbox_one"),
                               ("own", "gamma-tale", "digital", "xbox_series")]


def test_same_title_multiple_library_ids_wait_for_explicit_override(tmp_path):
    h = harness(tmp_path, [copy(1, "Alpha Quest"), copy(2, "ALPHA QUEST")])
    assert h.run() == 0 and not owns(h)
    h.cfg.overrides.write_text('{"collection":{"game:1":{"deku":"alpha-quest"}}}')
    assert h.run() == 0 and owns(h) == [("own", "alpha-quest", "digital", "xbox_one")]


def test_old_ta_skip_applies_to_new_cache_key_without_runtime_ta_read(tmp_path):
    h = harness(tmp_path, [copy(1, "Alpha Quest", ta_id=412)], {"collection": {"412": {"deku": "skip"}}})
    assert h.run() == 0 and not owns(h)
    assert "ta" not in h.made and not h.ta.calls


@pytest.mark.parametrize("mode", ["unready", "malformed count", "truncated", "no read token"])
def test_game_library_failures_never_fall_back_or_add(tmp_path, mode):
    h = harness(tmp_path, [copy(1, "Alpha Quest")])
    if mode == "unready":
        h.gamelib.status = 503
    if mode == "malformed count":
        h.gamelib.payload["count"] = True
    if mode == "truncated":
        h.gamelib.payload["rows"].append({})
        h.gamelib.payload["count"] += 1
    if mode == "no read token":
        h.cfg.game_library_read_token = None
    assert h.run() == 1 and not owns(h)
    assert "deku" not in h.made and "ta" not in h.made


def test_empty_ready_snapshot_stays_empty(tmp_path):
    h = harness(tmp_path, [])
    assert h.run() == 0 and not h.ta.calls and not owns(h)


def test_game_library_edition_requires_exact_item(tmp_path):
    h = harness(tmp_path, [copy(1, "Alpha Quest Definitive Edition")])
    assert h.run() == 0 and not owns(h)


def test_game_library_env_and_secret():
    cfg = config_from(["--only", "collection"], {"COLLECTION_SOURCE": "game-library",
                      "GAME_LIBRARY_READ_TOKEN": "test-read"})
    assert cfg.collection_source == "game-library" and "test-read" in cfg.secrets()
    assert "TA_PASSWORD" not in cfg.missing()
    assert "test-read" not in repr(cfg)


def test_invalid_platform_in_snapshot():
    with pytest.raises(ValueError):
        read_collection(Export([copy(8, "Alpha Quest", ("windows",))]), "http://library/", "test-read")


def test_generations_and_editions_do_not_share_ta_overrides_or_dates():
    upgraded = copy(8, "Alpha Quest Series Edition", ("xbox-series",), ta_id=34)
    original = copy(8, "Alpha Quest", ("xbox-one",), ta_id=12)
    original["released"] = "2018-01-01"
    # Two products of one game, a row each (B3): the edition's row is the old single row, the base game has its own.
    base, row = read_collection(Export([original, upgraded]), "http://library", "test-read")
    assert (row.title, row.legacy_ids) == ("Alpha Quest Series Edition", (34,))
    assert row.released is None and [(c.platform, c.media) for c in row.licensed] == [("xbox-series-x-s", "Digital")]
    assert (base.title, base.legacy_ids, base.released) == ("Alpha Quest", (12,), "2018-01-01")
    assert [(c.platform, c.media) for c in base.licensed] == [("xbox-one", "Digital")]
    upgraded["title"] = original["title"]
    (row,) = read_collection(Export([original, upgraded]), "http://library", "test-read")
    assert row.legacy_ids == (34,) and row.released is None


def test_legacy_slug_cannot_grant_another_generation(tmp_path):
    h = harness(tmp_path, [copy(1, "Beta Saga", ("xbox-series",), ta_id=11),
                           copy(1, "Beta Saga", ("xbox-one",), ta_id=12)],
                {"collection":{"11":{"deku":"beta-saga"}}})
    assert h.run() == 0 and not owns(h)


def test_ambiguous_legacy_id_is_not_used_for_overrides():
    rows = read_collection(Export([copy(8, "Alpha", ta_id=1), copy(9, "Beta", ta_id=1)]),
                           "http://library", "test-read")
    assert all(not row.legacy_ids for row in rows)


def test_legacy_skip_excludes_the_alternate_generation(tmp_path):
    rows = [copy(7, "Alpha Quest", ta_id=13), copy(7, "Alpha Quest", ("xbox-series",), ta_id=14)]
    h = harness(tmp_path, rows, {"collection": {"13": {"deku": "skip"}}})
    h.deku.games["alpha-quest"] = ("Alpha Quest", {"xbox_one"}, "2015-08-01")
    assert h.run() == 0 and not owns(h)


def test_legacy_found_cache_cannot_select_between_current_candidates(tmp_path):
    from wsync.state import State, save_state

    h = harness(tmp_path, [copy(7, "Alpha Quest", ta_id=13)])
    state = State()
    state.collection["13"] = {"title": "Alpha Quest", "slug": "alpha-quest", "status": "found",
                              "checked": "2026-11-01T00:00:00+00:00"}
    save_state(h.cfg.state, state)
    h.deku.games["remake"] = ("Alpha Quest", {"xbox_one"}, "2026-11-01")
    assert h.run() == 0 and not owns(h)


@pytest.mark.parametrize("platforms", [[("xbox-one",)], [("xbox-series",), ("xbox-one",)]])
def test_conflicting_release_date_excludes_the_offered_generation(tmp_path, platforms):
    rows = [copy(7, "Alpha Quest", platform) for platform in platforms]
    rows[-1]["released"] = "2015-08-01"
    h = harness(tmp_path, rows)
    h.deku.games["alpha-quest"] = ("Alpha Quest", {"xbox_one"}, "2023-08-01")
    assert h.run() == 0 and not owns(h)


# --------------------------------------------------------------------------- release-date check (B1)

def test_a_dated_copy_that_contradicts_deku_rejects_every_generation(tmp_path):
    # The undated Series copy used to be accepted after the dated One copy failed the check.
    h = harness(tmp_path, [copy(7, "Alpha Quest", ("xbox-series",)),
                           copy(7, "Alpha Quest", ("xbox-one",), released="2015-08-01")])
    h.deku.games["alpha-quest"] = ("Alpha Quest", {"xbox_series", "xbox_one"}, "2023-08-01")
    assert h.run() == 0 and not owns(h)
    entry = cache(h)["-7"]
    assert entry["status"] == "none"
    assert "2015-08-01" in entry["reason"] and "2023-08-01" in entry["reason"]


def test_undated_series_copy_with_an_agreeing_dated_one_copy_is_added(tmp_path):
    # Persona 3 Reload shape: the One copy's date confirms the item; the Series licence is chosen as before.
    h = harness(tmp_path, [copy(7, "Alpha Quest", ("xbox-series",)),
                           copy(7, "Alpha Quest", ("xbox-one",), released="2024-02-02")])
    h.deku.games["alpha-quest"] = ("Alpha Quest", {"xbox_series", "xbox_one"}, "2024-02-10")
    assert h.run() == 0 and owns(h) == [("own", "alpha-quest", "digital", "xbox_series")]


@pytest.mark.parametrize("deku_date, added", [("2019-03-01", True), ("2020-06-01", True), ("2023-01-01", False),
                                              ("2010-01-01", False), (None, True)])
def test_undated_game_is_checked_against_the_release_year(tmp_path, deku_date, added):
    h = harness(tmp_path, [copy(7, "Alpha Quest", ("xbox-series",), release_year=2019)])
    h.deku.games["alpha-quest"] = ("Alpha Quest", {"xbox_series"}, deku_date)
    assert h.run() == 0
    assert owns(h) == ([("own", "alpha-quest", "digital", "xbox_series")] if added else [])
    if not added:
        entry = cache(h)["-7"]
        assert entry["status"] == "none" and "2019" in entry["reason"] and deku_date in entry["reason"]


@pytest.mark.parametrize("release_year", [ABSENT, None])
def test_without_a_release_year_an_undated_game_keeps_todays_result(tmp_path, release_year):
    h = harness(tmp_path, [copy(7, "Alpha Quest", ("xbox-series",), release_year=release_year)])
    h.deku.games["alpha-quest"] = ("Alpha Quest", {"xbox_series"}, "2010-01-01")
    assert h.run() == 0 and owns(h) == [("own", "alpha-quest", "digital", "xbox_series")]


@pytest.mark.parametrize("released, release_year", [("2026-12-10", 2026), (None, 2026), (None, ABSENT)])
def test_a_paid_unreleased_game_is_still_added(tmp_path, released, release_year):
    # Owner decision 2026-12-08: preorders belong in the Deku collection (no future-date guard).
    h = harness(tmp_path, [copy(7, "Alpha Quest", ("xbox-series",), released=released, release_year=release_year)])
    h.deku.games["alpha-quest"] = ("Alpha Quest", {"xbox_series"}, "2026-12-10")
    assert h.run() == 0 and owns(h) == [("own", "alpha-quest", "digital", "xbox_series")]


@pytest.mark.parametrize("rows", [
    [copy(7, "Alpha Quest", ("xbox-series",)), copy(7, "Alpha Quest", ("xbox-series",), released="2015-08-01")],
    [copy(7, "Alpha Quest", ("xbox-series",), release_year=2010)],
])
def test_an_override_still_forces_the_add(tmp_path, rows):
    h = harness(tmp_path, rows, {"collection": {"game:7": {"deku": "alpha-quest"}}})
    h.deku.games["alpha-quest"] = ("Alpha Quest", {"xbox_series"}, "2023-08-01")
    assert h.run() == 0 and owns(h) == [("own", "alpha-quest", "digital", "xbox_series")]


def test_release_year_is_carried_per_game():
    rows = read_collection(Export([copy(7, "Alpha", release_year=2019), copy(8, "Beta", release_year=None),
                                   copy(9, "Gamma")]), "http://library", "test-read")
    assert [r.release_year for r in rows] == [2019, None, None]


@pytest.mark.parametrize("bad", ["2019", 2019.0, True, 0, 1800, 3000, [2019]])
def test_malformed_release_year_fails_the_read(bad):
    with pytest.raises(ValueError):
        read_collection(Export([copy(7, "Alpha", release_year=bad)]), "http://library", "test-read")


def test_conflicting_release_years_for_one_game_fail_the_read():
    with pytest.raises(ValueError):
        read_collection(Export([copy(7, "Alpha", release_year=2019),
                                copy(7, "Alpha", ("xbox-series",), release_year=2020)]), "http://library", "test-read")


# --------------------------------------------------------------------------- platform-suffixed titles (B5)

@pytest.mark.parametrize("title, platform, generation", [
    ("Tales of Arise (Xbox Series X|S)", "xbox-series", "xbox_series"),
    ("The Quarry for Xbox Series X|S", "xbox-series", "xbox_series"),
    ("Mafia III for XBOX One", "xbox-one", "xbox_one"),
])
def test_a_trailing_platform_phrase_is_ignored_when_comparing_titles(tmp_path, title, platform, generation):
    name = title.split(" (")[0].split(" for ")[0]
    slug = name.lower().replace(" ", "-")
    h = harness(tmp_path, [copy(7, title, (platform,))])
    # The item offers both generations: the licence, not the title's platform phrase, decides.
    h.deku.games[slug] = (name, {"xbox_series", "xbox_one"})
    assert h.run() == 0 and owns(h) == [("own", slug, "digital", generation)]
    assert h.deku.searches == [name]


def test_the_platform_phrase_never_picks_the_generation(tmp_path):
    h = harness(tmp_path, [copy(7, "Tales of Arise (Xbox Series X|S)", ("xbox-one",))])
    h.deku.games["tales-of-arise"] = ("Tales of Arise", {"xbox_series"})
    assert h.run() == 0 and not owns(h)


@pytest.mark.parametrize("title", ["Alpha Quest One", "Alpha Quest for One"])
def test_one_at_the_end_of_a_name_is_part_of_the_name(tmp_path, title):
    h = harness(tmp_path, [copy(7, title, ("xbox-one",))])
    h.deku.games["alpha-quest"] = ("Alpha Quest", {"xbox_one"})
    assert h.run() == 0 and not owns(h)


def test_titles_without_a_platform_phrase_are_searched_as_they_are(tmp_path):
    h = harness(tmp_path, [copy(7, "Alpha & Omega", ("xbox-one",))])
    h.deku.games["alpha-and-omega"] = ("Alpha & Omega", {"xbox_one"})
    assert h.run() == 0 and owns(h) == [("own", "alpha-and-omega", "digital", "xbox_one")]
    assert h.deku.searches == ["Alpha & Omega"]


# --------------------------------------------------------------------------- fix round 1

def _split(series_title="Alpha Quest (Xbox Series X|S)", one_title="Alpha Quest", released="2015-08-01", **kw):
    """One game: a dated One copy and an undated Series copy whose titles differ (the row takes the Series title)."""
    return [copy(7, one_title, ("xbox-one",), released=released, **kw), copy(7, series_title, ("xbox-series",), **kw)]


@pytest.mark.parametrize("year", [ABSENT, 2023])
def test_a_dated_copy_under_another_title_still_rejects_the_item(tmp_path, year):
    h = harness(tmp_path, _split(release_year=year))
    h.deku.games["alpha-quest"] = ("Alpha Quest", {"xbox_series", "xbox_one"}, "2023-08-01")
    assert h.run() == 0 and not owns(h)
    assert "2015-08-01" in cache(h)["-7"]["reason"]


@pytest.mark.parametrize("deku_date", ["2015-08-10", None])
def test_a_suffixed_row_whose_dated_sibling_agrees_or_deku_has_no_date_is_added(tmp_path, deku_date):
    h = harness(tmp_path, _split())
    h.deku.games["alpha-quest"] = ("Alpha Quest", {"xbox_series", "xbox_one"}, deku_date)
    assert h.run() == 0 and owns(h) == [("own", "alpha-quest", "digital", "xbox_series")]


@pytest.mark.parametrize("deku_date, added", [("2023-08-01", False), ("2021-10-07", True)])
def test_differently_spelled_titles_of_one_game_share_their_dates(tmp_path, deku_date, added):
    h = harness(tmp_path, _split("FARCRY 6", "Far Cry® 6", "2021-10-07"))
    h.deku.games["farcry-6"] = ("FARCRY 6", {"xbox_series", "xbox_one"}, deku_date)
    assert h.run() == 0
    assert owns(h) == ([("own", "farcry-6", "digital", "xbox_series")] if added else [])


@pytest.mark.parametrize("rows", [
    # two copies with their own dates
    [copy(7, "Alpha Quest", ("xbox-one",), released="2015-08-01"),
     copy(7, "Alpha Quest", ("xbox-series",), released="2020-11-10")],
    # one copy with two dates (ambiguous, never chosen) beside an undated copy
    [copy(7, "Alpha Quest", ("xbox-one",), released="2015-08-01"),
     copy(7, "Alpha Quest", ("xbox-one",), released="2020-11-10"),
     copy(7, "Alpha Quest", ("xbox-series",))],
])
@pytest.mark.parametrize("deku_date, added", [("2020-11-12", True), ("2015-07-20", True), ("2018-01-01", False),
                                              (None, True)])
def test_several_dates_on_one_game_need_deku_to_agree_with_one(tmp_path, rows, deku_date, added):
    h = harness(tmp_path, rows)
    h.deku.games["alpha-quest"] = ("Alpha Quest", {"xbox_series"}, deku_date)
    assert h.run() == 0
    assert owns(h) == ([("own", "alpha-quest", "digital", "xbox_series")] if added else [])


def test_an_override_wins_over_several_disagreeing_dates(tmp_path):
    rows = [copy(7, "Alpha Quest", ("xbox-one",), released="2015-08-01"),
            copy(7, "Alpha Quest", ("xbox-series",), released="2020-11-10")]
    h = harness(tmp_path, rows, {"collection": {"game:7": {"deku": "alpha-quest"}}})
    h.deku.games["alpha-quest"] = ("Alpha Quest", {"xbox_series"}, "2018-01-01")
    assert h.run() == 0 and owns(h) == [("own", "alpha-quest", "digital", "xbox_series")]


def test_two_games_with_equal_titles_once_the_platform_phrase_is_dropped_need_a_slug(tmp_path):
    rows = [copy(1, "Alpha Quest", ("xbox-one",)), copy(2, "Alpha Quest (Xbox Series X|S)", ("xbox-series",))]
    h = harness(tmp_path, rows)
    h.deku.games["alpha-quest"] = ("Alpha Quest", {"xbox_series", "xbox_one"})
    assert h.run() == 0 and not owns(h)
    h.cfg.overrides.write_text('{"collection":{"game:1":{"deku":"alpha-quest"}}}')
    assert h.run() == 0 and owns(h) == [("own", "alpha-quest", "digital", "xbox_one")]


def test_the_search_keeps_the_store_spelling_without_the_platform_phrase(tmp_path):
    h = harness(tmp_path, [copy(7, "Alpha & Omega™ (Xbox Series X|S)", ("xbox-series",))])
    h.deku.games["alpha-and-omega"] = ("Alpha & Omega", {"xbox_series"})
    assert h.run() == 0 and owns(h) == [("own", "alpha-and-omega", "digital", "xbox_series")]
    assert h.deku.searches == ["Alpha & Omega"]


@pytest.mark.parametrize("deku_date, added", [("2010-05-01", True), ("2021-05-01", False)])
def test_xbox_360_library_rows_keep_their_own_check(tmp_path, deku_date, added):
    h = harness(tmp_path, [copy(7, "Alpha Quest (Xbox 360)", ("xbox-360",), released="2010-05-01")],
                collection_360_dry_run=False)
    h.deku.games["alpha-quest"] = ("Alpha Quest", {"xbox_one"}, deku_date)
    assert h.run() == 0
    assert owns(h) == ([("own", "alpha-quest", "digital", "xbox_one")] if added else [])


@pytest.mark.parametrize("bad", ["inf", "-inf", "nan", "1e10", "36501"])
def test_ta_wishlist_max_age_must_be_a_sane_number_of_days(bad):
    from wsync.run import ConfigError

    with pytest.raises(ConfigError):
        config_from([], {"WSYNC_TA_WISHLIST_MAX_AGE_DAYS": bad})


# --------------------------------------------------------------------------- follow-up: generation choice

@pytest.mark.parametrize("series_date, offered, want", [
    ("2023-08-01", {"xbox_series", "xbox_one"}, "xbox_one"),  # the copy whose own date agrees (as at 71aea6c)
    ("2023-08-01", {"xbox_series"}, "xbox_series"),  # only Series offered: accepted on the One copy's date
    (None, {"xbox_series", "xbox_one"}, "xbox_series"),  # an undated copy keeps its place first (as at 71aea6c)
])
def test_the_generation_prefers_a_copy_whose_own_date_does_not_disagree(tmp_path, series_date, offered, want):
    h = harness(tmp_path, [copy(7, "Alpha Quest", ("xbox-one",), released="2015-08-01"),
                           copy(7, "Alpha Quest", ("xbox-series",), released=series_date)])
    h.deku.games["alpha-quest"] = ("Alpha Quest", offered, "2015-08-10")
    assert h.run() == 0 and owns(h) == [("own", "alpha-quest", "digital", want)]


# --------------------------------------------------------------------------- one row per owned product (B3)

BASE, DELUXE, GOLD = "Alpha Quest", "Alpha Quest Deluxe Edition", "Alpha Quest Gold Edition"
# The owner's examples, as invented titles: a remaster and a Game of the Year edition are games of their own.
PAIRS = [("Mobster Saga II", "Mobster Saga II: Definitive Edition"),
         ("Cave Diver", "Cave Diver - Game of the Year Edition")]


def read(rows):
    return read_collection(Export(rows), "http://library", "test-read")


def keys(rows):
    return {row.title: row.ta_id for row in read(rows)}


def slug_of(title):
    return re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-")


def list_on_deku(h, *titles, offered=("xbox_series", "xbox_one"), released=None):
    for title in titles:
        h.deku.games[slug_of(title)] = (title, set(offered), released)


def product_id(game_id, product):
    digest = hashlib.sha256(f"{game_id}\n{product}".encode("utf-8")).digest()
    return -((1 + int.from_bytes(digest[:4], "big")) * 10**7 + game_id)


def test_a_base_game_and_its_edition_under_one_game_get_an_entry_each(tmp_path):
    h = harness(tmp_path, [copy(7, BASE, ("xbox-one",)), copy(7, DELUXE, ("xbox-series",))])
    list_on_deku(h, DELUXE)
    assert h.run() == 0
    assert sorted(owns(h)) == [("own", "alpha-quest", "digital", "xbox_one"),
                               ("own", "alpha-quest-deluxe-edition", "digital", "xbox_series")]
    h.deku.searches.clear()
    assert h.run() == 0 and len(owns(h)) == 2 and h.deku.searches == []  # a second run adds nothing


def test_an_edition_without_a_deku_item_of_its_own_is_not_found(tmp_path):
    rows = [copy(7, BASE, ("xbox-one",)), copy(7, DELUXE, ("xbox-series",))]
    key = str(keys(rows)[DELUXE])
    h = harness(tmp_path, rows)
    # Deku's search finds nothing for the edition's title: the case in which a TA row is searched again without its
    # edition words. (The fake's loose search would otherwise return the base game and hide such a second search.)
    h.deku.results[DELUXE] = []
    assert h.run() == 0 and owns(h) == [("own", "alpha-quest", "digital", "xbox_one")]
    assert cache(h)["-7"]["status"] == "added" and cache(h)["-7"]["title"] == BASE
    edition = cache(h)[key]
    assert (edition["status"], edition["slug"], edition["reason"]) == ("none", None, "not found")
    # One search per product, each on its own title: never the edition under the stripped (base) title.
    assert sorted(h.deku.searches) == [BASE, DELUXE]
    # The base's entry is in the Deku collection now. The edition is still not "already": it cools 7 days, then is
    # searched again under its own title.
    h.deku.searches.clear()
    assert h.run() == 0 and h.deku.searches == [] and cache(h)[key]["status"] == "none"
    h.now = NOW + timedelta(days=8)
    assert h.run() == 0 and h.deku.searches == [DELUXE]
    assert owns(h) == [("own", "alpha-quest", "digital", "xbox_one")]


@pytest.mark.parametrize("ids", [(7, 7), (7, 8)], ids=["one game_id", "separate game_ids"])
@pytest.mark.parametrize("base, edition", PAIRS)
def test_an_edition_in_the_deku_collection_never_counts_as_the_base_game(tmp_path, base, edition, ids):
    h = harness(tmp_path, [copy(ids[0], base, ("xbox-one",)), copy(ids[1], edition, ("xbox-series",))])
    list_on_deku(h, base, edition)
    h.deku.owned[slug_of(edition)] = [OwnedDetail("o1", "xbox_series", "digital")]  # only the edition's entry
    assert h.run() == 0 and owns(h) == [("own", slug_of(base), "digital", "xbox_one")]


@pytest.mark.parametrize("owned", [0, 1], ids=["base owned", "edition owned"])
@pytest.mark.parametrize("pair", PAIRS)
def test_only_the_owned_product_is_added_when_deku_lists_both(tmp_path, pair, owned):
    h = harness(tmp_path, [copy(7, pair[owned], ("xbox-one",))])
    list_on_deku(h, *pair)
    assert h.run() == 0 and owns(h) == [("own", slug_of(pair[owned]), "digital", "xbox_one")]


def test_spellings_of_one_product_are_one_row_and_never_trip_the_same_name_guard(tmp_path):
    rows = [copy(7, "Rook's Gambit", ("xbox-one",)),
            copy(7, "Rook\u2019s Gambit\u00ae", ("xbox-series",)),
            copy(7, "Rook's Gambit (Xbox One)", ("xbox-one",), "disc"),
            copy(7, "Rook's Gambit (Xbox Series X|S)", ("xbox-series",)),
            copy(7, "Rook's Gambit - Xbox Series X|S", ("xbox-series",))]
    (row,) = read(rows)
    assert (row.ta_id, row.game_id, row.title) == (-7, 7, "Rook's Gambit (Xbox Series X|S)")
    (row,) = read(rows[::-1])
    assert (row.ta_id, row.game_id, row.title) == (-7, 7, "Rook's Gambit (Xbox Series X|S)")
    h = harness(tmp_path, rows)
    list_on_deku(h, "Rook's Gambit")
    assert h.run() == 0 and owns(h) == [("own", "rook-s-gambit", "digital", "xbox_series")]


def test_no_two_rows_of_a_game_share_a_comparison_title():
    from wsync.collection import compare_title
    from wsync.match import norm

    got = read([copy(7, "Alpha Quest (Xbox 360)", ("xbox-360",)), copy(7, BASE, ("xbox-one",)),
                copy(7, "Alpha Quest for Xbox One", ("xbox-one",), "disc"),
                copy(7, "ALPHA QUEST\u2122 - Xbox Series X|S", ("xbox-series",)),
                copy(7, DELUXE, ("xbox-360",)), copy(7, "Alpha Quest Deluxe Edition (Xbox One)", ("xbox-one",)),
                copy(8, BASE, ("xbox-series",))])
    assert [(r.game_id, norm(compare_title(r))) for r in got] == [
        (7, "alpha quest"), (7, "alpha quest deluxe edition"), (8, "alpha quest")]
    assert [r.ta_id for r in got] == [-7, product_id(7, "alpha quest deluxe edition"), -8]


def test_spellings_that_normalise_differently_are_two_products(tmp_path):
    rows = [copy(7, "ALPHAQUEST 6", ("xbox-series",)), copy(7, "Alpha Quest\u00ae 6", ("xbox-one",))]
    assert keys(rows) == {"ALPHAQUEST 6": -7, "Alpha Quest\u00ae 6": product_id(7, "alpha quest 6")}
    h = harness(tmp_path, rows)
    list_on_deku(h, "Alpha Quest 6")
    assert h.run() == 0 and owns(h) == [("own", "alpha-quest-6", "digital", "xbox_one")]
    assert cache(h)["-7"]["status"] == "none"


def test_two_products_that_reach_one_deku_item_make_one_add(tmp_path):
    rows = [copy(7, BASE, ("xbox-one",)), copy(7, DELUXE, ("xbox-one",))]
    key = keys(rows)[DELUXE]
    h = harness(tmp_path, rows, {"collection": {f"game:{-key}": {"deku": "alpha-quest"}}})
    assert h.run() == 0 and owns(h) == [("own", "alpha-quest", "digital", "xbox_one")]
    entries = [cache(h)[k] for k in ("-7", str(key))]
    assert sorted(e["status"] for e in entries) == ["added", "matched"]
    assert {e["slug"] for e in entries} == {"alpha-quest"}


def test_the_primary_product_has_the_shortest_normalised_title():
    base = copy(7, BASE, ("xbox-one",), "disc")
    deluxe = copy(7, DELUXE, ("xbox-series",))  # on the newer platform: the old reader's only row
    want = {BASE: -7, DELUXE: product_id(7, "alpha quest deluxe edition")}
    assert keys([base, deluxe]) == keys([deluxe, base]) == want
    assert keys([copy(7, BASE, ("xbox-series",)), copy(7, DELUXE, ("xbox-one",), "disc")]) == want
    assert [(r.title, r.ta_id, r.game_id) for r in read([deluxe, base, copy(3, "Beta Saga")])] == [
        ("Beta Saga", -3, 3), (BASE, -7, 7), (DELUXE, want[DELUXE], 7)]
    # Equal lengths: the normalised title decides, whatever the platform or the order.
    red, blu = copy(7, "Alpha Quest Red", ("xbox-series",)), copy(7, "Alpha Quest Blu", ("xbox-one",))
    assert keys([red, blu])["Alpha Quest Blu"] == keys([blu, red])["Alpha Quest Blu"] == -7


def test_a_secondary_products_key_only_changes_with_its_own_primary_slot():
    two = keys([copy(7, GOLD), copy(7, DELUXE)])
    assert two == {GOLD: -7, DELUXE: product_id(7, "alpha quest deluxe edition")}
    three = keys([copy(7, BASE, ("xbox-series",)), copy(7, DELUXE), copy(7, GOLD)])
    # A third product took the primary slot: Gold lost it (new key), Deluxe keeps its key.
    assert three == {BASE: -7, DELUXE: two[DELUXE], GOLD: product_id(7, "alpha quest gold edition")}
    assert keys([copy(7, BASE), copy(7, GOLD)])[GOLD] == three[GOLD]  # Deluxe gone: Gold's key stays
    # The key is the product's, not a spelling's or a copy's: another spelling, platform or format keeps it.
    respelled = [copy(7, BASE), copy(7, "ALPHA QUEST\u00ae Deluxe Edition (Xbox One)", ("xbox-one",), "disc")]
    assert keys(respelled)["ALPHA QUEST\u00ae Deluxe Edition (Xbox One)"] == two[DELUXE]
    # Another game's product of the same name has another key, and every key says which game it belongs to.
    other = keys([copy(8, BASE), copy(8, DELUXE)])[DELUXE]
    assert other != two[DELUXE] and (-other % 10**7, -two[DELUXE] % 10**7) == (8, 7)
    assert -two[DELUXE] >= 10**7


def test_two_products_of_one_game_with_the_same_key_fail_the_read(monkeypatch):
    class Constant:
        def digest(self):
            return bytes(32)

    rows = [copy(7, BASE), copy(7, DELUXE), copy(7, GOLD)]
    assert len(read(rows)) == 3
    monkeypatch.setattr("wsync.gamelib_collection.sha256", lambda data: Constant())
    assert len(read(rows[:1])) == 1  # a game's only product: nothing to collide with
    for colliding in (rows, rows[:2]):  # every product has an id, the primary too
        with pytest.raises(ValueError):
            read(colliding)


def test_a_game_id_beyond_the_product_key_base_fails_the_read():
    assert [r.ta_id for r in read([copy(10**7 - 1, BASE)])] == [-(10**7 - 1)]
    with pytest.raises(ValueError):
        read([copy(10**7, BASE)])


def test_each_product_row_is_built_from_its_own_copies_and_carries_the_games_dates_and_year():
    rows = [copy(7, BASE, ("xbox-one",), "disc", ta_id=12, released="2018-01-01", release_year=2018),
            copy(7, BASE, ("xbox-series",), ta_id=13, release_year=2018),
            copy(7, DELUXE, ("xbox-series",), ta_id=34, released="2020-11-10", release_year=2018)]
    base, deluxe = read(rows)
    assert (base.title, base.platform, base.media, base.released, base.legacy_ids) == (
        BASE, "xbox-series-x-s", "Digital", None, (13,))
    assert [(c.platform, c.media, sorted(c.dates), c.legacy_ids) for c in base.licensed] == [
        ("xbox-series-x-s", "Digital", [], (13,)), ("xbox-one", "Disc", ["2018-01-01"], (12,))]
    assert (deluxe.title, deluxe.platform, deluxe.media, deluxe.released, deluxe.legacy_ids) == (
        DELUXE, "xbox-series-x-s", "Digital", "2020-11-10", (34,))
    assert [(c.platform, c.media, sorted(c.dates), c.legacy_ids) for c in deluxe.licensed] == [
        ("xbox-series-x-s", "Digital", ["2020-11-10"], (34,))]
    for row in (base, deluxe):
        assert row.release_year == 2018 and row.game_dates == {"2018-01-01", "2020-11-10"} and row.game_id == 7


def test_licences_are_not_merged_across_spellings_of_one_product(tmp_path):
    spelled = "Alpha Quest (Xbox Series X|S)"
    rows = [copy(7, BASE, ("xbox-one",), "disc", ta_id=12, released="2018-01-01"),
            copy(7, spelled, ("xbox-series",), ta_id=13)]
    (row,) = read(rows)  # one product, in two spellings: the row takes the Series copy's
    assert (row.title, row.platform, row.media, row.released, row.legacy_ids) == (
        spelled, "xbox-series-x-s", "Digital", None, (13,))
    # Only the generations carrying the row's exact title license it: the One copy's licence and TA id are left out.
    assert [(c.platform, c.media, sorted(c.dates), c.legacy_ids) for c in row.licensed] == [
        ("xbox-series-x-s", "Digital", [], (13,))]
    assert row.game_dates == {"2018-01-01"}  # (the game's dates still decide the release check)
    h = harness(tmp_path, rows)
    h.deku.games["alpha-quest"] = ("Alpha Quest", {"xbox_one"}, "2018-01-05")  # offers only the other spelling's
    assert h.run() == 0 and not owns(h)
    assert cache(h)["-7"]["reason"] == "alpha-quest has no eligible Xbox release"


def test_the_release_check_stays_game_level_for_an_edition_row(tmp_path):
    rows = [copy(7, BASE, ("xbox-one",), released="2015-08-01"), copy(7, DELUXE, ("xbox-series",))]
    h = harness(tmp_path, rows)
    list_on_deku(h, BASE, released="2015-08-10")
    list_on_deku(h, DELUXE, released="2023-08-01")  # agrees with no date of the game
    assert h.run() == 0 and owns(h) == [("own", "alpha-quest", "digital", "xbox_one")]
    entry = cache(h)[str(keys(rows)[DELUXE])]
    assert entry["status"] == "none"
    assert entry["reason"] == "Deku's Xbox release 2023-08-01 doesn't match the owned copies' 2015-08-01"


def test_the_review_shows_an_id_that_addresses_the_product_row(tmp_path):
    rows = [copy(7, BASE, ("xbox-one",)), copy(7, DELUXE, ("xbox-series",))]
    h = only_collection(tmp_path, GAMES, [], collection_source="game-library",
                        game_library_read_token="test-read", game_library_url="http://library/")
    h.gamelib = Export(rows)
    assert h.run() == 0
    body = h.reporter.collection_reviews[-1][0]
    assert f"- {DELUXE} (game:{-keys(rows)[DELUXE]})" in body and f"- {BASE} (`alpha-quest`, digital, xbox_one)" in body


# --------------------------------------------------------------------------- overrides and the cache, per product (B3)

def base_and_deluxe(tmp_path, overrides=None):
    """Game 7 owns the base game (the primary product, key -7) and its Deluxe Edition; both are Deku items."""
    h = harness(tmp_path, [copy(7, BASE, ("xbox-one",)), copy(7, DELUXE, ("xbox-series",))], overrides)
    list_on_deku(h, DELUXE)
    return h


BASE_ADD = ("own", "alpha-quest", "digital", "xbox_one")
DELUXE_ADD = ("own", "alpha-quest-deluxe-edition", "digital", "xbox_series")
# The Deluxe Edition row's own override id, as the review shows it.
DELUXE_ID = f"game:{-product_id(7, 'alpha quest deluxe edition')}"


def test_a_skip_on_the_game_skips_every_product_of_it(tmp_path):
    h = base_and_deluxe(tmp_path, {"collection": {"game:7": {"deku": "skip"}}})
    assert h.run() == 0 and not owns(h) and h.deku.searches == []
    # ... whatever a product's own override says
    h.cfg.overrides.write_text(json.dumps({"collection": {"game:7": {"deku": "skip"},
                                                          DELUXE_ID: {"deku": "alpha-quest-deluxe-edition"}}}))
    assert h.run() == 0 and not owns(h) and h.deku.searches == []
    # Without the game's skip, both products are added.
    h.cfg.overrides.write_text("{}")
    assert h.run() == 0 and sorted(owns(h)) == [BASE_ADD, DELUXE_ADD]


def test_a_skip_on_a_secondary_products_own_id_skips_only_that_product(tmp_path):
    h = base_and_deluxe(tmp_path, {"collection": {DELUXE_ID: {"deku": "skip"}}})
    assert h.run() == 0 and owns(h) == [BASE_ADD] and h.deku.searches == [BASE]


def test_a_slug_on_the_game_applies_to_the_primary_product_only(tmp_path):
    h = base_and_deluxe(tmp_path, {"collection": {"game:7": {"deku": "alpha-quest-remastered"}}})
    list_on_deku(h, "Alpha Quest Remastered")
    assert h.run() == 0
    assert sorted(owns(h)) == [DELUXE_ADD, ("own", "alpha-quest-remastered", "digital", "xbox_one")]
    assert h.deku.searches == [DELUXE]  # the edition is still looked up under its own title


def test_a_legacy_ta_skip_reaches_only_the_product_it_was_recorded_for(tmp_path):
    rows = [copy(7, BASE, ("xbox-one",), ta_id=12), copy(7, DELUXE, ("xbox-series",), ta_id=34)]
    h = harness(tmp_path, rows, {"collection": {"34": {"deku": "skip"}}})
    list_on_deku(h, DELUXE)
    assert h.run() == 0 and owns(h) == [BASE_ADD]


def seed(h, entry, unconfirmed=None):
    from wsync.state import State, save_state

    state = State()
    state.collection["-7"] = {"checked": NOW.isoformat(), **entry}
    state.collection_unconfirmed.update(unconfirmed or {})
    save_state(h.cfg.state, state)


@pytest.mark.parametrize("status", ["matched", "added", "found", "none"])
def test_a_cache_entry_recorded_for_another_product_does_not_stand_for_the_primary(tmp_path, status):
    # Recorded under the game's key while the edition was the game's only row; the base game is the primary now.
    h = base_and_deluxe(tmp_path)
    h.deku.owned["alpha-quest-deluxe-edition"] = [OwnedDetail("o1", "xbox_series", "digital")]
    seed(h, {"status": status, "slug": "alpha-quest-deluxe-edition", "title": DELUXE})
    assert h.run() == 0 and owns(h) == [BASE_ADD]
    entry = cache(h)["-7"]
    assert (entry["status"], entry["slug"], entry["title"]) == ("added", "alpha-quest", BASE)


@pytest.mark.parametrize("status", ["adding", "partial"])
def test_an_unsettled_add_recorded_for_another_product_still_guards_the_game(tmp_path, status):
    h = base_and_deluxe(tmp_path)
    seed(h, {"status": status, "slug": "alpha-quest-deluxe-edition", "title": DELUXE, "baseline": []},
         {"alpha-quest-deluxe-edition": {"since": NOW.isoformat(), "titles": [DELUXE], "baseline": []}})
    assert h.run() == 1 and not owns(h)  # a hand check, as for any unsettled add
    assert ("item", "alpha-quest-deluxe-edition") in h.deku.calls and BASE not in h.deku.searches
    assert cache(h)["-7"]["status"] == status
    # The hand check names the product whose add it was, not the product that holds the key now.
    assert f"check {DELUXE} (alpha-quest-deluxe-edition) on Deku Deals by hand" in " ".join(h.last_issues())


def test_a_guard_without_an_item_names_the_product_whose_add_it_was(tmp_path):
    # An unsettled entry with no slug is not one the step writes (a hand-edited or damaged state file): the game
    # is still guarded, and the hand check names the product on record, not the product that holds the key now.
    h = base_and_deluxe(tmp_path)
    seed(h, {"status": "adding", "title": DELUXE})
    assert h.run() == 1 and not owns(h) and BASE not in h.deku.searches
    issues = " ".join(h.last_issues())
    assert f"check {DELUXE} on Deku Deals by hand" in issues and f"check {BASE} on" not in issues


# --------------------------------------------------------------------------- review fixes (B3)

DELUXE_SLUG = "alpha-quest-deluxe-edition"


def test_an_unsettled_add_is_settled_on_the_product_that_started_it(tmp_path):
    # Run 1: only the edition is owned, so it is the game's primary product (key -7). Its add dies inside own().
    deluxe = copy(7, DELUXE, ("xbox-series",))
    h = harness(tmp_path, [deluxe])
    list_on_deku(h, DELUXE)
    h.deku.fail_own[DELUXE_SLUG] = DekuNetworkError("connection reset")
    assert h.run() == 0 and not owns(h)
    assert (cache(h)["-7"]["status"], cache(h)["-7"]["title"]) == ("adding", DELUXE)
    assert set(unconfirmed(h)) == {DELUXE_SLUG}
    # The create had gone through, but the entry is hidden from the share page. Then the base game is bought: it is
    # the primary product now and holds -7, with the edition's guard on it.
    h.deku.fail_own.clear()
    h.deku.owned[DELUXE_SLUG] = [OwnedDetail("o1", "xbox_series", "digital")]
    shared = h.deku.collection
    h.deku.collection = lambda: [e for e in shared() if e.slug != DELUXE_SLUG]
    h.gamelib = Export([copy(7, BASE, ("xbox-one",)), deluxe])
    # Run 2: the item page settles the guard. It was the edition's add and is recorded as the edition's.
    assert h.run() == 0 and not owns(h)
    settled = cache(h)["-7"]
    assert (settled["status"], settled["slug"], settled["title"]) == ("added", DELUXE_SLUG, DELUXE)
    assert unconfirmed(h) == {}
    # Run 3: the base game gets a lookup and an entry of its own; the edition is not added a second time.
    assert h.run() == 0 and owns(h) == [BASE_ADD]
    assert [c for c in h.deku.calls if c[0] == "own"] == [("own", DELUXE_SLUG), ("own", "alpha-quest")]
    assert (cache(h)["-7"]["status"], cache(h)["-7"]["slug"], cache(h)["-7"]["title"]) == ("added", "alpha-quest", BASE)
    assert h.run() == 0 and owns(h) == [BASE_ADD]  # and nothing more on a fourth run


def test_a_row_without_a_guard_settles_an_unconfirmed_item_under_the_title_that_started_the_add(tmp_path):
    from wsync.state import State, save_state

    # The edition's add on its item is unconfirmed (item-keyed guard only); the base game is sent to that item by
    # an override. The entry is on the item page, hidden from the share page.
    h = harness(tmp_path, [copy(7, BASE, ("xbox-one",))], {"collection": {"game:7": {"deku": DELUXE_SLUG}}})
    list_on_deku(h, DELUXE)
    h.deku.owned[DELUXE_SLUG] = [OwnedDetail("o1", "xbox_series", "digital")]
    h.deku.collection = lambda: []
    state = State()
    state.collection_unconfirmed[DELUXE_SLUG] = {"since": NOW.isoformat(), "titles": [DELUXE], "baseline": []}
    save_state(h.cfg.state, state)
    assert h.run() == 0 and not owns(h) and unconfirmed(h) == {}
    assert (cache(h)["-7"]["status"], cache(h)["-7"]["title"]) == ("added", DELUXE)
    # The base game's own outcome follows from its own lookup: the override's item already has an Xbox entry.
    assert h.run() == 0 and not owns(h)
    assert (cache(h)["-7"]["status"], cache(h)["-7"]["slug"], cache(h)["-7"]["title"]) == ("matched", DELUXE_SLUG, BASE)


# --------------------------------------------------------------------------- overrides follow the product (E8)

BASE_ID = f"game:{-product_id(7, 'alpha quest')}"  # the base game's own id; `game:7` is the game


def displayed_ids(tmp_path, rows):
    """title -> the override id the dry-run review shows for the row. Nothing is on Deku, so every row is unmatched."""
    tmp_path.mkdir()
    h = only_collection(tmp_path, {}, [], collection_source="game-library",
                        game_library_read_token="test-read", game_library_url="http://library/")
    h.gamelib = Export(rows)
    assert h.run() == 0
    return dict(re.findall(r"^- (.+) \((game:\d+)\)$", h.reporter.collection_reviews[-1][0], flags=re.M))


def test_every_row_carries_its_products_id():
    base, deluxe = read([copy(7, BASE, ("xbox-one",)), copy(7, DELUXE, ("xbox-series",))])
    assert (base.ta_id, base.product_id) == (-7, product_id(7, "alpha quest"))
    assert deluxe.ta_id == deluxe.product_id == product_id(7, "alpha quest deluxe edition")
    (alone,) = read([copy(7, DELUXE, ("xbox-series",))])  # the same product as the game's primary: same id
    assert (alone.ta_id, alone.product_id) == (-7, deluxe.product_id)


def test_the_displayed_id_is_the_products_own_and_addresses_its_row(tmp_path):
    rows = [copy(7, BASE, ("xbox-one",)), copy(7, DELUXE, ("xbox-series",))]
    shown = displayed_ids(tmp_path / "review", rows)
    assert shown == {BASE: BASE_ID, DELUXE: DELUXE_ID}  # never `game:7`, which is the slot, not the product
    assert DELUXE_ID == f"game:{-keys(rows)[DELUXE]}"  # a secondary's id is its cache key too
    # Fed back as overrides, each id reaches the row it was shown for.
    h = harness(tmp_path, rows, {"collection": {shown[BASE]: {"deku": "beta-saga"},
                                                shown[DELUXE]: {"deku": "gamma-tale"}}})
    assert h.run() == 0 and h.deku.searches == []
    assert sorted(owns(h)) == [("own", "beta-saga", "digital", "xbox_one"),
                               ("own", "gamma-tale", "digital", "xbox_series")]
    assert (cache(h)["-7"]["slug"], cache(h)[str(keys(rows)[DELUXE])]["slug"]) == ("beta-saga", "gamma-tale")


def test_a_skip_on_a_products_id_follows_it_into_the_primary_slot(tmp_path):
    h = base_and_deluxe(tmp_path, {"collection": {DELUXE_ID: {"deku": "skip"}}})
    assert h.run() == 0 and owns(h) == [BASE_ADD]
    # The base game leaves the export. The edition is the primary product now: its cache key is -7.
    alone = [copy(7, DELUXE, ("xbox-series",))]
    assert keys(alone) == {DELUXE: -7}
    h.gamelib = Export(alone)
    assert h.run() == 0 and owns(h) == [BASE_ADD] and DELUXE not in h.deku.searches  # still skipped: never added


def test_a_slug_on_a_products_displayed_id_stays_with_the_product(tmp_path):
    deluxe = copy(7, DELUXE, ("xbox-series",))
    shown = displayed_ids(tmp_path / "review", [deluxe])[DELUXE]  # the edition alone is the game's primary product
    h = harness(tmp_path, [deluxe], {"collection": {shown: {"deku": "alpha-quest-remastered"}}})
    list_on_deku(h, "Alpha Quest Remastered")
    remastered = ("own", "alpha-quest-remastered", "digital", "xbox_series")
    assert h.run() == 0 and owns(h) == [remastered]
    # The shorter-titled base game is bought and takes the primary slot. The slug stays with the edition; the base
    # game is looked up under its own title and added on its own item.
    h.gamelib = Export([copy(7, BASE, ("xbox-one",)), deluxe])
    h.deku.searches.clear()
    assert h.run() == 0 and owns(h) == [remastered, BASE_ADD] and h.deku.searches == [BASE]


def test_a_slug_on_the_game_is_the_current_primarys(tmp_path):
    # `game:<game_id>` is the game, not a product: its slug goes to whichever product is primary.
    deluxe = copy(7, DELUXE, ("xbox-series",))
    h = harness(tmp_path, [deluxe], {"collection": {"game:7": {"deku": "gamma-tale"}}})
    assert h.run() == 0 and owns(h) == [("own", "gamma-tale", "digital", "xbox_series")]
    (tmp_path / "b").mkdir()
    h = harness(tmp_path / "b", [copy(7, BASE, ("xbox-series",)), deluxe],
                {"collection": {"game:7": {"deku": "gamma-tale"}}})
    list_on_deku(h, DELUXE)
    assert h.run() == 0 and sorted(owns(h)) == [DELUXE_ADD, ("own", "gamma-tale", "digital", "xbox_series")]
    assert cache(h)["-7"]["title"] == BASE


def test_two_different_slugs_reaching_one_row_skip_it(tmp_path):
    # The conflict rule holds across a row's ids: the game's slug (it is the primary) against its product id's.
    h = base_and_deluxe(tmp_path, {"collection": {"game:7": {"deku": "beta-saga"}, BASE_ID: {"deku": "alpha-quest"}}})
    assert h.run() == 0 and owns(h) == [DELUXE_ADD]
    h.cfg.overrides.write_text(json.dumps({"collection": {"game:7": {"deku": "alpha-quest"},
                                                          BASE_ID: {"deku": "alpha-quest"}}}))
    assert h.run() == 0 and owns(h) == [DELUXE_ADD, BASE_ADD]  # the same slug twice is one slug


def test_an_unmatched_row_logs_the_id_to_override_it_with(tmp_path, caplog):
    caplog.set_level(logging.INFO)
    h = harness(tmp_path, [copy(7, BASE, ("xbox-one",)), copy(7, DELUXE, ("xbox-series",)),
                           copy(9, "Unknown Thing", ("xbox-one",))])
    assert h.run() == 0 and owns(h) == [BASE_ADD]
    lines = [r.getMessage() for r in caplog.records if r.getMessage().startswith("collection: ")]
    assert f"collection: {DELUXE} [xbox_series] -> no match: not found [override id {DELUXE_ID}]" in lines
    unknown = f"game:{-product_id(9, 'unknown thing')}"  # a primary too: its product's id, not `game:9`
    assert f"collection: Unknown Thing [xbox_one] -> no match: not found [override id {unknown}]" in lines
    assert f"collection: {BASE} [xbox_one] -> added (alpha-quest)" in lines
    assert sum("override id" in line for line in lines) == 2


def test_overrides_that_reach_no_row_are_listed(tmp_path, caplog):
    caplog.set_level(logging.INFO)
    rows = [copy(7, BASE, ("xbox-one",), ta_id=12), copy(7, DELUXE, ("xbox-series",))]
    reaching = {"game:7": {"deku": "alpha-quest"}, BASE_ID: {"deku": "alpha-quest"}, "12": {"deku": "alpha-quest"},
                DELUXE_ID: {"deku": "skip"}}
    h = harness(tmp_path, rows, {"collection": reaching})
    assert h.run() == 0 and owns(h) == [BASE_ADD]
    assert "reach no" not in caplog.text  # every key reaches a row: no line
    gone = f"game:{-product_id(7, 'alpha quest gold edition')}"  # a product no longer in the export
    h.cfg.overrides.write_text(json.dumps({"collection": {**reaching, "game:9": {"deku": "skip"},
                                                          "34": {"deku": "some-slug"}, gone: {"deku": "skip"}}}))
    caplog.clear()
    assert h.run() == 0 and owns(h) == [BASE_ADD]
    said = [r for r in caplog.records if "reach no" in r.getMessage()]
    assert [r.getMessage() for r in said] == [
        f"collection: `collection` overrides that reach no Game Library row: 34, game:9, {gone}"]
    assert said[0].levelno == logging.INFO


def test_a_ta_id_on_a_rows_other_generation_is_not_listed_as_unreached(tmp_path, caplog):
    # TA id 13 is on the One copy of a row whose first copy is the Series one. It is not one of the row's keys, but it
    # acts on the row (the One generation is not chosen: `test_legacy_skip_excludes_the_alternate_generation`), so the
    # run must not call it an override that reaches nothing.
    caplog.set_level(logging.INFO)
    rows = [copy(7, BASE, ta_id=13), copy(7, BASE, ("xbox-series",), ta_id=14)]
    h = harness(tmp_path, rows, {"collection": {"13": {"deku": "skip"}, "15": {"deku": "skip"}}})
    h.deku.games["alpha-quest"] = (BASE, {"xbox_one"}, "2015-08-01")
    assert h.run() == 0 and not owns(h)
    assert [r.getMessage() for r in caplog.records if "reach no" in r.getMessage()] == [
        "collection: `collection` overrides that reach no Game Library row: 15"]


def test_the_ta_source_lists_no_unreached_overrides(tmp_path, caplog):
    from test_collection_step import row

    caplog.set_level(logging.INFO)
    h = live(tmp_path, GAMES, [row(1, "Alpha Quest")], overrides={"collection": {"999": {"deku": "skip"}}})
    assert h.run() == 0 and "reach no" not in caplog.text
