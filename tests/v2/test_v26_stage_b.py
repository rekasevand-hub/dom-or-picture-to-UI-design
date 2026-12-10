# -*- coding: utf-8 -*-
"""v2.6 阶段 B：B1 伪图标去毒 / B2 几何量尺 / B3 R1 思考档 / B4 规范。"""

from __future__ import annotations

import numpy as np
import pytest

from src.hybrid import core, tiers


# ── B1 伪图标前缀清洗（正反用例）─────────────────────────────────────

def _icon_image():
    """左小图标 + 断缝 + 正文（模拟真实按钮布局）。"""
    im = np.full((80, 400, 3), 255, dtype=np.uint8)
    im[20:52, 8:40] = 20          # 32×32 图标
    im[24:48, 70:200] = 20        # 正文
    return im


def _text_image():
    """连续文字（无断缝）：正常词不该被当成"图标+文字"。"""
    im = np.full((80, 400, 3), 255, dtype=np.uint8)
    im[20:52, 8:200] = 20
    return im


def test_hanzi_pseudo_icon_stripped_with_image_evidence():
    rows = [
        {"text": "口删除", "box": [0, 10, 240, 50]}, {"text": "删除", "box": [70, 10, 160, 50]},
        {"text": "山导入", "box": [0, 10, 240, 50]}, {"text": "导入", "box": [70, 10, 160, 50]},
        {"text": "十新建", "box": [0, 10, 240, 50]}, {"text": "新建", "box": [70, 10, 160, 50]},
        {"text": "十关注", "box": [0, 10, 240, 50]}, {"text": "关注", "box": [70, 10, 160, 50]},
    ]
    out, stripped, _spaced = core._clean_ocr_labels(rows, _icon_image())
    texts = [r["text"] for r in out]
    assert stripped == 4
    for word in ("删除", "导入", "新建", "关注"):
        assert word in texts
    assert sum(1 for r in out if r.get("leading_icon")) == 4


def test_pure_symbol_prefix_stripped_without_image():
    rows = [{"text": "■删除", "box": [0, 0, 100, 40]}, {"text": "删除", "box": [30, 0, 70, 40]}]
    out, stripped, _ = core._clean_ocr_labels(rows)
    assert stripped == 1 and out[0]["text"] == "删除"


@pytest.mark.parametrize("word", ["山东省", "口腔医院", "十字路口", "十分钟", "二十条", "门口店"])
def test_long_normal_words_never_stripped(word):
    """≥3 字正常词 + 连续文字图像：即便"去首字后 ≥2 字"也不许剥离。"""
    rows = [
        {"text": word, "box": [0, 10, 240, 50]},
        {"text": word[1:], "box": [70, 10, 160, 50]},
    ]
    out, stripped, _ = core._clean_ocr_labels(rows, _text_image())
    assert stripped == 0
    assert out[0]["text"] == word


def test_hanzi_prefix_without_image_is_conservative():
    """没有图像上下文时，汉字前缀一律不剥离（宁可不修，也不能误杀）。"""
    rows = [{"text": "口删除"}, {"text": "删除"}]
    out, stripped, _ = core._clean_ocr_labels(rows)
    assert stripped == 0 and out[0]["text"] == "口删除"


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
    """网格由图片资产框驱动：4 张等宽等距图 → cols=4, gap=20。"""
    texts = [
        {"text": f"卡{i}", "box": [40 + i * 140, 160, 120, 40]} for i in range(4)
    ]
    assets = [[40 + i * 180, 40, 160, 160] for i in range(4)]
    metrics = core._layout_metrics(texts, _image(), (800, 400), assets)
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


def test_profile_knob_default_does_not_override():
    """默认空串 = 不覆盖：沿用 tiers.py 里已验真的旗舰 R1（opus-medium）。"""
    import os

    from src.tuning.profile import TuningProfile

    assert TuningProfile.default().loop.r1_reasoning_effort == ""
    routes = tiers.build_routes("flagship", "r1", dict(os.environ))
    models = {r["channel"]: r["model"] for r in routes}
    assert models["opus"] == "claude-opus-5-5-medium"
    assert models["sonnet"].endswith("-low")
    assert "reasoning_effort" not in (routes[0]["params"] or {})


