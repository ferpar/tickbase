# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What is this project?

Tickbase is the market-data service extracted from AsisTrader so several apps (legacy AsisTrader, a future Portfolio app) share the same market data. It owns market facts only (Daily Bars, Splits and dividends, FX Rates, Instrument facts, search, Quotes); what an Instrument *means* to an App stays in that App. Data comes from Yahoo via yfinance. Domain terms are in `GLOSSARY.md`; use them in code and docs.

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
```

## Architecture (`src/tickbase/`)

- `main.py`: the FastAPI app. All routes live under `/v1`. Its lifespan validates `APP_KEYS` and opens the procrastinate app.
- `api/`: one router per capability (`quotes.py`, `instruments.py` for search, facts and `track`, `bars.py` for `bars/query`, `status.py`). Request/response models live next to their route. Routes that defer jobs are `async` (deferring runs on the event loop) and push blocking work to the threadpool.
- `auth.py`: per-App keys. `APP_KEYS=name:sha256hex,...`; Apps send the key in `X-App-Key`. Protect a route with the `CurrentApp` dependency. `/v1/status` is deliberately open; it uses `OptionalApp` to add the Nightly Run's state (which reveals what Apps track) only for a valid key.
- `yahoo.py`: the provider. Instrument facts (`.info`), Daily Bar history (`Ticker.history(auto_adjust=False, raise_errors=True)`) and search (`yf.Search`). A failed call raises `ProviderError`; an empty range returns `[]`, so a failure is never mistaken for "no bars". Everything but Quotes reaches Yahoo through here.
- `quotes.py`: Quotes via `yf.download(period="1d")` in chunks of 30, a 60 s process-local cache of valid results, currency via `fast_info` (cached 24 h). Ported from AsisTrader's `ticker_service.get_batch_prices`. Quotes are never stored.
- `finished_bars.py`: the clock (`today()`, stubbed in tests) and the finished-sessions rule: a bar is stored only if dated before today in UTC.
- `schema.py`: the tables (SQLAlchemy Core): `instruments` (facts), `daily_bars` (PK Symbol + date), `tracked_instruments` (`since`, `loaded_since`), `tracked_currencies`, `nightly_runs` and `nightly_run_symbols` (each run and each of its jobs' outcomes). `db.py`: the lazily created engine.
- `tracking.py`: `track`'s logic. `record` upserts tracking and returns the Symbols that need a load; `load_inline` loads one for the request. Also the Stale rule.
- `sync.py`: `sync_instrument`, the one loader used by the inline path and the job (first loads, backward extension, the forward gap). Recomputes gaps from stored bounds and `loaded_since` (`plan_gaps`), fetches in windows committed one by one growing outward from what's stored, and holds a per-Symbol advisory lock (`symbol_lock`) for the whole run. Untracks a Symbol the provider doesn't know only when the caller allows it (`untrack_unknown`; jobs allow it only on their last attempt). Restatement (tickbase#4) hooks in here.
- `nightly.py`: the Nightly Run. Which Tracked Instruments are due (`is_due`: all but Stale ones, which are checked weekly), recording a run and each job's outcome, and the report `/v1/status` shows.
- `instruments.py`: stored facts, with live lookup (and storing) for Symbols not stored yet. `bars.py`: the `bars/query` read; never calls the provider.
- `queue.py`: the procrastinate `App` (PsycopgConnector on `DATABASE_URL`), shared by api and worker; `DEFAULT_RETRY` is the backoff for sync tasks.
- `tasks.py`: worker tasks. `sync_instrument` (queued by `track` and the Nightly Run with a per-Symbol queueing lock, `DEFAULT_RETRY`, `pass_context` to know its last attempt), `nightly_sync` (periodic, 01:00 UTC Tuesday to Saturday: queues one `sync_instrument` per due Tracked Instrument), and queue maintenance (re-queue stalled jobs every 10 min, prune old finished jobs nightly).
- `config.py`: pydantic-settings (`DATABASE_URL`, `APP_KEYS`).
- `alembic/`: two revision branches, `tickbase` (ours, `alembic/versions/`) and `procrastinate` (bundled with the library). Always upgrade with `heads`. Autogenerate compares against `schema.metadata` and ignores `procrastinate_*` tables.

Deployment: `docker-compose.yml` has `tickbase-db`, `tickbase-api` (applies migrations, then uvicorn) and `tickbase-worker` (same image, `procrastinate ... worker`, concurrency 1). Services are `tickbase-`-prefixed because they share DNS with other resources on Coolify's predefined network. Nothing is published; `docker-compose.dev.yml` publishes ports for local use. Coolify steps are in `README.md`.

## Rules

- Background jobs follow the job-safety rules in `docs/adr/0001-procrastinate-for-background-jobs.md`: the database is the checkpoint; jobs recompute their own gaps and upsert by (Symbol, date); restatement is all or nothing.
- Tests never hit Yahoo: stub yfinance with the `yahoo` fixture (a fake with history, facts and search; `history_errors` and `last_traded` simulate failing and halted Symbols) and the queue with procrastinate's `InMemoryConnector` (`queue_connector` fixture); pin the clock with `clock`. See `tests/conftest.py`. `tests/test_nightly.py` runs jobs through a real worker on the in-memory queue (its `worker` fixture).
- Keep tests DB-free where the logic allows (gap planning, parsing, validation, auth). Anything about storage (upserts, advisory locks, tracking, `bars/query`) uses the `database` fixture: a real Postgres, because upserts and advisory locks are Postgres behaviour a substitute wouldn't test. By default it's a throwaway `postgres:16-alpine` container (testcontainers) started once per run, only when a storage test runs, migrated with `alembic upgrade heads` and truncated per test. Docker must be running: without it those tests fail, never skip. `TEST_DATABASE_URL` points them at an existing server instead.
- Pin dependency versions in `pyproject.toml`.
- Memory: the host has 2 GB. Keep `WEB_CONCURRENCY=1`, `MALLOC_ARENA_MAX=2` and worker concurrency 1 unless the host grows.

## Agent skills

- Issues and specs: GitHub Issues on `ferpar/tickbase`, via the `gh` CLI.
- Domain docs: `GLOSSARY.md` plus `docs/adr/`. The decisions that created Tickbase are AsisTrader ADRs 0002, 0004 and 0005 (`ferpar/asistrader`, `docs/adr/`).
