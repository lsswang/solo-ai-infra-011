# 礼堂布场筛选与保留单重放台账（ai-infra-011）

Python 调用 C 原生产物完成礼堂器材布场筛选，并据筛选结果出具可重放的保留单。

## 一键验收

```bash
python3 run_acceptance.py
```

验收（同机单线程）真实执行：

1. 用 `gcc` 把 `native/stage_filter.c` 编译为 `stage_ledger/libstagefilter.so`，
   Python 经 `ctypes` 调用（无第三方依赖，仅标准库）；
2. 小规模边界自检（手工集合/顺序、空条件、容量、跨库房、竞争、停用、历史）；
3. 主样例 **4,096 器材 / 65,536 订单 / 每单 0–8 项条件**（固定种子
   `20261209`，筛选结果约 93 万个编号，≤150 万），用**只用 Python 逐项判断**
   的 oracle 对**紧邻布局(packed)**与**间隔输入(strided)**逐张核对合格集合与顺序；
4. 预热后每种布局 **7 次完整测量**，记录中位数与尾部（max），
   要求两种布局相对 Python 基线的中位吞吐均 **≥ 6×**，
   进程峰值 RSS 增量 **≤ 96 MiB**；
5. 原生筛选写出计划 `artifacts/main_plan_packed.jsonl`，并据计划对全部
   65,536 张订单按到达顺序办理保留，产出
   `artifacts/receipts/big_retention_receipts.jsonl` 与汇总；
6. 两个声明式场景各双跑（逐字节比对证明可重放）并真实产出回执：
   - `scenarios/acceptance_deactivation.json`：停用前 5 张保留回执、
     停用事件（未出库 `ORD_LIGHT_A` 释放并改配 `LC03`、已出库 `ORD_HIST`
     历史保留）、停用后改配成功与候选耗尽/无候选失败原因；
   - `scenarios/acceptance_competition.json`：库存 1 同器材仅首张得货、
     库存 2 两张各自办成（第三张记录耗尽）、筛选后库存漂移按当时库存办理。

结果汇总：`report/acceptance_report.json` 与 `report/验收报告.md`；
基准明细：`report/bench_report.json`；核对明细：`report/verify_report.json`。

## 筛选语义

对一张订单，器材合格当且仅当：

- `equipment.warehouse == order.warehouse`（库房限制，绝不跨库房凑单）；
- `equipment.capacity >= order.need`（容量/数量限制）；
- 订单的每一项条件都属于器材可满足条件集合（集合包含）；
- 订单无条件时仍受库房与容量限制。

输出次序：`(库房内登记次序 reg 升序, 器材编号 id 升序)`。
原生侧在 `sf_create` 时按 `(warehouse, reg, id)` 排序并建立库房区间，
每单只扫描本库房区间，按扫描顺序写帧即得到规定次序。

## 两种输入布局

- **紧邻布局 packed**：`ord_off[O+1]` 偏移 + 紧凑 `ord_conds`；
- **间隔输入 strided**：每单固定 8 槽步长，`-1` 哨兵。

原生输出为分块帧协议 `[order_idx, count, eq_id_0, ...]`（uint32），
Python 逐块消费；计时包含 Python 入参整理、跨边界调用与全部输出消费。

## 常用命令

```bash
python3 -m stage_ledger build          # 仅构建原生库
python3 -m stage_ledger edge           # 边界自检
python3 -m stage_ledger verify-main    # 主样例 oracle 双布局核对
python3 -m stage_ledger bench          # 七次基准 + RSS 核验
python3 -m stage_ledger filter-main    # 生成主样例筛选计划
python3 -m stage_ledger retain-main    # 据计划批量出保留回执
python3 -m stage_ledger replay \
  --script scenarios/acceptance_deactivation.json \
  --canonical artifacts/scenarios/acceptance_deactivation \
  --replay artifacts/scenarios/acceptance_deactivation_replay \
  --report report/deactivation_replay.json
python3 -m stage_ledger history \
  --journal artifacts/scenarios/acceptance_deactivation/all_receipts.jsonl \
  --order ORD_HIST        # 已出库订单历史；--equipment LC01 查器材全生命周期
```

## 目录

```
native/stage_filter.c        原生筛选（C11，单线程，分块帧 API）
stage_ledger/native.py       ctypes 绑定与块驱动
stage_ledger/workload.py     确定性主样例与两种布局编码、校验和
stage_ledger/oracle.py       纯 Python 逐项判断参考实现/基线
stage_ledger/filter_pipeline.py  端到端筛选、核对、计划落盘
stage_ledger/ledger.py       库存台账、保留回执、停用、出库历史
stage_ledger/scenario.py     声明式场景可重放执行器
stage_ledger/bench.py        七次测量/中位数/尾部/RSS
stage_ledger/acceptance.py   同次验收编排
scenarios/*.json             停用前后、同库存竞争场景
tests/                       pytest 用例（亦可直接跑 run_acceptance.py）
run_acceptance.py            一键验收入口
```

运行依赖：Python 3.11 标准库 + gcc（构建原生库）；测试可选 pytest。
