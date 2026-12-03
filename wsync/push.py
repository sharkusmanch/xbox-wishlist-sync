"""The push step: delivers the outbox (`wsync.outbox`) to the game library and reports failed reads to it.

It runs last in a run, after every step that reads, and changes nothing those steps did: nothing here is an issue
(`run.issue`), so a run's exit code and failure ping are what they were without it. A refused or failed delivery is
a warning and is offered again at the next run; the outbox keeps what is pending.

Per source (`outbox.TA`, then `outbox.MICROSOFT`):
  1. a snapshot, when the slot holds a generation not yet delivered (`pushed`): PUT .../snapshot with that
     generation as its `attempt_at` too, so a retry repeats the delivery exactly;
  2. a failure report, when the slot holds a failed read not yet reported (`reported`) that is later than the
     generation: POST .../attempts.

Log lines start with "push:" and name at most the source, the service's error code and the HTTP status: never the
token, the service's address or a response body."""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from datetime import datetime

from . import outbox
from .xbox import XboxError

SETTLED = frozenset({"older_generation", "stale_success", "generation_conflict"})  # the service has this or newer
HELD = frozenset({"held_empty", "held_shrink"})  # the service holds it until it is forced: offered again
_CODE = re.compile(r"[a-z_]{1,40}")  # an error code worth naming in a log line; anything else is left out


@dataclass
class PushResult:
    sent: list[str] = field(default_factory=list)  # what the service accepted: "<source> snapshot" / "<source> failure"
    warnings: list[str] = field(default_factory=list)


def run_push_step(run, http, state, cfg, now: datetime) -> PushResult:
    """Deliver each source's pending snapshot and failure report through `http` to `cfg.game_library_url` (a
    trailing slash tolerated), marking the outbox as the service answers. `now` is the run's time: a snapshot's and
    a failure's times are the outbox's own, never it. Network errors (XboxError from the transport) are warnings;
    anything else propagates to the caller's wrapper."""
    res = PushResult()
    base = cfg.game_library_url.rstrip("/")
    headers = {"Authorization": f"Bearer {cfg.game_library_token}"}
    for source in (outbox.TA, outbox.MICROSOFT):
        s = state.outbox.get(source)
        if not isinstance(s, dict):
            continue
        _snapshot(run, http, state, s, source, f"{base}/v1/sources/{source}/snapshot", headers, res)
        _failure(run, http, s, source, f"{base}/v1/sources/{source}/attempts", headers, res)
    return res


def _warn(run, res: PushResult, msg: str) -> None:
    res.warnings.append(msg)
    run.say(msg, logging.WARNING)


def _code(answer) -> str | None:
    code = answer.get("error") if isinstance(answer, dict) else None
    return code if isinstance(code, str) and _CODE.fullmatch(code) else None


def _refused(status: int, code: str | None) -> str:
    return f"HTTP {status}, {code}" if code else f"HTTP {status}"


def _ta_entries(state, generation: str) -> list[dict] | None:
    """The TA snapshot's entries, from the stored collection rows when they are that generation's read; else None."""
    stored = state.ta_collection or {}
    rows = stored.get("rows")
    if stored.get("fetched") != generation or not isinstance(rows, list):
        return None
    return [{"key": str(r["ta_id"]), "title": r["title"], "kind": "game",
             "fields": {"platform": r["platform"], "ownership": r["ownership"], "media": r["media"],
                        "released": r.get("released")}} for r in rows]


def _snapshot(run, http, state, s: dict, source: str, url: str, headers: dict, res: PushResult) -> None:
    generation = s.get("generation")
    if not generation or generation == s.get("pushed"):
        return
    if source == outbox.TA:
        entries = _ta_entries(state, generation)
        if entries is None:
            _warn(run, res, f"push: {source}: the stored collection rows are not the pending generation's; "
                            "snapshot not sent")
            return
        completeness = {"proof": "count", "expected": len(entries)}
    else:
        entries, completeness = s.get("entries"), s.get("completeness")
        if not isinstance(entries, list) or not isinstance(completeness, dict):
            _warn(run, res, f"push: {source}: the pending generation has no entries; snapshot not sent")
            return
    body = {"generation": generation, "attempt_at": generation, "completeness": completeness, "entries": entries}
    try:
        status, answer = http.request("PUT", url, json_body=body, headers=headers)
    except XboxError as e:
        _warn(run, res, f"push: {source}: snapshot not delivered ({type(e).__name__}); offered again next run")
        return
    code = _code(answer)
    if status == 200:
        _delivered(s, generation)
        res.sent.append(f"{source} snapshot")
        run.say(f"push: {source}: snapshot delivered ({len(entries)} entries)")
    elif status == 409 and code in SETTLED:
        _delivered(s, generation)
        run.say(f"push: {source}: the game library already has this generation or a newer one ({code})")
    elif status == 409 and code in HELD:
        _warn(run, res, f"push: {source}: snapshot held by the game library ({code}); offered again next run")
    else:
        _warn(run, res, f"push: {source}: snapshot refused ({_refused(status, code)}); offered again next run")


def _delivered(s: dict, generation: str) -> None:
    """Mark the generation delivered; the Microsoft entries waiting for it are not needed again."""
    s["pushed"] = generation
    s.pop("entries", None)
    s.pop("completeness", None)


def _failure(run, http, s: dict, source: str, url: str, headers: dict, res: PushResult) -> None:
    failed = s.get("failed")
    if not isinstance(failed, dict):
        return
    attempt_at = failed.get("attempt_at")
    if not attempt_at or attempt_at == s.get("reported"):
        return
    generation = s.get("generation")
    if generation and not _later(attempt_at, generation):
        return
    body = {"attempt_at": attempt_at, "outcome": "failed", "stage": failed.get("stage"),
            "reason": failed.get("reason")}
    try:
        status, answer = http.request("POST", url, json_body=body, headers=headers)
    except XboxError as e:
        _warn(run, res, f"push: {source}: failed read not reported ({type(e).__name__}); reported next run")
        return
    if status != 200:
        _warn(run, res, f"push: {source}: failed read report refused ({_refused(status, _code(answer))}); "
                        "reported next run")
        return
    s["reported"] = attempt_at
    res.sent.append(f"{source} failure")
    run.say(f"push: {source}: failed read reported ({failed.get('stage')})")


def _later(a: str, b: str) -> bool:
    """Is time `a` after time `b`, as instants? When either can't be compared, yes: reporting a failure is the safer
    thing to say."""
    try:
        return datetime.fromisoformat(a) > datetime.fromisoformat(b)
    except (TypeError, ValueError):
        return True
