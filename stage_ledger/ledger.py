"""保留台账：按保留请求到达顺序办理，按当时可用库存扣量，出回执。

关键不变量：
- 每张保留请求在处理时刻重新读取 ``stock`` 与器材 ``active`` 状态，
  筛选结果只是候选顺序，不代表办理时仍有货；
- 候选严格来自筛选给出的本库房集合，绝不跨库房凑单；
- 单线程顺序处理：同一器材库存不足时，按到达序号仅靠前的请求得货；
  库存足够时多张请求各自扣量成功；
- 紧急停用只撤销/冻结未出库订单的在途分配并出释放记录；
  已出库订单的历史回执原样保留、可查。
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field, asdict
from pathlib import Path
from typing import Any, Iterable


@dataclass
class LedgerEquipment:
    id: Any
    warehouse: Any
    capacity: int          # 开账容量 = 初始可用库存
    reg: int = 0
    conditions: tuple = ()
    active: bool = True


@dataclass
class Allocation:
    equipment_id: Any
    qty: int
    arrival_seq: int
    active: bool = True


@dataclass
class Receipt:
    """一条台账记录。kind=retention 为保留回执；
    kind=deactivation_release 为停用导致的未出库分配释放。"""
    kind: str
    seq: int | None                 # 保留请求到达台账的顺序号
    request_id: str | None
    order_id: Any
    status: str                     # reserved / failed / released / shipped
    equipment_id: Any = None
    qty: int = 0
    reason: str | None = None
    stock_after: int | None = None
    phase: str = ""
    note: str | None = None
    attempts: list[dict] = field(default_factory=list)

    def to_json(self) -> str:
        return json.dumps(asdict(self), ensure_ascii=False,
                          sort_keys=True, separators=(",", ":"))


@dataclass
class RetainRequest:
    request_id: str
    order_id: Any
    order_warehouse: Any
    candidates: list[Any]           # 筛选结果（已按登记次序排好）
    qty: int = 1
    phase: str = ""


class Ledger:
    def __init__(self, equipments: Iterable[LedgerEquipment] = ()):
        self.eq: dict[Any, LedgerEquipment] = {}
        self.stock: dict[Any, int] = {}
        self.order_warehouse: dict[Any, Any] = {}
        self.order_state: dict[Any, str] = {}  # unshipped / shipped
        self.allocations: dict[Any, list[Allocation]] = {}
        self.receipts: list[Receipt] = []
        self.events: list[dict] = []
        self.arrival_seq = 0
        for e in equipments:
            self.add_equipment(e)

    def add_equipment(self, e: LedgerEquipment) -> None:
        self.eq[e.id] = e
        self.stock[e.id] = int(e.capacity)

    def register_order(self, order_id: Any, warehouse: Any,
                       state: str = "unshipped") -> None:
        self.order_warehouse[order_id] = warehouse
        self.order_state[order_id] = state

    # ------------------------------------------------------------------
    # 库存与停用事件（可发生在筛选之后、保留之前）
    # ------------------------------------------------------------------
    def adjust_stock(self, equipment_id: Any, delta: int,
                     note: str = "") -> dict:
        if equipment_id not in self.stock:
            raise KeyError(f"未知器材 {equipment_id!r}")
        new_stock = self.stock[equipment_id] + int(delta)
        if new_stock < 0:
            raise ValueError(
                f"器材 {equipment_id!r} 库存调整后为负: {new_stock}")
        self.stock[equipment_id] = new_stock
        ev = {"type": "stock_adjust", "equipment_id": equipment_id,
              "delta": int(delta), "stock_after": new_stock, "note": note}
        self.events.append(ev)
        return ev

    def ship_order(self, order_id: Any, note: str = "") -> dict:
        """订单出库：状态置为 shipped，其分配进入历史，停用不再影响它。"""
        self.order_state[order_id] = "shipped"
        ev = {"type": "ship", "order_id": order_id, "note": note,
              "allocations": [
                  {"equipment_id": a.equipment_id, "qty": a.qty,
                   "seq": a.arrival_seq}
                  for a in self.allocations.get(order_id, []) if a.active]}
        self.events.append(ev)
        self.receipts.append(Receipt(
            kind="ship_history", seq=None, request_id=None,
            order_id=order_id, status="shipped",
            equipment_id=None, qty=sum(a.qty for a in
                                       self.allocations.get(order_id, [])
                                       if a.active),
            reason=None, phase="", note=note or "订单已出库，记录归档可查"))
        return ev

    def deactivate(self, equipment_id: Any, note: str = "") -> dict:
        """紧急停用器材：影响所有未出库订单的在途分配；已出库仅留历史。"""
        eq = self.eq.get(equipment_id)
        if eq is None:
            raise KeyError(f"未知器材 {equipment_id!r}")
        eq.active = False
        affected: list[dict] = []
        unaffected_shipped: list[dict] = []
        for order_id, allocs in list(self.allocations.items()):
            state = self.order_state.get(order_id, "unshipped")
            for a in allocs:
                if a.equipment_id != equipment_id or not a.active:
                    continue
                if state == "shipped":
                    # 已出库：历史回执不动，仅在事件中登记为不受影响。
                    unaffected_shipped.append({
                        "order_id": order_id, "equipment_id": equipment_id,
                        "qty": a.qty, "arrival_seq": a.arrival_seq})
                    continue
                # 未出库：撤销该笔在途保留，出具释放记录（剩余调配需重走）。
                a.active = False
                self.receipts.append(Receipt(
                    kind="deactivation_release", seq=a.arrival_seq,
                    request_id=None, order_id=order_id,
                    status="released", equipment_id=equipment_id,
                    qty=a.qty, reason="equipment_deactivated",
                    stock_after=self.stock.get(equipment_id),
                    phase="deactivation",
                    note=note or "器材紧急停用，未出库订单在途分配释放"))
                affected.append({
                    "order_id": order_id, "equipment_id": equipment_id,
                    "qty": a.qty, "arrival_seq": a.arrival_seq})
        ev = {"type": "deactivate", "equipment_id": equipment_id,
              "note": note, "active": False,
              "affected_unshipped": affected,
              "unaffected_shipped": unaffected_shipped}
        self.events.append(ev)
        return ev

    # ------------------------------------------------------------------
    # 保留办理（到达顺序即调用顺序，单线程）
    # ------------------------------------------------------------------
    def retain(self, req: RetainRequest) -> Receipt:
        self.arrival_seq += 1
        seq = self.arrival_seq
        attempts: list[dict] = []

        if not req.candidates:
            return self._failed(req, seq, "no_candidate",
                                "筛选结果为空：本库房无满足条件/容量的器材",
                                attempts)

        for cid in req.candidates:
            eq = self.eq.get(cid)
            if eq is None:
                attempts.append({"equipment_id": cid, "ok": False,
                                 "reason": "unknown_equipment"})
                continue
            if not eq.active:
                attempts.append({"equipment_id": cid, "ok": False,
                                 "reason": "inactive",
                                 "stock": self.stock.get(cid)})
                continue
            if eq.warehouse != req.order_warehouse:
                # 防御性闸门：筛选本已按库房过滤，这里绝不跨库房凑单。
                attempts.append({"equipment_id": cid, "ok": False,
                                 "reason": "cross_warehouse_rejected",
                                 "warehouse": eq.warehouse,
                                 "order_warehouse": req.order_warehouse})
                continue
            stock = self.stock.get(cid, 0)
            if stock < req.qty:
                attempts.append({"equipment_id": cid, "ok": False,
                                 "reason": "stock_exhausted",
                                 "stock": stock, "qty": req.qty})
                continue

            # 原子扣量（单线程顺序办理，无需锁）。
            self.stock[cid] = stock - req.qty
            alloc = Allocation(equipment_id=cid, qty=req.qty,
                               arrival_seq=seq)
            self.allocations.setdefault(req.order_id, []).append(alloc)
            receipt = Receipt(
                kind="retention", seq=seq, request_id=req.request_id,
                order_id=req.order_id, status="reserved",
                equipment_id=cid, qty=req.qty, reason=None,
                stock_after=self.stock[cid], phase=req.phase,
                attempts=attempts + [{"equipment_id": cid, "ok": True,
                                       "reason": "reserved",
                                       "stock_after": self.stock[cid]}])
            self.receipts.append(receipt)
            return receipt

        # 所有候选都没办成：按尝试明细归纳原因，记录未办理原因。
        reasons = {a["reason"] for a in attempts}
        if reasons == {"inactive"} or all(
                a["reason"] == "inactive" for a in attempts):
            reason = "all_candidates_deactivated"
            msg = "候选器材均已停用，本库房无可用替代"
        elif any(a["reason"] == "cross_warehouse_rejected"
                 for a in attempts) and not (
                reasons - {"cross_warehouse_rejected"}):
            reason = "cross_warehouse_blocked"
            msg = "候选均不属于订单库房，禁止跨库房凑齐"
        else:
            reason = "no_available_stock"
            msg = "候选器材当前可用库存均不足"
        return self._failed(req, seq, reason, msg, attempts)

    def _failed(self, req: RetainRequest, seq: int, reason: str,
                message: str, attempts: list[dict]) -> Receipt:
        rec = Receipt(
            kind="retention", seq=seq, request_id=req.request_id,
            order_id=req.order_id, status="failed",
            equipment_id=None, qty=req.qty, reason=reason,
            stock_after=None, phase=req.phase, note=message,
            attempts=attempts)
        self.receipts.append(rec)
        return rec

    # ------------------------------------------------------------------
    # 输出与历史查询
    # ------------------------------------------------------------------
    def retention_receipts(self, phase: str | None = None) -> list[Receipt]:
        return [r for r in self.receipts
                if r.kind == "retention" and (phase is None or r.phase == phase)]

    def history_for_order(self, order_id: Any) -> list[Receipt]:
        return [r for r in self.receipts if r.order_id == order_id]

    def history_for_equipment(self, equipment_id: Any) -> list[Receipt]:
        return [r for r in self.receipts
                if r.equipment_id == equipment_id
                or any(a.get("equipment_id") == equipment_id
                       for a in r.attempts)]

    def write_receipts_jsonl(self, path: str | Path,
                              receipts: Iterable[Receipt] | None = None
                              ) -> Path:
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        rs = self.receipts if receipts is None else list(receipts)
        with open(path, "w", encoding="utf-8") as f:
            for r in rs:
                f.write(r.to_json() + "\n")
        return path

    def write_events_jsonl(self, path: str | Path) -> Path:
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            for ev in self.events:
                f.write(json.dumps(ev, ensure_ascii=False,
                                   sort_keys=True, separators=(",", ":"))
                        + "\n")
        return path
