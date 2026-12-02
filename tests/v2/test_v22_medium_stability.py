# -*- coding: utf-8 -*-
"""v2.2 中等档稳定性：渐变切层 / 白底控件反证 / 切片锚定 / 锚点盲区 / 渐进漂移。

全部只碰确定性层，断言落在函数级（合成 CSS + 合成结构，不跑渲染）：
- `parse_css_gradient`：多层渐变按顶层逗号切层，透明端点不得被丢成纯色；
- `visual_assets._decorative_gradient`：7×7 的 CSS 三角箭头不许铺满整盒；
- `_white_leaf_backing`：圆角/边框/表单控件的白底要留，纯白矩形才按幻影处理；
- `crop_placement_issues`：150px/缩放/跨行带三条判据 + 未引用只记遥测；
- `gate_with_anchors`：锚点必须落到 gate 上，`layout-drift` 不再盲区放行；
- `_layout_drift_penalty` / `_pick_best`：漂移扣分随误差增长，能压过固定扣分。
"""

from __future__ import annotations

import pytest

from src.app.services.rendering import adapter_base
from src.app.services.structure import visual_assets
from src.app.utils.style_utils import parse_css_gradient, split_css_layers
from src.hybrid import core


# ── [C] 多层渐变切层 ─────────────────────────────────────────────────────


def test_split_css_layers_ignores_commas_inside_functions():
    layers = split_css_layers(
        "linear-gradient(45deg, rgba(0, 0, 0, 0) 50%, #9a9a9a 50%), "
        "linear-gradient(135deg, #9a9a9a 50%, rgba(0, 0, 0, 0) 50%)"
    )
    assert len(layers) == 2
    assert layers[0].startswith("linear-gradient(45deg")
    assert layers[1].startswith("linear-gradient(135deg")


def test_parse_css_gradient_keeps_transparent_stops_of_two_layer_caret():
    """p4 下拉框的真实 CSS：两枚透明三角箭头。旧实现把两层拼成一层、
    丢掉透明端点，只剩两个 #9a9a9a → 满盒纯灰。"""
    css = (
        "linear-gradient(45deg, rgba(0, 0, 0, 0) 50%, rgb(154, 154, 154) 50%), "
        "linear-gradient(135deg, rgb(154, 154, 154) 50%, rgba(0, 0, 0, 0) 50%)"
    )
    gradient = parse_css_gradient(css)
    assert gradient is not None
    assert gradient["layerCount"] == 2
    assert gradient["transparentLayers"] == [True, True]
    assert gradient["stops"][0].startswith("rgba(")
    assert gradient["stops"][1] == "#9a9a9a"


def test_parse_css_gradient_single_opaque_layer_unchanged():
    gradient = parse_css_gradient("linear-gradient(90deg, #ffffff 0%, #112233 100%)")
    assert gradient is not None
    assert gradient["stops"] == ["#ffffff", "#112233"]
    assert gradient["layerCount"] == 1
    assert gradient["cssAngle"] == 90.0
    assert gradient["angle"] == 0.0


def test_parse_css_gradient_reads_transparent_keyword():
    gradient = parse_css_gradient("linear-gradient(to right, transparent 0%, #ff0000 100%)")
    assert gradient is not None
    assert gradient["transparentLayers"] == [True]
    assert gradient["stops"][1] == "#ff0000"


# ── [C] 小尺寸装饰渐变不拉伸 ─────────────────────────────────────────────


def test_decorative_gradient_skips_small_no_repeat_background():
    gradient = parse_css_gradient(
        "linear-gradient(45deg, rgba(0, 0, 0, 0) 50%, rgb(154, 154, 154) 50%), "
        "linear-gradient(135deg, rgb(154, 154, 154) 50%, rgba(0, 0, 0, 0) 50%)"
    )
    assert visual_assets._decorative_gradient(
        gradient, "7px 7px", "no-repeat", 472, 52
    )


def test_decorative_gradient_keeps_full_bleed_gradient():
    gradient = parse_css_gradient("linear-gradient(180deg, #ffffff 0%, #ddeeff 100%)")
    assert not visual_assets._decorative_gradient(gradient, "auto", "repeat", 472, 52)
    assert not visual_assets._decorative_gradient(gradient, "cover", "no-repeat", 472, 52)


def test_decorative_gradient_needs_ratio_not_just_px_size():
    """单层渐变 + px 尺寸：只占盒子一半（20/40）不算装饰，仍要照常铺。"""
    gradient = parse_css_gradient("linear-gradient(45deg, #fff 0%, #9a9a9a 100%)")
    assert not visual_assets._decorative_gradient(gradient, "20px 20px", "no-repeat", 40, 40)
    assert visual_assets._decorative_gradient(gradient, "7px 7px", "no-repeat", 40, 40)


