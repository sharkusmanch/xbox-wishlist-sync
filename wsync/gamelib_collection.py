"""Read the Game Library's atomic export of confirmed console ownership for the Deku writer.

One `LibraryRow` per owned product (owner decision 2026-12-08): the export puts a base game and its edition or
bundle under one `game_id` whenever IGDB has no record of the edition, so a game's copies are split by
`product_key` and every product is matched on its own exact title. No product stands in for another."""
from __future__ import annotations

import re
from collections import defaultdict
from dataclasses import dataclass
from datetime import date
from hashlib import sha256

from .library import _BARE_PLATFORM, _PLATFORM_SUFFIX, _PLATFORM_TAG, _no_platform
from .match import norm
from .ta_coll import OwnedRow
from .xbox import XboxError


PLATFORMS = {"xbox-series": "xbox-series-x-s", "xbox-one": "xbox-one", "xbox-360": "xbox-360"}
MEDIA = {"digital": "Digital", "disc-to-digital": "Disc-to-Digital", "disc": "Disc", "unknown": ""}
YEARS = range(1950, 2101)  # a sane IGDB first-release year; anything else is a malformed row
X360 = PLATFORMS["xbox-360"]
# Product ids (`_product_id`) are multiples of the base plus the game id. Game ids stay below the base, so a product
# id never meets a game's own key (-game_id) and always ends in its game's id.
PRODUCT_KEY_BASE = 10**7


@dataclass(frozen=True)
class License:
    platform: str
    media: str
    dates: frozenset[str]
    legacy_ids: tuple[int, ...]


@dataclass(frozen=True)
class LibraryRow(OwnedRow):
    # One owned product of a game. Negative keys are private to Game Library rows, disjoint from historical positive
    # TA IDs. `ta_id` is the row's cache key: -game_id for the game's primary product (a slot: it passes to another
    # product when a shorter title is owned), the product's id for every other product.
    legacy_ids: tuple[int, ...] = ()
    licensed: tuple[License, ...] = ()
    # IGDB's first release year on any platform (export v0.9.0+); None when absent, null or unknown.
    release_year: int | None = None
    # Every release date on an Xbox One/Series row of this game, whatever the row's title ("FARCRY 6" / "Far Cry® 6",
    # "Foo" / "Foo (Xbox Series X|S)"): the writer's release check is made against all of them.
    game_dates: frozenset[str] = frozenset()
    # The export's game. Shared by every product row of the game; `ta_id` is -game_id on the primary product only.
    game_id: int = 0
    # The product's own id (`_product_id`), the same whether or not the product is the primary: what the writer shows
    # for the row and what an override for this product is written under, so it follows the product, not the slot.
    product_id: int = 0


def compare_titles(title: str, platform: str) -> tuple[str, str]:
    """(comparison title, search title) of a Game Library title owned on `platform` (a `PLATFORMS` value).
    Comparison: the trailing "(Xbox 360)" tag dropped from a 360 copy, then a trailing platform phrase ("Foo (Xbox
    Series X|S)", "Foo for Xbox One", "Foo - Xbox Series X|S"; the library step's patterns), which no Deku title
    carries. Search: the same phrase dropped as the store wrote the rest (punctuation and symbols kept); the
    comparison title when the phrase can't be dropped without respelling."""
    if platform == X360:
        title = re.sub(r"\s*\(Xbox 360\)\s*$", "", title, flags=re.I)
    bare = _no_platform(title)  # (writes "&" as "and" so "Xbox One & Xbox Series X|S" is dropped whole)
    # Only a removed platform phrase counts: titles it merely respells ("&" -> "and") are kept as they are.
    if not bare or norm(bare) == norm(title):
        return title, title
    kept = _PLATFORM_TAG.sub(" ", title).strip()
    kept = _PLATFORM_SUFFIX.sub("", _BARE_PLATFORM.sub("", kept)).rstrip(" -–—:")
    return bare, kept if kept and norm(kept) == norm(bare) else bare


def product_key(title: str, platform: str) -> str:
    """The product a title names within its game: the normalised comparison title. Copies of one game with equal keys
    are one product and one `LibraryRow` ("Foo", "FOO®", "Foo (Xbox Series X|S)"); any other key is another product
    ("Foo Deluxe Edition", "Foo Remastered"). The writer compares a row by this same key (`compare_title`), so two
    rows of one game never share a comparison title."""
    return norm(compare_titles(title, platform)[0])


def _product_id(gid: int, product: str) -> int:
    """A product's id: from the game and the product alone, so it never moves when the game's other products come
    and go, its copies are reordered, or the product gains or loses the primary slot."""
    digest = sha256(f"{gid}\n{product}".encode("utf-8")).digest()
    return -((1 + int.from_bytes(digest[:4], "big")) * PRODUCT_KEY_BASE + gid)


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
        if (not _positive(gid) or gid >= PRODUCT_KEY_BASE or not isinstance(title, str) or not title.strip()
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
    for gid, game in sorted(copies.items()):
        if len(years[gid]) != 1:
            raise ValueError("invalid Game Library collection row")  # one game, one IGDB year
        products = defaultdict(list)
        for option in game:
            products[product_key(option[2], PLATFORMS[option[0]])].append(option)
        # The primary product keeps the game's own key: the shortest normalised title (the base game beside its
        # editions), whatever the platforms, formats and order of the copies.
        primary = min(products, key=lambda product: (len(product), product))
        product_ids = {product: _product_id(gid, product) for product in products}
        if len(set(product_ids.values())) != len(product_ids):
            raise ValueError("invalid Game Library collection row")  # two products of one game under one id
        for product in sorted(products, key=lambda product: (product != primary, product)):
            options = products[product]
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
            product_id = product_ids[product]
            output.append(LibraryRow(-gid if product == primary else product_id, title, first.platform, "Owned",
                                     first.media, released, first.legacy_ids, tuple(licensed),
                                     next(iter(years[gid])), frozenset(game_dates[gid]), gid, product_id))
    return output


if __name__ == "__main__":
    import json
    import os
    from .xbox import UrllibHttp

    rows = read_collection(UrllibHttp(), os.environ["GAME_LIBRARY_URL"], os.environ["GAME_LIBRARY_READ_TOKEN"])
    print(json.dumps({"games": len({row.game_id for row in rows}), "products": len(rows), "per_platform": {
        p: sum(row.platform == p for row in rows) for p in PLATFORMS.values()
    }}))
