"""One sync run: Xbox wishlist feed -> Deku Deals and TrueAchievements wishlists.

Order (each list is handled independently; a failure on one never blocks the other):
  1. load state, the feed (with its staleness / shrink guards) and the overrides: no login
     happens unless all three are sound;
  2. read the Deku wishlist and load the last complete TA wishlist for this account;
  3. refresh the Disc to Digital verdicts (Deku formats);
  4. resolve every Xbox item on every list: override, then the cached mapping (re-validated),
     then search plus a confident pick. A TrueAchievements lookup that found nothing to add is kept
     and reused without a request until it's due (daily for a released game, at the product's hour
     of the day; weekly before release, at its hour of the week), and a failed one backs off for hours;
  5. plan; 6. apply (dry run: nothing) adds, then updates, then removes, none started past the
     write deadline; 7. save state, report. SIGTERM stops the run, saves state and exits 1.
  8. the library step (`wsync.library`), once a day: Microsoft licences and orders -> TrueAchievements
     Game Collection adds and ownership fixes (its own dry run, LIBRARY_DRY_RUN);
  9. the Deku collection step (`wsync.collection`): TrueAchievements "Owned" Xbox games -> Deku
     collection, add-only.
  Steps 8 and 9 start after the wishlist step has finished and saved its state; their failures are
  issues of their own, and nothing in them can change what an earlier step did.
 10. the push step (`wsync.push`), last: the library reads recorded in the outbox go to the game library
     (GAME_LIBRARY_URL); off until it and GAME_LIBRARY_TOKEN are set. Never an issue, only warnings.

Safety rules beyond the planner's:
  - every Xbox item gets a Match on every list it is mirrored to; a failed lookup is
    "ambiguous", which pauses that list's removals, never "none";
  - a list whose read, login or matching phase fails makes no writes at all that run;
  - "candidates" for the ambiguity rule are results related to the item (`related`: their first
    two significant words agree, or the first one when either title has only one; leading
    articles skipped, numbers compared by value), plus any entry about to be removed that is
    related; unrelated full-text search noise doesn't count as a candidate;
  - nothing secret is logged or reported: every message passes through a scrubber that knows
    the configured secrets, and lookup failures are logged by exception class only;
  - every TrueAchievements request goes through the run's meter (`wsync.meter`). Held-back TA
    requests (`TAPaused`: a spent request budget) are never a failure: a step skips a unit of work
    the budget has no room for, and stops quietly where a request is refused. A paused TA list is
    left as `--only` leaves a disabled one: no TA writes, its problem tasks neither opened nor
    closed. One task a UTC day says the wishlist share or the day's ceiling is spent.
"""

from __future__ import annotations

import argparse
import hashlib
import logging
import random
import re
import time
from dataclasses import dataclass, field
from datetime import datetime, time as dtime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable
from urllib.parse import quote, quote_plus

from wsync import d2d, report
from wsync.collection import run_collection_step
from wsync.gamelib_collection import read_collection
from wsync.deku import AuthError as DekuAuthError
from wsync.deku import DekuClient, DekuItem
from wsync.feed import FeedError, XboxItem, check_count, is_dlc, load_feed
from wsync.flaresolverr import FlareSolverr, FlareSolverrError
from wsync.library import run_library_step
from wsync.meter import TAMeter
from wsync.match import Match, base_title, norm, pick, strip_edition_noise
from wsync.overrides import SKIP, OverridesError, load_collection_overrides, load_library_overrides, load_overrides
from wsync.plan import XBOX_PLATFORMS, Entry, ListPlan, Plan, Problem, build_plan, is_transient, transient
from wsync.push import PUSH_TIMEOUT, run_push_step
from wsync.state import State, load_state, save_state
from wsync.ta import AlreadyListed
from wsync.ta import AuthError as TAAuthError
from wsync.ta import TAClient, TAGame, TAPaused, choose_ta_page, excluded_page
from wsync.xbox import Http, UrllibHttp

log = logging.getLogger("wsync")

LISTS = ("deku", "ta")
COLLECTION = "collection"  # `--only collection`: the Deku collection step alone
LIBRARY = "library"  # `--only library`: the library step alone
PUSH = "push"  # `--only push`: the push step alone
LIBRARY_AFTER = dtime(12, 30)  # WSYNC_LIBRARY_AFTER's default (UTC): just after TA's own daily purchase import
LABEL = {"deku": "Deku Deals", "ta": "TrueAchievements"}
KIND = {"deku": "unmatched-deku", "ta": "unmatched-ta"}
MAX_LOOKUP_ERRORS = 3  # consecutive failed lookups on a list before the rest are skipped
MAX_PAGES = 4  # candidate pages fetched per item (TA pages cost 3-30 s each)
LOOKUP_REQUESTS = 4  # admission: the TA requests a wishlist item's lookup asks the day's budget for (a search, pages)
WRITE_RESERVE = 10  # admission: the wishlist-share requests a lookup leaves free for the TA adds, removes and re-read
RECHECK_RELEASED = timedelta(days=1)  # a kept TA lookup result of a released game is looked up again daily,
RECHECK_UNRELEASED = timedelta(days=7)  # of a game not out yet (feed kind other than "released") weekly,
RECHECK_AFTER = timedelta(days=1)  # never sooner than a day after the hour it was checked in
SLOTS_FROM = datetime(2001, 1, 1, tzinfo=timezone.utc)  # a Monday, 00:00 UTC: the re-check slots count from it
BACKOFF_MAX = timedelta(hours=24)  # a failing TA lookup waits 1, 2, 4 ... hours after each failure, at most this
WRITE_DEADLINE = 45 * 60.0  # the job's hard limit is 50 min: no write starts later than this
_FALSE = {"false", "0", "no", "off"}
_TA_SUFFIX = re.compile(r"\s*\((?:Xbox One|Xbox Series X\|S|Xbox 360|Windows|PC|Xbox)\)\s*$", re.I)
_DLC_WORDS = re.compile(
    r"[\s\-:–—]*\b(?:expansion pass|season pass|expansion|dlc|add-on|add on)\s*$", re.I
)
PLACEHOLDER = "pre-release placeholder page"  # TA: unreleased games have negative, unwritable ids
NO_XBOX_YET = "no Xbox listing on Deku Deals yet"  # Deku: an unreleased game listed for other platforms only
_PARENT_SPLIT = re.compile(r"\s+[-–—]\s+|:\s+")


class ConfigError(Exception):
    """The command line or environment can't be used."""


# --------------------------------------------------------------------------- configuration


@dataclass
class Config:
    feed: Path = Path("/feed/wishlist.json")
    state: Path = Path("/state/state.json")
    overrides: Path = Path("/config/overrides.json")
    deku_email: str = field(default="", repr=False)
    deku_password: str = field(default="", repr=False)
    deku_wishlist_id: str = field(default="", repr=False)
    ta_gamertag: str = field(default="", repr=False)
    ta_password: str = field(default="", repr=False)
    flaresolverr_url: str = ""
    vikunja_url: str = ""
    vikunja_token: str = field(default="", repr=False)
    apprise_url: str = field(default="", repr=False)
    dry_run: bool = True
    lists: tuple[str, ...] = LISTS
    collection: bool = True  # run the Deku collection step (off with --only deku|ta)
    collection_dry_run: bool = True  # COLLECTION_DRY_RUN; a dry run is always dry here too
    collection_360_dry_run: bool = True  # COLLECTION_360_DRY_RUN; a dry collection step is dry here too
    report: bool = True
    accept_feed_count: int | None = None
    feed_max_age: timedelta = timedelta(hours=6)
    match_budget: float = 35 * 60.0  # seconds of lookups before the rest wait for the next run
    write_deadline: float = WRITE_DEADLINE  # seconds into the run after which no write starts
    # WSYNC_TA_READ_AFTER (UTC): read the TA collection at the first run past this time each day
    # (just after TA's own daily purchase import); unset = at most once every 24 h.
    ta_read_after: dtime | None = None
    # WSYNC_TA_WISHLIST_MAX_AGE_DAYS: the stored TA wishlist plans a no-op only while its last live read is younger
    # than this; an older one is read live once, so a change made on TrueAchievements itself is repaired.
    ta_wishlist_max_age: timedelta = timedelta(days=7)
    library: bool = True  # run the library step (off with --only deku|ta|collection)
    library_dry_run: bool = True  # LIBRARY_DRY_RUN; a dry run is always dry here too
    library_after: dtime = LIBRARY_AFTER  # WSYNC_LIBRARY_AFTER (UTC): the daily pass starts at the first run past it
    xbox_refresh_token: str = field(default="", repr=False)  # XBOX_REFRESH_TOKEN: the Microsoft sign-in seed
    xbox_token: Path = Path("/state/xbox-token.json")  # WSYNC_XBOX_TOKEN: the rotating refresh token's file
    library_budget: int = 25  # WSYNC_LIBRARY_BUDGET: games written on TrueAchievements per run
    library_lookups: int = 10  # WSYNC_LIBRARY_LOOKUPS: games whose TrueAchievements pages are looked up per run
    library_lookups_per_day: int = 40  # WSYNC_LIBRARY_LOOKUPS_PER_DAY: the same per UTC day, across its runs
    ta_gap: float = 4.0  # WSYNC_TA_GAP: seconds from one TA request's start to the next
    ta_jitter: float = 3.0  # WSYNC_TA_JITTER: up to this many seconds more, at random
    ta_daily_budget: int = 300  # WSYNC_TA_DAILY_BUDGET: the day's TA request ceiling, clearances included
    ta_budget_wishlist: int = 80  # WSYNC_TA_BUDGET_WISHLIST: the wishlist and Disc to Digital steps' share
    ta_budget_library: int = 160  # WSYNC_TA_BUDGET_LIBRARY: the library step's share
    ta_budget_collection: int = 60  # WSYNC_TA_BUDGET_COLLECTION: the collection step's share
    ta_budget_other: int = 20  # WSYNC_TA_BUDGET_OTHER: requests made outside any step
    push: bool = True  # run the push step (off with --only deku|ta); it is off anyway until both settings below are set
    game_library_push_ta: bool = True  # GAME_LIBRARY_PUSH_TA: include TA reads in the library push
    game_library_url: str | None = None  # GAME_LIBRARY_URL: the game library service's base URL
    game_library_token: str | None = field(default=None, repr=False)  # GAME_LIBRARY_TOKEN: its ingest token

    collection_source: str = "trueachievements"
    game_library_read_token: str | None = field(default=None, repr=False)

    @property
    def state_dir(self) -> Path:
        return Path(self.state).parent

    def secrets(self) -> list[str]:
        """Every configured secret, in the forms it might take in a URL or message."""
        out: set[str] = set()
        for value in (self.deku_email, self.deku_password, self.deku_wishlist_id, self.ta_gamertag,
                      self.ta_password, self.vikunja_token, self.apprise_url, self.xbox_refresh_token,
                      self.game_library_token or "", self.game_library_read_token or ""):
            out |= secret_forms(value)
        return sorted(out, key=len, reverse=True)

    def missing(self) -> list[str]:
        need = []
        if "deku" in self.lists or self.collection:
            need += [("DEKU_EMAIL", self.deku_email), ("DEKU_PASSWORD", self.deku_password),
                     ("DEKU_WISHLIST_ID", self.deku_wishlist_id)]
        if "ta" in self.lists or (self.collection and self.collection_source == "trueachievements") or self.library:
            need += [("TA_GAMERTAG", self.ta_gamertag), ("TA_PASSWORD", self.ta_password)]
        if self.lists or self.library or (self.collection and self.collection_source == "trueachievements"):
            need.append(("FLARESOLVERR_URL", self.flaresolverr_url))
        if self.report:
            need += [("VIKUNJA_URL", self.vikunja_url), ("VIKUNJA_TOKEN", self.vikunja_token),
                     ("APPRISE_URL", self.apprise_url)]
        return [name for name, value in need if not value]


