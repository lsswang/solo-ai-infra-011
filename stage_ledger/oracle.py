"""只用 Python 逐项判断的参考实现（oracle）。

它是正确性的唯一裁决者：对每张订单遍历全部器材，逐条执行
“库房相等 / 容量足够 / 订单条件被器材条件集合包含”三个判断，
收集后按 (库房内登记次序 reg, 器材编号 id) 排序。

同一热循环也作为六倍吞吐比较中的 Python 基线：计时覆盖
Python 入参整理、逐项判断、排序与全部输出消费（校验和折叠）。
"""
from __future__ import annotations

import time
from array import array
from typing import Iterator

from .workload import (Dataset, Equipment, Order, fold_frame,
                       MAX_COND_PER_ORDER)


def filter_order_python(equipment: list[Equipment], order: Order) -> list[int]:
    """对象级参考筛选，返回有序器材编号列表（供小规模测试/场景使用）。"""
    conds = order.conds
    matched: list[tuple[int, int]] = []
    for e in equipment:  # 逐项判断，不做任何索引/位图优化
        if e.wh != order.wh:
            continue
        if e.cap < order.need:
            continue
        e_conds = e.conds
        ok = True
        for c in conds:
            if c not in e_conds:
                ok = False
                break
        if ok:
            matched.append((e.reg, e.id))
    matched.sort()  # (reg 升序, id 升序)
    return [eid for _reg, eid in matched]


def _decode_order_conds(ow_conds: array, off: array | None,
                        oi: int, layout: str) -> list[int]:
    if layout == "packed":
        return [ow_conds[k] for k in range(off[oi], off[oi + 1])]  # type: ignore[index]
    base = oi * MAX_COND_PER_ORDER
    conds: list[int] = []
    for k in range(MAX_COND_PER_ORDER):
        c = ow_conds[base + k]
        if c < 0:
            break
        conds.append(c)
    return conds


def py_iter_frames(ds: Dataset, layout: str = "packed"
                   ) -> Iterator[tuple[int, list[int]]]:
    """主样例规模的逐项判断热循环，按帧协议产出 (订单号, 有序 id 列表)。"""
    e_id = [e.id for e in ds.equipment]
    e_wh = [e.wh for e in ds.equipment]
    e_cap = [e.cap for e in ds.equipment]
    e_reg = [e.reg for e in ds.equipment]
    e_conds = [set(e.conds) for e in ds.equipment]
    n_eq = len(ds.equipment)
    n_ord = len(ds.orders)

    if layout == "packed":
        owh, ocap, off, ocond = ds.order_arrays_packed()
    elif layout == "strided":
        owh, ocap, ocond = ds.order_arrays_strided()
        off = None
    else:
        raise ValueError(layout)

    for oi in range(n_ord):
        w = owh[oi]
        need = ocap[oi]
        conds = _decode_order_conds(ocond, off, oi, layout)

        matched: list[tuple[int, int]] = []
        for i in range(n_eq):  # 逐项判断全部 4096 个器材
            if e_wh[i] != w or e_cap[i] < need:
                continue
            cs = e_conds[i]
            ok = True
            for c in conds:
                if c not in cs:
                    ok = False
                    break
            if ok:
                matched.append((e_reg[i], e_id[i]))
        matched.sort()
        yield oi, [eid for _r, eid in matched]


def oracle_dump(ds: Dataset, bin_path) -> dict:
    """把 oracle 的全部合格集合与顺序写成裸 uint32 帧文件。"""
    words = array("I")
    total_ids = 0
    h = 0
    t0 = time.perf_counter()
    for oi, ids in py_iter_frames(ds, "packed"):
        words.append(oi)
        words.append(len(ids))
        words.extend(ids)
        total_ids += len(ids)
        h = fold_frame(h, oi, ids)
    elapsed = time.perf_counter() - t0
    with open(bin_path, "wb") as f:
        words.tofile(f)
    return {"orders": len(ds.orders), "result_ids": total_ids,
            "checksum": h, "words": len(words), "elapsed_s": elapsed,
            "path": str(bin_path)}


def py_timed_pass(ds: Dataset, layout: str) -> tuple[float, int, int]:
    """Python 基线完整一趟（含入参整理、判断、排序、消费）。

    返回 (耗时秒, 校验和, 结果编号总数)。
    """
    t0 = time.perf_counter()
    h = 0
    total = 0
    for oi, ids in py_iter_frames(ds, layout):
        h = fold_frame(h, oi, ids)
        total += len(ids)
    elapsed = time.perf_counter() - t0
    return elapsed, h, total
