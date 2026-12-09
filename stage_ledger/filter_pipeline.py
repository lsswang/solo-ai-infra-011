"""筛选流水线：Python 入参整理 → 原生分块筛选 → 逐块消费/核对/落盘。

计时口径（bench 与验收一致）：一次完整 pass 的墙钟时间包含
Python 侧扁平数组整理、原生会话建立、全部跨边界块调用、
以及全部输出帧的解析消费；大输出始终分块，不整体物化。
"""
from __future__ import annotations

import json
import time
from array import array
from pathlib import Path

from . import native as nat
from .workload import (Dataset, fold_buffer, fold_frame,
                       iter_order_frames_from_bin, MAX_COND_PER_ORDER)


def _layout_const(layout: str) -> int:
    if layout == "packed":
        return nat.LAYOUT_PACKED
    if layout == "strided":
        return nat.LAYOUT_STRIDED
    raise ValueError(f"未知布局 {layout!r}")


def native_checksum_pass(ds: Dataset, layout: str,
                         block_words: int = 1 << 18) -> dict:
    """完整原生一趟，输出只做校验和折叠（基准计时用，内存恒定）。"""
    layout_c = _layout_const(layout)

    t_start = time.perf_counter()
    t0 = time.perf_counter()
    eq_arrays = ds.equipment_arrays()
    if layout == "packed":
        owh, ocap, ooff, ocond = ds.order_arrays_packed()
        stride = 0
    else:
        owh, ocap, ocond = ds.order_arrays_strided(MAX_COND_PER_ORDER)
        ooff = None
        stride = MAX_COND_PER_ORDER
    t_marshal = time.perf_counter() - t0

    t0 = time.perf_counter()
    session = nat.NativeSession(*eq_arrays, n_cond=ds.n_cond)
    t_create = time.perf_counter() - t0

    h = 0
    total_ids = 0
    n_blocks = 0
    t_kernel = 0.0
    t_consume = 0.0
    try:
        for buf, used in nat.block_stream(
                session, layout_c, stride, owh, ocap, ooff, ocond,
                len(ds.orders), block_words=block_words):
            n_blocks += 1
            tk0 = time.perf_counter()
            # process 已在 block_stream 内完成；这里无法单独抠出调用时间，
            # 故 kernel 时间在下方会话级统计（见 native_timed_blocks）。
            tc0 = time.perf_counter()
            h, block_ids = fold_buffer(h, buf, used)
            t_consume += time.perf_counter() - tc0
            total_ids += block_ids
    finally:
        session.close()

    elapsed = time.perf_counter() - t_start
    return {
        "layout": layout,
        "elapsed_s": elapsed,
        "marshal_s": t_marshal,
        "create_s": t_create,
        "consume_s": t_consume,
        "checksum": h,
        "result_ids": total_ids,
        "blocks": n_blocks,
    }


def native_timed_blocks(ds: Dataset, layout: str,
                        block_words: int = 1 << 18) -> dict:
    """与 native_checksum_pass 相同，但单独计量跨边界调用时间。"""
    layout_c = _layout_const(layout)
    eq_arrays = ds.equipment_arrays()
    if layout == "packed":
        owh, ocap, ooff, ocond = ds.order_arrays_packed()
        stride = 0
    else:
        owh, ocap, ocond = ds.order_arrays_strided(MAX_COND_PER_ORDER)
        ooff = None
        stride = MAX_COND_PER_ORDER

    session = nat.NativeSession(*eq_arrays, n_cond=ds.n_cond)
    h = 0
    total_ids = 0
    n_blocks = 0
    t_call = 0.0
    t_consume = 0.0
    out = (nat.ctypes.c_uint32 * block_words)()
    begin = 0
    try:
        while begin < len(ds.orders):
            t0 = time.perf_counter()
            used, nxt = session.process(
                layout_c, stride, owh, ocap, ooff, ocond,
                begin, len(ds.orders), out)
            t_call += time.perf_counter() - t0
            tc0 = time.perf_counter()
            h, block_ids = fold_buffer(h, out, used)
            t_consume += time.perf_counter() - tc0
            total_ids += block_ids
            n_blocks += 1
            begin = nxt
    finally:
        session.close()
    return {"call_s": t_call, "consume_s": t_consume,
            "checksum": h, "result_ids": total_ids, "blocks": n_blocks}


