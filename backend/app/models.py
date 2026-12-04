from datetime import date, datetime

from sqlalchemy import Boolean, Date, DateTime, Float, ForeignKey, Index, Integer, LargeBinary, Numeric, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column, relationship

from .database import Base

_M = lambda *a, **kw: mapped_column(*a, **kw)  # concise column helper preserving exact SQLAlchemy types/defaults
_PK = lambda: mapped_column(Integer, primary_key=True)
_TS = lambda **kw: mapped_column(DateTime, default=datetime.now, **kw)
_DEC = lambda **kw: mapped_column(Numeric(18, 2, asdecimal=False), **kw)


class InventoryItem(Base):
    __tablename__ = "inventory_items"
    id: Mapped[int] = _PK()
    sku: Mapped[str] = _M(String(50), unique=True, index=True)
    name: Mapped[str] = _M(String(120), index=True)
    kind: Mapped[str] = _M(String(20), index=True)
    unit: Mapped[str] = _M(String(20), default="件")
    spec: Mapped[str] = _M(String(200), default="")
    cost_price: Mapped[float] = _DEC(default=0)
    sale_price: Mapped[float] = _DEC(default=0)
    min_stock: Mapped[float] = _M(Float, default=0)
    daily_capacity: Mapped[int] = _M(Integer, default=0)
    mold_count: Mapped[int] = _M(Integer, default=0)
    stock_qty: Mapped[float] = _M(Float, default=0)
    semi_finished_qty: Mapped[int] = _M(Integer, default=0)
    processing_qty: Mapped[int] = _M(Integer, default=0)
    requires_external_processing: Mapped[bool] = _M(Boolean, default=False, index=True)
    external_process_name: Mapped[str] = _M(String(120), default="")
    default_external_lead_days: Mapped[int] = _M(Integer, default=0, server_default="0")
    sample_stock_qty: Mapped[int] = _M(Integer, default=300)
    supply_mode: Mapped[str] = _M(String(20), default="STOCK")
    active: Mapped[bool] = _M(Boolean, default=True, index=True)
    created_at: Mapped[datetime] = _TS()
    updated_at: Mapped[datetime] = _TS(onupdate=datetime.now)
    bom_components: Mapped[list["ProductBomItem"]] = relationship(foreign_keys="ProductBomItem.product_id", cascade="all, delete-orphan", back_populates="product")
    __table_args__ = (Index("ix_items_kind_active", "kind", "active"),)


class ProductBomItem(Base):
    __tablename__ = "product_bom_items"
    id: Mapped[int] = _PK()
    product_id: Mapped[int] = _M(ForeignKey("inventory_items.id", ondelete="CASCADE"), index=True)
    part_id: Mapped[int] = _M(ForeignKey("inventory_items.id", ondelete="RESTRICT"), index=True)
    quantity: Mapped[float] = _M(Float)
    product: Mapped[InventoryItem] = relationship(foreign_keys=[product_id], back_populates="bom_components")
    part: Mapped[InventoryItem] = relationship(foreign_keys=[part_id])
    __table_args__ = (UniqueConstraint("product_id", "part_id", name="uq_product_bom_part"),)


class SalesOrder(Base):
    __tablename__ = "sales_orders"
    id: Mapped[int] = _PK()
    order_no: Mapped[str] = _M(String(50), unique=True, index=True)
    customer_name: Mapped[str] = _M(String(120), index=True)
    customer_phone: Mapped[str] = _M(String(40), default="")
    customer_address: Mapped[str] = _M(String(255), default="")
    status: Mapped[str] = _M(String(20), default="DRAFT", index=True)
    order_date: Mapped[date] = _M(Date, default=date.today, index=True)
    required_date: Mapped[date] = _M(Date, default=date.today, index=True)
    total_amount: Mapped[float] = _DEC(default=0)
    estimated_completion_at: Mapped[datetime | None] = _M(DateTime, nullable=True, index=True)
    eta_calculated_at: Mapped[datetime | None] = _M(DateTime, nullable=True)
    eta_reliable: Mapped[bool] = _M(Boolean, default=False)
    eta_note: Mapped[str] = _M(String(500), default="")
    notes: Mapped[str] = _M(Text, default="")
    created_by_user_id: Mapped[int | None] = _M(Integer, nullable=True)
    submitted_by_user_id: Mapped[int | None] = _M(Integer, nullable=True)
    submitted_at: Mapped[datetime | None] = _M(DateTime, nullable=True)
    created_at: Mapped[datetime] = _TS()
    updated_at: Mapped[datetime] = _TS(onupdate=datetime.now)
    items: Mapped[list["SalesOrderItem"]] = relationship(cascade="all, delete-orphan", back_populates="order")
    __table_args__ = (Index("ix_orders_status_required", "status", "required_date"),)


