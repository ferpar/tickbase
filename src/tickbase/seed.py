"""Seed Tickbase from AsisTrader: track everything AsisTrader knows and let
the provider re-download its history (issue #5).

Nothing is copied. From AsisTrader's database, over a read-only connection,
the seed reads only *what* to track and from when:

- every ticker (`tickers`), from its earliest `market_data` date;
- every benchmark (`benchmarks`), as an index Instrument, from its earliest
  `benchmark_market_data` date (a Symbol that is both is tracked once, from
  the earlier date);
- every currency in `fx_rates`, from its earliest date.

Why not copy AsisTrader's bars: they include provisional closes from syncs
that ran mid-session, and nothing marks which rows they are. Re-downloading
gives Tickbase a clean history; `compare` then measures how many provisional
bars AsisTrader still holds.

Commands (`python -m tickbase.seed <command>`):

- `plan`: what would be tracked, from which date, and what Tickbase already
  has. Reads only.
- `run`: track everything through `track`'s own path
  (`tasks.track_and_load`) with nothing loaded inline, so every load is a
  background job the worker runs one at a time, at the provider's pace.
  Idempotent: what is loaded or already waiting in the queue queues nothing.
- `report`: once the jobs finish, each series' status, the ones the provider
  couldn't load and the ones whose history starts later than AsisTrader's.
  Reads only.
- `compare`: per series, the stored days where Tickbase's raw close (or FX
  Rate) differs from AsisTrader's beyond a relative tolerance. Reads only.

The source connection is read-only twice over: the code runs only SELECTs,
and the session is opened with `default_transaction_read_only=on`, so
Postgres refuses any write on it. Tickbase's own database is read in
read-only transactions by every command but `run`.
"""

from __future__ import annotations

import argparse
import asyncio
import os
import sys
from collections import defaultdict
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from datetime import date
from typing import Literal

import sqlalchemy as sa
from sqlalchemy import Connection, Engine

from tickbase import bars, db, fx, tasks
from tickbase.config import to_sqlalchemy_url
from tickbase.queue import app as queue_app
from tickbase.schema import daily_bars, fx_rates, tracked_currencies, tracked_instruments
from tickbase.symbols import normalize_symbols

SOURCE_URL_ENV = "ASISTRADER_DATABASE_URL"

# Relative difference above which two closes on the same day differ.
DEFAULT_TOLERANCE = 1e-4
DEFAULT_WORST = 20

Kind = Literal["instrument", "benchmark", "currency"]

INSTRUMENT_TASK = "tickbase.tasks.sync_instrument"
CURRENCY_TASK = "tickbase.tasks.sync_currency"


# --- the source (AsisTrader's database, read-only) ---------------------------


def source_engine(url: str) -> Engine:
    """An engine on AsisTrader's database whose sessions are read-only:
    every transaction starts READ ONLY, so a write fails in Postgres."""
    return sa.create_engine(
        to_sqlalchemy_url(url),
        poolclass=sa.pool.NullPool,
        connect_args={
            "options": "-c default_transaction_read_only=on",
            "application_name": "tickbase-seed",
        },
    )


@dataclass(frozen=True)
class SourceSeries:
    """A series AsisTrader stores: a ticker's or benchmark's bars, or a
    currency's FX Rates."""

    kind: Kind
    # As AsisTrader writes it (the key to read its rows back).
    source_key: str
    # As Tickbase writes it: an upper-cased Symbol, or the currency code.
    key: str
    earliest: date | None
    latest: date | None
    days: int


_SOURCE_QUERIES: dict[Kind, str] = {
    "instrument": """
        SELECT t.symbol AS key, min(m.date) AS earliest, max(m.date) AS latest, count(m.date) AS days
          FROM tickers t LEFT JOIN market_data m ON m.ticker = t.symbol
         GROUP BY t.symbol ORDER BY t.symbol
    """,
    "benchmark": """
        SELECT b.symbol AS key, min(m.date) AS earliest, max(m.date) AS latest, count(m.date) AS days
          FROM benchmarks b LEFT JOIN benchmark_market_data m ON m.benchmark = b.symbol
         GROUP BY b.symbol ORDER BY b.symbol
    """,
    "currency": """
        SELECT currency AS key, min(date) AS earliest, max(date) AS latest, count(*) AS days
          FROM fx_rates GROUP BY currency ORDER BY currency
    """,
}

