"""Microsoft sign-in for the library step: a rotating refresh token becomes Xbox Live and Store tokens.

Chain: refresh token -> Microsoft access token -> Xbox Live user token -> XSTS tokens (one for Xbox
Live, one for the Microsoft Store). Microsoft rotates the refresh token on every use, so the new one
is written to the token file before any Xbox Live call. The job never runs a device-code login: the
first token is a seed (env XBOX_REFRESH_TOKEN) made by the games repo's scripts/xbox-library.py.
Logs and errors name no token, XUID or gamertag; every token is handed to `on_secret` (the scrubber)
the moment it exists.
"""

from __future__ import annotations

import hashlib
import http.client
import json
import os
import urllib.error
import urllib.parse
import urllib.request
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Protocol

CLIENT_ID = "1f907974-e22b-4810-a9de-d9647380c97e"  # xbox.com's public sign-in client
SCOPE = "XboxLive.signin offline_access"
AUTHORITY = "https://login.microsoftonline.com/consumers/oauth2/v2.0"
XBL_URL = "https://user.auth.xboxlive.com/user/authenticate"
XSTS_URL = "https://xsts.auth.xboxlive.com/xsts/authorize"
RP_LIVE = "http://xboxlive.com"  # gamertag, XUID
RP_STORE = "http://mp.microsoft.com/"  # Collections, orders
TIMEOUT = 60
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"

XSTS_ERRORS = {
    2148916233: "this Microsoft account has no Xbox profile",
    2148916235: "Xbox Live isn't available in this account's region",
    2148916236: "this account needs adult verification",
    2148916237: "this account needs adult verification",
    2148916238: "this is a child account: add it to a Microsoft family first",
}

SIGN_IN_FIX = (
    "run the games repo's `scripts/xbox-library.py --token-file <tmp> login`, then put the new "
    "refresh token in OpenBao secret/apps/tools/xbox-wishlist-sync key XBOX_REFRESH_TOKEN"
)


class XboxError(Exception):
    """A Microsoft or Xbox call failed: the read is incomplete, so nothing may be planned from it."""


class SignInNeeded(XboxError):
    """No saved or seeded refresh token works: report it, don't fail the run."""


class Http(Protocol):
    def request(self, method: str, url: str, *, form: dict | None = None,
                json_body: dict | None = None, headers: dict | None = None) -> tuple[int, dict]: ...


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


class UrllibHttp:
    """HTTPS transport that never follows redirects and returns (status, the JSON object answered). A success (2xx)
    whose body isn't a JSON object is an XboxError: every endpoint here answers JSON, so anything else (a
    maintenance page, a truncated body) must never read as an answer without data. An error status's body is {}
    when it isn't a JSON object: the caller names the status."""

    def __init__(self, timeout: float = TIMEOUT):
        self._opener = urllib.request.build_opener(_NoRedirect)
        self.timeout = timeout  # seconds a request may take

    def request(self, method, url, *, form=None, json_body=None, headers=None):
        hdrs = {"User-Agent": UA, "Accept": "application/json"}
        data = None
        if form is not None:
            data = urllib.parse.urlencode(form).encode()
            hdrs["Content-Type"] = "application/x-www-form-urlencoded"
        elif json_body is not None:
            data = json.dumps(json_body).encode()
            hdrs["Content-Type"] = "application/json"
        hdrs.update(headers or {})
        # Failures name only the exception class: a URL or message can carry a token.
        try:
            req = urllib.request.Request(url, data=data, headers=hdrs, method=method)
            try:
                with self._opener.open(req, timeout=self.timeout) as resp:
                    status, raw = resp.status, resp.read()
            except urllib.error.HTTPError as e:
                status, raw = e.code, e.read()
        except (urllib.error.URLError, OSError, http.client.HTTPException, ValueError) as e:
            raise XboxError(f"network error: {type(e).__name__}") from None
        try:
            body = json.loads(raw.decode("utf-8", "replace")) if raw else None
        except ValueError:
            body = None
        if not isinstance(body, dict):
            if 200 <= status < 300:
                raise XboxError(f"unexpected response: HTTP {status} without a JSON object")
            body = {}
        return status, body


def xbl3(uhs: str, token: str) -> str:
    return f"XBL3.0 x={uhs};{token}"


@dataclass
class Session:
    uhs: str
    live_token: str = field(repr=False)
    store_token: str = field(repr=False)
    xuid: str = field(repr=False)
    gamertag: str = field(repr=False)

    def headers(self, rp: str, contract: str | None = None) -> dict:
        """Request headers for `rp` = "store" (Collections, orders) or "live" (Xbox Live)."""
        h = {
            "Authorization": xbl3(self.uhs, self.store_token if rp == "store" else self.live_token),
            "MS-CV": uuid.uuid4().hex[:16] + ".0",
            "Accept": "application/json",
            "Accept-Language": "en-US",
        }
        if contract:
            h["x-xbl-contract-version"] = str(contract)
        return h


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


