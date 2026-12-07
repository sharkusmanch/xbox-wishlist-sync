"""The outbox: each library read's outcome (its generation, or that it failed), recorded in state by the steps that
read, for a later step to deliver. Every title and product ID here is fictional."""

import json
import logging
from datetime import timedelta

import wsync.library

from test_collection_step import GAMES, only_collection, row
from test_library_step import DAY, library_only, lines, pid, tasks
from test_run import NOW
from wsync import outbox, xbox
from wsync.state import State, load_state, save_state
from wsync.ta import IncompleteRead

H = timedelta(hours=1)


def test_read_ok_then_failed_then_ok():
    state = State()
    assert outbox.slot(state, outbox.TA) == {"generation": None, "pushed": None, "failed": None, "reported": None}
    outbox.slot(state, outbox.TA).update(pushed="2026-10-31T12:00:00+00:00", reported="2026-10-31T13:00:00+00:00")

    outbox.read_ok(state, outbox.TA, "2026-11-01T12:00:00+00:00")
    assert state.outbox[outbox.TA] == {"generation": "2026-11-01T12:00:00+00:00", "failed": None,
                                       "pushed": "2026-10-31T12:00:00+00:00",
                                       "reported": "2026-10-31T13:00:00+00:00"}

    outbox.read_failed(state, outbox.TA, "2026-11-01T13:00:00+00:00", "collection-read", "IncompleteRead")
    assert state.outbox[outbox.TA] == {"generation": "2026-11-01T12:00:00+00:00",
                                       "failed": {"attempt_at": "2026-11-01T13:00:00+00:00",
                                                  "stage": "collection-read", "reason": "IncompleteRead"},
                                       "pushed": "2026-10-31T12:00:00+00:00",
                                       "reported": "2026-10-31T13:00:00+00:00"}

    outbox.read_ok(state, outbox.TA, "2026-11-01T14:00:00+00:00")
    assert state.outbox[outbox.TA] == {"generation": "2026-11-01T14:00:00+00:00", "failed": None,
                                       "pushed": "2026-10-31T12:00:00+00:00",
                                       "reported": "2026-10-31T13:00:00+00:00"}


def test_the_microsoft_slot_keeps_the_pending_generations_entries_and_completeness():
    state = State()
    entries = [{"key": pid(1), "title": "Example Twin"}]
    completeness = {"proof": "pagination", "inputs": 2, "accounted": 2}
    outbox.read_ok(state, outbox.MICROSOFT, "2026-11-01T12:00:00+00:00", entries=entries, completeness=completeness)
    outbox.read_failed(state, outbox.MICROSOFT, "2026-11-02T12:00:00+00:00", "microsoft-read", "XboxError")
    slot = outbox.slot(state, outbox.MICROSOFT)
    assert slot["generation"] == "2026-11-01T12:00:00+00:00"  # a failed read keeps the pending generation's data
    assert slot["entries"] == entries and slot["completeness"] == completeness
    assert slot["failed"]["stage"] == "microsoft-read" and outbox.slot(state, outbox.TA)["generation"] is None


def test_state_roundtrip_keeps_the_outbox(tmp_path):
    state = State()
    outbox.read_ok(state, outbox.MICROSOFT, "2026-11-01T12:00:00+00:00", entries=[{"key": pid(1)}],
                   completeness={"inputs": 1, "accounted": 1})
    outbox.read_failed(state, outbox.TA, "2026-11-01T12:00:00+00:00", "collection-read", "ReadFailed")
    save_state(tmp_path / "state.json", state)
    assert load_state(tmp_path / "state.json").outbox == state.outbox


def test_state_from_an_older_image_loads_with_an_empty_outbox(tmp_path):
    state = State(mapping={pid(1): {"deku": None}}, last_feed_count=3, ta_collection={"fetched": NOW.isoformat()},
                  library={"last_pass": "2026-11-01"}, ta_budget_task="2026-11-01")
    save_state(tmp_path / "state.json", state)
    raw = json.loads((tmp_path / "state.json").read_text())
    del raw["outbox"]
    (tmp_path / "state.json").write_text(json.dumps(raw))
    loaded = load_state(tmp_path / "state.json")
    assert loaded.outbox == {}
    assert loaded == state


def test_collection_step_records_its_read(tmp_path):
    h = only_collection(tmp_path, GAMES, [row(1, "Alpha Quest")])
    assert h.run() == 0
    state = load_state(h.cfg.state)
    assert outbox.slot(state, outbox.TA)["generation"] == state.ta_collection["fetched"] == NOW.isoformat()
    assert outbox.slot(state, outbox.TA)["failed"] is None


def test_collection_step_records_a_failed_read(tmp_path):
    h = only_collection(tmp_path, GAMES, [row(1, "Alpha Quest")])
    assert h.run() == 0
    h.ta.fail_collection = IncompleteRead("read 90 of 100 collection titles")
    h.now = NOW + 25 * H
    assert h.run() == 1
    state = load_state(h.cfg.state)
    assert state.ta_collection["last_attempt"] == (NOW + 25 * H).isoformat()
    slot = outbox.slot(state, outbox.TA)
    assert slot["failed"] == {"attempt_at": state.ta_collection["last_attempt"], "stage": "collection-read",
                              "reason": "IncompleteRead"}
    assert slot["generation"] == NOW.isoformat()  # the earlier good read's


