"""Manual match overrides: a small JSON file mapping Xbox productIds to Deku / TA pages.

    {
      "9NB0ZZ452WF1": {"deku": "fable", "ta": "fable-xbox-series-x-s"},
      "9P8LNZ7X5GVP": {"deku": "skip", "ta": "skip", "note": "unannounced"},
      "9ABCDEF12345": {"ta": "elden-ring", "ta_dlc": 1234}
    }

- `deku`: a Deku Deals item slug, or "skip".
- `ta`: a TrueAchievements game slug (for DLC, the parent game's slug), or "skip".
- `ta_dlc`: a TrueAchievements DLC id; forces that pack for a DLC item.
- `note`: free text for humans, ignored.

"skip" means the item isn't mirrored to that list at all: no lookup, no problem task, and an
entry for it already on that list is removed like any other entry that isn't on the Xbox list.

The same file may carry a top-level "collection" object for the Deku collection step, keyed by
TrueAchievements game id (a positive integer, as a string):

    "collection": {"12345": {"deku": "some-slug"}, "67890": {"deku": "skip"}}

With the Game Library source (COLLECTION_SOURCE=game-library) a row is one owned product of a game (the base
game, an edition, a bundle) and the keys are "game:<id>":

    "collection": {"game:12345670000008": {"deku": "some-slug"}, "game:7": {"deku": "skip"}}

- "game:<product id>": one product. The id is a long number whose last seven digits are the game id; it stays the
  same whichever product is the game's primary. The step prints it only for a row with no match: in the dry-run
  reviews' Unmatched lists, and on the "-> no match ... [override id game:<n>]" log line of the run that looked
  the row up (dry or live). A slug or "skip" there stays with that product.
- "game:<game id>": the game. "skip" skips every product of it. A slug goes to whichever product is the primary
  (the shortest normalised title) at the time, so it moves when the primary changes: use the product id for a slug.
- A TrueAchievements game id still applies to the Game Library product whose copy carried it.
- Two different slugs reaching one row skip that row. Keys that reach no row are named in one log line a run.

`load_overrides` ignores that key; `load_collection_overrides` reads it.

A top-level "library" object holds the library step's overrides, keyed by Store product ID:

    "library": {"9ABCDEF12345": {"ta": "Some-TA-Slug", "note": "TA names it differently"},
                "9ABCDEF12346": {"ta": "skip"}}

- `ta`: the TrueAchievements game page the product's game is (its slug, as in /game/<slug>), or
  "skip" to leave the game out of the library step. Required.
- `note`: free text for humans, ignored.

`load_overrides` ignores that key too; `load_library_overrides` reads it.

A missing file means no overrides. A file that isn't valid is an error: the run must not guess.
"""

from __future__ import annotations

import json
from pathlib import Path

SKIP = "skip"
_KEYS = {"deku", "ta", "ta_dlc", "note"}
COLLECTION_KEY = "collection"
_COLLECTION_KEYS = {"deku", "note"}
LIBRARY_KEY = "library"
_LIBRARY_KEYS = {"ta", "note"}


class OverridesError(Exception):
    """The overrides file exists but can't be used."""


def _slug(pid: str, key: str, value) -> str:
    if not isinstance(value, str) or not value.strip():
        raise OverridesError(f"override {pid}: {key} must be a non-empty slug or \"skip\"")
    return value.strip()


def _read(path: Path) -> dict:
    path = Path(path)
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return {}
    except OSError as e:
        raise OverridesError(f"overrides file unreadable ({type(e).__name__})") from None
    try:
        data = json.loads(raw)
    except ValueError as e:
        raise OverridesError(f"overrides file is not valid JSON: {e}") from None
    if not isinstance(data, dict):
        raise OverridesError("overrides file must be a JSON object keyed by productId")
    return data


def load_overrides(path: Path) -> dict[str, dict]:
    data = _read(path)
    out: dict[str, dict] = {}
    for pid, entry in data.items():
        if pid in (COLLECTION_KEY, LIBRARY_KEY):
            continue
        if not pid.strip():
            raise OverridesError("override with an empty productId")
        if not isinstance(entry, dict):
            raise OverridesError(f"override {pid}: must be an object")
        unknown = set(entry) - _KEYS
        if unknown:
            raise OverridesError(f"override {pid}: unknown keys {sorted(unknown)}")
        clean: dict = {}
        for key in ("deku", "ta"):
            if key in entry:
                clean[key] = _slug(pid, key, entry[key])
        if "ta_dlc" in entry:
            dlc = entry["ta_dlc"]
            if not isinstance(dlc, int) or isinstance(dlc, bool) or dlc < 1:
                raise OverridesError(f"override {pid}: ta_dlc must be a positive integer")
            if clean.get("ta") == SKIP:
                raise OverridesError(f"override {pid}: ta_dlc conflicts with ta \"skip\"")
            clean["ta_dlc"] = dlc
        if "note" in entry and not isinstance(entry["note"], str):
            raise OverridesError(f"override {pid}: note must be text")
        out[pid.strip()] = clean
    return out


def load_collection_overrides(path: Path) -> dict[int, dict]:
    """The "collection" object: TrueAchievements game id -> {"deku": slug | "skip"}. A "game:<id>" key (a Game
    Library product or game, any positive integer) is returned as -id."""
    section = _read(path).get(COLLECTION_KEY)
    if section is None:
        return {}
    if not isinstance(section, dict):
        raise OverridesError("collection overrides must be an object keyed by TrueAchievements game id")
    out: dict[int, dict] = {}
    for key, entry in section.items():
        key = key.strip() if isinstance(key, str) else ""
        library = key.startswith("game:")
        number = key.removeprefix("game:")
        if not number.isascii() or not number.isdigit() or int(number) < 1:
            raise OverridesError(f"collection override {key!r}: expected a positive TA id or game:<library id>")
        cache_key = -int(number) if library else int(number)
        label = f"collection override {key}"
        if not isinstance(entry, dict):
            raise OverridesError(f"{label}: must be an object")
        unknown = set(entry) - _COLLECTION_KEYS
        if unknown:
            raise OverridesError(f"{label}: unknown keys {sorted(unknown)}")
        if "deku" not in entry:
            raise OverridesError(f"{label}: deku is required")
        if "note" in entry and not isinstance(entry["note"], str):
            raise OverridesError(f"{label}: note must be text")
        if cache_key in out:
            raise OverridesError(f"{label}: given more than once")
        out[cache_key] = {"deku": _slug(label, "deku", entry["deku"])}
    return out


def load_library_overrides(path: Path) -> dict[str, dict]:
    """The "library" object: Store product ID -> {"ta": TA game slug | "skip"}."""
    section = _read(path).get(LIBRARY_KEY)
    if section is None:
        return {}
    if not isinstance(section, dict):
        raise OverridesError("library overrides must be an object keyed by Store product ID")
    out: dict[str, dict] = {}
    for key, entry in section.items():
        pid = key.strip()
        if not pid:
            raise OverridesError("library override with an empty product ID")
        label = f"library override {pid}"
        if not isinstance(entry, dict):
            raise OverridesError(f"{label}: must be an object")
        unknown = set(entry) - _LIBRARY_KEYS
        if unknown:
            raise OverridesError(f"{label}: unknown keys {sorted(unknown)}")
        if "ta" not in entry:
            raise OverridesError(f"{label}: ta is required")
        if "note" in entry and not isinstance(entry["note"], str):
            raise OverridesError(f"{label}: note must be text")
        if pid in out:
            raise OverridesError(f"{label}: given more than once")
        out[pid] = {"ta": _slug(f"library {pid}", "ta", entry["ta"])}
    return out
