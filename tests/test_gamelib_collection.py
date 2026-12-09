import pytest

from test_collection_step import GAMES, cache, live, owns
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
    (row,) = read_collection(Export([original, upgraded]), "http://library", "test-read")
    assert row.legacy_ids == (34,)
    assert row.released is None and [(c.platform, c.media) for c in row.licensed] == [("xbox-series-x-s", "Digital")]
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
