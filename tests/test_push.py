"""The push step: the outbox's pending reads delivered to the game library, and failed reads reported to it, driven
through `run()` with a FakeLibrary for the service. Every title, product ID, URL and token here is fictional."""

import logging
from datetime import timedelta

import pytest

from test_collection_step import only_collection, row
from test_library_step import issue_notes, library_only, pid
from test_run import NOW, FakeDeku, FakeTA, Harness
from wsync import outbox
from wsync import xbox
from wsync.push import PUSH_TIMEOUT
from wsync.run import Deps, config_from
from wsync.state import State, load_state, save_state
from wsync.ta import IncompleteRead
from wsync.xbox import UrllibHttp, XboxError

URL, TOKEN = "https://library.example", "sekret-token"
H, DAY = timedelta(hours=1), timedelta(days=1)
TA_SNAPSHOT = f"{URL}/v1/sources/xbox-ta/snapshot"
MS_SNAPSHOT = f"{URL}/v1/sources/xbox-microsoft/snapshot"
TA_ATTEMPTS = f"{URL}/v1/sources/xbox-ta/attempts"
MS_ATTEMPTS = f"{URL}/v1/sources/xbox-microsoft/attempts"
ROWS = [row(501, "Example Mending 01"), row(502, "Alpha Quest", media="Disc"), row(503, "Beta Saga")]


class FakeLibrary:
    """The game library's two ingest endpoints. Answers come from the list given, in order (an exception is
    raised), then 200."""

    def __init__(self, *answers):
        self.answers = list(answers)
        self.calls = []  # (method, url, json body, headers)

    def request(self, method, url, *, form=None, json_body=None, headers=None):
        self.calls.append((method, url, json_body, headers))
        answer = self.answers.pop(0) if self.answers else (
            200, {"outcome": "applied"} if method == "PUT" else {"applied": True})
        if isinstance(answer, Exception):
            raise answer
        return answer

    def sent(self, url):
        return [body for _, u, body, _ in self.calls if u == url]


def wire(h, *answers, url=URL, token=TOKEN):
    """Configure the push and give the run a FakeLibrary."""
    h.cfg.game_library_url, h.cfg.game_library_token = url, token
    h.gamelib = FakeLibrary(*answers)
    return h.gamelib


def full(tmp_path, **cfg):
    """A run of the library and the collection steps (no wishlists) at NOW: the library reads Microsoft (one game) and
    the TA collection (ROWS), and the collection step takes that read as its own."""
    h = library_only(tmp_path, collection=True, **cfg)
    h.xbox.own(pid(1), "Example Mending 01")
    h.ta.owned_rows = list(ROWS)
    return h


def push_only(tmp_path, state: State):
    """A `--only push` run over a state saved first: no feed, no wishlist, library or collection step."""
    h = Harness(tmp_path, records=None, deku=FakeDeku({}, {}), ta=FakeTA({}, {}), lists=())
    save_state(h.cfg.state, state)
    return h


def warnings(caplog):
    return [r.getMessage() for r in caplog.records
            if r.levelno == logging.WARNING and r.getMessage().startswith("push:")]


def test_off_when_not_configured(tmp_path, caplog):
    caplog.set_level(logging.INFO)
    base = full(tmp_path / "base")
    assert base.run() == 0
    h = full(tmp_path / "off")
    h.gamelib = FakeLibrary()
    assert h.run() == 0
    assert h.gamelib.calls == []
    assert not [r for r in caplog.records if r.getMessage().startswith("push:")]
    assert load_state(h.cfg.state).outbox == load_state(base.cfg.state).outbox  # nothing marked
    assert h.reporter.notes == base.reporter.notes


@pytest.mark.parametrize("url, token", [(URL, None), (None, TOKEN)])
def test_half_configured_warns_once_and_stays_off(tmp_path, caplog, url, token):
    caplog.set_level(logging.INFO)
    h = full(tmp_path)
    lib = wire(h, url=url, token=token)
    assert h.run() == 0
    assert lib.calls == []
    assert len(warnings(caplog)) == 1 and "GAME_LIBRARY" in warnings(caplog)[0]