class SalesOrderItem(Base):
    __tablename__ = "sales_order_items"
    id: Mapped[int] = _PK()
    order_id: Mapped[int] = _M(ForeignKey("sales_orders.id", ondelete="CASCADE"), index=True)
    product_id: Mapped[int] = _M(ForeignKey("inventory_items.id", ondelete="RESTRICT"), index=True)
    quantity: Mapped[int] = _M(Integer)
    shipped_quantity: Mapped[int] = _M(Integer, default=0)
    returned_quantity: Mapped[int] = _M(Integer, default=0)
    reserved_quantity: Mapped[int] = _M(Integer, default=0)
    pipeline_quantity: Mapped[int] = _M(Integer, default=0)
    reference_price: Mapped[float] = _DEC(default=0)
    unit_price: Mapped[float] = _DEC()
    line_total: Mapped[float] = _DEC()
    production_required_quantity: Mapped[float] = _M(Float, default=0)
    replacement_pending_quantity: Mapped[int] = _M(Integer, default=0, server_default="0")
    replacement_shipped_quantity: Mapped[int] = _M(Integer, default=0, server_default="0")
    estimated_completion_at: Mapped[datetime | None] = _M(DateTime, nullable=True)
    eta_reliable: Mapped[bool] = _M(Boolean, default=False)
    eta_note: Mapped[str] = _M(String(500), default="")
    order: Mapped[SalesOrder] = relationship(back_populates="items")
    product: Mapped[InventoryItem] = relationship()


class StockReservation(Base):
    __tablename__ = "stock_reservations"
    id: Mapped[int] = _PK()
    order_item_id: Mapped[int] = _M(ForeignKey("sales_order_items.id", ondelete="CASCADE"), unique=True, index=True)
    product_id: Mapped[int] = _M(ForeignKey("inventory_items.id", ondelete="RESTRICT"), index=True)
    quantity: Mapped[int] = _M(Integer, default=0)
    status: Mapped[str] = _M(String(20), default="ACTIVE", index=True)
    created_at: Mapped[datetime] = _TS()
    updated_at: Mapped[datetime] = _TS(onupdate=datetime.now)
    order_item: Mapped[SalesOrderItem] = relationship()
    product: Mapped[InventoryItem] = relationship()
    __table_args__ = (Index("ix_reservations_product_status", "product_id", "status"),)


class OrderReturn(Base):
    __tablename__ = "order_returns"
    id: Mapped[int] = _PK()
    return_no: Mapped[str] = _M(String(50), index=True)
    order_id: Mapped[int] = _M(ForeignKey("sales_orders.id", ondelete="CASCADE"), index=True)
    order_item_id: Mapped[int] = _M(ForeignKey("sales_order_items.id", ondelete="RESTRICT"), index=True)
    product_id: Mapped[int] = _M(ForeignKey("inventory_items.id", ondelete="RESTRICT"), index=True)
    quantity: Mapped[int] = _M(Integer)
    restocked: Mapped[bool] = _M(Boolean, default=True)
    resolution: Mapped[str] = _M(String(20), default="REFUND", server_default="REFUND")
    transaction_id: Mapped[int | None] = _M(ForeignKey("stock_transactions.id", ondelete="SET NULL"), nullable=True, index=True)
    notes: Mapped[str] = _M(Text, default="")
    occurred_at: Mapped[datetime] = _TS(index=True)
    created_at: Mapped[datetime] = _TS()
    refund_unit_price_snapshot: Mapped[float | None] = _DEC(nullable=True, server_default=None)
    return_unit_cost_snapshot: Mapped[float | None] = _DEC(nullable=True, server_default=None)
    order: Mapped[SalesOrder] = relationship()
    order_item: Mapped[SalesOrderItem] = relationship()
    product: Mapped[InventoryItem] = relationship()
    transaction: Mapped["StockTransaction | None"] = relationship()
    __table_args__ = (Index("ix_order_returns_order_time", "order_id", "occurred_at"),)


