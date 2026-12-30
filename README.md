# Tickbase

The market-data service shared by AsisTrader and future apps (see [GLOSSARY.md](GLOSSARY.md)). It owns market facts only: what an Instrument *means* to an App stays in that App. Background: AsisTrader ADRs [0002](https://github.com/ferpar/asistrader/blob/master/docs/adr/0002-adjusted-closes-for-measurement.md), [0004](https://github.com/ferpar/asistrader/blob/master/docs/adr/0004-market-data-is-a-separate-service.md), [0005](https://github.com/ferpar/asistrader/blob/master/docs/adr/0005-market-data-behind-a-port-with-two-adapters.md); here, [ADR 0001](docs/adr/0001-procrastinate-for-background-jobs.md).

## API

Everything is under `/v1`, over HTTPS at Tickbase's domain (see [Deploying](#deploying-on-coolify)). Requests carry the App's key in the `X-App-Key` header; a missing or unknown key gets `401`. The interactive docs (`/docs`, `/redoc`, `/openapi.json`) are off unless `DOCS_ENABLED=true`, which the local overlay sets.

### `POST /v1/quotes`

The latest Quote for each Symbol, with the time it was taken. Answered instantly from what Tickbase stores, never from Yahoo while the request waits ([ADR 0003](docs/adr/0003-quotes-are-stored-and-refreshed-hourly.md)): every Tracked Instrument's Quote is refreshed [every hour on weekdays](#quotes), so a Quote is usually under an hour old.

```http
POST /v1/quotes
X-App-Key: <key>
Content-Type: application/json

{"symbols": ["SAN.MC", "^GSPC", "NOPE", "NEWCO.L"]}
```

```json
{
  "quotes": {
    "SAN.MC": {"price": 4.512, "currency": "EUR", "as_of": "2026-12-14T09:50:03Z"},
    "^GSPC": {"price": 6050.25, "currency": "USD", "as_of": "2026-12-14T09:50:03Z"}
  },
  "errors": {
    "NOPE": {"error": "no_price"},
    "NEWCO.L": {"error": "pending"}
  }
}
```

- Symbols are upper-cased and deduplicated; each appears in exactly one of `quotes` or `errors`.
- `as_of`: when Tickbase took the Quote from Yahoo (ISO 8601, UTC). Outside its session a Symbol's latest price is its close.
- `error` is `no_price` (Yahoo had no price when last asked: unknown, delisted, or not traded yet) or `pending` (no Quote is stored yet: a refresh of it is queued, so ask again in a few seconds).
- A Symbol with no stored Quote, tracked or not, gets a one-off refresh, queued once however often it is asked for. A Symbol nothing tracks isn't in the hourly refresh: it is refreshed when asked for, at most once an hour (so a mistyped Symbol costs one Yahoo call an hour, and only while an App keeps asking).
- `currency` can be `null` if Yahoo's metadata lookup failed.
- At most 500 Symbols per request (`422` beyond that).

### `POST /v1/instruments/track`

Tell Tickbase to keep Instruments (and currencies) fresh from a date. Tracking never expires; `since` only ever moves earlier, and tracking a known Symbol with an earlier `since` extends its history backwards.

```http
POST /v1/instruments/track

{"symbols": ["SAN.MC", "^GSPC", "NOPE"], "currencies": ["GBp", "USD"], "since": "2020-01-01"}
```

```json
{
  "symbols": {
    "SAN.MC": {"status": "ready"},
    "^GSPC": {"status": "queued"},
    "NOPE": {"status": "not_found"}
  },
  "currencies": {"GBp": {"status": "queued"}, "USD": {"status": "ready"}}
}
```

- `ready`: its history from `since` is stored and readable now. `queued`: a background job loads it; read it later (`bars/query` reports it `pending` until then). `not_found`: Yahoo doesn't know the Symbol, and it is not tracked. A queued Symbol is untracked only if Yahoo still doesn't know it on the job's last retry (one empty answer from Yahoo is not enough).
- The first 3 Symbols that need a load are loaded before the call returns; the rest are queued, so tracking many Symbols returns quickly. A Symbol whose inline load fails (Yahoo error, or another loader holding it for over 30 s) is queued instead.
- Only finished sessions are stored (dated before today in UTC). From then on the [Nightly Run](#nightly-run) keeps it fresh.
- **History Floor.** Tickbase keeps every Tracked Instrument's Daily Bars from **2000-01-01** (or its listing date, if later), whatever `since` an App asked for; a `since` earlier than that is kept instead. `track` loads only the range from `since` (so adding a Symbol stays fast, and `ready` means that range is stored); the older history arrives over the following nights, one 5-year window a night (see [History Floor](#history-floor)). `bars/bounds` shows how far back a Symbol is stored.
- **Currencies.** Each Symbol's currency is tracked automatically from the date its bars are kept from (the History Floor, or an earlier `since`), and `currencies` tracks more (case is kept: `GBp` is pence). Their FX Rates (`GET /v1/fx/rates`) are loaded by background jobs: a currency's `status` is `ready` (its rates from `since` are stored) or `queued` (read them later; `fx/rates` reports it `pending` until then). A sub-unit currency (`GBp`, `GBX`, `ZAc`, `ILA`) is tracked as its parent (`GBP`, `ZAR`, `ILS`); `USD` is the anchor and always `ready`. A currency Yahoo has no `<CCY>USD=X` pair for is untracked on its job's last retry.
- At most 500 Symbols and 100 currencies per request.

### `POST /v1/bars/query`

Stored Daily Bars for many Symbols in one call, one list per field. **It never calls Yahoo**: only `track` loads data.

```http
POST /v1/bars/query

{"symbols": ["SAN.MC", "AAPL"], "since": "2026-12-08", "until": "2026-12-09", "fields": ["close", "adj_close"]}
```

```json
{
  "as_of": "2026-12-09",
  "bars": {
    "SAN.MC": {"status": "ok", "date": ["2026-12-08", "2026-12-09"], "close": [10.21, 10.34], "adj_close": [10.21, 10.34]},
    "AAPL": {"status": "untracked", "date": [], "close": [], "adj_close": []}
  }
}
```

- `fields`: any of `open`, `high`, `low`, `close`, `adj_close`, `volume`. `close` is the raw close (split-adjusted, not dividend-adjusted); `adj_close` is split- and dividend-adjusted (AsisTrader ADR 0002).
- `since` and `until` are inclusive; without `until` the range is open-ended.
- `status`: `ok`; `untracked` (no App tracks it; track it, then read again); `pending` (tracked, first load not finished; bars may be partial); `stale` (no new bars for about 10 trading days; still tracked and checked weekly, its history is kept).
- `include_prior: true` starts each series with the Symbol's latest stored bar before `since` (however old), when there is one, so a reader gets the session before the range (e.g. the previous close) in the same call. That entry is dated before `since`. Off by default. To get only the last bar before a day, ask for `since` = `until` = that day and keep the entry dated before it.

  ```http
  POST /v1/bars/query

  {"symbols": ["SAN.MC"], "since": "2026-12-05", "until": "2026-12-08", "fields": ["close"], "include_prior": true}
  ```

  ```json
  {"as_of": "2026-12-08", "bars": {"SAN.MC": {"status": "ok", "date": ["2026-12-04", "2026-12-07", "2026-12-08"], "close": [10.18, 10.21, 10.34]}}}
  ```
- `as_of` is the date of the last finished session included, across all Symbols (`null` when there are no bars).
- At most 500 Symbols per request.

### `GET /v1/bars/bounds?symbols=SAN.MC,AAPL`

Each Symbol's stored date range: the dates of its first and last stored Daily Bar, whatever `since` it was tracked from (`null` when nothing is stored). **It never calls Yahoo.** At most 500 Symbols.

```json
{
  "bounds": {
    "SAN.MC": {"status": "ok", "first": "2000-01-03", "last": "2026-12-11"},
    "AAPL": {"status": "untracked", "first": null, "last": null}
  }
}
```

- `status` is the same as in `bars/query`.

### `GET /v1/splits?symbols=AAPL,SAN.MC`

Stored Splits per Symbol, oldest first. **It never calls Yahoo.** Splits come with every Daily Bar fetch, so a Tracked Instrument's Splits cover its stored range. At most 500 Symbols.

```json
{
  "splits": {
    "AAPL": {"status": "ok", "splits": [{"date": "2020-08-31", "ratio": 4.0}]},
    "SAN.MC": {"status": "ok", "splits": []},
    "MSFT": {"status": "untracked", "splits": []}
  }
}
```

- `ratio` is new shares per old share: `4.0` for a 4-for-1 split, `0.1` for a 1-for-10 reverse split. The stored closes are already split-adjusted (AsisTrader ADR 0002); Splits are for expressing older quantities in the same basis.
- `status` is the same as in `bars/query`.

### `GET /v1/fx/rates?currencies=EUR,GBp&since=2026-12-08&until=2026-12-09`

Stored FX Rates for many currencies over a range in one call: USD per unit of each currency, one value per day. **It never calls Yahoo.**

```json
{
  "as_of": "2026-12-09",
  "rates": {
    "EUR": {"status": "ok", "date": ["2026-12-08", "2026-12-09"], "rate": [1.0542, 1.0561]},
    "GBp": {"status": "ok", "date": ["2026-12-08", "2026-12-09"], "rate": [0.012703, 0.012711]},
    "USD": {"status": "ok", "date": ["2026-12-08", "2026-12-09"], "rate": [1.0, 1.0]},
    "CHF": {"status": "untracked", "date": [], "rate": []}
  }
}
```

- A rate is the day's close of Yahoo's `<CCY>USD=X` pair (finished sessions only; weekdays, as Yahoo's FX days). To convert between two currencies, triangulate: `amount × rate(from) / rate(to)`.
- Currency codes are case-sensitive (`GBp` is pence). Sub-unit currencies (`GBp`, `GBX`, `ZAc`, `ILA`) are derived from their parent (`GBP / 100`) and never fetched as pairs. `USD` is the anchor: `1.0` on every weekday of the range up to the last finished day.
- `since` and `until` are inclusive; without `until` the range is open-ended. A day without a rate (a holiday) is simply missing; use the latest earlier one.
- `include_prior=true` starts each series with its latest stored rate before `since` (however old), when there is one, so the first days of the range can be looked up even if `since` has no rate of its own (a weekend, a holiday, or a range after the last stored rate). That entry is dated before `since`; for `USD` it is the last finished weekday before `since`. Off by default.

  ```http
  GET /v1/fx/rates?currencies=EUR&since=2026-12-05&until=2026-12-08&include_prior=true
  ```

  ```json
  {"as_of": "2026-12-08", "rates": {"EUR": {"status": "ok", "date": ["2026-12-04", "2026-12-07", "2026-12-08"], "rate": [1.0549, 1.0542, 1.0561]}}}
  ```
- `status`: `ok`; `untracked` (nothing tracks it: track it, or an Instrument quoted in it, then read again); `pending` (tracked, its first load hasn't finished; rates may be partial). A sub-unit has its parent's status.
- `as_of` is the last date included across all currencies but USD (`null` when there are none).
- At most 100 currencies per request.

### `GET /v1/instruments?symbols=SAN.MC,^GSPC`

Instrument facts, for any Symbol (tracked or not). Stored facts are served from the database; others are looked up on Yahoo and stored. At most 100 Symbols.

```json
{
  "instruments": {
    "SAN.MC": {"name": "BANCO SANTANDER S.A.", "currency": "EUR", "type": "stock", "listing_country": "ES", "price_hint": 2,
               "exchange": "MCE", "tradingview_code": "BME:SAN", "description": "Banco Santander, S.A. provides ...", "isin": null}
  },
  "errors": {"NOPE": {"error": "not_found"}}
}
```

`type` is `stock`, `etf`, `index`, `mutualfund`, `currency`, `cryptocurrency`, `future`, ... `listing_country` is the venue's country, not the company's. `exchange` is Yahoo's exchange code (`NMS`, `NYQ`, `PCX`, `MCE`, ...). `tradingview_code` (`EXCHANGE:SYMBOL`) is derived from the Symbol and the exchange (`src/tickbase/tradingview.py`); `null` when not covered. `description` is Yahoo's long business summary (usually `null` for indices). `isin` comes from the official listing files (Euronext, Xetra) or, for Spanish listings, ESMA FIRDS, cross-checked, or from an operator; `null` otherwise. An [Override](#instrument-facts-overrides-isins-and-refresh) wins over any of the last three. `error` is `not_found` or `fetch_failed` (retrying may help).

### `GET /v1/instruments/search?q=&type=&limit=`

Live symbol search on Yahoo. `type` (repeatable) keeps only those types: `type=index` for benchmarks, `type=stock&type=etf` for tradables. `limit` defaults to 10 (max 25). A Yahoo failure is a `502`.

```json
{"results": [{"symbol": "^GSPC", "name": "S&P 500", "exchange": "SNP", "type": "index"}]}
```

### `GET /v1/status`

Health, **without** authentication, so Docker and Coolify health checks need no key. It reveals nothing beyond the version and whether the queue is reachable. Always `200` while the api is up:

```json
{"status": "ok", "version": "0.1.0", "queue": "ok"}
```

`status` is `degraded` and `queue` is `unavailable` when the database can't be reached or the queue's tables are missing.

With a valid App key (`X-App-Key`) it adds the [Nightly Run](#nightly-run)'s state, which reveals what Apps track and so stays behind the key (a missing or wrong key just leaves it out, never `401`):

```json
{
  "status": "ok", "version": "0.1.0", "queue": "ok",
  "nightly": {
    "last_run": {
      "started_at": "2026-12-15T05:00:00.12Z", "finished_at": "2026-12-15T05:07:41.03Z",
      "queued": 270, "succeeded": 269, "failed": 1, "pending": 0,
      "already_queued": 0, "stale_skipped": 6
    },
    "failed": {"XYZ.MC": {"error": "ProviderError: history fetch failed for XYZ.MC: ...", "failed_at": "2026-12-15T01:31:02Z"}},
    "stale": ["OLD.MC"],
    "failed_currencies": {}
  },
  "yahoo": {
    "backing_off": true, "paused_until": "2026-12-15T05:13:02Z", "throttles": 2,
    "first_throttled_at": "2026-12-15T05:03:01Z", "last_throttled_at": "2026-12-15T05:08:02Z",
    "last_error": "history fetch failed for AAPL: rate limited by Yahoo (Too Many Requests. ...)"
  }
}
```

- `last_run`: the latest run. Its counts cover both kinds of job (Tracked Instruments and tracked currencies). `queued` jobs so far `succeeded`, `failed` (retries spent) or are `pending` (waiting, running or retrying); `finished_at` is `null` until none is pending. `already_queued`: Symbols (or currencies) whose job was already waiting (from `track` or an earlier run), so nothing new was queued. `stale_skipped`: Stale Instruments not due for their weekly check. `null` before the first run.
- `failed`: tracked Symbols whose latest nightly job ended failed, with its last error. The next run queues them again; a later success clears them.
- `stale`: the Stale Instruments.
- `failed_currencies`: like `failed`, for tracked currencies.
- `yahoo`: whether Tickbase is backing off because Yahoo throttled it (see [Nightly Run](#nightly-run)). `backing_off` while Yahoo fetches are paused, until `paused_until`; `throttles` in a row (0 once a clean fetch reset the backoff), since `first_throttled_at`; the latest throttle ever seen (`last_throttled_at`, `last_error`) stays for the record. Backing off leaves `status` `ok`. `null` if it couldn't be read.

## Quotes

The worker's periodic task `refresh_quotes` refreshes every Tracked Instrument's Quote at **minute 50 of every hour, Monday to Friday (UTC)**, all day: there is no exchange calendar, and outside its session a Symbol's latest price is its close. It fetches in chunks of 30 Symbols and stores each Quote with the time it was taken; a Symbol Yahoo answers without a price keeps the Quote it had (with its older `as_of`), and so does one whose fetch fails. About 30 s an hour for a few hundred Symbols.

- **Alongside the Nightly Run.** The worker runs one job at a time, and Quote refreshes go ahead of waiting sync jobs (a higher priority), so a refresh due during the Nightly Run starts after the job running then, not after the whole night (unless the rest of a throttled one is waiting, see below). Two refreshes never run at once and at most one waits.
- **When Yahoo throttles**, a refresh backs off like the sync jobs: it stops (the Quotes it didn't reach keep theirs) and re-queues itself for the end of the pause; the hourly runs due meanwhile add nothing. It then goes on with the Quotes it hadn't checked, behind the waiting sync jobs, and it resets the backoff only once it gets through. So a refresh too big for one burst still ends, and can't starve the Nightly Run; on a throttled night Quotes can be more than an hour old instead.
- **First Quotes.** A Symbol asked for with no stored Quote is answered `pending` and a one-off `refresh_quote` of it is queued, so its first Quote follows within seconds.
- **After a deploy** the api queues one full refresh at startup, so Quotes don't wait for the next hourly run. To refresh by hand (e.g. after the worker was down):

  ```bash
  docker exec <tickbase-worker container> procrastinate --app=tickbase.queue.app defer tickbase.tasks.refresh_quotes
  ```

## Nightly Run

Tracked Instruments and tracked currencies stay fresh without any App visiting. At **05:00 UTC, Tuesday to Saturday**, the worker's periodic task `nightly_sync` queues one `sync_instrument` job per Tracked Instrument and one `sync_currency` job per tracked currency; the worker then runs them one at a time. Each job fills the gap from what's stored up to the last finished session (a bar is stored once its date is before today in UTC, so the previous weekday's session is finished on every exchange; Sunday and Monday would find nothing new). Not earlier: Yahoo adds a session's daily bar to its history some hours after the close, and at 01:00 UTC it still answered some Symbols (^GSPC, ^TWII, a few OTC stocks) with the previous day's bar. It also finishes any first load that never completed.

- **Safe to repeat.** Jobs work out their gaps from what's stored and upsert by (Symbol, date), so a job that runs twice or dies halfway is harmless ([ADR 0001](docs/adr/0001-procrastinate-for-background-jobs.md)). A Symbol already waiting in the queue is not queued again (per-Symbol queueing lock).
- **Failures.** A failing job retries with exponential backoff (6 attempts over about 23 minutes) and then ends `failed`; it shows in `/v1/status` and the next night's run queues it again. A job left `doing` by a dead worker is re-queued within 10 minutes. One failing Symbol never holds up the others.
- **When Yahoo throttles** ("Too Many Requests"), Tickbase backs off instead of failing: Yahoo fetches pause for 5 minutes, doubling with each throttle in a row up to 2 hours, and a clean fetch resets the backoff. Each job that meets the throttle, or finds the pause on, re-queues itself for the end of the pause (same Symbol, same run) without calling Yahoo or spending a retry, so a throttled night ends late, not `failed`. The pause is shared by the worker and `track`'s inline loads (which queue the Symbol instead). It shows in `/v1/status` (`yahoo`) and in the logs (`Yahoo is throttling Tickbase ...`, `... Yahoo fetches paused until ...`, `Yahoo answered again; backoff reset`). A throttle is never mistaken for an unknown Symbol.
- **Stale Instruments** (no new Daily Bars for about 10 trading days, e.g. halted or delisted) are checked about weekly instead of nightly. Nothing is ever deleted: once one gets new bars it is checked nightly again.
- **Restatement.** Yahoo restates every earlier bar when a Split or a dividend happens (raw closes by Splits, adjusted closes by both). So when a job's new bars bring a Split not stored yet or any dividend, it doesn't store them: it re-fetches the Instrument's whole stored range in one request and replaces the stored bars and Splits **in one transaction**. If the fetch or the write fails, the previous series stays exactly as it was (never half-restated), and the job's retry (or the next night) finds the same event and restates. A re-fetch that doesn't reach back to the earliest stored bar is refused rather than losing history: the job fails and shows in `/v1/status`. Dividend payers restate a few times a year; each is one Yahoo request per Instrument.
- **Backfill to the [History Floor](#history-floor).** After the forward gap, an Instrument's job fetches **at most one 5-year window** of the history it lacks down to the floor, the newest first, so a Symbol holding a few years reaches 2000 in about 5 nights and the night's fresh bars never wait on it. A window just older than the stored series that comes back empty means the Symbol's history starts after it (its listing): it is recorded as complete and that range is never asked for again. Backward windows never restate: older bars come in the provider's current basis.
- **FX Rates** follow the same gap logic (finished sessions only, safe to repeat, retries, outcome in `/v1/status`). A currency is never Stale. A tracked currency's missing history is loaded in one job, not a window a night (a currency is a handful of requests).

**Trigger a run by hand** (e.g. after downtime over 05:00 UTC), from the worker's container (or a checkout with the venv and `DATABASE_URL`):

```bash
docker exec <tickbase-worker container> procrastinate --app=tickbase.queue.app defer tickbase.tasks.nightly_sync
```

It fails with "already a job in the queue with the queueing lock nightly_sync" if a run is still waiting to start (add `--ignore-already-enqueued` to ignore that). Running it again after a run queues only the Symbols and currencies not already waiting, so it is always safe. Follow progress in `/v1/status` with an App key:

```bash
curl -s -H "X-App-Key: <key>" https://<tickbase domain>/v1/status
```

## History Floor

Tickbase keeps every Tracked Instrument's Daily Bars from the **History Floor**, 2000-01-01 (one setting, `HISTORY_FLOOR` in `tickbase.config`; the compose file doesn't set it), or from its listing date if later, whatever date an App asked for. An App's `since` only matters when it is earlier than the floor. About 0.9 MB per Symbol from 2000. Reads that give a date range stay as fast as before (bars are indexed by Symbol and date); an open-ended `bars/query` returns everything stored, so give Apps' reads a window.

- **New Symbols.** `track` loads the range from the App's `since` right away (inline for the first 3, the rest as queued jobs that carry that date), and the Nightly Run deepens it to the floor one 5-year window a night ([Nightly Run](#nightly-run)).
- **Instruments tracked before the floor existed** keep their App's date until a one-off command moves them back to it:

  ```bash
  python -m tickbase.history_floor --dry-run   # how many it would move (changes nothing)
  python -m tickbase.history_floor             # move every Tracked Instrument's start date back to the floor
  ```

  It only lowers each Tracked Instrument's `since` (an earlier one is kept) and **fetches nothing**; running it again moves nothing. From the next Nightly Run on, each Instrument's job fetches one 5-year window back per night, so most Symbols (2 to 5 years stored) reach 2000 in about 5 nights. Their currencies are tracked from the floor too, and each currency's FX Rates back to it load in one job on the first night. Each run prints how many Tracked Instruments are still being backfilled; run it again (a no-op) to follow progress. Apps then see deeper `bars/bounds`, older bars and Splits as they arrive.

**On Coolify**, run it once from the worker's container after deploying (it has the code and `DATABASE_URL`):

```bash
docker ps --format '{{.Names}}' | grep '^tickbase-worker-'
docker exec <tickbase-worker container> python -m tickbase.history_floor --dry-run
docker exec <tickbase-worker container> python -m tickbase.history_floor
```

## App keys

Each App gets a random key. Tickbase stores only its SHA-256 digest, in `APP_KEYS`:

```
APP_KEYS=asistrader:<sha256 hex>,portfolio:<sha256 hex>
```

Generate a key and its entry (from a checkout with the venv, or inside the running api container):

```bash
python -m tickbase.auth asistrader
```

It prints the key (give it to the App, e.g. as AsisTrader's market-data key setting) and the `asistrader:<digest>` entry for `APP_KEYS`. To rotate a key, add a second entry under a new name (e.g. `asistrader-2`), switch the App over, then remove the old one. A malformed `APP_KEYS` (for instance a plain key instead of its digest) stops the api at startup; an empty one rejects every request.

## Instrument facts: Overrides, ISINs and refresh

The TradingView Code and the ISIN come from TradingView's symbol search
(ADR 0002, as amended: the operator directed that Tickbase use it — the same
answer a browser visiting tradingview.com would give; the operator carries
the terms question). A nightly run resolves each Tracked security's Code and
ISIN from it; the official listing files (and ESMA FIRDS for `.MC`) and the
derivation tables remain as the fallback for anything TradingView has no
confident match for. An operator can still override any value by hand. Run
these from a checkout with the venv, or inside the api or worker container:

```bash
python -m tickbase.facts override ^GSPC --tv SP:SPX --description "The 500 largest US companies."
python -m tickbase.facts override SAN.MC --isin ES0113900J37
python -m tickbase.facts clear SAN.MC --isin      # remove one Override (no flag: all three)
python -m tickbase.facts refresh                  # look up every stored Instrument's facts again
python -m tickbase.facts refresh AAPL SAN.MC      # ...or just these
python -m tickbase.facts isins                    # fill ISINs from the official listing files, then the gap report
python -m tickbase.facts isins --dry-run          # check everything, store nothing
python -m tickbase.facts tv                       # resolve TradingView Codes and ISINs from TradingView's search
python -m tickbase.facts tv AAPL SAN.MC --dry-run # ...or just these; check everything, store nothing
python -m tickbase.facts gaps                     # the gap report alone
```

- **`override`** sets the ISIN (`--isin`, check digit verified), the TradingView Code (`--tv`, `EXCHANGE:SYMBOL`) and the description (`--description`) of one Instrument. An Override wins over the derived or fetched value and survives refreshes. A Symbol not stored yet is looked up first. Benchmark descriptions are written this way.
- **`refresh`** looks facts up again on Yahoo, one Instrument at a time (`--pause`, default 0.5 s), keeping what is stored when a lookup fails (it then exits 1). Run it once after deploying tickbase#16, so Instruments stored before it get their exchange and description.
- **`isins`** fills ISINs on demand (never in the Nightly Run; ADR 0002). It downloads Euronext's stocks and ETF lists (Paris, Amsterdam, Brussels, Lisbon, Milan with ETFplus, Oslo, Dublin) and Xetra's "All tradable instruments" CSV, and matches each stored Instrument by exact Symbol and venue (`SAN` on Euronext Paris is `SAN.PA`; a Xetra `Mnemonic` is the Symbol before `.DE`). An ISIN is stored only if its check digit holds and OpenFIGI, given the ISIN and the venue's exchange code, returns the same ticker. Anything else is reported, not stored. Instruments with an ISIN Override are skipped. A second run asks OpenFIGI nothing for ISINs already stored. Without a key, OpenFIGI's free limit is 25 requests a minute of 10 ISINs each (about 250 ISINs a minute); a key raises that: `docker exec -e OPENFIGI_API_KEY=... <api container> python -m tickbase.facts isins`. It exits 1 if a file couldn't be read or a cross-check couldn't be made; run it again later. LSE and SIX listings aren't covered (they publish no easy file), and neither are US listings (CUSIPs are licensed).
- **Spanish listings (`.MC`)** get their ISINs from **ESMA FIRDS** in the same `isins` run, since BME's website terms forbid reusing its data (ADR 0002, amended). Tickbase downloads the latest weekly equities file (`FULINS_E`, about 12 MB) and keeps the shares admitted on BME's venues. FIRDS has no tickers, so OpenFIGI maps each ISIN on BME's exchange code (`SM`) to its ticker, which must be the Symbol's, and FIRDS's company name must agree with the stored one (case, accents, punctuation and legal forms ignored). A name that disagrees or two ISINs for one ticker are reported, not stored. A first run maps every FIRDS ISIN not already stored (about 130: some 40 s without an OpenFIGI key).

**Source credit (ESMA FIRDS).** ISINs of Spanish listings are reproduced from ESMA's Financial Instruments Reference Data System (FIRDS), © European Securities and Markets Authority, https://registers.esma.europa.eu, as its legal notice requires. They are transformed: matched to Yahoo Symbols through OpenFIGI and a name check. FIRDS is available free of charge from ESMA.
- **`tv`** resolves each Symbol's TradingView Code and ISIN from TradingView's symbol search (`symbol_search/v3`) and stores them. Served precedence is **manual Override → TradingView-fetched → derived / official**, so a wrong TradingView hit self-corrects on the next run and an operator's override still wins. Indices and currency pairs are skipped (an index's Code is the hand-kept table's). `nightly_identifiers` (05:30 UTC, Tuesday–Saturday, a half-hour after the bar/FX run) does this for every Tracked security each night; this command backfills any Symbols given (every stored security without any). It exits 1 if a search call failed; run it again later.
- **`gaps`** (also printed at the end of `isins`) lists each Instrument missing an ISIN or a TradingView Code, with its override command: fill in the empty `''` values and paste it. Left empty, the command refuses the value and stores nothing.

## Deploying on Coolify

Tickbase is its own Coolify resource, deployed from this repo's `docker-compose.yml`. Apps reach it over **HTTPS at a public domain**, through Coolify's proxy, with their App key. Only `/v1/status` answers without one, and it reveals only the version and whether the queue is up.

1. **New resource** → this repository → build pack **Docker Compose**, compose file `docker-compose.yml`.
2. **Domain.** Give the `tickbase-api` service a domain with its container port, e.g. `https://tickbase.example.com:8000`: the `:8000` tells the proxy which port to forward to; the public URL stays plain `https://tickbase.example.com`. The proxy issues the Let's Encrypt certificate (the domain's DNS must point at the server first). Leave `tickbase-db` and `tickbase-worker` without a domain. Nothing in the compose file publishes ports.
3. **No shared network.** Leave Advanced → "Connect to predefined network" off. (The seed joins AsisTrader's network for a while; see [Seeding](#seeding-from-asistrader).)
4. **Environment variables** (Coolify creates them from the compose file):
   - `APP_KEYS`: the `name:digest` entries (see [App keys](#app-keys)).
   - `POSTGRES_PASSWORD`: set a strong one **before the first deploy**. Postgres applies it only when it creates the volume; changing it later requires `ALTER USER` inside the database.
   - `WEB_CONCURRENCY` (default `1`) and `MALLOC_ARENA_MAX` (default `2`): leave as is on a 2 GB host.
   - Leave `DOCS_ENABLED` unset, so the api docs stay off.
5. **Deploy.** The api applies the migrations (procrastinate's and Tickbase's) and starts; the worker starts once the api is healthy. Check that all three services are healthy, and that the worker's log shows `Starting worker on all queues`.
6. **Verify from anywhere**, with the App's key:
   ```bash
   curl -s https://tickbase.example.com/v1/status                          # {"status": "ok", ...}
   curl -s -H "X-App-Key: <key>" https://tickbase.example.com/v1/status    # adds the Nightly Run's state
   curl -s -o /dev/null -w '%{http_code}\n' https://tickbase.example.com/docs   # 404
   ```
7. **Give it to AsisTrader** as `MARKET_DATA_URL=https://tickbase.example.com` (no `/v1`), plus the App key, and record the URL here:

   > Public URL: _not yet deployed_

## Seeding from AsisTrader

A one-off command tracks everything AsisTrader stores and lets the provider **re-download all its history**: every ticker and every benchmark (as an index Instrument) from its earliest stored bar, and every currency in AsisTrader's `fx_rates` from its earliest rate. **Nothing is copied**: AsisTrader's bars include provisional closes from syncs that ran mid-session, and nothing marks which rows they are. The seed reads only the list of what to track, over a read-only session.

```bash
python -m tickbase.seed plan      # what would be tracked, from when, and what Tickbase already has (reads only)
python -m tickbase.seed run       # track it all; loads run as background jobs
python -m tickbase.seed report    # once the jobs finish: each series' status, what couldn't load, what starts later (reads only)
python -m tickbase.seed compare   # days whose raw close (or FX Rate) differs from AsisTrader's (reads only)
python -m tickbase.seed compare --tolerance 0.0005 --worst 50
```

AsisTrader's database comes from `ASISTRADER_DATABASE_URL` (or `--source-url`), a `postgresql://user:password@host:port/db` URL; Tickbase's from `DATABASE_URL`, as for the api.

- **`run`** goes through `track`'s own path with nothing loaded inline: every load is a `sync_instrument` or `sync_currency` job, which the worker runs one at a time (provider pace, 2 GB host). It is safe to repeat: a series already loaded, or whose job is already waiting, queues nothing. A series that didn't load (its job failed, or the provider didn't know the Symbol and its job untracked it) is tried again. Follow progress with `report` or `/v1/status`; with about 300 series it takes a while.
- **`report`** says how many jobs are still waiting; it is final once none is. *Not loaded* lists Symbols the provider doesn't know (untracked by their job) and first loads whose retries ran out; *starts later* lists series whose history in Tickbase begins after AsisTrader's (history the provider no longer serves).
- **`compare`** compares, per series and on the days both store, Tickbase's raw close with AsisTrader's `market_data.close` (benchmarks: `benchmark_market_data.close`; currencies: `fx_rates.rate_to_usd`), with a relative tolerance (default `0.0001`). It lists the series that differ and the worst differences. Differences are expected only where AsisTrader holds a provisional bar, so the count measures how many it still has.
- **Read-only.** The seed runs only `SELECT`s on AsisTrader's database, and opens its session with `default_transaction_read_only=on`, so Postgres refuses any write on it. For a second guard, connect as a role that can only read those five tables:
  ```sql
  CREATE ROLE tickbase_seed LOGIN PASSWORD '...';
  GRANT CONNECT ON DATABASE <asistrader db> TO tickbase_seed;
  GRANT USAGE ON SCHEMA public TO tickbase_seed;
  GRANT SELECT ON tickers, market_data, benchmarks, benchmark_market_data, fx_rates TO tickbase_seed;
  ```

**On Coolify**, run it from the worker's container (it has the code and `DATABASE_URL`). AsisTrader's database has no public address, so connect the worker to AsisTrader's Docker network for the seed, on the server, without redeploying anything:

```bash
docker ps --format '{{.Names}}' | grep -E '^(tickbase-worker|db)-'      # the worker, and AsisTrader's db (db-<AsisTrader resource uuid>-...)
docker inspect <asistrader db container> --format '{{range $k, $v := .NetworkSettings.Networks}}{{$k}}{{end}}'   # its network: AsisTrader's resource uuid
docker network connect <that network> <tickbase-worker container>
docker exec <tickbase-worker container> python -c "import socket; print(socket.gethostbyname('db'))"   # answers: reachable as `db`
```

Then, passing the URL as an environment variable (it stays out of the shell history of the container and out of `ps`):

```bash
docker exec -it -e ASISTRADER_DATABASE_URL='postgresql://<user>:<password>@db:5432/<db>' \
  <tickbase-worker container> python -m tickbase.seed plan
# then `run`, later `report` (until no job is waiting), then `compare`
```

When you're done with `compare`, disconnect it: `docker network disconnect <that network> <tickbase-worker container>`. A redeploy of Tickbase also drops the connection, since it recreates the container; reconnect it to run `report` or `compare` again.

The command is a short-lived second Python process in the worker's container (it imports the same libraries as the api, so expect a similar footprint while it runs); the loads themselves run in the worker, one at a time.

## Development

See [CLAUDE.md](CLAUDE.md) for commands and architecture.
