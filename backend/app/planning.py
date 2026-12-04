from __future__ import annotations

from collections import defaultdict, deque
from datetime import date, datetime, time, timedelta
from math import floor

from sqlalchemy import and_, delete, func, insert, or_, select
from sqlalchemy.orm import Session, selectinload

from .models import (
    ExternalProcessingBatch, InventoryItem, ProductionAllocation, ProductionCalendarException,
    ProductionMaterialReservation, ProductionRun, ProductionSetting, ProductBomItem,
    PurchaseCommitment, SalesOrder, SalesOrderItem,
)
from .services import RESERVATION_STATUSES, rebalance_product_reservations, serial_batch

SECONDS_PER_DAY = 86400.0
PARALLEL_IMPROVEMENT_THRESHOLD = 0.05
DEFAULT_WORKING_WEEKDAYS = "1,2,3,4,5"
MAX_CALENDAR_LOOKAHEAD_DAYS = 400
_CALENDAR_HORIZON_DAYS = 1600


class WorkingCalendar:
    """In-memory prefix-sum calendar (O(1) add_duration <-> working_span exact inverse)."""

    def __init__(self, db: Session):
        settings = db.get(ProductionSetting, 1)
        wstr = (settings.working_weekdays if settings else None) or DEFAULT_WORKING_WEEKDAYS
        self._weekdays = {int(d.strip()) for d in wstr.split(",") if d.strip().isdigit() and 1 <= int(d.strip()) <= 7} or {1, 2, 3, 4, 5}
        self._exceptions = {r.exception_date: bool(r.is_working_day) for r in db.scalars(select(ProductionCalendarException)).all()}
        amin = min([date.today(), *self._exceptions.keys()]) if self._exceptions else date.today()
        base = amin - timedelta(days=365)
        self._base_ord = base.toordinal()
        h = max(_CALENDAR_HORIZON_DAYS, (date.today().toordinal() - self._base_ord) + 900)
        self._horizon = h
        is_work, prefix, work_ords, work_ymd, acc = [False] * h, [0] * (h + 1), [], [], 0
        fo, bo, ex, wd = date.fromordinal, self._base_ord, self._exceptions, self._weekdays
        for off in range(h):
            d = fo(bo + off)
            w = ex[d] if d in ex else (d.isoweekday() in wd)
            is_work[off], prefix[off] = w, acc
            if w:
                work_ords.append(off); work_ymd.append((d.year, d.month, d.day)); acc += 1
        prefix[h] = acc
        self._is_work, self._prefix, self._work_ords, self._work_ymd, self._total_work = is_work, prefix, work_ords, work_ymd, acc
        nw, last = [-1] * h, -1
        for off in range(h - 1, -1, -1):
            if is_work[off]:
                last = off
            nw[off] = last
        self._next_work = nw

    def is_working_day(self, day: date) -> bool:
        off = day.toordinal() - self._base_ord
        if 0 <= off < self._horizon:
            return self._is_work[off]
        return self._exceptions[day] if day in self._exceptions else (day.isoweekday() in self._weekdays)

    def next_working_day(self, day: date) -> date:
        off = day.toordinal() - self._base_ord + 1
        if 0 <= off < self._horizon and self._next_work[off] != -1:
            return date.fromordinal(self._base_ord + self._next_work[off])
        for _ in range(MAX_CALENDAR_LOOKAHEAD_DAYS):
            day += timedelta(days=1)
            if self.is_working_day(day):
                return day
        return day

    def _to_w(self, dt: datetime) -> float:
        off = dt.date().toordinal() - self._base_ord
        secs = dt.hour * 3600 + dt.minute * 60 + dt.second + dt.microsecond / 1_000_000.0
        if 0 <= off < self._horizon:
            base = float(self._prefix[off])
            return base + secs / SECONDS_PER_DAY if self._is_work[off] else base
        if off < 0:
            return 0.0
        extra, d, target = 0.0, date.fromordinal(self._base_ord + self._horizon), dt.date()
        while d < target:
            if self.is_working_day(d):
                extra += 1.0
            d += timedelta(days=1)
        if self.is_working_day(target):
            extra += secs / SECONDS_PER_DAY
        return float(self._total_work) + extra

    def _from_w(self, w: float) -> datetime:
        w = max(float(w), 0.0)
        idx = int(w)
        frac = w - idx
        if frac < 1e-11:
            frac = 0.0
        elif 1.0 - frac < 1e-10:
            idx += 1; frac = 0.0
        if idx < len(self._work_ymd):
            y, m, d = self._work_ymd[idx]
            if frac == 0.0:
                return datetime(y, m, d)
            tus = int(round(frac * 86_400_000_000))
            if tus >= 86_400_000_000:
                tus -= 86_400_000_000
                if idx + 1 < len(self._work_ymd):
                    y, m, d = self._work_ymd[idx + 1]
                else:
                    nd = date(y, m, d) + timedelta(days=1)
                    y, m, d = nd.year, nd.month, nd.day
            sec, us = divmod(tus, 1_000_000); h, sec = divmod(sec, 3600); mi, s = divmod(sec, 60)
            return datetime(y, m, d, h, mi, s, us)
        rem, d = idx - len(self._work_ords), date.fromordinal(self._base_ord + self._horizon)
        for _ in range(MAX_CALENDAR_LOOKAHEAD_DAYS):
            if self.is_working_day(d):
                if rem == 0:
                    return datetime.combine(d, time.min) + timedelta(days=frac)
                rem -= 1
            d += timedelta(days=1)
        return datetime.combine(d, time.min) + timedelta(days=frac)

    def add_duration(self, start_at: datetime, production_days: float) -> datetime:
        return start_at if float(production_days) <= 1e-9 else self._from_w(self._to_w(start_at) + float(production_days))

    def snap_to_working(self, start: datetime) -> datetime:
        off = start.date().toordinal() - self._base_ord
        if 0 <= off < self._horizon:
            if self._is_work[off]:
                return start
            nw = self._next_work[off]
            if nw != -1:
                return datetime.combine(date.fromordinal(self._base_ord + nw), start.time())
        for _ in range(MAX_CALENDAR_LOOKAHEAD_DAYS):
            if self.is_working_day(start.date()):
                return start
            start = datetime.combine(start.date() + timedelta(days=1), start.time())
        return start

    def working_span(self, start: datetime, end: datetime) -> float:
        return 0.0 if end <= start else max(self._to_w(end) - self._to_w(start), 0.0)

    def non_working_dates_in_span(self, start: datetime, end: datetime) -> list[str]:
        last = max(start.date(), (end - timedelta(seconds=1) if end > start else start).date())
        res, day = [], start.date()
        while day <= last:
            if not self.is_working_day(day):
                res.append(day.isoformat())
            day += timedelta(days=1)
        return res


