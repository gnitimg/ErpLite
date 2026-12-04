from conftest import fast_sqlite_engine
from datetime import datetime, date
from pathlib import Path
import sys
import pytest
from fastapi import HTTPException
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))
from app.database import Base
from app.main import (delete_part, delete_product, reconcile_stock, audit_primary_stock, update_sample, create_purchase_commitment, create_manual_production_run, save_product, create_order, update_order, update_purchase_commitment_status,)
from app.models import (ExternalProcessingBatch, InventoryItem, ProductionRun, PurchaseCommitment, SalesOrder, SalesOrderItem, StockTransaction, StockTransactionItem,)
from app.schemas import (StockReconciliationPayload, SamplePayload, PurchaseCommitmentPayload, PurchaseCommitmentStatusPayload, ManualProductionRunPayload, ProductPayload, BomLinePayload, OrderPayload, OrderLinePayload,)
from app.models import (ExternalProcessingBatch, InventoryItem, ProductionRun, PurchaseCommitment, StockTransaction, StockTransactionItem,)
from app.schemas import (StockReconciliationPayload, SamplePayload, PurchaseCommitmentPayload, ManualProductionRunPayload, ProductPayload, BomLinePayload,)
from app.services import create_transaction

def database() -> Session:
    engine = fast_sqlite_engine()
    return Session(engine)

def make_part(db, sku="X", stock=0):
    part = InventoryItem(sku=sku, name=sku, kind="PART", stock_qty=stock, cost_price=0)
    db.add(part)
    db.flush()
    return part

def make_product(db, sku="P01", stock=0):
    product = InventoryItem(sku=sku, name=sku, kind="PRODUCT", stock_qty=stock, daily_capacity=100, mold_count=1, cost_price=0,)
    db.add(product)
    db.flush()
    return product

def test_part_deactivate_with_stock_blocked():
    with database() as db:
        part = make_part(db, "X", stock=100)
        db.commit()
        with pytest.raises(HTTPException) as exc:
            delete_part(part.id, db)
        assert exc.value.status_code == 409
        assert "库存" in exc.value.detail

def test_part_deactivate_with_planned_commitment_blocked():
    with database() as db:
        part = make_part(db, "X", stock=0)
        db.add(PurchaseCommitment(part_id=part.id, quantity=50, expected_arrival_at=datetime(2026, 9, 1), status="PLANNED",))
        db.commit()
        with pytest.raises(HTTPException) as exc:
            delete_part(part.id, db)
        assert exc.value.status_code == 409
        assert "采购" in exc.value.detail

def test_part_deactivate_zero_stock_no_commit_ok():
    with database() as db:
        part = make_part(db, "X", stock=0)
        db.commit()
        result = delete_part(part.id, db)
        assert result["ok"] is True
        assert part.active is False

def test_product_deactivate_with_stock_blocked():
    with database() as db:
        product = make_product(db, "P01", stock=50)
        db.commit()
        with pytest.raises(HTTPException) as exc:
            delete_product(product.id, db)
        assert exc.value.status_code == 409
        assert "库存" in exc.value.detail

def test_product_deactivate_with_semi_finished_blocked():
    with database() as db:
        product = make_product(db, "P01", stock=0)
        product.semi_finished_qty = 20
        db.commit()
        with pytest.raises(HTTPException) as exc:
            delete_product(product.id, db)
        assert exc.value.status_code == 409
        assert "半成品" in exc.value.detail

def test_product_deactivate_with_processing_qty_blocked():
    with database() as db:
        product = make_product(db, "P01", stock=0)
        product.processing_qty = 5
        db.commit()
        with pytest.raises(HTTPException) as exc:
            delete_product(product.id, db)
        assert exc.value.status_code == 409
        assert "外协" in exc.value.detail

