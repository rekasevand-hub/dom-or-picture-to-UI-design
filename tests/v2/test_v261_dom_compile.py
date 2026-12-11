# -*- coding: utf-8 -*-
"""v2.6.1 DOM 编译器收口：私有字族别名 / 百分比圆角 / 半透明填充 / 实板遮挡。

对应用户可见的四类回归：
1. `@font-face` 私有族名（`Noto Sans SC Local`）交给 Figma 后整页中文回退 Inter 空白；
2. `transform: scale()` 根节点下字号/圆角停留逻辑值（缩放传导由 t3 真机实测覆盖，
   这里锁 Python 侧依赖的两个换算：百分比圆角与 Alpha 合成口径）；
3. `border-radius: 50%` 被判非法 → 圆变直角；
4. `rgba(...)` 底被压平成实色 → 其下文字被当"看不见"整片丢弃。
"""

from __future__ import annotations

import pytest

from src.app.services.som import direct_design as dd
from src.app.services.structure import font_provenance as fp
from src.app.utils.style_utils import build_style, parse_border_radius


# ── 1. 私有字族别名归一 ───────────────────────────────────────────────

@pytest.mark.parametrize(
    "raw,expected",
    [
        ("Noto Sans SC Local", "Noto Sans SC"),
        ("Source Han Sans SC Web", "Source Han Sans SC"),
        ("Noto Serif SC Subset", "Noto Serif SC"),
        ("Noto Sans SC Thin", "Noto Sans SC"),
        ("Microsoft YaHei", "Microsoft YaHei"),
    ],
)
def test_private_family_suffix_is_stripped(raw, expected):
    assert fp.canonical_font_family(raw) == expected


def test_local_alias_resolves_to_installed_family():
    """栈首是页面私有族名时，必须落到 Figma 真有的家族，而不是原样下发。"""
    stack = '"Noto Sans SC Local", "Microsoft YaHei", "PingFang SC", Arial, sans-serif'
    assert fp.resolve_cjk_font_family(stack, "平台包邮") == "Noto Sans SC"


def test_alias_only_stack_falls_back_to_canonical():
    assert fp.resolve_cjk_font_family('"Noto Sans SC Local", Arial', "中文") == "Noto Sans SC"


def test_unknown_cjk_family_still_passes_through():
    """白名单没命中但确实带 CJK 的族，按规范化名字放行。"""
    assert fp.resolve_cjk_font_family('"Source Han Serif SC", Arial', "中文") == "Source Han Serif SC"


def test_pure_latin_nodes_are_untouched():
    assert fp.resolve_cjk_font_family("Roboto, Arial", "ABC 123") is None


def test_ensure_cjk_font_family_uses_requested_stack():
    nodes = [
        {
            "text": "平台包邮",
            "fontFamily": "Noto Sans SC Local",
            "fontFamilyRequested": '"Noto Sans SC Local", "Microsoft YaHei", Arial',
        }
    ]
    fp.ensure_cjk_font_family(nodes)
    assert nodes[0]["fontFamily"] == "Noto Sans SC"


# ── 2. 百分比圆角 ─────────────────────────────────────────────────────

@pytest.mark.parametrize("pct,size,expected", [("50%", 92, 46), ("50%", 107, 54), ("25%", 80, 20)])
def test_percentage_radius_uses_short_side(pct, size, expected):
    radius, corners = parse_border_radius(pct, (size, size))
    assert radius == expected
    assert corners is None


def test_percentage_radius_mixed_corners():
    radius, corners = parse_border_radius("50% 0px", (100, 100))
    assert radius == 50 and corners == [50, 0, 50, 0]


def test_percentage_without_box_uses_full_sentinel():
    radius, _ = parse_border_radius("50%")
    assert radius >= 1_000_000


def test_px_radius_unchanged():
    assert parse_border_radius("17px", (300, 120)) == (17, None)
    # 科学计数法哨兵在解析层只回哨兵，钳位由 build_style 按短边做（与 v2.6 同口径）
    assert parse_border_radius("3.35544e+07px", (144, 64))[0] >= 1_000_000
    assert build_style(borderRadius="3.35544e+07px", box=(144, 64))["borderRadius"] == 32


def test_build_style_percentage_radius_is_circle():
    style = build_style(borderRadius="50%", box=(92, 92))
    assert style["borderRadius"] == 46


# ── 3. 半透明填充保留 Alpha ──────────────────────────────────────────

def test_translucent_fill_keeps_alpha():
    """`rgba(22,24,25,.78)` 不能压平成 `#47494a` 实色。"""
    style = build_style(bg="rgba(22, 24, 25, 0.78)", page_bg="rgb(246,246,246)")
    assert style["fillColor"].startswith("rgba(22, 24, 25,")
    assert style["fillAlpha"] == pytest.approx(0.78, abs=0.001)


def test_opaque_fill_is_still_hex():
    style = build_style(bg="rgb(255, 255, 255)", page_bg="rgb(246,246,246)")
    assert style["fillColor"] == "#ffffff"
    assert "fillAlpha" not in style


def test_translucent_text_color_still_composited():
    """文字色的半透明仍按底合成（否则正文会回退成纯黑）。"""
    style = build_style(color="rgba(0, 0, 0, 0.65)", page_bg="#ffffff")
    assert style["textColor"].startswith("#")
    assert style["textColor"] != "#0000000"[:7]


# ── 4. 半透明容器不是"实板" ─────────────────────────────────────────

def _som(containers):
    return {"containers": containers}


def test_translucent_container_is_not_a_plate():
    som = _som(
        [
            {
                "bbox": [0, 1000, 2000, 300],
                "style": {"fillColor": "rgba(22, 24, 25, 0.78)", "fillAlpha": 0.78},
            }
        ]
    )
    assert dd._opaque_plates(som) == []


def test_opaque_container_is_a_plate():
    som = _som([{"bbox": [0, 0, 100, 100], "style": {"fillColor": "#ffffff"}}])
    assert dd._opaque_plates(som) == [(0, 0, 100, 100)]


def test_overlay_text_survives_same_layer_plate():
    """气泡白字与其圆形容器同为 z=3：同层板不算遮挡。"""
    plate = ((0, 1000, 2000, 300), 3, None)
    text = {
        "type": "text",
        "overlay": True,
        "zIndex": 3,
        "x": 572,
        "y": 1080,
        "width": 78,
        "height": 31,
    }
    assert dd._covered_by_plate(text, (572, 1080, 78, 31), [plate]) is False


def test_plain_text_still_dropped_under_higher_plate():
    """普通正文被真正压在上面的浮层板盖住时，仍按原口径丢弃。"""
    plate = ((0, 0, 800, 600), 40, None)
    text = {"type": "text", "overlay": False, "zIndex": 0, "x": 10, "y": 10, "width": 100, "height": 20}
    assert dd._covered_by_plate(text, (10, 10, 100, 20), [plate]) is True
