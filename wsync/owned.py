"""What the Microsoft account owns, one OwnedGame per game, and the title keys used to match Store
titles with TrueAchievements titles.

Ported from the games repo's scripts/xbox-library.py (summarize, acquisition/evidence, the key
functions). New here: accents fold ("Örbit" == "Orbit") and a bare trailing platform phrase
("... Xbox One & Xbox Series X|S") is dropped.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from datetime import datetime, timezone

from .xbox import Product

ORDER_KINDS = {"game": "Game", "durable": "Durable", "application": "Application", "pass": "Pass",
               "consumable": "Consumable", "unmanagedconsumable": "UnmanagedConsumable"}

ROMAN = {"2": "ii", "3": "iii", "4": "iv", "5": "v", "6": "vi", "7": "vii", "8": "viii", "9": "ix"}
PLATFORM_TAG = re.compile(r"\((?:xbox one|xbox 360|xbox series x\s*\|?\s*s|xbox series x|windows|pc|xbox|ios|android)\)")
PLATFORM_SUFFIX = re.compile(r"(?:\s+(?:for|on)\s+(?:windows(?:\s*10)?|xbox one|xbox series x\s*\|?\s*s)"
                             r"|\s+xbox series x\s*\|\s*s)\s*$")
# A bare phrase at the very end ("Ball 21 Xbox One", "Ball 22 Xbox One and Xbox Series X|S"). It needs a
# title before it, so a title that is only a platform name, or one that has it mid-title, is left alone.
_PLAT = r"(?:xbox series x\s*\|\s*s|xbox series x|xbox one)"
BARE_PLATFORM = re.compile(rf"(?<=\S)\s+(?:(?:for|on)\s+)?{_PLAT}(?:\s+and\s+{_PLAT})*\s*$")
SEP = re.compile(r"\s+[-–—]\s+|\s*:\s*")  # " - ", " – ", ":"; not "Cross-Gen"
EPISODE = re.compile(r"(?:\s+[-–—]\s+|\s*:\s*)episode\s+\d+.*$")
# A final " - Something Edition" / ": Something Bundle" segment is a purchase tier, unless it names a version that
# TrueAchievements lists as its own game (Definitive, Remastered, Game of the Year, Ultimate, Legendary...).
TIER_END = re.compile(r"\b(?:edition|bundle)\s*$")
PROTECTED = re.compile(r"\b(?:definitive|anniversary|remaster\w*|enhanced|director|hd|complete|legendary|year|goty|"
                       r"ultimate|special|royal|golden)\b")
TIER_PLAIN = re.compile(r"\s+(?:standard|launch|digital|digital deluxe|super deluxe|deluxe|gold|premium|day one|"
                        r"console|windows|reloaded|vault|cross-gen)\s+(?:edition|bundle)\s*$")
NOISE = re.compile(r"\b(?:demo|beta|trial|test drive|pre-?order|pre-?purchase|tech test|(?:big|closed|open) alpha|"
                   r"artbook|soundtrack|upgrade|bonus content)\b", re.I)
TRAILING_TAG = re.compile(r"\s*\((?!\d{4}\))[^)]*\)\s*$")  # "(BATTLEMODE)", but not "(2008)"
HINT_WORDS = re.compile(r"\b(?:edition|bundle|collection|expansion|part|pack|season|episode|chapter|dlc|pass)\b")
SEQUEL_WORDS = set(ROMAN.values()) | {"x", "remake", "remaster", "remastered", "rebirth", "reborn", "reunion", "re"}
RANK = {"bought": 0, "claim": 1, "free": 2}
EVIDENCE_RANK = {"paid": 0, "claim": 1, "unknown-order": 2, "legacy": 3, "free": 4}
UNTITLED = "an untitled product"  # how a log line or a ping names a product the Store gives no title


@dataclass(frozen=True)
class OwnedGame:
    key: str  # game_key of its title
    title: str  # the shortest Store title among its products
    pids: tuple[str, ...]  # every product id folded into this game
    source: str  # "collections" when any product has a Collections licence, else "orders"
    acquisition: str  # "bought" | "claim" | "free", the strongest across its products
    evidence: str  # "paid" | "claim" | "unknown-order" | "legacy" | "free", the strongest
    gen: tuple[str, ...]  # union of the products' console generations, ConsoleGen8 before ConsoleGen9
    # a product lists its platforms in the catalog and none of those that do includes Xbox; a product without
    # platform data (a bundle's entry lists none) neither proves nor disproves it
    pc_only: bool
    # the latest acquisition of its products, UTC ISO text: an owning licence's acquiredDate or a purchased order
    # line's orderPlacedDate; None when none is known (and in pass state stored before this field existed)
    acquired: str | None = None


def shown_title(title: str, pids) -> str:
    """A title for a log line or a ping: an untitled product's title is its product ID (`owned_games` falls back to
    it), which log lines and pings never carry (issues and the Vikunja tasks may: an override is keyed by it)."""
    return UNTITLED if title in pids else title


# ---------------------------------------------------------------- what is owned

def _line_kept(li):
    return li.get("billingState") != "Refunded" and li.get("fulfillmentState") not in ("Revoked", "Canceled")


def summarize(items, orders, catalog):
    """One row per product: owned from an active, non-trial licence, or from a purchased order line that
    Collections doesn't list (Xbox 360 / original Xbox games bought in the modern store)."""
    rows = {}
    for it in items:
        pid = it.get("productId")
        if not pid:
            continue
        trial = bool(it.get("isTrial")) or it.get("skuType") == "Trial"
        status = it.get("status") or "Active"
        r = rows.setdefault(pid, {"product_id": pid, "title": "", "kind": it.get("productKind") or "",
                                  "source": "collections", "owned": False, "trial": False, "statuses": [],
                                  "acquired": ""})
        r["owned"] = r["owned"] or (status == "Active" and not trial)
        r["trial"] = r["trial"] or trial
        if status not in r["statuses"]:
            r["statuses"].append(status)
        acquired = it.get("acquiredDate") or ""
        if acquired and (not r["acquired"] or acquired < r["acquired"]):
            r["acquired"] = acquired
    for o in orders:
        if o.get("orderState") != "Purchased":
            continue
        for li in o.get("orderLineItems") or []:
            pid = li.get("productId")
            if not pid or pid in rows or not _line_kept(li):
                continue
            kind = li.get("productType") or ""
            rows[pid] = {"product_id": pid, "title": li.get("title") or "",
                         "kind": ORDER_KINDS.get(kind.lower(), kind), "source": "orders", "owned": True,
                         "trial": False, "statuses": ["Purchased"], "acquired": o.get("orderPlacedDate") or ""}
    for pid, r in rows.items():
        c = catalog.get(pid)
        r["title"] = (c.title if c else "") or r["title"]
        r["kind"] = r["kind"] or (c.kind if c else "")
        r["title_id"] = c.title_id if c else None
    return sorted(rows.values(), key=lambda r: (r["title"] or r["product_id"]).lower())


