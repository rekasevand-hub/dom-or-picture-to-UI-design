# -*- coding: utf-8 -*-
"""v1.8 补丁：Logo 候选递补 / 媒体区 OCR 排除 / 重复词防错配 / 相对基线守卫。"""

from __future__ import annotations

import cv2
import numpy as np

from src.hybrid import core, loop, ruler


def _plain_page(width: int = 900, height: int = 600) -> np.ndarray:
    """无顶栏（plain）白底页：品牌块可以落在 y≈100 以下。"""
    return np.full((height, width, 3), 255, np.uint8)


def test_logo_falls_back_to_next_candidate_when_toolbar_rejected(tmp_path) -> None:
    """顶上一行纯小字工具条被剔除后，下面的彩色图形块必须顶上（不得置空）。"""
    image = _plain_page()
    # 页眉工具行：一排小字（OCR 框高 18 ≤ 22）——不是品牌块
    cv2.putText(image, "qqq www eee", (18, 38), cv2.FONT_HERSHEY_SIMPLEX, 0.55, (60, 60, 60), 1)
    # 下方的品牌图形块：彩色、无文字（高 60，压过工具行的 22）
    image[120:180, 20:180] = (30, 120, 220)
    texts = [{"box": [16, 20, 198, 18]}]
    record, box = core._brand_logo_asset(
        image, (900, 600), {"topbar": {"height": 0}}, texts, tmp_path
    )
    assert record is not None and box is not None, "纯小字工具条被剔除后必须由次优候选递补"
    assert box[1] >= 100, "递补到的应该是下方品牌块，而不是页眉工具行"
    assert (tmp_path / "assets" / "brand_logo.png").is_file()


def test_wide_art_text_logo_is_not_killed_by_aspect(tmp_path) -> None:
    """横排艺术字：细长（宽高比 6+）但字高 40px 且有彩色 —— 必须放行。"""
    image = _plain_page()
    image[100:140, 20:320] = (40, 40, 200)          # 深红横条（艺术字底）
    for x in range(30, 310, 40):
        cv2.rectangle(image, (x, 106), (x + 24, 134), (255, 255, 255), -1)
    texts = [{"box": [20, 100, 300, 40]}]            # OCR 字高 40 > 22
    record, box = core._brand_logo_asset(
        image, (900, 600), {"topbar": {"height": 0}}, texts, tmp_path
    )
    assert record is not None, "含大字号品牌艺术字的横排 Logo 不得因细长而误杀"
    assert box is not None and box[2] / max(1, box[3]) >= 4.0


def test_plain_text_header_still_rejected(tmp_path) -> None:
    """只有纯小字页眉时仍然不出 Logo（让模型用文字正常排）。"""
    image = _plain_page(height=120)
    for index, text in enumerate(["其他", "切换城市", "广州", "登录", "注册"]):
        cv2.putText(image, text, (10 + index * 80, 60), cv2.FONT_HERSHEY_SIMPLEX, 0.55, (40, 40, 40), 1)
    texts = [{"box": [8, 44, 74, 18]}]
    record, box = core._brand_logo_asset(
        image, (640, 120), {"topbar": {"height": 0}}, texts, tmp_path
    )
    assert record is None and box is None


# ── 锚点口径 ────────────────────────────────────────────────────────────────


def test_anchor_diff_excludes_media_ocr() -> None:
    """落在 media/logo/crop 框内的 OCR 文本整体剔除：嵌图取代它们不算丢字。"""
    ref = [
        {"text": "总资产", "box": [100, 100, 60, 20]},
        {"text": "成交额", "box": [420, 300, 60, 20]},   # 在媒体框里
    ]
    now = [{"text": "总资产", "box": [100, 104, 60, 20]}]
    diff = ruler.anchor_geometry_diff(ref, now, (800, 600), media_boxes=[[400, 280, 320, 200]])
    assert diff["matched"] == 1
    assert diff["media_excluded"] >= 1
    assert diff["anchor_match_rate"] == 1.0, "媒体区里的 OCR 不该进分母"
    assert diff["median_err_px"] == 4.0