class OrderShipmentAllocation(Base):
    __tablename__ = "order_shipment_allocations"
    id: Mapped[int] = _PK()
    order_item_id: Mapped[int] = _M(ForeignKey("sales_order_items.id", ondelete="CASCADE"), index=True)
    stock_transaction_id: Mapped[int] = _M(ForeignKey("stock_transactions.id", ondelete="CASCADE"), index=True)
    fulfillment_type: Mapped[str] = _M(String(20), default="ORIGINAL", server_default="ORIGINAL")
    quantity: Mapped[int] = _M(Integer)
    unit_price_snapshot: Mapped[float | None] = _DEC(nullable=True)
    created_at: Mapped[datetime] = _TS()
    order_item: Mapped[SalesOrderItem] = relationship()
    transaction: Mapped["StockTransaction"] = relationship(back_populates="shipment_allocations")


class ProductionLine(Base):
    __tablename__ = "production_lines"
    id: Mapped[int] = _PK()
    code: Mapped[str] = _M(String(50), unique=True, index=True)
    name: Mapped[str] = _M(String(120))
    active: Mapped[bool] = _M(Boolean, default=True, index=True)
    created_at: Mapped[datetime] = _TS()
    updated_at: Mapped[datetime] = _TS(onupdate=datetime.now)


class ProductionSetting(Base):
    __tablename__ = "production_settings"
    id: Mapped[int] = _M(Integer, primary_key=True, default=1)
    line_count: Mapped[int] = _M(Integer, default=1)
    schedule_auto_snap: Mapped[bool] = _M(Boolean, default=True)
    working_weekdays: Mapped[str] = _M(String(20), default="1,2,3,4,5", server_default="1,2,3,4,5")
    print_paper_preset: Mapped[str] = _M(String(30), default="A4_LANDSCAPE")
    print_width_mm: Mapped[float] = _M(Float, default=297)
    print_height_mm: Mapped[float] = _M(Float, default=210)
    print_header_mode: Mapped[str] = _M(String(10), default="none", server_default="none")
    print_company_name: Mapped[str] = _M(String(100), default="", server_default="")
    print_logo: Mapped[str] = _M(Text, default="")
    updated_at: Mapped[datetime] = _TS(onupdate=datetime.now)


class DocumentNumberRule(Base):
    __tablename__ = "document_number_rules"
    id: Mapped[int] = _PK()
    document_type: Mapped[str] = _M(String(20), unique=True, index=True)
    prefix: Mapped[str] = _M(String(12), default="")
    next_number: Mapped[int] = _M(Integer, default=1)
    digits: Mapped[int] = _M(Integer, default=6)
    updated_at: Mapped[datetime] = _TS(onupdate=datetime.now)


class Mold(Base):
    __tablename__ = "molds"
    id: Mapped[int] = _PK()
    code: Mapped[str] = _M(String(50), unique=True, index=True)
    name: Mapped[str] = _M(String(120))
    active: Mapped[bool] = _M(Boolean, default=True, index=True)
    created_at: Mapped[datetime] = _TS()
    updated_at: Mapped[datetime] = _TS(onupdate=datetime.now)


class ProductMold(Base):
    __tablename__ = "product_molds"
    id: Mapped[int] = _PK()
    product_id: Mapped[int] = _M(ForeignKey("inventory_items.id", ondelete="CASCADE"), index=True)
    mold_id: Mapped[int] = _M(ForeignKey("molds.id", ondelete="RESTRICT"), index=True)
    active: Mapped[bool] = _M(Boolean, default=True)
    product: Mapped[InventoryItem] = relationship()
    mold: Mapped[Mold] = relationship()
    __table_args__ = (UniqueConstraint("product_id", "mold_id", name="uq_product_mold"),)


