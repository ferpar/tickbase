"""Tickbase's tables (SQLAlchemy Core). Migrations live in `alembic/versions/`
on the `tickbase` branch; `alembic/env.py` autogenerates against `metadata`.

- `instruments`: Instrument facts, one row per Symbol Tickbase has looked up
  (tracked or not: facts lookups store what they find), and the operator's
  Overrides of some of them.
- `daily_bars`: one row per finished session, keyed by (Symbol, date), so
  every write is an idempotent upsert (ADR 0001).
- `splits`: Split events, stored from every bar fetch, keyed by (Symbol, date).
- `tracked_instruments`: what Apps asked Tickbase to keep fresh, and from when.
  A row may exist before its Instrument's facts do (its first load is queued).
- `tracked_currencies`: currencies whose FX Rates Tickbase keeps fresh, asked
  for by an App or tracked automatically as a Tracked Instrument's currency.
- `fx_rates`: each tracked currency's daily close against USD, keyed by
  (currency, date).
- `nightly_runs` and `nightly_run_symbols`: each Nightly Run and the outcome
  of each sync job it queued (per Instrument and per currency), for
  `/v1/status` and for checking Stale Instruments only weekly.
- `provider_throttle`: whether Yahoo is throttling Tickbase, one row per
  provider, shared by the worker and the api (`tickbase.throttle`).
- `quotes`: the latest Quote of each Symbol Tickbase refreshed, which
  `/v1/quotes` serves (`tickbase.quotes`, ADR 0003).
"""

import sqlalchemy as sa

metadata = sa.MetaData()

# Long enough for any Yahoo symbol (e.g. "BRK-B", "^GSPC", "EURUSD=X").
SYMBOL = sa.String(32)

instruments = sa.Table(
    "instruments",
    metadata,
    sa.Column("symbol", SYMBOL, primary_key=True),
    sa.Column("name", sa.Text),
    # ISO code as Yahoo reports it; case matters (GBp is pence, GBP pounds).
    sa.Column("currency", sa.String(8)),
    # stock, etf, index, mutualfund, currency, cryptocurrency, future, ...
    sa.Column("instrument_type", sa.String(32)),
    # The listing venue's country (ISO 3166 alpha-2), not the company's domicile.
    sa.Column("listing_country", sa.String(2)),
    # Decimals Yahoo uses to display prices.
    sa.Column("price_hint", sa.Integer),
    # Yahoo's exchange code (NMS, NYQ, PCX, MCE, ...). The TradingView Code is
    # derived from it and the Symbol when served (`tickbase.tradingview`).
    sa.Column("exchange", sa.String(16)),
    # Yahoo's long business summary.
    sa.Column("description", sa.Text),
    # From the official listing files, cross-checked through OpenFIGI
    # (`python -m tickbase.facts isins`, ADR 0002). A facts lookup never
    # writes it.
    sa.Column("isin", sa.String(12)),
    # From TradingView's symbol search (`tickbase.tradingview_search`), filled
    # by the nightly identifier run (`tickbase.tasks.nightly_identifiers`) or
    # `python -m tickbase.facts tv`. Each wins over the derived Code / the
    # official ISIN when served, but a manual Override still wins (ADR 0002 as
    # amended). A facts lookup never writes them.
    sa.Column("tv_code", sa.String(64)),
    sa.Column("tv_isin", sa.String(12)),
    sa.Column("tv_updated_at", sa.DateTime(timezone=True)),
    # Overrides, set by an operator (`python -m tickbase.facts override`):
    # each wins over the derived or fetched value when served. A facts lookup
    # never writes them, so they survive refreshes.
    sa.Column("isin_override", sa.String(12)),
    sa.Column("tradingview_code_override", sa.String(64)),
    sa.Column("description_override", sa.Text),
    sa.Column(
        "facts_updated_at",
        sa.DateTime(timezone=True),
        nullable=False,
        server_default=sa.func.now(),
    ),
)

daily_bars = sa.Table(
    "daily_bars",
    metadata,
    sa.Column(
        "symbol",
        SYMBOL,
        sa.ForeignKey("instruments.symbol", ondelete="CASCADE"),
        primary_key=True,
    ),
    sa.Column("date", sa.Date, primary_key=True),
    sa.Column("open", sa.Double),
    sa.Column("high", sa.Double),
    sa.Column("low", sa.Double),
    # Raw close: Yahoo's Close with auto_adjust=False, split-adjusted but not
    # dividend-adjusted. For execution (SL/TP, Portfolio values). ADR 0002.
    sa.Column("close", sa.Double),
    # Split- and dividend-adjusted close, for measurement only. ADR 0002.
    sa.Column("adj_close", sa.Double),
    sa.Column("volume", sa.BigInteger),
)

splits = sa.Table(
    "splits",
    metadata,
    sa.Column(
        "symbol",
        SYMBOL,
        sa.ForeignKey("instruments.symbol", ondelete="CASCADE"),
        primary_key=True,
    ),
    # The date the Split takes effect (Yahoo's "Stock Splits" row).
    sa.Column("date", sa.Date, primary_key=True),
    # New shares per old share: 2 for 2-for-1, 0.1 for a 1-for-10 reverse split.
    sa.Column("ratio", sa.Double, nullable=False),
)

