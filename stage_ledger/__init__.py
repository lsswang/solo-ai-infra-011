"""stage_ledger —— 礼堂布场筛选（Python 调用原生产物）与保留单重放台账。

模块划分：
  native.py          ctypes 绑定与原生分块筛选会话
  workload.py        确定性主样例生成（4096 器材 / 65536 订单）与两种布局编码
  oracle.py          只用 Python 逐项判断的参考实现（正确性基准 + 基线计时）
  filter_pipeline.py 原生分块消费、与 oracle 逐单核对、计划落盘
  ledger.py          库存台账、保留回执、紧急停用、出库历史
  scenario.py        声明式场景脚本的可重放执行入口
  bench.py           预热后七次测量、中位数/尾部、6 倍吞吐与 RSS 核验
  cli.py             命令行入口
"""

__version__ = "1.0.0"