def test_anchor_diff_drops_repeated_words_from_error_stats() -> None:
    """高重复词（>3 次）与单字仍算匹配，但不参与中位误差，也不进 worst。"""
    ref = [{"text": "热门", "box": [100, 100 + i * 200, 40, 20]} for i in range(5)]
    ref.append({"text": "总资产", "box": [400, 500, 80, 20]})
    # 每个"热门"都错位 150px：单看误差很大，但它是高重复词，不许污染统计
    now = [{"text": "热门", "box": [104, 250 + i * 200, 40, 20]} for i in range(5)]
    now.append({"text": "总资产", "box": [404, 506, 80, 20]})
    diff = ruler.anchor_geometry_diff(ref, now, (1000, 1200))
    assert diff["matched"] == 6, "重复词仍然算匹配"
    assert diff["median_err_px"] <= 10.0, "重复词的跨卡错配不得污染中位误差"
    assert all(item["text"] != "热门" for item in diff["worst"])
    assert diff["err_anchors"] == 1


def test_anchor_diff_rejects_pairs_beyond_distance_cap() -> None:
    """距离超过上限的一律记未匹配，不制造 600px 假误差。"""
    ref = [{"text": "甲指标", "box": [100, 100, 60, 20]}]
    now = [{"text": "甲指标", "box": [100, 800, 60, 20]}]
    diff = ruler.anchor_geometry_diff(ref, now, (1200, 1000), max_px=280)
    assert diff["matched"] == 0
    assert diff["median_err_px"] == 0.0
    assert diff["worst"] == []


def test_guard_compares_same_anchor_batch_only() -> None:
    """全局中位误差"看起来更好"，但同一批锚点其实退化了 —— 必须拦。"""
    before = {
        "offscreen_anchors": 0,
        "anchor_match_rate": 0.5,
        "median_err_px": 300.0,
        "pool": {"a": 10.0, "b": 10.0, "c": 10.0, "d": 10.0, "e": 10.0},
    }
    after = {
        "offscreen_anchors": 0,
        "anchor_match_rate": 0.45,
        "median_err_px": 30.0,
        "pool": {"a": 48.0, "b": 48.0, "c": 48.0, "d": 48.0},
    }
    guard = loop._anchor_guard_metrics(before, after)
    assert guard["relative"] is True and guard["shared"] == 4
    assert guard["median_after"] - guard["median_before"] > 8.0


def test_decide_allows_media_digits_disappearing() -> None:
    """图表嵌图取代散落数字：全局中位误差上升，但同批锚点没退化 → 不得回滚。"""
    before = {
        "offscreen_anchors": 0,
        "anchor_match_rate": 0.8,
        "median_err_px": 40.0,
        "pool": {"总资产": 10.0, "涨跌幅": 10.0, "成交量": 10.0, "换手率": 10.0, "总市值": 10.0},
    }
    after = {
        "offscreen_anchors": 0,
        "anchor_match_rate": 0.55,
        "median_err_px": 260.0,
        "pool": {"总资产": 12.0, "涨跌幅": 12.0, "成交量": 12.0, "换手率": 12.0},
    }
    best = {
        "metrics": {"within30": 88.0, "within15": 86.0},
        "gate": {"hard_reasons": [], "soft_reasons": [], "warnings": [],
                 "text_coverage": 0.9, "media_issues": {"count": 0}, "anchors": before},
    }
    cand = {
        "metrics": {"within30": 89.2, "within15": 87.4},
        "gate": {"hard_reasons": [], "soft_reasons": [], "warnings": [],
                 "text_coverage": 0.9, "media_issues": {"count": 0}, "anchors": after},
    }
    decision = loop.decide(
        best, cand, anchor_info={"before": before, "after": after}
    )
    assert decision["accept"] is True, decision.get("detail")
    assert "锚点" not in str(decision.get("detail") or ""), "不该在详情里报锚点问题"