class ProductionCapability(Base):
    __tablename__ = "production_capabilities"
    id: Mapped[int] = _PK()
    product_id: Mapped[int] = _M(ForeignKey("inventory_items.id", ondelete="CASCADE"), index=True)
    line_id: Mapped[int | None] = _M(ForeignKey("production_lines.id", ondelete="RESTRICT"), nullable=True, index=True)
    mold_id: Mapped[int | None] = _M(ForeignKey("molds.id", ondelete="RESTRICT"), nullable=True, index=True)
    nominal_daily_capacity: Mapped[int] = _M(Integer)
    safety_factor: Mapped[float] = _M(Float, default=0.85)
    active: Mapped[bool] = _M(Boolean, default=True, index=True)
    created_at: Mapped[datetime] = _TS()
    updated_at: Mapped[datetime] = _TS(onupdate=datetime.now)
    product: Mapped[InventoryItem] = relationship()
    line: Mapped[ProductionLine | None] = relationship()
    mold: Mapped[Mold | None] = relationship()
    __table_args__ = (
        UniqueConstraint("product_id", "line_id", "mold_id", name="uq_production_capability"),
        Index("ix_capability_product_active", "product_id", "active"),
        Index("ix_capability_product_line", "product_id", "line_id"),
    )


class ProductionRun(Base):
    __tablename__ = "production_runs"
    id: Mapped[int] = _PK()
    run_no: Mapped[str] = _M(String(50), unique=True, index=True)
    product_id: Mapped[int] = _M(ForeignKey("inventory_items.id", ondelete="RESTRICT"), index=True)
    line_id: Mapped[int | None] = _M(ForeignKey("production_lines.id", ondelete="RESTRICT"), nullable=True, index=True)
    line_slot: Mapped[int] = _M(Integer, default=1)
    mold_id: Mapped[int | None] = _M(ForeignKey("molds.id", ondelete="RESTRICT"), nullable=True, index=True)
    mold_slot: Mapped[int] = _M(Integer, default=1)
    planned_quantity: Mapped[int] = _M(Integer)
    produced_quantity: Mapped[int] = _M(Integer, default=0)
    planned_start_at: Mapped[datetime] = _M(DateTime, index=True)
    planned_end_at: Mapped[datetime] = _M(DateTime, index=True)
    actual_start_at: Mapped[datetime | None] = _M(DateTime, nullable=True)
    actual_end_at: Mapped[datetime | None] = _M(DateTime, nullable=True)
    effective_daily_capacity: Mapped[float] = _M(Float)
    schedule_locked: Mapped[bool] = _M(Boolean, default=False, index=True)
    source_type: Mapped[str] = _M(String(20), default="ORDER", server_default="ORDER", index=True)
    notes: Mapped[str] = _M(Text, default="")
    status: Mapped[str] = _M(String(20), default="PLANNED", index=True)
    scrap_quantity: Mapped[int] = _M(Integer, default=0, server_default="0")
    termination_reason: Mapped[str] = _M(Text, default="")
    terminated_at: Mapped[datetime | None] = _M(DateTime, nullable=True)
    workflow_version: Mapped[int] = _M(Integer, default=1, server_default="1")
    created_at: Mapped[datetime] = _TS()
    updated_at: Mapped[datetime] = _TS(onupdate=datetime.now)
    product: Mapped[InventoryItem] = relationship()
    line: Mapped[ProductionLine | None] = relationship()
    mold: Mapped[Mold | None] = relationship()
    allocations: Mapped[list["ProductionAllocation"]] = relationship(cascade="all, delete-orphan", back_populates="production_run")
    material_reservations: Mapped[list["ProductionMaterialReservation"]] = relationship(cascade="all, delete-orphan", back_populates="production_run")
    __table_args__ = (
        Index("ix_runs_line_status_start", "line_id", "status", "planned_start_at"),
        Index("ix_runs_line_slot_status_start", "line_slot", "status", "planned_start_at"),
        Index("ix_runs_mold_status_start", "mold_id", "status", "planned_start_at"),
        Index("ix_runs_product_mold_slot_status", "product_id", "mold_slot", "status"),
    )


