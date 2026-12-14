"""Splits (tickbase#4).

See `tickbase/schema.py` for what each table and column means.

Revision ID: tickbase_0003
Revises: tickbase_0002
Create Date: 2026-12-15

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'tickbase_0003'
down_revision: Union[str, None] = 'tickbase_0002'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table('splits',
    sa.Column('symbol', sa.String(length=32), nullable=False),
    sa.Column('date', sa.Date(), nullable=False),
    sa.Column('ratio', sa.Double(), nullable=False),
    sa.ForeignKeyConstraint(['symbol'], ['instruments.symbol'], ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('symbol', 'date')
    )


def downgrade() -> None:
    op.drop_table('splits')
