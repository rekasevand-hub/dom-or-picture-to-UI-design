# -*- coding: utf-8 -*-
"""v1.8 收口：media 阅读顺序/邻近标题 + 多列主导色水平色带。"""

from __future__ import annotations

import cv2
import numpy as np

from src.hybrid import core, ruler


def test_media_reading_order_ignores_small_y_jitter() -> None:
    """同一行卡片的 y 差几十像素时，仍按从左到右编号（t2 三张图贴串的根因）。"""
    boxes = [
        [1936, 432, 480, 320],
        [64, 464, 544, 256],     # 标题多一行，y 比同行低 32px
        [1296, 432, 528, 288],
        [672, 432, 544, 288],
    ]
    ordered = core._reading_order_boxes(boxes)
    assert [b[0] for b in ordered] == [64, 672, 1296, 1936]


def test_media_reading_order_falls_back_to_rows() -> None:
    """真正的上下两行（y 差不在一行带内）仍按从上到下、行内从左到右。"""
    boxes = [[900, 1050, 300, 200], [100, 100, 300, 200], [700, 100, 150, 200]]
    ordered = core._reading_order_boxes(boxes)
    assert [b[0] for b in ordered] == [100, 700, 900]


def test_nearby_title_prefers_cjk_over_number_run() -> None:
    """紧贴框顶的数字串 OCR 框更高，但标题是中文短句，必须选标题。"""
    texts = [
        {"box": [728, 307, 215, 30], "text": "国企股指数(HSCEI)"},
        {"box": [711, 366, 440, 38], "text": "7554.37 -1.77% -135.97"},
        {"box": [702, 441, 73, 24], "text": ",605.64"},
    ]
    near = core._nearby_title([672, 432, 544, 288], texts)
    assert near == "国企股指数(HSCEI)"


def test_nearby_title_ignores_single_glyph() -> None:
    texts = [{"box": [200, 900, 20, 20], "text": "源"}, {"box": [200, 880, 120, 30], "text": "二手房产"}]
    assert core._nearby_title([192, 945, 458, 289], texts) == "二手房产"


def _chart(width: int, height: int) -> np.ndarray:
    """白底 + 网格 + 正弦折线（横线会被摘掉，折线不会）。"""
    patch = np.full((height, width, 3), 255, np.uint8)
    for y in range(12, height, 26):
        cv2.line(patch, (8, y), (width - 8, y), (195, 205, 210), 1)
    for x in range(12, width - 12, 40):      # 竖线摘不掉：保证整块高度都有热度
        cv2.line(patch, (x, 10), (x, height - 10), (205, 215, 220), 1)
    points = []
    for x in range(8, width - 8, 4):
        y = int(height * 0.55 + 30 * np.sin(x / 22.0))
        points.append((x, max(8, min(height - 8, y))))
    for a, b in zip(points, points[1:]):
        cv2.line(patch, a, b, (150, 80, 20), 3)
    return patch


def test_media_records_carry_box_and_near(tmp_path) -> None:
    """media 记录必须带绝对坐标与邻近标题，且按从左到右编号（R1 靠它们对号入座）。"""
    image = np.full((600, 960, 3), 255, np.uint8)
    for index in range(3):
        x = 60 + index * 300
        image[200:480, x : x + 240] = _chart(240, 280)
    texts = [{"box": [60 + i * 300, 160, 200, 32], "text": "指标%d号曲线" % (i + 1)} for i in range(3)]
    records, boxes = core._extract_media_assets(
        image, [t["box"] for t in texts], tmp_path, (960, 600), texts=texts
    )
    assert len(records) >= 2, "应切出多块媒体"
    assert all("box" in r and len(r["box"]) == 4 for r in records)
    assert [r["box"][0] for r in records] == sorted(r["box"][0] for r in records)
    assert records[0]["near"].startswith("指标")


def test_dominant_rows_keeps_a_wide_dark_band() -> None:
    """半宽以上的深色带：主导色仍是深灰，中位数会被白底拉成中灰。"""
    image = np.full((600, 900, 3), 255, np.uint8)
    image[400:600, :] = (255, 255, 255)
    image[400:600, :560] = (48, 48, 48)      # 62% 宽的深灰吸底横幅
    for y in range(430, 590, 26):            # 带内文字块（局部干扰）
        cv2.rectangle(image, (120, y), (420, y + 14), (250, 250, 250), -1)
    skeleton = ruler.layout_skeleton(image)
    band = max(skeleton["bands"], key=lambda b: b["y1"])
    assert band["y0"] >= 360, band
    red = int(band["bg"][1:3], 16)
    assert red < 90, "深色横幅的底色必须仍是深灰（中位数会算成 ~130 的中灰）"


def test_dominant_rows_stays_fast() -> None:
    measured = ruler.measure(np.full((1336, 2544, 3), 240, np.uint8), [])
    assert measured["seconds"] < 0.4
