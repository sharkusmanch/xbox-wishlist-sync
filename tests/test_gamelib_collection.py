import pytest

from test_collection_step import GAMES, live, owns
from wsync.gamelib_collection import read_collection
from wsync.run import config_from


def copy(game_id, title, platforms=("xbox-one",), fmt="digital", ta_id=None):
    return {"game_id": game_id, "title": title, "platforms": list(platforms), "format": fmt,
            "released": None, "ta_id": ta_id}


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


def harness(tmp_path, rows, overrides=None):
    h = live(tmp_path, GAMES, [], overrides=overrides, collection_source="game-library",
             game_library_read_token="test-read", game_library_url="http://library/")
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
