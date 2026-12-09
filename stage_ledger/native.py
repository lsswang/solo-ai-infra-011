"""Python → 原生产物（libstagefilter.so）的 ctypes 绑定。

设计要点：
- 所有跨边界数组都以 ``array('i')``（C int32）或 ctypes 缓冲区传入，
  指针取 ``buffer_info()[0]`` / ``addressof``，避免逐元素封送；
- 原生侧按帧分块写出，Python 侧逐块消费，大输出不整体物化；
- 本模块只负责绑定与块循环，计时与消费策略在 filter_pipeline / bench 中。
"""
from __future__ import annotations

import ctypes
import os
import subprocess
import sys
from array import array
from pathlib import Path
from typing import Iterator, Sequence

from . import paths

LAYOUT_PACKED = 0
LAYOUT_STRIDED = 1
COND_STRIDE = 8  # 主样例每张订单最多 8 项条件，间隔布局固定步长


class NativeBuildError(RuntimeError):
    pass


def build_native(lib_path: Path | None = None,
                 src: Path | None = None,
                 compiler: str | None = None) -> Path:
    """调用 C 编译器构建共享库；已存在且比源文件新时直接复用。"""
    lib_path = lib_path or paths.LIB_PATH
    src = src or paths.NATIVE_SRC
    compiler = compiler or os.environ.get("CC", "cc")
    if lib_path.exists() and lib_path.stat().st_mtime >= src.stat().st_mtime:
        return lib_path
    cmd = [compiler, "-std=c11", "-O3", "-Wall", "-Wextra", "-fPIC",
           "-shared", str(src), "-o", str(lib_path)]
    proc = subprocess.run(cmd, capture_output=True, text=True)
    if proc.returncode != 0:
        raise NativeBuildError(
            f"原生库构建失败（{' '.join(cmd)}）\n{proc.stderr}")
    return lib_path


def ensure_lib() -> Path:
    lib = Path(os.environ.get("STAGE_FILTER_LIB", paths.LIB_PATH))
    if not lib.exists():
        build_native(lib_path=lib)
    return lib


_LIB: ctypes.CDLL | None = None


def load_lib() -> ctypes.CDLL:
    global _LIB
    if _LIB is None:
        lib_path = ensure_lib()
        _LIB = ctypes.CDLL(str(lib_path))
        _configure(_LIB)
    return _LIB


def _configure(lib: ctypes.CDLL) -> None:
    lib.sf_version.restype = ctypes.c_char_p

    lib.sf_create.restype = ctypes.c_void_p
    lib.sf_create.argtypes = [
        ctypes.c_void_p,  # eq_id
        ctypes.c_void_p,  # eq_wh
        ctypes.c_void_p,  # eq_cap
        ctypes.c_void_p,  # eq_reg
        ctypes.c_int32,   # n_eq
        ctypes.c_void_p,  # eq_cond_off
        ctypes.c_void_p,  # eq_conds
        ctypes.c_int32,   # n_cond vocabulary
    ]

    lib.sf_destroy.restype = None
    lib.sf_destroy.argtypes = [ctypes.c_void_p]

    lib.sf_process.restype = ctypes.c_int32
    lib.sf_process.argtypes = [
        ctypes.c_void_p,  # session
        ctypes.c_int32,   # layout
        ctypes.c_int32,   # stride
        ctypes.c_void_p,  # ord_wh
        ctypes.c_void_p,  # ord_cap
        ctypes.c_void_p,  # ord_off
        ctypes.c_void_p,  # ord_conds
        ctypes.c_int32,   # order_begin
        ctypes.c_int32,   # order_end
        ctypes.c_void_p,  # out uint32
        ctypes.c_int32,   # out_words
        ctypes.POINTER(ctypes.c_int32),  # next_order
    ]


def version() -> str:
    return load_lib().sf_version().decode("ascii")


def _ptr(arr: array) -> int:
    """array('i') 缓冲区首地址（数组生命周期由调用方持有）。"""
    return arr.buffer_info()[0]


class NativeSession:
    """持有原生筛选会话及其全部输入数组的引用。"""

    def __init__(self,
                 eq_id: array, eq_wh: array, eq_cap: array, eq_reg: array,
                 eq_cond_off: array, eq_conds: array, n_cond: int):
        self._lib = load_lib()
        # 保持数组引用，防止原生会话使用期间缓冲区被回收。
        self._refs = [eq_id, eq_wh, eq_cap, eq_reg,
                      eq_cond_off, eq_conds]
        self.handle = self._lib.sf_create(
            _ptr(eq_id), _ptr(eq_wh), _ptr(eq_cap), _ptr(eq_reg),
            len(eq_id), _ptr(eq_cond_off), _ptr(eq_conds), n_cond)
        if not self.handle:
            raise RuntimeError("sf_create 返回空句柄，原生筛选会话建立失败")

    def process(self, layout: int, stride: int,
                ord_wh: array, ord_cap: array,
                ord_off: array | None, ord_conds: array,
                begin: int, end: int,
                out: ctypes.Array) -> tuple[int, int]:
        nxt = ctypes.c_int32(0)
        off_ptr = _ptr(ord_off) if ord_off is not None else None
        used = self._lib.sf_process(
            self.handle, layout, stride,
            _ptr(ord_wh), _ptr(ord_cap), off_ptr, _ptr(ord_conds),
            begin, end, ctypes.addressof(out), len(out),
            ctypes.byref(nxt))
        if used < 0:
            raise RuntimeError(f"sf_process 返回错误码 {used}")
        return used, nxt.value

    def close(self) -> None:
        if getattr(self, "handle", None):
            self._lib.sf_destroy(self.handle)
            self.handle = None

    def __enter__(self) -> "NativeSession":
        return self

    def __exit__(self, *exc) -> None:
        self.close()


def block_stream(session: NativeSession, layout: int, stride: int,
                 ord_wh: array, ord_cap: array,
                 ord_off: array | None, ord_conds: array,
                 n_ord: int, block_words: int = 1 << 18
                 ) -> Iterator[tuple[ctypes.Array, int]]:
    """逐块驱动原生筛选，yield (输出字缓冲区, 已用字数)。

    每块内部包含若干完整帧；调用方负责解析。最后一块后 begin==n_ord。
    """
    out = (ctypes.c_uint32 * block_words)()
    begin = 0
    guard = 0
    while begin < n_ord:
        used, nxt = session.process(
            layout, stride, ord_wh, ord_cap, ord_off, ord_conds,
            begin, n_ord, out)
        if nxt <= begin:
            raise RuntimeError(
                f"原生块推进异常: begin={begin} next={nxt} used={used}")
        yield out, used
        begin = nxt
        guard += 1
        if guard > n_ord + 1:  # 防御性上限
            raise RuntimeError("块循环超过订单数，疑似协议错误")


def parse_frames(buf: ctypes.Array, used: int) -> Iterator[tuple[int, list[int]]]:
    """把一块帧缓冲解析为 (全局订单号, 器材编号列表)，按帧顺序。"""
    p = 0
    while p < used:
        order_idx = int(buf[p])
        count = int(buf[p + 1])
        p += 2
        ids = [int(buf[p + k]) for k in range(count)]
        p += count
        yield order_idx, ids
