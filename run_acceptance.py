#!/usr/bin/env python3
"""礼堂布场筛选 + 保留重放：同次验收一键入口。

用法：
    python3 run_acceptance.py

它会构建原生库、跑边界自检、用纯 Python 逐项 oracle 逐单核对
紧邻/间隔两种布局、执行预热后七次基准（6× 中位吞吐与 96 MiB RSS）、
生成主样例筛选计划与 65,536 张订单的保留回执，并双跑停用前后与
同库存竞争场景以产出回执并证明可重放。汇总见 report/。
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from stage_ledger.acceptance import run_all  # noqa: E402

if __name__ == "__main__":
    ok = run_all()
    sys.exit(0 if ok else 1)