def secret_forms(value: str) -> set[str]:
    """A secret as it may appear in a URL or a message: as is, URL-quoted, form-quoted, spaces as '+'."""
    if not value:
        return set()
    return {value, quote(value, safe=""), quote_plus(value), value.replace(" ", "+")}


def _utc_time(env, name: str) -> dtime | None:
    raw = (env.get(name) or "").strip()
    if not raw:
        return None
    m = re.fullmatch(r"(\d{1,2}):(\d{2})", raw)
    if not m or int(m.group(1)) > 23 or int(m.group(2)) > 59:
        raise ConfigError(f"{name} must be HH:MM (UTC)")
    return dtime(int(m.group(1)), int(m.group(2)))


def _int_env(env, name: str) -> int | None:
    raw = (env.get(name) or "").strip()
    if not raw:
        return None
    try:
        return int(raw)
    except ValueError:
        raise ConfigError(f"{name} must be a whole number") from None


def _count_env(env, name: str, default: int) -> int:
    """A count (0 or more) from the environment; `default` when unset or empty."""
    value = _int_env(env, name)
    if value is None:
        return default
    if value < 0:
        raise ConfigError(f"{name} must be 0 or more")
    return value


def _seconds_env(env, name: str, default: float) -> float:
    """Seconds (0 or more) from the environment; `default` when unset or empty."""
    raw = (env.get(name) or "").strip()
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError:
        raise ConfigError(f"{name} must be a number") from None
    if value < 0 or value != value:
        raise ConfigError(f"{name} must be 0 or more")
    return value


MAX_DAYS = 36500.0  # a hundred years: anything longer is a typo, not a setting


def _days_env(env, name: str, default: timedelta) -> timedelta:
    """Days (0 to MAX_DAYS, fractions allowed) from the environment; `default` when unset or empty."""
    if not (env.get(name) or "").strip():
        return default
    value = _seconds_env(env, name, 0.0)  # a number, 0 or more, not NaN
    if value > MAX_DAYS:  # also inf, which timedelta can't hold
        raise ConfigError(f"{name} must be at most {MAX_DAYS:.0f} days")
    return timedelta(days=value)


def _lists_env(env) -> tuple[str, ...]:
    """WSYNC_LISTS: the lists the wishlist mirror writes, comma-separated (``deku``, ``ta``).

    Unset or blank means both; ``none`` switches the mirror off, so the feed is never read and
    only the collection, library and push steps run. ``--only`` overrides it.
    """
    raw = (env.get("WSYNC_LISTS") or "").strip().lower()
    if not raw:
        return LISTS
    if raw == "none":
        return ()
    names = {name.strip() for name in raw.split(",")}
    if not names <= set(LISTS):
        raise ConfigError(f"WSYNC_LISTS must be 'none' or a comma-separated subset of {', '.join(LISTS)}")
    return tuple(name for name in LISTS if name in names)


def config_from(argv: list[str], env) -> Config:
    p = argparse.ArgumentParser(
        prog="python -m wsync",
        description="Mirror the Xbox wishlist feed onto Deku Deals and TrueAchievements.",
    )
    p.add_argument("--only", choices=(*LISTS, COLLECTION, LIBRARY, PUSH),
                   help="sync one list only, or run only the Deku collection step, the library step or the push step")
    mode = p.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", dest="mode", action="store_const", const="dry",
                      help="plan only, write nothing (overrides DRY_RUN)")
    mode.add_argument("--apply", dest="mode", action="store_const", const="apply",
                      help="write the changes (overrides DRY_RUN)")
    p.add_argument("--no-report", action="store_true",
                   help="no Vikunja tasks or Apprise notifications; the plan is only logged")
    p.add_argument("--accept-feed-count", type=int, metavar="N",
                   help="accept a feed of exactly N items despite the shrink guard")
    a = p.parse_args(argv)

    if a.mode:
        dry = a.mode == "dry"
    else:
        dry = (env.get("DRY_RUN") or "true").strip().lower() not in _FALSE
    collection_dry = dry or (env.get("COLLECTION_DRY_RUN") or "true").strip().lower() not in _FALSE
    collection_360_dry = collection_dry or (env.get("COLLECTION_360_DRY_RUN") or "true").strip().lower() not in _FALSE
    library_dry = dry or (env.get("LIBRARY_DRY_RUN") or "true").strip().lower() not in _FALSE
    library_after = _utc_time(env, "WSYNC_LIBRARY_AFTER")
    accept = a.accept_feed_count if a.accept_feed_count is not None else _int_env(env, "WSYNC_ACCEPT_FEED_COUNT")
    hours = (env.get("WSYNC_FEED_MAX_AGE_HOURS") or "").strip()
    try:
        max_age = timedelta(hours=float(hours)) if hours else timedelta(hours=6)
    except ValueError:
        raise ConfigError("WSYNC_FEED_MAX_AGE_HOURS must be a number") from None
    return Config(
        feed=Path(env.get("WSYNC_FEED") or "/feed/wishlist.json"),
        state=Path(env.get("WSYNC_STATE") or "/state/state.json"),
        overrides=Path(env.get("WSYNC_OVERRIDES") or "/config/overrides.json"),
        deku_email=env.get("DEKU_EMAIL", ""),
        deku_password=env.get("DEKU_PASSWORD", ""),
        deku_wishlist_id=env.get("DEKU_WISHLIST_ID", ""),
        ta_gamertag=env.get("TA_GAMERTAG", ""),
        ta_password=env.get("TA_PASSWORD", ""),
        flaresolverr_url=env.get("FLARESOLVERR_URL", ""),
        vikunja_url=env.get("VIKUNJA_URL", ""),
        vikunja_token=env.get("VIKUNJA_TOKEN", ""),
        apprise_url=env.get("APPRISE_URL", ""),
        dry_run=dry,
        lists=() if a.only in (COLLECTION, LIBRARY, PUSH) else (a.only,) if a.only else _lists_env(env),
        collection=a.only in (None, COLLECTION),
        collection_dry_run=collection_dry,
        collection_source=(env.get("COLLECTION_SOURCE") or "trueachievements").strip().lower(),
        game_library_read_token=(env.get("GAME_LIBRARY_READ_TOKEN") or "").strip() or None,
        collection_360_dry_run=collection_360_dry,
        report=not a.no_report,
        accept_feed_count=accept,
        feed_max_age=max_age,
        ta_read_after=_utc_time(env, "WSYNC_TA_READ_AFTER"),
        ta_wishlist_max_age=_days_env(env, "WSYNC_TA_WISHLIST_MAX_AGE_DAYS", Config.ta_wishlist_max_age),
        library=a.only in (None, LIBRARY),
        library_dry_run=library_dry,
        library_after=library_after if library_after is not None else LIBRARY_AFTER,
        xbox_refresh_token=(env.get("XBOX_REFRESH_TOKEN") or "").strip(),
        xbox_token=Path(env.get("WSYNC_XBOX_TOKEN") or "/state/xbox-token.json"),
        library_budget=_count_env(env, "WSYNC_LIBRARY_BUDGET", Config.library_budget),
        library_lookups=_count_env(env, "WSYNC_LIBRARY_LOOKUPS", Config.library_lookups),
        library_lookups_per_day=_count_env(env, "WSYNC_LIBRARY_LOOKUPS_PER_DAY", Config.library_lookups_per_day),
        ta_gap=_seconds_env(env, "WSYNC_TA_GAP", Config.ta_gap),
        ta_jitter=_seconds_env(env, "WSYNC_TA_JITTER", Config.ta_jitter),
        ta_daily_budget=_count_env(env, "WSYNC_TA_DAILY_BUDGET", Config.ta_daily_budget),
        ta_budget_wishlist=_count_env(env, "WSYNC_TA_BUDGET_WISHLIST", Config.ta_budget_wishlist),
        ta_budget_library=_count_env(env, "WSYNC_TA_BUDGET_LIBRARY", Config.ta_budget_library),
        ta_budget_collection=_count_env(env, "WSYNC_TA_BUDGET_COLLECTION", Config.ta_budget_collection),
        ta_budget_other=_count_env(env, "WSYNC_TA_BUDGET_OTHER", Config.ta_budget_other),
        push=a.only not in LISTS,
        game_library_push_ta=(env.get("GAME_LIBRARY_PUSH_TA") or "true").strip().lower() not in _FALSE,
        game_library_url=(env.get("GAME_LIBRARY_URL") or "").strip() or None,
        game_library_token=(env.get("GAME_LIBRARY_TOKEN") or "").strip() or None,
    )


# --------------------------------------------------------------------------- redaction


class Scrubber:
    """Replaces every known secret in a text with <redacted>. `add` takes the secrets met during the run (the
    Microsoft tokens the moment they exist, the XUID), in the forms `Config.secrets()` lists."""

    def __init__(self, secrets=()):
        self._secrets: set[str] = {s for s in secrets if s}
        self._compile()

    def add(self, *values: str) -> None:
        new: set[str] = set()
        for value in values:
            new |= secret_forms(value)
        if new - self._secrets:
            self._secrets |= new
            self._compile()

    def _compile(self) -> None:
        longest_first = sorted(self._secrets, key=len, reverse=True)
        self._re = re.compile("|".join(re.escape(s) for s in longest_first), re.I) if longest_first else None

    def __call__(self, text) -> str:
        text = str(text)
        return self._re.sub("<redacted>", text) if self._re else text


class RedactingFilter(logging.Filter):
    """Handler filter: scrub known secrets from every formatted record (defence in depth). Given the run's
    Scrubber, it also redacts the secrets the run adds to it."""

    def __init__(self, secrets: Scrubber | list[str]):
        super().__init__()
        self._scrub = secrets if isinstance(secrets, Scrubber) else Scrubber(secrets)

    def filter(self, record: logging.LogRecord) -> bool:
        record.msg, record.args = self._scrub(record.getMessage()), None
        return True


# --------------------------------------------------------------------------- reporting


class NullReporter:
    """--no-report: nothing leaves the process; the plan is only logged."""

    def sync_problems(self, problems, keep_kinds, keep_keys=frozenset()) -> None:
        pass

    def plan_review(self, plan, *, dry_run) -> bool:
        return False

    def collection_review(self, body, *, dry_run) -> bool:
        return False

    def collection_360_review(self, body) -> bool:
        return False

    def library_task(self, key, title, body) -> bool:
        return False

    def ta_budget_task(self, body) -> bool:
        return False

    def notify(self, title, body) -> None:
        pass


class LiveReporter:
    def __init__(self, cfg: Config):
        self._vk = report.Vikunja(cfg.vikunja_url, cfg.vikunja_token)
        self._apprise = cfg.apprise_url

    def sync_problems(self, problems, keep_kinds, keep_keys=frozenset()) -> None:
        report.sync_problem_tasks(self._vk, problems, keep_kinds, keep_keys)

    def plan_review(self, plan, *, dry_run) -> bool:
        return report.plan_review_task(self._vk, plan, dry_run=dry_run)

    def collection_review(self, body, *, dry_run) -> bool:
        return report.collection_review_task(self._vk, body, dry_run=dry_run)

    def collection_360_review(self, body) -> bool:
        return report.collection_360_review_task(self._vk, body)

    def library_task(self, key, title, body) -> bool:
        return report.library_task(self._vk, key, title, body)

    def ta_budget_task(self, body) -> bool:
        return report.ta_budget_task(self._vk, body)

    def notify(self, title, body) -> None:
        report.notify(self._apprise, title, body)


