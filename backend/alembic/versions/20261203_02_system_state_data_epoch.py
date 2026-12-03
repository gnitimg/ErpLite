"""system state table for data epoch (rollback-safe realtime notifications)

Revision ID: 20261203_02
Revises: 20261203_01
"""
from alembic import op
import sqlalchemy as sa


revision = "20261203_02"
down_revision = "20261203_01"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if "system_state" not in set(inspector.get_table_names()):
        op.create_table(
            "system_state",
            sa.Column("key", sa.String(60), primary_key=True),
            sa.Column("int_value", sa.Integer(), server_default="0", nullable=False),
            sa.Column("updated_at", sa.DateTime(), server_default=sa.func.now()),
        )


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if "system_state" in set(inspector.get_table_names()):
        op.drop_table("system_state")
