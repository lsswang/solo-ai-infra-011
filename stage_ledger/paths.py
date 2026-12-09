"""仓库内固定路径。"""
from pathlib import Path

PACKAGE_DIR = Path(__file__).resolve().parent
WORKSPACE_DIR = PACKAGE_DIR.parent
NATIVE_DIR = WORKSPACE_DIR / "native"
NATIVE_SRC = NATIVE_DIR / "stage_filter.c"
LIB_PATH = PACKAGE_DIR / "libstagefilter.so"
SCENARIO_DIR = WORKSPACE_DIR / "scenarios"
ARTIFACT_DIR = WORKSPACE_DIR / "artifacts"
RECEIPT_DIR = ARTIFACT_DIR / "receipts"
REPORT_DIR = WORKSPACE_DIR / "report"

MAIN_PLAN_PACKED = ARTIFACT_DIR / "main_plan_packed.jsonl"
MAIN_ORACLE_BIN = ARTIFACT_DIR / "oracle_expected.bin"
BIG_RECEIPTS = RECEIPT_DIR / "big_retention_receipts.jsonl"

BENCH_REPORT = REPORT_DIR / "bench_report.json"
ACCEPTANCE_REPORT = REPORT_DIR / "acceptance_report.json"
ACCEPTANCE_MD = REPORT_DIR / "验收报告.md"

for _d in (ARTIFACT_DIR, RECEIPT_DIR, REPORT_DIR):
    _d.mkdir(parents=True, exist_ok=True)