class MaterialTimeline:
    def __init__(self, db: Session, now: datetime, reserved_by_part: dict[int, float] | None = None):
        self._now, self._shortage = now, defaultdict(float)
        if reserved_by_part is None:
            reserved_by_part = {pid: float(q) for pid, q in db.execute(select(ProductionMaterialReservation.part_id, func.coalesce(func.sum(ProductionMaterialReservation.quantity), 0)).where(ProductionMaterialReservation.status == "ACTIVE").group_by(ProductionMaterialReservation.part_id)).all()}
        self._stock = {pid: max(float(sq or 0) - reserved_by_part.get(pid, 0.0), 0.0) for pid, sq in db.execute(select(InventoryItem.id, InventoryItem.stock_qty).where(InventoryItem.kind == "PART")).all()}
        raw: dict[int, list[tuple[datetime, float]]] = defaultdict(list)
        for pid, arr, qty in db.execute(select(PurchaseCommitment.part_id, PurchaseCommitment.expected_arrival_at, PurchaseCommitment.quantity).where(PurchaseCommitment.status == "PLANNED")).all():
            raw[pid].append((max(arr or now, now), float(qty)))
        self._commitments = {pid: deque(sorted(lots)) for pid, lots in raw.items()}

    def consume(self, part_id: int, quantity: float) -> datetime | None:
        rem = float(quantity)
        if rem <= 1e-9:
            return self._now
        avail_at, stock = self._now, self._stock.get(part_id, 0.0)
        if stock > 1e-9:
            taken = min(stock, rem); self._stock[part_id] = stock - taken; rem -= taken
        lots = self._commitments.get(part_id)
        while rem > 1e-9 and lots:
            arr, lq = lots[0]
            taken = min(lq, rem); rem -= taken; avail_at = max(avail_at, arr)
            if lq - taken <= 1e-9:
                lots.popleft()
            else:
                lots[0] = (arr, lq - taken)
        if rem > 1e-9:
            self._shortage[part_id] += rem
            return None
        return avail_at

    def shortage_parts(self) -> dict[int, float]:
        return dict(self._shortage)


def is_working_day(db: Session, check_date: date) -> bool:
    return WorkingCalendar(db).is_working_day(check_date)


def calculate_production_end(db: Session, start_at: datetime, quantity: float, daily_capacity: float, calendar: WorkingCalendar | None = None) -> datetime:
    return (calendar or WorkingCalendar(db)).add_duration(start_at, float(quantity) / max(float(daily_capacity or 0), 1e-9))


def _integer_shares(total: int, weights: list[float]) -> list[int]:
    if total <= 0 or not weights:
        return [0 for _ in weights]
    wsum = sum(weights)
    if wsum <= 1e-12:
        s = [0 for _ in weights]; s[0] = total; return s
    raw = [total * w / wsum for w in weights]
    shares = [int(v) for v in raw]
    for idx in sorted(range(len(raw)), key=lambda i: raw[i] - shares[i], reverse=True)[:total - sum(shares)]:
        shares[idx] += 1
    return shares