tracked_instruments = sa.Table(
    "tracked_instruments",
    metadata,
    # No foreign key: tracking is recorded before the facts are loaded.
    sa.Column("symbol", SYMBOL, primary_key=True),
    # The date its Daily Bars are kept from: the History Floor, or an App's
    # earlier date (`tracking.record`). Only ever moves earlier.
    sa.Column("since", sa.Date, nullable=False),
    # How far back the loads have reached: every bar the provider has from
    # here up to the earliest stored bar is stored. Null until the first load
    # (the App's range) completes; the Nightly Run lowers it a window at a
    # time towards `since`. Lets gap detection skip ranges the provider has
    # no bars for (before an IPO, holidays) instead of asking again.
    sa.Column("loaded_since", sa.Date),
    sa.Column(
        "tracked_at",
        sa.DateTime(timezone=True),
        nullable=False,
        server_default=sa.func.now(),
    ),
)

tracked_currencies = sa.Table(
    "tracked_currencies",
    metadata,
    # A currency with its own `<CCY>USD=X` pair: never USD (the anchor) nor a
    # sub-unit such as GBp, which is tracked as its parent (`tickbase.fx`).
    sa.Column("currency", sa.String(8), primary_key=True),
    # The earliest date any App (or Tracked Instrument) asked for. Only ever
    # moves earlier.
    sa.Column("since", sa.Date, nullable=False),
    # Like `tracked_instruments.loaded_since`: the `since` the last completed
    # backward load reached. Null until the first load completes.
    sa.Column("loaded_since", sa.Date),
    sa.Column(
        "tracked_at",
        sa.DateTime(timezone=True),
        nullable=False,
        server_default=sa.func.now(),
    ),
)

fx_rates = sa.Table(
    "fx_rates",
    metadata,
    sa.Column("currency", sa.String(8), primary_key=True),
    sa.Column("date", sa.Date, primary_key=True),
    # USD per unit of `currency`: the day's close of `<currency>USD=X`.
    sa.Column("rate", sa.Double, nullable=False),
)

nightly_runs = sa.Table(
    "nightly_runs",
    metadata,
    sa.Column("id", sa.Integer, sa.Identity(), primary_key=True),
    # Tickbase's UTC date when the run fanned out (`finished_bars.today()`).
    sa.Column("run_date", sa.Date, nullable=False),
    sa.Column(
        "started_at",
        sa.DateTime(timezone=True),
        nullable=False,
        server_default=sa.func.now(),
    ),
    # Tracked Instruments whose sync job was already waiting in the queue
    # (queued by `track` or an earlier run), so this run queued nothing new.
    sa.Column("already_queued", sa.Integer, nullable=False, server_default="0"),
    # Stale Instruments not due for their weekly check.
    sa.Column("stale_skipped", sa.Integer, nullable=False, server_default="0"),
)

nightly_run_symbols = sa.Table(
    "nightly_run_symbols",
    metadata,
    sa.Column(
        "run_id",
        sa.Integer,
        sa.ForeignKey("nightly_runs.id", ondelete="CASCADE"),
        primary_key=True,
    ),
    # `instrument` (a sync_instrument job) or `currency` (a sync_currency job).
    sa.Column("kind", sa.String(16), primary_key=True, server_default="instrument"),
    # The Symbol, or the currency code for a currency job. No foreign key:
    # either can stop being tracked while its job runs.
    sa.Column("symbol", SYMBOL, primary_key=True),
    # `queued` until its job ends: `ready`, `not_found`, `untracked` (what
    # `sync.sync_instrument` or `sync.sync_currency` returned) or `failed`
    # (out of retries).
    sa.Column("outcome", sa.String(16), nullable=False, server_default="queued"),
    sa.Column("error", sa.Text),
    sa.Column("finished_at", sa.DateTime(timezone=True)),
    sa.Index("ix_nightly_run_symbols_symbol", "symbol"),
)

provider_throttle = sa.Table(
    "provider_throttle",
    metadata,
    # `yahoo`. A row exists once the provider has throttled Tickbase.
    sa.Column("provider", sa.String(16), primary_key=True),
    # Throttles in a row; 0 once a clean fetch ended the streak.
    sa.Column("throttles", sa.Integer, nullable=False, server_default="0"),
    # Syncs don't call the provider before this.
    sa.Column("paused_until", sa.DateTime(timezone=True)),
    sa.Column("first_throttled_at", sa.DateTime(timezone=True)),
    # The latest throttle and its error, kept after a reset.
    sa.Column("last_throttled_at", sa.DateTime(timezone=True)),
    sa.Column("last_error", sa.Text),
)

quotes = sa.Table(
    "quotes",
    metadata,
    # No foreign key: any Symbol an App asks a Quote for gets a row, facts or
    # not (an untracked or mistyped one too, so it isn't fetched again on
    # every request).
    sa.Column("symbol", SYMBOL, primary_key=True),
    # The latest price Yahoo gave (raw, like `daily_bars.close`); null while
    # Yahoo has never priced it. A refresh without a price keeps the old one.
    sa.Column("price", sa.Double),
    sa.Column("currency", sa.String(8)),
    # When `price` was taken (UTC); null with it.
    sa.Column("as_of", sa.DateTime(timezone=True)),
    # The latest refresh that got an answer from Yahoo for it, priced or not.
    sa.Column("checked_at", sa.DateTime(timezone=True), nullable=False),
)
