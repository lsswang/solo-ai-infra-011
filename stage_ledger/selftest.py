"""不依赖大样例的边界自检：手工构造的筛选次序/库房/容量/空条件用例，
以及台账竞争、库存漂移、停用与出库历史的单元级检查。"""
from __future__ import annotations

from .filter_pipeline import collect_results
from .ledger import Ledger, LedgerEquipment, RetainRequest
from .oracle import filter_order_python
from .workload import Dataset, Equipment, Order


def _tiny_dataset() -> Dataset:
    eq = [
        Equipment(id=10, wh=0, cap=2, reg=3, conds=(0, 1)),
        Equipment(id=20, wh=0, cap=1, reg=3, conds=(0,)),
        Equipment(id=30, wh=0, cap=5, reg=1, conds=(0, 1, 2)),
        Equipment(id=40, wh=1, cap=10, reg=0, conds=(0, 1)),
    ]
    orders = [
        Order(id=0, wh=0, need=1, conds=(0, 1)),   # [30(reg1), 10(reg3,id10)]
        Order(id=1, wh=0, need=3, conds=()),        # 仅 cap>=3：[30]
        Order(id=2, wh=1, need=1, conds=(0, 1)),    # 仅本库房：[40]
        Order(id=3, wh=0, need=1, conds=(2,)),      # [30]
        Order(id=4, wh=0, need=9, conds=()),        # 容量都不足：[]
        Order(id=5, wh=0, need=1, conds=(99,)),     # 无器材含条件99：[]
        Order(id=6, wh=0, need=1, conds=(0,)),      # 同 reg=3 tie 按 id 升序：[30(reg1), 10(id10), 20(id20)]
    ]
    return Dataset(name="tiny", n_cond=100, equipment=eq, orders=orders)


EXPECTED_TINY = [
    [30, 10],
    [30],
    [40],
    [30],
    [],
    [],
    [30, 10, 20],
]


def run_filter_edge_checks() -> list[dict]:
    ds = _tiny_dataset()
    checks = []

    def record(name, ok, detail=""):
        checks.append({"check": name, "ok": bool(ok), "detail": detail})

    oracle = [filter_order_python(ds.equipment, o) for o in ds.orders]
    record("tiny_oracle_expected", oracle == EXPECTED_TINY,
           f"oracle={oracle} expected={EXPECTED_TINY}")

    for layout in ("packed", "strided"):
        got = collect_results(ds, layout)
        record(f"tiny_native_{layout}_vs_oracle", got == oracle,
               f"got={got}")
        record(f"tiny_native_{layout}_exact", got == EXPECTED_TINY,
               f"got={got} expected={EXPECTED_TINY}")
    return checks


def run_ledger_edge_checks() -> list[dict]:
    checks = []

    def record(name, ok, detail=""):
        checks.append({"check": name, "ok": bool(ok), "detail": detail})

    # 1) 同一件库存1：到达顺序仅第一张得货
    led = Ledger([LedgerEquipment(id="S", warehouse="W", capacity=1)])
    r1 = led.retain(RetainRequest("a", "O1", "W", ["S"], qty=1))
    r2 = led.retain(RetainRequest("b", "O2", "W", ["S"], qty=1))
    record("contention_stock1_first_wins",
           r1.status == "reserved" and r1.equipment_id == "S"
           and r1.seq == 1 and r1.stock_after == 0
           and r2.status == "failed" and r2.reason == "no_available_stock"
           and r2.seq == 2,
           f"r1={r1.to_json()} r2={r2.to_json()}")

    # 2) 库存2：多张各自办成
    led2 = Ledger([LedgerEquipment(id="B", warehouse="W", capacity=2)])
    rs = [led2.retain(RetainRequest(f"b{i}", f"OB{i}", "W", ["B"], qty=1))
          for i in range(2)]
    record("stock2_two_orders_both_reserved",
           all(r.status == "reserved" and r.equipment_id == "B" for r in rs)
           and led2.stock["B"] == 0,
           f"stocks={[r.stock_after for r in rs]}")

    # 3) 筛选后库存漂移：外部扣减后按当时库存办理
    led3 = Ledger([LedgerEquipment(id="D", warehouse="W", capacity=1)])
    led3.adjust_stock("D", -1, "外部占用")
    r = led3.retain(RetainRequest("d", "OD", "W", ["D"], qty=1))
    record("drift_uses_current_stock",
           r.status == "failed" and r.reason == "no_available_stock"
           and r.attempts[0]["stock"] == 0, r.to_json())

    # 4) 跨库房候选被防御闸门拒绝，不用其他库房凑齐
    led4 = Ledger([LedgerEquipment(id="X", warehouse="W2", capacity=3)])
    r = led4.retain(RetainRequest("x", "OX", "W1", ["X"], qty=1))
    record("cross_warehouse_rejected",
           r.status == "failed"
           and r.reason in ("cross_warehouse_blocked", "no_available_stock"),
           r.to_json())

    # 5) 停用：未出库释放、已出库保留历史
    led5 = Ledger([LedgerEquipment(id="E", warehouse="W", capacity=2)])
    rh = led5.retain(RetainRequest("h", "OH", "W", ["E"], qty=1))
    ra = led5.retain(RetainRequest("a", "OA", "W", ["E"], qty=1))
    led5.ship_order("OH")
    ev = led5.deactivate("E")
    released = [r for r in led5.receipts if r.kind == "deactivation_release"]
    hist = led5.history_for_order("OH")
    record("deactivate_hits_unshipped_only",
           len(ev["affected_unshipped"]) == 1
           and ev["affected_unshipped"][0]["order_id"] == "OA"
           and len(ev["unaffected_shipped"]) == 1
           and ev["unaffected_shipped"][0]["order_id"] == "OH"
           and len(released) == 1 and released[0].order_id == "OA"
           and any(r.request_id == "h" and r.status == "reserved"
                   for r in hist),
           f"event={ev}")

    # 6) 空候选记录 no_candidate
    led6 = Ledger()
    r = led6.retain(RetainRequest("empty", "OE", "W", [], qty=1))
    record("empty_candidate_reason",
           r.status == "failed" and r.reason == "no_candidate", r.to_json())
    return checks


def run_all_edge_checks() -> tuple[bool, list[dict]]:
    checks = run_filter_edge_checks() + run_ledger_edge_checks()
    ok = all(c["ok"] for c in checks)
    return ok, checks
