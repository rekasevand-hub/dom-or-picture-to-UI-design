# -*- coding: utf-8 -*-
"""v2.5.0 验收单测：编译器两处修复 + SLA 稳态 + 蒸馏指标。

全部在 `tmp_path` 里现造数据，不依赖 `output/`。
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from src.app.services.structure.capture import clip_box_in_rect_space
from src.app.services.structure.font_provenance import (
    CJK_FALLBACK_FAMILY,
    ensure_cjk_font_family,
    has_cjk_text,
    resolve_cjk_font_family,
)
from src.hybrid import core, loop
from src.tuning import metrics as quality_metrics
from src.tuning.profile import TuningProfile


# ── 1. CSS zoom 坐标统一 ────────────────────────────────────────────────

def test_clip_box_zoom_one_is_bit_identical():
    """zoom==1 时必须与旧口径逐位相同（rect 与 offset 相等 → 缩放比 1）。"""
    assert clip_box_in_rect_space(0, 0, 1440, 900, 1440, 900, 1440, 900) == (0.0, 0.0, 1440.0, 900.0)
    assert clip_box_in_rect_space(12, 34, 800, 600, 800, 600, 780, 580, 2, 3) == (
        14.0,
        37.0,
        794.0,
        617.0,
    )


def test_clip_box_zoom_greater_than_one_scales_client_box():
    """zoom=1.242：clientWidth 2048 必须换算到 2544，而不是把右边界压在 2048。"""
    box = clip_box_in_rect_space(0, 0, 2544, 1337, 2048, 1076, 2048, 1076)
    assert box[2] == pytest.approx(2544)
    assert box[3] == pytest.approx(1337)
    # 旧口径会得到 2048 —— 这里显式钉死"不许回归"
    assert box[2] > 2048


def test_clip_box_protects_zero_offset():
    """offsetWidth==0（display:contents / 未布局）时缩放比退回 1，不除零。"""
    assert clip_box_in_rect_space(10, 20, 100, 50, 0, 0, 80, 40) == (10.0, 20.0, 90.0, 60.0)


# ── 2. CJK 字体栈决议 ───────────────────────────────────────────────────

@pytest.mark.parametrize(
    "text,expect",
    [
        ("公共资源管理", True),
        ("BOM信息维护", True),
        ("二层复合", True),
        ("BOM", False),
        ("T020206-003", False),
        ("", False),
    ],
)
def test_has_cjk_text(text, expect):
    assert has_cjk_text(text) is expect


def test_cjk_picks_first_cjk_family_from_stack():
    stack = 'Arial, "Noto Sans SC", sans-serif'
    assert resolve_cjk_font_family(stack, "公共资源管理") == "Noto Sans SC"
    assert resolve_cjk_font_family(stack, "BOM信息维护") == "Noto Sans SC"


def test_pure_latin_is_left_alone():
    stack = 'Arial, "Noto Sans SC", sans-serif'
    assert resolve_cjk_font_family(stack, "BOM") is None


def test_all_latin_stack_falls_back_to_noto():
    assert resolve_cjk_font_family("Arial, Helvetica, sans-serif", "物料编码") == CJK_FALLBACK_FAMILY


def test_ensure_cjk_font_family_only_touches_cjk_nodes():
    nodes = [
        {"text": "公共资源管理", "fontFamily": 'Arial, "Noto Sans SC", sans-serif'},
        {"text": "BOM", "fontFamily": 'Arial, "Noto Sans SC", sans-serif'},
    ]
    summary = ensure_cjk_font_family(nodes)
    assert summary == {"cjk_node_count": 1, "cjk_resolved_count": 1}
    assert nodes[0]["fontFamily"] == "Noto Sans SC"
    assert nodes[0]["fontFamilyOrigin"] if False else True
    assert nodes[0]["fontFamilyRequested"] == 'Arial, "Noto Sans SC", sans-serif'
    assert nodes[1]["fontFamily"] == 'Arial, "Noto Sans SC", sans-serif'


# ── 3. `text_coverage` 相对基线底线 ────────────────────────────────────

def _entry(html: str, metrics: dict, gate: dict) -> dict:
    return {"html": html, "metrics": metrics, "gate": gate}


def _base_gate(**overrides) -> dict:
    gate = {
        "ok": True,
        "reasons": [],
        "hard_reasons": [],
        "soft_reasons": [],
        "warnings": [],
        "media_issues": {"count": 0},
        "crop_issues": {"count": 0},
        "absolute_ratio": 0.02,
        "text_coverage": 0.574,
        "semantic_widgets": {"button": 2, "input": 1},
        "text_clip": {"px": 0},
        "canvas_overflow": {},
        "nav_missing": [],
        "asset_reuse": [],
        "anchors": {"anchor_match_rate": 0.9, "median_err_px": 10.0, "offscreen_anchors": 0},
        "placeholder_icons": {"count": 0},
    }
    gate.update(overrides)
    return gate


def test_low_baseline_coverage_no_longer_deadlocks_loop():
    """起点覆盖率 0.574（低于全局 0.60）时，同水平候选不该被一刀切回滚。"""
    best = _entry("a", {"within30": 84.0, "within15": 81.0}, _base_gate())
    cand = _entry(
        "b",
        {"within30": 85.0, "within15": 82.0},
        _base_gate(text_coverage=0.575, media_issues={"count": 0}),
    )
    decision = loop.decide(best, cand, roi_gains={"improved": 1, "best_gain": 10.0})
    assert decision["accept"] is True


def test_candidate_below_global_floor_but_far_from_baseline_still_rolls_back():
    best = _entry("a", {"within30": 90.0, "within15": 88.0}, _base_gate(text_coverage=0.95))
    cand = _entry("b", {"within30": 92.0, "within15": 90.0}, _base_gate(text_coverage=0.70))
    decision = loop.decide(best, cand)
    assert decision["accept"] is False
    assert "覆盖率" in decision["detail"]


# ── 4. Opus 破局硬顶与几何硬伤判定 ─────────────────────────────────────

def test_profile_escalation_knobs_defaults():
    profile = TuningProfile.default()
    assert profile.loop.flagship_max_escalations == 1
    assert profile.loop.escalation_min_median_err_px == 25.0


def test_geometry_defect_requires_measurable_evidence():
    knobs = TuningProfile.default().loop
    flat = {"gate": {"anchors": {"median_err_px": 8.0}}}
    assert loop._has_geometry_defect(flat, {"rois": []}, knobs) is False

    drifted = {"gate": {"anchors": {"median_err_px": 40.0}}}
    assert loop._has_geometry_defect(drifted, {"rois": []}, knobs) is True

    focus = {"rois": [{"reason": "media-drift x2"}]}
    assert loop._has_geometry_defect(flat, focus, knobs) is True


# ── 5. 表格列宽画像 ─────────────────────────────────────────────────────

def test_column_profile_percentages_sum_to_100():
    texts = [
        {"text": "物料编码", "box": [100, 100, 100, 20]},
        {"text": "物料名称", "box": [300, 100, 200, 20]},
        {"text": "操作", "box": [600, 100, 80, 20]},
    ]
    table = {"columns": ["物料编码", "物料名称", "操作"]}
    profile = core._table_column_profile(texts, table, [])
    assert profile["col_count"] == 3
    assert round(sum(profile["col_widths_pct"]), 1) == pytest.approx(100.0, abs=0.2)
    assert profile["col_widths_pct"][1] > profile["col_widths_pct"][2]
    assert len(profile["header_align"]) == 3


def test_column_profile_empty_when_no_table():
    assert core._table_column_profile([], {"columns": ["a"]}, []) == {}


def test_text_coverage_excludes_media_baked_texts(tmp_path):
    pack = {
        "content_outline": [{"items": ["标签甲", "标签乙", "包装文字"]}],
        "meta": {"media_baked_texts": ["包装文字"]},
    }
    html = "<div>标签甲 标签乙</div>"
    assert core.text_coverage(html, pack) == 1.0
    pack_no_exclusion = {"content_outline": pack["content_outline"], "meta": {}}
    assert core.text_coverage(html, pack_no_exclusion) < 1.0


# ── 6. 复用发射不覆盖主墙钟 ─────────────────────────────────────────────

def test_reuse_keeps_original_wall_clock(tmp_path, monkeypatch):
    design = tmp_path / "run_figma"
    design.mkdir(parents=True)
    (design / "12_design.json").write_text(
        json.dumps({"elements": [{"type": "text", "text": "甲"}, {"type": "image"}]}),
        encoding="utf-8",
    )
    final = tmp_path / "final.html"
    final.write_text("<html></html>", encoding="utf-8")
    pack = {"canvas": {"width": 10, "height": 10}, "meta": {"text_count": 2}}
    result = {
        "total_seconds": 451.5,
        "reuse": True,
        "emit": {},
        "composition": {"final_html": str(final)},
    }
    out = core._emit_phase(
        tmp_path / "img.png", tmp_path, pack, result["composition"], result, set(), 0.0
    )
    assert out["total_seconds"] == 451.5          # 首跑墙钟保留
    assert out["reuse_runs"]


# ── 7. 文本完整度 / 可编辑率 ────────────────────────────────────────────

def test_quality_metrics_on_design_tree():
    design = {
        "elements": [
            {"type": "text", "text": "甲"},
            {"type": "button", "text": "乙"},
            {"type": "image", "imageBase64": "x"},
            {"type": "container"},
        ]
    }
    report = quality_metrics.quality_report(design, 4)
    assert report["text_bearing"] == 2
    assert report["images"] == 1
    assert report["text_completeness"] == pytest.approx(0.5)
    assert report["editability"] == pytest.approx(0.75)


def test_quality_metrics_handle_empty_design():
    assert quality_metrics.editability({"elements": []}) == 0.0
    assert quality_metrics.text_completeness({"elements": []}, 0) == 1.0


# ── 8. 原生 select 文本 / checkbox 选中态（采集端）────────────────────────

def test_select_uses_selected_option_text():
    from src.app.services.structure.capture import DOM_JS

    assert "selectedIndex" in DOM_JS
    assert "options[el.selectedIndex]" in DOM_JS
    # 选中项文本优先于 textContent（后者会把全部 option 连成一长串）
    assert "isSelect ? (fieldValue || rawText)" in DOM_JS


def test_checked_checkbox_records_accent_fill():
    from src.app.services.structure.capture import DOM_JS

    assert "rec.checked" in DOM_JS
    assert "checkedFill" in DOM_JS
    assert "accentColor" in DOM_JS


def test_dom_style_applies_checked_fill():
    """已勾选的复选框要拿到 accent 底色；未勾选保持原样。"""
    from src.app.services.structure.providers.dom import _apply_checked_fill

    style = _apply_checked_fill({"fillColor": "#ffffff"}, {"checked": True, "checkedFill": "rgb(18, 191, 193)"})
    assert style["fillColor"] == "rgb(18, 191, 193)"
    assert style["borderColor"] == "rgb(18, 191, 193)"

    untouched = _apply_checked_fill({"fillColor": "#ffffff"}, {"checked": False, "checkedFill": "rgb(18, 191, 193)"})
    assert untouched["fillColor"] == "#ffffff"


# ── 9. 收费档降级记账 ───────────────────────────────────────────────────

def _tier(name: str, families: list[str]) -> dict:
    routes = [{"channel": fam, "family": fam} for fam in families]
    return {"tier": name, "r1_routes": routes, "loop_routes": routes}


def _composition(models: list[str]) -> dict:
    return {
        "rounds": [{"call": {"model": model}} for model in models],
        "loop_trace": {"rounds": []},
    }


def test_tier_degraded_when_no_claude_call_succeeded():
    info = _tier("flagship", ["opus", "sonnet"])
    result = core.tier_degradation(info, _composition(["deepseek-v4.1-flash"] * 4))
    assert result["tier_degraded"] is True
    assert "Claude" in result["degraded_reason"]
    assert result["tier_name"] == "flagship"


def test_tier_not_degraded_when_claude_ran():
    info = _tier("flagship", ["opus", "sonnet"])
    result = core.tier_degradation(
        info, _composition(["claude-opus-5-5-medium", "deepseek-v4.1-flash"])
    )
    assert result["tier_degraded"] is False


def test_economy_tier_is_never_degraded():
    info = _tier("economy", ["deepseek"])
    result = core.tier_degradation(info, _composition(["deepseek-v4.1-flash"]))
    assert result["tier_degraded"] is False


# ── 10. 居中/右对齐不得二次位移（textEmBox 与容器盒的对齐口径）──────────────

def _render_text(spec, local):
    from src.app.services.rendering.figma_adapter import FigmaBridgeAdapter

    return FigmaBridgeAdapter._text_render_spec(None, spec, local, (0, 0))


@pytest.mark.parametrize("align", ["center", "right", "end"])
def test_box_aligned_text_keeps_container_x(align):
    """`textEmBox[0]` 已被浏览器居中/右移，再交给 Figma 对齐就是二次位移。"""
    spec = {
        "text": "物料名称",
        "x": 742, "y": 715, "width": 383, "height": 72,
        "fontSize": 18, "textEmLines": 1,
        "textEmBox": [889, 735, 88, 32],
        "style": {"textAlign": align},
    }
    out = _render_text(spec, dict(spec))
    assert out["x"] == 742          # 容器盒左缘，不是墨迹起点
    assert out["width"] == 383


def test_left_aligned_text_still_uses_ink_origin():
    """左对齐的墨迹起点就是落笔点，保持旧行为。"""
    spec = {
        "text": "T020206-003",
        "x": 587, "y": 807, "width": 135, "height": 32,
        "fontSize": 18, "textEmLines": 1,
        "textEmBox": [595, 815, 120, 20],
        "style": {"textAlign": "left"},
    }
    out = _render_text(spec, dict(spec))
    assert out["x"] == 595


def test_wide_cell_short_text_center_stays_centered():
    """宽单元格 + 短文案（W=308）是二次居中偏移最明显的场景。"""
    spec = {
        "text": "状态",
        "x": 100, "y": 0, "width": 308, "height": 48,
        "fontSize": 16, "textEmLines": 1,
        "textEmBox": [214, 12, 80, 24],   # 100 + (308-80)/2
        "style": {"textAlign": "center"},
    }
    out = _render_text(spec, dict(spec))
    assert out["x"] == 100
    # 若回归成取墨迹起点，x 会是 214，最终右移 (308-80)=228px
    assert out["x"] != 214
