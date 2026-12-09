"""同次验收编排：一条命令产出题目要求的全部证据。

阶段：
  1. 构建 Python 调用的原生产物；
  2. 小规模边界自检（含两布局与台账竞争/停用）；
  3. 主样例：纯 Python 逐项 oracle 落盘，原生两种布局逐单核对集合与顺序；
  4. 基准子进程：预热后七次测量、中位数/尾部、6 倍中位吞吐、96 MiB RSS；
  5. 原生筛选主样例计划，并据计划对 65,536 张订单批量出具保留回执；
  6. 停用前后 + 同库存竞争两个场景各双跑，校验断言与逐字节可重放；
  7. 汇总 report/acceptance_report.json 与 report/验收报告.md。
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

from . import paths
from .native import build_native, version as native_version
from .selftest import run_all_edge_checks
from .scenario import replay_twice, sha256_file


def _subprocess_env() -> dict:
    env = dict(os.environ)
    env["PYTHONPATH"] = str(paths.WORKSPACE_DIR) + os.pathsep + \
        env.get("PYTHONPATH", "")
    return env


def _run_module(args: list[str], log_tag: str) -> subprocess.CompletedProcess:
    """以 `python -m stage_ledger ...` 真实子进程运行一个入口。"""
    proc = subprocess.run(
        [sys.executable, "-m", "stage_ledger", *args],
        cwd=str(paths.WORKSPACE_DIR), env=_subprocess_env(),
        capture_output=True, text=True)
    (paths.REPORT_DIR / f"{log_tag}_stdout.log").write_text(
        proc.stdout, encoding="utf-8")
    (paths.REPORT_DIR / f"{log_tag}_stderr.log").write_text(
        proc.stderr, encoding="utf-8")
    return proc


SCENARIOS = [
    {
        "key": "deactivation",
        "script": paths.SCENARIO_DIR / "acceptance_deactivation.json",
        "canonical": paths.ARTIFACT_DIR / "scenarios" / "acceptance_deactivation",
        "replay": paths.ARTIFACT_DIR / "scenarios" / "acceptance_deactivation_replay",
        "receipt_copies": {
            "receipts/deact_before.jsonl": "deactivation_before.jsonl",
            "receipts/deact_after.jsonl": "deactivation_after.jsonl",
            "events/deactivation_release.jsonl": "deactivation_release.jsonl",
            "history.jsonl": "deactivation_history.jsonl",
            "events.jsonl": "deactivation_events.jsonl",
        },
    },
    {
        "key": "competition",
        "script": paths.SCENARIO_DIR / "acceptance_competition.json",
        "canonical": paths.ARTIFACT_DIR / "scenarios" / "acceptance_competition",
        "replay": paths.ARTIFACT_DIR / "scenarios" / "acceptance_competition_replay",
        "receipt_copies": {
            "receipts/competition_single.jsonl": "competition_single_stock1.jsonl",
            "receipts/competition_bulk.jsonl": "competition_bulk_stock2.jsonl",
            "receipts/stock_drift.jsonl": "competition_stock_drift.jsonl",
            "all_receipts.jsonl": "competition_all_receipts.jsonl",
            "events.jsonl": "competition_events.jsonl",
        },
    },
]


def _copy_receipts(spec: dict) -> dict:
    copied = {}
    dest_dir = paths.RECEIPT_DIR
    dest_dir.mkdir(parents=True, exist_ok=True)
    for rel, dest_name in spec["receipt_copies"].items():
        src = spec["canonical"] / rel
        dst = dest_dir / dest_name
        if src.exists():
            shutil.copy2(src, dst)
            copied[dest_name] = {
                "path": str(dst), "sha256": sha256_file(dst),
                "bytes": dst.stat().st_size,
                "lines": sum(1 for _ in open(dst, encoding="utf-8")),
            }
    return copied


def _load_json(p: Path):
    with open(p, encoding="utf-8") as f:
        return json.load(f)


def run_all() -> bool:
    started = time.perf_counter()
    report: dict = {"title": "礼堂布场筛选与保留重放 — 同次验收报告",
                    "stages": {}}
    overall_ok = True

    # 1) 原生库 ----------------------------------------------------------
    t0 = time.perf_counter()
    lib_path = build_native()
    native_info = {
        "lib_path": str(lib_path),
        "version": native_version(),
        "sha256": sha256_file(lib_path),
        "bytes": lib_path.stat().st_size,
        "build_s": round(time.perf_counter() - t0, 3),
    }
    report["stages"]["native_build"] = native_info
    print(f"[accept] native ready: {native_info['version']} "
          f"sha={native_info['sha256'][:16]}")

    # 2) 边界自检 ---------------------------------------------------------
    edge_ok, edge_checks = run_all_edge_checks()
    report["stages"]["edge_checks"] = {
        "ok": edge_ok,
        "passed": sum(c["ok"] for c in edge_checks),
        "total": len(edge_checks),
        "checks": edge_checks,
    }
    overall_ok = overall_ok and edge_ok
    print(f"[accept] edge checks {sum(c['ok'] for c in edge_checks)}/"
          f"{len(edge_checks)} ok={edge_ok}")

    # 3) 主样例双布局 oracle 核对（独立子进程） -------------------------
    verify_proc = _run_module([
        "verify-main",
        "--oracle-bin", str(paths.MAIN_ORACLE_BIN),
        "--report", str(paths.REPORT_DIR / "verify_report.json")],
        "verify_main")
    verify_code = verify_proc.returncode
    verify_report = _load_json(paths.REPORT_DIR / "verify_report.json")
    verify_ok = verify_code == 0 and verify_report["passed"]
    report["stages"]["main_verification"] = {
        "exit_code": verify_code,
        "oracle": verify_report["oracle_dump"],
        "layouts": verify_report["layout_verification"],
        "ok": verify_ok,
    }
    overall_ok = overall_ok and verify_ok
    for layout, vr in verify_report["layout_verification"].items():
        if layout == "edge_checks":
            continue
        print(f"[accept] verify {layout}: orders={vr['orders_checked']} "
              f"ids={vr['ids_checked']} mismatches={vr['mismatch_count']}")

    # 4) 基准（独立子进程，RSS 以该进程峰值计量） -----------------------
    bench_proc = _run_module([
        "bench",
        "--out", str(paths.BENCH_REPORT),
        "--native-reps", "7", "--py-reps", "7"], "bench")
    bench_report = _load_json(paths.BENCH_REPORT)
    bench_ok = bench_proc.returncode == 0 and bench_report["passed"]
    report["stages"]["benchmark"] = bench_report
    report["stages"]["benchmark"]["subprocess_returncode"] = bench_proc.returncode
    overall_ok = overall_ok and bench_ok
    for layout, lr in bench_report["layouts"].items():
        print(f"[accept] bench {layout}: speedup="
              f"{lr['speedup_median_throughput']}x "
              f"native_med={lr['native']['median_s']*1000:.1f}ms "
              f"tail={lr['native']['tail_max_s']*1000:.1f}ms "
              f"py_med={lr['python_baseline']['median_s']:.2f}s")
    print(f"[accept] RSS increment="
          f"{bench_report['rss']['increment_mib_vs_start']} MiB "
          f"limit=96 ok={bench_report['rss']['ok']}")

    # 5) 主样例筛选计划 + 批量保留（均以真实 CLI 子进程执行） ----------
    filter_proc = _run_module([
        "filter-main", "--layout", "packed",
        "--plan", str(paths.MAIN_PLAN_PACKED)], "filter_main")
    retain_proc = _run_module([
        "retain-main", "--plan", str(paths.MAIN_PLAN_PACKED),
        "--receipts", str(paths.BIG_RECEIPTS),
        "--summary", str(paths.RECEIPT_DIR / "big_retention_summary.json")],
        "retain_main")
    filter_code = filter_proc.returncode
    retain_code = retain_proc.returncode
    big_summary = _load_json(paths.RECEIPT_DIR /
                              "big_retention_summary.json")
    big_ok = (filter_code == 0 and retain_code == 0
              and big_summary["requests"] == 65536
              and big_summary["reserved_orders"] + big_summary["failed_orders"]
              == 65536)
    report["stages"]["main_retention"] = {
        "filter_exit": filter_code, "retain_exit": retain_code,
        "summary": big_summary, "ok": big_ok}
    overall_ok = overall_ok and big_ok
    print(f"[accept] main retention: reserved="
          f"{big_summary['reserved_orders']} failed="
          f"{big_summary['failed_orders']} reasons={big_summary['failure_reasons']}")

    # 6) 场景双跑重放 + 回执归集 ----------------------------------------
    scenario_results = []
    receipts_index = {}
    for spec in SCENARIOS:
        rep = replay_twice(spec["script"], spec["canonical"], spec["replay"])
        r1 = rep["run1"]
        copied = _copy_receipts(spec)
        ok = r1["passed"] and rep["replay_identical"]
        scenario_results.append({
            "key": spec["key"],
            "script": str(spec["script"]),
            "canonical_dir": r1["outdir"],
            "replay_dir": rep["run2"]["outdir"],
            "scenario_passed": r1["passed"],
            "replay_identical": rep["replay_identical"],
            "checks_passed": sum(c["ok"] for c in r1["checks"]),
            "checks_total": len(r1["checks"]),
            "failed_checks": [c for c in r1["checks"] if not c["ok"]],
            "manifest_sha256": rep["manifest_sha256"],
            "receipt_files": copied,
        })
        receipts_index[spec["key"]] = copied
        overall_ok = overall_ok and ok
        print(f"[accept] scenario {spec['key']}: passed={r1['passed']} "
              f"checks={sum(c['ok'] for c in r1['checks'])}/{len(r1['checks'])} "
              f"replay_identical={rep['replay_identical']}")
    report["stages"]["scenarios"] = scenario_results
    report["stages"]["receipts_index"] = receipts_index

    report["elapsed_s"] = round(time.perf_counter() - started, 2)
    report["passed"] = overall_ok

    paths.REPORT_DIR.mkdir(parents=True, exist_ok=True)
    with open(paths.ACCEPTANCE_REPORT, "w", encoding="utf-8") as f:
        json.dump(report, f, ensure_ascii=False, indent=2, sort_keys=True)
        f.write("\n")
    _write_markdown(report)
    print(f"[accept] report: {paths.ACCEPTANCE_REPORT}")
    print(f"[accept] markdown: {paths.ACCEPTANCE_MD}")
    print(f"[accept] OVERALL={'PASS' if overall_ok else 'FAIL'} "
          f"elapsed={report['elapsed_s']}s")
    return overall_ok


def _write_markdown(report: dict) -> None:
    b = report["stages"]["benchmark"]
    v = report["stages"]["main_verification"]
    lines = []
    lines.append("# 礼堂布场筛选与保留重放 — 验收报告")
    lines.append("")
    lines.append(f"- 总判定：**{'PASS' if report['passed'] else 'FAIL'}**"
                 f"（编排耗时 {report['elapsed_s']} s）")
    m = b["machine"]
    lines.append(f"- 环境：{m['platform']} / {m['machine_arch']}，"
                 f"Python {m['python']}，{m['compiler']}")
    lines.append(f"- 原生产物：`{report['stages']['native_build']['lib_path']}`"
                 f"（{m['native_version']}，sha256 "
                 f"`{m['native_lib_sha256'][:24]}…`），Python 经 ctypes 调用")
    w = b["workload"]
    lines.append(f"- 主样例：{w['n_equipment']} 器材 / {w['n_orders']} 订单，"
                 f"每单 {w['condition_range_per_order'][0]}–"
                 f"{w['condition_range_per_order'][1]} 项条件，固定种子 "
                 f"{w['seed']}，筛选结果总计 **{w['total_result_ids']}** "
                 f"个器材编号（上限 1,500,000）")
    lines.append("")
    lines.append("## 1. 正确性（纯 Python 逐项判断版逐单核对）")
    lines.append("")
    od = v["oracle"]
    lines.append(f"oracle 单趟逐项判断耗时 {od['elapsed_s']:.2f} s，"
                 f"写出 {od['orders']} 张订单帧、{od['result_ids']} 个编号。")
    lines.append("")
    lines.append("| 布局 | 核对订单数 | 核对编号数 | 不一致 | 结论 |")
    lines.append("|---|---:|---:|---:|---|")
    for layout in ("packed", "strided"):
        lr = v["layouts"][layout]
        name = "紧邻布局(packed)" if layout == "packed" else "间隔输入(strided)"
        lines.append(f"| {name} | {lr['orders_checked']} | "
                     f"{lr['ids_checked']} | {lr['mismatch_count']} | "
                     f"{'✅ 集合与顺序完全一致' if lr['ok'] else '❌'} |")
    ec = report["stages"]["edge_checks"]
    lines.append("")
    lines.append(f"小规模边界自检 {ec['passed']}/{ec['total']} 通过"
                 "（含同登记次序按 id 升序、空条件、容量边界、跨库房拒绝、"
                 "库存竞争、漂移、停用/出库历史）。")
    lines.append("")
    lines.append("## 2. 性能（预热后七次完整测量，单线程同机）")
    lines.append("")
    lines.append("计时均包含 Python 入参整理、全部跨边界块调用与全部输出消费。")
    lines.append("")
    lines.append("| 布局 | 原生中位(s) | 原生尾部max(s) | 原生中位吞吐(编号/s) | "
                 "Python中位(s) | Python中位吞吐(编号/s) | 中位吞吐加速比 | 6× |")
    lines.append("|---|---:|---:|---:|---:|---:|---:|:---:|")
    for layout in ("packed", "strided"):
        lr = b["layouts"][layout]
        n = lr["native"]; p = lr["python_baseline"]
        name = "紧邻布局" if layout == "packed" else "间隔输入"
        lines.append(f"| {name} | {n['median_s']:.4f} | {n['tail_max_s']:.4f} "
                     f"| {n['median_ids_per_s']:,.0f} | {p['median_s']:.3f} "
                     f"| {p['median_ids_per_s']:,.0f} | "
                     f"**{lr['speedup_median_throughput']:.2f}×** | "
                     f"{'✅' if lr['meets_6x_median_throughput'] else '❌'} |")
    lines.append("")
    lines.append("七次原生测量明细（秒）：")
    for layout in ("packed", "strided"):
        runs = b["layouts"][layout]["native"]["runs_s"]
        lines.append(f"- {layout}: " + ", ".join(f"{x:.4f}" for x in runs))
    rss = b["rss"]
    lines.append("")
    lines.append(f"RSS：进程起始 VmRSS {rss['baseline_vmrss_kib_at_start']/1024:.1f} MiB，"
                 f"峰值 VmHWM/ru_maxrss {rss['peak_rss_mib']:.1f} MiB，"
                 f"**增量 {rss['increment_mib_vs_start']:.2f} MiB**"
                 f"（限 96 MiB，{'✅' if rss['ok'] else '❌'}）。")
    lines.append("")
    lines.append("## 3. 保留回执与重放")
    lines.append("")
    for sc in report["stages"]["scenarios"]:
        lines.append(f"### 场景 `{Path(sc['script']).name}`")
        lines.append("")
        lines.append(f"- 断言 {sc['checks_passed']}/{sc['checks_total']} 通过；"
                     f"双跑逐字节一致（replay_identical="
                     f"{sc['replay_identical']}）；"
                     f"manifest sha256 run1/run2 相同："
                     f"`{sc['manifest_sha256']['run1'][:16]}…`")
        lines.append("- 真实回执文件：")
        for name, info in sc["receipt_files"].items():
            lines.append(f"  - `artifacts/receipts/{name}` "
                         f"（{info['lines']} 行，sha256 `{info['sha256'][:16]}…`）")
        if sc["failed_checks"]:
            lines.append("- ❌ 失败断言：" +
                         json.dumps(sc["failed_checks"], ensure_ascii=False)[:800])
        lines.append("")
    mr = report["stages"]["main_retention"]["summary"]
    lines.append("### 主样例计划批量保留（65,536 张订单）")
    lines.append("")
    lines.append(f"- 成功保留 {mr['reserved_orders']} 张，未办理 "
                 f"{mr['failed_orders']} 张；扣量合计 "
                 f"{mr['total_units_deducted']} 件；"
                 f"未办理原因分布：`{json.dumps(mr['failure_reasons'], ensure_ascii=False)}`")
    lines.append(f"- 回执：`artifacts/receipts/big_retention_receipts.jsonl`")
    lines.append("")
    lines.append("## 4. 交付入口")
    lines.append("")
    lines.append("- 一键验收：`python3 run_acceptance.py`")
    lines.append("- 构建原生库：`python3 -m stage_ledger build`（或 "
                 "`bash native/build.sh` / `make -C native`）")
    lines.append("- 筛选并出计划：`python3 -m stage_ledger filter-main`")
    lines.append("- 据计划出保留单：`python3 -m stage_ledger retain-main`")
    lines.append("- 可重放场景：`python3 -m stage_ledger replay --script "
                 "scenarios/acceptance_deactivation.json --canonical "
                 "artifacts/scenarios/acceptance_deactivation "
                 "--replay artifacts/scenarios/acceptance_deactivation_replay "
                 "--report report/deactivation_replay.json`")
    lines.append("- 基准：`python3 -m stage_ledger bench`")
    paths.ACCEPTANCE_MD.write_text("\n".join(lines) + "\n", encoding="utf-8")
