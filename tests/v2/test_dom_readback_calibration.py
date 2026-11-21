from __future__ import annotations

import copy

from src.app.services.rendering.dom_readback_calibration import (
    apply_calibration,
    calibrate_design,
    plan_calibration,
    readback_index,
)


def _design() -> dict:
    return {
        "elements": [
            # 1) 坐标漂移 3px（容差 1px）
            {
                "id": "1",
                "type": "container",
                "name": "div.card 544×336",
                "x": 168,
                "y": 216,
                "width": 544,
                "height": 336,
                "domIndex": 0,
            },
            # 2) Auto Layout 挤窄：回读只有 400 宽
            {
                "id": "2",
                "type": "container",
                "name": "div.panel 544×120",
                "x": 728,
                "y": 216,
                "width": 544,
                "height": 120,
                "domIndex": 1,
            },
            # 3) 单行文本被二次折行：DOM 24px 一行，回读 48px 两行
            {
                "id": "3",
                "type": "text",
                "text": "Aurora 组件库 · 深色仪表盘套装",
                "name": 'h2.title "Aurora 组件库 · 深色仪表盘套装"',
                "x": 185,
                "y": 379,
                "width": 510,
                "height": 24,
                "domIndex": 2,
                "textEmLines": 1,
                "style": {"lineHeight": 24, "fontSize": 16},
            },
            # 4) 已经对齐的节点：不该出现在计划里
            {
                "id": "4",
                "type": "container",
                "name": "div.footer 1440×40",
                "x": 0,
                "y": 860,
                "width": 1440,
                "height": 40,
                "domIndex": 3,
            },
        ]
    }


def _dom() -> list[dict]:
    return [
        {"x": 168, "y": 216, "w": 544, "h": 336},
        {"x": 728, "y": 216, "w": 544, "h": 120},
        {"x": 185, "y": 379, "w": 510, "h": 24, "textEmLines": 1},
        {"x": 0, "y": 860, "w": 1440, "h": 40},
    ]


def _readback() -> dict:
    def node(name, x, y, w, h):
        # absolute 是画布坐标（含 22000 原点），与真实回读同一口径
        return {
            "name": name,
            "absolute": {"x": x + 22000.0, "y": y, "width": w, "height": h},
        }

    return {
        "name": "Screen",
        "children": [
            node("div.card 544×336", 171, 216, 544, 336),      # dx = +3
            node("div.panel 544×120", 728, 216, 400, 120),     # 被挤窄 144px
            node('h2.title "Aurora 组件库 · 深色仪表盘套装"', 185, 379, 510, 48),
            node("div.footer 1440×40", 0, 860, 1440, 40),
        ],
    }


def test_readback_index_flattens_children_and_applies_origin():
    index = readback_index(_readback(), origin=(22000.0, 0.0))
    assert "div.card 544×336" in index
    assert index["div.card 544×336"][0]["x"] == 171


def test_plan_detects_three_kinds_and_ignores_aligned_node():
    plan = plan_calibration(_design(), _dom(), _readback(), origin=(22000.0, 0.0))
    reasons = {entry["node"]: entry["reasons"] for entry in plan["entries"]}
    assert "unexpected-wrap" in reasons['h2.title "Aurora 组件库 · 深色仪表盘套装"']
    # 设计稿几何本来就等于 DOM 真值的节点不进计划（偏差只在回读侧）
    assert "div.card 544×336" not in reasons
    assert "div.panel 544×120" not in reasons
    assert "div.footer 1440×40" not in reasons
    # 卡片与面板在设计稿里本来就等于 DOM 真值（偏差只存在于回读侧）→ already-correct，
    # 真正需要改设计稿的只有"意外折行"这一条。
    assert plan["counts"]["changes"] == 1
    # 设计稿几何本来就和 DOM 一致 → 回读的偏差属于发射端，改设计稿没有意义
    assert any(
        item["reason"] in {"already-correct", "emitter-drift-only"}
        for item in plan["skipped"]
    )


def test_apply_restores_dom_geometry_and_single_line():
    design = _design()
    plan = calibrate_design(design, _dom(), _readback(), origin=(22000.0, 0.0))
    assert plan["applied"] == 1
    card, panel, title = design["elements"][0], design["elements"][1], design["elements"][2]
    assert (card["x"], card["y"]) == (168, 216)
    assert panel["width"] == 544  # 未被改动（本来就对）
    assert title["singleLine"] is True
    assert title["calibrated"]["reasons"] == ["unexpected-wrap"]


def test_apply_is_idempotent_for_same_plan():
    design = _design()
    plan = plan_calibration(design, _dom(), _readback())
    assert apply_calibration(design, plan) == 1
    # 同一份计划再套一次：目标值已落地，不该再改任何节点
    assert apply_calibration(design, plan) == 0


def test_second_readback_after_calibration_yields_empty_plan():
    design = _design()
    calibrate_design(design, _dom(), _readback(), origin=(22000.0, 0.0))
    # 模拟"校准后重新发射、再回读"：回读应当与真值一致
    settled = copy.deepcopy(_readback())
    for child in settled["children"]:
        if child["name"] == "div.panel 544×120":
            child["absolute"]["width"] = 544
        if child["name"].startswith("h2.title"):
            child["absolute"]["height"] = 24
        if child["name"] == "div.card 544×336":
            child["absolute"]["x"] = 168
    second = plan_calibration(design, _dom(), settled, origin=(22000.0, 0.0))
    assert second["entries"] == []
    assert second["counts"]["changes"] == 0


def test_shift_over_limit_is_reported_not_applied():
    readback = _readback()
    readback["children"][0]["absolute"]["x"] = 171 + 80  # 80px 漂移远超上限
    plan = calibrate_design(_design(), _dom(), readback, origin=(22000.0, 0.0), max_shift=24)
    assert all(entry["node"] != "div.card 544×336" for entry in plan["entries"])
    # 超限节点被跳过（只记不进计划），位移不落地
    assert any(item["reason"] == "shift-over-limit" for item in plan["skipped"])


def test_coordinate_drift_restores_design_when_design_itself_is_wrong():
    """设计稿自己写错了坐标（编译器 bug）时，校准要把它拉回 DOM 真值。"""
    design = _design()
    design["elements"][0]["x"] = 165  # 比真值少 3px
    plan = calibrate_design(design, _dom(), _readback(), origin=(22000.0, 0.0))
    assert plan["applied"] >= 1
    assert design["elements"][0]["x"] == 168
    assert "coordinate-drift" in design["elements"][0]["calibrated"]["reasons"]
