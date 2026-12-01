"""add management guidance and transcript excerpts to quarterly_financials

Revision ID: 04ce7a6b3d14
Revises: 8b2d4f6a1c93
Create Date: 2026-10-03 23:26:03.588109

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = '04ce7a6b3d14'
down_revision: Union[str, Sequence[str], None] = '8b2d4f6a1c93'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _existing_columns(table: str) -> set[str]:
    bind = op.get_bind()
    return {column["name"] for column in sa.inspect(bind).get_columns(table)}


def upgrade() -> None:
    """Upgrade schema.

    The committed seed is stamped at the previous revision but was built
    with create_all / ensure_schema, so these four columns are already
    present. Adding them again raises "duplicate column name". A database
    created only through Alembic does not have them yet and still receives
    the ADD COLUMN.
    """
    existing = _existing_columns('quarterly_financials')
    columns = (
        ('management_guidance', sa.Text()),
        ('management_guidance_source', sa.String(length=64)),
        ('transcript_excerpts', sa.Text()),
        ('transcript_source', sa.String(length=64)),
    )
    for name, type_ in columns:
        if name not in existing:
            op.add_column(
                'quarterly_financials',
                sa.Column(name, type_, nullable=True),
            )


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_column('quarterly_financials', 'transcript_source')
    op.drop_column('quarterly_financials', 'transcript_excerpts')
    op.drop_column('quarterly_financials', 'management_guidance_source')
    op.drop_column('quarterly_financials', 'management_guidance')
