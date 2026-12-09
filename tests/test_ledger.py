"""台账保留、竞争、停用与重放的 pytest 用例。"""
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from stage_ledger.ledger import Ledger, LedgerEquipment, RetainRequest
from stage_ledger.scenario import run_scenario, replay_twice

ROOT = Path(__file__).resolve().parent.parent
SCEN = ROOT / "scenarios"


def test_stock1_contention_arrival_order():
    led = Ledger([LedgerEquipment("S", "W", 1)])
    r1 = led.retain(RetainRequest("a", "O1", "W", ["S"]))
    r2 = led.retain(RetainRequest("b", "O2", "W", ["S"]))
    assert (r1.status, r1.equipment_id, r1.seq, r1.stock_after) == \
        ("reserved", "S", 1, 0)
    assert r2.status == "failed" and r2.reason == "no_available_stock"
    assert r2.seq == 2


def test_stock_sufficient_multiple_orders():
    led = Ledger([LedgerEquipment("B", "W", 3)])
    rs = [led.retain(RetainRequest(f"r{i}", f"O{i}", "W", ["B"]))
          for i in range(3)]
    assert all(r.status == "reserved" for r in rs)
    assert [r.stock_after for r in rs] == [2, 1, 0]


def test_stock_drift_between_filter_and_retain():
    led = Ledger([LedgerEquipment("D", "W", 1)])
    led.adjust_stock("D", -1, "外部占用")
    r = led.retain(RetainRequest("d", "O", "W", ["D"]))
    assert r.status == "failed" and r.reason == "no_available_stock"


def test_no_candidate_records_reason():
    led = Ledger()
    r = led.retain(RetainRequest("x", "O", "W", []))
    assert r.status == "failed" and r.reason == "no_candidate"


def test_deactivation_releases_unshipped_keeps_shipped_history():
    led = Ledger([LedgerEquipment("E", "W", 2)])
    led.retain(RetainRequest("h", "OH", "W", ["E"]))
    led.retain(RetainRequest("a", "OA", "W", ["E"]))
    led.ship_order("OH")
    ev = led.deactivate("E")
    assert {x["order_id"] for x in ev["affected_unshipped"]} == {"OA"}
    assert {x["order_id"] for x in ev["unaffected_shipped"]} == {"OH"}
    assert any(r.kind == "deactivation_release" and r.order_id == "OA"
               for r in led.receipts)
    assert any(r.order_id == "OH" and r.status == "reserved"
               for r in led.history_for_order("OH"))


@pytest.mark.parametrize("name", ["acceptance_deactivation",
                                  "acceptance_competition"])
def test_scenario_passes_and_replays_byte_identical(name, tmp_path):
    script = SCEN / f"{name}.json"
    c1 = tmp_path / "run1"
    c2 = tmp_path / "run2"
    result = replay_twice(script, c1, c2)
    assert result["run1"]["passed"], [c for c in result["run1"]["checks"]
                                      if not c["ok"]]
    assert result["replay_identical"]
    # 关键回执文件确实落盘且每行是合法 JSON
    receipts = list((c1 / "receipts").glob("*.jsonl"))
    assert receipts
    for p in receipts:
        for line in p.read_text(encoding="utf-8").splitlines():
            json.loads(line)