class ProductionAllocation(Base):
    __tablename__ = "production_allocations"
    id: Mapped[int] = _PK()
    production_run_id: Mapped[int] = _M(ForeignKey("production_runs.id", ondelete="CASCADE"), index=True)
    order_item_id: Mapped[int] = _M(ForeignKey("sales_order_items.id", ondelete="CASCADE"), index=True)
    quantity: Mapped[int] = _M(Integer)
    sequence: Mapped[int] = _M(Integer)
    estimated_completion_at: Mapped[datetime | None] = _M(DateTime, nullable=True)
    created_at: Mapped[datetime] = _TS()
    production_run: Mapped[ProductionRun] = relationship(back_populates="allocations")
    order_item: Mapped[SalesOrderItem] = relationship()
    __table_args__ = (UniqueConstraint("production_run_id", "order_item_id", name="uq_run_order_item"), Index("ix_allocations_order_sequence", "order_item_id", "sequence"))


class StockTransaction(Base):
    __tablename__ = "stock_transactions"
    id: Mapped[int] = _PK()
    transaction_no: Mapped[str] = _M(String(50), unique=True, index=True)
    transaction_type: Mapped[str] = _M(String(30), index=True)
    occurred_at: Mapped[datetime] = _TS(index=True)
    related_order_id: Mapped[int | None] = _M(ForeignKey("sales_orders.id", ondelete="SET NULL"), nullable=True, index=True)
    related_production_run_id: Mapped[int | None] = _M(ForeignKey("production_runs.id", ondelete="SET NULL"), nullable=True, index=True)
    order_no_snapshot: Mapped[str | None] = _M(String(50), nullable=True)
    counterparty_name_snapshot: Mapped[str | None] = _M(String(120), nullable=True)
    counterparty_phone_snapshot: Mapped[str | None] = _M(String(40), nullable=True)
    counterparty_address_snapshot: Mapped[str | None] = _M(String(255), nullable=True)
    operator_snapshot: Mapped[str | None] = _M(String(120), nullable=True)
    notes: Mapped[str] = _M(Text, default="")
    status: Mapped[str] = _M(String(20), default="POSTED", server_default="POSTED", index=True)
    reversal_of_transaction_id: Mapped[int | None] = _M(ForeignKey("stock_transactions.id", ondelete="SET NULL"), nullable=True)
    reversed_by_transaction_id: Mapped[int | None] = _M(ForeignKey("stock_transactions.id", ondelete="SET NULL"), nullable=True)
    created_at: Mapped[datetime] = _TS()
    lines: Mapped[list["StockTransactionItem"]] = relationship(cascade="all, delete-orphan", back_populates="transaction")
    shipment_allocations: Mapped[list["OrderShipmentAllocation"]] = relationship(cascade="all, delete-orphan", back_populates="transaction")
    related_order: Mapped[SalesOrder | None] = relationship()
    related_production_run: Mapped[ProductionRun | None] = relationship()
    __table_args__ = (
        UniqueConstraint("reversal_of_transaction_id", name="uq_stock_transactions_reversal_of"),
        Index("ix_stock_transactions_reversed_by", "reversed_by_transaction_id"),
        Index("ix_stock_tx_type_occurred", "transaction_type", "occurred_at"),
        Index("ix_stock_tx_status_type_id", "status", "transaction_type", "id"),
    )


class StockTransactionItem(Base):
    __tablename__ = "stock_transaction_items"
    id: Mapped[int] = _PK()
    transaction_id: Mapped[int] = _M(ForeignKey("stock_transactions.id", ondelete="CASCADE"), index=True)
    item_id: Mapped[int] = _M(ForeignKey("inventory_items.id", ondelete="RESTRICT"), index=True)
    quantity_change: Mapped[float] = _M(Float)
    unit_cost: Mapped[float] = _DEC(default=0)
    sku_snapshot: Mapped[str | None] = _M(String(50), nullable=True)
    name_snapshot: Mapped[str | None] = _M(String(120), nullable=True)
    spec_snapshot: Mapped[str | None] = _M(String(200), nullable=True)
    unit_snapshot: Mapped[str | None] = _M(String(20), nullable=True)
    unit_price_snapshot: Mapped[float | None] = _DEC(nullable=True)
    line_total_snapshot: Mapped[float | None] = _DEC(nullable=True)
    inventory_bucket: Mapped[str] = _M(String(20), default="FINISHED", server_default="FINISHED")
    affects_primary_stock: Mapped[bool] = _M(Boolean, default=True, server_default="1")
    transaction: Mapped[StockTransaction] = relationship(back_populates="lines")
    item: Mapped[InventoryItem] = relationship()
    __table_args__ = (Index("ix_sti_primary_item_tx", "affects_primary_stock", "item_id", "transaction_id"),)


