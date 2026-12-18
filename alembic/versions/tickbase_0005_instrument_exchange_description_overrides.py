"""Exchange, description and operator Overrides on Instruments (tickbase#16).

See `tickbase/schema.py` for what each column means. Instruments stored
before this revision get their exchange and description on their next facts
refresh (`python -m tickbase.facts refresh`).

Revision ID: tickbase_0005
Revises: tickbase_0004
Create Date: 2026-12-18

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'tickbase_0005'
down_revision: Union[str, None] = 'tickbase_0004'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column('instruments', sa.Column('exchange', sa.String(length=16), nullable=True))
    op.add_column('instruments', sa.Column('description', sa.Text(), nullable=True))
    op.add_column('instruments', sa.Column('isin_override', sa.String(length=12), nullable=True))
    op.add_column('instruments', sa.Column('tradingview_code_override', sa.String(length=64), nullable=True))
    op.add_column('instruments', sa.Column('description_override', sa.Text(), nullable=True))


def downgrade() -> None:
    op.drop_column('instruments', 'description_override')
    op.drop_column('instruments', 'tradingview_code_override')
    op.drop_column('instruments', 'isin_override')
    op.drop_column('instruments', 'description')
    op.drop_column('instruments', 'exchange')
