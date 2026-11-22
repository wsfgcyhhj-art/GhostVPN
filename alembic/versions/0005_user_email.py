"""Add email column to users table for Platega payment receipts

Revision ID: 0005_user_email
Revises: 0004_admin_username_grants
Create Date: 2026-11-22 18:24:00.000000
"""
from __future__ import annotations

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "0005_user_email"
down_revision: Union[str, None] = "0004_admin_username_grants"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    cols = {c["name"] for c in inspector.get_columns("users")}
    if "email" not in cols:
        op.add_column("users", sa.Column("email", sa.String(length=256), nullable=True))


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    cols = {c["name"] for c in inspector.get_columns("users")}
    if "email" in cols:
        op.drop_column("users", "email")
