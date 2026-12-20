"""CC-Pulse TUI 选择器单元测试。"""

from __future__ import annotations

import importlib
import os
import sys

# 项目 src 目录加入 sys.path
_src = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src")
if _src not in sys.path:
    sys.path.insert(0, _src)


def _reload_tui():
    """强制重新加载模块（确保从源码加载）。"""
    if "cc_pulse.tui" in sys.modules:
        del sys.modules["cc_pulse.tui"]
    return importlib.import_module("cc_pulse.tui")


mod = _reload_tui()

PASS = 0
FAIL = 0


def test(desc: str, ok: bool, detail: str = ""):
    global PASS, FAIL
    if ok:
        PASS += 1
        print(f"  ✓ {desc}")
    else:
        FAIL += 1
        print(f"  ✗ {desc} {detail}")


# ============ _is_tty ============

print("\n[Unit] _is_tty 非交互环境")

test(
    "管道环境 _is_tty() 返回 False",
    not mod._is_tty(),
    f"result={mod._is_tty()}",
)


# ============ select 非 TTY 降级 ============

print("\n[Unit] select 非 TTY 降级")

result = mod.select(["a", "b", "c"], title="test")
test(
    "非 TTY 环境 select 返回 None",
    result is None,
    f"result={result!r}",
)


# ============ select_providers 非 TTY 降级 ============

print("\n[Unit] select_providers 非 TTY 降级")


class FakeProvider:
    def __init__(self, name, **kw):
        self.name = name
        self.is_current = kw.get("is_current", False)
        self.in_failover = kw.get("in_failover", False)
        self.notes = kw.get("notes", "")
        self.app_type = kw.get("app_type", "claude")


fp1 = FakeProvider("provider_a", is_current=True, notes="限制并发")
fp2 = FakeProvider("provider_b", in_failover=True)
fp3 = FakeProvider("provider_c", app_type="openclaw")

result = mod.select_providers([fp1, fp2, fp3])
test(
    "非 TTY 环境 select_providers 返回 None",
    result is None,
    f"result={result!r}",
)


# ============ select 空列表 ============

print("\n[Unit] select 空列表")

result = mod.select([], title="test")
test(
    "空列表返回空 list",
    result == [],
    f"result={result!r}",
)

result = mod.select_providers([])
test(
    "select_providers 空列表返回空 list",
    result == [],
    f"result={result!r}",
)


# ============ ANSI 常量 ============

print("\n[Unit] ANSI 常量")

test("HIDE_CURSOR 以 ESC[ 开头", mod._HIDE_CURSOR.startswith("\x1b["))
test("SHOW_CURSOR 以 ESC[ 开头", mod._SHOW_CURSOR.startswith("\x1b["))
test("CLEAR_LINE 以 ESC[ 开头", mod._CLEAR_LINE.startswith("\x1b["))
test("MOVE_UP 以 ESC[ 开头", mod._MOVE_UP.startswith("\x1b["))


# ============ Unix 方向键驱动 select（回归：\x1b[A 不匹配 \x1bA） ============

print("\n[Unit] select 接受 Unix 方向键序列")


def _drive_select(keys, n=3):
    """模拟 TTY，按序喂按键，返回 select 结果。"""
    key_iter = iter(keys)
    orig_tty, orig_getch, orig_print = mod._is_tty, mod._getch, mod._print_lines
    mod._is_tty = lambda: True
    mod._getch = lambda: next(key_iter)
    mod._print_lines = lambda lines, redraw_from=0: None
    try:
        return mod.select([f"opt{i}" for i in range(n)])
    finally:
        mod._is_tty, mod._getch, mod._print_lines = orig_tty, orig_getch, orig_print


result = _drive_select(["\x1b[B", "\r"])
test("Unix ↓(ESC[B) 移动光标后回车选中第 2 项", result == [1], f"result={result!r}")

result = _drive_select(["\x1b[B", "\x1b[A", "\r"])
test("Unix ↓ 后 ↑(ESC[A) 回到第 1 项", result == [0], f"result={result!r}")

result = _drive_select(["\x1b[B", " ", "\r"])
test("Unix ↓ 后空格勾选第 2 项", result == [1], f"result={result!r}")

result = _drive_select(["down", "\r"])
test("Windows down 键码仍兼容", result == [1], f"result={result!r}")

result = _drive_select(["\x1b[B", "\x1b"])
test("ESC 取消返回 None", result is None, f"result={result!r}")


# ============ 汇总 ============

print(f"\n总计: {PASS} PASS, {FAIL} FAIL")
sys.exit(1 if FAIL else 0)