class ExternalProcessingBatch(Base):
    __tablename__ = "external_processing_batches"
    id: Mapped[int] = _PK()
    batch_no: Mapped[str] = _M(String(50), unique=True, index=True)
    product_id: Mapped[int] = _M(ForeignKey("inventory_items.id", ondelete="RESTRICT"), index=True)
    process_name_snapshot: Mapped[str] = _M(String(120))
    supplier: Mapped[str] = _M(String(120), default="")
    quantity: Mapped[int] = _M(Integer)
    returned_quantity: Mapped[int] = _M(Integer, default=0)
    scrap_quantity: Mapped[int] = _M(Integer, default=0, server_default="0")
    status: Mapped[str] = _M(String(20), default="SENT", index=True)
    outbound_transaction_id: Mapped[int] = _M(ForeignKey("stock_transactions.id", ondelete="RESTRICT"), index=True)
    notes: Mapped[str] = _M(Text, default="")
    sent_at: Mapped[datetime] = _TS(index=True)
    expected_return_at: Mapped[datetime | None] = _M(DateTime, nullable=True)
    returned_at: Mapped[datetime | None] = _M(DateTime, nullable=True)
    processing_cost: Mapped[float] = _DEC(default=0, server_default="0")
    created_at: Mapped[datetime] = _TS()
    product: Mapped[InventoryItem] = relationship()
    outbound_transaction: Mapped[StockTransaction] = relationship(foreign_keys=[outbound_transaction_id])
    __table_args__ = (Index("ix_external_batches_status_sent", "status", "sent_at"),)


class OperationLog(Base):
    __tablename__ = "operation_logs"
    id: Mapped[int] = _PK()
    username: Mapped[str] = _M(String(120), default="", index=True)
    action: Mapped[str] = _M(String(60), default="", index=True)
    target: Mapped[str] = _M(String(255), default="")
    method: Mapped[str] = _M(String(10), default="")
    path: Mapped[str] = _M(String(255), default="", index=True)
    ip_address: Mapped[str] = _M(String(64), default="", index=True)
    status: Mapped[str] = _M(String(20), default="SUCCESS", index=True)
    detail: Mapped[str] = _M(Text, default="")
    business_summary: Mapped[str] = _M(String(500), default="", server_default="")
    created_at: Mapped[datetime] = _TS(index=True)


class ProductionMaterialReservation(Base):
    __tablename__ = "production_material_reservations"
    id: Mapped[int] = _PK()
    production_run_id: Mapped[int] = _M(ForeignKey("production_runs.id", ondelete="CASCADE"), index=True)
    part_id: Mapped[int] = _M(ForeignKey("inventory_items.id", ondelete="RESTRICT"), index=True)
    quantity: Mapped[float] = _M(Float, default=0)
    status: Mapped[str] = _M(String(20), default="ACTIVE", index=True)
    created_at: Mapped[datetime] = _TS()
    updated_at: Mapped[datetime] = _TS(onupdate=datetime.now)
    production_run: Mapped[ProductionRun] = relationship(back_populates="material_reservations")
    part: Mapped[InventoryItem] = relationship()
    __table_args__ = (UniqueConstraint("production_run_id", "part_id", name="uq_run_part_reservation"), Index("ix_reservation_part_status", "part_id", "status"))


