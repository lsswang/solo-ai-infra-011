"""主样例性能与资源验收：预热后每种布局七次完整测量。

计时口径（每次测量都是完整一趟）：
  Python 入参整理（扁平数组/ctypes 缓冲）+ 原生会话建立 +
  全部跨边界块调用 + 全部输出帧消费（校验和折叠）。
Python 基线为 oracle.py 的逐项判断热循环，同样包含入参整理、
逐项判断、排序与全部输出消费。

输出 report/bench_report.json，并以退出码反映 6 倍中位吞吐与
96 MiB RSS 增量两条硬阈值。
"""
from __future__ import annotations

import hashlib
import json
import os
import platform
import resource
import statistics
import sys
import time
from pathlib import Path

from . import paths
from .filter_pipeline import native_checksum_pass
from .oracle import py_timed_pass
from .workload import generate_main, N_EQ, N_ORD, SEED


def read_rss_kib() -> tuple[int, int]:
    """返回 (当前 VmRSS KiB, 历史峰值 VmHWM KiB)。"""
    rss = hwm = 0
    try:
        for line in Path("/proc/self/status").read_text().splitlines():
            if line.startswith("VmRSS:"):
                rss = int(line.split()[1])
            elif line.startswith("VmHWM:"):
                hwm = int(line.split()[1])
    except OSError:
        pass
    return rss, hwm


def _median(xs: list[float]) -> float:
    return statistics.median(xs)


def run_benchmark(native_reps: int = 7, py_reps: int = 7,
                  py_warmup: int = 1, native_warmup: int = 1,
                  verbose: bool = True) -> dict:
    rss_base, _ = read_rss_kib()
    ds = generate_main(seed=SEED)
    total_ids = None
    report: dict = {
        "task": "stage-filter-benchmark",
        "machine": {
            "python": sys.version.split()[0],
            "python_executable": sys.executable,
            "platform": platform.platform(),
            "machine_arch": platform.machine(),
            "cpu_count_os": os.cpu_count(),
            "compiler": _compiler_version(),
            "native_version": _native_version_safe(),
            "native_lib_sha256": _file_sha256(paths.LIB_PATH),
            "single_threaded_by_design": True,
        },
        "workload": {
            "n_equipment": N_EQ,
            "n_orders": N_ORD,
            "seed": SEED,
            "condition_range_per_order": [0, 8],
            "condition_count_hist": ds.meta["condition_count_hist"],
        },
        "thresholds": {
            "min_speedup_median_throughput": 6.0,
            "rss_delta_mib_limit": 96.0,
            "measurements_after_warmup": native_reps,
        },
        "layouts": {},
        "rss": {},
        "passed": False,
    }

    all_ok = True
    for layout in ("packed", "strided"):
        if verbose:
            print(f"[bench] === layout={layout} ===", flush=True)

        # ---- 原生：预热（结果丢弃）后七次完整测量 ----
        for _ in range(native_warmup):
            w = native_checksum_pass(ds, layout)
        native_runs = []
        native_cksum = None
        native_breakdown = {"marshal_s": [], "create_s": [], "consume_s": []}
        for i in range(native_reps):
            t0 = time.perf_counter()
            r = native_checksum_pass(ds, layout)
            dt = time.perf_counter() - t0
            native_runs.append(dt)
            native_cksum = r["checksum"]
            total_ids = r["result_ids"]
            for k in native_breakdown:
                native_breakdown[k].append(r[k])
            if verbose:
                print(f"[bench] native {layout} run {i+1}/{native_reps}: "
                      f"{dt*1000:7.1f} ms  ids={r['result_ids']} "
                      f"blocks={r['blocks']}", flush=True)

        # ---- Python 逐项基线：预热后七次 ----
        for _ in range(py_warmup):
            py_timed_pass(ds, layout)
        py_runs = []
        py_cksum = None
        for i in range(py_reps):
            dt, cksum, nids = py_timed_pass(ds, layout)
            py_runs.append(dt)
            py_cksum = cksum
            if total_ids is None:
                total_ids = nids
            if verbose:
                print(f"[bench] python {layout} run {i+1}/{py_reps}: "
                      f"{dt*1000:7.1f} ms", flush=True)

        nat_med = _median(native_runs)
        py_med = _median(py_runs)
        nat_tp = [total_ids / t for t in native_runs]
        py_tp = [total_ids / t for t in py_runs]
        nat_tp_med = _median(nat_tp)
        py_tp_med = _median(py_tp)
        speedup_time = py_med / nat_med
        speedup_tp = nat_tp_med / py_tp_med
        cksum_match = native_cksum == py_cksum
        meets_6x = speedup_tp >= 6.0 and speedup_time >= 6.0
        all_ok = all_ok and meets_6x and cksum_match

        report["layouts"][layout] = {
            "native": {
                "warmup_runs": native_warmup,
                "reps": native_reps,
                "runs_s": [round(t, 6) for t in native_runs],
                "median_s": round(nat_med, 6),
                "tail_max_s": round(max(native_runs), 6),
                "tail_min_s": round(min(native_runs), 6),
                "tail_ratio_max_over_median": round(max(native_runs) / nat_med, 3),
                "median_orders_per_s": round(N_ORD / nat_med, 1),
                "median_ids_per_s": round(total_ids / nat_med, 1),
                "median_ids_per_s_of_runs": round(nat_tp_med, 1),
                "tail_worst_ids_per_s": round(min(nat_tp), 1),
                "checksum": f"0x{native_cksum:x}",
                "breakdown_median_s": {
                    k: round(_median(v), 6) for k, v in native_breakdown.items()},
            },
            "python_baseline": {
                "warmup_runs": py_warmup,
                "reps": py_reps,
                "runs_s": [round(t, 6) for t in py_runs],
                "median_s": round(py_med, 6),
                "tail_max_s": round(max(py_runs), 6),
                "median_ids_per_s": round(total_ids / py_med, 1),
                "median_ids_per_s_of_runs": round(py_tp_med, 1),
                "checksum": f"0x{py_cksum:x}",
            },
            "speedup_median_time": round(speedup_time, 3),
            "speedup_median_throughput": round(speedup_tp, 3),
            "checksum_match": cksum_match,
            "meets_6x_median_throughput": meets_6x,
        }
        if verbose:
            print(f"[bench] {layout}: native median {nat_med*1000:.1f} ms "
                  f"(tail {max(native_runs)*1000:.1f} ms), "
                  f"py median {py_med:.3f} s, "
                  f"speedup {speedup_tp:.1f}x, checksum_match={cksum_match}",
                  flush=True)

    _, rss_hwm = read_rss_kib()
    ru_maxrss_kib = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    peak_kib = max(rss_hwm, ru_maxrss_kib)
    delta_kib = max(0, peak_kib - rss_base)
    rss_ok = delta_kib / 1024.0 <= 96.0
    report["rss"] = {
        "baseline_vmrss_kib_at_start": rss_base,
        "peak_vmhwm_kib": rss_hwm,
        "rusage_maxrss_kib": ru_maxrss_kib,
        "peak_rss_mib": round(peak_kib / 1024, 2),
        "increment_mib_vs_start": round(delta_kib / 1024, 2),
        "limit_mib": 96.0,
        "ok": rss_ok,
    }
    report["workload"]["total_result_ids"] = total_ids
    report["passed"] = all_ok and rss_ok
    return report


