"""Idempotently ensure performance indexes on existing databases."""
from alembic import op
import sqlalchemy as sa

revision = "20261204_01"
down_revision = "20261203_03"
branch_labels = None
depends_on = None

_INDEXES = [
    ("production_runs", "ix_runs_product_mold_slot_status", ["product_id", "mold_slot", "status"]),
    ("production_allocations", "ix_allocations_order_sequence", ["order_item_id", "sequence"]),
    ("stock_transactions", "ix_stock_transactions_reversed_by", ["reversed_by_transaction_id"]),
    ("stock_transactions", "ix_stock_transactions_related_order_id", ["related_order_id"]),
    ("stock_transactions", "ix_stock_tx_type_occurred", ["transaction_type", "occurred_at"]),
    ("stock_transactions", "ix_stock_tx_status_type_id", ["status", "transaction_type", "id"]),
    ("stock_transaction_items", "ix_sti_primary_item_tx", ["affects_primary_stock", "item_id", "transaction_id"]),
    ("production_material_reservations", "ix_reservation_part_status", ["part_id", "status"]),
]


def _existing(insp, table: str) -> set[str]:
    return {idx["name"] for idx in insp.get_indexes(table)} if insp.has_table(table) else set()


def upgrade() -> None:
    insp = sa.inspect(op.get_bind())
    for table, name, cols in _INDEXES:
        if insp.has_table(table) and name not in _existing(insp, table):
            op.create_index(name, table, cols)


def downgrade() -> None:
    insp = sa.inspect(op.get_bind())
    for table, name, _cols in reversed(_INDEXES):
        if name in _existing(insp, table):
            op.drop_index(name, table_name=table)