def test_library_step_records_the_microsoft_read_per_product(tmp_path):
    h = library_only(tmp_path)
    h.xbox.own(pid(1), "Example Twin")  # one paid game sold as two Store products
    h.xbox.own(pid(2), "Example Twin")
    assert h.run() == 0
    slot = outbox.slot(load_state(h.cfg.state), outbox.MICROSOFT)
    assert slot["generation"] == NOW.isoformat() and slot["failed"] is None
    assert sorted(e["key"] for e in slot["entries"]) == [pid(1), pid(2)]
    assert all(e["fields"]["evidence"] == "paid" for e in slot["entries"])
    c = slot["completeness"]
    assert c["proof"] == "pagination"
    assert c["chains"] == [{"name": "licences", "exhausted": True}, {"name": "orders", "exhausted": True}]
    assert c["inputs"] == c["accounted"] == 4  # two licences, two order lines
    assert set(c) == {"proof", "chains", "inputs", "accounted"}


def _empty_token_tail(h):
    """Collections answers the licences with a token, then empty pages that keep carrying one."""
    real, pages = h.xbox.request, []

    def request(method, url, **kw):
        if url == xbox.COLLECTIONS_URL:
            pages.append(1)
            if len(pages) > 1:
                h.xbox.calls.append((method, url))
                return 200, {"items": [], "continuationToken": f"E{len(pages)}"}
            status, body = real(method, url, **kw)
            return status, dict(body, continuationToken="N1")
        return real(method, url, **kw)

    h.xbox.request = request
    return pages


def test_licences_ending_on_empty_pages_with_a_token_are_recorded_unexhausted(tmp_path, caplog):
    caplog.set_level(logging.INFO)
    base = library_only(tmp_path / "base")
    base.xbox.own(pid(1), "Example Twin")
    assert base.run() == 0
    h = library_only(tmp_path / "tail")
    h.xbox.own(pid(1), "Example Twin")
    complete_read = h.xbox.request
    pages = _empty_token_tail(h)
    caplog.clear()
    assert h.run() == 0
    assert len(pages) == 1 + xbox.EMPTY_PAGES
    slot = outbox.slot(load_state(h.cfg.state), outbox.MICROSOFT)
    assert slot["completeness"]["chains"] == [{"name": "licences", "exhausted": False},
                                              {"name": "orders", "exhausted": True}]
    assert [e["key"] for e in slot["entries"]] == [pid(1)]
    assert h.ta.calls == base.ta.calls and h.reporter.library_tasks == base.reporter.library_tasks
    notes = [(r.levelno, r.getMessage()) for r in caplog.records if "empty page" in r.getMessage()]
    assert notes == [(logging.INFO, "library: the licence list ended on an empty page that still carried a token")]

    h.now += DAY
    h.ta.calls.clear()
    h.xbox.request = complete_read
    _empty_token_tail(h)  # the same positive ownership on another partial read
    assert h.run() == 0 and h.ta.calls == []
    assert load_state(h.cfg.state).outbox[outbox.MICROSOFT]["generation"] == h.now.isoformat()
    h.now += DAY
    h.xbox.request = complete_read  # only a full source read establishes the full-account comparison
    assert h.run() == 0 and h.ta.calls == [("collection",)]


def test_library_step_records_a_failed_microsoft_read(tmp_path):
    h = library_only(tmp_path)
    h.xbox.own(pid(1), "Example Mending 01")
    h.xbox.fail["collections"] = 500
    assert h.run() == 1
    slot = outbox.slot(load_state(h.cfg.state), outbox.MICROSOFT)
    assert slot["failed"] == {"attempt_at": NOW.isoformat(), "stage": "microsoft-read", "reason": "XboxError"}
    assert slot["generation"] is None and "entries" not in slot


def test_library_step_records_a_needed_sign_in(tmp_path):
    h = library_only(tmp_path)
    h.xbox.reject = True
    assert h.run() == 0  # as before: no issue
    assert len(tasks(h, "library-signin")) == 1 and tasks(h, "library-signin")[0] is not None
    slot = outbox.slot(load_state(h.cfg.state), outbox.MICROSOFT)
    assert slot["failed"] == {"attempt_at": NOW.isoformat(), "stage": "sign-in", "reason": "SignInNeeded"}


def test_library_step_records_a_failed_ta_collection_read(tmp_path):
    h = library_only(tmp_path)
    h.xbox.own(pid(1), "Example Mending 01")
    h.ta.fail_collection = IncompleteRead("read 90 of 100 collection titles")
    assert h.run() == 1
    state = load_state(h.cfg.state)
    assert outbox.slot(state, outbox.TA)["failed"] == {"attempt_at": NOW.isoformat(), "stage": "collection-read",
                                                       "reason": "ReadFailed"}
    assert outbox.slot(state, outbox.MICROSOFT)["generation"] == NOW.isoformat()  # Microsoft was read first


