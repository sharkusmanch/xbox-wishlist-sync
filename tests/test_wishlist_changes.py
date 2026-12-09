import json
from datetime import timedelta

import pytest

from test_run import NOW, at, basic, feed_record, run_at, tag, write_feed
from wsync.run import Terminated
from wsync.state import load_state
from wsync.ta import IncompleteRead


def test_settled_wishlist_ignores_feed_order_price_and_deku_overrides(tmp_path):
    records = [feed_record("PA", "Alpha Quest"), feed_record("PB", "Beta Saga")]
    h = basic(tmp_path, dry_run=False, records=records, lists=("ta",))
    h.metered = True
    assert h.run() == 0
    assert set(h.ta.list) == {"101", "102"}
    reads = h.ta.wishlist_calls
    requests = load_state(h.cfg.state).ta_requests["total"]

    write_feed(tmp_path, [{**record, "price": 11.99} for record in reversed(records)])
    h.cfg.overrides.write_text(json.dumps({"PA": {"deku": "skip", "note": "Deku only"}}))
    assert h.run() == 0
    assert h.ta.wishlist_calls == reads
    assert load_state(h.cfg.state).ta_requests["total"] == requests


def test_due_miss_only_looks_up_that_title_until_there_is_a_change_to_apply(tmp_path):
    records = [feed_record("PA", "Alpha Quest"), feed_record("PT", "Nowhere Game"),
               feed_record("PY", "Delta Dawn", kind="estimated")]
    h = basic(tmp_path, dry_run=False, records=records, lists=("ta",))
    h.ta.list = {"101": "Alpha Quest"}
    assert h.run() == 0
    assert h.ta.wishlist_calls == 1

    assert run_at(h, at(3, 2)) == (["Nowhere Game"], [])
    assert h.ta.wishlist_calls == 1 and h.ta.writes == []
    h.ta.pages["nowhere"] = tag("nowhere", 301, "Nowhere Game")
    assert run_at(h, at(4, 2)) == (["Nowhere Game"], ["nowhere"])
    assert h.ta.writes == [("add", "301")]
    assert h.ta.wishlist_calls == 3  # live comparison and post-write verification


def test_source_edit_checks_live_list_before_writing_and_retries_an_incomplete_read(tmp_path):
    records = [feed_record("PA", "Alpha Quest")]
    h = basic(tmp_path, dry_run=False, records=records, lists=("ta",))
    h.ta.list = {"101": "Alpha Quest"}
    assert h.run() == 0
    # The new Xbox game was already added directly on TA.
    h.ta.list["102"] = "Beta Saga"
    write_feed(tmp_path, records + [feed_record("PB", "Beta Saga")])
    h.ta.fail_read = IncompleteRead("only part of the list")
    assert h.run() == 1 and h.ta.writes == []
    h.ta.fail_read = None
    assert h.run() == 0
    assert h.ta.writes == [] and h.ta.wishlist_calls == 3
    assert h.run() == 0 and h.ta.wishlist_calls == 3


def test_interrupted_write_with_reverted_source_recovers_from_remote(tmp_path):
    records = [feed_record("PA", "Alpha Quest")]
    h = basic(tmp_path, dry_run=False, records=records, lists=("ta",))
    h.ta.list = {"101": "Alpha Quest"}
    assert h.run() == 0
    write_feed(tmp_path, records + [feed_record("PB", "Beta Saga")])
    add = h.ta.add

    def interrupted(*args):
        # A hard stop could occur as soon as TA receives the write.
        assert not load_state(h.cfg.state).ta_wishlist
        add(*args)
        raise Terminated()

    h.ta.add = interrupted
    assert h.run() == 1
    assert set(h.ta.list) == {"101", "102"}
    h.ta.add = add
    write_feed(tmp_path, records)
    assert h.run() == 0
    assert h.ta.writes == [("add", "102"), ("remove", "102")]


