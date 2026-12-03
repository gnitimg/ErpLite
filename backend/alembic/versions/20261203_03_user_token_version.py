"""add token_version to users for immediate token revocation on password change

Revision ID: 20261203_03
Revises: 20261203_02
"""
from alembic import op
import sqlalchemy as sa


revision = "20261203_03"
down_revision = "20261203_02"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    user_cols = {col["name"] for col in inspector.get_columns("users")}
    if "token_version" not in user_cols:
        op.add_column(
            "users",
            sa.Column("token_version", sa.Integer(), server_default="0", nullable=False),
        )


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    user_cols = {col["name"] for col in inspector.get_columns("users")}
    if "token_version" in user_cols:
        op.drop_column("users", "token_version")
