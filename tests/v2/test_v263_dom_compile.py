# -*- coding: utf-8 -*-
"""v2.6.3 DOM 编译器收口：实板 alpha / 混合内联样式 / 纯符号字形 / 渐变预合成。

不变量（每条都有正反两面）：
1. `_opaque_plates` 认 `fillColor` 自带的 alpha：`rgba(255,255,255,0.000)` 是蒙层，
   不是实板；带透明止点的渐变同理；真正不透明的白板仍是实板。
2. 混合样式段落只在"单行 + 每段有实测行框 + 字号不同"时拆成独立文本节点，
   拆出来的段保留自己的字号/颜色/字族；同字号异色、缺行框、被截断的段落不拆。
3. 纯符号字形（`⌄`）只有在紧贴父级文字墨迹时才被父级吞掉；被布局推到远处的
   符号必须自成一个文本元素，否则就是凭空丢字形。
4. `composite_gradient_over_base` 把"渐变压在纯色底上"预合成成不透明渐变；
   不带透明停靠点的渐变逐字段不变（保证熟图零漂移）。
"""

from __future__ import annotations

import pytest

from src.app.services.som.direct_design import (
    _normalize_run_style,
    _opaque_plates,
    _split_mixed_inline_runs,
)
from src.app.services.structure.text_model import (
    _symbol_contiguous_with_parent,
    build_text_model,
)
from src.app.utils.style_utils import composite_gradient_over_base

# ── ① 不透明底板判据 ────────────────────────────────────────────────


def _container(dom_index, box, fill, *, alpha=None, gradient=None):
    style = {"fillColor": fill}
    if alpha is not None:
        style["fillAlpha"] = alpha
    if gradient is not None:
        style["gradient"] = gradient
    return {"domIndex": dom_index, "bbox": list(box), "style": style}


def _fade_gradient():
    return {
        "type": "linear",
        "stops": ["rgba(255, 255, 255, 0.000)", "#ffffff"],
        "detailedStops": [
            {"color": "rgba(255, 255, 255, 0.000)", "offset": 0.0},
            {"color": "#ffffff", "offset": 0.68},
        ],
        "transparentLayers": [True],
    }


def test_transparent_rgba_fill_is_not_a_plate():
    """`.rank-fade`：fillColor 全透明但没写 fillAlpha —— 旧口径回落 1.0 当实板。"""
    som = {"containers": [_container(431, (0, 0, 100, 100),
                                     "rgba(255, 255, 255, 0.000)",
                                     gradient=_fade_gradient())]}
    assert _opaque_plates(som) == []


def test_transparent_rgba_fill_without_gradient_is_not_a_plate():
    som = {"containers": [_container(1, (0, 0, 50, 50), "rgba(0, 0, 0, 0.000)")]}
    assert _opaque_plates(som) == []


def test_gradient_with_transparent_stop_is_not_a_plate():
    """底色不透明，但渐变里有透明止点（视觉渐隐蒙层）→ 仍不得当实板。"""
    som = {"containers": [_container(2, (0, 0, 80, 80), "#ffffff",
                                     gradient=_fade_gradient())]}
    assert _opaque_plates(som) == []


def test_opaque_white_card_still_is_a_plate():
    som = {"containers": [_container(3, (10, 10, 60, 60), "#ffffff")]}
    assert _opaque_plates(som) == [(10, 10, 60, 60)]


def test_semi_transparent_fill_alpha_still_excluded():
    som = {"containers": [_container(4, (0, 0, 60, 60), "#000000", alpha=0.78)]}
    assert _opaque_plates(som) == []


# ── ② 混合样式段落按段拆分 ──────────────────────────────────────────


def _mixed_element(**override):
    element = {
        "id": "213",
        "type": "text",
        "x": 1501,
        "y": 568,
        "width": 599,
        "height": 41,
        "text": "甄选品质座驾，购车轻松如愿  售42.99万起 2027款岚图泰山上市",
        "overlay": False,
        "zIndex": 0,
        "style": {"textColor": "#17233c", "fontSize": 14,
                  "fontFamily": "Microsoft YaHei", "textAlign": "start"},
        "textEmBox": [1501, 584, 194, 16],
        "textEmLines": 1,
        "textBaseline": {"y": 597.25, "ascent": 13, "descent": 3,
                         "method": "canvas-font-metrics", "lineCount": 1},
        "lines": ["甄选品质座驾，购车轻松如愿  售42.99万起 2027款岚图泰山上市"],
        "domIndex": 439,
        "richRuns": [
            {"start": 0, "end": 16, "text": "甄选品质座驾，购车轻松如愿   ",
             "box": [1501, 584, 194, 16],
             "style": {"fontSize": "14px", "fontWeight": "400",
                       "textColor": "rgb(23, 35, 60)",
                       "fontFamily": 'Arial, "Microsoft YaHei", sans-serif'}},
            {"start": 16, "end": 36, "text": "售42.99万起 2027款岚图泰山上市",
             "box": [1695, 573, 405, 30],
             "style": {"fontSize": "27px", "fontWeight": "700",
                       "textColor": "rgb(241, 90, 5)",
                       "fontFamily": 'Arial, "Microsoft YaHei", sans-serif'}},
        ],
    }
    element.update(override)
    return element