def test_pushes_both_sources_after_a_library_and_collection_run(tmp_path):
    h = full(tmp_path)
    lib = wire(h)
    assert h.run() == 0
    assert [(m, u) for m, u, _, _ in lib.calls] == [("PUT", TA_SNAPSHOT), ("PUT", MS_SNAPSHOT)]
    for _, _, _, headers in lib.calls:
        assert headers == {"Authorization": f"Bearer {TOKEN}"}
    [ta] = lib.sent(TA_SNAPSHOT)
    assert ta["generation"] == ta["attempt_at"] == NOW.isoformat()
    assert ta["completeness"] == {"proof": "count", "expected": 3}
    assert [e["key"] for e in ta["entries"]] == ["501", "502", "503"]
    assert all(e["kind"] == "game" for e in ta["entries"])
    assert ta["entries"][1] == {"key": "502", "title": "Alpha Quest", "kind": "game",
                                "fields": {"platform": "xbox-series-x-s", "ownership": "Owned", "media": "Disc",
                                           "released": None}}
    [ms] = lib.sent(MS_SNAPSHOT)
    assert ms["generation"] == ms["attempt_at"] == NOW.isoformat()
    assert [e["key"] for e in ms["entries"]] == [pid(1)]
    assert ms["completeness"]["proof"] == "pagination" and ms["completeness"]["inputs"] == 2
    state = load_state(h.cfg.state)
    assert outbox.slot(state, outbox.TA)["pushed"] == NOW.isoformat()
    ms_slot = outbox.slot(state, outbox.MICROSOFT)
    assert ms_slot["pushed"] == NOW.isoformat()
    assert "entries" not in ms_slot and "completeness" not in ms_slot  # not needed again


def test_nothing_is_sent_twice(tmp_path):
    h = full(tmp_path)
    lib = wire(h)
    assert h.run() == 0
    sent = len(lib.calls)
    h.now = NOW + H
    assert h.run() == 0
    assert len(lib.calls) == sent == 2


def test_a_failed_push_is_retried_with_the_same_generation_and_attempt(tmp_path):
    h = full(tmp_path)
    lib = wire(h, XboxError("network error: URLError"))
    assert h.run() == 0
    assert outbox.slot(load_state(h.cfg.state), outbox.TA)["pushed"] is None
    h.now = NOW + H
    assert h.run() == 0
    first, second = lib.sent(TA_SNAPSHOT)
    assert (second["generation"], second["attempt_at"]) == (first["generation"], first["attempt_at"])
    assert len(lib.sent(MS_SNAPSHOT)) == 1  # the other source went through the first time
    assert outbox.slot(load_state(h.cfg.state), outbox.TA)["pushed"] == NOW.isoformat()


@pytest.mark.parametrize("code", ["older_generation", "stale_success", "generation_conflict"])
def test_service_refusals_that_mean_already_there_are_settled(tmp_path, caplog, code):
    caplog.set_level(logging.INFO)
    h = full(tmp_path)
    lib = wire(h, (409, {"error": code, "message": "x"}), (409, {"error": code, "message": "x"}))
    assert h.run() == 0
    assert warnings(caplog) == []
    state = load_state(h.cfg.state)
    assert outbox.slot(state, outbox.TA)["pushed"] == outbox.slot(state, outbox.MICROSOFT)["pushed"] == NOW.isoformat()
    h.now = NOW + H
    assert h.run() == 0
    assert len(lib.calls) == 2


@pytest.mark.parametrize("code", ["held_empty", "held_shrink"])
def test_a_held_generation_warns_and_is_offered_again(tmp_path, caplog, code):
    caplog.set_level(logging.INFO)
    h = full(tmp_path)
    lib = wire(h, (409, {"error": code, "message": "x"}))
    assert h.run() == 0
    assert any(code in w and "xbox-ta" in w for w in warnings(caplog))
    assert outbox.slot(load_state(h.cfg.state), outbox.TA)["pushed"] is None
    h.now = NOW + H
    assert h.run() == 0
    assert len(lib.sent(TA_SNAPSHOT)) == 2
    assert outbox.slot(load_state(h.cfg.state), outbox.TA)["pushed"] == NOW.isoformat()


