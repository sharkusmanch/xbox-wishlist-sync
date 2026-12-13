# xbox-wishlist-sync

A Kubernetes CronJob that mirrors an Xbox wishlist every four hours onto a Deku Deals wishlist
and a TrueAchievements wishlist. The Xbox wishlist is never written. See `docs/design.md` for the
design, and `docs/ta-protocol.md` / `docs/deku-protocol.md` for how each site is driven.

A second step of the same run adds the Xbox games TrueAchievements lists as **Owned** to the Deku
Deals collection, so owned games stop showing up in Deku's deals (add-only; see
[Deku collection step](#deku-collection-step)).

The Xbox wishlist arrives as a JSON feed file (a list of records with `productId`, `title`,
`productKind`, `platforms` and so on). The run aborts without writing anything if the feed is
missing, stale, empty or has shrunk sharply since the last run.

## Running

```
python -m wsync [--only deku|ta|collection|library|push] [--dry-run | --apply] [--no-report] [--accept-feed-count N]
```

- `--dry-run` / `--apply` override `DRY_RUN`. With neither, `DRY_RUN` decides, and anything but
  `false`/`0`/`no`/`off` (including unset) means a dry run.
- `--only deku|ta` syncs one list (and skips the collection step). Problem tasks for the other
  list are left as they are. `--only collection` runs only the Deku collection step: no feed is
  read and no wishlist is touched (it needs both logins). `--only library` runs only the
  library step (below): no feed, no wishlist, no Deku (it needs the TrueAchievements login and the
  Microsoft token). `--only deku|ta|collection` skip the library step. `--only push` runs only
  the push step (see `GAME_LIBRARY_URL` below): it delivers what is already pending and reads
  nothing. `--only deku|ta` skip the push step.
- `--no-report` sends nothing to Vikunja or Apprise; the plan is only logged. Use it for local
  runs.
- Exit code 0 means a clean run; 1 means a list-level failure (feed, state or overrides
  rejected, a wishlist read, a login, a write, or a post-write check failed); 2 is a bad command
  line or environment value. A failed lookup for a single game is only a warning: the game counts
  as ambiguous for that run (removals pause) and is retried at a later run (a TrueAchievements
  lookup after a back-off; see [DRY_RUN warning](#dry_run-warning)).
- Apprise gets a failure ping only when the set of failures differs from the last run's (numbers
  in the messages are ignored), so a persistent problem pings once, not hourly. A clean run
  resets it.
- No write (add, update or removal) starts more than 45 minutes into a run (the job is killed at
  50); the rest wait for the next run and the summary says how many.
- SIGTERM (the job's deadline, or the pod being stopped) ends the run at once: no further writes,
  the state is saved with what the run learned, and the exit code is 1. The next run reconciles
  any write that was cut short.

Each run validates the Xbox feed and overrides, reads the Deku wishlist, and compares the desired
TA entries with the last complete wishlist read for this account. Reordered records, feed
timestamps and prices leave the TA comparison unchanged. Known missing titles keep their individual
retry dates. If a retry still finds no match, it needs no wishlist read.

The first run establishes a TA baseline. A live run that finds a potential add or removal reads
the current TA wishlist and plans again before writing. It saves a new snapshot after verifying
the writes. An interrupted write or failed verification requires another complete read. A dry
run can preview changes from the saved snapshot. Edits made directly on TA become visible at
the next live read. The snapshot keeps its read time: once it is `WSYNC_TA_WISHLIST_MAX_AGE_DAYS`
old (default 7), or has no usable read time (a snapshot saved before this setting existed), the next
run reads TA live even when nothing changed on the Xbox side, so an edit made on TA itself is repaired
within a week. That read counts against the day's TA request budget like any other (no room: it waits
for a later run) and fails the same way (a Cloudflare 403 is an issue and the run exits 1); a failed
read keeps the old snapshot and its read time. The Xbox and Steam wishlist calendar feeds refresh independently.

## Configuration

| Variable | Purpose |
|----------|---------|
| `WSYNC_FEED` | Feed file (default `/feed/wishlist.json`) |
| `WSYNC_LISTS` | Lists the wishlist mirror writes: `deku`, `ta` or both comma-separated (default both). `none` switches the mirror off: no feed is read and no wishlist is touched, while the collection, library and push steps still run. `--only` overrides it |
| `WSYNC_STATE` | State file (default `/state/state.json`). Use a separate directory for each account. The Deku and TA session files (`deku-session`, `ta-session`, mode 600) live next to it. |
| `WSYNC_OVERRIDES` | Manual match overrides, JSON (default `/config/overrides.json`) |
| `WSYNC_FEED_MAX_AGE_HOURS` | Oldest feed accepted, by file mtime (default 6) |
| `WSYNC_TA_READ_AFTER` | `HH:MM` (UTC): read the TA collection once a day, at the first run past this time (set it just after TA's daily purchase import); a read from before the last such time, e.g. after downtime, is redone at the next run. Unset: at most once every 24 h |
| `WSYNC_TA_WISHLIST_MAX_AGE_DAYS` | Days (default 7, fractions allowed, 0 = every run, at most 36500) after which the stored TA wishlist is read live once even when the Xbox side has not changed (see "Running") |
| `WSYNC_ACCEPT_FEED_COUNT` | Shrink-guard recovery, see below (same as `--accept-feed-count`) |
| `DEKU_EMAIL`, `DEKU_PASSWORD`, `DEKU_WISHLIST_ID` | Deku Deals account |
| `TA_GAMERTAG`, `TA_PASSWORD`, `FLARESOLVERR_URL` | TrueAchievements account, and a FlareSolverr v3 `/v1` endpoint used only for Cloudflare clearances (see below) |
| `VIKUNJA_URL`, `VIKUNJA_TOKEN` | Task reporting (project "Wishlist Sync") |
| `APPRISE_URL` | Notifications |
| `DRY_RUN` | `true` (default) plans only; `false` applies changes |
| `COLLECTION_SOURCE` | Set to `game-library` to source Deku collection additions from confirmed Xbox copies. The default `trueachievements` uses the existing TA collection reader. |
| `GAME_LIBRARY_READ_TOKEN` | Read-only token for the Game Library collection endpoint. Use a separate `GAME_LIBRARY_TOKEN` for ingest. |
| `COLLECTION_DRY_RUN` | The collection step's own switch: `true` (default) plans only; `false` adds to the Deku collection. A dry run (`DRY_RUN` or `--dry-run`) is always dry here too |
| `LIBRARY_DRY_RUN` | The library step's own switch: `true` (default) plans only; `false` writes to the TrueAchievements Game Collection. A dry run (`DRY_RUN` or `--dry-run`) is always dry here too |
| `WSYNC_LIBRARY_AFTER` | `HH:MM` (UTC, default `12:30`): the library step's daily pass starts at the first run past this time. Keep it just after TA's own daily purchase import (about 12:30 UTC), so the pass doesn't look up and write games TA adds itself, and at `WSYNC_TA_READ_AFTER`: the pass and the collection step's daily read then fall in the same run and share one TA collection read (see "Library step") |
| `XBOX_REFRESH_TOKEN` | The Microsoft sign-in's **seed**: a refresh token used only when the token file has none that works, or when it is new (see "Microsoft sign-in") |
| `WSYNC_XBOX_TOKEN` | The rotating Microsoft refresh token's file (default `/state/xbox-token.json`, mode 600) |
| `WSYNC_LIBRARY_LOOKUPS` | The library step's TA page lookups per run, in games (default 10) |
| `WSYNC_LIBRARY_LOOKUPS_PER_DAY` | The same per UTC day, across the day's runs (default 40) |
| `WSYNC_LIBRARY_BUDGET` | The library step's TA writes per run, in games (default 25) |
| `WSYNC_TA_GAP`, `WSYNC_TA_JITTER` | Seconds from one TrueAchievements request's start to the next: the gap (default 4.0) plus up to the jitter at random (default 3.0). One meter paces every TA request of a run, redirect hops, login pages and Cloudflare clearances included |
| `WSYNC_TA_DAILY_BUDGET` | The most TA requests a UTC day, across its runs, clearances included (default 300); counted in the state file |
| `WSYNC_TA_BUDGET_WISHLIST`, `WSYNC_TA_BUDGET_LIBRARY`, `WSYNC_TA_BUDGET_COLLECTION`, `WSYNC_TA_BUDGET_OTHER` | Each step's share of that day (defaults 80, 160, 60, 20); the wishlist share also covers the Disc to Digital lists. A step without room for its next unit of TA work stops quietly (a warning: no issue, no back-off, its problem tasks left as they are); while the wishlist share or the ceiling is spent, one Vikunja task a UTC day, "TrueAchievements request budget spent", says so (it closes at the first run of a later day with room). A share or ceiling of 0 turns those requests off: they are refused quietly and never reported as spent (no task) |
| `GAME_LIBRARY_URL`, `GAME_LIBRARY_TOKEN` | The game library service's base URL (e.g. `https://library.example`) and its ingest token for the `xbox-ta` and `xbox-microsoft` sources. The push step is off until both are set (one warning a run while only one is) |
| `GAME_LIBRARY_PUSH_TA` | Set to false to publish only Microsoft Store snapshots and failures. Defaults to true. |
| `COLLECTION_360_DRY_RUN` | Xbox 360 games in the collection step: `true` (default) lists them in their own review task; `false` adds them. A dry collection step is always dry here too |

The **push step** runs last in every run that runs the library or the collection step: it sends
the game library the TrueAchievements collection rows and the Microsoft licences per Store
product that those steps read, each read once (`PUT /v1/sources/{id}/snapshot`, with the read's
time as both its generation and its attempt time), and reports a failed read once
(`POST /v1/sources/{id}/attempts`). What is pending waits in the state file's `outbox` and is
offered again at the next run until the service accepts it. Nothing it does is a failure of the
run: a refused or unreachable service is a warning, so the exit code and failure pings are as
without it. It is off until both `GAME_LIBRARY_URL` and `GAME_LIBRARY_TOKEN` are set. It is
independent of the dry-run switches (`DRY_RUN`, `--dry-run`, `LIBRARY_DRY_RUN`,
`COLLECTION_DRY_RUN`): whenever both variables are set it sends what the run read to the game
library, even in a dry run, because that is the owner's own service and not a write to
TrueAchievements or Deku Deals. To turn it off, unset the variables.

Credentials come only from the environment. They are never logged, put in a notification or task,
or passed on a command line; every log line and report is also scrubbed of the configured secret
values.

TrueAchievements traffic: every request that carries the password or a session cookie (the login,
every page read, every wishlist write) goes straight to TrueAchievements through `curl_cffi` with a
Chrome TLS fingerprint. FlareSolverr logs the cookies and POST bodies it is sent, so it only ever
gets an anonymous, cookie-less GET of TrueAchievements' home page, and only when a direct request
meets a Cloudflare challenge; its `cf_clearance` cookie and user agent then go with the direct
requests. A request still challenged after one fresh clearance fails.

## DRY_RUN warning

`DRY_RUN` defaults to `true`: a dry run writes nothing to Deku Deals or TrueAchievements. It logs
the full plan, keeps one Vikunja task ("Review the wishlist sync plan") up to date with it, and
pings Apprise when the plan changes. Setting `DRY_RUN=false` makes the job add, remove and edit
entries on both sites so that they match the Xbox wishlist: anything on either list that isn't on
the Xbox wishlist is removed. Review a dry-run plan before switching it off.

Removals on a list are paused (and listed as such in the plan) while any Xbox item on that list is
ambiguous: candidate pages were found but none is a confident match, the TrueAchievements search
had more result pages than are read (4 × 25), a lookup failed or was deferred, or the item's title
is related to an entry that would be removed. A search result is a *candidate* when its first two
significant words agree with the item's (the first word, when either title has only one; leading
"the"/"a"/"an" skipped; numbers compared by value, so "40,000" = "40K" and "VII" = "7"). So
"Persona 4 Revival" vs "Persona 4 Golden" pauses removals, "Persona 6" vs "Persona 5 Royal" doesn't.
A publisher prefix defeats the rule ("Tom Clancy's The Division 2" vs "The Division 2"); use an
override for such games. Ambiguous items get a Vikunja task (resolve it with an override), except
failed or deferred lookups, which keep any existing task and open none. The plan names ambiguous
titles but only counts failed or deferred lookups ("2 lookups retried next run"), so which lookup
flaked this hour doesn't change the dry-run review task or send a "plan ready" ping. A Deku entry that is on
the wishlist but hidden from the share page gets a task and pauses Deku removals for the run.

A failed Deku Deals lookup is retried once at once, and Deku Deals GETs back off and retry on HTTP 429. A failed
TrueAchievements lookup is retried at once only when FlareSolverr failed (its clearances time out at random); anything
else waits for a later run, so a throttling TrueAchievements isn't asked twice. The game then backs off 1, 2, 4 … hours
after each failure in a row (at most 24 h, ending on the hour) and stays ambiguous meanwhile: removals pause, its task
is kept.

TrueAchievements gives unreleased games a negative placeholder id that can't be wishlisted yet: such games are listed
with the "no page yet" skips. A TrueAchievements lookup that found nothing to add (no page, only a placeholder page, an
ambiguous result, or a search cut off by the page cap) is kept in the state and reused without a request until it's
due: at the start of the product's first re-check slot at least a day after the hour it was checked in. A released
game's slot is its own hour of the day, so it's looked up daily. A game not out yet (feed `kind` other than `released`)
has its own hour of the week (a hash of its productId, mod 168 hours from Monday 00:00 UTC; the same hour of the day),
so it's looked up weekly: 1-8 days after a check outside the slot, then every 7 days. The re-checks of games first
looked up in one run thus spread over the day and the week. A change to the game's base title, release state
(`kind`), product kind or TrueAchievements override, an override's removal included, means a lookup at once, also
during a back-off (whose failures then count from 1 again), and a match ends it. The ambiguity rule above still runs
on kept results every run. An override whose page is still a placeholder is "no page yet", kept like any miss under
its override's key: no task, and no TA removal pause, since the override pins the game (the ambiguity rule skips games
with an override).
A lookup waits for a later run while the day's TrueAchievements request budget has no room for its 4 requests plus 10
more kept for the TA adds and removes: no request, nothing kept, no back-off.

After a failed TrueAchievements login, the login retry waits 24 h while the password and session file
are unchanged (`state.ta_login`). A step with pending work may read a page and discover the expired
session during that interval. A new password, a re-seeded session
file (`ta-session` next to the state file, holding the cookies of a working browser login; see `docs/ta-protocol.md`,
"Session") or a login that works ends it at once.

## Overrides

A JSON object keyed by Xbox `productId` (shown in each Vikunja problem task), mounted from a
ConfigMap:

```json
{
  "9NB0ZZ452WF1": {"deku": "fable", "ta": "fable"},
  "9P8LNZ7X5GVP": {"deku": "skip", "ta": "skip", "note": "unannounced"},
  "9ABCDEF12345": {"ta": "elden-ring", "ta_dlc": 1234}
}
```

- `deku`: a Deku Deals item slug (`/items/<slug>`), or `"skip"`.
- `ta`: a TrueAchievements game slug (`/game/<slug>`); for DLC, the parent game's slug. Or
  `"skip"`.
- `ta_dlc`: a TrueAchievements DLC id (the number in the DLC's wishlist button); forces that pack.
- `note`: free text, ignored.

Overrides beat automatic matching. `"skip"` means the item isn't mirrored to that list at all: no
lookup, no problem task, and if an entry for it is already on that list it is **removed** like any
other entry that isn't on the Xbox wishlist. A missing file means no overrides; an invalid file
fails the run before any login.

The same file may carry a `"collection"` object for the collection step, keyed by
TrueAchievements game id (the number in the game's TA collection row, shown in the review task's
unmatched list):

```json
{
  "collection": {
    "12345": {"deku": "some-deku-slug"},
    "67890": {"deku": "skip", "note": "not on Deku"}
  }
}
```

`deku` is the Deku item slug to add or `"skip"`. The item must list an Xbox platform: TA's platform
is used when the item lists it, otherwise the other Xbox platform the item lists.
An override applies to the whole game (its Series and One rows). An invalid `collection` object
fails the collection step only; the wishlist step runs as usual.

With `COLLECTION_SOURCE=game-library` the keys are `game:<id>`: a product's own id, or the game's
`game:<game_id>` (see "Editions and bundles" under the Deku collection step). A TA id still applies to
the product whose copy carried it, and an override there reaches one product row, not the whole game.

The file may also carry a `"library"` object for the library step, keyed by Microsoft Store
product id (the `productId` shown in the step's Vikunja tasks):

```json
{
  "library": {
    "9AAAAAAAAAAA": {"ta": "Example-Game-Xbox-One", "note": "TA names it differently"},
    "9BBBBBBBBBBB": {"ta": "skip", "note": "not a game"}
  }
}
```

`ta` is required: the TrueAchievements game slug of the page to use, or `"skip"` to leave the game
out of the step. A slug is the game's page as it is: the title and generation rules are not applied
to it, and the lookup reads that page alone. A slug whose page does not exist on TA is a
check-by-hand item of its own kind, `override`, which always shows in the task (it is a mistake in
this file, never backfill noise). `note` is free text, ignored. An invalid `library` object stops
the library step only (an issue); the other steps run as usual.

## Library step: Microsoft to TrueAchievements

Keeps the TrueAchievements (TA) Game Collection in line with what Microsoft says the owner owns, so
that the TA collection (which the Deku collection step below mirrors onto Deku Deals) is complete:
Microsoft licences, orders and the Store catalog -> TA -> Deku. It adds owned games missing from
the collection and fixes entries with the wrong ownership; it never removes anything. Its own
failures never affect the wishlist or Deku collection steps.

**When.** The first run past `WSYNC_LIBRARY_AFTER` (12:30 UTC by default) reads Microsoft
licences, orders and catalog data and makes the new observation available to Game Library.
A change to the ownership evidence, account or relevant match overrides, or unfinished or due TA
work, triggers a TA comparison. On a settled day the Microsoft import completes with no TA requests.
A comparison reads the collection once and keeps its rows and completed writes across runs while
the pass has work left. During a comparison the job loads TA's Games with Gold list if it has no
copy and refreshes its EA Play list if it is at least 30 days old.

**Sharing a collection read.** With `COLLECTION_SOURCE=game-library`, Deku collection updates read
Game Library directly. Deployments using `COLLECTION_SOURCE=trueachievements` instead retain a
scheduled TA source read. The Deku collection step runs after the library step in the same run.
When the pass's first run has read the TA collection and the library starts no TA write in that run
(any write counts, the rest of an unfinished one included, whether it completes, stops part-way,
fails or finds nothing to post), the Deku step takes that read as its own, provided it is past the
step's `WSYNC_TA_READ_AFTER` time: it stores it as its cached read, with the library's read time,
and logs `collection: TrueAchievements collection from this run's library read (N titles)`. With
`WSYNC_LIBRARY_AFTER` and `WSYNC_TA_READ_AFTER` both at 12:30, the 13:07 run then reads the
collection once instead of twice. A run in which the library wrote costs a second read (the log says the
library's read is not used, and why), so what the library wrote still reaches Deku in that run. The
handover is in memory, within one run: it survives the pass completing in that run, which drops the
pass's stored rows. The rule is per run, not per day: a library write in the run that read the
collection makes the Deku step read again; writes in the pass's later runs reach Deku with the next
day's read (see "Deku collection step").

### Microsoft sign-in

The step signs in with a refresh token kept in a file on the state volume (`WSYNC_XBOX_TOKEN`,
mode 0600, written atomically), **rotated every run**: the new token is saved before any Xbox Live
call. `XBOX_REFRESH_TOKEN` is only a seed. It is tried when the file has no token or its token is
rejected, and when its SHA-256 differs from the one recorded with the file, so a re-seed in OpenBao
takes effect on the next run (after the secret reaches the pod) without deleting anything. Tokens,
the XUID and the gamertag are scrubbed from every log line and report.

When neither works, the step is **not** an error run. It posts the Vikunja task "Library sync:
Microsoft sign-in needed" (one Apprise ping per episode) and does not try again before the next
day's pass, unless `XBOX_REFRESH_TOKEN` has changed. Fix, in the games repo:

1. `scripts/xbox-library.py --token-file <tmp> login` (the temp file is created mode 0600), and
   approve the code at microsoft.com/link;
2. store the token from that file in OpenBao `secret/apps/tools/xbox-wishlist-sync` as
   `XBOX_REFRESH_TOKEN`;
3. delete the temp file (it holds a live refresh token plus the XUID and gamertag).

The task closes itself at the first working sign-in.

### Ownership rules

Each owned game (grouped by title, a Collections game never merged with an orders-only one) is
compared with the TA collection rows:

- **Adds.** A game with no TA entry gets its own TA page's entry: ownership **Owned** (**Games with
  Gold** for a free claim that is on TA's Games with Gold list), media **Digital**.
- **Fixes.** An entry that exists with a wrong ownership becomes **Owned** (media Digital when it
  has none): "No longer have" or "Renting" on any active licence. A subscription status (Game
  Pass, EA Play, Ubisoft+ ...) is only changed on **evidence**: a paid order or a claim. A licence
  alone, which a subscription also grants, is not enough, and the same holds for pre-2016 licences
  of EA Play games (they may be vault licences). Any other status (Loaned out, Looking to
  trade/sell, Ordered, Unable to play, Borrowing, Trial, or one the step doesn't know) is the
  owner's own: left alone, with no fix and no check-by-hand item.
- **Never.** Nothing is removed. An entry already Owned or Games with Gold is never changed, no
  other ownership is ever written on a fix, and an entry that has media (Disc, Disc to Digital ...)
  never has it changed.
- **Compare-and-set.** A write reads TA's current dropdown selection first: already the target ->
  nothing posted; neither what the plan saw nor the target -> nothing posted and the entry is left
  as it is (a warning, not an issue; the next pass plans from a fresh read).

Anything uncertain is a **check-by-hand** item, never a write: a near-miss title already in the
collection, an uncertain version or ownership, several non-Owned entries for one game, a game with
no TA page (`no-page`), an override whose page does not exist (`override`).

### Versions and generations

The TA page's own Platform field decides which TA game a purchase is; the Store catalog's console
generation only chooses among the pages that fit. A Collections licence, a ConsoleGen9 or Smart
Delivery purchase and a PC-only one never take an Xbox 360 / Xbox page or entry: ConsoleGen9 takes
the Xbox Series X|S page, ConsoleGen8 the Xbox One page (both for both; one page listing both is one
add), a PC-only licence the Windows page. Only an orders-only console game without ConsoleGen9 can
be a 360 or original Xbox game (backward compatible 360 products report ConsoleGen8 only); when
both a 360 and a modern page fit, it is a review. **Bundle twin rule:** an orders-only game whose
title key equals that of a Collections game (a bundled copy of a modern game) never writes an Xbox
360 / Xbox entry: a review instead. A console licence never fixes TA's separate "(Windows)" entry
(its console page is added instead); a PC-only licence fixes only a Windows entry. **PC-only** means
that a product of the game lists its platforms in the Store catalog and none of those that do
includes Xbox: a bundle's catalog entry lists no platforms (and no console generation), which proves
nothing either way. A game that is not PC-only and has no console generation never takes a
Windows, Xbox One or Xbox Series X|S page unless a `library` override names it: its entry in TA is
matched as usual (already right, or fixed by the ownership rules), and when TA has none it ends as a
`possible-match` or `no-page` review, for an orders-only game as a lone Xbox 360 / Xbox page (as for
a game the catalog doesn't list; a `versions` review when newer pages fit too), or else as a
`generation` review.

### Page lookups

A missing game's TA page is found by guessing addresses from the title (platform phrases and
trailing tiers stripped; at most **6 candidates** per game; Windows too for a PC-only game), or the
`library` override's slug alone. At most **10 games a run** (`WSYNC_LIBRARY_LOOKUPS`) and **40 a
UTC day** across the day's runs (`WSYNC_LIBRARY_LOOKUPS_PER_DAY`) are looked up: games never looked
up first, the **newest purchase first** (the latest licence or order date of the game's products;
a game with no known date last), so a game bought today doesn't wait behind the backlog; then the
expired re-lookups, the oldest first; **4 s plus jitter** before every TA request, none past the 45-minute
write deadline. Results are cached per game, each lifetime with a stable offset per
product (from a hash of its first product id) so that games looked up together don't expire
together: found pages **30-44 days** for a product seen at go-live and **7-10 days** otherwise (every
product while the step is dry), no page **90-120 days**; a changed address set or override is looked
up again. **No page** means HTTP 404 or TA's page-not-found page (marker `PageNotFound404`).
What every address would meet stops the lookups quietly for the run, no result cached, so a
throttled day never turns into months of "no page": network or Cloudflare trouble, a failed TA
login, and TA unavailable or throttling (HTTP 429, 502-504 or Cloudflare's 52x, a page with no game
id such as a maintenance page). Network, Cloudflare and login trouble is never held against a game.
TA unavailable or throttling is the answer at that game's address, though, and can be that address's
alone, so it also **counts against the game**: the game goes behind the others of its kind (games
never looked up, or re-lookups) in the next run's queue, so one address never holds up the queue,
and its **3rd such stop**, counted across runs and passes until its lookup is done, is its failed
lookup (below). Anything else fails **that game's** lookup for the day's pass (another HTTP error at
one address, a game page that doesn't parse, an unexpected exception): an issue naming the game and
its product id (for a `library` override), and the next game goes on; the game is looked up again
from the next day's pass on. A failed lookup is **stamped in the cache** with the failure's time,
never read as "no page": the game then waits behind the games never looked up, as a re-lookup by
that time (so the newest one), and games whose lookups keep failing never hold up the others. After
**3 failed lookups in a row** the pass looks nothing more up until the next day's pass, so a TA-wide
change is at most 3 issues a day.

### Writes

Live only (`LIBRARY_DRY_RUN` `false`). At most **25 games a run** (`WSYNC_LIBRARY_BUDGET`), a paced
gap (4 s plus jitter) before each TA request, none started past the write deadline. Each write goes into state
**before** its first request (write-ahead, with what the plan saw), is checkpointed after each
request, and removed after its last; one left behind by a crash or stop is completed **at most once
per pass** and never blocks the reads, the plan or other writes. A new add whose game TA already
lists is never written (`AlreadyListed`: a warning; TA's own import added it after the read); an
unfinished add that finds its game listed (its post reached TA before a stop could record it) goes
on to its field sets, compare-and-set against TA's defaults for a new entry. An entry changed on TA
since the read (`ChangedOnTA`) is left as it is (a warning). Any other failure of one game's write is an
issue naming that game and its product id (for a `skip` override), and the others go on; after
**3 consecutive write errors** the pass's writes stop until the next day's pass. Cloudflare or
network trouble and the write deadline stop the writes quietly. A failed write that reached nothing
on TA is dropped; a partial one stays for the next pass.

### Reporting

- **Dry run** (`LIBRARY_DRY_RUN` not `false`, or the whole run dry): no TA writes. The Vikunja task
  "Review the library sync plan" lists what a live run would add (title, TA slug, ownership and
  media), would fix, the games to check by hand, and the counts (already right, waiting for a
  lookup). It is updated every run; Apprise pings "Library sync plan ready" **once**, when the
  plan is complete (no lookup pending, a game whose lookup failed today aside) and its lists
  changed.
- **Live:** that task closes. The task "Library sync: check by hand" holds the items needing a look,
  with the product id to key a `library` override. It holds **only new items**: the first live run
  starts with a *seen baseline* (decision A) of the products of the review items present then, taken
  from its plan before its lookups and writes (the plan's items, and those a game waiting for a
  re-lookup keeps from the dry run), so the items a dry run already showed never surface as new. A
  game waiting for its **first** lookup is not in it, the ones that run looks up included: a review
  item such a lookup produces reaches the task, so the backlog's hand checks appear as their lookups
  come in. `no-page` items never go in the task; an `override` item always does. Apprise pings when
  its item set changes (titles and a count, never product ids). "+N TA library" (the titles) is sent
  when a run added games.
- **Sign-in:** the task above, plus one "Library sync: Microsoft sign-in needed" ping per episode.
- **Product ids** appear only in issues (a write or lookup error names the products to key a
  `library` override) and in the Vikunja tasks: never in routine log lines or in the step's own
  pings, which carry titles and counts. A product the Store gives no title (its title falls back
  to its product id) is "an untitled product" there, and a lookup error at its addresses (which
  hold the id) is logged by its type only.

### Failures and back-offs

A failed Microsoft or TA read (a Microsoft or Store error, an incomplete TA read, data that cannot
be classified) is an issue (exit 1, with the usual deduplicated failure ping), and is **not
retried for 6 hours**: the runs in between make no new read and only log a warning (no issue, so
they don't fail the run or trip the stale-sync alert), as the Deku collection step's back-off does.
Nothing is planned or written from a partial read: a Microsoft answer that isn't JSON, or a
Collections or orders page without its items, is a failed read, never the end of the list. A failed
refresh of TA's EA Play list keeps the copy in state (a warning) and is tried again 24 hours later,
so in practice at the next day's pass; a list read failure with no copy in state is a failed read.
A sign-in that needs a new token is the task above, not a failure. Reporting trouble (Vikunja) is
an issue of its own and never breaks the step.

### TA traffic it adds

Every TA request is paced 4 s plus 0-3 s of jitter after the one before, and counted against the
day's request budget (see `docs/ta-protocol.md`, "Request budget"). A pass with TA work reads the Game
Collection once (the collection page and one list page per 100 titles), which the Deku collection
step can reuse in a run in which the library wrote nothing to TA, and refreshes TA's
EA Play list when due (the Games with Gold list, about 5 pages, only when there's no copy). Page
lookups: at most `WSYNC_LIBRARY_LOOKUPS` games a run (default 10) and `WSYNC_LIBRARY_LOOKUPS_PER_DAY`
a UTC day (default 40), at most 6 addresses each. Writes: at most `WSYNC_LIBRARY_BUDGET` games a run
(default 25), each admitted with **7 requests** of the day's budget (an add: the game page, TA's AJAX
add and a re-read of the page, then per field an EditOptions read and, when the field changes, an
UpdateGame: 6 requests, 7 for a Games with Gold add; a fix: the same per field). All three take a
whole number, 0 or more.

The first pass over the current library has about 200 games to look up (about 800 addresses): at 40
games a day, about 160 page requests a day (at most 60 in one run), it fills in over about 5 days,
or a day or two more: the library's share of the day's TA request budget (`WSYNC_TA_BUDGET_LIBRARY`,
160, which also pays for the pass's collection read and its writes) stops a day's lookups well before
the 240 addresses the lookup limits would allow. The results then expire spread out by product
rather than together: found pages after 30-44 days (7-10 for products not seen at go-live, so every
product while the step is dry), no page after 90-120 days, all under the same daily cap. Only
outstanding matches need their page lookups revisited. TA withheld won/not-won data from this IP after
heavy automated traffic (2026-11-15), so keep these budgets.

### Rolling back

An image from before the library step rejects a top-level `library` key in `overrides.json` (its
wishlist step stops: "overrides rejected, nothing written"), and its first state save drops
`state.library`. So add the `library` overrides section only once an image with the library step
runs, and take it out before rolling back. Rolling forward again after a rollback starts the step
from nothing: the first live pass takes the seen baseline again (open check-by-hand items are
hidden; see [State](#state)), and unfinished writes are lost. The token file is separate and
survives.

## Deku collection step

With `COLLECTION_SOURCE=game-library`, the writer reads `GET /v1/collection/xbox` once.
Game Library evaluates source readiness and exports confirmed Xbox ownership in one snapshot.
An unavailable source, failed request or malformed response stops collection additions for the run.
Deku's own item read, write-ahead guard, verification, pacing and per-run lookup budget apply to each addition.

Game Library rows use `game:<id>` in the collection overrides (a game with several owned products has
one row and one id per product, see "Editions and bundles" below). A row's id is printed only where the
row has no match: in the Unmatched list of the dry-run review (and of the Xbox 360 dry-run review), and,
dry or live, on the log line of the run that looked the row up
(`collection: <title> [<platform>] -> no match: not found [override id game:<n>]`; the next try is 7 days
later). Existing TA overrides also apply when the export identifies the legacy TA row. One/Series additions require an owned
generation offered by the Deku item. Same-name Game Library releases require an explicit Deku slug. Xbox 360
follows the release-date check described below. For a read-only count (games, products) using only the Game
Library endpoint, run `python -m wsync.gamelib_collection` with the service URL and read token.

**Release check (One/Series).** When unsure that a Deku item is the game owned, the step adds nothing
(the game is recorded as `none` with the reason, retried after 7 days). The check is made once for the
game, before any generation is chosen:

- The game's dates are those of every Xbox One/Series row of the game, whatever the row's title
  ("FARCRY 6" and "Far Cry® 6", "Foo" and "Foo (Xbox Series X|S)"); today they come only from the
  TrueAchievements seed. If there are any and the Deku item has a release date, Deku's date must
  agree with one of them within 31 days, or the item is rejected for every generation: an undated
  copy, or one under another title, can't get past it. (A copy with two dates of its own is never
  the one added, but its dates count.)
- If the game has no date, the export's `release_year` (Game Library v0.9.0+: IGDB's first release on any
  platform) is used: Deku's Xbox release year must be that year or the next (a later Xbox port is
  normal). Earlier, or more than a year later, rejects the item. When the field is absent (a v0.8.0
  service) or null (IGDB has no date), there is no check, as before. A `release_year` that is not a
  whole number from 1950 to 2100, or that differs between rows of one game, fails the whole read.
- A Deku item with no release date (TBA) passes. **Preorders belong in the collection** (owner
  decision, 2026-12-08): a paid game that is not out yet is added, and there is deliberately no
  "future release date" guard.
- A `collection` override slug skips the check for the row it reaches, and for that row only: another
  product row of the same game is still checked. The generation is still one the Deku item offers and
  a copy of that row licenses.

**Titles.** The Deku search and the exact-title comparison use the export title without a trailing
platform phrase ("Tales of Arise (Xbox Series X|S)", "The Quarry for Xbox Series X|S", "Mafia III for
XBOX One", "… - Xbox Series X|S"; the library step's patterns). A platform word that is part of the name
("… One" with no "Xbox") stays. The phrase never picks the generation: the copy's licence does. The
"already in the collection" check still needs the exact export title. The search keeps the store's
spelling ("&", symbols); the comparison is on the normalised title. Two different games whose titles
are equal once the phrase is dropped ("Foo" and "Foo (Xbox Series X|S)") both need an explicit slug
override, as two same-named games do.

**Editions and bundles (owner decision, 2026-12-08).** Every owned product gets its own Deku collection
entry: the base game, each edition (Deluxe, Gold, Game of the Year, Definitive, a remaster) and each bundle
are products of their own, and none stands in for another. Owning "Foo Deluxe Edition" never counts as
owning "Foo", nor the reverse; the two are never merged, and neither is looked up under the other's title.

- **Products.** The export puts a base game and its edition under one `game_id` whenever IGDB has no
  record of the edition, so the writer splits each game's copies by title. Titles that are equal once
  normalised (case, accents, "®", curly quotes, punctuation) and without a trailing platform phrase are
  one product ("Foo", "FOO®", "Foo (Xbox Series X|S)"). Any other title is another product: "Foo Deluxe
  Edition", "Foo Remastered", and also a spelling that normalises differently ("FARCRY 6" beside "Far Cry®
  6"). Each product is one row. The row takes the title of its first copy (Series before One before 360,
  digital before disc), and only the copies spelled exactly like that title give the row its licences
  (generations, formats, dates, legacy TA ids): a copy of the same product under another spelling adds
  none. The release check above stays per game: every row carries the game's dates and `release_year`.
- **No fallback.** A product is added only on a Deku item with its exact title. An edition Deku does not
  list stays "not found" (retried after 7 days), even when the base game is in the collection; it is
  never searched or matched under a sibling's title, or with the edition words stripped.
- **Product ids.** Every product has an id of its own, made from the game id and the product's
  normalised title: a long number whose last seven digits are the game id, written `game:<number>`. It
  depends on nothing else, so it stays the same when the game's other products come and go and when the
  product becomes or stops being the game's primary product; it changes only if the export moves the
  product to another game id or retitles it beyond what normalising removes. It is the id printed for
  a row with no match (see above); nothing prints the id of a row that matched. A `game_id` of
  10,000,000 or more, or two products of one game with the same id, fails the whole read.
- **The game's key.** `game:<game_id>` is the game, not a product. The game's primary product is the one
  with the shortest normalised title (normally the base game), whatever the platform, format or order of
  its copies. It changes when a shorter-titled product is bought, or when the primary leaves the export.
- **Overrides.** An override on a product's id reaches that product and stays with it. `"skip"` on
  `game:<game_id>` skips every product of the game. A slug on `game:<game_id>` goes to whichever product
  is the primary at the time, so it moves when the primary changes: write a slug on the product's id.
  A legacy TA id reaches the product whose copy carried it (on the row's first generation; on its other
  generation it only keeps that generation from being chosen). Two different slugs reaching one row
  (say, one on the game's key and one on the primary's product id) skip that row. Each run logs one
  line naming the override keys that reach no row (`` `collection` overrides that reach no Game Library
  row: … ``), and nothing when every key reaches one.
- **Cache.** Outcomes are stored under the game's key for the primary product and under the product's
  id for every other product. An outcome stored under the game's key for another product (the primary
  changed) is ignored, so the new primary gets a lookup of its own instead of counting as "already"
  through the other product's item. An add that may have left an entry (`adding` / `partial`) still
  guards the key, whichever product holds it. Once settled it is recorded for the product that started
  it, and the "check … by hand" message names that product.

The TrueAchievements source below is not the live source and keeps its own grouping (rows whose titles
differ only by edition noise are one game, with the search fallback).

### TrueAchievements source


Runs after the wishlist step has finished and saved its state; nothing in it can change or fail
the wishlist step's work. It doesn't use the feed, so it also runs when the wishlist step rejected
the feed or its overrides (an invalid `collection` overrides object stops only this step). Each
run:

1. reads the TrueAchievements Game Collection (once a day, at the first run past `WSYNC_TA_READ_AFTER`, or at most once every 24 h without it; cached in state) and the
   public Deku collection share page. A read that is not complete (rows ≠ the page's own total)
   means no adds that run and a failure; a failed TrueAchievements read is retried 6 h later (the
   runs in between make no new read and only log a warning: no issue, no ping). A fresh TrueAchievements
   read is not started with less than 10 minutes left before the write deadline (the step waits
   for the next run). The library step's read in the same run, when the library wrote nothing to TA
   after it and it is past `WSYNC_TA_READ_AFTER`, takes the place of a read of its own (see "One
   collection read a day" under the library step);
2. keeps the games TA marks **Owned** on Xbox Series X|S or Xbox One, and the Xbox 360 games it
   marks **Owned** or **Games with Gold** (see "Xbox 360 games" below). Windows, mobile and Switch
   rows are skipped without any Deku request, as are not-owned statuses (Game Pass, EA Play, "No
   longer have", ...). A game with Series and One rows is one game (the Series row), as are rows
   whose titles differ only by edition noise ("Foo" and "Foo Deluxe Edition"). An Xbox 360 row
   joins them only under the identical title (TA's trailing "(Xbox 360)" tag is ignored): a 360
   original and its Xbox One remaster ("Foo Definitive Edition") are two games;
3. skips games already in the Deku collection by title (on an Xbox entry or one with no platform;
   a 360 game by its identical title only);
4. looks up at most **25 games a run** (Series first, then One, then 360; never-tried first, then
   the oldest try), with
   at least **4 s between Deku requests** (worst case about 180 Deku requests a run, i.e. about 12
   minutes: per game two searches, an item read and the add, a create and a details save each read
   back, plus the share-page reads): override slug, else a Deku search (the title, then the title
   without edition noise) and a confident match by the wishlist rules. The item page must list an
   Xbox platform. On the item page, an existing Xbox entry or one with no platform set means
   "already in the collection"; Switch / PlayStation entries are left alone and a separate Xbox
   entry is added beside them;
5. adds the entry (live) on TA's platform when the Deku item lists it, otherwise on the other
   Xbox platform the item lists (TA's platform is the console the game was played on: an Xbox
   One game played on a Series X shows Series X|S); format from TA's media (Disc → physical;
   Digital, Disc-to-Digital, Disc & Digital → digital; blank → unset), with full read-back;
6. caches each outcome per TA game id. A game with no confident match is retried after 7 days;
   unmatched games never open problem tasks. A `collection` override slug follows the same 7-day
   cooldown while it stays the same (a changed override is looked up on the next run). A game
   recorded as already there or added whose entry is not on the public share page (hidden from
   public view, or deleted by hand on Deku) is re-checked weekly; a hand-deleted entry is added
   again, since TrueAchievements is the source of truth (remove the game from the TA collection, or
   skip it with a `collection` override, to stop that).

### Xbox 360 games

Deku Deals lists backward compatible Xbox 360 games as Xbox One items (with the original 360
release date), so an owned 360 game is matched like any other and then has to pass one more check:
the Deku item's Xbox release date (from its "Release date:" line, the earliest Xbox date when it
lists one per platform) must show that it is the 360 game and not a later remaster or port. Both
dates before the Xbox One launch (2013-11-22), or within 31 days of each other, pass; anything else
(or a missing date) leaves the game unmatched, retried after 7 days. The 360 date is TA's Released
column, read with the collection (no extra requests); until the first TrueAchievements read that
has it, 360 games wait. A `collection` override slug on a 360 game skips the date check. Matched
360 games are added as Xbox One, else Xbox Series X|S, with the format from TA's media as above.

`COLLECTION_360_DRY_RUN` (default `true`) keeps 360 games dry while the rest of the step is live:
they are looked up and listed in a Vikunja task "Review the Xbox 360 collection plan" (would add,
unmatched with the reason, waiting counts), updated in place, and Apprise pings "Xbox 360 collection
plan ready" when its lists change and are not empty. Setting it to `false` closes that task and adds
the matched games on the next runs (dry-run matches are re-checked, not searched again).

### Dry run, failures and partial adds

Dry run (`COLLECTION_DRY_RUN` not `false`, or the whole run dry): no Deku collection writes. A
Vikunja task "Review the Deku collection plan" lists every game a live run would add (title, Deku
slug, format, platform), the unmatched games and the counts (already in the collection, skipped
platforms and overrides, same-game rows, unmatched, waiting for a lookup); it is updated in place
as each run looks up the next 25, and Apprise pings "Deku collection plan ready" only when its
would-add, unmatched or check-by-hand lists change (not when only the waiting count moves). Dry-run
matches are kept, so a later live run adds them without searching again. Live: that task is closed
and Apprise gets "+N Deku collection" when something was added.

Failures: a Deku 429 (after the client's own retries), a network error, or the 45-minute write
deadline (checked before each lookup and again just before each add) ends the step quietly for the
run (exit status unaffected; the rest waits for the next run). An incomplete read, a rejected login,
a failed lookup or add stops the step and fails the run (exit 1, with the usual deduplicated
failure ping). The step stops at the first such game every run, so **one game that keeps failing
blocks the step until the cause is fixed or the game is skipped with a `collection` override**
(`{"deku": "skip"}`).

Partial adds: before each add the step saves the Deku item (its final slug, after Deku's redirects)
in a list of unconfirmed adds, plus an `adding` record for the game. If the add fails after Deku
created the entry (or the run is killed in the middle), the item stays on that list and `own()` is
never called on it again, whichever TrueAchievements row, override, renamed slug or cached match
leads back to it. Each time a run reaches such an item (the game itself is re-checked first every
run) it re-reads the item page: once it shows an Xbox entry (or one with no platform), or the
public share page shows one for the item (checked at the start of every run, at no request cost),
the item leaves the list and the game is recorded as added (later runs then behave normally again,
including the weekly re-add of a hand-deleted entry); until then the run fails with "check <title>
on Deku Deals by hand" (pinged once) and the step stops there. The message says whether the item
page shows a new entry since the add (set it to Xbox by hand) or none (the create most likely left
nothing: add it by hand on Xbox if it is missing). A `collection` override can skip the game or
point it at another item, but the item itself stays on the list until its page (or the share page)
shows an Xbox entry; the dry-run review task lists every such item under "Check by hand". With the
Game Library source the record and the message are for the product whose add it was, which need not
be the product holding the game's key by then (see "Editions and bundles").

## Shrink-guard recovery

The run refuses a feed with fewer than 70% of the previous run's item count (a truncated feed
must never read as "remove everything"). If the wishlist really did shrink that much:

1. Check the feed and confirm the new count, e.g. 30.
2. Run once with `WSYNC_ACCEPT_FEED_COUNT=30` (or `--accept-feed-count 30` on a manual job). A feed
   of exactly that many items is accepted and recorded as the new baseline.
3. Remove the variable again. (Left in place it only matters when the feed has exactly that
   count.)

## State

`/state/state.json` keeps the last accepted feed count, the verified TA wishlist (`ta_wishlist`, with its read time), the
last failure's digest, the day's TrueAchievements request counts (`ta_requests`), the day the "request
budget spent" task was opened for (`ta_budget_task`), the TA login back-off (`ta_login`), the resolved productId → Deku slug / TA game (and
DLC) ids, the TrueAchievements lookups that found nothing to add (kept until due) and the failed
ones' back-offs (all under the productId in `mapping`: `ta_miss` with its key and check time, and
`ta_backoff`),
TA game ids for DLC rows, the TrueAchievements Disc to Digital lists and the inputs checked against them. A new
eligible game, a renamed title or changed XCT evidence can trigger a refresh of lists at least a week old.
A failed refresh remains pending. The state also keeps XCT.live
answers (7 days; at most 10 lookups a run, oldest attempt first), and for the collection step the
last TrueAchievements collection read (its own, or the library step's from the same run with that read's time; until the next `WSYNC_TA_READ_AFTER` time, or 24 h) and each owned game's Deku outcome (`matched`,
`added`, `found` = dry-run match, `none` = retried after 7 days, `adding` / `partial` = an add
that may have left an entry) and the Deku items whose collection add is unconfirmed (never added
again until their page shows an Xbox entry). Deleting it is safe for the caches: the next run
rebuilds them (slower, up to the 35-minute lookup budget; lookups past it wait for the next run
with removals paused). It also forgets the unconfirmed adds, so check the "Check by hand" items
on Deku first.

The **library step**'s state lives under `library` in the same file. Don't delete it whole; by key:

- Removing `comparison` requests a fresh TA comparison on the next daily Microsoft pass.
- **Safe cache resets:** `pages` (the cached page lookups and failed-lookup stamps: looked up
  again, within the lookup limits), `lists` (TA's Games with Gold / EA Play lists: read again; deleting
  `lists.games-with-gold` is the only way the frozen Games with Gold list is read again), `pass` (today's pass: the TA
  collection rows and owned games its first run read, the TA ids written since, the error streaks,
  the day's lookup count and the quiet stops counted against games; the next run reads Microsoft
  and TA again, its fresh read shows what was written, and the day's failed lookups and writes, its
  lookup count and the quiet-stop counts start again).
- **Not safe:** `seen` (the decision-A baseline): the next live pass takes the baseline again, which
  marks every open check-by-hand item seen and closes the task, hiding them. `writing` (the
  write-ahead entries): an unfinished write's rest is never made, e.g. an add that reached TA keeps
  no Digital media or Games with Gold ownership (an Owned entry is never changed). `signin_task`:
  an open "Library sync: Microsoft sign-in needed" task is never closed by the step (close it by
  hand).
- The rest only time the step and its pings: `last_pass` (the day's pass runs again), `failed` (a
  read back-off ends early), `signin_failed` (the sign-in is tried again at the next run, and pings
  again if it fails), `listed`, `review_sig`, `check_sig` (the report memory: a ping may repeat;
  before the first live pass, `listed` also gives the seen baseline the items of games waiting for
  a re-lookup, which would otherwise surface as new).

The Microsoft refresh token is a separate file, `WSYNC_XBOX_TOKEN` (`/state/xbox-token.json`, mode
600), beside it; deleting it falls back to the `XBOX_REFRESH_TOKEN` seed.

## Development

```
python3 -m venv .venv && .venv/bin/pip install -e .[test]
.venv/bin/pytest -q
```