# (table, key column, value column) of each kind's stored closes.
_SOURCE_CLOSES: dict[Kind, tuple[str, str, str]] = {
    "instrument": ("market_data", "ticker", "close"),
    "benchmark": ("benchmark_market_data", "benchmark", "close"),
    "currency": ("fx_rates", "currency", "rate_to_usd"),
}


def read_source(conn: Connection) -> list[SourceSeries]:
    """Every series AsisTrader knows (tickers and benchmarks even without
    bars), with its stored range."""
    out: list[SourceSeries] = []
    for kind, query in _SOURCE_QUERIES.items():
        for row in conn.execute(sa.text(query)):
            key = row.key if kind == "currency" else normalize_symbols([row.key])[0]
            out.append(SourceSeries(kind, row.key, key, row.earliest, row.latest, row.days))
    conn.rollback()
    return out


def source_closes(conn: Connection, series: SourceSeries) -> dict[date, float]:
    table, key, value = _SOURCE_CLOSES[series.kind]
    rows = conn.execute(
        sa.text(f"SELECT date, {value} FROM {table} WHERE {key} = :key AND {value} IS NOT NULL"),
        {"key": series.source_key},
    ).all()
    conn.rollback()  # don't hold a snapshot across the whole comparison
    return {d: float(v) for d, v in rows}


# --- plan -------------------------------------------------------------------


@dataclass(frozen=True)
class Target:
    """One thing to track: a Symbol or a currency, from `since`."""

    key: str
    kinds: tuple[Kind, ...]
    since: date


@dataclass(frozen=True)
class Plan:
    symbols: list[Target]
    currencies: list[Target]
    # (kind, key, reason) of what isn't tracked.
    skipped: list[tuple[str, str, str]]
    sources: list[SourceSeries]


def make_plan(sources: Sequence[SourceSeries]) -> Plan:
    """What to track, from the source's series: Symbols from tickers and
    benchmarks, each from its earliest stored date (the earlier of the two
    if it is both), and currencies with a pair, each from its earliest
    stored date. Series without stored history are skipped."""
    symbol_since: dict[str, date] = {}
    symbol_kinds: dict[str, list[Kind]] = defaultdict(list)
    currencies: list[Target] = []
    skipped: list[tuple[str, str, str]] = []
    for s in sources:
        if s.earliest is None:
            skipped.append((s.kind, s.source_key, "no stored history in AsisTrader"))
            continue
        if s.kind == "currency":
            if not fx.is_currency_code(s.key):
                skipped.append((s.kind, s.key, "not a currency code"))
            elif not fx.pairs_for([s.key]):
                skipped.append((s.kind, s.key, "USD is the anchor; nothing to load"))
            else:
                currencies.append(Target(s.key, ("currency",), s.earliest))
            continue
        symbol_kinds[s.key].append(s.kind)
        symbol_since[s.key] = min(symbol_since.get(s.key, s.earliest), s.earliest)
    symbols = [Target(k, tuple(symbol_kinds[k]), symbol_since[k]) for k in sorted(symbol_since)]
    return Plan(symbols=symbols, currencies=currencies, skipped=skipped, sources=list(sources))


def load_plan(source_url: str) -> Plan:
    engine = source_engine(source_url)
    try:
        with engine.connect() as conn:
            return make_plan(read_source(conn))
    finally:
        engine.dispose()


def _readonly(engine: Engine) -> Connection:
    return engine.connect().execution_options(postgresql_readonly=True)


