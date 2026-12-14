"""Nightly Runs and their per-Symbol outcomes (tickbase#3).

See `tickbase/schema.py` for what each table and column means.

Revision ID: tickbase_0002
Revises: tickbase_0001
Create Date: 2026-12-14

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'tickbase_0002'
down_revision: Union[str, None] = 'tickbase_0001'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table('nightly_runs',
    sa.Column('id', sa.Integer(), sa.Identity(always=False), nullable=False),
    sa.Column('run_date', sa.Date(), nullable=False),
    sa.Column('started_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.Column('already_queued', sa.Integer(), server_default='0', nullable=False),
    sa.Column('stale_skipped', sa.Integer(), server_default='0', nullable=False),
    sa.PrimaryKeyConstraint('id')
    )
    op.create_table('nightly_run_symbols',
    sa.Column('run_id', sa.Integer(), nullable=False),
    sa.Column('symbol', sa.String(length=32), nullable=False),
    sa.Column('outcome', sa.String(length=16), server_default='queued', nullable=False),
    sa.Column('error', sa.Text(), nullable=True),
    sa.Column('finished_at', sa.DateTime(timezone=True), nullable=True),
    sa.ForeignKeyConstraint(['run_id'], ['nightly_runs.id'], ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('run_id', 'symbol')
    )
    op.create_index('ix_nightly_run_symbols_symbol', 'nightly_run_symbols', ['symbol'], unique=False)


def downgrade() -> None:
    op.drop_index('ix_nightly_run_symbols_symbol', table_name='nightly_run_symbols')
    op.drop_table('nightly_run_symbols')
    op.drop_table('nightly_runs')
