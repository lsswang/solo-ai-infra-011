#!/usr/bin/env bash
# 一键构建原生筛选库。被 run_acceptance.py 与 `python -m stage_ledger build` 调用。
set -euo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
OUT="${HERE}/../stage_ledger/libstagefilter.so"
CC_BIN="${CC:-cc}"

if ! command -v "${CC_BIN}" >/dev/null 2>&1; then
    echo "error: 找不到 C 编译器 ${CC_BIN}" >&2
    exit 127
fi

"${CC_BIN}" -std=c11 -O3 -Wall -Wextra -fPIC -shared \
    "${HERE}/stage_filter.c" -o "${OUT}"
echo "built ${OUT}"
