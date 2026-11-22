# -*- coding: utf-8 -*-
"""文案零退化的两条通用硬护栏（DOM 多重集 / 单行折行与隐性裁切）。

背景：v1.5 的假图标雷达把图标换成了 inline `<svg>`，暴露出两处"浏览器看得见、
发射端画不出来"的丢字，`text_hits` 集合差与 `text_clip_px` 都测不到：

1. **同名副本掩盖**：`推荐` / `CANN` 在侧栏也有副本，删掉顶栏那一份，集合差是空的；
2. **单行被挤**：`.c3` 撑宽把 `.c4` 压窄 → 编译器用"只覆盖直接文本"的 measuredLines
   出字，`<b>安全提醒</b>` 前缀整段消失；`.tab` 比父带高 5px 被 `overflow:hidden` 裁掉，
   8 枚胶囊文字整排消失。两者 `scrollWidth` 都不溢出。

覆盖：
- `text_fragment_delta`：Counter 频次下降（掉一份也拦）
- `text_wrap_regress`：1 行→≥2 行 / 新增纵向裁切 / 新增单行混合内容
- `decide()` 的四条反例与两条"不误伤"
- `STRUCTURE_JS` 的采集形状
"""

from __future__ import annotations

from collections import Counter
from pathlib import Path

import pytest

from src.hybrid import core, loop


# ── 1. 多重集（Counter） ────────────────────────────────────────────────────


def _structure(fragments=None, lines=None, mixed=None, clipped=None) -> dict:
    return {
        "text_fragments": list(fragments or []),
        "text_lines": list(lines or []),
        "mixed_run_risk": list(mixed or []),
        "clipped_text": list(clipped or []),
    }


def test_text_fragment_delta_catches_one_missing_copy() -> None:
    best = _structure(["推荐", "推荐", "OpenHarmony", "CANN"])
    cand = _structure(["推荐", "OpenHarmony", "CANN"])
    delta = loop.text_fragment_delta(best, cand)
    assert delta["lost_count"] == 1
    assert delta["lost"] == ["推荐"]
    assert delta["pairs"] == [{"text": "推荐", "before": 2, "after": 1}]


def test_text_fragment_delta_ignores_symbol_only_fragments() -> None:
    """符号字形换成 svg 不算丢字（与 `readable()` 同口径）。"""
    best = _structure(["▣", "收件箱", "☆ 已加星标"])
    cand = _structure(["收件箱", "☆ 已加星标"])
    assert loop.text_fragment_delta(best, cand)["lost_count"] == 0


def test_text_fragment_delta_allows_new_copies() -> None:
    best = _structure(["推荐"])
    cand = _structure(["推荐", "推荐", "热点"])
    assert loop.text_fragment_delta(best, cand)["lost_count"] == 0


# ── 2. 折行 / 裁切 / 混合内容 ──────────────────────────────────────────────


def test_text_wrap_regress_flags_single_line_squeezed_to_two() -> None:
    best = _structure(lines=[{"t": "安全提醒 - 您的账号…", "n": 1, "m": 1}])
    cand = _structure(lines=[{"t": "安全提醒 - 您的账号…", "n": 2, "m": 1}])
    regress = loop.text_wrap_regress(best, cand)
    assert regress["count"] == 1
    assert regress["wrapped"][0]["to"] == 2


def test_text_wrap_regress_does_not_punish_leaf_wrapping() -> None:
    """叶子节点自己折成两行，发射端能按自己的行框全画出来 → 不算丢字。"""
    best = _structure(lines=[{"t": "生产订单", "n": 1, "m": 0}])
    cand = _structure(lines=[{"t": "生产订单", "n": 2, "m": 0}])
    assert loop.text_wrap_regress(best, cand)["count"] == 0


def test_text_wrap_regress_does_not_punish_real_multiline() -> None:
    """本来就是 3 行的段落，继续是 3 行（或 4 行）不算退化。"""
    best = _structure(lines=[{"t": "这是一段正文", "n": 3, "m": 1}])
    cand = _structure(lines=[{"t": "这是一段正文", "n": 4, "m": 1}])
    assert loop.text_wrap_regress(best, cand)["count"] == 0


