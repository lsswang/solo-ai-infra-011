"""stage_ledger 命令行：

  python -m stage_ledger build                 构建原生库
  python -m stage_ledger edge                   小规模边界自检
  python -m stage_ledger verify-main            主样例 oracle 逐单核对两布局
  python -m stage_ledger filter-main           原生筛选并写保留计划 JSONL
  python -m stage_ledger retain-main           据主样例计划批量出具保留回执
  python -m stage_ledger replay --script S ... 声明式场景可重放
  python -m stage_ledger bench                  七次基准与 RSS 核验
"""
from __future__ import annotations

import argparse
import json
import sys
from array import array
from pathlib import Path

from . import paths
from .native import build_native
from .selftest import run_all_edge_checks


def _cmd_build(_args) -> int:
    p = build_native()
    print(f"native library: {p}")
    from .native import version
    print(f"version: {version()}")
    return 0


def _cmd_edge(_args) -> int:
    ok, checks = run_all_edge_checks()
    for c in checks:
        print(("PASS" if c["ok"] else "FAIL"), c["check"],
              "" if c["ok"] else json.dumps(c["detail"], ensure_ascii=False)[:300])
    print(f"edge checks: {sum(c['ok'] for c in checks)}/{len(checks)} passed")
    return 0 if ok else 1


