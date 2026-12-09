"""Read the Game Library's atomic export of confirmed console ownership for the Deku writer."""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from datetime import date

from .ta_coll import OwnedRow
from .xbox import XboxError


PLATFORMS = {"xbox-series": "xbox-series-x-s", "xbox-one": "xbox-one", "xbox-360": "xbox-360"}
MEDIA = {"digital": "Digital", "disc-to-digital": "Disc-to-Digital", "disc": "Disc", "unknown": ""}
YEARS = range(1950, 2101)  # a sane IGDB first-release year; anything else is a malformed row


@dataclass(frozen=True)
class License:
    platform: str
    media: str
    dates: frozenset[str]
    legacy_ids: tuple[int, ...]


@dataclass(frozen=True)
class LibraryRow(OwnedRow):
    # Negative keys are private to Game Library games, disjoint from historical positive TA IDs.
    legacy_ids: tuple[int, ...] = ()
    licensed: tuple[License, ...] = ()
    # IGDB's first release year on any platform (export v0.9.0+); None when absent, null or unknown.
    release_year: int | None = None
    # Every release date on an Xbox One/Series row of this game, whatever the row's title ("FARCRY 6" / "Far Cry® 6",
    # "Foo" / "Foo (Xbox Series X|S)"): the writer's release check is made against all of them.
    game_dates: frozenset[str] = frozenset()


def _positive(value):
    return type(value) is int and value > 0


def read_collection(http, url, token) -> list[LibraryRow]:
    if not url or not token:
        raise ValueError("GAME_LIBRARY_URL and GAME_LIBRARY_READ_TOKEN are required")
    status, payload = http.request("GET", url.rstrip("/") + "/v1/collection/xbox",
                                   headers={"Authorization": "Bearer " + token})
    if status != 200:
        raise XboxError(f"Game Library collection returned HTTP {status}")
    rows = payload.get("rows")
    if not isinstance(rows, list) or type(payload.get("count")) is not int or len(rows) != payload["count"]:
        raise ValueError("incomplete Game Library collection")
    copies = defaultdict(list)
    associations = defaultdict(set)
    years = defaultdict(set)
    game_dates = defaultdict(set)
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError("invalid Game Library collection row")
        gid, title = row.get("game_id"), row.get("title")
        platforms, fmt = row.get("platforms"), row.get("format")
        released, ta_id = row["released"], row["ta_id"]
        if (not _positive(gid) or not isinstance(title, str) or not title.strip()
                or not isinstance(platforms, list) or not platforms
                or any(p not in PLATFORMS for p in platforms) or fmt not in MEDIA
                or (ta_id is not None and not _positive(ta_id))):
            raise ValueError("invalid Game Library collection row")
        if released is not None:
            date.fromisoformat(released)
        year = row.get("release_year")
        if year is not None and (type(year) is not int or year not in YEARS):
            raise ValueError("invalid Game Library collection row")
        years[gid].add(year)
        for platform in platforms:
            if released and platform in ("xbox-one", "xbox-series"):
                game_dates[gid].add(released)
            if ta_id:
                associations[ta_id].add((gid, title, platform))
            copies[gid].append((platform, fmt, title, released, ta_id))
    output = []
    for gid, options in sorted(copies.items()):
        if len(years[gid]) != 1:
            raise ValueError("invalid Game Library collection row")  # one game, one IGDB year
        # Keep platform, format and release date from the same copy. Digital first for dual-format games.
        options.sort(key=lambda c: (list(PLATFORMS).index(c[0]), list(MEDIA).index(c[1]),
                                    c[2], c[3] is None, c[3] or ""))
        platform, fmt, title, released, _ = options[0]
        licensed = []
        for generation in dict.fromkeys(p for p, _, t, _, _ in options if t == title):
            matches = [c for c in options if c[0] == generation and c[2] == title]
            dates = frozenset(d for _, _, _, d, _ in matches if d)
            ids = {key for _, _, _, _, key in matches if key and len(associations[key]) == 1}
            licensed.append(License(PLATFORMS[generation], MEDIA[matches[0][1]], dates, tuple(sorted(ids))))
        first = licensed[0]
        released = next(iter(first.dates)) if len(first.dates) == 1 else None
        output.append(LibraryRow(-gid, title, first.platform, "Owned", first.media, released,
                                 first.legacy_ids, tuple(licensed), next(iter(years[gid])),
                                 frozenset(game_dates[gid])))
    return output


if __name__ == "__main__":
    import json
    import os
    from .xbox import UrllibHttp

    rows = read_collection(UrllibHttp(), os.environ["GAME_LIBRARY_URL"], os.environ["GAME_LIBRARY_READ_TOKEN"])
    print(json.dumps({"games": len(rows), "per_platform": {
        p: sum(row.platform == p for row in rows) for p in PLATFORMS.values()
    }}))
