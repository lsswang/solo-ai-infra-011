"""筛选语义与两种布局的 pytest 用例。运行：python -m pytest tests -q"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from stage_ledger.filter_pipeline import collect_results
from stage_ledger.native import build_native
from stage_ledger.oracle import filter_order_python
from stage_ledger.workload import Dataset, Equipment, Order, generate_main


def setup_module(_module):
    build_native()


def _tiny():
    eq = [
        Equipment(id=10, wh=0, cap=2, reg=3, conds=(0, 1)),
        Equipment(id=20, wh=0, cap=1, reg=3, conds=(0,)),
        Equipment(id=30, wh=0, cap=5, reg=1, conds=(0, 1, 2)),
        Equipment(id=40, wh=1, cap=10, reg=0, conds=(0, 1)),
    ]
    orders = [
        Order(0, 0, 1, (0, 1)),
        Order(1, 0, 3, ()),
        Order(2, 1, 1, (0, 1)),
        Order(3, 0, 1, (2,)),
        Order(4, 0, 9, ()),
        Order(5, 0, 1, (99,)),
        Order(6, 0, 1, (0,)),
    ]
    return Dataset("tiny", 100, eq, orders)


EXPECTED = [[30, 10], [30], [40], [30], [], [], [30, 10, 20]]


def test_tiny_oracle_ordering():
    ds = _tiny()
    assert [filter_order_python(ds.equipment, o) for o in ds.orders] == EXPECTED


def test_packed_matches_oracle_and_expected():
    ds = _tiny()
    assert collect_results(ds, "packed") == EXPECTED


def test_strided_matches_packed_and_expected():
    ds = _tiny()
    packed = collect_results(ds, "packed")
    strided = collect_results(ds, "strided")
    assert strided == packed == EXPECTED


def test_empty_conditions_still_warehouse_and_capacity_bound():
    ds = _tiny()
    # 订单1：无条件、need=3，只可能命中 cap>=3 的 30（同库房）
    res = collect_results(ds, "packed")
    assert res[1] == [30]
    # 订单4：need=9 超过全部容量 → 空，且不得用库房1的 40 凑
    assert res[4] == []


def test_main_sample_shape_and_cap():
    ds = generate_main()
    assert len(ds.equipment) == 4096
    assert len(ds.orders) == 65536
    assert all(0 <= len(o.conds) <= 8 for o in ds.orders)
    packed = collect_results(ds, "packed")
    strided = collect_results(ds, "strided")
    total = sum(len(r) for r in packed)
    assert total <= 1_500_000
    assert packed == strided
    # 稀疏与密集并存：至少一张空结果，至少一张结果超过 100
    assert any(len(r) == 0 for r in packed)
    assert any(len(r) > 100 for r in packed)
