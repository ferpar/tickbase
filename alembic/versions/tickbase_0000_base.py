"""Root of Tickbase's own revision branch.

Empty on purpose: it gives Tickbase's revisions a branch of their own
(label "tickbase"), separate from procrastinate's (label "procrastinate").
Add new revisions on top of it with:

    alembic revision --head=tickbase@head -m "..."

Revision ID: tickbase_0000
Revises:
Create Date: 2026-12-14
"""

from typing import Sequence, Union

revision: str = "tickbase_0000"
down_revision: Union[str, None] = None
branch_labels: Union[str, Sequence[str], None] = ("tickbase",)
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass
