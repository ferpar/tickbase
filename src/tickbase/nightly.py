"""The Nightly Run: Tracked Instruments stay fresh without any App visiting.

Around 05:00 UTC from Tuesday to Saturday (`NIGHTLY_CRON`), the
`nightly_sync` periodic task (`tickbase.tasks`) starts a run: it records the
run, picks the Tracked Instruments that are due, and queues one
`sync_instrument` job per Symbol with the per-Symbol queueing lock, so a
Symbol already waiting in the queue (from `track`, or an earlier run) is not
queued twice. Each job is the ordinary per-Symbol sync (`tickbase.sync`): it
works out its own gaps from what is stored, so it fills the forward gap up to
the last finished session, then deepens the series by at most one window
towards the History Floor, finishes a first load that never completed, and is
harmless when it runs twice or dies halfway (ADR 0001).

Why 05:00 UTC, Tuesday to Saturday: a bar is stored only once its date is
before today in UTC (`finished_bars`), so from 00:00 UTC every exchange's
previous weekday session is finished and storable. But Yahoo adds a session's
daily bar to its history some hours after the close: at 01:00 UTC (20:00 in
New York) it still answered some Symbols (^GSPC, ^TWII, a few OTC stocks)
with the previous day's bar, so that run stored nothing new for them and they
stayed a day behind. By the next morning Yahoo had them; 05:00 UTC (midnight
in New York) leaves hours of margin after the US close. Tuesday's run brings in
Monday's session, ..., Saturday's run Friday's. Sunday and Monday would find
nothing new.

Which Instruments are due: every one, except Stale ones (no new Daily Bars
for about 10 trading days, `tracking.is_stale`), which are queued only when
no run has queued them for `STALE_CHECK_INTERVAL_DAYS`. A Stale Instrument's
history is never deleted; once it gets new bars it is no longer Stale and is
queued every night again. An Instrument whose first load hasn't finished is
always due.

Tracked currencies are synced the same way: one `sync_currency` job per
tracked currency (per-currency queueing lock), every night (a currency is
never Stale), filling its FX Rates' gap up to the last finished session.

The run and each job's outcome are stored (`nightly_runs`,
`nightly_run_symbols`, with `kind` telling Instrument and currency jobs
apart) for `/v1/status` and for the weekly check of Stale Instruments. Each job records its outcome when it ends: what
`sync.sync_instrument` returned, or `failed` once its retries are spent. The
next run queues a failed Symbol again: the nightly re-queue is the final
safety net behind the retries and the stalled-job task.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta

import sqlalchemy as sa
from sqlalchemy import Connection
from sqlalchemy.dialects.postgresql import insert as pg_insert

from tickbase import db, fx, tracking
from tickbase.schema import (
    daily_bars,
    nightly_run_symbols,
    nightly_runs,
    tracked_currencies,
    tracked_instruments,
)

# Minute, hour, day of month, month, day of week (UTC): 05:00, Tuesday to Saturday.
NIGHTLY_CRON = "0 5 * * 2-6"

# A Stale Instrument is checked about weekly instead of nightly.
STALE_CHECK_INTERVAL_DAYS = 7

# Runs (and their per-Symbol outcomes) older than this are deleted when a new
# run starts. Must stay above STALE_CHECK_INTERVAL_DAYS: the weekly check
# reads when a run last queued each Symbol.
RUN_RETENTION_DAYS = 60

# Outcomes a job records; `queued` until it ends.
SUCCEEDED = ("ready", "not_found", "untracked")
FAILED = "failed"
QUEUED = "queued"

# What a job synced (`nightly_run_symbols.kind`).
INSTRUMENT = "instrument"
CURRENCY = "currency"


@dataclass(frozen=True)
class TrackedState:
    """What the run needs to know about one Tracked Instrument."""

    symbol: str
    since: date
    loaded_since: date | None
    # The latest stored Daily Bar, if any.
    latest: date | None
    # The date of the last run that queued it, if any is kept.
    last_queued_on: date | None


def is_stale(state: TrackedState, today: date) -> bool:
    """Stale: loaded, but no new Daily Bars for about 10 trading days. An
    Instrument whose first load hasn't finished is pending, not Stale."""
    return state.loaded_since is not None and tracking.is_stale(state.latest, state.loaded_since, today)


def is_due(state: TrackedState, today: date) -> bool:
    """Whether tonight's run queues this Instrument: always, unless it is
    Stale and a run queued it less than `STALE_CHECK_INTERVAL_DAYS` ago."""
    if not is_stale(state, today):
        return True
    return state.last_queued_on is None or (today - state.last_queued_on).days >= STALE_CHECK_INTERVAL_DAYS


def tracked_states(conn: Connection) -> list[TrackedState]:
    t = tracked_instruments
    latest = (
        sa.select(sa.func.max(daily_bars.c.date))
        .where(daily_bars.c.symbol == t.c.symbol)
        .scalar_subquery()
    )
    last_queued_on = (
        sa.select(sa.func.max(nightly_runs.c.run_date))
        .select_from(nightly_run_symbols.join(nightly_runs))
        .where(nightly_run_symbols.c.kind == INSTRUMENT, nightly_run_symbols.c.symbol == t.c.symbol)
        .scalar_subquery()
    )
    rows = conn.execute(
        sa.select(t.c.symbol, t.c.since, t.c.loaded_since, latest.label("latest"), last_queued_on.label("last_queued_on"))
        .order_by(t.c.symbol)
    )
    return [
        TrackedState(
            symbol=row.symbol,
            since=row.since,
            loaded_since=row.loaded_since,
            latest=row.latest,
            last_queued_on=row.last_queued_on,
        )
        for row in rows
    ]