class PurchaseCommitment(Base):
    __tablename__ = "purchase_commitments"
    id: Mapped[int] = _PK()
    part_id: Mapped[int] = _M(ForeignKey("inventory_items.id", ondelete="RESTRICT"), index=True)
    quantity: Mapped[float] = _M(Float)
    expected_arrival_at: Mapped[datetime] = _M(DateTime, index=True)
    status: Mapped[str] = _M(String(20), default="PLANNED", index=True)
    supplier_text: Mapped[str] = _M(String(120), default="")
    notes: Mapped[str] = _M(Text, default="")
    related_transaction_id: Mapped[int | None] = _M(ForeignKey("stock_transactions.id", ondelete="SET NULL"), nullable=True, index=True)
    created_at: Mapped[datetime] = _TS()
    updated_at: Mapped[datetime] = _TS(onupdate=datetime.now)
    part: Mapped[InventoryItem] = relationship()


class ProductionCalendarException(Base):
    __tablename__ = "production_calendar_exceptions"
    id: Mapped[int] = _PK()
    exception_date: Mapped[date] = _M(Date, unique=True, index=True)
    is_working_day: Mapped[bool] = _M(Boolean, default=False)
    note: Mapped[str] = _M(String(200), default="")
    created_at: Mapped[datetime] = _TS()


class Receivable(Base):
    __tablename__ = "receivables"
    id: Mapped[int] = _PK()
    receivable_no: Mapped[str] = _M(String(50), unique=True, index=True)
    order_id: Mapped[int | None] = _M(ForeignKey("sales_orders.id", ondelete="SET NULL"), nullable=True, index=True)
    related_stock_transaction_id: Mapped[int | None] = _M(ForeignKey("stock_transactions.id", ondelete="SET NULL"), nullable=True, index=True)
    customer_name: Mapped[str] = _M(String(120), index=True)
    amount: Mapped[float] = _DEC(default=0)
    settled_amount: Mapped[float] = _DEC(default=0)
    status: Mapped[str] = _M(String(20), default="OPEN", index=True)
    notes: Mapped[str] = _M(Text, default="")
    created_at: Mapped[datetime] = _TS()
    updated_at: Mapped[datetime] = _TS(onupdate=datetime.now)
    order: Mapped[SalesOrder | None] = relationship()
    allocations: Mapped[list["PaymentAllocation"]] = relationship(cascade="all, delete-orphan", back_populates="receivable")
    __table_args__ = (Index("ix_receivables_status_created", "status", "created_at"),)


class Payment(Base):
    __tablename__ = "payments"
    id: Mapped[int] = _PK()
    payment_no: Mapped[str] = _M(String(50), unique=True, index=True)
    customer_name: Mapped[str] = _M(String(120), index=True)
    amount: Mapped[float] = _DEC(default=0)
    allocated_amount: Mapped[float] = _DEC(default=0)
    payment_date: Mapped[date] = _M(Date, default=date.today, index=True)
    method: Mapped[str] = _M(String(20), default="TRANSFER")
    notes: Mapped[str] = _M(Text, default="")
    created_at: Mapped[datetime] = _TS()
    updated_at: Mapped[datetime] = _TS(onupdate=datetime.now)
    allocations: Mapped[list["PaymentAllocation"]] = relationship(cascade="all, delete-orphan", back_populates="payment")
    __table_args__ = (Index("ix_payments_customer_date", "customer_name", "payment_date"),)


class PaymentAllocation(Base):
    __tablename__ = "payment_allocations"
    id: Mapped[int] = _PK()
    payment_id: Mapped[int] = _M(ForeignKey("payments.id", ondelete="CASCADE"), index=True)
    receivable_id: Mapped[int] = _M(ForeignKey("receivables.id", ondelete="CASCADE"), index=True)
    amount: Mapped[float] = _DEC()
    created_at: Mapped[datetime] = _TS()
    payment: Mapped[Payment] = relationship(back_populates="allocations")
    receivable: Mapped[Receivable] = relationship(back_populates="allocations")
    __table_args__ = (UniqueConstraint("payment_id", "receivable_id", name="uq_payment_receivable"),)


