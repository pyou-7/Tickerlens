"""add disclosure_checked_at to quarterly_financials

Revision ID: b6e2c84a1f09
Revises: 04ce7a6b3d14
Create Date: 2026-12-02 05:40:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'b6e2c84a1f09'
down_revision: Union[str, Sequence[str], None] = '04ce7a6b3d14'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _existing_columns(table: str) -> set[str]:
    bind = op.get_bind()
    return {column["name"] for column in sa.inspect(bind).get_columns(table)}


def upgrade() -> None:
    """Upgrade schema.

    Nullable add. A database that already has the column — the committed
    seed after this revision, or any file ``ensure_schema()`` altered
    before Alembic ran — is left untouched so ``upgrade head`` does not
    raise "duplicate column name" and does not rewrite stored rows.
    """
    if 'disclosure_checked_at' not in _existing_columns('quarterly_financials'):
        op.add_column(
            'quarterly_financials',
            sa.Column('disclosure_checked_at', sa.DateTime(), nullable=True),
        )


def downgrade() -> None:
    """Downgrade schema."""
    if 'disclosure_checked_at' in _existing_columns('quarterly_financials'):
        op.drop_column('quarterly_financials', 'disclosure_checked_at')
