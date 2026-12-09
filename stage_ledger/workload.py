"""主样例工作负载：确定性生成 4,096 个器材 / 65,536 张订单。

数据刻意构造为“稀疏与密集命中并存”：
- 约 8% 订单无附加条件，只受库房与容量限制，每张命中上百个器材（密集）；
- 少量订单带 7~8 项冷门条件，命中 0~2 个器材（稀疏）；
- 三个高频条件（通用插槽类）在器材中普及率高，形成中等密集命中。

两种跨边界输入布局在此统一编码：
- packed  紧邻布局：偏移数组 + 紧凑条件串；
- strided 间隔输入：固定 8 槽步长，-1 哨兵。

所有随机数来自固定种子的 random.Random，验收可逐字节复现。
"""
from __future__ import annotations

import random
from array import array
from dataclasses import dataclass, field

N_EQ = 4096
N_ORD = 65536
N_WH = 32
N_COND = 96
MAX_COND_PER_ORDER = 8
SEED = 20261209

MASK64 = (1 << 64) - 1
FOLD_MUL = 0x9E3779B97F4A7C15


@dataclass(frozen=True)
class Equipment:
    id: int
    wh: int
    cap: int          # 额定容量（台账开账时的可用库存初始值）
    reg: int          # 库房内登记次序（允许重复，重复时按 id 升序）
    conds: tuple[int, ...]  # 能满足的条件编号，升序去重


@dataclass(frozen=True)
class Order:
    id: int
    wh: int           # 库房限制：只能在该库房内调配
    need: int         # 容量/数量需求（筛选容量下界，保留时的扣量）
    conds: tuple[int, ...]  # 0..8 项条件，升序去重


@dataclass
class Dataset:
    name: str
    n_cond: int
    equipment: list[Equipment]
    orders: list[Order]
    seed: int = SEED
    meta: dict = field(default_factory=dict)

    # ---- 原生边界所需的扁平数组（每次调用可重新整理，计时包含此成本） ----
    def equipment_arrays(self) -> tuple[array, array, array, array, array, array]:
        eq_id = array("i", (e.id for e in self.equipment))
        eq_wh = array("i", (e.wh for e in self.equipment))
        eq_cap = array("i", (e.cap for e in self.equipment))
        eq_reg = array("i", (e.reg for e in self.equipment))
        off = array("i", [0])
        conds = array("i")
        for e in self.equipment:
            conds.extend(e.conds)
            off.append(len(conds))
        return eq_id, eq_wh, eq_cap, eq_reg, off, conds

    def order_arrays_packed(self) -> tuple[array, array, array, array]:
        owh = array("i", (o.wh for o in self.orders))
        ocap = array("i", (o.need for o in self.orders))
        off = array("i", [0])
        conds = array("i")
        for o in self.orders:
            conds.extend(o.conds)
            off.append(len(conds))
        return owh, ocap, off, conds

    def order_arrays_strided(self, stride: int = MAX_COND_PER_ORDER
                             ) -> tuple[array, array, array]:
        owh = array("i", (o.wh for o in self.orders))
        ocap = array("i", (o.need for o in self.orders))
        total = len(self.orders) * stride
        conds = array("i", [-1]) * total
        for i, o in enumerate(self.orders):
            base = i * stride
            for k, c in enumerate(o.conds[:stride]):
                conds[base + k] = c
            # 其余槽位保持 -1 哨兵
        return owh, ocap, conds


def _tag_probability(c: int) -> float:
    if c == 0:
        return 0.45
    if c == 1:
        return 0.35
    if c == 2:
        return 0.25
    if 3 <= c <= 10:
        return 0.08
    return 0.015