def _run_dict(run: ProductionRun) -> dict:
    shortages = []
    if run.status == "PLANNED":
        rmap = {r.part_id: float(r.quantity) for r in (run.material_reservations or []) if r.status == "ACTIVE"}
        for c in run.product.bom_components:
            req, res = float(c.quantity) * int(run.planned_quantity), rmap.get(c.part_id, 0.0)
            if res + 1e-9 < req:
                shortages.append({"part_id": c.part_id, "sku": c.part.sku, "name": c.part.name, "unit": c.part.unit, "required_quantity": req, "reserved_quantity": res, "shortage_quantity": req - res})
    return {
        "id": run.id, "run_no": run.run_no, "product_id": run.product_id, "product_sku": run.product.sku,
        "product_name": run.product.name, "unit": run.product.unit,
        "requires_external_processing": bool(run.product.requires_external_processing),
        "external_process_name": run.product.external_process_name or "",
        "line_slot": run.line_slot, "mold_slot": run.mold_slot, "mold_count": max(int(run.product.mold_count or 1), 1),
        "planned_quantity": run.planned_quantity, "produced_quantity": run.produced_quantity,
        "planned_start_at": run.planned_start_at.isoformat(), "planned_end_at": run.planned_end_at.isoformat(),
        "actual_start_at": run.actual_start_at.isoformat() if run.actual_start_at else None,
        "actual_end_at": run.actual_end_at.isoformat() if run.actual_end_at else None,
        "effective_daily_capacity": run.effective_daily_capacity, "schedule_locked": run.schedule_locked,
        "source_type": run.source_type or "ORDER", "notes": run.notes or "", "status": run.status,
        "scrap_quantity": int(run.scrap_quantity or 0), "termination_reason": run.termination_reason or "",
        "terminated_at": run.terminated_at.isoformat() if run.terminated_at else None,
        "workflow_version": int(run.workflow_version or 1), "materials_ready": not shortages, "material_shortages": shortages,
        "allocations": [{
            "id": a.id, "order_item_id": a.order_item_id, "order_id": a.order_item.order_id,
            "order_no": a.order_item.order.order_no, "customer_name": a.order_item.order.customer_name,
            "quantity": a.quantity, "sequence": a.sequence,
            "estimated_completion_at": a.estimated_completion_at.isoformat() if a.estimated_completion_at else None,
        } for a in sorted(run.allocations, key=lambda r: r.sequence)],
    }


def rebuild_material_reservations(db: Session, runs: list | None = None) -> None:
    if runs is None:
        entries = [(r.id, r.planned_start_at, int(r.planned_quantity), r.product) for r in db.scalars(select(ProductionRun).where(ProductionRun.status == "PLANNED").options(selectinload(ProductionRun.product).selectinload(InventoryItem.bom_components).selectinload(ProductBomItem.part)).order_by(ProductionRun.planned_start_at, ProductionRun.id)).all()]
    else:
        entries = sorted([r if isinstance(r, tuple) else (r.id, r.planned_start_at, int(r.planned_quantity), r.product) for r in runs], key=lambda x: (x[1], x[0]))
    rids = [rid for rid, _, _, _ in entries]
    rf = or_(ProductionMaterialReservation.status == "ACTIVE", ProductionMaterialReservation.production_run_id.in_(rids)) if rids else (ProductionMaterialReservation.status == "ACTIVE")
    existing = {(r.production_run_id, r.part_id): r for r in db.scalars(select(ProductionMaterialReservation).where(rf)).all()}
    pstock, active_pairs, new_rows, now_dt = {}, set(), [], datetime.now()
    for rid, _, rqty, rprod in entries:
        for c in rprod.bom_components:
            req, part = float(c.quantity) * rqty, c.part
            stk = pstock.setdefault(part.id, float(part.stock_qty))
            alloc = min(req, max(stk, 0.0))
            pair = (rid, part.id)
            resv = existing.get(pair)
            if alloc <= 1e-9:
                if resv is not None:
                    resv.quantity, resv.status = 0.0, "RELEASED"
                continue
            active_pairs.add(pair)
            if resv is None:
                new_rows.append({"production_run_id": rid, "part_id": part.id, "quantity": alloc, "status": "ACTIVE", "created_at": now_dt, "updated_at": now_dt})
            else:
                resv.quantity, resv.status = alloc, "ACTIVE"
            pstock[part.id] = stk - alloc
    for pair, resv in existing.items():
        if resv.status == "ACTIVE" and pair not in active_pairs:
            resv.quantity, resv.status = 0.0, "RELEASED"
    if new_rows:
        db.execute(insert(ProductionMaterialReservation), new_rows)
    db.flush()


def _run_load_options():
    return (
        selectinload(ProductionRun.product).selectinload(InventoryItem.bom_components).selectinload(ProductBomItem.part),
        selectinload(ProductionRun.allocations).selectinload(ProductionAllocation.order_item).selectinload(SalesOrderItem.order),
        selectinload(ProductionRun.material_reservations),
    )