def test_product_deactivate_with_active_run_blocked():
    with database() as db:
        product = make_product(db, "P01", stock=0)
        product.sample_stock_qty = 0
        db.add(ProductionRun(
            run_no="PR-1", product_id=product.id,
            planned_quantity=100, produced_quantity=0,
            planned_start_at=datetime(2026, 8, 22),
            planned_end_at=datetime(2026, 8, 25),
            effective_daily_capacity=100,
            status="PLANNED", workflow_version=2, line_slot=1, mold_slot=1,
            schedule_locked=True,
        ))
        db.commit()
        with pytest.raises(HTTPException) as exc:
            delete_product(product.id, db)
        assert exc.value.status_code == 409
        assert "生产" in exc.value.detail

def test_product_deactivate_with_sent_batch_blocked():
    with database() as db:
        product = make_product(db, "P01", stock=10)
        product.sample_stock_qty = 0
        tx = create_transaction(db, "MANUAL_OUT", [(product, -10, 5)], "外协发出")
        db.flush()
        product.processing_qty = 0
        product.stock_qty = 0
        db.flush()
        db.add(ExternalProcessingBatch(batch_no="EP-1", product_id=product.id, process_name_snapshot="电镀", quantity=10, status="SENT", outbound_transaction_id=tx.id, sent_at=datetime(2026, 8, 22),))
        db.commit()
        with pytest.raises(HTTPException) as exc:
            delete_product(product.id, db)
        assert exc.value.status_code == 409
        assert "外协" in exc.value.detail

def test_product_deactivate_all_zero_ok():
    with database() as db:
        product = make_product(db, "P01", stock=0)
        product.semi_finished_qty = 0
        product.processing_qty = 0
        product.sample_stock_qty = 0
        db.commit()
        result = delete_product(product.id, db)
        assert result["ok"] is True
        assert product.active is False

def test_stocktake_inactive_item_rejected():
    with database() as db:
        part = make_part(db, "X", stock=100)
        part.active = False
        db.commit()
        with pytest.raises(HTTPException) as exc:
            reconcile_stock(StockReconciliationPayload(items=[{"item_id": part.id, "physical_count": 90}], notes="测试停用物料盘点",), db,)
        assert exc.value.status_code == 409
        assert "停用" in exc.value.detail

def test_audit_returns_inactive_item():
    with database() as db:
        part = make_part(db, "X", stock=100)
        part.active = False
        db.commit()
        result = audit_primary_stock(db)
        matching = [row for row in result if row["item_id"] == part.id]
        assert len(matching) == 1
        assert matching[0]["active"] is False
        assert matching[0]["stored_stock"] == 100.0

def test_create_transaction_rejects_inactive_item():
    with database() as db:
        part = make_part(db, "X", stock=0)
        part.active = False
        db.commit()
        with pytest.raises(HTTPException) as exc:
            create_transaction(db, "MANUAL_IN", [(part, 10, 5)], "测试停用物料入库")
        assert exc.value.status_code == 409
        assert "停用" in exc.value.detail

def test_update_sample_rejects_inactive_product():
    with database() as db:
        product = make_product(db, "P01", stock=0)
        product.sample_stock_qty = 0
        product.active = False
        db.commit()
        with pytest.raises(HTTPException) as exc:
            update_sample(product.id, SamplePayload(stock_qty=10), db)
        assert exc.value.status_code == 404

def test_create_purchase_commitment_rejects_inactive_part():
    with database() as db:
        part = make_part(db, "X", stock=0)
        part.active = False
        db.commit()
        with pytest.raises(HTTPException) as exc:
            create_purchase_commitment(PurchaseCommitmentPayload(part_id=part.id, quantity=50, expected_arrival_date=date(2026, 9, 1),), db,)
        assert exc.value.status_code == 404

def test_create_manual_production_run_rejects_inactive_product():
    with database() as db:
        product = make_product(db, "P01", stock=0)
        product.sample_stock_qty = 0
        product.active = False
        db.commit()
        with pytest.raises(HTTPException) as exc:
            create_manual_production_run(ManualProductionRunPayload(product_id=product.id, planned_quantity=100,), db,)
        assert exc.value.status_code == 404