def generate_main(seed: int = SEED,
                  n_eq: int = N_EQ,
                  n_ord: int = N_ORD,
                  n_wh: int = N_WH,
                  n_cond: int = N_COND) -> Dataset:
    rng = random.Random(seed)

    # ---- 器材台账 ----
    equipment: list[Equipment] = []
    cap_choices = [1, 2, 2, 3, 4, 4, 6, 8]
    cap_weights = [1, 2, 2, 2, 2, 2, 1, 1]
    for i in range(n_eq):
        wh = i % n_wh  # 各库房严格均衡（每库 n_eq/n_wh 件）
        # 登记次序在库内 0..159 随机，制造大量“同登记次序”，
        # 以压测 (reg, id) 二级排序；id 在库内天然递增但与 reg 不相关。
        reg = rng.randrange(0, 160)
        conds = [c for c in range(n_cond) if rng.random() < _tag_probability(c)]
        if not conds:
            conds = [rng.randrange(n_cond)]
        conds = tuple(sorted(set(conds)))
        cap = rng.choices(cap_choices, weights=cap_weights, k=1)[0]
        equipment.append(Equipment(id=i, wh=wh, cap=cap, reg=reg, conds=conds))

    # ---- 订单 ----
    k_choices = list(range(MAX_COND_PER_ORDER + 1))
    k_weights = [8, 24, 24, 18, 12, 7, 3, 2, 1]  # k=0..8
    cond_weights = [_tag_probability(c) for c in range(n_cond)]
    need_choices = [1, 2, 3]
    need_weights = [3, 2, 1]

    orders: list[Order] = []
    for oi in range(n_ord):
        k = rng.choices(k_choices, weights=k_weights, k=1)[0]
        wh = rng.randrange(n_wh)
        need = rng.choices(need_choices, weights=need_weights, k=1)[0]
        conds: list[int] = []
        if k:
            pool = list(range(n_cond))
            weights = list(cond_weights)
            for _ in range(k):
                c = rng.choices(pool, weights=weights, k=1)[0]
                conds.append(c)
                idx = pool.index(c)
                pool.pop(idx)
                weights.pop(idx)
        orders.append(Order(id=oi, wh=wh, need=need,
                            conds=tuple(sorted(conds))))

    meta = {
        "seed": seed,
        "n_eq": n_eq,
        "n_ord": n_ord,
        "n_wh": n_wh,
        "n_cond": n_cond,
        "condition_count_hist": {
            str(k): sum(1 for o in orders if len(o.conds) == k)
            for k in range(MAX_COND_PER_ORDER + 1)},
    }
    return Dataset(name="main-4096x65536", n_cond=n_cond,
                   equipment=equipment, orders=orders, seed=seed, meta=meta)


# ---------------------------------------------------------------------------
# 输出流校验和：原生与 Python 两条路径用同一折叠函数，
# 可在不物化全部编号的情况下确认逐帧输出完全一致。
# ---------------------------------------------------------------------------
def fold_frame(h: int, order_idx: int, ids: Sequence[int]) -> int:
    h = (h * FOLD_MUL + order_idx) & MASK64
    h = (h * FOLD_MUL + len(ids)) & MASK64
    for eid in ids:
        h = (h * FOLD_MUL + int(eid)) & MASK64
    return h


def fold_buffer(h: int, buf, used: int) -> tuple[int, int]:
    """直接折叠原生帧缓冲（不构造 id 列表），返回 (新校验和, 编号总数)。"""
    p = 0
    total_ids = 0
    while p < used:
        order_idx = int(buf[p])
        count = int(buf[p + 1])
        p += 2
        h = (h * FOLD_MUL + order_idx) & MASK64
        h = (h * FOLD_MUL + count) & MASK64
        for k in range(count):
            h = (h * FOLD_MUL + int(buf[p + k])) & MASK64
        p += count
        total_ids += count
    return h, total_ids


def iter_order_frames_from_bin(words: array):
    """遍历 oracle 落盘的裸 uint32 帧数组，yield (oi, tuple(ids))。"""
    p = 0
    n = len(words)
    while p < n:
        oi = words[p]
        count = words[p + 1]
        p += 2
        ids = tuple(words[p:p + count])
        p += count
        yield int(oi), ids