def test_mixed_size_runs_split_into_own_nodes():
    elements, count = _split_mixed_inline_runs([_mixed_element()])
    assert count == 1
    assert len(elements) == 2
    small, big = elements
    assert small["text"].startswith("甄选品质座驾")
    assert small["style"]["fontSize"] == 14
    assert small["style"]["textColor"] == "#17233c"
    assert big["text"] == "售42.99万起 2027款岚图泰山上市"
    assert big["style"]["fontSize"] == 27
    assert big["style"]["textColor"] == "#f15a05"          # 异色落地
    assert big["style"]["fontWeight"] == "bold"
    # 字族跟着段走（父级是 YaHei，段是 Arial 栈）：不带就会把数字画宽 3%
    assert big["style"]["fontFamily"].startswith("Arial")
    # 两段共用同一条基线：em 框顶边 = 基线 − 1em
    assert big["textEmBox"][1] == round(597.25 - 27)
    assert big["lines"] == ["售42.99万起 2027款岚图泰山上市"]
    assert big["domIndex"] == 439 and big["runOf"] == "213"


def test_same_size_same_color_runs_do_not_split():
    """同字号同色同字重：没有任何可丢失的样式差，不拆（保持 v2.6.3 的克制）。"""
    element = _mixed_element()
    for run in element["richRuns"]:
        run["style"]["fontSize"] = "14px"
        run["style"]["textColor"] = "rgb(23, 35, 60)"
        run["style"]["fontWeight"] = "400"
    elements, count = _split_mixed_inline_runs([element])
    assert count == 0
    assert len(elements) == 1
    assert elements[0].get("richRuns")


def test_same_size_different_color_runs_stay_one_node():
    """v2.7.0 起回归原生富文本：同字号异色（行内蓝链）不再拆节点。

    v2.6.4 之所以要拆，是因为插件写完 range 样式后又整段覆写 `text.fills`；v2.7.0
    把整段基础色挪到 range 之前、`characters` 也提前落地，异色就能在**同一个文本
    节点**里用 per-range fills 表达——不再有拆段边界的字符轻碰（`Champion,Gavin`）。
    """
    element = _mixed_element()
    for run in element["richRuns"]:
        run["style"]["fontSize"] = "14px"
        run["style"]["fontWeight"] = "400"
    elements, count = _split_mixed_inline_runs([element])
    assert count == 0 and len(elements) == 1
    assert elements[0]["richRuns"][1]["style"]["textColor"] == "rgb(241, 90, 5)"
    assert elements[0]["richRuns"]


def test_runs_without_measured_box_do_not_split():
    element = _mixed_element()
    for run in element["richRuns"]:
        run.pop("box", None)
    elements, count = _split_mixed_inline_runs([element])
    assert count == 0 and len(elements) == 1


def test_truncated_text_does_not_split():
    """元素文本被省略号截断过：run 偏移与字符对不上，拆出来会画错字。"""
    element = _mixed_element(text="甄选品质座驾…")
    elements, count = _split_mixed_inline_runs([element])
    assert count == 0 and len(elements) == 1


def test_multi_line_element_without_run_boxes_does_not_split():
    """v2.6.4：多行段落允许按段拆（每段按自己行框落基线），但**缺实测行框**就不拆。"""
    element = _mixed_element(textEmLines=3)
    for run in element["richRuns"]:
        run.pop("box", None)
    elements, count = _split_mixed_inline_runs([element])
    assert count == 0 and len(elements) == 1


def test_run_style_normalization_parses_px_and_rgb():
    style = _normalize_run_style(
        {"fontSize": "27px", "textColor": "rgb(241, 90, 5)",
         "fontWeight": "700", "letterSpacing": "-0.5px"}
    )
    assert style["fontSize"] == 27.0
    assert style["textColor"] == "#f15a05"
    assert style["fontWeight"] == 700
    assert style["letterSpacing"] == -0.5


# ── ③ 纯符号字形不吞远处的那个 ──────────────────────────────────────


def _symbol_node(box, text="⌄"):
    return {"tag": "span", "text": text, "x": box[0], "y": box[1],
            "w": box[2], "h": box[3], "textEmBox": list(box),
            "fontSize": "14px", "pIdx": 0}


def _parent_node(box, text="请选择品牌/车系"):
    return {"tag": "button", "text": text, "x": box[0], "y": box[1],
            "w": box[2], "h": box[3], "textEmBox": [box[0] + 14, box[1] + 9, 102, 16],
            "fontSize": "14px", "display": "flex"}


def test_far_away_symbol_is_not_contiguous():
    parent = _parent_node((343, 162, 767, 35))
    symbol = _symbol_node((1088, 169, 8, 16))
    assert _symbol_contiguous_with_parent(symbol, parent) is False


