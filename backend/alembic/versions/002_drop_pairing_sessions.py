"""Drop unused iPhone pairing table

Revision ID: 002
Revises: 001
Create Date: 2026-12-25
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "002"
down_revision: Union[str, None] = "001"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if "pairing_sessions" in inspector.get_table_names():
        op.drop_table("pairing_sessions")


def downgrade() -> None:
    import sqlalchemy as sa

    op.create_table(
        "pairing_sessions",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column(
            "procedure_session_id",
            sa.Integer(),
            sa.ForeignKey("procedure_sessions.id"),
            nullable=False,
        ),
        sa.Column("token_hash", sa.String(128), nullable=False, unique=True),
        sa.Column("controller_id", sa.String(64), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("expires_at", sa.DateTime(), nullable=False),
        sa.Column("claimed_at", sa.DateTime(), nullable=True),
        sa.Column("revoked", sa.Boolean(), nullable=False),
        sa.Column("last_command_id", sa.String(64), nullable=True),
    )
