"""Yahoo's throttle state (tickbase#27).

See `tickbase/schema.py` and `tickbase/throttle.py`: one row per provider,
shared by the worker and the api, saying whether Tickbase is backing off
because the provider throttled it, and until when.

Revision ID: tickbase_0008
Revises: tickbase_0007
Create Date: 2026-12-19

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'tickbase_0008'
down_revision: Union[str, None] = 'tickbase_0007'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        'provider_throttle',
        sa.Column('provider', sa.String(length=16), nullable=False),
        sa.Column('throttles', sa.Integer(), server_default='0', nullable=False),
        sa.Column('paused_until', sa.DateTime(timezone=True), nullable=True),
        sa.Column('first_throttled_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('last_throttled_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('last_error', sa.Text(), nullable=True),
        sa.PrimaryKeyConstraint('provider'),
    )


def downgrade() -> None:
    op.drop_table('provider_throttle')
