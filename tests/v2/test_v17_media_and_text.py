# -*- coding: utf-8 -*-
"""v1.7.0：DOM 两处外科修复 + hybrid 三项通用能力升级。

覆盖：
1. `_covered_by_plate` 排除"自己祖先的底板"（t3 吸底横幅白字），外部浮层仍照常遮挡；
2. 表格盒不再被采集端改写成裸 `…`（t2 表头 `序号`），并按实测字宽落框；
3. 中大型富媒体区切片（`media_*`）：图表/二维码切，纯文字表格与纯色卡片不切；
4. 含字按钮/角标不进图标素材池；
5. `_pick_best` 用组合分（0.6*w30 + 0.4*w15）+ w15 塌陷惩罚（t2 `w15 89→37` 不再胜出）。
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import cv2
import numpy as np
import pytest

from src.app.services.som import direct_design
from src.hybrid import core


# ── 1. 父级 plate 自遮挡 ────────────────────────────────────────────────────


def _som_with_overlay(text_dom_index: int, text_text: str = "更多海量招聘") -> tuple[dict, list]:
    """一个带底色的 overlay 容器（domIndex 1）+ 一个带 clip 的静态子文本。"""
    som = {
        "image": "",
        "size": [400, 200],
        "containers": [
            {
                "id": "banner",
                "domIndex": 1,
                "bbox": [0, 100, 400, 80],
                "overlay": True,
                "zIndex": 5,
                "style": {
                    "fillColor": "#333333",
                    "borderColor": "",
                    "borderWidth": 0,
                },
            }
        ],
        "elements": [
            {
                "id": "banner-copy",
                "type": "text",
                "text": text_text,
                "bbox": [20, 120, 300, 40],
                "clip": [0, 100, 400, 80],
                "domIndex": text_dom_index,
                "style": {"textColor": "#ffffff", "fontSize": 20, "lineHeight": 28},
            }
        ],
        "provenance": {"route": "dom", "capture": {}},
    }
    dom_nodes = [
        {"tag": "div", "x": 0, "y": 0, "w": 400, "h": 200, "pIdx": None},   # 0 root
        {"tag": "div", "x": 0, "y": 100, "w": 400, "h": 80, "pIdx": 0},     # 1 banner
        {"tag": "span", "x": 20, "y": 120, "w": 300, "h": 40, "pIdx": 1},   # 2 子文本
        {"tag": "div", "x": 0, "y": 0, "w": 400, "h": 60, "pIdx": 0},       # 3 别的分支
    ]
    return som, dom_nodes


def test_text_inside_its_own_overlay_plate_is_kept() -> None:
    som, dom_nodes = _som_with_overlay(2)  # 文本是 banner（domIndex 1）的子节点
    design = direct_design.build_direct_design(som, dom_nodes=dom_nodes)
    texts = [e.get("text") for e in design["elements"] if e.get("type") == "text"]
    assert "更多海量招聘" in texts
    assert design["_meta"]["skipped_occluded"] == 0


def test_text_under_an_unrelated_overlay_is_still_occluded() -> None:
    """同一块底板，但文本在**另一条分支**下（domIndex 3）→ 仍然要被判遮挡。"""
    som, dom_nodes = _som_with_overlay(3)
    design = direct_design.build_direct_design(som, dom_nodes=dom_nodes)
    texts = [e.get("text") for e in design["elements"] if e.get("type") == "text"]
    assert "更多海量招聘" not in texts
    assert design["_meta"]["skipped_occluded"] == 1


# ── 2. 表格盒不再被改写成裸 `…` ─────────────────────────────────────────────


def test_nowrap_measured_width_prefers_the_measured_run() -> None:
    element = {
        "text": "序号",
        "whiteSpace": "nowrap",
        "textEmBox": [51, 1062, 60, 44],
    }
    assert direct_design._nowrap_measured_width(element, 37) == 60


def test_nowrap_measured_width_leaves_ellipsized_text_alone() -> None:
    element = {"text": "很长很长…", "whiteSpace": "nowrap", "textEmBox": [0, 0, 120, 20]}
    assert direct_design._nowrap_measured_width(element, 60) == 60


def _run_dom_emit(html_path: Path, out_dir: Path) -> dict:
    """跑一次真实的 `--route dom` 发射（capture + 设计稿），返回 12_design.json。"""
    import json

    cmd = [
        sys.executable,
        "-m",
        "src.main",
        "--url",
        html_path.resolve().as_uri(),
        "--route",
        "dom",
        "--tool",
        "axure",
        "--output-dir",
        str(out_dir),
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=300)
    assert proc.returncode == 0, proc.stderr[-800:]
    return json.loads((out_dir / "12_design.json").read_text(encoding="utf-8"))


def test_narrow_table_header_keeps_its_text(tmp_path: Path) -> None:
    """t2 表头：`<th>` 窄到 `scrollWidth > clientWidth`，但 Chromium 画的是完整 `序号`。"""
    html = tmp_path / "th.html"
    html.write_text(
        """<!doctype html><html><head><meta charset="utf-8"><style>
        body{margin:0;background:#f7fdfe;font-family:'Noto Sans SC',sans-serif}
        table{border-collapse:collapse;table-layout:fixed;width:520px}
        th{width:57px;padding:0 10px;font-size:30px;font-weight:700;color:#333;
           background:#fff;border-bottom:1px solid #e8ecef;white-space:nowrap;
           overflow:hidden;text-overflow:ellipsis}
        td{width:200px;padding:6px 10px;font-size:16px;color:#333}
        </style></head><body>
        <h1 style="font-size:22px;margin:16px 12px">基金行情一览</h1>
        <p style="margin:0 12px 12px;font-size:14px;color:#555;line-height:22px">
          数据来源：交易所公开行情，按日更新。本页仅用于版式回归，不构成投资建议。</p>
        <table><thead><tr><th>序号</th><th>基金名称</th></tr></thead>
        <tbody>
          <tr><td>1</td><td>中证红利</td></tr>
          <tr><td>2</td><td>沪深300价值</td></tr>
          <tr><td>3</td><td>中证500增强</td></tr>
          <tr><td>4</td><td>创业板50</td></tr>
          <tr><td>5</td><td>科创50</td></tr>
          <tr><td>6</td><td>恒生科技</td></tr>
          <tr><td>7</td><td>纳斯达克100</td></tr>
          <tr><td>8</td><td>黄金ETF</td></tr>
        </tbody></table>
        </body></html>""",
        encoding="utf-8",
    )
    design = _run_dom_emit(html, tmp_path / "run")
    texts = [e.get("text") for e in design["elements"] if e.get("type") == "text"]
    assert "序号" in texts
    assert "…" not in texts  # 曾经这里是一个裸省略号


# ── 3. 中大型富媒体区切片 ───────────────────────────────────────────────────


def _chart_patch(width: int, height: int) -> np.ndarray:
    """画一块"折线图"：白底 + 网格 + 折线（对比度按真实截图标定）。"""
    image = np.full((height, width, 3), 255, np.uint8)
    for y in range(10, height, 24):
        cv2.line(image, (6, y), (width - 6, y), (190, 200, 205), 1)
    points = []
    for x in range(6, width - 6, 5):
        y = int(height * 0.55 + 40 * np.sin(x / 26.0) + 18 * np.sin(x / 7.0))
        points.append((x, max(6, min(height - 6, y))))
    for a, b in zip(points, points[1:]):
        cv2.line(image, a, b, (150, 80, 20), 3)
    return image


def test_media_extracts_a_chart_and_skips_a_text_table(tmp_path: Path) -> None:
    canvas = (900, 500)
    image = np.full((500, 900, 3), 255, np.uint8)
    image[60:360, 30:430] = _chart_patch(400, 300)
    # 右侧：纯文字表格（横线 + 文本块），不该被切成 media
    for y in range(60, 360, 36):
        cv2.line(image, (470, y), (870, y), (180, 180, 180), 1)
    text_boxes = []
    for row in range(7):
        for col in range(4):
            x, y = 480 + col * 95, 66 + row * 36
            cv2.rectangle(image, (x, y), (x + 60, y + 18), (70, 70, 70), -1)
            text_boxes.append([x, y, 60, 18])

    records, boxes = core._extract_media_assets(
        image, text_boxes, tmp_path, canvas
    )
    assert records, "折线图应该被切出来"
    assert len(boxes) == len(records)
    for box in boxes:
        assert box[0] < 470, "表格区不该被切成 media"
    assert all(record["path"].startswith("assets/media_") for record in records)
    assert all(record["kind"] == "media" for record in records)
    assert all(record["media_type"] in {"chart", "photo", "code-grid"} for record in records)


def test_media_skips_flat_cards(tmp_path: Path) -> None:
    image = np.full((400, 600, 3), 255, np.uint8)
    cv2.rectangle(image, (20, 20), (280, 200), (245, 246, 248), -1)
    cv2.rectangle(image, (320, 20), (580, 200), (250, 250, 250), -1)
    records, boxes = core._extract_media_assets(image, [], tmp_path, (600, 400))
    assert records == [] and boxes == []


# ── 4. 含字按钮不进图标素材池 ───────────────────────────────────────────────


def test_text_bearing_button_is_rejected_from_icon_assets() -> None:
    box = [100, 100, 64, 28]
    texts = [{"text": "充值", "box": [104, 104, 56, 20]}]
    assert core._contains_readable_text(box, texts) is True


def test_plain_icon_is_not_mistaken_for_a_text_button() -> None:
    box = [100, 100, 28, 28]
    texts = [{"text": "订单", "box": [140, 104, 50, 20]}]  # 文字在框外
    assert core._contains_readable_text(box, texts) is False


# ── 5. `_pick_best` 组合分 ─────────────────────────────────────────────────


def _entry(w30: float, w15: float, warnings: list | None = None) -> dict:
    return {
        "metrics": {"within30": w30, "within15": w15},
        "gate": {"hard_reasons": [], "soft_reasons": [], "warnings": warnings or []},
    }


def test_pick_best_rejects_a_w15_collapse() -> None:
    """`w30` 略高但 `w15` 崩掉（89→37 那类失真稿）不该再胜出。"""
    balanced = _entry(87.0, 86.0)
    distorted = _entry(88.0, 37.0)
    winner, _clean = core._pick_best([distorted, balanced])
    assert winner is balanced


def test_pick_best_still_prefers_the_higher_score_when_close() -> None:
    better = _entry(88.0, 86.0)
    worse = _entry(87.0, 84.5)
    winner, _clean = core._pick_best([worse, better])
    assert winner is better


def test_pick_best_hard_failure_still_vetoes() -> None:
    broken = _entry(95.0, 94.0)
    broken["gate"]["hard_reasons"] = ["canvas-overflow"]
    ok = _entry(80.0, 79.0)
    winner, clean = core._pick_best([broken, ok])
    assert winner is ok
    assert clean is True


def test_media_rejects_a_tall_thin_rail(tmp_path: Path) -> None:
    """224×1328 的右侧图标竖栏：长宽比 5.9 > 3.5，不是图表也不是配图，不切。"""
    image = np.full((1336, 2544, 3), 255, np.uint8)
    rail = image[4:1332, 2320:2544]
    rail[:] = (30, 60, 200)
    for y in range(20, 1320, 60):
        cv2.circle(image, (2432, y), 22, (240, 240, 240), -1)
    records, boxes = core._extract_media_assets(image, [], tmp_path, (2544, 1336))
    assert records == [] and boxes == []


def test_media_rejects_a_narrow_edge_strip(tmp_path: Path) -> None:
    """贴住右缘、宽 ≤96 的窄条按滚动条/贴边工具条处理，不切。"""
    image = np.full((600, 900, 3), 255, np.uint8)
    strip = image[100:400, 812:892]           # 80×300，贴右缘
    strip[:] = (40, 40, 40)
    records, boxes = core._extract_media_assets(image, [], tmp_path, (900, 600))
    assert all(box[0] + box[2] < 812 for box in boxes)

    assert records == [] and boxes == []
