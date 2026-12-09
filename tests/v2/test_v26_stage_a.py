# -*- coding: utf-8 -*-
"""v2.6 阶段 A：跨版型现代 CSS 六处边界的回归单测。"""

from __future__ import annotations

import pytest

from src.app.services.rendering.adapter_base import _single_line_text
from src.app.services.structure.font_provenance import (
    ensure_cjk_font_family,
    normalize_font_face_family,
    resolve_cjk_font_family,
)
from src.app.utils.style_utils import (
    RADIUS_FULL_SENTINEL,
    build_style,
    parse_border_radius,
    parse_css_gradient,
)


# ── 1. 圆角哨兵 ─────────────────────────────────────────────────────────

def test_scientific_notation_radius_is_accepted():
    """Chromium 对 `rounded-full` 报 `3.35544e+07px`，不许判非法丢弃。"""
    parsed = parse_border_radius("3.35544e+07px")
    assert parsed is not None
    assert parsed[0] >= RADIUS_FULL_SENTINEL


def test_full_radius_clamps_to_half_short_side():
    style = build_style(borderRadius="3.35544e+07px", box=(144, 64))
    assert style["borderRadius"] == 32


def test_normal_radius_untouched():
    style = build_style(borderRadius="17px", box=(300, 120))
    assert style["borderRadius"] == 17


def test_radius_never_exceeds_half_short_side():
    style = build_style(borderRadius="999px", box=(100, 40))
    assert style["borderRadius"] <= 20


# ── 2. CSS Color 4 插值修饰剥离 ────────────────────────────────────────

@pytest.mark.parametrize(
    "css",
    [
        "linear-gradient(in oklab, rgb(255, 88, 54) 0%, rgb(252, 75, 41) 100%)",
        "linear-gradient(to right in oklab, rgb(255, 88, 54) 0%, rgb(252, 75, 41) 100%)",
        "linear-gradient(to right bottom in oklch shorter hue, #fff 0%, #000 100%)",
        "linear-gradient(in srgb, rgb(0, 0, 0) 0%, rgb(255, 255, 255) 100%)",
    ],
)
def test_color4_interpolation_modifier_is_stripped(css):
    parsed = parse_css_gradient(css)
    assert parsed is not None
    assert len(parsed["stops"]) == 2


def test_plain_gradient_still_parses():
    parsed = parse_css_gradient("linear-gradient(90deg, rgb(245, 238, 230) 0%, rgb(255, 255, 255) 100%)")
    assert parsed is not None


# ── 3. CJK 字面名归一化 ────────────────────────────────────────────────

@pytest.mark.parametrize(
    "face,family",
    [
        ("Noto Sans SC Thin", "Noto Sans SC"),
        ("Noto Sans SC Light", "Noto Sans SC"),
        ("Noto Sans SC Bold", "Noto Sans SC"),
        ("Noto Sans SC", "Noto Sans SC"),
        ("Microsoft YaHei UI", "Microsoft YaHei UI"),
        ("Helvetica Neue", "Helvetica Neue"),
    ],
)
def test_face_name_normalization(face, family):
    assert normalize_font_face_family(face) == family


def test_cjk_prefers_requested_stack_over_resolved_face():
    """`fontFamily` 已被覆盖成 Thin 时，仍要按请求栈落回 `Noto Sans SC`。"""
    nodes = [
        {
            "text": "平台包邮",
            "fontFamily": "Noto Sans SC Thin",
            "fontFamilyRequested": 'Roboto, "Noto Sans SC", Arial, sans-serif',
        }
    ]
    summary = ensure_cjk_font_family(nodes)
    assert summary["cjk_resolved_count"] == 1
    assert nodes[0]["fontFamily"] == "Noto Sans SC"


def test_pure_latin_never_touched():
    assert resolve_cjk_font_family('Roboto, "Noto Sans SC", sans-serif', "BOM") is None


# ── 4. 短内联单行判定 + 反例 ───────────────────────────────────────────

def test_short_inline_fragment_is_single_line():
    """`.46`：盒宽 8px、字号 29 → 自然宽约 48px，必须按单行落地。"""
    spec = {"text": ".46", "width": 8, "height": 35, "fontSize": 29, "lines": ["4", "6"]}
    assert _single_line_text(spec) is True


def test_narrow_table_cell_is_not_forced_single_line():
    """窄表格单元（`序号` 16px、盒宽 37）不算"装不下"，保持原判定。"""
    spec = {"text": "序号", "width": 37, "height": 24, "fontSize": 16}
    assert _single_line_text(spec) is False


def test_long_paragraph_is_not_forced_single_line():
    spec = {
        "text": "这是一段会被正常折行的正文内容，长度远远超过六个字",
        "width": 200,
        "height": 120,
        "fontSize": 18,
        "lines": ["a", "b", "c"],
    }
    assert _single_line_text(spec) is False


def test_measured_single_line_still_wins():
    spec = {"text": "任意长文本内容", "textEmLines": 1, "width": 400}
    assert _single_line_text(spec) is True


# ── 5. 同框纯色副本去重（渐变容器的圆形/边框/子文字被盖死）────────────

def test_flat_duplicate_container_is_dropped():
    from src.app.services.som.direct_design import _drop_flat_duplicate_containers

    rich = {
        "type": "container", "x": 10, "y": 20, "width": 100, "height": 40,
        "style": {"fillColor": "#fff8eb", "gradient": {"type": "linear"},
                  "borderRadius": 20, "borderWidth": 2},
    }
    flat = {
        "type": "container", "x": 10, "y": 20, "width": 100, "height": 40,
        "style": {"fillColor": "#fff8eb"},
    }
    text = {"type": "text", "x": 12, "y": 24, "width": 60, "height": 20, "text": "标签"}
    kept, dropped = _drop_flat_duplicate_containers([rich, flat, text])
    assert dropped == 1
    assert flat not in kept
    assert rich in kept and text in kept


def test_standalone_flat_container_is_kept():
    """没有更完整同框兄弟的纯色容器是正常图元，不能误删。"""
    from src.app.services.som.direct_design import _drop_flat_duplicate_containers

    only = {"type": "container", "x": 0, "y": 0, "width": 50, "height": 50,
            "style": {"fillColor": "#123456"}}
    kept, dropped = _drop_flat_duplicate_containers([only])
    assert dropped == 0 and kept == [only]


def test_flat_container_with_different_rect_is_kept():
    from src.app.services.som.direct_design import _drop_flat_duplicate_containers

    rich = {"type": "container", "x": 0, "y": 0, "width": 100, "height": 40,
            "style": {"fillColor": "#fff", "borderRadius": 8}}
    other = {"type": "container", "x": 0, "y": 60, "width": 100, "height": 40,
             "style": {"fillColor": "#fff"}}
    kept, dropped = _drop_flat_duplicate_containers([rich, other])
    assert dropped == 0 and len(kept) == 2
