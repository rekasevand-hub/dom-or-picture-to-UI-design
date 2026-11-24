# -*- coding: utf-8 -*-
"""`--hybrid-preset refine` 的闭环轮数接线（P0）。

冷启动盲测踩到的坑：`src.main` 把"没传 `--loop-rounds`"当成 0 传给 `resolve_options`，
而 0 是"显式覆盖"，`refine` 预设里的 4 轮被静默吃掉——日志里连 `[loop]` 都没有。
"""

from __future__ import annotations

from src.hybrid.cli import loop_rounds_from_args, resolve_options
from src.main import _build_parser


def _args(*extra: str):
    return _build_parser().parse_args(
        ["--image", "x.png", "--route", "hybrid", *extra]
    )


def test_missing_loop_rounds_keeps_refine_preset() -> None:
    args = _args("--hybrid-preset", "refine")
    assert args.loop_rounds is None
    assert loop_rounds_from_args(args) is None
    options = resolve_options("refine", loop_rounds=loop_rounds_from_args(args))
    assert options["loop_rounds"] == 4


def test_explicit_zero_still_disables_the_loop() -> None:
    args = _args("--hybrid-preset", "refine", "--loop-rounds", "0")
    assert loop_rounds_from_args(args) == 0
    assert resolve_options("refine", loop_rounds=0)["loop_rounds"] == 0


def test_fast_preset_has_no_loop_by_default() -> None:
    args = _args("--hybrid-preset", "fast")
    assert resolve_options("fast", loop_rounds=loop_rounds_from_args(args))["loop_rounds"] == 0


def test_negative_loop_rounds_is_clamped() -> None:
    args = _args("--loop-rounds", "-3")
    assert loop_rounds_from_args(args) == 0


def test_no_thinking_budget_is_twenty_thousand() -> None:
    """密集页 R1 的预算：10000/14000 都会把 58同城 那种页面正常写完前就截断。"""
    from src.hybrid import core

    assert core.NO_THINKING_MAX_TOKENS == 20000
    assert core.RUNAWAY_CHARS == 36000  # 失控早停阀不动
    assert resolve_options("fast")["max_tokens"] == 20000
    assert resolve_options("refine")["max_tokens"] == 20000
