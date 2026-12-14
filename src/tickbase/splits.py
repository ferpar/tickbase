"""Reading Splits. Splits are stored from every bar fetch (`tickbase.sync`),
so a Tracked Instrument's Splits cover its stored range. Like `bars`, this
reads only what is stored and never calls the provider."""

from __future__ import annotations

from dataclasses import dataclass, field

import sqlalchemy as sa

from tickbase import bars, db
from tickbase.schema import splits
from tickbase.yahoo import Split


@dataclass
class SymbolSplits:
    # The same statuses as `bars/query`.
    status: bars.Status
    splits: list[Split] = field(default_factory=list)


def query(symbols: list[str]) -> dict[str, SymbolSplits]:
    """Each Symbol's (already normalized) stored Splits, oldest first."""
    with db.engine().connect() as conn:
        status = bars.statuses(conn, symbols)
        known = [s for s in symbols if status[s] != "untracked"]
        rows = []
        if known:
            rows = conn.execute(
                sa.select(splits.c.symbol, splits.c.date, splits.c.ratio)
                .where(splits.c.symbol.in_(known))
                .order_by(splits.c.symbol, splits.c.date)
            ).all()
    out = {symbol: SymbolSplits(status=status[symbol]) for symbol in symbols}
    for row in rows:
        out[row.symbol].splits.append(Split(date=row.date, ratio=row.ratio))
    return out