def test_save_product_rejects_inactive_bom_part():
    with database() as db:
        part = make_part(db, "X", stock=0)
        part.active = False
        product = make_product(db, "P01", stock=0)
        product.sample_stock_qty = 0
        db.commit()
        with pytest.raises(HTTPException) as exc:
            save_product(db, ProductPayload(sku="P01", name="P01", daily_capacity=100, components=[BomLinePayload(part_id=part.id, quantity=1)],), product,)
        assert exc.value.status_code == 400

def test_create_order_rejects_inactive_product():
    with database() as db:
        product = make_product(db, "P01", stock=0)
        product.sample_stock_qty = 0
        product.active = False
        db.commit()
        with pytest.raises(HTTPException) as exc:
            create_order(OrderPayload(customer_name="客户", items=[OrderLinePayload(product_id=product.id, quantity=10, unit_price=10)],), db,)
        assert exc.value.status_code in (400, 404)

def test_update_order_rejects_inactive_product():
    with database() as db:
        product = make_product(db, "P01", stock=0)
        product.sample_stock_qty = 0
        product.active = False
        db.commit()
        order = SalesOrder(order_no="SO-1", customer_name="客户", status="DRAFT", order_date=date(2026, 8, 22), required_date=date(2026, 8, 25), total_amount=0,)
        db.add(order)
        db.commit()
        with pytest.raises(HTTPException) as exc:
            update_order(order.id, OrderPayload(customer_name="客户", items=[OrderLinePayload(product_id=product.id, quantity=10, unit_price=10)],), db,)
        assert exc.value.status_code in (400, 404)

def test_commitment_planned_to_arrived_ok():
    with database() as db:
        part = make_part(db, "X", stock=0)
        db.commit()
        commit = create_purchase_commitment(PurchaseCommitmentPayload(part_id=part.id, quantity=50, expected_arrival_date=date(2026, 9, 1),), db,)
        result = update_purchase_commitment_status(commit["id"], PurchaseCommitmentStatusPayload(status="ARRIVED"), db,)
        assert result["status"] == "ARRIVED"

def test_commitment_arrived_to_planned_rejected():
    with database() as db:
        part = make_part(db, "X", stock=0)
        db.commit()
        commit = create_purchase_commitment(PurchaseCommitmentPayload(part_id=part.id, quantity=50, expected_arrival_date=date(2026, 9, 1),), db,)
        update_purchase_commitment_status(commit["id"], PurchaseCommitmentStatusPayload(status="ARRIVED"), db,)
        with pytest.raises(HTTPException) as exc:
            update_purchase_commitment_status(commit["id"], PurchaseCommitmentStatusPayload(status="PLANNED"), db,)
        assert exc.value.status_code == 409

def test_commitment_planned_to_cancelled_ok():
    with database() as db:
        part = make_part(db, "X", stock=0)
        db.commit()
        commit = create_purchase_commitment(PurchaseCommitmentPayload(part_id=part.id, quantity=50, expected_arrival_date=date(2026, 9, 1),), db,)
        result = update_purchase_commitment_status(commit["id"], PurchaseCommitmentStatusPayload(status="CANCELLED"), db,)
        assert result["status"] == "CANCELLED"

def test_commitment_cancelled_to_planned_rejected():
    with database() as db:
        part = make_part(db, "X", stock=0)
        db.commit()
        commit = create_purchase_commitment(PurchaseCommitmentPayload(part_id=part.id, quantity=50, expected_arrival_date=date(2026, 9, 1),), db,)
        update_purchase_commitment_status(commit["id"], PurchaseCommitmentStatusPayload(status="CANCELLED"), db,)
        with pytest.raises(HTTPException) as exc:
            update_purchase_commitment_status(commit["id"], PurchaseCommitmentStatusPayload(status="PLANNED"), db,)
        assert exc.value.status_code == 409