def tickbase_actions(plan: Plan) -> dict[tuple[str, str], str]:
    """What `run` would do for each target, from Tickbase's tracking:
    `track` (not tracked), `load` (tracked, first load not finished),
    `extend back from <date>` or `nothing` (loaded from its date or earlier)."""
    out: dict[tuple[str, str], str] = {}
    with _readonly(db.engine()) as conn:
        for table, key, targets in (
            (tracked_instruments, "symbol", plan.symbols),
            (tracked_currencies, "currency", plan.currencies),
        ):
            keys = [t.key for t in targets]
            tracked = {
                row[0]: row
                for row in conn.execute(sa.select(table.c[key], table.c.since, table.c.loaded_since).where(table.c[key].in_(keys)))
            } if keys else {}
            for t in targets:
                row = tracked.get(t.key)
                kind = "symbol" if key == "symbol" else "currency"
                if row is None:
                    out[(kind, t.key)] = "track"
                elif row.loaded_since is None:
                    out[(kind, t.key)] = "load"
                elif (t.since if key == "symbol" else min(row.since, t.since)) < row.loaded_since:
                    # A Symbol's `since` is the History Floor, which the
                    # Nightly Run reaches on its own; only the seed's date
                    # makes `run` load anything.
                    out[(kind, t.key)] = f"extend back from {row.loaded_since}"
                else:
                    out[(kind, t.key)] = "nothing"
    return out


def format_plan(plan: Plan, actions: dict[tuple[str, str], str]) -> list[str]:
    lines = [
        f"{len(plan.symbols)} Symbols and {len(plan.currencies)} currencies to track "
        f"({sum(1 for a in actions.values() if a != 'nothing')} need a load).",
        "",
        f"{'Symbol':<16} {'from':<10}  {'kind':<20} Tickbase",
    ]
    for t in plan.symbols:
        lines.append(f"{t.key:<16} {t.since}  {', '.join(t.kinds):<20} {actions[('symbol', t.key)]}")
    lines += ["", f"{'Currency':<16} {'from':<10}  {'':<20} Tickbase"]
    for t in plan.currencies:
        lines.append(f"{t.key:<16} {t.since}  {'':<20} {actions[('currency', t.key)]}")
    if plan.skipped:
        lines += ["", "Not tracked:"]
        lines += [f"  {kind} {key}: {reason}" for kind, key, reason in plan.skipped]
    return lines


# --- run --------------------------------------------------------------------


@dataclass(frozen=True)
class RunResult:
    # Symbols and currencies whose load this run queued.
    new_jobs: list[str]
    # Symbols whose history was already loaded from their date.
    ready: list[str]
    # Symbols (and currencies) whose load was queued or already waiting.
    loading: list[str]
    not_found: list[str]


async def run(plan: Plan) -> RunResult:
    """Track every target through `track`'s path with nothing loaded inline:
    one `track` per `since`, so each series keeps its own date. Loads run as
    background jobs (one at a time on the worker). Safe to repeat: a loaded
    series or one already waiting in the queue queues nothing."""
    by_since: dict[date, tuple[list[str], list[str]]] = defaultdict(lambda: ([], []))
    for t in plan.symbols:
        by_since[t.since][0].append(t.key)
    for t in plan.currencies:
        by_since[t.since][1].append(t.key)

    new_jobs: list[str] = []
    ready: list[str] = []
    loading: list[str] = []
    not_found: list[str] = []
    async with queue_app.open_async():
        for since in sorted(by_since):
            symbols, currencies = by_since[since]
            result = await tasks.track_and_load(symbols, currencies, since, inline_limit=0)
            new_jobs += result.new_jobs
            for symbol, status in result.symbols.items():
                {"ready": ready, "queued": loading, "not_found": not_found}[status].append(symbol)
            loading += [c for c in result.loading_currencies if c not in loading]
    return RunResult(new_jobs=new_jobs, ready=ready, loading=loading, not_found=not_found)


