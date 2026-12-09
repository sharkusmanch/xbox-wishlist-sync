"""Scheduled runs of the wishlist, Disc to Digital and Microsoft library steps together."""

from datetime import timedelta
from unittest.mock import Mock

from test_d2d import FakeFetch, FakeXct, build_pages
from test_gamelib_collection import Export, copy
from test_library_step import SEED, SX, FakeXbox, pid
from test_push import FakeLibrary
from test_run import NOW, basic, feed_record, write_feed
from wsync import d2d
from wsync.run import run
from wsync.state import load_state
from wsync.ta_coll import OwnedRow


class GameLibrary(FakeLibrary):
    def __init__(self, rows):
        super().__init__()
        self.export = Export(rows)

    def request(self, method, url, **options):
        if method == "GET":
            return self.export.request(method, url, **options)
        return super().request(method, url, **options)


def test_settled_runs_make_zero_ta_requests_while_microsoft_publishes_each_day(tmp_path):
    records = [feed_record("PA", "Alpha Quest"), feed_record("PB", "Beta Saga")]
    h = basic(tmp_path, records=records, dry_run=False, library=True, library_dry_run=False,
              xbox_refresh_token=SEED, collection=True, collection_dry_run=False, collection_source="game-library",
              game_library_url="http://library", game_library_read_token="test-read",
              game_library_token="test-write", game_library_push_ta=False)
    h.xbox = FakeXbox()
    h.xbox.own(pid(1), "Alpha Quest")
    h.ta.owned_rows = [OwnedRow(101, "Alpha Quest", SX, "Owned", "Digital")]
    h.gamelib = GameLibrary([copy(7, "Alpha Quest", ("xbox-series",), ta_id=101)])

    h.metered = True
    requests = Mock(wraps=h.ta._hit)  # every fake TA operation sends through this method
    h.ta._hit = requests
    pages = FakeFetch(build_pages(n_yes=50, n_no=50))

    def get_html(url):
        h.ta._hit()
        return pages.get_html(url)

    h.ta.get_html = get_html
    deps = h.deps()
    deps.refresh_verdicts, deps.http_get = d2d.refresh_verdicts, FakeXct({})

    assert run(h.cfg, deps) == 0
    baseline = requests.call_count
    counts = load_state(h.cfg.state).ta_requests["by"]
    assert counts["wishlist"] > 0 and counts["library"] > 0
    assert counts["d2d"] == len(pages.urls) == 2
    assert baseline == sum(counts.values())

    for elapsed in (timedelta(hours=4), timedelta(days=1), timedelta(days=8)):
        h.now = NOW + elapsed
        write_feed(tmp_path, [dict(record, price=19.99) for record in reversed(records)])
        reads = h.ta.wishlist_calls
        assert run(h.cfg, deps) == 0
        # The stored TA wishlist is read live again once it is WSYNC_TA_WISHLIST_MAX_AGE_DAYS (7) old: one request.
        stale = elapsed >= h.cfg.ta_wishlist_max_age
        assert h.ta.wishlist_calls == reads + stale
        assert requests.call_count == baseline + stale
        baseline = requests.call_count

    snapshots = h.gamelib.sent("http://library/v1/sources/xbox-microsoft/snapshot")
    assert [s["generation"] for s in snapshots] == [(NOW + timedelta(days=d)).isoformat() for d in (0, 1, 8)]
    assert all([e["key"] for e in s["entries"]] == [pid(1)] for s in snapshots)
    assert h.gamelib.export.calls == 4
