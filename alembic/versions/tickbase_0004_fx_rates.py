"""FX Rates, currency loads and per-currency nightly outcomes (tickbase#4).

See `tickbase/schema.py` for what each table and column means.

Data: `tracked_currencies` now holds only currencies with a pair of their
own, so sub-units recorded before are folded into their parent (keeping the
earliest `since`) and USD is dropped. Currencies of the Instruments tracked
before this revision are tracked from their Instruments' `since`, as `track`
now does automatically.

Revision ID: tickbase_0004
Revises: tickbase_0003
Create Date: 2026-12-15

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'tickbase_0004'
down_revision: Union[str, None] = 'tickbase_0003'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

# A copy of tickbase.fx.SUBUNIT_CURRENCIES as of this revision.
SUBUNITS = {"GBp": "GBP", "GBX": "GBP", "ZAc": "ZAR", "ILA": "ILS"}

# The canonical currency of `currency` (a SQL expression).
_CANONICAL = "CASE {col} " + " ".join(f"WHEN '{k}' THEN '{v}'" for k, v in SUBUNITS.items()) + " ELSE {col} END"


def upgrade() -> None:
    op.create_table('fx_rates',
    sa.Column('currency', sa.String(length=8), nullable=False),
    sa.Column('date', sa.Date(), nullable=False),
    sa.Column('rate', sa.Double(), nullable=False),
    sa.PrimaryKeyConstraint('currency', 'date')
    )
    op.add_column('tracked_currencies', sa.Column('loaded_since', sa.Date(), nullable=True))
    op.add_column('nightly_run_symbols', sa.Column('kind', sa.String(length=16), server_default='instrument', nullable=False))
    op.drop_constraint('nightly_run_symbols_pkey', 'nightly_run_symbols', type_='primary')
    op.create_primary_key('nightly_run_symbols_pkey', 'nightly_run_symbols', ['run_id', 'kind', 'symbol'])

    canonical = _CANONICAL.format(col="currency")
    op.execute(
        f"""
        INSERT INTO tracked_currencies (currency, since)
        SELECT {canonical}, since FROM tracked_currencies WHERE currency IN ({", ".join(f"'{k}'" for k in SUBUNITS)})
        ON CONFLICT (currency) DO UPDATE SET since = LEAST(tracked_currencies.since, EXCLUDED.since)
        """
    )
    op.execute(
        f"DELETE FROM tracked_currencies WHERE currency = 'USD' OR currency IN ({', '.join(repr(k) for k in SUBUNITS)})"
    )
    instrument_currency = _CANONICAL.format(col="i.currency")
    op.execute(
        f"""
        INSERT INTO tracked_currencies (currency, since)
        SELECT {instrument_currency}, min(t.since)
        FROM tracked_instruments t JOIN instruments i ON i.symbol = t.symbol
        WHERE i.currency ~ '^[A-Za-z]{{3}}$' AND {instrument_currency} <> 'USD'
        GROUP BY 1
        ON CONFLICT (currency) DO UPDATE SET since = LEAST(tracked_currencies.since, EXCLUDED.since)
        """
    )


def downgrade() -> None:
    op.execute("DELETE FROM nightly_run_symbols WHERE kind <> 'instrument'")
    op.drop_constraint('nightly_run_symbols_pkey', 'nightly_run_symbols', type_='primary')
    op.create_primary_key('nightly_run_symbols_pkey', 'nightly_run_symbols', ['run_id', 'symbol'])
    op.drop_column('nightly_run_symbols', 'kind')
    op.drop_column('tracked_currencies', 'loaded_since')
    op.drop_table('fx_rates')