# ── B4 规范文案（通用性守卫）───────────────────────────────────────

def test_rules_have_no_page_specific_words():
    rules = core.ROUND1_RULES
    for banned in ("p4", "p5", "p6", "Temu", "CSDN", "BOM"):
        assert banned not in rules
    assert "content_inset_x" in rules
    assert "minmax(0,1fr)" in rules or "minmax(0, 1fr)" in rules


# ── B2 避字紧裁 / 卡片图片比例 ──────────────────────────────────────

def test_asset_box_shrinks_away_from_external_text():
    """紧贴图片右缘的独立导航文案 → 裁框右边收缩让开它。"""
    box = [0, 0, 200, 100]
    text_boxes = [[196, 20, 30, 20]]          # 只被切到一小条（<55%）
    out = core._shrink_box_away_from_texts(box, text_boxes)
    assert out[2] < 200
    assert out[0] == 0 and out[3] == 100


def test_asset_box_keeps_text_baked_inside():
    """大部分落在图内的文案是图片里的烘焙字，裁框不动。"""
    box = [0, 0, 200, 100]
    text_boxes = [[40, 40, 60, 20]]           # 完全在图内
    assert core._shrink_box_away_from_texts(box, text_boxes) == box


def test_card_grid_reports_image_aspect():
    assets = [[40 + i * 180, 40, 160, 160] for i in range(4)]   # 正方形图区
    grids = core._card_grids_from_assets(assets, (800, 400))
    assert grids and grids[0]["cols"] == 4
    assert grids[0]["image_aspect"] == pytest.approx(1.0)


# ── 真图预检暴露的两个边界（本轮补）───────────────────────────────

def test_repeated_symbol_prefix_is_not_icon():
    """`★★★★★1,159` 星级：第二个字符与首字符相同 → 不是"图标+文字"。"""
    out, stripped, _ = core._clean_ocr_labels([{"text": "★★★★★1,159"}, {"text": "★★★★1,159"}])
    assert stripped == 0
    assert out[0]["text"] == "★★★★★1,159"


def test_ascii_plus_prefix_is_icon():
    out, stripped, _ = core._clean_ocr_labels([{"text": "+新建"}, {"text": "新建"}])
    assert stripped == 1 and out[0]["text"] == "新建"


def test_content_inset_only_counts_left_region():
    """右下角大片文本不能把 content_inset_x 带跑。"""
    texts = [{"text": "正文", "box": [80, 40, 300, 30]} for _ in range(3)]
    texts += [{"text": "右栏", "box": [2100, 40 + i * 30, 200, 25]} for i in range(6)]
    metrics = core._layout_metrics(texts, _image(), (2544, 400))
    assert metrics["content_inset_x"] == 80


def test_card_grid_from_assets_five_columns():
    """五列商品图（含内边距导致的 gap≈0）应识别为 5 列。"""
    boxes = [
        [128, 711, 357, 409], [560, 672, 460, 448], [1020, 672, 468, 448],
        [1559, 690, 352, 414], [1984, 681, 448, 439],
    ]
    grids = core._card_grids_from_assets(boxes, (2544, 1336))
    assert grids and grids[0]["cols"] == 5
    assert grids[0]["image_aspect"] == pytest.approx(0.965, abs=0.01)


def test_card_grid_ignores_scattered_and_tiny_assets():
    """散落大图、工具栏小图标都不算卡片流（宁缺毋滥）。"""
    assert core._card_grids_from_assets(
        [[0, 0, 400, 400], [900, 0, 400, 400], [2000, 0, 400, 400]], (2544, 1336)
    ) == []
    assert core._card_grids_from_assets(
        [[80, 60, 40, 40], [140, 60, 40, 40], [200, 60, 40, 40]], (2544, 1336)
    ) == []


def test_card_grid_requires_three():
    assert core._card_grids_from_assets([[80, 100, 440, 440], [560, 100, 440, 440]], (2544, 1336)) == []


def test_layout_metrics_grids_are_asset_driven():
    """文字框再多也不会凭空造出网格。"""
    texts = [{"text": f"项{i}", "box": [40 + i * 140, 140, 120, 40]} for i in range(6)]
    metrics = core._layout_metrics(texts, _image(), (800, 400), [])
    assert metrics["card_grids"] == []
