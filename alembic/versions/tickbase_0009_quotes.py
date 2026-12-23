"""Stored Quotes (tickbase#31, ADR 0003).

See `tickbase/schema.py` and `tickbase/quotes.py`: the latest Quote of each
Symbol Tickbase refreshed (every Tracked Instrument hourly on weekdays, any
other Symbol on demand), which `/v1/quotes` serves.

Revision ID: tickbase_0009
Revises: tickbase_0008
Create Date: 2026-12-23

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'tickbase_0009'
down_revision: Union[str, None] = 'tickbase_0008'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        'quotes',
        sa.Column('symbol', sa.String(length=32), nullable=False),
        sa.Column('price', sa.Double(), nullable=True),
        sa.Column('currency', sa.String(length=8), nullable=True),
        sa.Column('as_of', sa.DateTime(timezone=True), nullable=True),
        sa.Column('checked_at', sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint('symbol'),
    )


def downgrade() -> None:
    op.drop_table('quotes')