def order_line_amounts(orders):
    """{(order ID, product ID): amount paid} for completed purchases."""
    out = {}
    for o in orders:
        if o.get("orderState") != "Purchased":
            continue
        for li in o.get("orderLineItems") or []:
            if li.get("productId") and _line_kept(li):
                amt = li.get("totalAmount")
                out[(o.get("orderId"), li["productId"])] = float(amt if amt is not None else li.get("retailPrice") or 0)
    return out


def order_totals(orders):
    """{order ID: total paid} for completed purchases."""
    out = {}
    for (oid, _), amt in order_line_amounts(orders).items():
        out[oid] = out.get(oid, 0.0) + amt
    return out


def acquisition(pid, licences, lines, order_amount=None, totals=None):
    """How a product was acquired: bought; claim (no order, permanent licence: Disc to Digital, a code); or free
    ($0: Games with Gold, free-to-play, promotions). A licence from before the order history (Sept 2016) ends
    ~100 years after it was acquired; Games with Gold ones among them carry licensingRequired."""
    if not licences:
        return "bought" if (order_amount or 0) > 0 else "free"
    totals = totals or {}
    kinds = set()
    for lic in licences:
        oid = lic.get("orderId")
        if oid:
            amt = lines.get((oid, pid))
            if amt is None:
                amt = totals.get(oid)  # a pack or bundle order: what the whole order cost
            kinds.add("bought" if amt is None or amt > 0 else "free")  # still none: older than the history
        elif (lic.get("endDate") or "").startswith("9999"):
            kinds.add("claim")
        else:
            kinds.add("free" if lic.get("licensingRequired") else "bought")
    return min(kinds, key=RANK.get)


