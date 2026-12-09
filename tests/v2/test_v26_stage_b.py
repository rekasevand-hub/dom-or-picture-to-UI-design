# -*- coding: utf-8 -*-
"""v2.6 阶段 B：B1 伪图标去毒 / B2 几何量尺 / B3 R1 思考档 / B4 规范。"""

from __future__ import annotations

import numpy as np
import pytest

from src.hybrid import core, tiers


# ── B1 伪图标前缀清洗（正反用例）─────────────────────────────────────

def test_pseudo_icon_prefix_is_stripped():
    rows = [
        {"text": "口删除"}, {"text": "山导入"}, {"text": "山导出"},
        {"text": "十新建"}, {"text": "十关注"},
        {"text": "删除"}, {"text": "导入"}, {"text": "导出"},
        {"text": "新建"}, {"text": "关注"},
    ]
    out, stripped, _spaced = core._clean_ocr_labels(rows)
    texts = [r["text"] for r in out]
    assert stripped == 5
    for word in ("删除", "导入", "导出", "新建", "关注"):
        assert word in texts
        assert not any(t.startswith(g) and t.endswith(word) for g in core._ICON_GLYPHS for t in texts)
    assert sum(1 for r in out if r.get("leading_icon")) == 5


@pytest.mark.parametrize("word", ["山东", "口腔", "十分", "二十", "门口"])
def test_normal_words_are_never_stripped(word):
    out, stripped, _ = core._clean_ocr_labels([{"text": word}, {"text": "删除"}])
    assert stripped == 0
    assert [r["text"] for r in out] == [word, "删除"]


def test_strip_requires_independent_label():
    """`口福` 这种：去掉首字后"福"不是独立标签 → 不动。"""
    out, stripped, _ = core._clean_ocr_labels([{"text": "口福"}])
    assert stripped == 0 and out[0]["text"] == "口福"


# ── B1 英文粘连修复 ─────────────────────────────────────────────────

def test_camel_case_gets_spaces():
    assert core._fix_latin_spacing("RCCorrelationScaleFactor") == "RC Correlation Scale Factor"
    assert core._fix_latin_spacing("CorrelationScaleFactor") == "Correlation Scale Factor"


@pytest.mark.parametrize("word", ["Temu", "VIP", "OK", "NVIDIA"])
def test_short_latin_untouched(word):
    assert core._fix_latin_spacing(word) == word


def test_chinese_text_untouched():
    assert core._fix_latin_spacing("获取应用") == "获取应用"


# ── B2 几何量尺 ──────────────────────────────────────────────────────

def _image(h=400, w=800):
    return np.full((h, w, 3), 245, dtype=np.uint8)


def test_layout_metrics_reports_inset_and_columns():
    texts = [
        {"text": "标题", "box": [40, 20, 200, 30]},
        {"text": "正文一", "box": [40, 70, 300, 30]},
        {"text": "侧栏", "box": [620, 70, 120, 30]},
    ]
    metrics = core._layout_metrics(texts, _image(), (800, 400))
    assert metrics["content_inset_x"] == 40
    assert len(metrics["columns"]) >= 1
    assert round(sum(c["width_pct"] for c in metrics["columns"]), 1) == pytest.approx(100.0, abs=0.5)


def test_layout_metrics_detects_card_grid():
    widths = [120, 120, 120, 120]
    texts = [
        {"text": f"卡{i}", "box": [40 + i * 140, 100, 120, 40]} for i in range(4)
    ]
    metrics = core._layout_metrics(texts, _image(), (800, 400))
    assert metrics["card_grids"], "等宽等距的一行应被识别成卡片网格"
    grid = metrics["card_grids"][0]
    assert grid["cols"] == 4
    assert grid["gap"] == 20


def test_layout_metrics_empty_input():
    assert core._layout_metrics([], _image(), (800, 400)) == {}


# ── B3 R1 思考档（双协议）──────────────────────────────────────────

def test_r1_effort_none_maps_claude_to_low_suffix():
    """Claude 只靠模型名后缀切档，绝不带 reasoning_effort 参数。"""
    routes = tiers.build_routes("flagship", "r1", {"VISION_API_KEY_ANTHROPIC": "k"}, effort_override="none")
    claude = [r for r in routes if r["channel"] in ("opus", "sonnet")]
    assert claude and all(r["model"].endswith("-low") for r in claude)
    assert all("reasoning_effort" not in (r["params"] or {}) for r in claude)


def test_deepseek_uses_extra_body_reasoning_effort():
    routes = tiers.build_routes("flagship", "r1", {"VISION_API_KEY": "k"}, effort_override="none")
    deep = [r for r in routes if r["channel"] == "deepseek"]
    assert deep
    body = (deep[0]["params"] or {}).get("extra_body") or {}
    assert body.get("reasoning_effort") == "none"
    assert "reasoning_effort" not in (deep[0]["params"] or {})


def test_profile_knob_default_is_none():
    from src.tuning.profile import TuningProfile

    assert TuningProfile.default().loop.r1_reasoning_effort == "none"


# ── B4 规范文案（通用性守卫）───────────────────────────────────────

def test_rules_have_no_page_specific_words():
    rules = core.ROUND1_RULES
    for banned in ("p4", "p5", "p6", "Temu", "CSDN", "BOM"):
        assert banned not in rules
    assert "content_inset_x" in rules
    assert "minmax(0,1fr)" in rules or "minmax(0, 1fr)" in rules
