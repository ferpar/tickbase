# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What is this project?

Tickbase is the market-data service extracted from AsisTrader so several apps (legacy AsisTrader, a future Portfolio app) share the same market data. It owns market facts only (Daily Bars, Splits, FX Rates, Instrument facts, search, Quotes); what an Instrument *means* to an App stays in that App. Data comes from Yahoo via yfinance. Domain terms are in `GLOSSARY.md`; use them in code and docs.

## Commands

```bash
uv venv --python 3.12 && uv pip install -e ".[dev]"   # Install (venv in .venv/)
.venv/bin/pytest                                        # Run all tests (no network; needs Docker for the storage tests)
.venv/bin/pytest tests/test_quotes.py -k "test_name"    # Single test
TEST_DATABASE_URL=postgresql://tickbase:tickbase@localhost:5433/tickbase_test .venv/bin/pytest  # Storage tests on the dev db instead of a container

# Full stack (api + worker + Postgres), api on localhost:8010, db on localhost:5433
APP_KEYS=... docker compose -f docker-compose.yml -f docker-compose.dev.yml up --build

# Against the dev db (DATABASE_URL defaults to postgresql://tickbase:tickbase@localhost:5433/tickbase)
.venv/bin/alembic upgrade heads                         # Apply Tickbase + procrastinate migrations
.venv/bin/alembic revision --head=tickbase@head -m "..." # New Tickbase migration (always on the tickbase branch)
.venv/bin/uvicorn tickbase.main:app --reload            # Dev api
.venv/bin/procrastinate --app=tickbase.queue.app worker # Dev worker
.venv/bin/procrastinate --app=tickbase.queue.app defer tickbase.tasks.nightly_sync  # Trigger a Nightly Run by hand

.venv/bin/python -m tickbase.auth <app-name>           # New App key + its APP_KEYS entry
.venv/bin/python -m tickbase.facts override|clear|refresh ...  # Overrides of Instrument facts; refresh (backfill) facts (README)
ASISTRADER_DATABASE_URL=postgresql://... .venv/bin/python -m tickbase.seed plan|run|report|compare  # Seed from AsisTrader (README)
```

## Architecture (`src/tickbase/`)