def format_run(result: RunResult) -> list[str]:
    return [
        f"Queued {len(result.new_jobs)} new jobs.",
        f"Already loaded: {len(result.ready)}. Loading (queued now or already waiting): {len(result.loading)}.",
        "The worker loads them one at a time; run `report` once they finish.",
    ]


# --- report -----------------------------------------------------------------


@dataclass(frozen=True)
class SeriesReport:
    key: str
    kinds: tuple[Kind, ...]
    source_since: date
    # ok, pending, stale (Symbols only) or untracked.
    status: str
    earliest: date | None
    latest: date | None
    days: int
    # The status of its latest sync job (todo, doing, succeeded, failed), if
    # the queue still keeps one.
    job: str | None

    @property
    def unloaded(self) -> str | None:
        """Why the provider couldn't load it, if it couldn't."""
        if self.status == "untracked":
            return "untracked: the provider doesn't know it" if self.job else "not tracked (run `run`)"
        if self.status == "pending" and self.job == "failed":
            return "first load failed (retries spent)"
        return None

    @property
    def starts_late(self) -> bool:
        return self.earliest is not None and self.earliest > self.source_since


@dataclass(frozen=True)
class Report:
    symbols: list[SeriesReport]
    currencies: list[SeriesReport]
    # Sync jobs still waiting or running.
    jobs_waiting: int

    @property
    def all(self) -> list[SeriesReport]:
        return self.symbols + self.currencies


async def _latest_jobs(task: str, arg: str) -> tuple[dict[str, str], int]:
    """Each key's latest job status for `task`, and how many are waiting or
    running."""
    latest: dict[str, tuple[int, str]] = {}
    waiting = 0
    for job in await queue_app.job_manager.list_jobs_async(task=task):
        status = getattr(job.status, "value", job.status)
        if status in ("todo", "doing"):
            waiting += 1
        key = job.task_kwargs.get(arg)
        if key is not None and (key not in latest or job.id > latest[key][0]):
            latest[key] = (job.id, status)
    return {k: v for k, (_, v) in latest.items()}, waiting


def _bounds(conn: Connection, table: sa.Table, key: str, keys: list[str]) -> dict[str, tuple]:
    if not keys:
        return {}
    rows = conn.execute(
        sa.select(table.c[key], sa.func.min(table.c.date), sa.func.max(table.c.date), sa.func.count())
        .where(table.c[key].in_(keys))
        .group_by(table.c[key])
    ).all()
    return {r[0]: (r[1], r[2], r[3]) for r in rows}


def _series_reports(plan: Plan, jobs: dict[str, str], jobs_c: dict[str, str]) -> tuple[list, list]:
    with _readonly(db.engine()) as conn:
        symbols = [t.key for t in plan.symbols]
        status = bars.statuses(conn, symbols) if symbols else {}
        symbol_bounds = _bounds(conn, daily_bars, "symbol", symbols)
        currencies = [t.key for t in plan.currencies]
        loaded = dict(
            conn.execute(
                sa.select(tracked_currencies.c.currency, tracked_currencies.c.loaded_since).where(
                    tracked_currencies.c.currency.in_(currencies)
                )
            ).all()
        ) if currencies else {}
        currency_bounds = _bounds(conn, fx_rates, "currency", currencies)

    def make(t: Target, st: str, b: tuple | None, job: str | None) -> SeriesReport:
        earliest, latest, days = b or (None, None, 0)
        return SeriesReport(t.key, t.kinds, t.since, st, earliest, latest, days, job)

    symbol_reports = [make(t, status[t.key], symbol_bounds.get(t.key), jobs.get(t.key)) for t in plan.symbols]
    currency_reports = [
        make(
            t,
            "untracked" if t.key not in loaded else ("ok" if loaded[t.key] is not None else "pending"),
            currency_bounds.get(t.key),
            jobs_c.get(t.key),
        )
        for t in plan.currencies
    ]
    return symbol_reports, currency_reports