class CustomerCredit(Base):
    __tablename__ = "customer_credits"
    id: Mapped[int] = _PK()
    credit_no: Mapped[str] = _M(String(50), unique=True, index=True)
    order_id: Mapped[int | None] = _M(ForeignKey("sales_orders.id", ondelete="SET NULL"), nullable=True, index=True)
    order_return_id: Mapped[int | None] = _M(ForeignKey("order_returns.id", ondelete="SET NULL"), nullable=True, index=True)
    receivable_id: Mapped[int | None] = _M(ForeignKey("receivables.id", ondelete="SET NULL"), nullable=True, index=True)
    customer_name: Mapped[str] = _M(String(120), index=True)
    amount: Mapped[float] = _DEC(default=0)
    settled_amount: Mapped[float] = _DEC(default=0)
    kind: Mapped[str] = _M(String(20), default="REFUND_DUE", server_default="REFUND_DUE", index=True)
    status: Mapped[str] = _M(String(20), default="OPEN", index=True)
    notes: Mapped[str] = _M(Text, default="")
    created_at: Mapped[datetime] = _TS()
    updated_at: Mapped[datetime] = _TS(onupdate=datetime.now)
    order: Mapped[SalesOrder | None] = relationship()
    order_return: Mapped[OrderReturn | None] = relationship()
    receivable: Mapped[Receivable | None] = relationship()
    __table_args__ = (Index("ix_credits_status_created", "status", "created_at"),)


class User(Base):
    __tablename__ = "users"
    id: Mapped[int] = _PK()
    username: Mapped[str] = _M(String(60), unique=True, index=True)
    password_hash: Mapped[str] = _M(String(200), default="")
    display_name: Mapped[str] = _M(String(120), default="")
    role: Mapped[str] = _M(String(20), default="OPERATOR", index=True)
    active: Mapped[bool] = _M(Boolean, default=True, index=True)
    must_change_password: Mapped[bool] = _M(Boolean, default=False, server_default="0")
    token_version: Mapped[int] = _M(Integer, default=0, server_default="0")
    navigation_config: Mapped[str] = _M(String(4000), default="", server_default="")
    created_at: Mapped[datetime] = _TS()
    updated_at: Mapped[datetime] = _TS(onupdate=datetime.now)


class AuthAttempt(Base):
    __tablename__ = "auth_attempts"
    id: Mapped[int] = _PK()
    ip_address: Mapped[str] = _M(String(64), default="", index=True)
    action: Mapped[str] = _M(String(20), default="", index=True)
    username: Mapped[str] = _M(String(60), default="")
    success: Mapped[bool] = _M(Boolean, default=False, index=True)
    created_at: Mapped[datetime] = _TS(index=True)
    __table_args__ = (Index("ix_auth_attempts_ip_action_time", "ip_address", "action", "created_at"),)


class BackupArchive(Base):
    __tablename__ = "backup_archives"
    id: Mapped[int] = _PK()
    filename: Mapped[str] = _M(String(255), unique=True, index=True)
    backup_type: Mapped[str] = _M(String(20), default="MANUAL")
    source_backup: Mapped[str | None] = _M(String(255), nullable=True)
    size_bytes: Mapped[int] = _M(Integer, default=0)
    payload: Mapped[bytes] = _M(LargeBinary)
    created_at: Mapped[datetime] = _TS(index=True)


class EntryDraft(Base):
    __tablename__ = "entry_drafts"
    id: Mapped[int] = _PK()
    entry_type: Mapped[str] = _M(String(40), index=True)
    status: Mapped[str] = _M(String(20), default="DRAFT", index=True)
    title: Mapped[str] = _M(String(255), default="")
    payload_json: Mapped[str] = _M(Text)
    target_entity_type: Mapped[str] = _M(String(40), default="")
    target_entity_id: Mapped[int | None] = _M(Integer, nullable=True)
    undo_snapshot_json: Mapped[str | None] = _M(Text, nullable=True)
    created_by_user_id: Mapped[int] = _M(Integer, default=0, index=True)
    created_by_username: Mapped[str] = _M(String(120), default="")
    submitted_by_user_id: Mapped[int | None] = _M(Integer, nullable=True, index=True)
    submitted_at: Mapped[datetime | None] = _M(DateTime, nullable=True, index=True)
    created_at: Mapped[datetime] = _TS()
    updated_at: Mapped[datetime] = _TS(onupdate=datetime.now)


class SystemState(Base):
    __tablename__ = "system_state"
    key: Mapped[str] = _M(String(60), primary_key=True)
    int_value: Mapped[int] = _M(Integer, default=0)
    updated_at: Mapped[datetime] = _TS(onupdate=datetime.now)