- `main.py`: the FastAPI app. All routes live under `/v1`. Its lifespan validates `APP_KEYS` and opens the procrastinate app.
- `api/`: one router per capability (`quotes.py`, `instruments.py` for search, facts and `track`, `bars.py` for `bars/query` and `bars/bounds`, `splits.py`, `fx.py` for `fx/rates`, `status.py`). Request/response models live next to their route. Routes that defer jobs are `async` (deferring runs on the event loop) and push blocking work to the threadpool.
- `auth.py`: per-App keys. `APP_KEYS=name:sha256hex,...`; Apps send the key in `X-App-Key`. Protect a route with the `CurrentApp` dependency. `/v1/status` is deliberately open; it uses `OptionalApp` to add the Nightly Run's state (which reveals what Apps track) and Yahoo's throttle state (`yahoo`, whose last error names a Symbol) only for a valid key.
- `yahoo.py`: the provider. Instrument facts (`.info`), history (`fetch_history`: `Ticker.history(auto_adjust=False, actions=True, raise_errors=True)` → Daily Bars plus the range's Splits and dividend dates) and search (`yf.Search`). A failed call raises `ProviderError`; an empty range returns `[]`, so a failure is never mistaken for "no bars". Yahoo throttling ("Too Many Requests": yfinance's `YFRateLimitError`, a 429) raises `RateLimited`, a `ProviderError` told apart by `is_rate_limited`. Everything but Quotes reaches Yahoo through here.
- `throttle.py`: backing off when Yahoo throttles (tickbase#27). The pause is shared state (`provider_throttle`, one row per provider) so the worker, `track`'s inline loads and `/v1/status` see it; pure rules (`backoff`: 5 min doubling, capped at 2 h; `after_throttle`, `after_success`) apart from storage. Both loaders in `sync.py` run inside `guard()`: while paused it raises `Throttled` (a `ProviderError` with `until`) without calling Yahoo, and a `RateLimited` met inside is recorded (escalating only when the pause was over) and raised as `Throttled`; a loader that fetched cleanly calls `clear()`. `now()` is its clock (tests: `throttle_clock`).
- `quotes.py`: Quotes via `yf.download(period="1d")` in chunks of 30, a 60 s process-local cache of valid results, currency via `fast_info` (cached 24 h). Ported from AsisTrader's `ticker_service.get_batch_prices`. Quotes are never stored.
- `finished_bars.py`: the clock (`today()`, stubbed in tests) and the finished-sessions rule: a bar is stored only if dated before today in UTC.
- `schema.py`: the tables (SQLAlchemy Core): `instruments` (facts), `daily_bars` (PK Symbol + date), `splits` (PK Symbol + date), `tracked_instruments` (`since`, `loaded_since`), `tracked_currencies` (same columns; parent currencies only, never USD), `fx_rates` (PK currency + date), `nightly_runs` and `nightly_run_symbols` (each run and each of its jobs' outcomes; `kind` is `instrument` or `currency`), `provider_throttle` (`throttle.py`). `db.py`: the lazily created engine.
- `tracking.py`: `track`'s logic. `record` upserts tracking and returns the Symbols that need a load; `load_inline` loads one for the request. Also the Stale rule.
- `sync.py`: `sync_instrument`, the one loader used by the inline path and the job (first loads, backward extension, the forward gap, restatement). Recomputes gaps from stored bounds and `loaded_since` (`plan_gaps`), fetches in windows committed one by one growing outward from what's stored, stores each window's Splits, and holds a per-Symbol advisory lock (`symbol_lock`) for the whole run. Untracks a Symbol the provider doesn't know only when the caller allows it (`untrack_unknown`; jobs allow it only on their last attempt). Tracks the Instrument's currency from its `since`. Restatement: a forward window bringing a new Split or any dividend isn't stored; `restate` re-fetches the whole stored range and replaces bars and Splits in one transaction (a failure leaves the old series, and the next run finds the event again). `sync_currency` loads a tracked currency's FX Rates with the same gap logic under its own lock (`currency_lock`).
- `fx.py`: FX rules (USD anchor, sub-units such as GBp derived from their parent, `<CCY>USD=X` pairs), currency tracking (`track`, `needs_load`), rate storage and the `fx/rates` read (`query`, never fetches). `splits.py`: the `splits` read.
- `nightly.py`: the Nightly Run. Which Tracked Instruments are due (`is_due`: all but Stale ones, which are checked weekly), recording a run and each job's outcome, and the report `/v1/status` shows.
- `instruments.py`: stored facts, with live lookup (and storing) for Symbols not stored yet, and `refresh_facts`. Serves an `Instrument`: its fetched facts (including Yahoo's exchange code and description), the TradingView Code derived from them (`tradingview.py`: suffix, US-exchange, share-class and index tables; never contacts TradingView, ADR 0002), and the operator's Overrides (ISIN, TradingView Code, description; `*_override` columns a lookup never writes, so they survive refreshes). The ISIN is the official one (`isin` column) unless overridden. `facts.py`: the operator CLI (`python -m tickbase.facts override|clear|refresh|isins|gaps`). `isins.py`: the on-demand ISIN backfill (never in the Nightly Run) and the gap report; `listings.py` downloads and parses the official listing files (Euronext stocks and ETFs, Xetra) into Yahoo Symbol → ISIN; `openfigi.py` cross-checks each ISIN (it must map to the file's ticker on the venue's exchange code), batched and spaced within OpenFIGI's free limits (`OPENFIGI_API_KEY` raises them). `firds.py`: Spanish listings (`.MC`) from ESMA FIRDS (ADR 0002, amended): the latest weekly equities file, streamed, shares on BME's MICs; there OpenFIGI maps ISIN → ticker and the name check (`same_name`) is the independent check. The README must keep crediting ESMA (its terms require it). `bars.py`: the `bars/query` and `bars/bounds` reads and the per-Symbol `statuses` shared with `splits`; never calls the provider.
- `queue.py`: the procrastinate `App` (PsycopgConnector on `DATABASE_URL`), shared by api and worker; `DEFAULT_RETRY` is the backoff for sync tasks.
- `tasks.py`: worker tasks, and `track_and_load` (what `track` does: record, load the first few inline, queue the rest; shared by the api and the seed). `sync_instrument` (queued by `track` and the Nightly Run with a per-Symbol queueing lock, `DEFAULT_RETRY`, `pass_context` to know its last attempt; once ready it queues its currency's load if needed), `sync_currency` (the same per currency, queued by `track`, `sync_instrument` and the Nightly Run), `nightly_sync` (periodic, 05:00 UTC Tuesday to Saturday: queues one `sync_instrument` per due Tracked Instrument and one `sync_currency` per tracked currency), and queue maintenance (re-queue stalled jobs every 10 min, prune old finished jobs nightly). Sync tasks are `async` and run the blocking loaders with `asyncio.to_thread`, so they can defer jobs. A sync job that gets `throttle.Throttled` neither fails nor retries: it re-queues itself (same args and queueing lock, `schedule_at` the pause's end) and returns `throttled`, so throttles never spend attempts (the last one untracks unknown Symbols).
- `seed.py`: the one-off seed from AsisTrader (`python -m tickbase.seed`). Reads only the list of what to track (tickers, benchmarks, FX currencies, each from its earliest stored date) from AsisTrader's database over a read-only session (`source_engine`: `default_transaction_read_only=on`); `run` tracks through `tasks.track_and_load` with no inline loads; `report` and `compare` read only. Tests: `tests/test_seed.py` (an AsisTrader-shaped database next to the test database).
- `config.py`: pydantic-settings (`DATABASE_URL`, `APP_KEYS`, `DOCS_ENABLED`).
- `alembic/`: two revision branches, `tickbase` (ours, `alembic/versions/`) and `procrastinate` (bundled with the library). Always upgrade with `heads`. Autogenerate compares against `schema.metadata` and ignores `procrastinate_*` tables.

Deployment: `docker-compose.yml` has `tickbase-db`, `tickbase-api` (applies migrations, then uvicorn) and `tickbase-worker` (same image, `procrastinate ... worker`, concurrency 1). Apps reach the api over HTTPS at a public domain (Coolify's proxy) with their App key; nothing is published and the resource is not on Coolify's predefined network. Services are `tickbase-`-prefixed so they can't collide with another stack's when the worker joins AsisTrader's network for the seed. The api docs (`/docs`, `/redoc`, `/openapi.json`) are off unless `DOCS_ENABLED=true` (`main.create_app`). `docker-compose.dev.yml` publishes ports and enables the docs for local use. Coolify steps are in `README.md`.

## Rules

- Background jobs follow the job-safety rules in `docs/adr/0001-procrastinate-for-background-jobs.md`: the database is the checkpoint; jobs recompute their own gaps and upsert by (Symbol, date); restatement is all or nothing.
- Tests never hit Yahoo: stub yfinance with the `yahoo` fixture (a fake with history, facts and search; `history_errors` and `last_traded` simulate failing and halted Symbols; `splits` and `dividends` add actions that restate earlier bars once their date has come; `EURUSD=X`, `GBPUSD=X` and `JPYUSD=X` are listed FX pairs; `rate_limited` makes every call raise `YFRateLimitError`) and the queue with procrastinate's `InMemoryConnector` (`queue_connector` fixture); pin the clock with `clock`, and the throttle's with `throttle_clock` (real time at the start, so pauses end in the in-memory queue's future; `advance` moves it). See `tests/conftest.py`. `tests/test_nightly.py` runs jobs through a real worker on the in-memory queue (its `worker` fixture). The ISIN backfill never downloads in tests: `tests/fake_web.py` serves excerpts of the real listing files, the FIRDS file index and zipped FULINS excerpts, and a fake OpenFIGI through `httpx.MockTransport`.
- Keep tests DB-free where the logic allows (gap planning, parsing, validation, auth). Anything about storage (upserts, advisory locks, tracking, restatement, `bars/query`, `splits`, `fx/rates`, the throttle state) uses the `database` fixture: a real Postgres, because upserts and advisory locks are Postgres behaviour a substitute wouldn't test. By default it's a throwaway `postgres:16-alpine` container (testcontainers) started once per run, only when a storage test runs, migrated with `alembic upgrade heads` and truncated per test. Docker must be running: without it those tests fail, never skip. `TEST_DATABASE_URL` points them at an existing server instead.
- Pin dependency versions in `pyproject.toml`.
- Memory: the host has 2 GB. Keep `WEB_CONCURRENCY=1`, `MALLOC_ARENA_MAX=2` and worker concurrency 1 unless the host grows.

## Agent skills

- Issues and specs: GitHub Issues on `ferpar/tickbase`, via the `gh` CLI.
- Domain docs: `GLOSSARY.md` plus `docs/adr/`. The decisions that created Tickbase are AsisTrader ADRs 0002, 0004 and 0005 (`ferpar/asistrader`, `docs/adr/`).