@pytest.mark.parametrize("invalidate", ["account", "damaged rows"])
def test_only_a_complete_snapshot_for_the_same_account_can_establish_a_no_op(tmp_path, invalidate):
    h = basic(tmp_path, dry_run=False, lists=("ta",))
    h.ta.list = {"101": "Alpha Quest", "102": "Beta Saga"}
    assert h.run() == 0 and h.ta.wishlist_calls == 1
    if invalidate == "account":
        h.cfg.ta_gamertag = "Another Gamer"
    else:
        raw = json.loads(h.cfg.state.read_text())
        raw["ta_wishlist"]["rows"]["102"] = None
        h.cfg.state.write_text(json.dumps(raw))
    h.ta.fail_read = IncompleteRead("page missing")
    assert h.run() == 1 and h.ta.wishlist_calls == 2 and h.ta.writes == []


@pytest.mark.parametrize("override", [{"ta_dlc": 55}, {"ta": "alpha-quest"}])
def test_settled_dlc_override_does_not_repeat_parent_or_pack_lookups(tmp_path, override):
    records = [feed_record("PD", "Alpha Quest - Lost Isles", product_kind="durable")]
    h = basic(tmp_path, dry_run=False, records=records, overrides={"PD": override}, lists=("ta",))
    h.metered = True
    h.ta.dlcs = {"alpha-quest": [("Lost Isles", 55)]}
    assert h.run() == 0
    assert set(h.ta.list) == {"101:55"}
    requests = load_state(h.cfg.state).ta_requests["total"]
    h.now = NOW + timedelta(hours=4)
    assert h.run() == 0
    assert load_state(h.cfg.state).ta_requests["total"] == requests


def test_changed_exact_dlc_edition_resolves_the_new_pack(tmp_path):
    def pack(title):
        return feed_record("PD", "Alpha Quest - " + title, product_kind="durable")

    h = basic(tmp_path, dry_run=False, records=[pack("Lost Isles Deluxe Edition")],
              overrides={"PD": {"ta": "alpha-quest"}}, lists=("ta",))
    h.ta.dlcs = {"alpha-quest": [("Lost Isles Deluxe Edition", 55), ("Lost Isles", 56)]}
    assert h.run() == 0 and set(h.ta.list) == {"101:55"}
    write_feed(tmp_path, [pack("Lost Isles")])
    assert h.run() == 0 and set(h.ta.list) == {"101:56"}


def test_legacy_automatic_match_is_upgraded_without_a_new_lookup(tmp_path):
    h = basic(tmp_path, dry_run=False, lists=("ta",))
    assert h.run() == 0
    data = json.loads(h.cfg.state.read_text())
    data["mapping"]["PA"]["ta_key"] = "alpha quest"
    h.cfg.state.write_text(json.dumps(data))
    assert run_at(h, NOW + timedelta(hours=4)) == ([], [])
    assert load_state(h.cfg.state).mapping["PA"]["ta_key"] == ["alpha quest", "released", "game", None]


def test_new_xbox_removal_rechecks_a_collision_that_previously_held_removals(tmp_path):
    alpha, beta, old, missing = (feed_record("PA", "Alpha Quest"), feed_record("PB", "Beta Saga"),
                                 feed_record("PO", "Old Game"), feed_record("PZ", "Zeta Unseen", kind="unannounced"))
    h = basic(tmp_path, dry_run=False, lists=("ta",), records=[alpha, beta, old, missing])
    h.ta.list = {"101": "Alpha Quest", "102": "Beta Saga", "999": "Old Game", "888": "Zeta Unseen Prologue"}
    assert h.run() == 0 and h.ta.wishlist_calls == 1 and not h.ta.writes
    assert h.run() == 0 and h.ta.wishlist_calls == 1
    del h.ta.list["888"]
    write_feed(tmp_path, [alpha, old, missing])
    assert h.run() == 0 and h.ta.writes == [("remove", "102")]
    assert h.ta.wishlist_calls == 3
    assert h.run() == 0 and h.ta.wishlist_calls == 3