def list_production_runs(db: Session, status: str | None = None) -> list[dict]:
    q = select(ProductionRun).options(*_run_load_options())
    if status:
        q = q.where(ProductionRun.status == status.upper())
    return [_run_dict(r) for r in db.scalars(q.order_by(ProductionRun.planned_start_at, ProductionRun.id)).all()]


def load_production_run_dict(db: Session, run_id: int) -> dict | None:
    r = db.scalar(select(ProductionRun).where(ProductionRun.id == run_id).options(*_run_load_options()))
    return _run_dict(r) if r else None


def _finish_for_resources(calendar: WorkingCalendar, resources: list[dict], quantity: float) -> datetime:
    if not resources:
        raise ValueError("至少需要一个生产资源")
    events = sorted((calendar._to_w(r["start"]), float(r["rate"])) for r in resources)
    rem, rate, pw, i, n = float(quantity), 0.0, events[0][0], 0, len(events)
    while i < n:
        w = events[i][0]
        if w > pw and rate > 1e-12:
            prod = rate * (w - pw)
            if rem <= prod + 1e-9:
                return calendar._from_w(pw + rem / rate)
            rem -= prod
        pw = w
        while i < n and abs(events[i][0] - w) <= 1e-11:
            rate += events[i][1]; i += 1
    return calendar._from_w(pw + rem / max(rate, 1e-9))


def _choose_resources(calendar: WorkingCalendar, product_id: int, daily_capacity: int, quantity: float, now: datetime, line_available: dict[int, datetime], mold_available: dict[tuple[int, int], datetime], mold_count: int, line_count: int, earliest_start: datetime | None = None) -> tuple[list[dict], datetime] | None:
    ec = float(daily_capacity)
    if ec <= 0:
        return None
    fs = max(now, earliest_start or now)
    lslots = sorted((calendar.snap_to_working(max(fs, line_available.get(s, now))), s) for s in range(1, max(int(line_count), 1) + 1))
    mslots = sorted((calendar.snap_to_working(max(fs, mold_available.get((product_id, s), now))), s) for s in range(1, max(int(mold_count), 1) + 1))
    kmax = min(len(lslots), len(mslots))
    if kmax == 0:
        return None
    pairs = sorted(({"line_slot": lslots[i][1], "mold_slot": mslots[i][1], "start": max(lslots[i][0], mslots[i][0]), "rate": ec, "effective_capacity": ec} for i in range(kmax)), key=lambda r: (r["start"], r["line_slot"], r["mold_slot"]))
    sel = [pairs[0]]
    cur_fin = _finish_for_resources(calendar, sel, quantity)
    for cand in pairs[1:]:
        if cand["start"] >= cur_fin:
            break
        trial = sel + [cand]
        tf = _finish_for_resources(calendar, trial, quantity)
        if (cur_fin - tf).total_seconds() / max((cur_fin - now).total_seconds(), 1.0) < PARALLEL_IMPROVEMENT_THRESHOLD:
            break
        sel, cur_fin = trial, tf
    return sel, cur_fin


def _allocate_supply(db: Session, calendar: WorkingCalendar, runs: list, demands: list[dict], out_rows: list[dict] | None = None) -> None:
    if not runs or not demands:
        return
    nruns = [r if isinstance(r, tuple) else (r.id, r.planned_start_at, r.planned_end_at, float(r.effective_daily_capacity)) for r in runs]
    events = sorted({r[1] for r in nruns} | {r[2] for r in nruns})
    rem = {d["line"].id: int(d["quantity"]) for d in demands}
    di, aqty, aeta, carry = 0, defaultdict(float), {}, 0.0
    for istart, iend in zip(events, events[1:]):
        if di >= len(demands):
            break
        span = calendar.working_span(istart, iend)
        if span <= 1e-11:
            continue
        active = [r for r in nruns if r[1] <= istart and r[2] >= iend]
        if not active:
            continue
        tot_r = sum(r[3] for r in active)
        avail, cursor = tot_r * span + carry, 0.0
        while di < len(demands):
            l = demands[di]["line"]
            needed, rcap = rem[l.id], avail - cursor
            if rcap <= 1e-9:
                break
            prod = needed if needed <= rcap + 1e-6 else floor(rcap + 1e-9)
            if prod <= 0:
                break
            cursor += prod
            comp = min(calendar.add_duration(istart, max(cursor - carry, 0.0) / tot_r), iend)
            for r, sh in zip(active, _integer_shares(prod, [r[3] for r in active])):
                if sh > 0:
                    aqty[(r[0], l.id)] += sh; aeta[(r[0], l.id)] = comp
            rem[l.id] = needed - prod
            if rem[l.id] <= 0:
                l.estimated_completion_at = comp; di += 1
        carry = max(avail - cursor, 0.0) if di < len(demands) else 0.0
    seq_by_item, now_dt = {d["line"].id: i + 1 for i, d in enumerate(demands)}, datetime.now()
    rows = [{"production_run_id": rid, "order_item_id": oiid, "quantity": int(q), "sequence": seq_by_item[oiid], "estimated_completion_at": aeta[(rid, oiid)], "created_at": now_dt} for (rid, oiid), q in aqty.items() if int(q) > 0]
    if out_rows is not None:
        out_rows.extend(rows)
    elif rows:
        db.execute(insert(ProductionAllocation), rows)