async def report(plan: Plan) -> Report:
    """Each target's state in Tickbase. Reads only."""
    async with queue_app.open_async():
        jobs, waiting = await _latest_jobs(INSTRUMENT_TASK, "symbol")
        jobs_c, waiting_c = await _latest_jobs(CURRENCY_TASK, "currency")
    symbols, currencies = await asyncio.to_thread(_series_reports, plan, jobs, jobs_c)
    return Report(symbols=symbols, currencies=currencies, jobs_waiting=waiting + waiting_c)


def format_report(rep: Report) -> list[str]:
    counts: dict[str, int] = defaultdict(int)
    for s in rep.all:
        counts[s.status] += 1
    lines = [
        "Status: " + ", ".join(f"{n} {st}" for st, n in sorted(counts.items())) + ".",
    ]
    if rep.jobs_waiting:
        lines.append(f"{rep.jobs_waiting} sync jobs are still waiting or running: report again once none is.")
    unloaded = [s for s in rep.all if s.unloaded]
    late = [s for s in rep.all if s.starts_late]
    lines += ["", f"Not loaded ({len(unloaded)}):"]
    lines += [f"  {s.key}: {s.unloaded}" for s in unloaded] or ["  none"]
    lines += ["", f"History starts later than AsisTrader's ({len(late)}):"]
    lines += [f"  {s.key}: Tickbase from {s.earliest}, AsisTrader from {s.source_since}" for s in late] or ["  none"]
    lines += ["", f"{'Series':<16} {'kind':<20} {'status':<10} {'AsisTrader':<10}  {'Tickbase':<23} {'days':>6}  job"]
    for s in rep.all:
        span = f"{s.earliest}..{s.latest}" if s.earliest else "-"
        lines.append(
            f"{s.key:<16} {', '.join(s.kinds):<20} {s.status:<10} {s.source_since}  {span:<23} {s.days:>6}  {s.job or '-'}"
        )
    return lines


# --- compare ----------------------------------------------------------------


@dataclass(frozen=True)
class Difference:
    kind: Kind
    key: str
    date: date
    asistrader: float
    tickbase: float

    @property
    def relative(self) -> float:
        base = abs(self.asistrader) or 1.0
        return (self.tickbase - self.asistrader) / base


@dataclass(frozen=True)
class SeriesComparison:
    kind: Kind
    key: str
    # Days both store.
    compared: int
    # Days only AsisTrader stores (e.g. an unfinished today, or history the
    # provider no longer serves) and only Tickbase stores.
    only_asistrader: int
    only_tickbase: int
    differences: list[Difference] = field(default_factory=list)


@dataclass(frozen=True)
class Comparison:
    tolerance: float
    series: list[SeriesComparison]

    @property
    def differences(self) -> list[Difference]:
        return [d for s in self.series for d in s.differences]

    def worst(self, n: int) -> list[Difference]:
        return sorted(self.differences, key=lambda d: abs(d.relative), reverse=True)[:n]


def _tickbase_closes(conn: Connection, kind: Kind, key: str) -> dict[date, float]:
    if kind == "currency":
        stmt = sa.select(fx_rates.c.date, fx_rates.c.rate).where(fx_rates.c.currency == key)
    else:
        stmt = sa.select(daily_bars.c.date, daily_bars.c.close).where(
            daily_bars.c.symbol == key, daily_bars.c.close.is_not(None)
        )
    return dict(conn.execute(stmt).all())


def compare_series(
    kind: Kind, key: str, source: dict[date, float], tickbase: dict[date, float], tolerance: float
) -> SeriesComparison:
    common = source.keys() & tickbase.keys()
    differences = []
    for day in sorted(common):
        d = Difference(kind, key, day, source[day], tickbase[day])
        if abs(d.relative) > tolerance:
            differences.append(d)
    return SeriesComparison(
        kind=kind,
        key=key,
        compared=len(common),
        only_asistrader=len(source.keys() - common),
        only_tickbase=len(tickbase.keys() - common),
        differences=differences,
    )


