# -*- coding: utf-8 -*-
"""零 Token 自动路由（`src/pipeline/auto_router.py`）的确定性单测。

路由发生在任何模型调用之前，判据只能是截图上的确定性统计：
- 显式意图（`--tool axure` / `--prefer-editable` / `--prefer-speed`）最高优先；
- 否则按「彩色图标场密度 / 边缘杂乱度 / 高彩占比」打分，命中 ≥2 条判给像素引擎。
"""

from __future__ import annotations

import json
from pathlib import Path

import cv2
import numpy as np
import pytest

from src.pipeline import auto_router


def _write(path: Path, array) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    cv2.imwrite(str(path), array)
    return path


def _document_page(width: int = 900, height: int = 700) -> np.ndarray:
    """仿"后台/文档页"：白底 + 密集文字行 + 细边框，几乎没有彩色块。"""
    image = np.full((height, width, 3), 255, np.uint8)
    cv2.rectangle(image, (20, 20), (width - 20, height - 20), (200, 200, 200), 2)
    for row in range(28):
        y = 50 + row * 22
        cv2.line(image, (40, y), (40 + 120 + (row % 5) * 30, y), (60, 60, 60), 2)
        cv2.line(image, (330, y), (330 + 200 + (row % 3) * 40, y), (90, 90, 90), 2)
    return image


def _portal_page(width: int = 900, height: int = 700) -> np.ndarray:
    """仿"富媒体门户"：成片的彩色小图标 + 文字条 + 渐变横幅 + 二维码块。"""
    image = np.full((height, width, 3), 255, np.uint8)
    hues = [0, 30, 60, 90, 120, 150, 180, 210, 240, 270, 300, 330]
    for row in range(11):
        for col in range(18):
            # OpenCV 的 H 是 0~179（度/2），直接用角度会溢出 uint8
            hue = hues[(row * 18 + col) % len(hues)] // 2
            colour = cv2.cvtColor(np.uint8([[[hue, 235, 225]]]), cv2.COLOR_HSV2BGR)[0, 0].tolist()
            x, y = 24 + col * 48, 46 + row * 42
            cv2.rectangle(image, (x, y), (x + 26, y + 26), colour, -1)
            cv2.rectangle(image, (x, y), (x + 26, y + 26), (40, 40, 40), 1)
            cv2.line(image, (x + 5, y + 13), (x + 21, y + 13), (255, 255, 255), 2)
    for row in range(10):
        y = 60 + row * 44
        cv2.line(image, (60, y), (60 + 150 + (row % 4) * 40, y), (70, 70, 70), 2)
    for x in range(20, width - 20):
        shade = int(255 * x / width)
        cv2.line(image, (x, 560), (x, 660), (shade, 40, 200 - shade // 2), 1)
    for i in range(12):
        for j in range(12):
            if (i * j) % 3:
                cv2.rectangle(image, (700 + i * 10, 560 + j * 10), (708 + i * 10, 568 + j * 10), (0, 0, 0), -1)
    return image


@pytest.fixture()
def pages(tmp_path: Path) -> tuple[Path, Path]:
    return (
        _write(tmp_path / "document.png", _document_page()),
        _write(tmp_path / "portal.png", _portal_page()),
    )


def test_features_separate_document_from_portal(pages) -> None:
    document, portal = pages
    doc = auto_router.extract_features(document)
    port = auto_router.extract_features(portal)
    assert "error" not in doc and "error" not in port
    assert port["icon_density"] > doc["icon_density"] * 3
    assert port["colorful_ratio"] > doc["colorful_ratio"] * 3


def test_portal_routes_to_pixel_engine(pages) -> None:
    _, portal = pages
    decision = auto_router.decide_route(portal)
    assert decision.selected_route == "omni-cv"
    assert decision.mode == "balanced"
    assert decision.score >= auto_router.OMNI_SCORE_THRESHOLD
    assert decision.hybrid_preset == ""
    assert any("图标场" in reason or "杂乱度" in reason for reason in decision.reasons)


def test_document_routes_to_editable_engine(pages) -> None:
    document, _ = pages
    decision = auto_router.decide_route(document)
    assert decision.selected_route == "hybrid"
    assert decision.hybrid_preset == "fast"
    assert decision.score < auto_router.OMNI_SCORE_THRESHOLD


def test_axure_intent_forces_hybrid(pages) -> None:
    """`--tool axure` 要原生可编辑控件，即使页面是富媒体门户也走 hybrid。"""
    _, portal = pages
    decision = auto_router.decide_route(portal, tool="axure")
    assert decision.selected_route == "hybrid"
    assert decision.mode == "editable"
    assert decision.score == 0
    assert "axure" in decision.reasons[0]


def test_prefer_flags_override_features(pages) -> None:
    document, portal = pages
    assert auto_router.decide_route(document, prefer_speed=True).selected_route == "omni-cv"
    assert auto_router.decide_route(portal, prefer_editable=True).selected_route == "hybrid"


def test_auto_refine_only_changes_the_preset(pages) -> None:
    document, _ = pages
    plain = auto_router.decide_route(document)
    refined = auto_router.decide_route(document, refine=True)
    assert plain.hybrid_preset == "fast"
    assert refined.hybrid_preset == "refine"
    assert refined.selected_route == plain.selected_route


def test_unreadable_image_falls_back_to_hybrid(tmp_path: Path) -> None:
    decision = auto_router.decide_route(tmp_path / "nope.png")
    assert decision.selected_route == "hybrid"
    assert decision.as_dict()["features"]["error"] == "unreadable"


def test_persist_decision_writes_json_and_merges_report(tmp_path: Path, pages) -> None:
    document, _ = pages
    decision = auto_router.decide_route(document)
    (tmp_path / "hybrid_report.json").write_text(
        json.dumps({"schema_version": "x", "composition": {}}), encoding="utf-8"
    )
    target = auto_router.persist_decision(tmp_path, decision)
    assert target.is_file()
    saved = json.loads(target.read_text(encoding="utf-8"))
    assert saved["selected_route"] == "hybrid"
    assert isinstance(saved["features"], dict) and saved["reasons"]
    report = json.loads((tmp_path / "hybrid_report.json").read_text(encoding="utf-8"))
    assert report["auto_route_decision"]["selected_route"] == "hybrid"
    assert report["schema_version"] == "x"  # 原有字段不许被动


def test_format_decision_lines(pages) -> None:
    _, portal = pages
    lines = auto_router.format_decision(auto_router.decide_route(portal))
    assert lines[0].startswith("[auto] route=omni-cv")
    assert any("features:" in line for line in lines)