def _cmd_verify_main(args) -> int:
    from .workload import generate_main
    from .oracle import oracle_dump
    from .filter_pipeline import verify_against_oracle

    ds = generate_main()
    bin_path = Path(args.oracle_bin)
    dump = oracle_dump(ds, bin_path)
    print(f"oracle dump: {dump['orders']} orders, {dump['result_ids']} ids, "
          f"{dump['elapsed_s']:.2f}s -> {bin_path}")

    words = array("I")
    with open(bin_path, "rb") as f:
        words.fromfile(f, bin_path.stat().st_size // words.itemsize)

    edge_ok, edge_checks = run_all_edge_checks()
    layout_results = {}
    all_ok = edge_ok
    for layout in ("packed", "strided"):
        res = verify_against_oracle(ds, layout, words)
        layout_results[layout] = {k: v for k, v in res.items()
                                  if k != "mismatches"}
        layout_results[layout]["mismatch_sample"] = res["mismatches"][:5]
        print(f"verify {layout}: orders={res['orders_checked']} "
              f"ids={res['ids_checked']} mismatches={res['mismatch_count']} "
              f"ok={res['ok']}")
        if res["mismatches"]:
            print(json.dumps(res["mismatches"][:3], ensure_ascii=False,
                              indent=2)[:2000])
        all_ok = all_ok and res["ok"]

    report = {
        "oracle_dump": dump,
        "edge_checks": {"ok": edge_ok, "checks": edge_checks},
        "layout_verification": layout_results,
        "passed": all_ok,
    }
    out = Path(args.report)
    out.parent.mkdir(parents=True, exist_ok=True)
    with open(out, "w", encoding="utf-8") as f:
        json.dump(report, f, ensure_ascii=False, indent=2, sort_keys=True)
        f.write("\n")
    print(f"verify report: {out}")
    return 0 if all_ok else 1


def _cmd_filter_main(args) -> int:
    from .workload import generate_main
    from .filter_pipeline import write_plan_jsonl
    ds = generate_main()
    stats = write_plan_jsonl(ds, args.layout, Path(args.plan))
    print(json.dumps(stats, ensure_ascii=False, indent=2))
    return 0


def _cmd_retain_main(args) -> int:
    from .workload import generate_main
    from .filter_pipeline import read_plan_jsonl
    from .ledger import Ledger, LedgerEquipment, RetainRequest

    ds = generate_main()
    ledger = Ledger([
        LedgerEquipment(id=e.id, warehouse=e.wh, capacity=e.cap,
                        reg=e.reg, conditions=e.conds, active=True)
        for e in ds.equipment])
    for o in ds.orders:
        ledger.register_order(o.id, o.wh, "unshipped")

    plan = read_plan_jsonl(Path(args.plan))
    for rec in plan:
        ledger.retain(RetainRequest(
            request_id=f"MAIN-{rec['order_id']:05d}",
            order_id=rec["order_id"],
            order_warehouse=rec["warehouse"],
            candidates=list(rec["candidates"]),
            qty=int(rec["need"]),
            phase="main_batch"))

    receipts_path = Path(args.receipts)
    ledger.write_receipts_jsonl(receipts_path)
    success = ledger.retention_receipts()
    n_reserved = sum(1 for r in success if r.status == "reserved")
    n_failed = sum(1 for r in success if r.status == "failed")
    reason_hist: dict[str, int] = {}
    for r in success:
        if r.status == "failed":
            reason_hist[r.reason or "unknown"] = \
                reason_hist.get(r.reason or "unknown", 0) + 1
    summary = {
        "plan": str(args.plan),
        "receipts": str(receipts_path),
        "requests": len(success),
        "reserved_orders": n_reserved,
        "failed_orders": n_failed,
        "failure_reasons": reason_hist,
        "total_units_deducted": sum(r.qty for r in success
                                    if r.status == "reserved"),
        "equipment_with_remaining_stock": sum(
            1 for v in ledger.stock.values() if v > 0),
    }
    summary_path = Path(args.summary)
    summary_path.parent.mkdir(parents=True, exist_ok=True)
    with open(summary_path, "w", encoding="utf-8") as f:
        json.dump(summary, f, ensure_ascii=False, indent=2, sort_keys=True)
        f.write("\n")
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


def _cmd_replay(args) -> int:
    from .scenario import replay_twice
    result = replay_twice(args.script, args.canonical, args.replay)
    r1 = result["run1"]
    report = {
        "script": str(args.script),
        "canonical_dir": r1["outdir"],
        "replay_dir": result["run2"]["outdir"],
        "canonical_passed": r1["passed"],
        "replay_passed": result["run2"]["passed"],
        "replay_identical": result["replay_identical"],
        "manifest": r1["manifest"],
        "manifest_sha256": result["manifest_sha256"],
    }
    out = Path(args.report)
    out.parent.mkdir(parents=True, exist_ok=True)
    with open(out, "w", encoding="utf-8") as f:
        json.dump(report, f, ensure_ascii=False, indent=2, sort_keys=True)
        f.write("\n")
    print(f"replay {Path(args.script).name}: passed={r1['passed']} "
          f"identical={result['replay_identical']}")
    for c in r1["checks"]:
        if not c["ok"]:
            print("  FAIL", c["check"], json.dumps(c["detail"],
                                                    ensure_ascii=False)[:300])
    print(f"report: {out}")
    return 0 if (r1["passed"] and result["replay_identical"]) else 1


def _cmd_history(args) -> int:
    """从台账回执 JSONL 日志按订单/器材查询历史（含已出库记录）。"""
    journal = Path(args.journal)
    rows = []
    with open(journal, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            r = json.loads(line)
            if args.order is not None and r.get("order_id") != args.order:
                continue
            if args.equipment is not None:
                hit = r.get("equipment_id") == args.equipment
                hit = hit or any(
                    a.get("equipment_id") == args.equipment
                    for a in (r.get("attempts") or []))
                if not hit:
                    continue
            rows.append(r)
    if args.out:
        out = Path(args.out)
        out.parent.mkdir(parents=True, exist_ok=True)
        with open(out, "w", encoding="utf-8") as f:
            for r in rows:
                f.write(json.dumps(r, ensure_ascii=False, sort_keys=True,
                                   separators=(",", ":")) + "\n")
        print(f"history: {len(rows)} records -> {out}")
    else:
        for r in rows:
            print(json.dumps(r, ensure_ascii=False))
        print(f"history: {len(rows)} records from {journal}", file=sys.stderr)
    return 0


def _cmd_bench(args) -> int:
    from .bench import main as bench_main
    return bench_main(["--out", args.out,
                       "--native-reps", str(args.native_reps),
                       "--py-reps", str(args.py_reps)])


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="python -m stage_ledger",
                              description="礼堂布场筛选与保留重放台账")
    sub = p.add_subparsers(dest="cmd", required=True)

    sub.add_parser("build").set_defaults(func=_cmd_build)
    sub.add_parser("edge").set_defaults(func=_cmd_edge)

    v = sub.add_parser("verify-main", help="主样例 oracle 逐单核对两布局")
    v.add_argument("--oracle-bin", default=str(paths.MAIN_ORACLE_BIN))
    v.add_argument("--report",
                   default=str(paths.REPORT_DIR / "verify_report.json"))
    v.set_defaults(func=_cmd_verify_main)

    f = sub.add_parser("filter-main", help="原生筛选主样例并写计划")
    f.add_argument("--layout", choices=["packed", "strided"], default="packed")
    f.add_argument("--plan", default=str(paths.MAIN_PLAN_PACKED))
    f.set_defaults(func=_cmd_filter_main)

    r = sub.add_parser("retain-main", help="据主样例计划批量保留")
    r.add_argument("--plan", default=str(paths.MAIN_PLAN_PACKED))
    r.add_argument("--receipts", default=str(paths.BIG_RECEIPTS))
    r.add_argument("--summary",
                    default=str(paths.RECEIPT_DIR / "big_retention_summary.json"))
    r.set_defaults(func=_cmd_retain_main)

    rp = sub.add_parser("replay", help="执行声明式场景并双跑比对")
    rp.add_argument("--script", required=True)
    rp.add_argument("--canonical", required=True)
    rp.add_argument("--replay", required=True)
    rp.add_argument("--report", required=True)
    rp.set_defaults(func=_cmd_replay)

    h = sub.add_parser("history", help="从回执日志按订单/器材查询历史")
    h.add_argument("--journal", required=True,
                   help="回执 JSONL（如场景 all_receipts.jsonl）")
    h.add_argument("--order", default=None, help="订单 id")
    h.add_argument("--equipment", default=None, help="器材 id")
    h.add_argument("--out", default=None, help="过滤结果写出路径")
    h.set_defaults(func=_cmd_history)

    b = sub.add_parser("bench", help="七次基准与 RSS 核验")
    b.add_argument("--out", default=str(paths.BENCH_REPORT))
    b.add_argument("--native-reps", type=int, default=7)
    b.add_argument("--py-reps", type=int, default=7)
    b.set_defaults(func=_cmd_bench)
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