# --------------------------------------------------------------------------- dependencies


def _make_deku(cfg: Config) -> DekuClient:
    return DekuClient(cfg.deku_email, cfg.deku_password, cfg.deku_wishlist_id, cfg.state_dir / "deku-session")


def _make_ta(cfg: Config, game_ids: dict[str, int], meter: TAMeter | None = None,
             login_guard=None) -> TAClient:
    return TAClient(cfg.ta_gamertag, cfg.ta_password, FlareSolverr(cfg.flaresolverr_url),
                    cfg.state_dir / "ta-session", game_ids=game_ids, meter=meter, login_guard=login_guard)


class LoginGuard:
    """The login back-off, kept in `state.ta_login`: after a failed login none is tried for 24 h while the TA password
    and the session file (its mtime) are unchanged. A new password or session file, or a login that works, ends it.
    One issue per episode (the first failure), not per run. Only the fingerprint's hash is stored."""

    HOLD = timedelta(hours=24)

    def __init__(self, run: "_Run"):
        self._run = run

    def _fingerprint(self) -> str:
        cfg = self._run.cfg
        try:
            mtime = (cfg.state_dir / "ta-session").stat().st_mtime_ns
        except OSError:
            mtime = "none"
        return hashlib.sha256(f"{cfg.ta_password}\0{mtime}".encode()).hexdigest()

    def allowed(self) -> bool:
        st = self._run.state.ta_login
        if not st or st.get("fingerprint") != self._fingerprint():
            return True
        return self._run.deps.now() - datetime.fromisoformat(st["failed"]) >= self.HOLD

    def failed(self, exc: Exception) -> None:
        run, fp = self._run, self._fingerprint()
        prior = run.state.ta_login
        issued = bool(prior) and prior.get("fingerprint") == fp and bool(prior.get("issued"))
        run.state.ta_login = {"failed": run.deps.now().isoformat(), "fingerprint": fp, "issued": True}
        if not issued:
            at = run.deps.now().astimezone(timezone.utc)
            run.issue(f"TrueAchievements login failing since {at:%Y-%m-%d %H:%M} UTC; TA steps paused until "
                      f"{at + self.HOLD:%Y-%m-%d %H:%M} UTC (sooner with a new password or session file)")

    def succeeded(self) -> None:
        self._run.state.ta_login = {}


def _make_reporter(cfg: Config):
    return LiveReporter(cfg) if cfg.report else NullReporter()


@dataclass
class Deps:
    make_deku: Callable[[Config], Any] = _make_deku
    make_ta: Callable[[Config, dict, Any, Any], Any] = _make_ta  # (cfg, game ids, the run's meter, its login guard)
    make_reporter: Callable[[Config], Any] = _make_reporter
    refresh_verdicts: Callable = d2d.refresh_verdicts
    http_get: Callable | None = None  # XCT transport; None = d2d's default
    now: Callable[[], datetime] = lambda: datetime.now(timezone.utc)
    monotonic: Callable[[], float] = time.monotonic
    sleep: Callable[[float], None] = time.sleep  # the collection step's pacing, and the TA meter's
    rand: Callable[[], float] = random.random  # the TA meter's jitter
    make_xbox_http: Callable[[], Http] = UrllibHttp  # the library step's Microsoft transport
    make_gamelib_http: Callable[[], Http] = lambda: UrllibHttp(PUSH_TIMEOUT)  # the push step's game library transport


# --------------------------------------------------------------------------- title helpers


def _query(title: str) -> str:
    # Drop the symbols outright: replacing them with a space turns "Batman™:" into "Batman :",
    # which TrueAchievements' search no longer matches.
    return " ".join(re.sub("[™®©]", "", title).split())


def _subtitles(title: str) -> list[str]:
    """The colon/dash-separated parts of a title with at least two words, for a fallback search
    when the full title finds nothing (TrueAchievements' search can't match "Δ" or "Delta",
    but "Snake Eater" finds "Metal Gear Solid Δ: Snake Eater")."""
    parts = [p.strip() for p in re.split(r"\s*(?::|\s[-–—]\s)\s*", _query(title))]
    return [p for p in parts if len(p.split()) >= 2 and norm(p) != norm(title)]


def _strip_suffix(title: str) -> str:
    return _TA_SUFFIX.sub("", title)


_ARTICLES = frozenset({"the", "a", "an"})
_ROMAN = {r: str(n) for n, r in enumerate(
    "i ii iii iv v vi vii viii ix x xi xii xiii xiv xv xvi xvii xviii xix xx".split(), start=1)}


def _canon(word: str) -> str:
    """Numbers compare by value: "vii" ~ "7", "40k" ~ "40000"."""
    if word in _ROMAN:
        return _ROMAN[word]
    m = re.fullmatch(r"(\d+)k", word)
    return str(int(m.group(1)) * 1000) if m else word


def significant_words(title: str) -> list[str]:
    """`base_title` words without leading articles, numbers canonical ("40,000" is one word)."""
    text = re.sub(r"(?<=\d),(?=\d{3}\b)", "", _strip_suffix(title))
    words = base_title(text).split()
    while words and words[0] in _ARTICLES:
        words = words[1:]
    return [_canon(w) for w in words]


def related(a: str, b: str) -> bool:
    """Candidate test for the ambiguity rule: the first two significant words agree (the first
    one when either title has only one). "Persona 4 Revival" ~ "Persona 4 Golden" and "Warhammer
    40,000: ..." ~ "Warhammer 40K: ...", but not "Persona 6" ~ "Persona 5 Royal". A publisher
    prefix defeats it: "Tom Clancy's The Division 2" is not related to "The Division 2".
    """
    x, y = significant_words(a), significant_words(b)
    k = min(2, len(x), len(y))
    return k > 0 and x[:k] == y[:k]


def exact_hits(title: str, results: list[tuple[str, str]]) -> list[tuple[str, str]]:
    """Results equal to the title by `norm`, else by `base_title` (pick's two tiers)."""
    for key in (norm, base_title):
        want = key(title)
        hits = [(t, s) for t, s in results if want and key(_strip_suffix(t)) == want]
        if hits:
            return hits
    return []


def parent_titles(title: str) -> list[str]:
    """Plausible base-game titles for a DLC title, most specific first."""
    out: list[str] = []
    bare = _DLC_WORDS.sub("", title).strip(" -:–—")
    if bare and norm(bare) != norm(title):
        out.append(bare)
    for m in reversed(list(_PARENT_SPLIT.finditer(title))):
        out.append(title[: m.start()].strip())
    seen: set[str] = set()
    return [t for t in out if t and not (norm(t) in seen or seen.add(norm(t)))]


def _ta_key(game_id: int, dlc_id: int = 0) -> str:
    return str(game_id) if not dlc_id else f"{game_id}:{dlc_id}"


def _ta_ids(key: str) -> tuple[int, int]:
    game, _, dlc = key.partition(":")
    return int(game), int(dlc or 0)


def _ta_lookup_key(item: XboxItem, ov: dict, *, matched: bool = False) -> list:
    """Exact edition titles can identify different matches. Misses keep their existing base-title retry schedule."""
    override = {k: ov[k] for k in ("ta", "ta_dlc") if ov.get(k)}
    title = norm(item.title) if matched else base_title(item.title)
    return [title, item.kind, item.product_kind, override or None]


def _pid_hash(pid: str) -> int:
    return int(hashlib.sha256(pid.encode()).hexdigest(), 16)


def hour_slot(pid: str) -> int:
    """The product's hour of the day (UTC) for its daily TA re-checks, so that they spread over the day."""
    return _pid_hash(pid) % 24


def week_slot(pid: str) -> int:
    """The product's hour of the week (0 = Monday 00:00 UTC) for its weekly TA re-checks, so that they spread over the
    week. It falls in the product's `hour_slot` (24 divides 168): a game keeps its hour of the day once released."""
    return _pid_hash(pid) % 168