def collect_results(ds: Dataset, layout: str = "packed"
                    ) -> list[list[int]]:
    """小规模数据集：返回每张订单的有序合格器材 id（测试/场景用）。"""
    layout_c = _layout_const(layout)
    eq_arrays = ds.equipment_arrays()
    if layout == "packed":
        owh, ocap, ooff, ocond = ds.order_arrays_packed()
        stride = 0
    else:
        owh, ocap, ocond = ds.order_arrays_strided(MAX_COND_PER_ORDER)
        ooff = None
        stride = MAX_COND_PER_ORDER
    results: list[list[int] | None] = [None] * len(ds.orders)
    with nat.NativeSession(*eq_arrays, n_cond=ds.n_cond) as session:
        for buf, used in nat.block_stream(
                session, layout_c, stride, owh, ocap, ooff, ocond,
                len(ds.orders)):
            for oi, ids in nat.parse_frames(buf, used):
                results[oi] = ids
    if any(r is None for r in results):
        raise RuntimeError("原生输出缺少部分订单帧")
    return [r if r is not None else [] for r in results]


def verify_against_oracle(ds: Dataset, layout: str,
                          oracle_words: array,
                          max_mismatch_show: int = 10) -> dict:
    """逐单把原生帧与 Python oracle 帧比对（集合内容与顺序都比）。"""
    layout_c = _layout_const(layout)
    eq_arrays = ds.equipment_arrays()
    if layout == "packed":
        owh, ocap, ooff, ocond = ds.order_arrays_packed()
        stride = 0
    else:
        owh, ocap, ocond = ds.order_arrays_strided(MAX_COND_PER_ORDER)
        ooff = None
        stride = MAX_COND_PER_ORDER

    expected_iter = iter_order_frames_from_bin(oracle_words)
    checked_orders = 0
    checked_ids = 0
    mismatches: list[dict] = []
    native_h = 0

    with nat.NativeSession(*eq_arrays, n_cond=ds.n_cond) as session:
        for buf, used in nat.block_stream(
                session, layout_c, stride, owh, ocap, ooff, ocond,
                len(ds.orders)):
            for oi, ids in nat.parse_frames(buf, used):
                try:
                    exp_oi, exp_ids = next(expected_iter)
                except StopIteration:
                    mismatches.append({"order": oi, "kind": "native_extra"})
                    break
                checked_orders += 1
                checked_ids += len(ids)
                native_h = fold_frame(native_h, oi, ids)
                if exp_oi != oi or list(exp_ids) != ids:
                    if len(mismatches) < max_mismatch_show:
                        mismatches.append({
                            "order": oi,
                            "kind": "content_or_order",
                            "native": ids[:32],
                            "oracle": list(exp_ids[:32]),
                            "native_len": len(ids),
                            "oracle_len": len(exp_ids),
                        })
        # oracle 是否还有剩余帧
        extra = list(expected_iter)
        if extra:
            mismatches.append({"kind": "oracle_extra",
                               "orders": [e[0] for e in extra[:10]]})

    return {
        "layout": layout,
        "orders_checked": checked_orders,
        "ids_checked": checked_ids,
        "mismatch_count": len(mismatches),
        "mismatches": mismatches,
        "native_checksum": native_h,
        "ok": not mismatches and checked_orders == len(ds.orders),
    }


def write_plan_jsonl(ds: Dataset, layout: str, path: Path) -> dict:
    """把原生筛选结果写成保留单可消费的计划文件（每行一张订单）。"""
    layout_c = _layout_const(layout)
    eq_arrays = ds.equipment_arrays()
    if layout == "packed":
        owh, ocap, ooff, ocond = ds.order_arrays_packed()
        stride = 0
    else:
        owh, ocap, ocond = ds.order_arrays_strided(MAX_COND_PER_ORDER)
        ooff = None
        stride = MAX_COND_PER_ORDER

    total_ids = 0
    n_orders = 0
    h = 0
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with nat.NativeSession(*eq_arrays, n_cond=ds.n_cond) as session, \
            open(path, "w", encoding="utf-8") as f:
        for buf, used in nat.block_stream(
                session, layout_c, stride, owh, ocap, ooff, ocond,
                len(ds.orders)):
            for oi, ids in nat.parse_frames(buf, used):
                o = ds.orders[oi]
                rec = {
                    "order_id": o.id,
                    "warehouse": o.wh,
                    "need": o.need,
                    "conditions": list(o.conds),
                    "candidates": ids,
                }
                f.write(json.dumps(rec, ensure_ascii=False,
                                   separators=(",", ":")) + "\n")
                total_ids += len(ids)
                n_orders += 1
                h = fold_frame(h, oi, ids)
    return {"path": str(path), "orders": n_orders,
            "result_ids": total_ids, "checksum": h}


def read_plan_jsonl(path: Path) -> list[dict]:
    records = []
    with open(path, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if line:
                records.append(json.loads(line))
    return records