def test_text_wrap_regress_flags_new_vertical_clip() -> None:
    best = _structure(clipped=[])
    cand = _structure(
        clipped=[{"text": "推荐", "box": [384, 103, 1512, 41], "overflow": 6}]
    )
    regress = loop.text_wrap_regress(best, cand)
    assert regress["count"] == 1
    assert regress["clipped"][0]["overflow"] == 6


def test_text_wrap_regress_allows_clip_that_shrinks() -> None:
    """ERP 侧栏本来就裁 98px，这轮修到 72px 是进展，不能拦。"""
    best = _structure(clipped=[{"text": "侧栏", "box": [0, 80, 375, 1182], "overflow": 98}])
    cand = _structure(clipped=[{"text": "侧栏", "box": [0, 80, 375, 1182], "overflow": 72}])
    assert loop.text_wrap_regress(best, cand)["count"] == 0


def test_text_wrap_regress_flags_new_mixed_run_risk() -> None:
    best = _structure(mixed=[])
    cand = _structure(
        mixed=[{"text": "安全提醒 - 您的账号…", "box": [1045, 621, 1325, 46], "ratio": 0.88}]
    )
    regress = loop.text_wrap_regress(best, cand)
    assert regress["count"] == 1
    assert regress["mixed"][0]["ratio"] == 0.88


def test_text_wrap_regress_allows_preexisting_mixed_run_risk() -> None:
    best = _structure(mixed=[{"text": "安全提醒 - 您的账号…", "ratio": 0.88}])
    cand = _structure(mixed=[{"text": "安全提醒 - 您的账号…", "ratio": 0.9}])
    assert loop.text_wrap_regress(best, cand)["count"] == 0


# ── 3. decide() 硬回滚 ─────────────────────────────────────────────────────


def _entry(within30: float = 85.0, within15: float = 79.0, **gate) -> dict:
    base_gate = {
        "ok": True,
        "reasons": [],
        "warnings": [],
        "absolute_ratio": 0.02,
        "text_coverage": 0.9,
        "semantic_widgets": {"button": 2, "input": 1, "table": 0, "total": 3},
        "canvas_overflow": {},
        "nav_missing": [],
        "asset_reuse": [],
        "text_clip": {"px": 0, "samples": []},
    }
    base_gate.update(gate)
    return {
        "metrics": {"within30": within30, "within15": within15, "mean": 5.0},
        "gate": base_gate,
        "html": "x.html",
        "browser_png": "x.png",
    }


def test_decide_rolls_back_when_a_duplicate_fragment_disappears() -> None:
    best = _entry()
    cand = _entry(85.4, 79.3)  # 分数还涨了
    info = {
        "fragments": {"lost": ["推荐"], "lost_count": 1},
        "wrap": {"count": 0},
    }
    decision = loop.decide(best, cand, structure_info=info)
    assert decision["accept"] is False
    assert "文案频次下降" in decision["detail"]
    assert "推荐" in decision["detail"]


def test_decide_rolls_back_when_single_line_wraps() -> None:
    best = _entry()
    cand = _entry(85.4, 79.3)
    info = {
        "fragments": {"lost": [], "lost_count": 0},
        "wrap": {
            "count": 1,
            "wrapped": [{"text": "安全提醒", "from": 1, "to": 2}],
            "clipped": [],
            "mixed": [],
        },
    }
    decision = loop.decide(best, cand, structure_info=info)
    assert decision["accept"] is False
    assert "单行→2 行" in decision["detail"]


def test_decide_rolls_back_on_vertical_clip() -> None:
    best = _entry()
    cand = _entry(85.4, 79.3)
    info = {
        "fragments": {"lost": [], "lost_count": 0},
        "wrap": {"count": 1, "wrapped": [], "clipped": [{"text": "推荐", "overflow": 6}], "mixed": []},
    }
    decision = loop.decide(best, cand, structure_info=info)
    assert decision["accept"] is False
    assert "纵向裁切 6px" in decision["detail"]