def recheck_due(pid: str, kind: str, checked: datetime) -> datetime:
    """When a kept TA lookup result is looked up again: at the start of the product's first slot at least a day after
    the hour it was checked in. A released game's slot comes daily (`hour_slot`); the slot of a game not out yet comes
    weekly (`week_slot`). A re-check made in the slot is due again exactly a period later; after a check outside the
    slot the first re-check comes 1-2 days later (released) or 1-8 days later (not out yet). Weekly slots spread the
    games first looked up in one run (a deploy, say) over the week, instead of bringing them all back on one day."""
    if kind == "released":
        period, first = RECHECK_RELEASED, SLOTS_FROM + timedelta(hours=hour_slot(pid))
    else:
        period, first = RECHECK_UNRELEASED, SLOTS_FROM + timedelta(hours=week_slot(pid))
    earliest = checked.astimezone(timezone.utc).replace(minute=0, second=0, microsecond=0) + RECHECK_AFTER
    return first + period * -((first - earliest) // period)  # the first slot start at or after `earliest`


def _utc(value) -> datetime | None:
    """A stored ISO time as an aware UTC datetime; None when it isn't one."""
    try:
        t = datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return None
    return (t if t.tzinfo else t.replace(tzinfo=timezone.utc)).astimezone(timezone.utc)


def _err(e: BaseException) -> str:
    text = str(e)
    return f"{type(e).__name__}: {text}" if text else type(e).__name__


def _fmt_plats(platforms) -> str:
    return "+".join(sorted(platforms)) or "none"


def _pause(lp: ListPlan, reason: str) -> None:
    if lp.removes:
        lp.paused_removes = lp.paused_removes + lp.removes
        lp.removes = []
    lp.pause_reason = f"{lp.pause_reason}; {reason}" if lp.pause_reason else reason


HIDDEN_DETAIL = "already on the Deku wishlist but hidden from the share page"


def failure_digest(issues: list[str]) -> str:
    """Identity of a failure: the sorted issue texts with numbers blanked ("7.3 h old" ~ "8.3 h old")."""
    text = "\n".join(sorted({re.sub(r"\d+", "#", i) for i in issues}))
    return hashlib.sha256(text.encode()).hexdigest()


def _is_empty(plan: Plan) -> bool:
    return not any(lp.adds or lp.removes or lp.updates or lp.paused_removes for lp in (plan.deku, plan.ta))


# --------------------------------------------------------------------------- the run


class _Deferred(Exception):
    """A lookup that needs a search, after the run's lookup time budget is spent."""


class _NoRoom(Exception):
    """A TA lookup the day's TA request budget has no room for, the writes' reserve kept (admission): it waits,
    nothing is sent."""


@dataclass
class _List:
    name: str
    enabled: bool
    items: list[XboxItem]
    client: Any = None
    current: dict[str, Entry] | None = None
    matches: dict[str, Match] = field(default_factory=dict)
    failed: str | None = None  # set: no writes at all on this list this run
    paused: str | None = None  # set (with `failed`): TA requests held back; left as --only leaves a disabled list
    pause: list[str] = field(default_factory=list)  # reasons to make no removals
    errors: int = 0
    stop: str | None = None  # set: remaining lookups are skipped (ambiguous)
    deferred: int = 0
    no_room: int = 0  # lookups the day's TA request budget had no room for

    @property
    def active(self) -> bool:
        return self.enabled and self.failed is None and self.client is not None and self.current is not None

    @property
    def label(self) -> str:
        return LABEL[self.name]


class Terminated(BaseException):
    """SIGTERM arrived (the job's deadline, or the pod is being stopped).

    A BaseException, so the per-item `except Exception` handlers never swallow it.
    """


class _Run:
    def __init__(self, cfg: Config, deps: Deps, scrub: Scrubber | None = None):
        self.cfg, self.deps = cfg, deps
        self.scrub = scrub if scrub is not None else Scrubber(cfg.secrets())
        self.issues: list[str] = []
        self.reporter: Any = NullReporter()
        self.start = deps.monotonic()
        self.state = State()
        self.ta_account = hashlib.sha256(cfg.ta_gamertag.strip().casefold().encode()).hexdigest()
        self.overrides: dict[str, dict] = {}
        self.deku_items: dict[str, DekuItem] = {}
        self._clients: dict[str, Any] = {}
        self.state_ok = False  # the state file loaded; only then may it be written back
        self.feed_count: int | None = None
        self.keep_keys: set[str] = set()
        self.late_writes = 0
        self.ta_client: Any = None
        self.meter: TAMeter | None = None  # built once the state has loaded; every TA client shares it
        # The library step's TA collection read in this run, (read time, rows), and whether the library has started a
        # TA write in this run since: without one, the Deku collection step takes that read as its own (no second read)
        self.library_read: tuple[datetime, list] | None = None
        self.library_wrote = False

    # ---- logging

    def say(self, msg: str, level: int = logging.INFO) -> None:
        log.log(level, "%s", self.scrub(msg))

    def issue(self, msg: str) -> None:
        msg = self.scrub(msg)
        self.issues.append(msg)
        log.error("%s", msg)

    def notify(self, title: str, body: str) -> None:
        try:
            self.reporter.notify(self.scrub(title), self.scrub(body))
        except Exception as e:  # noqa: BLE001 - a notification must never take the run down
            self.say(f"notification failed ({type(e).__name__})", logging.WARNING)

    def fail(self) -> int:
        return self._finish()

    def sleep(self, seconds: float) -> None:
        self.deps.sleep(seconds)

    def checkpoint(self) -> None:
        """Save the state now (the collection step's write-ahead before an add). Raises on failure."""
        save_state(self.cfg.state, self.state)

    def past_deadline(self) -> bool:
        return self.deps.monotonic() - self.start > self.cfg.write_deadline

    def write_time_left(self) -> float:
        """Seconds until the write deadline (negative once past it)."""
        return self.cfg.write_deadline - (self.deps.monotonic() - self.start)

    @property
    def collection_dry(self) -> bool:
        return self.cfg.dry_run or self.cfg.collection_dry_run

    @property
    def collection_360_dry(self) -> bool:
        """Xbox 360 games are listed, never added (COLLECTION_360_DRY_RUN, or the whole step dry)."""
        return self.collection_dry or self.cfg.collection_360_dry_run

    @property
    def library_dry(self) -> bool:
        return self.cfg.dry_run or self.cfg.library_dry_run

    def _utc_day(self) -> str:
        return self.deps.now().astimezone(timezone.utc).strftime("%Y-%m-%d")

    def _make_meter(self) -> TAMeter:
        cfg = self.cfg
        budgets = {"wishlist": cfg.ta_budget_wishlist, "library": cfg.ta_budget_library,
                   "collection": cfg.ta_budget_collection, "other": cfg.ta_budget_other}
        return TAMeter(self.state.ta_requests, budgets=budgets, ceiling=cfg.ta_daily_budget, gap=cfg.ta_gap,
                       jitter=cfg.ta_jitter, clock=self.deps.monotonic, sleep=self.deps.sleep,
                       rand=self.deps.rand, today=self._utc_day)

    def _make_ta(self):
        return self.deps.make_ta(self.cfg, dict(self.state.ta_game_ids), self.meter, LoginGuard(self))

    def ta_admit(self, n: int, step: str | None = None) -> bool:
        """Admission control: does the day's TA request budget have room for `n` more requests under the step (default:
        the running one; its share and the ceiling)? Counts nothing. A step asks before a unit of several requests and
        skips the unit quietly when it doesn't fit; without a meter there is always room."""
        return self.meter is None or self.meter.admit(n, step)

    def _ta_budget(self) -> None:
        """The day's spent shares are a warning; while the wishlist share or the day's ceiling is spent, one task a
        UTC day (with one ping) says so, until the first run of a later day that has room closes it. Not an issue:
        every step stopped quietly. A task that couldn't be written is one, and is retried at the next run, as is
        everything in a run without a reporter (--no-report)."""
        usage = [(s, *self.meter.usage(s)) for s in self.meter.spent()]
        if usage:
            self.say("ta budget: spent today: " + ", ".join(f"{s} {used}/{limit}" for s, used, limit in usage)
                     + "; the work waits for 00:00 UTC", logging.WARNING)
        if isinstance(self.reporter, NullReporter):
            return
        day, opened = self._utc_day(), self.state.ta_budget_task
        paused = [u for u in usage if u[0] in ("wishlist", "ceiling")]
        if paused and opened != day:
            body = report.ta_budget_body(day, paused)
            try:
                self.reporter.ta_budget_task(self.scrub(body))
            except Exception as e:  # noqa: BLE001
                self.issue(f"Vikunja TA request budget task not updated ({type(e).__name__})")
                return
            self.state.ta_budget_task = day
            self.notify(report.TA_BUDGET_TITLE,
                        f"{body.splitlines()[0]}\nSee the task in Vikunja (Wishlist Sync).")
        elif not paused and opened is not None and opened != day:
            try:
                self.reporter.ta_budget_task(None)
            except Exception as e:  # noqa: BLE001
                self.issue(f"Vikunja TA request budget task not closed ({type(e).__name__})")
                return
            self.state.ta_budget_task = None
            self.say("ta budget: room again today; the request budget task is closed")

    def _finish(self) -> int:
        """Exit code; the failure ping goes out only when the set of issues changed since last run."""
        if self.meter is not None:
            self.say(f"ta requests: {self.meter.summary()}")
            if self.state_ok:  # the counts are the day's ledger: keep them even when no step saved last
                try:
                    save_state(self.cfg.state, self.state)
                except Exception as e:  # noqa: BLE001
                    self.say(f"state not saved ({type(e).__name__})", logging.ERROR)
        digest = failure_digest(self.issues) if self.issues else None
        if digest is not None:
            if self.state_ok and self.state.last_failure == digest:
                self.say("failure unchanged since the last run; not notifying again", logging.WARNING)
            else:
                self.notify("Wishlist sync failed", "\n".join(f"- {i}" for i in self.issues))
        if self.state_ok and self.state.last_failure != digest:
            self.state.last_failure = digest
            try:
                save_state(self.cfg.state, self.state)
            except Exception as e:  # noqa: BLE001
                self.say(f"state not saved ({type(e).__name__})", logging.ERROR)
        if digest is None:
            self.say("wsync finished: ok")
            return 0
        return 1

    # ---- entry

    def go(self) -> int:
        try:
            try:
                self.reporter = self.deps.make_reporter(self.cfg)
            except Exception as e:  # noqa: BLE001
                self.issue(f"reporting setup failed ({type(e).__name__}); continuing without it")
                self.reporter = NullReporter()
            try:
                return self._go()
            except Exception as e:  # noqa: BLE001 - anything unexpected still fails loudly, once
                self.issue(f"run aborted by an unexpected error: {_err(e)}")
                return self.fail()
        except Terminated:
            return self._terminated()

    def _terminated(self) -> int:
        """SIGTERM: no further writes; keep what this run learned (lookups, TA game ids), exit 1."""
        self.issue("run stopped by SIGTERM (job deadline or shutdown); remaining work waits for the next run")
        if self.state_ok:
            if self.ta_client is not None:
                ids = getattr(self.ta_client, "game_ids", {}) or {}
                self.state.ta_game_ids = {k: v for k, v in ids.items() if isinstance(v, int) and v > 0}
            try:
                save_state(self.cfg.state, self.state)
            except Exception as e:  # noqa: BLE001
                self.say(f"state not saved ({type(e).__name__})", logging.ERROR)
        return self.fail()

    def _go(self) -> int:
        cfg = self.cfg
        step = ("off" if not cfg.collection else "DRY RUN" if self.collection_dry
                else "APPLY, Xbox 360 games DRY RUN" if self.collection_360_dry else "APPLY")
        library = "off" if not cfg.library else "DRY RUN" if self.library_dry else "APPLY"
        self.say(f"wsync starting: {'DRY RUN (no writes)' if cfg.dry_run else 'APPLY'}, "
                 f"lists: {', '.join(cfg.lists) or 'none'}; library step: {library}; Deku collection step: {step}")
        missing = cfg.missing()
        if missing:
            self.issue(f"missing configuration: {', '.join(missing)}")
            return self.fail()

        try:
            self.state = load_state(cfg.state)
            self.state_ok = True
        except Exception as e:  # noqa: BLE001 - corrupt JSON surfaces as several error types
            self.issue(f"state file unreadable ({type(e).__name__}); fix or delete {cfg.state}")
            return self.fail()
        self.meter = self._make_meter()
        if cfg.lists:
            with self.meter.step_as("wishlist"):
                self._wishlist()
        if cfg.library:
            with self.meter.step_as("library"):
                self._library()
        if cfg.collection:
            with self.meter.step_as("collection"):
                self._collection()
        if cfg.push:
            self._push()
        self._ta_budget()
        return self._finish()

    def _wishlist(self) -> None:
        """Steps 1-7: the wishlist mirror. Its failures are recorded as issues; it never raises them."""
        cfg = self.cfg
        # 1. feed, overrides: both sound before any login (the state is already loaded)
        try:
            items = self._load_feed()
        except FeedError as e:
            self.issue(f"feed rejected, nothing written: {e}")
            return
        try:
            self.overrides = load_overrides(cfg.overrides)
        except OverridesError as e:
            self.issue(f"overrides rejected, nothing written: {e}")
            return
        self.say(f"feed: {len(items)} items; overrides: {len(self.overrides)}")

        lists = {
            name: _List(name, name in cfg.lists,
                        [i for i in items if self.overrides.get(i.product_id, {}).get(name) != SKIP])
            for name in LISTS
        }
        for name, lst in lists.items():
            for i in items:
                if self.overrides.get(i.product_id, {}).get(name) == SKIP:
                    self.say(f"{name}: skipped by override: {i.title}")

        # 2. clients and wishlists
        deku, ta = lists["deku"], lists["ta"]
        if deku.enabled:
            try:
                deku.client = self.deps.make_deku(cfg)
            except Exception as e:  # noqa: BLE001
                deku.failed = f"client setup failed ({type(e).__name__})"
                self.issue(f"{deku.label}: {deku.failed}")
        ta_client = None
        if ta.enabled or deku.enabled:  # Deku needs TA's D2D lists
            try:
                ta_client = self._make_ta()
            except Exception as e:  # noqa: BLE001
                self.issue(f"{ta.label}: client setup failed ({type(e).__name__})")
                ta.failed = "client setup failed"
        self.ta_client = ta_client
        ta.client = ta_client if ta.enabled else None
        self._clients = {"deku": deku.client, "ta": ta.client}
        self._read(deku, with_platforms=True)
        if ta.enabled and ta.client is not None and not ta.failed and not self.ta_admit(1):
            self._paused(ta, "no room left in the day's TrueAchievements request budget")
        cached_ta = self._load_ta_wishlist(ta)

        # 3. Disc to Digital verdicts (only Deku formats use them)
        verdicts: dict[str, str | None] = {}
        d2d_ok = True
        if deku.active:
            verdicts, d2d_ok = self._verdicts(deku.items, ta_client)

        # 4. matching
        if deku.active:
            self._match(deku, self._deku_resolve)
            self._related_to_stale(deku)
        if ta.active:  # stored TA results are reused without a request; a failed lookup backs off, not retried at once
            self._match(ta, self._ta_resolve, reuse=self._ta_reused, failed=self._ta_failed,
                        retry=lambda e: isinstance(e, FlareSolverrError))

        # 5. plan
        ta_plan, held_removals = self._plan_ta(ta, cached_ta)
        plan = self._plan(lists, verdicts, d2d_ok, ta_plan)
        self._log_plan(plan)

        # 6. apply
        applied = Plan()
        if not cfg.dry_run:
            if deku.active:
                self._apply_deku(deku, plan.deku, applied.deku)
            if ta.active:
                self._apply_ta(ta, plan.ta, applied.ta)

        # 7. state, then reporting
        if ta.active and self.state.ta_wishlist and (not cached_ta or not cfg.dry_run):
            self.state.ta_wishlist["held"] = held_removals
        self._save_state(items, lists, ta_client)
        keep = {KIND[n] for n, lst in lists.items() if not lst.active}
        if not deku.active or not d2d_ok:
            keep.add("d2d-disputed")
        self._report(plan, applied, keep)

    # ---- 8. the library step

    def _library(self) -> None:
        """Runs after the wishlist step finished and saved its state; whatever happens here is an issue of its
        own (or a quiet stop), never a change to another step's results."""
        cfg = self.cfg
        if self.past_deadline():
            self.say("library: step not started, past the write deadline; next run", logging.WARNING)
            return
        try:
            overrides = load_library_overrides(cfg.overrides)
        except OverridesError as e:
            self.issue(f"library step skipped: library overrides rejected: {e}")
            return
        try:
            ta = self.ta_client or self._make_ta()
            http = self.deps.make_xbox_http()
        except Exception as e:  # noqa: BLE001
            self.issue(f"library step: client setup failed ({type(e).__name__})")
            return
        try:
            run_library_step(self, ta, http, self.state, overrides, self.deps.now())
        except Exception as e:  # noqa: BLE001 - never let the step take the run down
            self.issue(f"library step aborted by an unexpected error: {_err(e)}")
        try:
            save_state(cfg.state, self.state)
        except Exception as e:  # noqa: BLE001
            self.issue(f"state not saved after the library step ({type(e).__name__})")

    # ---- 9. the Deku collection step

    def _collection(self) -> None:
        """Runs after the wishlist step finished and saved its state; whatever happens here is an
        issue of its own (or a quiet stop), never a change to the wishlist step's results."""
        cfg = self.cfg
        if self.past_deadline():
            self.say("collection: step not started, past the write deadline; next run", logging.WARNING)
            return
        try:
            overrides = load_collection_overrides(cfg.overrides)
        except OverridesError as e:
            self.issue(f"Deku collection step skipped: collection overrides rejected: {e}")
            return
        try:
            if cfg.collection_source not in ("trueachievements", "game-library"):
                self.issue("Deku collection step: unknown COLLECTION_SOURCE")
                return
            ta = None
            rows = None
            if cfg.collection_source == "game-library":
                rows = read_collection(self.deps.make_gamelib_http(), cfg.game_library_url, cfg.game_library_read_token)
            else:
                ta = self.ta_client or self._make_ta()
            deku = self._clients.get("deku") or self.deps.make_deku(cfg)
        except Exception as e:  # noqa: BLE001
            self.issue(f"Deku collection step: {cfg.collection_source} input or client setup failed ({type(e).__name__})")
            return
        try:
            run_collection_step(self, deku, ta, self.state, overrides, self.deps.now(), rows=rows)
        except Exception as e:  # noqa: BLE001 - never let the step take the run down
            self.issue(f"Deku collection step aborted by an unexpected error: {_err(e)}")
        try:
            save_state(cfg.state, self.state)
        except Exception as e:  # noqa: BLE001
            self.issue(f"state not saved after the Deku collection step ({type(e).__name__})")

    # ---- 10. the push step

    def _push(self) -> None:
        """Runs last, after every step that reads: delivers the outbox to the game library (`wsync.push`). Off,
        silently, until GAME_LIBRARY_URL and GAME_LIBRARY_TOKEN are set (one warning a run while only one is). Never an
        issue: whatever happens here is a warning, so the run's exit code and failure ping are what they were without
        it. Terminated (a BaseException) passes through."""
        cfg = self.cfg
        if not cfg.game_library_url and not cfg.game_library_token:
            return
        if not (cfg.game_library_url and cfg.game_library_token):
            self.say("push: step off: GAME_LIBRARY_URL and GAME_LIBRARY_TOKEN must both be set", logging.WARNING)
            return
        if self.past_deadline():
            self.say("push: step not started, past the write deadline; next run", logging.WARNING)
            return
        try:
            http = self.deps.make_gamelib_http()
        except Exception as e:  # noqa: BLE001
            self.say(f"push: client setup failed ({type(e).__name__})", logging.WARNING)
            return
        try:
            run_push_step(self, http, self.state, cfg)
        except Exception as e:  # noqa: BLE001 - never let the step change the run
            self.say(f"push: step aborted by an unexpected error ({type(e).__name__})", logging.WARNING)
        try:
            save_state(cfg.state, self.state)
        except Exception as e:  # noqa: BLE001
            self.say(f"push: state not saved after the push step ({type(e).__name__})", logging.WARNING)

    # ---- 1. feed

    def _load_feed(self) -> list[XboxItem]:
        items = load_feed(self.cfg.feed, max_age=self.cfg.feed_max_age, last_count=None)
        last, accept = self.state.last_feed_count, self.cfg.accept_feed_count
        if accept is not None and len(items) == accept:
            if last is not None:
                self.say(f"feed: accepting {len(items)} items (last run had {last}) "
                         "because WSYNC_ACCEPT_FEED_COUNT / --accept-feed-count says so")
        else:
            check_count(len(items), last)
        self.feed_count = len(items)  # recorded as the new baseline only after a good run
        return items

    # ---- 2. reads

    def _paused(self, lst: _List, why: str) -> None:
        """The list's TA requests are held back (`TAPaused`, or no room for them): it is left as --only leaves a
        disabled list, quietly. No writes on it this run, its problem tasks neither opened nor closed, no issue."""
        lst.paused = lst.failed = f"TrueAchievements requests paused ({why})"
        self.say(f"{lst.name}: not synced this run: {lst.paused}; no {lst.label} writes, its tasks left as they "
                 "are; retried at a later run", logging.WARNING)

    def _read(self, lst: _List, *, with_platforms: bool = False) -> None:
        if not lst.enabled:
            self.say(f"{lst.name}: not synced this run (--only)")
            return
        if lst.failed or lst.client is None:
            return
        if lst.name == "ta":
            self.state.ta_wishlist = {}
            lst.current = None
        try:
            if with_platforms:
                lst.current = lst.client.wishlist(with_platforms=True)
            else:
                lst.current = lst.client.wishlist()
        except TAPaused as e:
            self._paused(lst, _err(e))
            return
        except Exception as e:  # noqa: BLE001 - any read failure: no writes on this list
            lst.failed = "wishlist read failed"
            self.issue(f"{lst.label} wishlist read failed, no {lst.label} writes this run: {_err(e)}")
            return
        self.say(f"{lst.name}: read {len(lst.current)} wishlist entries")
        if lst.name == "deku":
            self.deku_items.update(getattr(lst.client, "last_items", {}) or {})
            if not lst.current:
                lst.pause.append("the Deku Deals wishlist read as empty")
                self.issue("Deku Deals wishlist read as empty (0 entries): no Deku removals this run")
        else:
            self._remember_ta_wishlist(lst.current)

    def _remember_ta_wishlist(self, entries: dict[str, Entry]) -> None:
        self.state.ta_wishlist = {"account": self.ta_account, "read": self.deps.now().isoformat(),
                                  "rows": {target: e.title for target, e in entries.items()}}

    def _load_ta_wishlist(self, lst: _List) -> bool:
        """Use a complete observation for planning. An absent or invalid snapshot needs a live read, and so does one
        whose last live read is WSYNC_TA_WISHLIST_MAX_AGE_DAYS old (or has no usable read time): TA is otherwise read
        only when the Xbox side changes, and a change made on TA itself would never be repaired. A failed read of an
        old snapshot keeps it (and its read time) for the next run; the failure is an issue as for any read."""
        snapshot = self.state.ta_wishlist
        if lst.enabled and not lst.failed and lst.client is not None and isinstance(snapshot, dict):
            rows = snapshot.get("rows")
            if (snapshot.get("account") == self.ta_account and isinstance(rows, dict)
                    and all(re.fullmatch(r"[1-9][0-9]*(?::[1-9][0-9]*)?", k) and isinstance(title, str)
                            for k, title in rows.items())):
                age = self._ta_wishlist_age(snapshot)
                if age is not None and age < self.cfg.ta_wishlist_max_age:
                    lst.current = {k: Entry(k, title) for k, title in rows.items()}
                    self.say(f"ta: using last verified wishlist ({len(rows)} entries, read "
                             f"{age.total_seconds() / 86400:.1f} days ago)")
                    return True
                self.say("ta: last verified wishlist is " + (f"{age.total_seconds() / 86400:.1f} days old"
                                                              if age is not None else "of unknown age")
                         + "; reading it live")
                self._read(lst)
                if lst.current is None:
                    self.state.ta_wishlist = snapshot  # not read: keep the old observation for the next run
                return False
        self._read(lst)
        return False

    def _ta_wishlist_age(self, snapshot: dict) -> timedelta | None:
        try:
            read = datetime.fromisoformat(snapshot["read"])
        except (KeyError, TypeError, ValueError):
            return None
        age = self.deps.now() - (read if read.tzinfo else read.replace(tzinfo=timezone.utc))
        return age if age >= timedelta(0) else None

    # ---- 3. verdicts

    def _verdicts(self, items: list[XboxItem], fetch) -> tuple[dict[str, str | None], bool]:
        now = self.deps.now()
        try:
            if fetch is None:
                raise RuntimeError("no TrueAchievements client for the D2D lists")
            with self.meter.step_as("d2d"):
                verdicts = self.deps.refresh_verdicts(items, self.state, fetch, self.deps.http_get, now)
        except (TAPaused, d2d.D2DWaiting) as e:  # no copy of TA's lists, and TA requests held back or the read after a
            # failed one not due yet (that run raised the issue): quietly, judging nothing on XCT.live alone
            self.say(f"d2d: TrueAchievements Disc to Digital lists not read ({_err(e)}): using cached verdicts and "
                     "making no Deku format changes this run", logging.WARNING)
            return {i.product_id: (self.state.d2d.get(i.product_id) or {}).get("verdict") for i in items}, False
        except Exception as e:  # noqa: BLE001
            self.issue(f"Disc to Digital refresh failed ({_err(e)}): using cached verdicts and "
                       "making no Deku format changes this run")
            return {i.product_id: (self.state.d2d.get(i.product_id) or {}).get("verdict") for i in items}, False
        pending = 0
        for i in items:
            if is_dlc(i):
                continue
            entry = self.state.d2d.get(i.product_id)
            try:
                checked = datetime.fromisoformat(entry["checked"])
                checked = checked if checked.tzinfo else checked.replace(tzinfo=timezone.utc)
                fresh = "xct" in entry and now - checked < d2d.XCT_TTL
            except (TypeError, KeyError, ValueError):
                fresh = False
            pending += not fresh
        counts: dict[str, int] = {}
        for v in verdicts.values():
            counts[str(v)] = counts.get(str(v), 0) + 1
        self.say(f"d2d: verdicts {dict(sorted(counts.items()))}; XCT lookups pending (no fresh answer "
                 f"yet, retried on later runs): {pending}")
        return verdicts, True

    # ---- 4. matching

    def _over_budget(self) -> bool:
        return self.deps.monotonic() - self.start > self.cfg.match_budget

    def _match(self, lst: _List, resolve, *, reuse=None, retry=None, failed=None) -> None:
        """Every item's match. `reuse(item)`: the item's result without a request, or None; it is still used after the
        list's lookups stopped (repeated errors). `retry(exc)`: whether a failed lookup is retried at once (default:
        always). `failed(item)`: called after a failed lookup; says when it is retried (default: the next run)."""
        for item in lst.items:
            pid = item.product_id
            if lst.failed or lst.stop:
                m = reuse(item) if reuse is not None and not lst.failed else None
                if m is None:
                    lst.matches[pid] = transient(lst.stop or lst.paused or "list failed")
                    continue
            else:
                m = self._lookup(lst, resolve, item, retry, failed)
            lst.matches[pid] = m
            self.say(f"{lst.name} match: {item.title} -> {m.status}"
                     + (f" {m.target}" if m.target else "")
                     + (f" [{'; '.join(m.candidates)}]" if m.status != "matched" and m.candidates else ""))
        if lst.deferred:
            self.say(f"{lst.name}: {lst.deferred} lookups deferred to the next run (time budget)")
        if lst.no_room:
            self.say(f"{lst.name}: {lst.no_room} lookup{'s' if lst.no_room != 1 else ''} deferred to a later run (no "
                     "room left in the day's TrueAchievements request budget)", logging.WARNING)

    def _lookup(self, lst: _List, resolve, item: XboxItem, retry, failed) -> Match:
        """One item's match; whatever goes wrong becomes a transient result (or stops the list), never "none"."""
        try:
            m = self._resolve(lst, resolve, item, retry)
            lst.errors = 0
        except _Deferred:
            lst.deferred += 1
            m = transient("deferred to the next run (lookup time budget)")
        except _NoRoom:  # nothing sent: no failure, no back-off
            lst.no_room += 1
            m = transient("deferred (TA budget)")
        except (DekuAuthError, TAAuthError) as e:
            lst.failed = "login rejected during matching"
            self.issue(f"{lst.label}: {lst.failed} ({type(e).__name__}); no {lst.label} writes this run")
            m = transient(lst.failed)
        except TAPaused as e:  # what was looked up stays cached; the list is left as a disabled one
            self._paused(lst, _err(e))
            m = transient(lst.paused)
        except Exception as e:  # noqa: BLE001 - never let a failed lookup read as "none"
            # A per-item failure is a warning: the item is ambiguous (removals pause) and is
            # retried at a later run; it isn't a run failure and opens no task.
            lst.errors += 1
            when = failed(item) if failed is not None else "retried next run"
            self.say(f"{lst.label}: lookup failed for {item.title!r} ({_err(e)}); "
                     f"removals paused, {when}", logging.WARNING)
            m = transient(f"lookup failed ({type(e).__name__})")
            if lst.errors >= MAX_LOOKUP_ERRORS:
                lst.stop = "lookup skipped after repeated errors"
                self.say(f"{lst.label}: {MAX_LOOKUP_ERRORS} lookups failed in a row; skipping the rest "
                         "this run", logging.WARNING)
        return m

    def _resolve(self, lst: _List, resolve, item: XboxItem, retry=None) -> Match:
        """One lookup, retried once after a failure `retry` allows (default: any; FlareSolverr challenges time out at
        random)."""
        for attempt in (1, 2):
            try:
                return resolve(item, not self._over_budget())
            except (_Deferred, _NoRoom, DekuAuthError, TAAuthError, TAPaused):  # TAPaused: held back, never sent
                raise
            except Exception as e:  # noqa: BLE001
                if attempt == 2 or (retry is not None and not retry(e)):
                    raise
                self.say(f"{lst.name}: lookup for {item.title!r} failed ({type(e).__name__}); retrying once",
                         logging.WARNING)
        raise AssertionError("unreachable")

    def _related_to_stale(self, lst: _List) -> None:
        """An unmatched item whose title is related to an entry we'd remove may own that entry."""
        desired = {m.target for m in lst.matches.values() if m.status == "matched"}
        stale = [e for t, e in (lst.current or {}).items() if t not in desired]
        for item in lst.items:
            m = lst.matches.get(item.product_id)
            if m is None or m.status != "none" or self._pinned(lst, item):
                continue
            clash = sorted({e.title for e in stale if related(item.title, e.title)})
            if clash:
                lst.matches[item.product_id] = Match("ambiguous", None, clash)
                self.say(f"{lst.name} match: {item.title} -> ambiguous (related to a listed entry: "
                         f"{'; '.join(clash)})")

    def _pinned(self, lst: _List, item: XboxItem) -> bool:
        """An override names the item's page on this list, so no listed entry with a similar title is the item's."""
        ov = self.overrides.get(item.product_id, {})
        return bool(ov.get("deku")) if lst.name == "deku" else bool(ov.get("ta") or ov.get("ta_dlc"))

    # Deku

    def _deku_item(self, slug: str) -> DekuItem:
        if slug not in self.deku_items:
            it = self._client("deku").item(slug)
            # A renamed item answers under its current slug: keep it under both.
            self.deku_items[slug] = it
            self.deku_items.setdefault(it.slug, it)
        return self.deku_items[slug]

    def _client(self, name: str):
        return self._clients[name]

    def _deku_valid(self, item: XboxItem, it: DekuItem) -> bool:
        return bool(it.offered & XBOX_PLATFORMS) and pick(item.title, [(it.title, it.slug)]).status == "matched"

    def _deku_resolve(self, item: XboxItem, allow_search: bool) -> Match:
        pid = item.product_id
        override = self.overrides.get(pid, {}).get("deku")
        if override:
            it = self._deku_item(override)
            return Match("matched", it.slug, [it.title])
        cached = self.state.mapping.get(pid) or {}
        slug = cached.get("deku_slug")
        if slug and cached.get("deku_key") == base_title(item.title):
            try:
                it = self._deku_item(slug)
                if self._deku_valid(item, it):
                    if it.slug != slug:  # renamed on Deku Deals: cache the current slug
                        cached["deku_slug"] = it.slug
                    return Match("matched", it.slug, [it.title])
                self.say(f"deku: cached page for {item.title} no longer matches; searching again")
            except (DekuAuthError, _Deferred):
                raise
            except Exception as e:  # noqa: BLE001 - a gone page: search again
                self.say(f"deku: cached page for {item.title} unreadable ({type(e).__name__}); searching again")
        if not allow_search:
            raise _Deferred
        deku = self._client("deku")
        results = deku.search(_query(item.title))
        bare = strip_edition_noise(item.title)
        if not exact_hits(item.title, results) and norm(bare) != norm(item.title):
            seen = {s for _, s in results}
            results += [(t, s) for t, s in deku.search(_query(bare)) if s not in seen]
        hits = exact_hits(item.title, results)
        if not hits:
            near = [t for t, _ in results if related(item.title, t)]
            return Match("ambiguous", None, near) if near else Match("none")
        if len(hits) > MAX_PAGES:
            return Match("ambiguous", None, [t for t, _ in hits])
        xbox = []
        for title, slug in hits:
            it = self._deku_item(slug)
            if it.offered & XBOX_PLATFORMS:
                xbox.append(it)
        if not xbox and item.kind != "released":
            # Not out yet: Deku lists the Xbox version when it has one. Like "no page yet" --
            # no task, no hold on removals (an entry it might own is still protected by
            # _related_to_stale); retried each run.
            return Match("none", None, [NO_XBOX_YET])
        if len(xbox) != 1:
            why = "" if xbox else " (no Xbox platform on Deku Deals)"
            return Match("ambiguous", None, [f"{t}{why}" for t, _ in hits])
        it = xbox[0]
        self.state.mapping.setdefault(pid, {}).update(
            deku_slug=it.slug, deku=it.uuid, deku_key=base_title(item.title))
        return Match("matched", it.slug, [it.title])

    # TrueAchievements

    def _ta_override_page(self, pid: str, slug: str) -> tuple[int, str] | None:
        """(game id, title) of an override slug from the cache, or None when the page has to be fetched."""
        ta = self._client("ta")
        cached = (self.state.mapping.get(pid) or {}).get("ta_override") or {}
        if (ta.game_ids.get(slug, 0) > 0 and cached.get("slug") == slug and cached.get("title")):
            return ta.game_ids[slug], cached["title"]
        return None

    def _ta_game_id(self, pid: str, slug: str) -> tuple[int, str]:
        """(game id, title) for an override slug; positive ids and the title are cached in state.

        A placeholder (pre-release, id < 1) is never cached: its id changes on release.
        """
        known = self._ta_override_page(pid, slug)
        if known is not None:
            return known
        ta = self._client("ta")
        page = ta.game(slug)
        if page.id > 0:
            ta.game_ids[slug] = page.id
            self.state.mapping.setdefault(pid, {})["ta_override"] = {"slug": slug, "title": page.title}
        return page.id, page.title

    def _ta_game(self, title: str) -> tuple[Match, TAGame | None]:
        ta = self._client("ta")
        first = ta.search(_query(title))
        results, complete = list(first), getattr(first, "complete", True)
        bare = strip_edition_noise(title)
        if not exact_hits(title, results) and norm(bare) != norm(title):
            more = ta.search(_query(bare))
            complete = complete and getattr(more, "complete", True)
            seen = {s for _, s in results}
            results += [(t, s) for t, s in more if s not in seen]
        if complete and not exact_hits(title, results):
            for part in _subtitles(title):
                more = ta.search(part)
                complete = complete and getattr(more, "complete", True)
                seen = {s for _, s in results}
                results += [(t, s) for t, s in more if s not in seen]
                if exact_hits(title, results):
                    break
        if not complete:
            # More result pages than we read: the page we want may be on one we didn't.
            return Match("ambiguous", None, [f"TrueAchievements search results truncated for {title!r}"]), None
        hits = exact_hits(title, results)
        if not hits:
            near = [t for t, _ in results if related(title, t)]
            return (Match("ambiguous", None, near) if near else Match("none")), None
        if len(hits) > MAX_PAGES:
            return Match("ambiguous", None, [t for t, _ in hits]), None
        fetched = [ta.game(slug) for _, slug in hits]
        pages = [p for p in fetched if p.id > 0]
        for p in pages:
            ta.game_ids[p.slug] = p.id
        if not pages:
            # Only pre-release placeholder pages (negative ids, not writable): no page yet.
            self.say(f"ta: {title} has only a pre-release placeholder page on TrueAchievements")
            return Match("none", None, [PLACEHOLDER]), None
        chosen = choose_ta_page(pages)
        described = [f"{p.title} [{p.platform or 'no platform'}]" for p in pages]
        if chosen is None:
            return Match("ambiguous", None, described), None
        twins = [p for p in pages if p.platform == chosen.platform and not excluded_page(p) and p.id != chosen.id]
        if twins:
            return Match("ambiguous", None, described), None
        return Match("matched", str(chosen.id), [chosen.title]), chosen

    def _ta_pack(self, item: XboxItem, parent: str, game: TAGame) -> Match:
        packs = [(t, str(i)) for t, i in self._client("ta").dlc(game.slug)]
        if not packs:
            return Match("none")
        m = pick(item.title, packs)
        if m.status != "matched" and norm(item.title).startswith(norm(parent)):
            rest = item.title[len(parent):].strip(" -:–—") if item.title.startswith(parent) else ""
            if rest:
                m = pick(rest, packs)
        if m.status == "matched":
            return Match("matched", _ta_key(game.id, int(m.target)), m.candidates)
        return Match("ambiguous", None, [f"{game.title} DLC: {t}" for t, _ in packs])

    def _ta_dlc(self, item: XboxItem) -> tuple[Match, TAGame | None]:
        for parent in parent_titles(item.title):
            pm, game = self._ta_game(parent)
            if pm.status == "none":
                continue
            if pm.status != "matched":
                return Match("ambiguous", None, [f"parent game: {c}" for c in pm.candidates] or ["parent game unclear"]), None
            m = self._ta_pack(item, parent, game)
            return m, (game if m.status == "matched" else None)
        return Match("none"), None

    def _ta_override(self, item: XboxItem, ov: dict) -> Match:
        slug, dlc = ov.get("ta"), ov.get("ta_dlc")
        if slug:
            game_id, title = self._ta_game_id(item.product_id, slug)
            if game_id < 1:
                # "No page yet", as for an unannounced game: no task, and no removal pause, since the override pins
                # the item. Kept like any miss (`_ta_looked_up`), keyed on the override, until due.
                self.say(f"ta: override page for {item.title} is still a pre-release placeholder")
                return Match("none", None, [PLACEHOLDER])
            if dlc:
                return Match("matched", _ta_key(game_id, dlc), [title])
            if is_dlc(item):
                game = TAGame(game_id, title, "", slug)
                return self._ta_pack(item, title, game)
            return Match("matched", _ta_key(game_id), [title])
        for parent in parent_titles(item.title):  # ta_dlc alone: find the parent game
            pm, game = self._ta_game(parent)
            if pm.status == "matched":
                return Match("matched", _ta_key(game.id, dlc), [game.title])
            if pm.status == "ambiguous":
                return Match("ambiguous", None, [f"parent game: {c}" for c in pm.candidates])
        return Match("ambiguous", None, ["ta_dlc override, but the parent game wasn't found"])

    def _ta_resolve(self, item: XboxItem, allow_search: bool) -> Match:
        """The item's TA match: a result reused without a request (`_ta_reused`), else a fresh lookup. A lookup waits
        while the item is backed off after failures, past the lookup time budget (a search), and while the day's TA
        request budget has no room for it plus WRITE_RESERVE kept for the TA writes (admission). Its raw result is kept
        (`_ta_looked_up`)."""
        m = self._ta_reused(item)
        if m is not None:
            return m
        held = self._ta_backed_off(item)
        if held is not None:
            return held
        pid = item.product_id
        ov = self.overrides.get(pid, {})
        override = bool(ov.get("ta") or ov.get("ta_dlc"))
        if not override and not allow_search:
            raise _Deferred
        if not self.ta_admit(LOOKUP_REQUESTS + WRITE_RESERVE, "wishlist"):  # lookups never spend what writes need
            raise _NoRoom
        slug = ov.get("ta")
        if override:
            m = self._ta_override(item, ov)
        else:
            m, game = self._ta_dlc(item) if is_dlc(item) else self._ta_game(item.title)
            if game is not None:
                slug = game.slug
        if m.status == "matched":
            gid, dlc = _ta_ids(m.target)
            self.state.mapping.setdefault(pid, {}).update(
                ta={"game": gid, "dlc": dlc, "slug": slug}, ta_key=_ta_lookup_key(item, ov, matched=True),
                ta_title=m.candidates[0] if m.candidates else item.title)
        self._ta_looked_up(item, ov, m)
        return m

    # TrueAchievements: kept results (`mapping[pid]`: "ta_miss", "ta_backoff")

    def _ta_reused(self, item: XboxItem) -> Match | None:
        """The item's TA result without a request, or None when it needs a lookup: an override whose page is cached, a
        cached match, or a kept result that isn't due (`_ta_kept`). No request, so it also serves past the lookup time
        budget and after the list's lookups stopped."""
        pid = item.product_id
        ov = self.overrides.get(pid, {})
        entry = self.state.mapping.get(pid) or {}
        slug, m = ov.get("ta"), None
        ta_map = entry.get("ta")
        if (isinstance(ta_map, dict) and type(ta_map.get("game")) is int and ta_map["game"] > 0
                and type(ta_map.get("dlc", 0)) is int and ta_map.get("dlc", 0) >= 0):
            stored = entry.get("ta_key")
            # Older versions kept only an automatic match's base title. An edition suffix needs one fresh lookup.
            key = _ta_lookup_key(item, ov, matched=True)
            legacy = (not slug and not ov.get("ta_dlc") and stored == key[0]
                      and bool(ta_map.get("dlc")) == is_dlc(item))
            if stored == key or legacy:
                entry["ta_key"] = key
                m = Match("matched", _ta_key(ta_map["game"], ta_map.get("dlc", 0)),
                          [entry.get("ta_title") or item.title])
        if (m is None and slug and (ov.get("ta_dlc") or not is_dlc(item))
                and self._ta_override_page(pid, slug) is not None):
            m = self._ta_override(item, ov)  # the cached page supplies both values locally
        if m is None:
            m = self._ta_kept(item, ov, entry)
        if m is not None and entry:
            if m.status == "matched":  # a match ends the kept results
                entry.pop("ta_miss", None)
            if not is_transient(m):
                entry.pop("ta_backoff", None)
        return m

    def _ta_kept(self, item: XboxItem, ov: dict, entry: dict) -> Match | None:
        """A kept lookup result while it isn't due (`recheck_due`): a miss stored for the item's key (an override page
        still a placeholder included), rebuilt exactly as the lookup returned it, placeholder marker included."""
        now, pid = self.deps.now(), item.product_id
        miss = entry.get("ta_miss")
        if isinstance(miss, dict) and miss.get("key") == _ta_lookup_key(item, ov):
            checked, status, candidates = _utc(miss.get("checked")), miss.get("status"), miss.get("candidates")
            if (checked is not None and status in ("none", "ambiguous") and isinstance(candidates, list)
                    and now < recheck_due(pid, item.kind, checked)):
                return Match(status, None, [str(c) for c in candidates])
        return None

    def _ta_looked_up(self, item: XboxItem, ov: dict, m: Match) -> None:
        """Keep a fresh lookup's raw result, from before `_related_to_stale` (which runs on it every run): "none" or
        "ambiguous" as a miss for the item's key, until due; an override page still a placeholder is such a "none",
        keyed on the override. A match keeps nothing (its mapping is the cache). A lookup that got an answer ends any
        back-off."""
        entry = self.state.mapping.setdefault(item.product_id, {})
        entry.pop("ta_backoff", None)
        entry.pop("ta_miss", None)
        entry.pop("ta_override_miss", None)  # a placeholder override's own record before 2026-11-21, dropped on its next lookup
        if m.status in ("none", "ambiguous") and not is_transient(m):
            now = self.deps.now()
            entry["ta_miss"] = {"status": m.status, "candidates": list(m.candidates), "checked": now.isoformat(),
                                "key": _ta_lookup_key(item, ov)}
            due = recheck_due(item.product_id, item.kind, now)
            self.say(f"ta: {item.title}: {m.status}, kept until {due:%Y-%m-%d %H:%M} UTC unless the game changes")

    def _ta_backed_off(self, item: XboxItem) -> Match | None:
        """Transient, with no request, while the item is backed off after failed lookups of its key (`_ta_lookup_key`):
        a changed key, as for a kept miss, means a lookup at once."""
        backoff = (self.state.mapping.get(item.product_id) or {}).get("ta_backoff")
        key = _ta_lookup_key(item, self.overrides.get(item.product_id, {}))
        if not isinstance(backoff, dict) or backoff.get("key") != key:
            return None
        until = _utc(backoff.get("until"))
        if until is None or self.deps.now() >= until:
            return None
        n = backoff.get("failures")
        return transient(f"backed off after {n} failed lookup{'s' if n != 1 else ''}, until {until:%Y-%m-%d %H:%M} UTC")

    def _ta_failed(self, item: XboxItem) -> str:
        """A failed lookup backs the item off: 1, 2, 4 ... hours after each failure in a row, at most BACKOFF_MAX,
        ending on the hour, so the hourly run after the delay tries again. It is kept with the item's key: the failures
        of another key count from 1. Returns when that is, for the warning."""
        entry = self.state.mapping.setdefault(item.product_id, {})
        key, prior = _ta_lookup_key(item, self.overrides.get(item.product_id, {})), entry.get("ta_backoff")
        n = prior.get("failures") if isinstance(prior, dict) and prior.get("key") == key else 0
        n = (n if isinstance(n, int) and n > 0 else 0) + 1
        delay = min(timedelta(hours=2 ** min(n - 1, 5)), BACKOFF_MAX)
        until = (self.deps.now() + delay).astimezone(timezone.utc).replace(minute=0, second=0, microsecond=0)
        entry["ta_backoff"] = {"failures": n, "until": until.isoformat(), "key": key}
        return f"looked up again from {until:%Y-%m-%d %H:%M} UTC"

    # ---- 5. plan

    def _plan_ta(self, ta: _List, cached: bool) -> tuple[Plan, list[str]]:
        """A cached wishlist can establish a no-op. Only a fresh list can authorize an add or removal."""
        if not ta.active:
            return Plan(), []
        raw_matches = ta.matches
        # A new list read can resolve a title collision with a stale row. An ambiguous lookup needs its own retry.
        can_clear_hold = all(m.status != "ambiguous" for m in raw_matches.values())

        def plan_from_current() -> tuple[Plan, list[str]]:
            # The ambiguity check depends on which titles are currently on TA.
            ta.matches = dict(raw_matches)
            self._related_to_stale(ta)
            plan = build_plan(ta.items, {}, ta.matches, {}, {}, ta.current, {})
            held = sorted(e.target for e in plan.ta.paused_removes) if can_clear_hold else []
            return plan, held

        plan, held = plan_from_current()
        if cached and not self.cfg.dry_run and (plan.ta.adds or plan.ta.removes
                                                or (held and held != self.state.ta_wishlist.get("held"))):
            self._read(ta)
            return plan_from_current() if ta.active else (Plan(), [])
        return plan, held

    def _plan(self, lists: dict[str, _List], verdicts, d2d_ok: bool, tp: Plan) -> Plan:
        deku, ta = lists["deku"], lists["ta"]
        platforms = {s: it.offered for s, it in self.deku_items.items()}
        dp = build_plan(deku.items if deku.active else [], deku.matches, {}, verdicts,
                        deku.current if deku.active else {}, {}, platforms)
        plan = Plan(deku=dp.deku, ta=tp.ta)
        # A TA placeholder page is "no page yet", like an unannounced game: no task, nothing to fix.
        placeholder = {pid for pid, m in ta.matches.items() if m.status == "none" and m.candidates == [PLACEHOLDER]}
        # Likewise an unreleased game whose Deku page has no Xbox listing yet.
        no_xbox_yet = {pid for pid, m in deku.matches.items() if m.status == "none" and m.candidates == [NO_XBOX_YET]}
        plan.problems = ([p for p in dp.problems if p.kind == "d2d-disputed"
                          or (p.kind == "unmatched-deku" and p.product_id not in no_xbox_yet)]
                         + [p for p in tp.problems if p.kind == "unmatched-ta" and p.product_id not in placeholder])
        # Transient lookup gaps stay ambiguous (removals pause) but open no "add an override" task;
        # an existing task for the item is kept open, since nothing was checked.
        self.keep_keys = {f"{pid}:{KIND[name]}" for name, lst in lists.items()
                          for pid, m in lst.matches.items() if is_transient(m)}
        plan.problems = [p for p in plan.problems if f"{p.product_id}:{p.kind}" not in self.keep_keys]
        unmatched = {p.product_id for p in plan.problems if p.kind != "d2d-disputed"}
        for lst in (deku, ta):
            if not lst.active:
                continue
            for item in lst.items:
                m = lst.matches.get(item.product_id)
                if ((item.kind == "unannounced" or item.product_id in placeholder or item.product_id in no_xbox_yet)
                        and m is not None and m.status == "none"
                        and item.product_id not in unmatched and item.title not in plan.skipped_unannounced):
                    plan.skipped_unannounced.append(item.title)

        # Deku entries hidden from the share page can't be added and make our read incomplete.
        if deku.active:
            keep = []
            for e in plan.deku.adds:
                it = self.deku_items.get(e.target)
                if it is not None and it.on_wishlist:
                    # Not a run failure (ruling 3): a problem task, and no Deku removals this run.
                    self.say(f"deku: {e.title} ({e.target}) is on the wishlist but hidden from the share "
                             "page; not added, no Deku removals this run", logging.WARNING)
                    for item in deku.items:
                        m = deku.matches.get(item.product_id)
                        if m is not None and m.status == "matched" and m.target == e.target:
                            plan.problems.append(Problem(item.product_id, item.title, "unmatched-deku",
                                                         HIDDEN_DETAIL))
                    deku.pause.append("an entry is hidden from the share page")
                else:
                    keep.append(e)
            plan.deku.adds = keep
            if not d2d_ok and plan.deku.updates:
                self.say(f"deku: {len(plan.deku.updates)} format/platform updates held (no D2D verdicts)")
                plan.deku.updates = []
        for lst, lp in ((deku, plan.deku), (ta, plan.ta)):
            for reason in lst.pause:
                _pause(lp, reason)
        return plan

    def _log_plan(self, plan: Plan) -> None:
        self.say(f"plan: {report.summary(plan, True) or 'no changes'}; problems: {len(plan.problems)}; "
                 f"paused removals: Deku {len(plan.deku.paused_removes)}, TA {len(plan.ta.paused_removes)}")
        for p in plan.problems:
            self.say(f"problem: {p.kind}: {p.title} ({p.product_id}): {p.detail}")
        if self.cfg.dry_run:
            for line in report.plan_review_body(plan).splitlines():
                self.say(f"plan | {line}")

    # ---- 6. apply

    def _apply_deku(self, lst: _List, lp: ListPlan, done: ListPlan) -> None:
        deku = lst.client
        block = False
        try:
            for n, e in enumerate(lp.adds):
                if self._too_late("deku", len(lp.adds) - n + len(lp.updates) + len(lp.removes)):
                    return
                try:
                    it = deku.item(e.target)
                    if it.on_wishlist:
                        self.say(f"deku: {e.title} ({e.target}) is already on the wishlist but hidden from the "
                                 "share page; not added, no Deku removals this run", logging.WARNING)
                        block = True
                        continue
                    plats = e.platforms or (it.offered & XBOX_PLATFORMS)
                    deku.add(it, e.format, plats)
                    done.adds.append(e)
                    self.say(f"deku add: {e.title} ({e.target}) format={e.format} platforms={_fmt_plats(plats)}")
                except DekuAuthError:
                    raise
                except Exception as ex:  # noqa: BLE001
                    block = True
                    self.issue(f"Deku Deals add failed: {e.title} ({e.target}): {_err(ex)}")
            for n, (cur, want) in enumerate(lp.updates):
                if self._too_late("deku", len(lp.updates) - n + len(lp.removes)):
                    return
                try:
                    it = deku.item(want.target)
                    if not it.on_wishlist:
                        block = True
                        self.issue(f"Deku Deals update skipped: {want.title} ({want.target}) is no longer on the wishlist")
                        continue
                    deku.update(it, want.format, want.platforms)
                    done.updates.append((cur, want))
                    self.say(f"deku update: {want.title} ({want.target}) format {cur.format or 'unset'} -> "
                             f"{want.format}; platforms {_fmt_plats(cur.platforms)} -> {_fmt_plats(want.platforms)}")
                except DekuAuthError:
                    raise
                except Exception as ex:  # noqa: BLE001
                    block = True
                    self.issue(f"Deku Deals update failed: {want.title} ({want.target}): {_err(ex)}")
            if block:
                if lp.removes:
                    self.say(f"deku: {len(lp.removes)} removals skipped this run after a failed write")
                return
            for n, e in enumerate(lp.removes):
                if self._too_late("deku", len(lp.removes) - n):
                    break
                try:
                    it = deku.item(e.target)
                    if not it.on_wishlist:
                        self.say(f"deku remove: {e.title} ({e.target}) already gone")
                        continue
                    deku.remove(it)
                    done.removes.append(e)
                    self.say(f"deku remove: {e.title} ({e.target})")
                except DekuAuthError:
                    raise
                except Exception as ex:  # noqa: BLE001 - stop the sweep at the first surprise
                    self.issue(f"Deku Deals remove failed: {e.title} ({e.target}): {_err(ex)}; "
                               "remaining Deku removals skipped")
                    return
        except DekuAuthError as ex:
            self.issue(f"Deku Deals login rejected while writing ({type(ex).__name__}); Deku writes stopped")

    def _apply_ta(self, lst: _List, lp: ListPlan, done: ListPlan) -> None:
        ta = lst.client
        if lp.adds or lp.removes:
            # A write can reach TA even when its response is lost. Persist this before the first request.
            self.state.ta_wishlist = {}
            try:
                self.checkpoint()
            except Exception as e:  # a failed checkpoint must stop the writes
                self.issue(f"TrueAchievements writes skipped: could not save pending wishlist work ({type(e).__name__})")
                return
        block = False
        stopped = False
        for n, e in enumerate(lp.adds):
            if self._too_late("ta", len(lp.adds) - n + len(lp.removes)):
                stopped = True
                break
            try:
                ta.add(*_ta_ids(e.target))
                done.adds.append(e)
                self.say(f"ta add: {e.title} ({e.target})")
            except AlreadyListed:
                self.issue(f"TrueAchievements says {e.title} ({e.target}) is already on the wishlist: the "
                           "wishlist read looks incomplete; TA writes stopped, no TA removals this run")
                stopped = True
                break
            except TAAuthError as ex:
                self.issue(f"TrueAchievements login rejected while writing ({type(ex).__name__}); TA writes stopped")
                stopped = True
                break
            except TAPaused as ex:
                self._writes_paused(len(lp.adds) - n + len(lp.removes), ex)
                stopped = True
                break
            except Exception as ex:  # noqa: BLE001
                block = True
                self.issue(f"TrueAchievements add failed: {e.title} ({e.target}): {_err(ex)}")
        if not stopped and block and lp.removes:
            self.say(f"ta: {len(lp.removes)} removals skipped this run after a failed write")
        elif not stopped:
            for n, e in enumerate(lp.removes):
                if self._too_late("ta", len(lp.removes) - n):
                    break
                try:
                    ta.remove(*_ta_ids(e.target))
                    done.removes.append(e)
                    self.say(f"ta remove: {e.title} ({e.target})")
                except TAPaused as ex:
                    self._writes_paused(len(lp.removes) - n, ex)
                    break
                except Exception as ex:  # noqa: BLE001 - stop the sweep at the first surprise
                    self.issue(f"TrueAchievements remove failed: {e.title} ({e.target}): {_err(ex)}; "
                               "remaining TA removals skipped")
                    break
        if done.adds or done.removes:
            self._verify_ta(ta, done)

    def _too_late(self, name: str, remaining: int) -> bool:
        """No write starts after the write deadline; the rest wait for the next run."""
        if self.deps.monotonic() - self.start <= self.cfg.write_deadline:
            return False
        self.late_writes += remaining
        self.say(f"{name}: {remaining} writes left for the next run (past the "
                 f"{self.cfg.write_deadline / 60:.0f}-minute write deadline)", logging.WARNING)
        return True

    def _writes_paused(self, remaining: int, e: TAPaused) -> None:
        """TA requests held back mid-writes: the rest stop quietly, and the next run plans them again (no issue)."""
        self.say(f"ta: {remaining} writes left for the next run (TrueAchievements requests paused: {_err(e)})",
                 logging.WARNING)

    def _verify_ta(self, ta, done: ListPlan) -> None:
        try:
            after = ta.wishlist()
        except TAPaused as e:
            self.say(f"ta: verification re-read skipped ({_err(e)}); the next run's read shows the writes",
                     logging.WARNING)
            return
        except Exception as e:  # noqa: BLE001
            self.issue(f"TrueAchievements verification re-read failed: {_err(e)}")
            return
        missing = [e.title for e in done.adds if e.target not in after]
        lingering = [e.title for e in done.removes if e.target in after]
        if missing or lingering:
            self.issue("TrueAchievements verification failed after writing: "
                       + "; ".join(([f"not added: {', '.join(missing)}"] if missing else [])
                                   + ([f"still listed: {', '.join(lingering)}"] if lingering else [])))
        else:
            self._remember_ta_wishlist(after)
            self.say(f"ta: verified {len(done.adds)} adds and {len(done.removes)} removes on re-read")

    # ---- 7. state and reporting

    def _save_state(self, items: list[XboxItem], lists: dict[str, _List], ta_client) -> None:
        pids = {i.product_id for i in items}
        self.state.mapping = {pid: m for pid, m in self.state.mapping.items() if pid in pids and m}
        if ta_client is not None:
            ids = getattr(ta_client, "game_ids", {}) or {}
            self.state.ta_game_ids = {k: v for k, v in ids.items() if isinstance(v, int) and v > 0}
        # A good run (a list read and synced, no list read failed) sets the shrink-guard baseline. A paused list
        # counts as a disabled one.
        enabled = [lst for lst in lists.values() if lst.enabled and not lst.paused]
        if any(lst.active for lst in enabled) and all(lst.current is not None for lst in enabled):
            self.state.last_feed_count = self.feed_count
        else:
            self.say("feed count not recorded: no complete read of the lists this run")
        try:
            save_state(self.cfg.state, self.state)
        except Exception as e:  # noqa: BLE001
            self.issue(f"state not saved ({type(e).__name__})")

    def _report(self, plan: Plan, applied: Plan, keep: set[str]) -> None:
        try:
            self.reporter.sync_problems(plan.problems, keep, self.keep_keys)
        except Exception as e:  # noqa: BLE001
            self.issue(f"Vikunja problem tasks not updated ({type(e).__name__})")
        changed = False
        try:
            changed = self.reporter.plan_review(plan, dry_run=self.cfg.dry_run)
        except Exception as e:  # noqa: BLE001
            self.issue(f"Vikunja plan review task not updated ({type(e).__name__})")
        if self.cfg.dry_run:
            if changed and not _is_empty(plan):
                text = report.summary(plan, False) or "Dry run: no adds, removes or format changes"
                paused = len(plan.deku.paused_removes) + len(plan.ta.paused_removes)
                if paused:
                    text += f"; {paused} removals paused"
                self.notify("Wishlist sync: dry-run plan ready",
                            f"{text}\nReview the plan in Vikunja (Wishlist Sync).")
        else:
            text = report.summary(applied, True)
            if self.late_writes:
                text = (f"{text}; " if text else "") + (
                    f"{self.late_writes} writes left for the next run (time limit)")
            if text:
                self.notify("Wishlist sync", text)


def run(cfg: Config, deps: Deps | None = None, *, scrub: Scrubber | None = None) -> int:
    """One sync run; returns the process exit code (0 ok, 1 any failure). `scrub`: the scrubber the log handler
    filters with, so the secrets the run meets are redacted in every log record too."""
    return _Run(cfg, deps or Deps(), scrub).go()