def test_visual_asset_gradient_carries_background_geometry():
    """渐变资产必须带上 size/position/repeat，否则下游只能猜"铺满整盒"。"""
    nodes = [
        {
            "x": 0,
            "y": 0,
            "w": 472,
            "h": 52,
            "backgroundLayers": [
                {
                    "kind": "gradient",
                    "css": (
                        "linear-gradient(45deg, rgba(0, 0, 0, 0) 50%, #9a9a9a 50%), "
                        "linear-gradient(135deg, #9a9a9a 50%, rgba(0, 0, 0, 0) 50%)"
                    ),
                    "size": "7px 7px",
                    "position": "calc(100% - 22px) 22px",
                    "repeat": "no-repeat",
                }
            ],
        }
    ]
    result = visual_assets.build_visual_assets(nodes, asset_manifest=None)
    asset = result["assets"][0]
    assert asset["size"] == "7px 7px"
    assert asset["repeat"] == "no-repeat"
    assert asset["displayMode"] == "skip"
    assert asset.get("decorative") is True


# ── [D] 白底控件反证 ─────────────────────────────────────────────────────


DARK_CHROME = [(0, 0, 2544, 60, (131, 52, 210))]


def test_white_pill_with_radius_is_kept_on_dark_bar():
    """p5 紫栏搜索框：1179×58、radius 29 的白色胶囊，必须画出来。"""
    spec = {"fillColor": "#ffffff", "borderRadius": 29, "type": "input"}
    assert adapter_base.PrototypeAdapter._white_leaf_backing(
        (798, 100, 1179, 58), spec, DARK_CHROME
    ) is None


def test_white_leaf_with_border_is_kept():
    spec = {"fillColor": "#ffffff", "borderWidth": 1, "borderColor": "#dcdcdc"}
    assert adapter_base.PrototypeAdapter._white_leaf_backing(
        (20, 10, 200, 40), spec, DARK_CHROME
    ) is None


def test_bare_white_rectangle_on_dark_bar_is_still_a_phantom():
    """没有任何形状证据的纯白矩形仍按幻影处理（保留旧行为）。"""
    spec = {"fillColor": "#ffffff"}
    backing = adapter_base.PrototypeAdapter._white_leaf_backing(
        (20, 10, 200, 40), spec, DARK_CHROME
    )
    assert backing is not None
    assert backing[4] == (131, 52, 210)


def test_white_leaf_outside_dark_chrome_is_kept():
    spec = {"fillColor": "#ffffff"}
    assert adapter_base.PrototypeAdapter._white_leaf_backing(
        (20, 400, 200, 40), spec, DARK_CHROME
    ) is None


# ── [A] crop-drift ───────────────────────────────────────────────────────


BANDS = [[0, 400], [400, 800], [800, 1336]]


def _crop_structure(rows):
    return {"crop_images": [{"src": src, "box": box} for src, box in rows]}


def test_crop_drift_detects_cross_page_jump():
    structure = _crop_structure([("assets/crop_0.png", [37, 106, 34, 228])])
    targets = [{"path": "assets/crop_0.png", "box": [2510, 0, 34, 228]}]
    result = core.crop_placement_issues(
        structure, {"width": 2544, "height": 1336}, targets, BANDS
    )
    assert result["count"] == 1
    item = result["items"][0]
    assert item["kind"] == "crop-drift"
    assert "drift" in item["rules"]


def test_crop_drift_ignores_small_nudge_within_same_band():
    structure = _crop_structure([("assets/crop_4.png", [0, 368, 108, 98])])
    targets = [{"path": "assets/crop_4.png", "box": [55, 273, 108, 98]}]
    result = core.crop_placement_issues(
        structure, {"width": 2544, "height": 1336}, targets, [[0, 1336]]
    )
    assert result["count"] == 0


def test_crop_drift_flags_band_crossing_below_centre_threshold():
    structure = _crop_structure([("assets/crop_8.png", [2170, 394, 120, 84])])
    targets = [{"path": "assets/crop_8.png", "box": [1891, 819, 87, 61]}]
    result = core.crop_placement_issues(
        structure, {"width": 2544, "height": 1336}, targets, BANDS
    )
    assert result["count"] == 1
    assert "band" in result["items"][0]["rules"]


def test_crop_unused_is_telemetry_only():
    """声明了却一次没渲染的切片：只进 unused，不产生 issue。"""
    structure = _crop_structure([("assets/crop_1.png", [125, 18, 49, 56])])
    targets = [
        {"path": "assets/crop_1.png", "box": [125, 18, 49, 56]},
        {"path": "assets/crop_3.png", "box": [848, 32, 38, 34]},
    ]
    result = core.crop_placement_issues(
        structure, {"width": 2544, "height": 1336}, targets, BANDS
    )
    assert result["count"] == 0
    assert result["unused"] == ["assets/crop_3.png"]
    assert result["unused_count"] == 1