def evidence(pid, licences, lines, totals, order_amount=None):
    """How firm the ownership is: paid (a charged order line, or the paid order a bundle came in), claim (a
    permanent licence without an order), unknown-order (its order is missing from the history), legacy (a
    licence from before the order history; EA Access handed some out), free ($0)."""
    if not licences:
        return "paid" if (order_amount or 0) > 0 else "free"
    found = set()
    for lic in licences:
        oid = lic.get("orderId")
        if oid:
            amt = lines.get((oid, pid))
            if amt is None:
                amt = totals.get(oid)
            found.add("unknown-order" if amt is None else "paid" if amt > 0 else "free")
        elif (lic.get("endDate") or "").startswith("9999"):
            found.add("claim")
        else:
            found.add("free" if lic.get("licensingRequired") else "legacy")
    return min(found, key=EVIDENCE_RANK.get)


def _when(text) -> datetime | None:
    """A Microsoft date-time (ISO 8601, UTC when it has no offset); None when there is none or it can't be read."""
    if not isinstance(text, str) or not text.strip():
        return None
    try:
        when = datetime.fromisoformat(text.strip())
    except ValueError:
        return None
    return when if when.tzinfo else when.replace(tzinfo=timezone.utc)


def _latest(licences: dict[str, list], orders) -> dict[str, datetime]:
    """{product ID: its latest acquisition}: the acquiredDate of its owning (active, non-trial) licences and the
    orderPlacedDate of the purchased orders with a kept line for it. A date that can't be read is left out."""
    out: dict[str, datetime] = {}

    def note(pid, text):
        when = _when(text)
        if pid and when is not None and (pid not in out or when > out[pid]):
            out[pid] = when
    for pid, lics in licences.items():
        for lic in lics:
            note(pid, lic.get("acquiredDate"))
    for o in orders:
        if o.get("orderState") != "Purchased":
            continue
        for li in o.get("orderLineItems") or []:
            if _line_kept(li):
                note(li.get("productId"), o.get("orderPlacedDate"))
    return out


def _strongest(e, row):
    """Folds another product of the same game into e: the strongest acquisition and evidence win."""
    if RANK.get(row.get("acquisition"), 9) < RANK.get(e.get("acquisition"), 9):
        e["acquisition"] = row["acquisition"]
    if EVIDENCE_RANK.get(row.get("evidence"), 9) < EVIDENCE_RANK.get(e.get("evidence"), 9):
        e["evidence"] = row["evidence"]