@pytest.mark.parametrize("answer", [(422, {"error": "invalid"}), (401, {}), (404, {}), (500, {})])
def test_an_invalid_or_rejected_push_never_fails_the_run(tmp_path, caplog, answer):
    caplog.set_level(logging.INFO)
    h = full(tmp_path)
    lib = wire(h, answer, answer)
    assert h.run() == 0
    assert issue_notes(h) == []
    assert len(warnings(caplog)) == 2  # one a source
    state = load_state(h.cfg.state)
    assert outbox.slot(state, outbox.TA)["pushed"] is None and outbox.slot(state, outbox.MICROSOFT)["pushed"] is None
    assert len(lib.calls) == 2


def test_a_failed_ta_read_is_reported_once(tmp_path):
    h = only_collection(tmp_path, {}, ROWS)
    lib = wire(h)
    assert h.run() == 0
    assert len(lib.sent(TA_SNAPSHOT)) == 1
    h.ta.fail_collection = IncompleteRead("read 2 of 3 collection titles")
    h.now = NOW + 25 * H
    assert h.run() == 1  # the failed read is the collection step's issue, as before
    assert lib.sent(TA_ATTEMPTS) == [{"attempt_at": (NOW + 25 * H).isoformat(), "outcome": "failed",
                                      "stage": "collection-read", "reason": "IncompleteRead"}]
    assert len(lib.sent(TA_SNAPSHOT)) == 1  # the last good generation was delivered already
    h.now = NOW + 26 * H
    h.run()
    assert len(lib.sent(TA_ATTEMPTS)) == 1
    assert outbox.slot(load_state(h.cfg.state), outbox.TA)["reported"] == (NOW + 25 * H).isoformat()


@pytest.mark.parametrize("stage", ["microsoft-read", "sign-in"])
def test_a_failed_microsoft_read_and_a_needed_sign_in_are_reported(tmp_path, stage):
    h = library_only(tmp_path)
    h.xbox.own(pid(1), "Example Mending 01")
    if stage == "sign-in":
        h.xbox.reject = True
    else:
        h.xbox.fail["collections"] = 500
    lib = wire(h)
    h.run()
    assert [(m, u) for m, u, _, _ in lib.calls] == [("POST", MS_ATTEMPTS)]
    [sent] = lib.sent(MS_ATTEMPTS)
    assert sent["stage"] == stage and sent["outcome"] == "failed" and sent["attempt_at"] == NOW.isoformat()
    assert outbox.slot(load_state(h.cfg.state), outbox.MICROSOFT)["reported"] == NOW.isoformat()


def test_a_failure_older_than_the_data_is_not_reported(tmp_path):
    # a failure, then a later good read
    h = library_only(tmp_path / "read")
    h.xbox.own(pid(1), "Example Mending 01")
    h.xbox.fail["collections"] = 500
    assert h.run() == 1  # the push is off: nothing reported
    h.xbox.fail.clear()
    lib = wire(h)
    h.now = NOW + DAY
    assert h.run() == 0
    assert [(m, u) for m, u, _, _ in lib.calls] == [("PUT", MS_SNAPSHOT)]
    # a failure still recorded beside newer data: compared as instants, not as text
    state = State()
    outbox.read_ok(state, outbox.MICROSOFT, NOW.isoformat(), entries=[], completeness={"proof": "pagination"})
    outbox.slot(state, outbox.MICROSOFT).update(
        pushed=NOW.isoformat(), failed={"attempt_at": "2026-11-01T13:30:00+02:00",  # 11:30 UTC
                                        "stage": "microsoft-read", "reason": "XboxError"})
    h = push_only(tmp_path / "crafted", state)
    lib = wire(h)
    assert h.run() == 0
    assert lib.calls == []


def test_only_push_sends_what_is_pending_without_reading_anything(tmp_path):
    state = State()
    outbox.read_ok(state, outbox.MICROSOFT, NOW.isoformat(), entries=[{"key": pid(1), "title": "Example"}],
                   completeness={"proof": "pagination", "inputs": 1, "accounted": 1})
    h = push_only(tmp_path, state)
    lib = wire(h, url=URL + "/")  # a trailing slash is tolerated
    assert h.run() == 0
    assert [(m, u) for m, u, _, _ in lib.calls] == [("PUT", MS_SNAPSHOT)]
    assert lib.sent(MS_SNAPSHOT)[0]["entries"] == [{"key": pid(1), "title": "Example"}]
    assert h.made == [] and h.ta.calls == [] and h.deku.calls == []  # no TA, Deku or Microsoft (h.xbox is None)
    cfg = config_from(["--only", "push"], {})
    assert cfg.lists == () and cfg.library is False and cfg.collection is False and cfg.push is True