def test_decide_rolls_back_on_mixed_run_prefix_loss() -> None:
    best = _entry()
    cand = _entry(85.4, 79.3)
    info = {
        "fragments": {"lost": [], "lost_count": 0},
        "wrap": {"count": 1, "wrapped": [], "clipped": [], "mixed": [{"text": "安全提醒", "ratio": 0.88}]},
    }
    decision = loop.decide(best, cand, structure_info=info)
    assert decision["accept"] is False
    assert "单行混合内容丢前缀" in decision["detail"]


def test_decide_still_accepts_when_text_signals_are_clean() -> None:
    best = _entry()
    cand = _entry(86.0, 79.8)
    info = {
        "fragments": {"lost": [], "lost_count": 0},
        "wrap": {"count": 0, "wrapped": [], "clipped": [], "mixed": []},
    }
    assert loop.decide(best, cand, structure_info=info)["accept"] is True


# ── 4. STRUCTURE_JS 采集形状（真跑一次 DOM）────────────────────────────────


def _structure_of(html: str, tmp_path: Path, *, width: int = 420, height: int = 320) -> dict:
    pytest.importorskip("playwright")
    from playwright.sync_api import sync_playwright

    path = tmp_path / "page.html"
    path.write_text(html, encoding="utf-8")
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True)
        try:
            page = browser.new_page(viewport={"width": width, "height": height})
            page.goto(path.resolve().as_uri(), wait_until="domcontentloaded")
            structure = page.evaluate(core.STRUCTURE_JS, {"canvas_height": height})
        finally:
            browser.close()
    return core.structure_gate(structure, 1.0, {"width": width, "height": height}, nav_expected={})


def test_structure_js_counts_duplicate_fragments(tmp_path: Path) -> None:
    html = """<!doctype html><body style="margin:0;width:420px">
      <div style="width:200px">OpenHarmony</div>
      <div style="width:200px">OpenHarmony</div>
      <div style="width:200px">推荐</div>
    </body>"""
    gate = _structure_of(html, tmp_path)
    counts = Counter(gate["text_fragments"])
    assert counts["OpenHarmony"] == 2
    assert counts["推荐"] == 1


def test_structure_js_reports_wrapped_and_clipped_text(tmp_path: Path) -> None:
    html = """<!doctype html><body style="margin:0;width:420px">
      <!-- 单行容器：一句话占一行 -->
      <div id="one" style="width:240px;font-size:16px">安全提醒</div>
      <!-- 真多行段落：必须记到 n>=2，不能被当成"单行被挤" -->
      <p style="width:90px;margin:6px 0;font-size:16px;line-height:20px">
        这是一段会折成好几行的正文用来确认多行段落不会进单行表
      </p>
      <!-- 纵向裁切：父带 20px，子 40px -->
      <div style="height:20px;overflow:hidden">
        <div style="height:40px;font-size:14px">被裁掉的文字</div>
      </div>
      <!-- 单行混合内容：<b> 前缀 + 很长的直接文本 -->
      <div style="width:200px;white-space:nowrap;font-size:14px">
        <b>安全提醒</b> - 您的账号中添加了一个新的通行密钥如果您的密码泄露请立即修改
      </div>
    </body>"""
    gate = _structure_of(html, tmp_path, height=360)

    lines = {row["t"]: row["n"] for row in gate["text_lines"]}
    assert lines.get("安全提醒") == 1
    assert any(text.startswith("这是一段会折成好几行") and n >= 2 for text, n in lines.items())

    assert gate["clipped_text"], "父带裁切必须被采到"
    assert max(item["overflow"] for item in gate["clipped_text"]) >= 16

    assert gate["mixed_run_risk"], "单行混合内容前缀风险必须被采到"
    assert any(item["text"].startswith("安全提醒") for item in gate["mixed_run_risk"])
