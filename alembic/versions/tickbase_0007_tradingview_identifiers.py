"""TradingView-fetched identifiers on Instruments (tickbase#24).

See `tickbase/schema.py`. The TradingView Code and ISIN come from
TradingView's symbol search (`tickbase.tradingview_search`), filled nightly by
`tickbase.tasks.nightly_identifiers` or on demand by `python -m tickbase.facts
tv`. Each wins over the derived Code and the official ISIN when served; a
manual Override still wins (ADR 0002 as amended).

Revision ID: tickbase_0007
Revises: tickbase_0006
Create Date: 2026-12-18

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'tickbase_0007'
down_revision: Union[str, None] = 'tickbase_0006'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column('instruments', sa.Column('tv_code', sa.String(length=64), nullable=True))
    op.add_column('instruments', sa.Column('tv_isin', sa.String(length=12), nullable=True))
    op.add_column('instruments', sa.Column('tv_updated_at', sa.DateTime(timezone=True), nullable=True))


def downgrade() -> None:
    op.drop_column('instruments', 'tv_updated_at')
    op.drop_column('instruments', 'tv_isin')
    op.drop_column('instruments', 'tv_code')