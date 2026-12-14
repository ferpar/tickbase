"""Instruments, Daily Bars and tracking (tickbase#2).

See `tickbase/schema.py` for what each table and column means.

Revision ID: tickbase_0001
Revises: tickbase_0000
Create Date: 2026-12-14

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'tickbase_0001'
down_revision: Union[str, None] = 'tickbase_0000'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table('instruments',
    sa.Column('symbol', sa.String(length=32), nullable=False),
    sa.Column('name', sa.Text(), nullable=True),
    sa.Column('currency', sa.String(length=8), nullable=True),
    sa.Column('instrument_type', sa.String(length=32), nullable=True),
    sa.Column('listing_country', sa.String(length=2), nullable=True),
    sa.Column('price_hint', sa.Integer(), nullable=True),
    sa.Column('facts_updated_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.PrimaryKeyConstraint('symbol')
    )
    op.create_table('tracked_currencies',
    sa.Column('currency', sa.String(length=8), nullable=False),
    sa.Column('since', sa.Date(), nullable=False),
    sa.Column('tracked_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.PrimaryKeyConstraint('currency')
    )
    op.create_table('tracked_instruments',
    sa.Column('symbol', sa.String(length=32), nullable=False),
    sa.Column('since', sa.Date(), nullable=False),
    sa.Column('loaded_since', sa.Date(), nullable=True),
    sa.Column('tracked_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.PrimaryKeyConstraint('symbol')
    )
    op.create_table('daily_bars',
    sa.Column('symbol', sa.String(length=32), nullable=False),
    sa.Column('date', sa.Date(), nullable=False),
    sa.Column('open', sa.Double(), nullable=True),
    sa.Column('high', sa.Double(), nullable=True),
    sa.Column('low', sa.Double(), nullable=True),
    sa.Column('close', sa.Double(), nullable=True),
    sa.Column('adj_close', sa.Double(), nullable=True),
    sa.Column('volume', sa.BigInteger(), nullable=True),
    sa.ForeignKeyConstraint(['symbol'], ['instruments.symbol'], ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('symbol', 'date')
    )


def downgrade() -> None:
    op.drop_table('daily_bars')
    op.drop_table('tracked_instruments')
    op.drop_table('tracked_currencies')
    op.drop_table('instruments')