def acquire_planner_lock(db: Session) -> ProductionSetting:
    sq = select(ProductionSetting).where(ProductionSetting.id == 1)
    if db.bind and db.bind.dialect.name != "sqlite":
        sq = sq.with_for_update()
    s = db.scalar(sq)
    if s is None:
        s = ProductionSetting(id=1, line_count=1); db.add(s); db.flush()
    return s


def _recalculate_plan_impl(db: Session, now: datetime, skip_rebuild_auto: bool = False) -> dict:
    settings = acquire_planner_lock(db)
    db.flush()
    line_count, cal = max(int(settings.line_count or 1), 1), WorkingCalendar(db)
    active_orders = db.scalars(select(SalesOrder).where(SalesOrder.status.in_(RESERVATION_STATUSES)).options(selectinload(SalesOrder.items).selectinload(SalesOrderItem.product).selectinload(InventoryItem.bom_components).selectinload(ProductBomItem.part)).order_by(SalesOrder.required_date, SalesOrder.order_date, SalesOrder.id)).all()
    pids = {l.product_id for o in active_orders for l in o.items}
    if pids:
        rebalance_product_reservations(db, pids)
    if not skip_rebuild_auto:
        pl_ids = db.scalars(select(ProductionRun.id).where(ProductionRun.status == "PLANNED", ProductionRun.schedule_locked.is_(False), ProductionRun.source_type == "ORDER")).all()
        if pl_ids:
            db.execute(delete(ProductionMaterialReservation).where(ProductionMaterialReservation.production_run_id.in_(pl_ids)))
            db.execute(delete(ProductionAllocation).where(ProductionAllocation.production_run_id.in_(pl_ids)))
            db.execute(delete(ProductionRun).where(ProductionRun.id.in_(pl_ids)))
    db.flush()
    prods_by_id: dict[int, InventoryItem] = {}
    for o in active_orders:
        o.estimated_completion_at, o.eta_calculated_at, o.eta_reliable, o.eta_note = None, now, False, ""
        for l in o.items:
            prods_by_id[l.product_id] = l.product
            l.pipeline_quantity = 0
            l.production_required_quantity = max(int(l.quantity) - int(l.shipped_quantity or 0) - int(l.reserved_quantity or 0) + int(l.replacement_pending_quantity or 0), 0)
            l.estimated_completion_at = now if l.production_required_quantity <= 1e-9 else None
            l.eta_reliable = l.production_required_quantity <= 1e-9
            l.eta_note = "成品库存已预留" if l.eta_reliable else ""
    raw_dated, undated, semi_pool = defaultdict(list), defaultdict(float), {pid: float(prods_by_id[pid].semi_finished_qty or 0) for pid in pids}
    for pid, q, rq, sq, exp in db.execute(select(ExternalProcessingBatch.product_id, ExternalProcessingBatch.quantity, ExternalProcessingBatch.returned_quantity, ExternalProcessingBatch.scrap_quantity, ExternalProcessingBatch.expected_return_at).where(ExternalProcessingBatch.quantity > (ExternalProcessingBatch.returned_quantity + ExternalProcessingBatch.scrap_quantity))).all():
        rem = float(q) - float(rq or 0) - float(sq or 0)
        if rem > 0:
            raw_dated[pid].append((max(exp, now), rem)) if exp is not None else undated.__setitem__(pid, undated[pid] + rem)
    dated_lots = {pid: deque(sorted(lots)) for pid, lots in raw_dated.items()}
    pinfo: dict[int, dict] = {}
    for o in active_orders:
        for l in o.items:
            req = int(l.production_required_quantity or 0)
            if req <= 0:
                continue
            info, cov, lots = {"dated": 0.0, "undated": 0.0, "semi": 0.0, "production": 0.0, "eta": None}, 0.0, dated_lots.get(l.product_id)
            while lots and cov < req:
                arr, lq = lots[0]; tk = min(lq, req - cov); cov += tk; info["dated"] += tk
                info["eta"] = arr if info["eta"] is None else max(info["eta"], arr)
                lots.popleft() if lq - tk <= 1e-9 else lots.__setitem__(0, (arr, lq - tk))
            for key, pool in (("undated", undated), ("semi", semi_pool)):
                if cov < req and pool.get(l.product_id, 0) > 0:
                    tk = min(pool[l.product_id], req - cov); pool[l.product_id] -= tk; info[key] += tk; cov += tk
            l.pipeline_quantity, info["production"] = int(cov), max(req - cov, 0)
            l.production_required_quantity = int(info["production"])
            pinfo[l.id] = info
    fixed_runs = db.scalars(select(ProductionRun).where(or_(ProductionRun.status == "RUNNING", and_(ProductionRun.status == "PLANNED", ProductionRun.schedule_locked.is_(True)))).options(selectinload(ProductionRun.allocations), selectinload(ProductionRun.product).selectinload(InventoryItem.bom_components).selectinload(ProductBomItem.part)).order_by(ProductionRun.planned_start_at, ProductionRun.id)).all()
    act_req = {l.id: int(l.production_required_quantity or 0) for o in active_orders for l in o.items}
    kept, fixed_by_end = defaultdict(int), sorted(fixed_runs, key=lambda r: (r.planned_end_at, r.id))
    for r in fixed_by_end:
        for a in sorted(r.allocations, key=lambda x: x.sequence):
            cap = max(act_req.get(a.order_item_id, 0) - kept.get(a.order_item_id, 0), 0)
            if cap <= 0:
                r.allocations.remove(a); db.delete(a); continue
            if int(a.quantity) > cap:
                a.quantity = cap
            kept[a.order_item_id] += int(a.quantity)
    db.flush()
    alloc_by_line, lines_by_prod = defaultdict(float), defaultdict(list)
    for r in fixed_runs:
        for a in r.allocations:
            alloc_by_line[a.order_item_id] += float(a.quantity)
    for o in active_orders:
        for l in o.items:
            if float(l.production_required_quantity or 0) > 1e-9:
                lines_by_prod[l.product_id].append(l)
    for r in fixed_by_end:
        rsup = max(int(r.planned_quantity) - sum(int(a.quantity) for a in r.allocations), 0)
        if rsup <= 0:
            continue
        seq = max((a.sequence for a in r.allocations), default=0) + 1
        ab_map = {a.order_item_id: a for a in r.allocations}
        for l in lines_by_prod.get(r.product_id, ()):
            if rsup <= 0:
                break
            q = min(max(int(l.production_required_quantity or 0) - int(alloc_by_line.get(l.id, 0)), 0), rsup)
            if q <= 0:
                continue
            a = ab_map.get(l.id)
            if a is None:
                a = ProductionAllocation(production_run=r, order_item_id=l.id, quantity=q, sequence=seq, estimated_completion_at=r.planned_end_at)
                db.add(a); ab_map[l.id] = a; seq += 1
            else:
                a.quantity, a.estimated_completion_at = int(a.quantity) + q, r.planned_end_at
            alloc_by_line[l.id] += q; rsup -= q
    db.flush()
    run_alloc, run_eta, dems_by_prod = defaultdict(float), {}, defaultdict(list)
    for r in fixed_runs:
        for a in r.allocations:
            run_alloc[a.order_item_id] += float(a.quantity)
            if a.estimated_completion_at:
                run_eta[a.order_item_id] = max(run_eta.get(a.order_item_id, a.estimated_completion_at), a.estimated_completion_at)
    for o in active_orders:
        for l in o.items:
            rem = max(float(l.production_required_quantity) - run_alloc.get(l.id, 0), 0)
            if rem <= 1e-9:
                if l.production_required_quantity > 1e-9:
                    l.estimated_completion_at, l.eta_reliable, l.eta_note = run_eta.get(l.id), bool(run_eta.get(l.id)), "已由人工排期或生产中批次覆盖"
                continue
            dems_by_prod[l.product_id].append({"line": l, "order": o, "quantity": rem})
    line_av, mold_av, f_stk, f_res = defaultdict(lambda: now), defaultdict(lambda: now), {}, defaultdict(float)
    for r in fixed_runs:
        ls, ms = max(int(r.line_slot or 1), 1), max(int(r.mold_slot or 1), 1)
        line_av[ls] = max(line_av[ls], r.planned_end_at)
        mold_av[(r.product_id, ms)] = max(mold_av[(r.product_id, ms)], r.planned_end_at)
        if r.status == "PLANNED":
            for c in r.product.bom_components:
                av = f_stk.setdefault(c.part.id, float(c.part.stock_qty))
                al = min(float(c.quantity) * int(r.planned_quantity), max(av, 0.0))
                if al > 1e-9:
                    f_stk[c.part.id] = av - al; f_res[c.part.id] += al
    tl = MaterialTimeline(db, now, reserved_by_part=f_res)
    shortage_p, missing_bom_p = set(), {pid for pid, ds in dems_by_prod.items() if not ds[0]["line"].product.bom_components}
    porder = sorted(dems_by_prod, key=lambda pid: (dems_by_prod[pid][0]["order"].required_date, dems_by_prod[pid][0]["order"].order_date, dems_by_prod[pid][0]["order"].id, pid))
    planned_batches, tot_runs, unavail = [], 0, []
    for pid in porder:
        ds = dems_by_prod[pid]
        tq, prod = int(sum(r["quantity"] for r in ds)), ds[0]["line"].product
        mat_av: datetime | None = now
        if pid not in missing_bom_p:
            for c in prod.bom_components:
                got = tl.consume(c.part_id, float(c.quantity) * tq)
                if got is None:
                    mat_av = None; shortage_p.add(pid)
                elif mat_av is not None and got > mat_av:
                    mat_av = got
        ch = _choose_resources(cal, pid, int(prod.daily_capacity or 0), tq, now, line_av, mold_av, max(int(prod.mold_count or 1), 1), line_count, earliest_start=mat_av)
        if ch is None:
            unavail.append(pid)
            for d in ds:
                d["line"].eta_note = "未配置可用的产品日产能力"
            continue
        resources, cfin = ch
        pshares = _integer_shares(tq, [res["rate"] * cal.working_span(res["start"], cfin) for res in resources])
        apairs = [(res, q) for res, q in zip(resources, pshares) if q > 0]
        for res, _ in apairs:
            line_av[res["line_slot"]] = mold_av[(pid, res["mold_slot"])] = cfin
        planned_batches.append((pid, ds, apairs, cfin, mat_av)); tot_runs += len(apairs)
    run_nos_l = serial_batch("PR", db, tot_runs)
    run_nos, run_dicts, bspecs, nts = deque(run_nos_l), [], [], datetime.now()
    for pid, ds, apairs, cfin, mat_av in planned_batches:
        specs = []
        for res, pq in apairs:
            rno = run_nos.popleft()
            run_dicts.append({"run_no": rno, "product_id": pid, "line_id": None, "line_slot": res["line_slot"], "mold_id": None, "mold_slot": res["mold_slot"], "planned_quantity": pq, "produced_quantity": 0, "planned_start_at": res["start"], "planned_end_at": cfin, "effective_daily_capacity": res["effective_capacity"], "schedule_locked": False, "source_type": "ORDER", "notes": "", "status": "PLANNED", "scrap_quantity": 0, "termination_reason": "", "terminated_at": None, "workflow_version": 2, "created_at": nts, "updated_at": nts})
            specs.append((rno, res["start"], cfin, res["effective_capacity"], pq))
        bspecs.append((pid, ds, specs, mat_av))
    run_id_by_no = dict(db.execute(select(ProductionRun.run_no, ProductionRun.id).where(ProductionRun.run_no.in_(run_nos_l))).all()) if (run_dicts and (db.execute(insert(ProductionRun), run_dicts) or True)) else {}
    all_allocs, created_entries = [], []
    for pid, ds, specs, mat_av in bspecs:
        prod = ds[0]["line"].product
        rtups = []
        for rno, rs, re_, rc, rq in specs:
            rid = run_id_by_no[rno]
            rtups.append((rid, rs, re_, rc)); created_entries.append((rid, rs, rq, prod))
        _allocate_supply(db, cal, rtups, ds, out_rows=all_allocs)
        rel = pid not in shortage_p and pid not in missing_bom_p
        if pid in missing_bom_p:
            note = "产品未配置 BOM；机器排程 ETA 仅供参考，暂不可承诺"
        elif pid in shortage_p:
            note = "理论机台排期：原材料不足（现有库存加预计到货仍无法覆盖），暂不可承诺"
        elif mat_av is not None and mat_av > now:
            note = f"原材料在途，预计 {mat_av:%m-%d} 到货后可排产"
            for d in ds:
                if d["line"].estimated_completion_at and d["line"].estimated_completion_at < mat_av:
                    d["line"].estimated_completion_at = mat_av
        else:
            note = ""
        for d in ds:
            l = d["line"]
            l.eta_reliable, l.eta_note = rel and bool(l.estimated_completion_at), note or "按当前产能与资源占用模拟"
            if prod.requires_external_processing:
                eld = int(prod.default_external_lead_days or 0)
                if eld > 0:
                    if l.estimated_completion_at:
                        l.estimated_completion_at += timedelta(days=eld)
                    l.eta_note = f"{l.eta_note}；含外协加工周期 {eld} 天"
                else:
                    l.eta_reliable, l.eta_note = False, f"{l.eta_note}；含未配置周期的外协加工工序"
    uset = set(unavail)
    for o in active_orders:
        for l in o.items:
            info = pinfo.get(l.id)
            if not info or (info["dated"] + info["undated"] + info["semi"]) <= 0:
                continue
            if info["production"] <= 0:
                if info["undated"] > 0 or info["semi"] > 0:
                    l.estimated_completion_at, l.eta_reliable = None, False
                    l.eta_note = "半成品待外协送出" if info["semi"] > 0 else "外协在途批次缺少预计回厂时间"
                else:
                    l.estimated_completion_at, l.eta_reliable = info["eta"], bool(info["eta"])
                    l.eta_note = f"外协在途，预计 {info['eta']:%m-%d} 回厂" if info["eta"] else "外协在途"
            else:
                if l.product_id not in uset and info["eta"] is not None and (l.estimated_completion_at is None or l.estimated_completion_at < info["eta"]):
                    l.estimated_completion_at = info["eta"]
                if info["undated"] > 0 or info["semi"] > 0:
                    l.eta_reliable = False
                    l.eta_note = (l.eta_note or "") + ("；" if l.eta_note else "") + ("半成品待外协送出" if info["semi"] > 0 else "外协在途批次缺少预计回厂时间")
    for o in active_orders:
        etas = [l.estimated_completion_at for l in o.items]
        if etas and all(etas):
            o.estimated_completion_at = max(etas)
        o.eta_reliable = bool(o.items) and all(l.eta_reliable for l in o.items)
        o.eta_note = "；".join(dict.fromkeys(l.eta_note for l in o.items if l.eta_note))[:500]
    if all_allocs:
        db.execute(insert(ProductionAllocation), all_allocs)
    db.flush()
    if skip_rebuild_auto:
        rebuild_material_reservations(db)
    else:
        rebuild_material_reservations(db, runs=[(r.id, r.planned_start_at, int(r.planned_quantity), r.product) for r in fixed_runs if r.status == "PLANNED"] + created_entries)
    return {"calculated_at": now.isoformat(), "active_order_count": len(active_orders), "product_demand_count": len(dems_by_prod), "created_run_count": len(run_dicts), "unavailable_product_ids": unavail, "material_shortage_product_ids": sorted(shortage_p), "missing_bom_product_ids": sorted(missing_bom_p)}