@dataclass(frozen=True)
class RunPlan:
    run_id: int
    # Symbols to queue, in order.
    due: list[str]
    stale_skipped: int
    # Tracked currencies to queue (all of them), in order.
    currencies: list[str]


def start_run(today: date) -> RunPlan:
    """Record a new run (deleting expired ones) and pick the due Symbols."""
    with db.engine().begin() as conn:
        conn.execute(sa.delete(nightly_runs).where(nightly_runs.c.run_date < today - timedelta(days=RUN_RETENTION_DAYS)))
        states = tracked_states(conn)
        due = [s.symbol for s in states if is_due(s, today)]
        currencies = fx.tracked(conn)
        run_id = conn.execute(
            sa.insert(nightly_runs)
            .values(run_date=today, stale_skipped=len(states) - len(due))
            .returning(nightly_runs.c.id)
        ).scalar_one()
    return RunPlan(run_id=run_id, due=due, stale_skipped=len(states) - len(due), currencies=currencies)


def record_queued(
    run_id: int, queued: Sequence[str], already_queued: int, currencies: Sequence[str] = ()
) -> None:
    """Note the jobs the run queued (Symbols, and `currencies`), and how many
    were already waiting. A job that already ended keeps the outcome it
    recorded."""
    rows = [{"run_id": run_id, "kind": INSTRUMENT, "symbol": s, "outcome": QUEUED} for s in sorted(queued)]
    rows += [{"run_id": run_id, "kind": CURRENCY, "symbol": c, "outcome": QUEUED} for c in sorted(currencies)]
    with db.engine().begin() as conn:
        if rows:
            conn.execute(
                pg_insert(nightly_run_symbols)
                .values(rows)
                .on_conflict_do_nothing(
                    index_elements=[nightly_run_symbols.c.run_id, nightly_run_symbols.c.kind, nightly_run_symbols.c.symbol]
                )
            )
        conn.execute(
            sa.update(nightly_runs).where(nightly_runs.c.id == run_id).values(already_queued=already_queued)
        )


def record_outcome(run_id: int, symbol: str, outcome: str, error: str | None = None, kind: str = INSTRUMENT) -> None:
    """A job of the run ended (`symbol` is the currency for a currency job).
    Overwrites, so a job that runs again (re-queued after a crash) just
    records its outcome again."""
    stmt = pg_insert(nightly_run_symbols).values(
        run_id=run_id, kind=kind, symbol=symbol, outcome=outcome, error=error, finished_at=sa.func.now()
    )
    with db.engine().begin() as conn:
        conn.execute(
            stmt.on_conflict_do_update(
                index_elements=[nightly_run_symbols.c.run_id, nightly_run_symbols.c.kind, nightly_run_symbols.c.symbol],
                set_={"outcome": stmt.excluded.outcome, "error": stmt.excluded.error, "finished_at": stmt.excluded.finished_at},
            )
        )


# --- reporting (/v1/status) -------------------------------------------------


@dataclass(frozen=True)
class RunReport:
    started_at: datetime
    # When its last job ended; None while any is still queued or retrying.
    finished_at: datetime | None
    queued: int
    succeeded: int
    failed: int
    pending: int
    already_queued: int
    stale_skipped: int


@dataclass(frozen=True)
class FailedSymbol:
    symbol: str
    error: str | None
    failed_at: datetime | None


@dataclass(frozen=True)
class NightlyReport:
    last_run: RunReport | None
    # Tracked Symbols whose latest nightly job ended failed.
    failed: list[FailedSymbol]
    # Stale Instruments, by Symbol.
    stale: list[str]
    # Tracked currencies whose latest nightly job ended failed (`symbol` is
    # the currency).
    failed_currencies: list[FailedSymbol]


def _last_run(conn: Connection) -> RunReport | None:
    run = conn.execute(sa.select(nightly_runs).order_by(nightly_runs.c.id.desc()).limit(1)).first()
    if run is None:
        return None
    s = nightly_run_symbols
    rows = conn.execute(
        sa.select(s.c.outcome, sa.func.count(), sa.func.max(s.c.finished_at))
        .where(s.c.run_id == run.id)
        .group_by(s.c.outcome)
    ).all()
    counts = {outcome: n for outcome, n, _ in rows}
    pending = counts.get(QUEUED, 0)
    last_end = max((end for _, _, end in rows if end is not None), default=None)
    return RunReport(
        started_at=run.started_at,
        finished_at=None if pending else (last_end or run.started_at),
        queued=sum(counts.values()),
        succeeded=sum(counts.get(o, 0) for o in SUCCEEDED),
        failed=counts.get(FAILED, 0),
        pending=pending,
        already_queued=run.already_queued,
        stale_skipped=run.stale_skipped,
    )


def _failed(conn: Connection, kind: str, tracked_table: sa.Table, key: str) -> list[FailedSymbol]:
    s = nightly_run_symbols
    latest = (
        sa.select(s.c.symbol, s.c.outcome, s.c.error, s.c.finished_at)
        .join(tracked_table, tracked_table.c[key] == s.c.symbol)
        .where(s.c.kind == kind, s.c.outcome != QUEUED)
        .distinct(s.c.symbol)
        .order_by(s.c.symbol, s.c.run_id.desc())
    )
    return [
        FailedSymbol(symbol=row.symbol, error=row.error, failed_at=row.finished_at)
        for row in conn.execute(latest)
        if row.outcome == FAILED
    ]


def report(today: date) -> NightlyReport:
    with db.engine().connect() as conn:
        return NightlyReport(
            last_run=_last_run(conn),
            failed=_failed(conn, INSTRUMENT, tracked_instruments, "symbol"),
            stale=[s.symbol for s in tracked_states(conn) if is_stale(s, today)],
            failed_currencies=_failed(conn, CURRENCY, tracked_currencies, "currency"),
        )