# --------------------------------------------------------------------------- the cached TA wishlist's age (B4)

def _settled(tmp_path):
    records = [feed_record("PA", "Alpha Quest"), feed_record("PB", "Beta Saga")]
    h = basic(tmp_path, dry_run=False, records=records, lists=("ta",))
    h.metered = True
    assert h.run() == 0 and set(h.ta.list) == {"101", "102"}
    return h


def test_a_snapshot_younger_than_the_limit_makes_no_ta_request(tmp_path):
    h = _settled(tmp_path)
    reads = h.ta.wishlist_calls
    h.ta.list["777"] = "Stray Game"  # changed on TrueAchievements itself
    h.now = NOW + timedelta(days=6, hours=23)
    assert h.run() == 0
    assert h.ta.wishlist_calls == reads and load_state(h.cfg.state).ta_requests["total"] == 0  # (a new UTC day)
    assert "777" in h.ta.list


def test_an_old_snapshot_is_read_live_once_and_a_change_made_on_ta_is_repaired(tmp_path):
    h = _settled(tmp_path)
    reads = h.ta.wishlist_calls
    h.ta.list["777"] = "Stray Game"
    h.now = NOW + timedelta(days=7, hours=1)
    assert h.run() == 0
    assert ("remove", "777") in h.ta.writes and "777" not in h.ta.list
    assert h.ta.wishlist_calls == reads + 2  # the forced read and the post-write verification
    snapshot = load_state(h.cfg.state).ta_wishlist
    assert snapshot["read"] == h.now.isoformat()
    h.now += timedelta(days=1)
    assert h.run() == 0 and h.ta.wishlist_calls == reads + 2


@pytest.mark.parametrize("stamp", [None, "not a time", "future"])
def test_a_snapshot_without_a_usable_read_time_is_read_live(tmp_path, stamp):
    h = _settled(tmp_path)
    reads = h.ta.wishlist_calls
    raw = json.loads(h.cfg.state.read_text())
    if stamp is None:
        raw["ta_wishlist"].pop("read")
    else:
        raw["ta_wishlist"]["read"] = (NOW + timedelta(days=2)).isoformat() if stamp == "future" else stamp
    h.cfg.state.write_text(json.dumps(raw))
    h.now = NOW + timedelta(hours=4)
    assert h.run() == 0 and h.ta.wishlist_calls == reads + 1


def test_a_failed_forced_read_keeps_the_snapshot_and_fails_the_run(tmp_path):
    from wsync.ta import Unreachable

    h = _settled(tmp_path)
    before = load_state(h.cfg.state).ta_wishlist
    writes = list(h.ta.writes)
    h.ta.fail_read = Unreachable("Cloudflare challenge (HTTP 403)")
    h.now = NOW + timedelta(days=8)
    assert h.run() == 1 and h.ta.writes == writes
    assert load_state(h.cfg.state).ta_wishlist == before and before.get("read") == NOW.isoformat()


def test_an_old_snapshot_waits_for_room_in_the_ta_request_budget(tmp_path):
    h = _settled(tmp_path)
    before, reads, writes = load_state(h.cfg.state).ta_wishlist, h.ta.wishlist_calls, list(h.ta.writes)
    h.cfg.ta_budget_wishlist = 0
    h.now = NOW + timedelta(days=8)
    assert h.run() == 0
    assert h.ta.wishlist_calls == reads and h.ta.writes == writes
    assert load_state(h.cfg.state).ta_wishlist == before


def test_ta_wishlist_max_age_setting():
    from wsync.run import ConfigError, config_from

    assert config_from([], {}).ta_wishlist_max_age == timedelta(days=7)
    assert config_from([], {"WSYNC_TA_WISHLIST_MAX_AGE_DAYS": "2.5"}).ta_wishlist_max_age == timedelta(days=2.5)
    for bad in ("-1", "a week"):
        with pytest.raises(ConfigError):
            config_from([], {"WSYNC_TA_WISHLIST_MAX_AGE_DAYS": bad})