def recalculate_production_plan(db: Session, now: datetime | None = None) -> dict:
    return _recalculate_plan_impl(db, now or datetime.now())


def production_demand_summary(db: Session) -> list[dict]:
    rows = db.execute(select(SalesOrderItem.product_id, InventoryItem.sku, InventoryItem.name, InventoryItem.unit, func.coalesce(func.sum(SalesOrderItem.production_required_quantity), 0)).join(SalesOrder, SalesOrder.id == SalesOrderItem.order_id).join(InventoryItem, InventoryItem.id == SalesOrderItem.product_id).where(SalesOrder.status.in_(RESERVATION_STATUSES)).group_by(SalesOrderItem.product_id, InventoryItem.sku, InventoryItem.name, InventoryItem.unit).order_by(InventoryItem.sku)).all()
    sched = dict(db.execute(select(ProductionRun.product_id, func.coalesce(func.sum(ProductionAllocation.quantity), 0)).join(ProductionAllocation, ProductionAllocation.production_run_id == ProductionRun.id).where(ProductionRun.status.in_(("PLANNED", "RUNNING"))).group_by(ProductionRun.product_id)).all())
    return [{"product_id": pid, "sku": sku, "name": nm, "unit": un, "total_production_required": int(tot or 0), "scheduled_quantity": min(int(sched.get(pid, 0)), int(tot or 0)), "unscheduled_quantity": max(int(tot or 0) - int(sched.get(pid, 0)), 0)} for pid, sku, nm, un, tot in rows if int(tot or 0) > 0]