def owned_games(items, orders, catalog: dict[str, Product]) -> list[OwnedGame]:
    """One OwnedGame per game (owned, kind Game, not a demo/beta/extra), strongest evidence kept, with the latest
    acquisition of its products."""
    lines, totals = order_line_amounts(orders), order_totals(orders)
    licences: dict[str, list] = {}
    for it in items:
        if (it.get("status") or "Active") == "Active" and not it.get("isTrial") and it.get("skuType") != "Trial":
            licences.setdefault(it.get("productId"), []).append(it)
    latest = _latest(licences, orders)
    paid: dict[str, float] = {}
    for (_, pid), amt in lines.items():
        paid[pid] = max(paid.get(pid, 0.0), amt)
    groups: dict[str, dict] = {}
    for r in summarize(items, orders, catalog):
        if not r["owned"] or r["kind"] != "Game" or is_noise(r["title"]):
            continue
        pid = r["product_id"]
        row = dict(r, acquisition=acquisition(pid, licences.get(pid, []), lines, paid.get(pid), totals),
                   evidence=evidence(pid, licences.get(pid, []), lines, totals, paid.get(pid)))
        key = (r["source"], game_key(r["title"]) or pid)  # a Collections and an orders-only product stay apart
        e = groups.get(key)
        if e is None:
            groups[key] = {"title": r["title"] or pid, "pids": [pid], "collections": r["source"] == "collections",
                           "acquisition": row["acquisition"], "evidence": row["evidence"], "gen": set(),
                           "platforms_known": False, "xbox": False, "acquired": None}
            e = groups[key]
        else:
            e["pids"].append(pid)
            e["collections"] = e["collections"] or r["source"] == "collections"
            if r["title"] and len(r["title"]) < len(e["title"]):
                e["title"] = r["title"]
            _strongest(e, row)
        when = latest.get(pid)
        if when is not None and (e["acquired"] is None or when > e["acquired"]):
            e["acquired"] = when
        c = catalog.get(pid)
        if c:
            e["gen"].update(c.gen)
            if c.platforms:  # a bundle's entry lists none: no evidence either way
                e["platforms_known"] = True
                e["xbox"] = e["xbox"] or "Xbox" in c.platforms
    out = [OwnedGame(key=game_key(e["title"]) or e["pids"][0], title=e["title"], pids=tuple(sorted(e["pids"])),
                     source="collections" if e["collections"] else "orders", acquisition=e["acquisition"],
                     evidence=e["evidence"], gen=tuple(sorted(e["gen"])),
                     pc_only=e["platforms_known"] and not e["xbox"],
                     acquired=e["acquired"].astimezone(timezone.utc).isoformat() if e["acquired"] else None)
           for e in groups.values()]
    return sorted(out, key=lambda g: g.title.lower())


def product_entries(items, orders, catalog: dict[str, Product]) -> tuple[list[dict], dict]:
    """One entry per Store product `owned_games` folds (owned, kind Game, not noise), unfolded: each with its own
    evidence, acquisition, platforms, generations and latest acquisition. Also the accounting: every input record
    (an item, an order line, or an order whose lines are not a list) is put in exactly one place, so a reader can
    tell a complete read from a truncated one. A record that cannot be classified (not a dict; an order whose
    lines are not a list) counts in `inputs` only, so `accounted < inputs`."""
    accounted = 0
    dropped: dict[str, int] = {}
    clean_items = [it for it in items if isinstance(it, dict)]
    clean_orders = []
    for o in orders:
        if isinstance(o, dict) and (o.get("orderLineItems") is None or isinstance(o["orderLineItems"], list)):
            clean_orders.append(dict(o, orderLineItems=[li for li in o.get("orderLineItems") or []
                                                        if isinstance(li, dict)]))
    inputs = len(items) + sum(1 if not isinstance(o, dict) or not (o.get("orderLineItems") is None
                                                                   or isinstance(o["orderLineItems"], list))
                              else len(o.get("orderLineItems") or []) for o in orders)

    lines, totals = order_line_amounts(clean_orders), order_totals(clean_orders)
    licences: dict[str, list] = {}
    for it in clean_items:
        if (it.get("status") or "Active") == "Active" and not it.get("isTrial") and it.get("skuType") != "Trial":
            licences.setdefault(it.get("productId"), []).append(it)
    latest = _latest(licences, clean_orders)
    paid: dict[str, float] = {}
    for (_, pid), amt in lines.items():
        paid[pid] = max(paid.get(pid, 0.0), amt)
    line_titles: dict[str, str] = {}  # a kept order line's title: `summarize` skips it for licensed products
    for o in clean_orders:
        if o.get("orderState") == "Purchased":
            for li in o["orderLineItems"]:
                if li.get("productId") and _line_kept(li) and li.get("title"):
                    line_titles.setdefault(li["productId"], li["title"])

    entries, fate = [], {}  # fate: product ID -> None (an entry) or the reason its records are dropped
    for r in summarize(clean_items, clean_orders, catalog):
        pid = r["product_id"]
        if not r["owned"]:
            fate[pid] = "not-owned"
        elif r["kind"] != "Game":
            fate[pid] = "not-a-game"
        elif is_noise(r["title"]):
            fate[pid] = "noise"
        else:
            fate[pid] = None
            c = catalog.get(pid)
            when = latest.get(pid)
            title = r["title"] or line_titles.get(pid) or ""  # never the product ID: the service reads it as a title
            entries.append({"key": pid, "title": title, "kind": "game", "fields": {
                "evidence": evidence(pid, licences.get(pid, []), lines, totals, paid.get(pid)),
                "acquisition": acquisition(pid, licences.get(pid, []), lines, paid.get(pid), totals),
                "platforms": sorted(c.platforms) if c else [], "gens": sorted(c.gen) if c else [],
                "acquired": when.astimezone(timezone.utc).isoformat() if when else None,
                "game_key": game_key(title) or pid}})

    def settle(reason):
        nonlocal accounted
        accounted += 1
        if reason:
            dropped[reason] = dropped.get(reason, 0) + 1

    for it in clean_items:
        pid = it.get("productId")
        settle("no-product-id" if not pid else fate[pid])
    for o in clean_orders:
        for li in o["orderLineItems"]:
            pid = li.get("productId")
            if o.get("orderState") != "Purchased":
                settle("order-not-purchased")
            elif not pid:
                settle("no-product-id")
            elif not _line_kept(li):
                settle("line-not-kept")
            else:
                settle(fate[pid])
    entries.sort(key=lambda e: (e["title"].lower(), e["key"]))
    return entries, {"inputs": inputs, "accounted": accounted, "dropped": dropped}


