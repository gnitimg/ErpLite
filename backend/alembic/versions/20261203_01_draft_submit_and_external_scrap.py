"""draft submit undo and external processing scrap

Revision ID: 20261203_01
Revises: 20260829_02
"""
from alembic import op
import sqlalchemy as sa


revision = "20261203_01"
down_revision = "20260829_02"
branch_labels = None
depends_on = None


def _columns(inspector, table_name: str) -> set[str]:
    return {col["name"] for col in inspector.get_columns(table_name)}


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    tables = set(inspector.get_table_names())

    if "entry_drafts" not in tables:
        op.create_table(
            "entry_drafts",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("entry_type", sa.String(40), server_default=""),
            sa.Column("status", sa.String(20), server_default="DRAFT"),
            sa.Column("title", sa.String(255), server_default=""),
            sa.Column("payload_json", sa.Text(), nullable=False),
            sa.Column("target_entity_type", sa.String(40), server_default=""),
            sa.Column("target_entity_id", sa.Integer(), nullable=True),
            sa.Column("undo_snapshot_json", sa.Text(), nullable=True),
            sa.Column("created_by_user_id", sa.Integer(), server_default="0"),
            sa.Column("created_by_username", sa.String(120), server_default=""),
            sa.Column("submitted_by_user_id", sa.Integer(), nullable=True),
            sa.Column("submitted_at", sa.DateTime(), nullable=True),
            sa.Column("created_at", sa.DateTime(), server_default=sa.func.now()),
            sa.Column("updated_at", sa.DateTime(), server_default=sa.func.now()),
        )
        op.create_index("ix_entry_drafts_entry_type", "entry_drafts", ["entry_type"])
        op.create_index("ix_entry_drafts_status", "entry_drafts", ["status"])
        op.create_index("ix_entry_drafts_created_by_user_id", "entry_drafts", ["created_by_user_id"])
        op.create_index("ix_entry_drafts_submitted_by_user_id", "entry_drafts", ["submitted_by_user_id"])
        op.create_index("ix_entry_drafts_submitted_at", "entry_drafts", ["submitted_at"])

    ep_cols = _columns(inspector, "external_processing_batches")
    if "scrap_quantity" not in ep_cols:
        op.add_column(
            "external_processing_batches",
            sa.Column("scrap_quantity", sa.Integer(), server_default="0", nullable=False),
        )

    pc_cols = _columns(inspector, "purchase_commitments")
    if "related_transaction_id" not in pc_cols:
        op.add_column(
            "purchase_commitments",
            sa.Column("related_transaction_id", sa.Integer(), nullable=True),
        )

    so_cols = _columns(inspector, "sales_orders")
    if "created_by_user_id" not in so_cols:
        op.add_column("sales_orders", sa.Column("created_by_user_id", sa.Integer(), nullable=True))
    if "submitted_by_user_id" not in so_cols:
        op.add_column("sales_orders", sa.Column("submitted_by_user_id", sa.Integer(), nullable=True))
    if "submitted_at" not in so_cols:
        op.add_column("sales_orders", sa.Column("submitted_at", sa.DateTime(), nullable=True))


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    tables = set(inspector.get_table_names())

    so_cols = _columns(inspector, "sales_orders")
    for col in ("submitted_at", "submitted_by_user_id", "created_by_user_id"):
        if col in so_cols:
            op.drop_column("sales_orders", col)

    pc_cols = _columns(inspector, "purchase_commitments")
    if "related_transaction_id" in pc_cols:
        op.drop_column("purchase_commitments", "related_transaction_id")

    ep_cols = _columns(inspector, "external_processing_batches")
    if "scrap_quantity" in ep_cols:
        op.drop_column("external_processing_batches", "scrap_quantity")

    if "entry_drafts" in tables:
        op.drop_table("entry_drafts")