def _entry(w30, w15, crop_count=0, median_err=0.0, drift=False, media=0):
    return {
        "metrics": {"within30": w30, "within15": w15},
        "gate": {
            "soft_reasons": ["layout-drift"] if drift else [],
            "hard_reasons": [],
            "media_issues": {"count": media, "kinds": {}},
            "crop_issues": {"count": crop_count},
            "anchors": {"median_err_px": median_err},
        },
    }


def test_crop_drift_penalty_is_capped():
    clean = _entry(90.0, 88.0)
    dirty = _entry(90.0, 88.0, crop_count=12)
    winner, _ = core._pick_best([clean, dirty])
    assert winner is clean
    # 12 条 × 1.2 会被 4.0 封顶：只掉 4 分，不会把版面差距淹掉
    assert core.CROP_DRIFT_PENALTY_CAP == 4.0


def test_crop_unused_never_changes_ranking():
    base = _entry(85.0, 83.0)
    same = _entry(85.0, 83.0, crop_count=0)
    winner, _ = core._pick_best([base, same])
    assert winner["metrics"]["within30"] == 85.0


# ── [E] 渐进漂移与口径统一 ───────────────────────────────────────────────


def test_layout_drift_penalty_grows_then_caps():
    start = core._layout_drift_penalty(45.0, True)
    mid = core._layout_drift_penalty(120.0, True)
    top = core._layout_drift_penalty(400.0, True)
    assert start == pytest.approx(core.LAYOUT_DRIFT_PENALTY)
    assert start < mid < top
    assert top == pytest.approx(core.LAYOUT_DRIFT_PENALTY_MAX)


def test_layout_drift_penalty_zero_without_trigger():
    assert core._layout_drift_penalty(0.0, False) == 0.0
    assert core._layout_drift_penalty(30.0, False) == 0.0


def test_progressive_drift_beats_fixed_penalty_on_ranking():
    """同 w30 下，225px 漂移的稿必须输给 71px 的稿（旧口径两者都只 -2.5）。"""
    mild = _entry(80.0, 78.0, median_err=71.0, drift=True)
    heavy = _entry(80.0, 78.0, median_err=225.0, drift=True)
    winner, _ = core._pick_best([mild, heavy])
    assert winner is mild


def test_media_penalty_is_capped():
    strong = _entry(95.0, 93.0, media=2)
    weak = _entry(60.0, 58.0, media=10)
    winner, _ = core._pick_best([strong, weak])
    # 10 条媒体问题封顶 -12，不足以让 35 分的版面差距翻盘
    assert winner is strong


def test_gate_with_anchors_always_sets_median_err():
    structure = {
        "media_texts": [{"t": "登录", "box": [10, 10, 60, 30]}],
        "text_fragments": ["登录"],
        "widgets": {},
    }
    pack = {"assets": [], "meta": {"media_assets": [], "image_asset_boxes": []}, "row_bands": []}
    ocr = [{"text": "登录", "box": [40, 40, 60, 30]}]
    gate = core.gate_with_anchors(structure, 1.0, (2544, 1336), pack, ocr)
    anchors = gate.get("anchors") or {}
    assert "median_err_px" in anchors
    assert anchors["median_err_px"] is not None


def test_crop_targets_excludes_media_assets():
    pack = {
        "assets": [
            {"path": "assets/media_0.png", "kind": "media", "box": [1, 2, 3, 4]},
            {"path": "assets/crop_3.png", "kind": "icon", "box": [5, 6, 7, 8]},
            {"path": "assets/brand_logo.png", "kind": "logo"},
        ]
    }
    rows = core._crop_targets(pack)
    assert [row["path"] for row in rows] == ["assets/crop_3.png"]


# ── [F] input placeholder 进文本采集 ─────────────────────────────────────


def test_input_placeholder_enters_text_collection(tmp_path):
    """`<input placeholder="桌布">` 的字不在 innerText 里，必须单独采集：
    否则文案覆盖与 nav 核对都会把它判成"丢字"（p5 紫栏搜索框实测）。"""
    pytest.importorskip("playwright")
    html_path = tmp_path / "page.html"
    html_path.write_text(
        "<html><body style='margin:0'>"
        "<input id='q' placeholder='桌布' style='width:300px;height:40px'>"
        "<input type='password' placeholder='不该被采集的口令' style='width:300px;height:40px'>"
        "</body></html>",
        encoding="utf-8",
    )
    png = tmp_path / "page.png"
    info = core.render_html(html_path, png, 400, 200)
    structure = info.get("structure") or {}
    fragments = list(structure.get("text_fragments") or [])
    body = str(structure.get("body_text") or "")
    assert "桌布" in fragments
    assert "桌布" in body
    assert all("口令" not in item for item in fragments)