# ---------------------------------------------------------------- title keys

def _words(t):
    return " ".join(ROMAN.get(w, w) for w in re.sub(r"[^\w\s]", " ", t).split())


def _fold(t):
    """Accents off: NFKD, then drop the combining marks."""
    return "".join(ch for ch in unicodedata.normalize("NFKD", t) if not unicodedata.combining(ch))


def _keys(title):
    """(cleaned title, game key): the game key also drops a purchase tier, an episode and a mode tag."""
    t = (title or "").lower().replace("&", " and ").replace("’", "'")
    for ch in "®™©":  # before NFKD, which would turn ™ into "tm"
        t = t.replace(ch, "")
    t = _fold(t)
    # " - Xbox One" leaves " -" behind: dropped too, or it would block the tier and separator rules below
    t = PLATFORM_SUFFIX.sub("", BARE_PLATFORM.sub("", PLATFORM_TAG.sub(" ", t).strip())).rstrip(" -–—:")
    b = TRAILING_TAG.sub("", EPISODE.sub("", t))
    seps = list(SEP.finditer(b))
    if seps:
        seg = b[seps[-1].end():]
        if TIER_END.search(seg) and not PROTECTED.search(seg):
            b = b[:seps[-1].start()]
    b = TIER_PLAIN.sub("", b)
    return _words(t), _words(b)


def match_keys(title) -> set[str]:
    """Comparable forms of a game title: the cleaned title and its game key."""
    return {k for k in _keys(title) if k}


def game_key(title) -> str:
    return _keys(title)[1]


def same_game(a, b) -> bool:
    return bool(match_keys(a) & match_keys(b))


def is_noise(title) -> bool:
    return bool(NOISE.search(title or ""))


def _sequel(rest):
    w = rest.split()[:1]
    return bool(w) and (w[0].isdigit() or w[0] in SEQUEL_WORDS)


def hint(keys, titles) -> str | None:
    """A TA title that may be the same game, for a human to check: the shortest TA title that extends this one
    ("Arena" -> "Arena: Champions of the Realm"), else the longest TA title this one extends with an edition,
    bundle or expansion word ("Demon Hunt IV - Ultimate Edition" -> "Demon Hunt IV"). Sequels never count."""
    longer = shorter = None
    for title in titles:
        for tk in match_keys(title):
            for k in keys:
                if tk.startswith(k + " ") and not _sequel(tk[len(k):]):
                    if longer is None or len(tk) < len(longer[0]):
                        longer = (tk, title)
                elif k.startswith(tk + " ") and not _sequel(k[len(tk):]) and HINT_WORDS.search(k[len(tk):]):
                    if shorter is None or len(tk) > len(shorter[0]):
                        shorter = (tk, title)
    return (longer or shorter or (None, None))[1]
