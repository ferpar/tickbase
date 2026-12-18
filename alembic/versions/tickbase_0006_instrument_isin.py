"""The ISIN found in the official listing files, on Instruments (tickbase#17).

See `tickbase/schema.py`. Filled on demand by `python -m tickbase.facts
isins`; an ISIN Override (`isin_override`) still wins when served.

Revision ID: tickbase_0006
Revises: tickbase_0005
Create Date: 2026-12-18

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'tickbase_0006'
down_revision: Union[str, None] = 'tickbase_0005'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column('instruments', sa.Column('isin', sa.String(length=12), nullable=True))


def downgrade() -> None:
    op.drop_column('instruments', 'isin')