def purchase_requirement_summary(db: Session, shortages_only: bool = True, demands: list[dict] | None = None) -> list[dict]:
    demands = demands if demands is not None else production_demand_summary(db)
    running = dict(db.execute(select(ProductionRun.product_id, func.coalesce(func.sum(ProductionAllocation.quantity), 0)).join(ProductionAllocation, ProductionAllocation.production_run_id == ProductionRun.id).where(ProductionRun.status == "RUNNING").group_by(ProductionRun.product_id)).all())
    unissued = {d["product_id"]: (max(int(d["total_production_required"]) - int(running.get(d["product_id"], 0) or 0), 0), d["name"]) for d in demands}
    unissued = {k: v for k, v in unissued.items() if v[0] > 0}
    if not unissued:
        return []
    req: dict[int, dict] = {}
    for c in db.scalars(select(ProductBomItem).where(ProductBomItem.product_id.in_(unissued)).options(selectinload(ProductBomItem.part))).all():
        ud, pn = unissued[c.product_id]
        row = req.setdefault(c.part_id, {"part_id": c.part_id, "sku": c.part.sku, "name": c.part.name, "unit": c.part.unit, "supply_mode": c.part.supply_mode or "STOCK", "current_stock": float(c.part.stock_qty), "total_required": 0.0, "products": []})
        row["total_required"] += float(c.quantity) * ud
        if pn not in row["products"]:
            row["products"].append(pn)
    res = []
    for row in req.values():
        row["total_required"] = round(row["total_required"], 6)
        row["shortage_quantity"] = round(max(row["total_required"] - row["current_stock"], 0), 6)
        row["involved_products"] = "、".join(row.pop("products")[:5])
        if not shortages_only or row["shortage_quantity"] > 0:
            res.append(row)
    return sorted(res, key=lambda r: (-r["shortage_quantity"], r["sku"]))