def _compiler_version() -> str:
    import subprocess
    try:
        out = subprocess.run(["cc", "--version"], capture_output=True,
                             text=True, check=True).stdout
        return out.splitlines()[0]
    except Exception as exc:  # pragma: no cover
        return f"unknown ({exc})"


def _native_version_safe() -> str:
    try:
        from . import native as nat
        return nat.version()
    except Exception as exc:
        return f"unavailable: {exc}"


def _file_sha256(p: Path) -> str:
    if not p.exists():
        return "missing"
    h = hashlib.sha256()
    with open(p, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def main(argv: list[str] | None = None) -> int:
    import argparse
    ap = argparse.ArgumentParser(description="布场筛选基准测量")
    ap.add_argument("--out", default=str(paths.BENCH_REPORT))
    ap.add_argument("--native-reps", type=int, default=7)
    ap.add_argument("--py-reps", type=int, default=7)
    args = ap.parse_args(argv)

    report = run_benchmark(native_reps=args.native_reps,
                           py_reps=args.py_reps)
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    with open(out, "w", encoding="utf-8") as f:
        json.dump(report, f, ensure_ascii=False, indent=2, sort_keys=True)
        f.write("\n")
    print(f"[bench] report written: {out}")
    print(f"[bench] PASSED={report['passed']}")
    for layout, r in report["layouts"].items():
        print(f"  {layout}: speedup={r['speedup_median_throughput']}x "
              f"native_median={r['native']['median_s']}s "
              f"tail={r['native']['tail_max_s']}s "
              f"checksum_match={r['checksum_match']}")
    print(f"  RSS increment={report['rss']['increment_mib_vs_start']} MiB "
          f"(peak {report['rss']['peak_rss_mib']} MiB), ok={report['rss']['ok']}")
    return 0 if report["passed"] else 2


if __name__ == "__main__":
    raise SystemExit(main())
