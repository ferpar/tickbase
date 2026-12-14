# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What is this project?

Tickbase is the market-data service extracted from AsisTrader so several apps (legacy AsisTrader, a future Portfolio app) share the same market data. It owns market facts only (Daily Bars, Splits and dividends, FX Rates, Instrument facts, search, Quotes); what an Instrument *means* to an App stays in that App. Data comes from Yahoo via yfinance. Domain terms are in `GLOSSARY.md`; use them in code and docs.

## Commands

```bash
uv venv --python 3.12 && uv pip install -e ".[dev]"   # Install (venv in .venv/)
.venv/bin/pytest                                        # Run all tests (no network, no database)
.venv/bin/pytest tests/test_quotes.py -k "test_name"    # Single test

# Full stack (api + worker + Postgres), api on localhost:8010, db on localhost:5433
APP_KEYS=... docker compose -f docker-compose.yml -f docker-compose.dev.yml up --build

# Against the dev db (DATABASE_URL defaults to postgresql://tickbase:tickbase@localhost:5433/tickbase)
.venv/bin/alembic upgrade heads                         # Apply Tickbase + procrastinate migrations
.venv/bin/alembic revision --head=tickbase@head -m "..." # New Tickbase migration (always on the tickbase branch)
.venv/bin/uvicorn tickbase.main:app --reload            # Dev api
.venv/bin/procrastinate --app=tickbase.queue.app worker # Dev worker

.venv/bin/python -m tickbase.auth <app-name>           # New App key + its APP_KEYS entry
```

## Architecture (`src/tickbase/`)

- `main.py`: the FastAPI app. All routes live under `/v1`. Its lifespan validates `APP_KEYS` and opens the procrastinate app.
- `api/`: one router per capability (`quotes.py`, `status.py`). Request/response models live next to their route.
- `auth.py`: per-App keys. `APP_KEYS=name:sha256hex,...`; Apps send the key in `X-App-Key`. Protect a route with the `CurrentApp` dependency. `/v1/status` is deliberately open.
- `quotes.py`: Quotes via `yf.download(period="1d")` in chunks of 30, a 60 s process-local cache of valid results, currency via `fast_info` (cached 24 h). Ported from AsisTrader's `ticker_service.get_batch_prices`. Quotes are never stored.
- `queue.py`: the procrastinate `App` (PsycopgConnector on `DATABASE_URL`), shared by api and worker; `DEFAULT_RETRY` is the backoff for sync tasks.
- `tasks.py`: worker tasks. Today only queue maintenance (re-queue stalled jobs every 10 min, prune old finished jobs nightly).
- `config.py`: pydantic-settings (`DATABASE_URL`, `APP_KEYS`).
- `alembic/`: two revision branches, `tickbase` (ours, `alembic/versions/`) and `procrastinate` (bundled with the library). Always upgrade with `heads`. Autogenerate ignores `procrastinate_*` tables.

Deployment: `docker-compose.yml` has `tickbase-db`, `tickbase-api` (applies migrations, then uvicorn) and `tickbase-worker` (same image, `procrastinate ... worker`, concurrency 1). Services are `tickbase-`-prefixed because they share DNS with other resources on Coolify's predefined network. Nothing is published; `docker-compose.dev.yml` publishes ports for local use. Coolify steps are in `README.md`.

## Rules

- Background jobs follow the job-safety rules in `docs/adr/0001-procrastinate-for-background-jobs.md`: the database is the checkpoint; jobs recompute their own gaps and upsert by (Symbol, date); restatement is all or nothing.
- Tests never hit Yahoo or Postgres: stub yfinance with the `yahoo` fixture and the queue with procrastinate's `InMemoryConnector` (`queue_connector` fixture), see `tests/conftest.py`.
- Pin dependency versions in `pyproject.toml`.
- Memory: the host has 2 GB. Keep `WEB_CONCURRENCY=1`, `MALLOC_ARENA_MAX=2` and worker concurrency 1 unless the host grows.

## Agent skills

- Issues and specs: GitHub Issues on `ferpar/tickbase`, via the `gh` CLI.
- Domain docs: `GLOSSARY.md` plus `docs/adr/`. The decisions that created Tickbase are AsisTrader ADRs 0002, 0004 and 0005 (`ferpar/asistrader`, `docs/adr/`).