def compare(source_url: str, sources: Iterable[SourceSeries], tolerance: float = DEFAULT_TOLERANCE) -> Comparison:
    """Per series AsisTrader stores, the days both store whose raw close
    (FX Rate for a currency) differs by more than `tolerance` (relative).
    Reads both databases, one series at a time; writes nothing."""
    engine = source_engine(source_url)
    out: list[SeriesComparison] = []
    try:
        with engine.connect() as src, _readonly(db.engine()) as tb:
            for s in sources:
                if s.earliest is None:
                    continue
                theirs = source_closes(src, s)
                ours = _tickbase_closes(tb, s.kind, s.key)
                tb.rollback()
                out.append(compare_series(s.kind, s.key, theirs, ours, tolerance))
    finally:
        engine.dispose()
    return Comparison(tolerance=tolerance, series=out)


def format_comparison(result: Comparison, worst: int = DEFAULT_WORST) -> list[str]:
    kinds: dict[str, int] = defaultdict(int)
    for s in result.series:
        kinds[s.kind] += 1
    differing = [s for s in result.series if s.differences]
    missing = [s for s in result.series if s.compared == 0]
    lines = [
        f"Compared {len(result.series)} series ("
        + ", ".join(f"{n} {k}" for k, n in sorted(kinds.items()))
        + f") at a relative tolerance of {result.tolerance:g}:",
        f"  {len(differing)} series differ, on {len(result.differences)} days in all; "
        f"{sum(s.compared for s in result.series)} days compared.",
    ]
    if missing:
        lines += ["", f"Nothing to compare (not in Tickbase yet?) ({len(missing)}):"]
        lines += [f"  {s.kind} {s.key}" for s in missing]
    lines += ["", "Series that differ (days differing / days compared; days only in AsisTrader, only in Tickbase):"]
    lines += [
        f"  {s.kind:<10} {s.key:<16} {len(s.differences):>5} / {s.compared:<6} ({s.only_asistrader}, {s.only_tickbase})"
        for s in sorted(differing, key=lambda s: len(s.differences), reverse=True)
    ] or ["  none"]
    lines += ["", f"Worst {worst} differences:"]
    lines += [
        f"  {d.kind:<10} {d.key:<16} {d.date}  AsisTrader {d.asistrader:<14g} Tickbase {d.tickbase:<14g} {d.relative:+.4%}"
        for d in result.worst(worst)
    ] or ["  none"]
    return lines


# --- CLI --------------------------------------------------------------------


def _parser() -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument(
        "--source-url",
        default=os.environ.get(SOURCE_URL_ENV),
        help=f"AsisTrader's database (postgresql://user:pass@host:port/db); default ${SOURCE_URL_ENV}",
    )
    parser = argparse.ArgumentParser(
        prog="python -m tickbase.seed",
        description="Seed Tickbase by tracking what AsisTrader stores (its history is re-downloaded, not copied).",
    )
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("plan", parents=[common], help="What would be tracked, from when (reads only)")
    sub.add_parser("run", parents=[common], help="Track everything; loads run as background jobs")
    sub.add_parser("report", parents=[common], help="Each series' status once the jobs finish (reads only)")
    cmp = sub.add_parser("compare", parents=[common], help="Days whose closes differ from AsisTrader's (reads only)")
    cmp.add_argument("--tolerance", type=float, default=DEFAULT_TOLERANCE, help="Relative (default %(default)g)")
    cmp.add_argument("--worst", type=int, default=DEFAULT_WORST, help="Worst differences listed (default %(default)s)")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    if not args.source_url:
        print(f"error: pass --source-url or set {SOURCE_URL_ENV}", file=sys.stderr)
        return 2
    plan = load_plan(args.source_url)
    if args.command == "plan":
        lines = format_plan(plan, tickbase_actions(plan))
    elif args.command == "run":
        lines = format_run(asyncio.run(run(plan)))
    elif args.command == "report":
        lines = format_report(asyncio.run(report(plan)))
    else:
        lines = format_comparison(compare(args.source_url, plan.sources, args.tolerance), args.worst)
    print("\n".join(lines))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
