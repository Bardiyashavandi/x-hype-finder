"""add draft_failure_reason to themes

Revision ID: f23e6e63eea3
Revises: 61e4315bcfe3
Create Date: 2026-08-26 14:05:37.986056

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'f23e6e63eea3'
down_revision: Union[str, Sequence[str], None] = '61e4315bcfe3'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema.

    Adds `draft_failure_reason` so a Theme whose Draft Post generation
    failed (DraftPostError caught in src/pipeline/orchestrator.py's
    `_create_draft_post`) is auditable after the fact — the exception
    message, not just a missing DraftPost row — instead of only ever
    existing in that run's stderr log (src/models/theme.py). Nullable, no
    backfill: every existing `themes` row simply gets `NULL`, same as a
    Theme whose draft succeeded.
    """
    with op.batch_alter_table("themes") as batch_op:
        batch_op.add_column(sa.Column("draft_failure_reason", sa.String(length=500), nullable=True))


def downgrade() -> None:
    """Downgrade schema."""
    with op.batch_alter_table("themes") as batch_op:
        batch_op.drop_column("draft_failure_reason")
