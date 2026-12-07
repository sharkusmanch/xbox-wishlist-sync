"""Persistent run state, stored as JSON and replaced atomically."""

from __future__ import annotations

import json
import os
import tempfile
from dataclasses import asdict, dataclass, field
from pathlib import Path


@dataclass
class State:
    # productId -> {"deku": uuid|None, "deku_slug": str|None, "ta": {"game": int, "dlc": int}|None}, plus the TA
    # lookups kept until due (see wsync.run): "ta_miss": {"status": "none"|"ambiguous", "candidates", "checked": iso,
    # "key": [base title, kind, product kind, TA override or None]} (an override page still a placeholder is a "none"
    # under its override's key); "ta_backoff": {"failures": n, "until": iso, "key": as "ta_miss"'s} (a back-off for
    # another key is ignored). A positive match's "ta_key" keeps the exact normalized title in the same key format.
    mapping: dict[str, dict] = field(default_factory=dict)
    # productId -> {"verdict": str, "checked": iso}
    d2d: dict[str, dict] = field(default_factory=dict)
    # {"fetched": iso, "yes": [...], "no": [...]}
    ta_lists: dict = field(default_factory=dict)
    last_feed_count: int | None = None
    # TA game slug -> TA game id, for reading DLC rows on the TA wishlist
    ta_game_ids: dict[str, int] = field(default_factory=dict)
    # digest of the last run's failure (None after a clean run): failure pings are deduplicated
    last_failure: str | None = None
    # Deku collection step. {"fetched": iso, "rows": [OwnedRow as dict]}: the last full TA read (its own, or the library
    # step's read of the same run, with that read's time), plus {"last_attempt": iso, "error": str} after a failed read
    # (the next try waits 6 h)
    ta_collection: dict = field(default_factory=dict)
    # TA game id (as text) -> {"status": "matched"|"added"|"found"|"none", "slug": str|None, "checked": iso,
    #                          "title": str, ...}  (see wsync.collection)
    collection: dict[str, dict] = field(default_factory=dict)
    # Deku item slug -> {"since": iso, "titles": [TA titles], "baseline": [owned public ids before]}:
    # collection adds started on that item and not confirmed. Written (and saved) before the create
    # request, removed only once the item page or the share page shows an Xbox / unset entry: the step never calls own()
    # on an item listed here, whatever TA row, override or redirect leads to it.
    collection_unconfirmed: dict[str, dict] = field(default_factory=dict)
    # digest of the dry-run collection review's lists (would add, unmatched, check by hand): the
    # "plan ready" ping goes out only when it changes
    collection_review: str | None = None
    # the same digest for the Xbox 360 review (COLLECTION_360_DRY_RUN): would add and unmatched 360 games
    collection_360_review: str | None = None
    # Library step (Microsoft -> TA, see wsync.library):
    #   "last_pass": "YYYY-MM-DD"  the UTC day of the last complete daily pass;
    #   "failed": {"at": iso, "issue": str}  a failed Microsoft or TA read: no new read for 6 h (a warning);
    #   "signin_failed": {"day": "YYYY-MM-DD", "seed": SHA-256 of XBOX_REFRESH_TOKEN}  a sign-in that needed a new
    #              token: not tried again that day with the same seed; removed by a working sign-in;
    #   "pass": {"day": "YYYY-MM-DD", "rows": [OwnedRow as dict], "owned": [OwnedGame as dict], "done": [TA game
    #            id], "errors": n, "lookups": n, "lookup_failed": [lookup key], "lookup_errors": n, "quiet": {lookup
    #            key: n}}  the TA collection and the owned games the day's pass read in its first run (the owned
    #              games kept as soon as Microsoft is read, before the TA reads), the TA ids it has written since, the
    #              write-error streak, the page lookups started that day (the daily cap), the games whose lookup
    #              failed in the pass, the lookup-error streak and the quiet stops (TA unavailable at a game's address)
    #              counted against each game still waiting, which a new day's pass takes over from an unfinished one;
    #              dropped when it completes;
    #   "lists": {"games-with-gold" | "ea-play": {"fetched": iso, "ids": [TA game id], "tried": iso}}  Games with Gold
    #              read only without a copy (delete it to read it again), EA Play every 30 days; "tried": a failed
    #              refresh, tried again 24 h later;
    #   "pages": {lookup key: {"checked": iso, "slugs": [addresses tried], "pages": [TAGame as dict]}}, each
    #              reused for its `library.lookup_lifetime`, dropped after 180 days; a failed lookup is stamped
    #              {"checked": iso, "failed": [addresses tried]} instead: never a result (no "slugs", so neither
    #              for an image from before the stamp), it only orders the game behind the games never looked up;
    #   "writing": {TA game id: {"kind", "slug", "ta_id", "title", "sets", "expect" (the labels the plan saw per
    #              field), "pids", "since", "added", "sets_done", "tried" (the pass day a write error kept it)}}
    #              write-ahead: saved before a write's first request and after each, removed after its last;
    #   "seen": [Store product id]  review items already reported (decision A).
    library: dict = field(default_factory=dict)
    # TrueAchievements requests made today (see wsync.meter): {"day": "YYYY-MM-DD", "total": n, "by": {step: n}}
    ta_requests: dict = field(default_factory=dict)
    # the UTC day the "request budget spent" task was opened for (one a day); None once a later day's run closed it
    ta_budget_task: str | None = None
    # login back-off (see wsync.run): {"failed": iso, "fingerprint": SHA-256 of the TA password + the session file's
    # mtime, "issued": True once the episode's issue was raised}; empty after a login succeeds
    ta_login: dict = field(default_factory=dict)
    # each library read's outcome for delivery (see wsync.outbox): source -> {"generation", "pushed", "failed",
    # "reported"}, plus "entries" and "completeness" for Microsoft
    outbox: dict = field(default_factory=dict)
    # Last complete TA wishlist read: account, rows (target -> title), and removals held by a title collision.
    # Cleared on disk before any wishlist write.
    ta_wishlist: dict = field(default_factory=dict)


def load_state(path: Path) -> State:
    path = Path(path)
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return State()
    data = json.loads(raw)
    return State(
        mapping=data.get("mapping") or {},
        d2d=data.get("d2d") or {},
        ta_lists=data.get("ta_lists") or {},
        last_feed_count=data.get("last_feed_count"),
        ta_game_ids=data.get("ta_game_ids") or {},
        ta_wishlist=data.get("ta_wishlist") or {},
        last_failure=data.get("last_failure"),
        ta_collection=data.get("ta_collection") or {},
        collection=data.get("collection") or {},
        collection_unconfirmed=data.get("collection_unconfirmed") or {},
        collection_review=data.get("collection_review"),
        collection_360_review=data.get("collection_360_review"),
        library=data.get("library") or {},
        ta_requests=data.get("ta_requests") or {},
        ta_budget_task=data.get("ta_budget_task"),
        ta_login=data.get("ta_login") or {},
        outbox=data.get("outbox") or {},
    )


def save_state(path: Path, state: State) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(asdict(state), fh, indent=2, sort_keys=True)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except FileNotFoundError:
            pass
        raise