def test_the_token_never_reaches_a_log_line(tmp_path, caplog):
    caplog.set_level(logging.DEBUG)
    h = full(tmp_path)
    h.xbox.fail["collections"] = 500  # a failed Microsoft read: a report as well as the TA snapshot
    wire(h, (401, {"error": "unauthorized", "message": f"bad token {TOKEN}"}),
         XboxError(f"network error at {URL}"))
    h.run()
    blob = caplog.text + repr(h.reporter.notes) + repr(h.reporter.library_tasks)
    assert "push:" in caplog.text
    assert TOKEN not in blob and "library.example" not in blob


def test_past_the_write_deadline_the_step_waits_for_the_next_run(tmp_path, caplog):
    caplog.set_level(logging.INFO)
    h = full(tmp_path, write_deadline=100.0)
    read = h.ta.collection

    def slow_read():
        h.clock += 200
        return read()

    h.ta.collection = slow_read
    lib = wire(h)
    h.run()
    assert lib.calls == []
    assert any("write deadline" in w for w in warnings(caplog))


def test_config_reads_the_game_library_settings():
    cfg = config_from([], {"GAME_LIBRARY_URL": " https://library.example/ ", "GAME_LIBRARY_TOKEN": TOKEN})
    assert cfg.game_library_url == "https://library.example/" and cfg.game_library_token == TOKEN
    assert TOKEN in cfg.secrets() and TOKEN not in repr(cfg)
    assert "GAME_LIBRARY" not in " ".join(cfg.missing())
    off = config_from([], {})
    assert off.game_library_url is None and off.game_library_token is None and off.push is True
    for only, push in (("deku", False), ("ta", False), ("library", True), ("collection", True)):
        assert config_from(["--only", only], {}).push is push


def test_a_ta_generation_without_its_rows_is_not_sent(tmp_path, caplog):
    caplog.set_level(logging.INFO)
    state = State(ta_collection={"fetched": (NOW + H).isoformat(), "rows": []})
    outbox.read_ok(state, outbox.TA, NOW.isoformat())
    h = push_only(tmp_path, state)
    lib = wire(h)
    assert h.run() == 0
    assert lib.calls == []
    assert any("xbox-ta" in w for w in warnings(caplog))
    assert outbox.slot(load_state(h.cfg.state), outbox.TA)["pushed"] is None


def test_a_bad_stored_ta_row_never_stops_the_microsoft_push(tmp_path, caplog):
    caplog.set_level(logging.INFO)
    state = State(ta_collection={"fetched": NOW.isoformat(), "rows": [{"ta_id": 501, "title": "Example Mending 01"}]})
    outbox.read_ok(state, outbox.TA, NOW.isoformat())  # the row has no platform, ownership or media
    outbox.read_ok(state, outbox.MICROSOFT, NOW.isoformat(), entries=[{"key": pid(1), "title": "Example"}],
                   completeness={"proof": "pagination", "inputs": 1, "accounted": 1})
    h = push_only(tmp_path, state)
    lib = wire(h)
    assert h.run() == 0
    assert [(m, u) for m, u, _, _ in lib.calls] == [("PUT", MS_SNAPSHOT)]
    assert warnings(caplog) == ["push: xbox-ta: not processed (KeyError); left pending"]
    saved = load_state(h.cfg.state)
    assert outbox.slot(saved, outbox.MICROSOFT)["pushed"] == NOW.isoformat()
    assert outbox.slot(saved, outbox.TA) == outbox.slot(state, outbox.TA)  # left as it was