class TokenStore:
    """The refresh token on disk (0600, atomic) beside the SHA-256 of the last seed used."""

    def __init__(self, path: Path, seed: str = ""):
        self.path = Path(path)
        self.seed = seed or ""

    def _read(self) -> dict | None:
        try:
            data = json.loads(self.path.read_text())
        except (FileNotFoundError, ValueError):
            return None
        return data if isinstance(data, dict) and data.get("refresh_token") else None

    def candidates(self) -> list[tuple[str, str]]:
        data = self._read()
        out: list[tuple[str, str]] = []
        if data:
            out.append(("file", data["refresh_token"]))
        if self.seed and (not data or data.get("seed_sha256") != _sha(self.seed)):
            out.append(("seed", self.seed))
        return out

    def save(self, token: str, source: str) -> None:
        data = self._read() or {}
        fingerprint = _sha(self.seed) if source == "seed" else data.get("seed_sha256")
        out = {"refresh_token": token}
        if fingerprint:
            out["seed_sha256"] = fingerprint
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_name(self.path.name + ".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as fh:
            json.dump(out, fh)
        os.replace(tmp, self.path)
        os.chmod(self.path, 0o600)


def refresh_access(http: Http, refresh_token: str) -> dict | None:
    """Trade a refresh token for an access token. None: Microsoft rejected the token (try another).

    Any other failure is an XboxError (a failed read). When no new refresh token comes back, the old
    one stays valid and is returned.
    """
    status, tok = http.request("POST", f"{AUTHORITY}/token", form={
        "grant_type": "refresh_token", "client_id": CLIENT_ID,
        "refresh_token": refresh_token, "scope": SCOPE})
    if status == 400 and tok.get("error"):
        return None
    if status != 200 or not tok.get("access_token"):
        raise XboxError(f"Microsoft sign-in failed: HTTP {status}")
    return {"access_token": tok["access_token"],
            "refresh_token": tok.get("refresh_token") or refresh_token}


def xbl_user_token(http: Http, access_token: str) -> tuple[str, str]:
    status, j = http.request(
        "POST", XBL_URL, headers={"x-xbl-contract-version": "1"},
        json_body={"RelyingParty": "http://auth.xboxlive.com", "TokenType": "JWT",
                   "Properties": {"AuthMethod": "RPS", "SiteName": "user.auth.xboxlive.com",
                                  "RpsTicket": f"d={access_token}"}})
    try:
        return j["Token"], j["DisplayClaims"]["xui"][0]["uhs"]
    except (KeyError, IndexError, TypeError):
        raise XboxError(f"Xbox Live sign-in failed: HTTP {status}") from None


def xsts_token(http: Http, user_token: str, rp: str) -> tuple[str, dict]:
    status, j = http.request(
        "POST", XSTS_URL, headers={"x-xbl-contract-version": "1"},
        json_body={"RelyingParty": rp, "TokenType": "JWT",
                   "Properties": {"UserTokens": [user_token], "SandboxId": "RETAIL"}})
    try:
        if status != 200:
            raise KeyError
        return j["Token"], j["DisplayClaims"]["xui"][0]
    except (KeyError, IndexError, TypeError):
        x = j.get("XErr")
        why = XSTS_ERRORS.get(x) or (f"XErr {x}" if x else "")
        raise XboxError(f"Xbox token for {rp} refused: HTTP {status}" + (f", {why}" if why else "")) from None


def open_session(http: Http, store: TokenStore, on_secret: Callable[[str], None]) -> Session:
    """Sign in with the first working refresh token (file, then a new seed) and open a Session."""
    cands = store.candidates()
    for _, token in cands:
        on_secret(token)
    tok, source = None, ""
    for source, token in cands:
        tok = refresh_access(http, token)
        if tok:
            break
    if not tok:
        raise SignInNeeded("Microsoft sign-in needed: no saved or seeded refresh token works; " + SIGN_IN_FIX)
    on_secret(tok["refresh_token"])
    on_secret(tok["access_token"])
    # The rotated token goes to disk before any Xbox Live call: a crash after this loses nothing.
    if source == "seed" or tok["refresh_token"] != dict(cands)["file"]:
        store.save(tok["refresh_token"], source)
    user, _ = xbl_user_token(http, tok["access_token"])
    on_secret(user)
    live, claims = xsts_token(http, user, RP_LIVE)
    on_secret(live)
    shop, _ = xsts_token(http, user, RP_STORE)
    on_secret(shop)
    return Session(uhs=claims["uhs"], live_token=live, store_token=shop,
                   xuid=str(claims.get("xid") or ""), gamertag=str(claims.get("gtg") or ""))


# ---- Reads: Collections licences, Store orders and the public Store catalog

COLLECTIONS_URL = "https://collections.mp.microsoft.com/v7.0/collections/query"
ORDERS_URL = "https://purchase.mp.microsoft.com/v7.0/users/me/orders"
CATALOG_URL = "https://displaycatalog.mp.microsoft.com/v7.0/products"
PLATFORM_NAMES = {"Windows.Desktop": "PC", "Windows.Universal": "PC", "Windows.Xbox": "Xbox"}
MAX_PAGES = 1000
EMPTY_PAGES = 3  # consecutive empty Collections pages that still carry a token: the read ends, not exhausted
CATALOG_BATCH = 20


def _page_items(status: int, body: dict, what: str) -> list:
    """The `items` of a page; any non-200 page, or one without an items list, is a failed read (no URL in the
    message): a page read as empty would end the paging with part of the data."""
    if status != 200:
        raise XboxError(f"{what} failed: HTTP {status}")
    items = body.get("items")
    if not isinstance(items, list):
        raise XboxError(f"{what} failed: unexpected response (no items list)")
    return items


@dataclass(frozen=True)
class CollectionsRead:
    """The licences read, and whether the read ended on a page without a continuation token (`exhausted`) rather
    than after `EMPTY_PAGES` consecutive empty pages that still carried one."""
    items: list[dict]
    exhausted: bool


def read_collections(http: Http, s: Session, market: str = "US") -> CollectionsRead:
    """Every licence on the account (all validity types). A page with no continuation token ends the read
    (exhausted). An empty page that still carries one is followed, but `EMPTY_PAGES` of them in a row end the read
    with what was read, not exhausted: never worse for the job than the original rule, which ended on the first
    empty page. Any failed page, and more than `MAX_PAGES` pages, raises: nothing partial."""
    body = {"maxPageSize": 100, "excludeDuplicates": True, "market": market, "validityType": "All",
            "beneficiaries": [{"identityType": "xuid", "identityValue": s.xuid,
                               "localTicketReference": "xbox-library"}]}
    items: list[dict] = []
    token = None
    empty = 0
    for _ in range(MAX_PAGES):
        page = dict(body, continuationToken=token) if token else dict(body)
        status, j = http.request("POST", COLLECTIONS_URL, json_body=page, headers=s.headers("store"))
        got = _page_items(status, j, "Collections query")
        items += got
        token = j.get("continuationToken")
        if not token:
            return CollectionsRead(items, exhausted=True)
        empty = 0 if got else empty + 1
        if empty >= EMPTY_PAGES:
            return CollectionsRead(items, exhausted=False)
    raise XboxError("Collections query failed: too many pages")


def fetch_collections(http: Http, s: Session, market: str = "US") -> list[dict]:
    """Every licence on the account, as `read_collections` reads them."""
    return read_collections(http, s, market).items


def fetch_orders(http: Http, s: Session) -> list[dict]:
    """Every Store order, following @nextLink. Any failed page raises: nothing partial."""
    orders: list[dict] = []
    url: str | None = ORDERS_URL
    for _ in range(MAX_PAGES):
        status, j = http.request("GET", url, headers=s.headers("store"))
        orders += _page_items(status, j, "orders query")
        url = j.get("@nextLink")
        if not url:
            return orders
        if not isinstance(url, str):
            raise XboxError("orders query failed: unexpected response")
    raise XboxError("orders query failed: too many pages")


@dataclass(frozen=True)
class Product:
    pid: str
    title: str
    kind: str
    title_id: str | None
    platforms: tuple[str, ...]  # "PC" / "Xbox" from the SKU packages
    gen: tuple[str, ...]  # Properties.XboxConsoleGenOptimized, e.g. ("ConsoleGen9",); () for PC-only apps


def _product(p: dict) -> Product:
    lp = (p.get("LocalizedProperties") or [{}])[0]
    platforms = {PLATFORM_NAMES.get(d.get("PlatformName"), d.get("PlatformName"))
                 for sku in p.get("DisplaySkuAvailabilities") or []
                 for pk in ((sku.get("Sku") or {}).get("Properties") or {}).get("Packages") or []
                 for d in pk.get("PlatformDependencies") or []}
    gen = (p.get("Properties") or {}).get("XboxConsoleGenOptimized") or ()
    return Product(
        pid=p["ProductId"], title=lp.get("ProductTitle", ""), kind=p.get("ProductType", ""),
        title_id=next((a.get("Value") for a in p.get("AlternateIds") or []
                       if a.get("IdType") == "XboxTitleId"), None),
        platforms=tuple(sorted(x for x in platforms if x)), gen=tuple(gen))


def catalog_lookup(http: Http, pids: list[str], market: str = "US") -> dict[str, Product]:
    """Public Store catalog (no auth), 20 ids a request. A product the catalog omits is absent."""
    out: dict[str, Product] = {}
    pids = list(dict.fromkeys(pids))
    for i in range(0, len(pids), CATALOG_BATCH):
        query = urllib.parse.urlencode({"bigIds": ",".join(pids[i:i + CATALOG_BATCH]),
                                        "market": market, "languages": "en-US"})
        status, j = http.request("GET", f"{CATALOG_URL}?{query}")
        if status != 200:
            raise XboxError(f"catalog lookup failed: HTTP {status}")
        try:
            for p in j.get("Products") or []:
                prod = _product(p)
                out[prod.pid] = prod
        except (KeyError, TypeError, AttributeError, IndexError):
            raise XboxError("catalog lookup failed: unexpected response") from None
    return out