def test_a_later_run_of_the_same_pass_records_nothing_new(tmp_path):
    h = library_only(tmp_path, library_lookups=1)
    h.xbox.own(pid(1), "Example Seeking 1")
    h.xbox.own(pid(2), "Example Seeking 2")  # two lookups, one a run: the pass takes two runs
    assert h.run() == 0
    first = outbox.slot(load_state(h.cfg.state), outbox.MICROSOFT)
    assert first["generation"] == NOW.isoformat()
    h.now = NOW + H
    assert h.run() == 0
    state = load_state(h.cfg.state)
    assert state.library["last_pass"] == "2026-11-01"  # the second run was the pass's, from pass.owned
    assert outbox.slot(state, outbox.MICROSOFT) == first


def _two_day_pass(tmp_path, caplog):
    """Two days' passes, the second unfinished (one lookup a run): the library state, exit code,
    pings, tasks and library log lines of the second day's run."""
    h = library_only(tmp_path, library_lookups=1)
    h.xbox.own(pid(1), "Example Seeking 1")
    h.xbox.own(pid(2), "Example Seeking 2")
    assert h.run() == 0
    h.xbox.own(pid(3), "Example Seeking 3")  # two new games to look up: the second day's pass takes two runs
    h.xbox.own(pid(4), "Example Seeking 4")
    h.now = NOW + DAY
    caplog.clear()
    code = h.run()
    seen = [(r.levelno, r.getMessage()) for r in caplog.records if r.getMessage().startswith("library:")]
    return h, code, seen


def test_a_failure_building_the_entries_never_changes_the_library_step(tmp_path, caplog, monkeypatch):
    caplog.set_level(logging.INFO)
    base, base_code, base_seen = _two_day_pass(tmp_path / "base", caplog)
    calls = []

    def broken(items, orders, catalog):
        calls.append(1)
        if len(calls) == 2:  # the second day's read
            raise RuntimeError(f"entry for {pid(1)} at 47.31")
        return real(items, orders, catalog)

    real = wsync.library.product_entries
    monkeypatch.setattr(wsync.library, "product_entries", broken)
    h, code, seen = _two_day_pass(tmp_path / "broken", caplog)
    assert len(calls) == 2
    state, base_state = load_state(h.cfg.state), load_state(base.cfg.state)
    assert code == base_code == 0 and state.library == base_state.library
    assert state.library["pass"]["owned"] and h.reporter.notes == base.reporter.notes
    assert h.reporter.library_tasks == base.reporter.library_tasks and h.reporter.problems == base.reporter.problems
    extra = [m for m in seen if m not in base_seen]
    assert extra == [(logging.WARNING, extra[0][1])] and "RuntimeError" in extra[0][1]
    assert pid(1) not in extra[0][1] and "47.31" not in extra[0][1]  # the class only, never the text
    assert [m for m in seen if m != extra[0]] == base_seen
    slot = outbox.slot(state, outbox.MICROSOFT)
    assert slot["failed"] == {"attempt_at": (NOW + DAY).isoformat(), "stage": "microsoft-read",
                              "reason": "EntriesFailed"}
    assert slot["generation"] == NOW.isoformat()  # the first day's read stays pending
    assert [e["key"] for e in slot["entries"]] == [pid(1), pid(2)]  # and its entries


def test_malformed_microsoft_data_is_a_failed_read_as_before(tmp_path, monkeypatch):
    def malformed(items, orders, catalog):
        raise KeyError("orderLineItems")

    monkeypatch.setattr(wsync.library, "owned_games", malformed)
    h = library_only(tmp_path)
    h.xbox.own(pid(1), "Example Mending 01")
    assert h.run() == 1
    assert "Microsoft licences and orders could not be read (KeyError)" in h.last_issues()[0]
    state = load_state(h.cfg.state)
    assert state.library["failed"]["at"] == NOW.isoformat()
    assert outbox.slot(state, outbox.MICROSOFT)["failed"] == {"attempt_at": NOW.isoformat(),
                                                             "stage": "microsoft-read", "reason": "MalformedData"}


def test_a_malformed_accounting_never_leaves_the_outbox_recording(tmp_path, caplog, monkeypatch):
    caplog.set_level(logging.INFO)
    base = library_only(tmp_path / "base")
    base.xbox.own(pid(1), "Example Mending 01")
    assert base.run() == 0
    monkeypatch.setattr(wsync.library, "product_entries", lambda items, orders, catalog: ([], {}))
    h = library_only(tmp_path / "bad")
    h.xbox.own(pid(1), "Example Mending 01")
    assert h.run() == 0
    state = load_state(h.cfg.state)
    assert state.library == load_state(base.cfg.state).library
    assert outbox.slot(state, outbox.MICROSOFT)["failed"] == {"attempt_at": NOW.isoformat(),
                                                             "stage": "microsoft-read", "reason": "EntriesFailed"}
    assert any(r.levelno == logging.WARNING and "(KeyError)" in r.getMessage() for r in caplog.records)