def test_symbol_right_after_text_is_contiguous():
    parent = _parent_node((100, 10, 200, 30))
    symbol = _symbol_node((216, 17, 8, 16))     # 紧贴文字墨迹（357+102≈459 → 这里 216）
    assert _symbol_contiguous_with_parent(symbol, parent) is True


def test_symbol_on_other_line_is_not_contiguous():
    parent = _parent_node((100, 10, 200, 30))
    symbol = _symbol_node((110, 80, 8, 16))
    assert _symbol_contiguous_with_parent(symbol, parent) is False


def test_text_model_keeps_far_symbol_as_own_block():
    nodes = [
        {"tag": "div", "text": "", "x": 0, "y": 0, "w": 900, "h": 60},       # 0 容器
        {"tag": "button", "text": "请选择品牌/车系", "x": 343, "y": 162,
         "w": 767, "h": 35, "text": "请选择品牌/车系", "pIdx": 0,
         "textEmBox": [357, 171, 102, 16], "fontSize": "14px", "display": "flex"},
        {"tag": "span", "text": "⌄", "x": 1088, "y": 169, "w": 8, "h": 21,
         "pIdx": 1, "textEmBox": [1088, 171, 8, 16], "fontSize": "14px"},
    ]
    model = build_text_model(nodes)
    assert 2 not in model["inlineConsumedIndices"]
    assert any(block["sourceIndex"] == 2 for block in model["blocks"].values())


def test_text_model_still_consumes_adjacent_symbol():
    nodes = [
        {"tag": "div", "text": "", "x": 0, "y": 0, "w": 900, "h": 60},
        {"tag": "span", "text": "文档", "x": 100, "y": 10, "w": 60, "h": 30,
         "pIdx": 0, "textEmBox": [100, 16, 60, 16], "fontSize": "14px"},
        {"tag": "i", "text": "▾", "x": 162, "y": 16, "w": 10, "h": 16,
         "pIdx": 1, "textEmBox": [162, 16, 10, 16], "fontSize": "14px",
         "display": "inline-block"},
    ]
    model = build_text_model(nodes)
    assert 2 in model["inlineConsumedIndices"]


# ── ④ 渐变按底色预合成 ──────────────────────────────────────────────


def test_transparent_stop_composited_over_base():
    gradient = {
        "type": "radial",
        "stops": ["#fff2e7", "rgba(0, 0, 0, 0.000)"],
        "detailedStops": [
            {"color": "#fff2e7", "offset": 0.0},
            {"color": "rgba(0, 0, 0, 0.000)", "offset": 0.33},
        ],
        "layerCount": 1,
        "transparentLayers": [True],
    }
    out = composite_gradient_over_base(gradient, "#f8faff")
    assert out["stops"] == ["#fff2e7", "#f8faff"]
    assert out["compositedOver"] == "#f8faff"
    assert all("rgba" not in stop["color"] for stop in out["detailedStops"])
    # 原对象不被就地改写
    assert gradient["stops"][1] == "rgba(0, 0, 0, 0.000)"


def test_semi_transparent_stop_is_blended_not_dropped():
    gradient = {
        "type": "linear",
        "stops": ["rgba(0, 0, 0, 0.500)"],
        "detailedStops": [{"color": "rgba(0, 0, 0, 0.500)", "offset": 0.0}],
        "layerCount": 1,
        "transparentLayers": [True],
    }
    out = composite_gradient_over_base(gradient, "#ffffff")
    assert out["stops"] == ["#808080"]      # 50% 黑压白 = 灰


def test_opaque_gradient_is_untouched():
    gradient = {
        "type": "linear",
        "stops": ["#ffffff", "#000000"],
        "detailedStops": [{"color": "#ffffff", "offset": 0.0},
                          {"color": "#000000", "offset": 1.0}],
        "layerCount": 1,
        "transparentLayers": [],
    }
    assert composite_gradient_over_base(gradient, "#123456") is gradient


def test_gradient_without_base_is_untouched():
    gradient = {
        "type": "linear",
        "stops": ["rgba(0, 0, 0, 0.000)"],
        "detailedStops": [{"color": "rgba(0, 0, 0, 0.000)", "offset": 0.0}],
        "layerCount": 1,
        "transparentLayers": [True],
    }
    assert composite_gradient_over_base(gradient, None) is gradient


@pytest.mark.parametrize(
    "color,base,expect",
    [
        ("rgba(255, 255, 255, 0.000)", "#f8faff", "#f8faff"),
        ("rgba(0, 0, 0, 0.000)", "#ffffff", "#ffffff"),
        ("#fff2e7", "#f8faff", "#fff2e7"),
    ],
)
def test_composite_stop_colors(color, base, expect):
    gradient = {
        "type": "linear",
        "stops": [color],
        "detailedStops": [{"color": color, "offset": 0.0}],
        "layerCount": 1,
        "transparentLayers": [True],
    }
    out = composite_gradient_over_base(gradient, base)
    assert out["stops"] == [expect]
