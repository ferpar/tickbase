"""The History Floor's one-off move (tickbase#28).

    python -m tickbase.history_floor [--dry-run]

Moves every Tracked Instrument's `since` back to the History Floor
(`HISTORY_FLOOR`, 2000-01-01), for those tracked before the floor existed
(`tracking.lower_to_floor`). It fetches nothing: from the next Nightly Run on,
each Instrument's job fills the forward gap and then fetches one 5-year window
backward, newest first, until it reaches the floor or the start of the
provider's history (`tickbase.sync`). Idempotent: a second run moves nothing.
`--dry-run` counts what it would move and changes nothing.

Each run (but a dry one) also prints how many Tracked Instruments are still being deepened
(`loaded_since` later than `since`), to follow the backfill night by night.
"""

from __future__ import annotations

import argparse
import sys
from collections.abc import Sequence

import sqlalchemy as sa

from tickbase import db, tracking
from tickbase.schema import tracked_instruments


def deepening() -> int:
    """Tracked Instruments whose stored history doesn't reach their `since`
    yet (never loaded, or loaded from a later date)."""
    t = tracked_instruments
    with db.engine().connect() as conn:
        return conn.execute(
            sa.select(sa.func.count()).where(sa.or_(t.c.loaded_since.is_(None), t.c.loaded_since > t.c.since))
        ).scalar_one()


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m tickbase.history_floor",
        description="Move every Tracked Instrument's start date back to the History Floor (fetches nothing).",
    )
    parser.add_argument("--dry-run", action="store_true", help="Count what would move; change nothing")
    args = parser.parse_args(argv)

    floor = tracking.history_floor()
    moved, already = tracking.lower_to_floor(dry_run=args.dry_run)
    verb = "would move" if args.dry_run else "moved"
    print(f"History Floor {floor}: {verb} {moved} Tracked Instruments back to it; {already} already from it or earlier.")
    if not args.dry_run:
        print(f"Still to backfill (the Nightly Run fetches one 5-year window of each a night): {deepening()}.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
