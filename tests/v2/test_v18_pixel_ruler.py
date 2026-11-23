# -*- coding: utf-8 -*-
"""v1.8.0 像素标尺 / 锚点差分 / 掩码子切图 的确定性单测。"""

from __future__ import annotations

import cv2
import numpy as np

from src.hybrid import core, loop, ruler


def _page(width: int = 600, height: int = 400) -> np.ndarray:
    """顶栏 80px 深色 + 主体白 + 左侧 160px 灰栏。"""
    image = np.full((height, width, 3), 255, np.uint8)
    image[0:80, :] = (32, 36, 44)
    image[80:, 0:160] = (238, 240, 244)
    for y in range(110, height - 20, 40):
        cv2.line(image, (180, y), (width - 20, y), (60, 60, 60), 1)
    return image


def test_layout_skeleton_finds_bands_and_columns() -> None:
    skeleton = ruler.layout_skeleton(_page())
    bands = skeleton["bands"]
    assert bands, "至少要识别出顶栏色带"
    assert bands[0]["y0"] == 0 and 70 <= bands[0]["h"] <= 90
    assert bands[0]["bg"].startswith("#")
    assert skeleton["columns"], "左侧灰栏应被识别为一条分栏"
    assert skeleton["columns"][0]["x0"] == 0


def test_layout_skeleton_is_fast() -> None:
    measured = ruler.measure(_page(2544, 1336), [])
    assert measured["seconds"] < 0.2, "单页标尺必须 <200ms"


def test_text_probe_reads_ink_and_font_height() -> None:
    image = np.full((120, 300, 3), 255, np.uint8)
    cv2.putText(image, "H", (20, 60), cv2.FONT_HERSHEY_SIMPLEX, 1.4, (10, 10, 10), 4)
    rows = ruler.probe_text_colors(image, [[16, 30, 60, 40]])
    assert rows
    assert rows[0]["ink"].startswith("#0") or rows[0]["ink"].startswith("#1")
    assert rows[0]["font_px"] >= 20
    assert rows[0]["weight"] in {"regular", "bold"}


def test_palette_returns_surfaces_and_accents() -> None:
    info = ruler.palette(_page())
    assert info["surfaces"]
    assert all(value.startswith("#") for value in info["surfaces"])


def test_anchor_diff_matches_offsets_and_offscreen() -> None:
    ref = [{"text": "序号", "box": [100, 100, 40, 20]}, {"text": "基金", "box": [200, 100, 40, 20]}]
    now = [{"text": "序号", "box": [100, 112, 40, 20]}, {"text": "基金", "box": [900, 500, 40, 20]}]
    diff = ruler.anchor_geometry_diff(ref, now, (800, 600))
    assert diff["matched"] == 2
    assert diff["median_err_px"] > 0
    assert diff["offscreen_anchors"] == 1
    assert any(item.get("offscreen") for item in diff["worst"])


def test_anchor_diff_identical_is_zero() -> None:
    ref = [{"text": "合计", "box": [10, 10, 30, 16]}]
    diff = ruler.anchor_geometry_diff(ref, list(ref), (400, 300))
    assert diff["median_err_px"] == 0.0
    assert diff["offscreen_anchors"] == 0


def test_drift_rois_use_priority_920() -> None:
    anchors = {
        "worst": [
            {"text": "合计", "ref_box": [100, 100, 60, 20], "now_box": [100, 160, 60, 20],
             "dx": 0, "dy": 60, "err": 60.0},
        ]
    }
    rows = loop.drift_rois(anchors, (800, 600))
    assert rows and rows[0]["score"] == loop.DRIFT_ROI_SCORE == 920
    assert rows[0]["dy"] == 60


def _entry(w30: float, w15: float, anchors: dict | None = None) -> dict:
    return {
        "metrics": {"within30": w30, "within15": w15},
        "gate": {
            "hard_reasons": [], "soft_reasons": [], "warnings": [],
            "text_coverage": 0.9, "media_issues": {"count": 0},
            "anchors": anchors or {},
        },
    }


def test_pick_best_punishes_offscreen_anchors() -> None:
    unsafe = _entry(90.0, 88.0, {"offscreen_anchors": 3, "anchor_match_rate": 0.9, "median_err_px": 10})
    safe = _entry(88.5, 86.5, {"offscreen_anchors": 0, "anchor_match_rate": 0.95, "median_err_px": 8})
    winner, _ = core._pick_best([unsafe, safe])
    assert winner is safe


def test_decide_rolls_back_when_geometry_collapses() -> None:
    best = _entry(88.0, 86.0, {"offscreen_anchors": 0, "anchor_match_rate": 0.9, "median_err_px": 10})
    cand = _entry(89.0, 87.0, {"offscreen_anchors": 0, "anchor_match_rate": 0.9, "median_err_px": 26})
    decision = loop.decide(
        best, cand,
        anchor_info={"before": best["gate"]["anchors"], "after": cand["gate"]["anchors"]},
    )
    assert decision["accept"] is False
    assert "锚点" in decision["detail"]


def test_decide_accepts_geometry_convergence() -> None:
    best = _entry(88.0, 86.0, {"offscreen_anchors": 2, "anchor_match_rate": 0.9, "median_err_px": 40})
    cand = _entry(87.9, 86.0, {"offscreen_anchors": 0, "anchor_match_rate": 0.9, "median_err_px": 12})
    decision = loop.decide(
        best, cand,
        anchor_info={"before": best["gate"]["anchors"], "after": cand["gate"]["anchors"]},
    )
    assert decision["accept"] is True
    assert "锚点收敛" in decision["detail"]


def test_text_strip_is_rejected_as_logo(tmp_path) -> None:
    image = np.full((120, 420, 3), 255, np.uint8)
    for index, text in enumerate(["其他", "切换城市", "广州", "登录", "注册"]):
        cv2.putText(image, text, (10 + index * 80, 60), cv2.FONT_HERSHEY_SIMPLEX, 0.6, (40, 40, 40), 1)
    record, box = core._brand_logo_asset(image, (420, 120), {"topbar": {"height": 100}}, [], tmp_path)
    assert record is None and box is None


def test_sub_regions_recover_a_qr_inside_a_text_banner(tmp_path) -> None:
    image = np.full((400, 900, 3), 60, np.uint8)
    banner = [100, 60, 800, 280]
    for y in range(300, 340, 12):
        cv2.line(image, (140, y), (560, y), (250, 250, 250), 6)   # 大字横幅
    for i in range(18):
        for j in range(18):
            if (i * j) % 3:
                cv2.rectangle(image, (640 + i * 10, 100 + j * 10), (648 + i * 10, 108 + j * 10), (255, 255, 255), -1)
    edges = cv2.Canny(cv2.cvtColor(image, cv2.COLOR_RGB2GRAY), 60, 150)
    text_boxes = [[140, 296, 420, 46]]
    subs = core._sub_regions_after_masking(image, edges, banner, text_boxes, 900 * 400.0)
    assert any(box[0] >= 620 for box in subs), "二维码区域应被单独切出"
    assert all(box[0] < 140 or box[0] >= 620 for box in subs), "文字区不应被切"