def test_a_network_failure_stops_the_step_for_the_run(tmp_path, caplog):
    caplog.set_level(logging.INFO)
    h = full(tmp_path)
    h.xbox.fail["collections"] = 500  # a failed Microsoft read: a failure report pending too
    lib = wire(h, XboxError("network error: URLError"))
    assert h.run() == 1  # the failed Microsoft read is the library step's issue, as before
    assert issue_notes(h) and not any("push" in b for _, b in issue_notes(h))
    assert len(lib.calls) == 1  # TA's snapshot; neither the Microsoft report nor anything else
    assert len(warnings(caplog)) == 1
    state = load_state(h.cfg.state)
    assert outbox.slot(state, outbox.TA)["pushed"] is None and outbox.slot(state, outbox.MICROSOFT)["reported"] is None
    first = lib.calls[0][2]
    h.now = NOW + H
    h.run()
    assert [(m, u) for m, u, _, _ in lib.calls[1:]] == [("PUT", TA_SNAPSHOT), ("POST", MS_ATTEMPTS)]
    assert (lib.calls[1][2]["generation"], lib.calls[1][2]["attempt_at"]) == (first["generation"], first["attempt_at"])
    assert lib.calls[2][2]["attempt_at"] == NOW.isoformat()


def test_a_network_failure_alone_never_fails_the_run(tmp_path, caplog):
    caplog.set_level(logging.INFO)
    h = full(tmp_path)
    lib = wire(h, XboxError("network error: URLError"))
    assert h.run() == 0
    assert issue_notes(h) == [] and len(warnings(caplog)) == 1 and len(lib.calls) == 1


def test_the_write_deadline_passing_between_requests_stops_the_step(tmp_path, caplog):
    caplog.set_level(logging.INFO)
    h = full(tmp_path, write_deadline=100.0)
    lib = wire(h)
    answer = lib.request

    def slow(*a, **kw):
        h.clock += 200
        return answer(*a, **kw)

    lib.request = slow
    assert h.run() == 0
    assert [u for _, u, _, _ in lib.calls] == [TA_SNAPSHOT]
    assert any("write deadline" in w for w in warnings(caplog))
    state = load_state(h.cfg.state)
    assert outbox.slot(state, outbox.TA)["pushed"] == NOW.isoformat()
    assert outbox.slot(state, outbox.MICROSOFT)["pushed"] is None
    lib.request = answer
    h.clock = 0.0
    h.now = NOW + H
    assert h.run() == 0
    assert [u for _, u, _, _ in lib.calls] == [TA_SNAPSHOT, MS_SNAPSHOT]
    assert outbox.slot(load_state(h.cfg.state), outbox.MICROSOFT)["pushed"] == NOW.isoformat()


def test_the_push_transport_waits_ten_seconds_and_others_as_before():
    http = Deps().make_gamelib_http()
    assert isinstance(http, UrllibHttp) and http.timeout == PUSH_TIMEOUT == 10
    assert UrllibHttp().timeout == xbox.TIMEOUT == 60
    assert Deps().make_xbox_http().timeout == 60


def test_microsoft_only_push_skips_the_pending_trueachievements_snapshot_and_failure(tmp_path):
    state = State()
    generation = NOW.isoformat()
    for source in (outbox.TA, outbox.MICROSOFT):
        outbox.read_ok(state, source, generation, entries=[], completeness={"proof": "count", "expected": 0})
    outbox.read_failed(state, outbox.TA, (NOW + H).isoformat(), "collection-read", "Unreachable")
    h = push_only(tmp_path, state)
    h.cfg.game_library_push_ta = config_from([], {"GAME_LIBRARY_PUSH_TA": "false"}).game_library_push_ta
    lib = wire(h)

    assert h.run() == 0
    assert [(method, url) for method, url, _, _ in lib.calls] == [("PUT", MS_SNAPSHOT)]
    assert load_state(h.cfg.state).outbox[outbox.TA] == state.outbox[outbox.TA]


def test_a_microsoft_generation_without_entries_warns_each_run_and_changes_nothing(tmp_path, caplog):
    caplog.set_level(logging.INFO)
    state = State()
    outbox.read_ok(state, outbox.MICROSOFT, NOW.isoformat())  # a generation, but no entries or completeness
    before = dict(outbox.slot(state, outbox.MICROSOFT))
    h = push_only(tmp_path, state)
    lib = wire(h)
    for n in range(2):  # nothing clears it: the same warning on every run
        caplog.clear()
        h.now = NOW + n * H
        assert h.run() == 0
        assert warnings(caplog) == ["push: xbox-microsoft: the pending generation has no entries; snapshot not sent"]
        assert lib.calls == []
        assert outbox.slot(load_state(h.cfg.state), outbox.MICROSOFT) == before
