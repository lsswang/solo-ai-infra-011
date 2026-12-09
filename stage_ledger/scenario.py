"""可重放入口：读取声明式场景脚本（JSON），执行
原生筛选（两种布局 + oracle 互校）→ 按事件日志办理保留/停用/出库，
产出回执、事件流、历史与清单，并逐条核验脚本中的 expect 断言。

同一份脚本在同一机器上重复执行，所有输出（含清单）逐字节一致：
序号只来自事件顺序，输出不含墙钟时间。
"""
from __future__ import annotations

import hashlib
import json
import shutil
from pathlib import Path
from typing import Any

from . import paths
from .ledger import Ledger, LedgerEquipment, RetainRequest, Receipt
from .oracle import filter_order_python
from .workload import Dataset, Equipment, Order
from .filter_pipeline import collect_results


def sha256_file(p: Path) -> str:
    h = hashlib.sha256()
    with open(p, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _write_json(path: Path, obj: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=2, sort_keys=True)
        f.write("\n")


def _build_dataset(script: dict) -> tuple[Dataset, dict, dict, dict]:
    vocab: dict[str, int] = dict(script["vocab"])
    wh_names: list[str] = list(script["warehouses"])
    wh_id = {name: i for i, name in enumerate(wh_names)}

    equipment: list[Equipment] = []
    native_to_str: dict[int, str] = {}
    for idx, c in enumerate(script["catalog"]):
        nid = int(c.get("native_id", idx))
        conds = tuple(sorted(vocab[x] for x in c.get("conditions", [])))
        equipment.append(Equipment(
            id=nid, wh=wh_id[c["warehouse"]], cap=int(c["capacity"]),
            reg=int(c.get("reg", idx)), conds=conds))
        native_to_str[nid] = c["id"]

    orders: list[Order] = []
    order_str_to_native: dict[str, int] = {}
    order_meta: dict[str, dict] = {}
    for idx, o in enumerate(script["orders"]):
        nid = int(o.get("native_id", idx))
        conds = tuple(sorted(vocab[x] for x in o.get("conditions", [])))
        orders.append(Order(id=nid, wh=wh_id[o["warehouse"]],
                            need=int(o.get("need", 1)), conds=conds))
        order_str_to_native[o["id"]] = nid
        order_meta[o["id"]] = o

    ds = Dataset(name=str(script.get("scenario", "scenario")),
                 n_cond=max(vocab.values()) + 1 if vocab else 1,
                 equipment=equipment, orders=orders)
    return ds, native_to_str, order_str_to_native, order_meta


def _evaluate_expect(script: dict, ledger: Ledger,
                     filter_ok: bool, filter_detail: dict) -> list[dict]:
    checks: list[dict] = []

    def add(name: str, ok: bool, detail: Any = None) -> None:
        checks.append({"check": name, "ok": bool(ok), "detail": detail})

    add("filter_both_layouts_match_oracle", filter_ok, filter_detail)

    receipts_by_req = {r.request_id: r for r in ledger.receipts
                       if r.kind == "retention" and r.request_id}
    events_by_type: dict[str, list[dict]] = {}
    for ev in ledger.events:
        events_by_type.setdefault(ev["type"], []).append(ev)

    for i, exp in enumerate(script.get("expect", [])):
        kind = exp.get("type")
        cid = exp.get("id", f"expect#{i}")
        if kind == "receipt":
            r = receipts_by_req.get(exp["request_id"])
            if r is None:
                add(cid, False, "找不到请求回执")
                continue
            ok = True
            problems = []
            for field in ("status", "equipment_id", "reason", "qty",
                          "phase", "stock_after"):
                if field in exp:
                    actual = getattr(r, field)
                    if field == "equipment_id":
                        actual = r.equipment_id
                    if actual != exp[field]:
                        ok = False
                        problems.append(
                            f"{field}: expected {exp[field]!r}, got {actual!r}")
            if "seq" in exp and r.seq != exp["seq"]:
                ok = False
                problems.append(f"seq: expected {exp['seq']}, got {r.seq}")
            add(cid, ok, problems or {"receipt": r.to_json()})
        elif kind == "receipt_count":
            rs = ledger.retention_receipts(exp.get("phase"))
            rs = [r for r in rs if r.status == exp.get("status", "reserved")]
            ok = len(rs) == int(exp["count"])
            add(cid, ok, {"count": len(rs), "expected": exp["count"],
                          "request_ids": [r.request_id for r in rs]})
        elif kind == "deactivation":
            evs = events_by_type.get("deactivate", [])
            ev = next((e for e in evs if e["equipment_id"] == exp["equipment"]),
                      None)
            if ev is None:
                add(cid, False, "找不到停用事件")
                continue
            affected = {a["order_id"] for a in ev["affected_unshipped"]}
            unaffected = {a["order_id"] for a in ev["unaffected_shipped"]}
            ok = True
            problems = []
            for oid in exp.get("affected_orders", []):
                if oid not in affected:
                    ok = False
                    problems.append(f"{oid} 未出现在受影响未出库订单 {sorted(affected)}")
            for oid in exp.get("unaffected_shipped", []):
                if oid not in unaffected:
                    ok = False
                    problems.append(f"{oid} 未出现在不受影响已出库订单 {sorted(unaffected)}")
            add(cid, ok, problems or {"event": ev})
        elif kind == "history_contains":
            hist = ledger.history_for_order(exp["order"])
            ok = any(r.equipment_id == exp.get("equipment")
                     and r.status in ("reserved", "shipped")
                     for r in hist)
            add(cid, ok, [r.to_json() for r in hist])
        elif kind == "release_exists":
            rels = [r for r in ledger.receipts
                    if r.kind == "deactivation_release"
                    and r.order_id == exp["order"]
                    and r.equipment_id == exp.get("equipment")
                    and r.status == "released"]
            add(cid, bool(rels), [r.to_json() for r in rels])
        elif kind == "event_exists":
            ok = any(e["type"] == exp["event"] for e in ledger.events)
            add(cid, ok, [e["type"] for e in ledger.events])
        else:
            add(cid, False, f"未知断言类型 {kind!r}")
    return checks


def run_scenario(script_path: str | Path, outdir: str | Path,
                verbose: bool = False) -> dict:
    script_path = Path(script_path).resolve()
    outdir = Path(outdir)
    outdir.mkdir(parents=True, exist_ok=True)
    script_bytes = script_path.read_bytes()
    script = json.loads(script_bytes.decode("utf-8"))

    ds, native_to_str, order_str_to_native, order_meta = _build_dataset(script)

    # ---- 原生筛选：两种布局 + Python oracle 逐单核对 ----
    res_packed = collect_results(ds, "packed")
    res_strided = collect_results(ds, "strided")
    oracle_res = [filter_order_python(ds.equipment, o) for o in ds.orders]
    layout_detail = {}
    filter_ok = True
    for layout, res in (("packed", res_packed), ("strided", res_strided)):
        bad = [i for i in range(len(ds.orders)) if res[i] != oracle_res[i]]
        layout_detail[layout] = {
            "orders": len(res),
            "result_ids": sum(len(r) for r in res),
            "mismatch_orders": bad[:10],
            "ok": not bad,
        }
        filter_ok = filter_ok and not bad
    if res_packed != res_strided:
        filter_ok = False
        layout_detail["layouts_equal"] = False
    else:
        layout_detail["layouts_equal"] = True

    cand_by_order: dict[str, list[str]] = {}
    for oid, nid in order_str_to_native.items():
        cand_by_order[oid] = [native_to_str[x] for x in res_packed[nid]]

    # ---- 台账开账 ----
    ledger = Ledger()
    for c in script["catalog"]:
        ledger.add_equipment(LedgerEquipment(
            id=c["id"], warehouse=c["warehouse"],
            capacity=int(c["capacity"]), reg=int(c.get("reg", 0)),
            conditions=tuple(c.get("conditions", [])),
            active=bool(c.get("active", True))))
    for o in script["orders"]:
        ledger.register_order(o["id"], o["warehouse"],
                              state=o.get("state", "unshipped"))

    batch_files: list[str] = []
    for ev in script.get("events", []):
        op = ev.get("op")
        if op == "retain_batch":
            phase = ev.get("phase", "")
            batch_rs: list[Receipt] = []
            for req in ev["requests"]:
                oid = req["order"]
                cands = req.get("candidates")
                if cands is None:
                    cands = cand_by_order[oid]  # 据筛选结果出具保留单
                qty = int(req.get("qty", order_meta[oid].get("need", 1)))
                r = ledger.retain(RetainRequest(
                    request_id=req["request_id"], order_id=oid,
                    order_warehouse=order_meta[oid]["warehouse"],
                    candidates=list(cands), qty=qty, phase=phase))
                batch_rs.append(r)
                if verbose:
                    print(f"  [{phase}] {req['request_id']} "
                          f"order={oid} -> {r.status} "
                          f"eq={r.equipment_id} reason={r.reason}")
            if ev.get("out"):
                rel = ev["out"]
                ledger.write_receipts_jsonl(outdir / rel, batch_rs)
                batch_files.append(rel)
        elif op == "stock_adjust":
            ledger.adjust_stock(ev["equipment"], int(ev["delta"]),
                                ev.get("note", ""))
        elif op == "deactivate":
            ledger.deactivate(ev["equipment"], ev.get("note", ""))
            if ev.get("out"):
                rel = ev["out"]
                releases = [r for r in ledger.receipts
                            if r.kind == "deactivation_release"
                            and r.equipment_id == ev["equipment"]]
                ledger.write_receipts_jsonl(outdir / rel, releases)
                batch_files.append(rel)
        elif op == "ship":
            ledger.ship_order(ev["order"], ev.get("note", ""))
        else:
            raise ValueError(f"未知事件 op={op!r}")

    # ---- 统一输出 ----
    all_receipts_rel = "all_receipts.jsonl"
    events_rel = "events.jsonl"
    history_rel = "history.jsonl"
    ledger.write_receipts_jsonl(outdir / all_receipts_rel)
    ledger.write_events_jsonl(outdir / events_rel)
    shipped_orders = {oid for oid, st in ledger.order_state.items()
                      if st == "shipped"}
    history = [r for r in ledger.receipts
               if r.order_id in shipped_orders or r.kind == "ship_history"]
    ledger.write_receipts_jsonl(outdir / history_rel, history)

    checks = _evaluate_expect(script, ledger, filter_ok, layout_detail)
    checks_ok = all(c["ok"] for c in checks)

    output_files = [all_receipts_rel, events_rel, history_rel] + batch_files
    hashes = {rel: sha256_file(outdir / rel) for rel in sorted(set(output_files))}
    manifest = {
        "scenario": script.get("scenario"),
        "script_path": str(script_path.name),
        "script_sha256": hashlib.sha256(script_bytes).hexdigest(),
        "filter": layout_detail,
        "checks": checks,
        "checks_passed": checks_ok and filter_ok,
        "receipt_count": len(ledger.receipts),
        "event_count": len(ledger.events),
        "output_sha256": hashes,
    }
    _write_json(outdir / "manifest.json", manifest)
    return {
        "scenario": script.get("scenario"),
        "outdir": str(outdir),
        "manifest": manifest,
        "checks": checks,
        "passed": manifest["checks_passed"],
        "receipts": ledger.receipts,
        "events": ledger.events,
        "output_hashes": hashes,
    }


def replay_twice(script_path: str | Path, canonical_dir: str | Path,
                 replay_dir: str | Path) -> dict:
    """跑两遍并逐文件比对哈希，证明可重放。"""
    r1 = run_scenario(script_path, canonical_dir)
    r2 = run_scenario(script_path, replay_dir)
    h1 = r1["output_hashes"]
    h2 = r2["output_hashes"]
    # manifest 自身也比对（其中 output_sha256 应一致）
    m1 = sha256_file(Path(r1["outdir"]) / "manifest.json")
    m2 = sha256_file(Path(r2["outdir"]) / "manifest.json")
    identical = h1 == h2 and m1 == m2
    return {"run1": r1, "run2": r2, "replay_identical": identical,
            "manifest_sha256": {"run1": m1, "run2": m2}}
