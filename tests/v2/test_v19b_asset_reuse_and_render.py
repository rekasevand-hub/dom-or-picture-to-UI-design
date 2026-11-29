# -*- coding: utf-8 -*-
"""v1.9 收口：素材弃用扣分、media 漏贴、双路真渲染择优、导出复用。"""

from __future__ import annotations

import json
from pathlib import Path

from src.hybrid import core


def _entry(tmp_path: Path, name: str, html: str, w30: float, w15: float) -> dict:
    path = tmp_path / f"{name}.html"
    path.write_text(html, encoding="utf-8")
    gate = {
        "ok": True,
        "reasons": [],
        "hard_reasons": [],
        "soft_reasons": [],
        "warnings": [],
        "media_issues": {"count": 0},
        "anchors": {},
    }
    return {
        "round": 1,
        "html": str(path),
        "browser_png": str(path),
        "metrics": {"within30": w30, "within15": w15, "mean": 10.0},
        "gate": gate,
        "accepted": False,
    }


def test_pick_best_penalises_abandoned_crops(tmp_path) -> None:
    """A 稿像素高 1 分但一张 crop 都没用、B 稿用了 3 张：必须选 B。"""
    assets = [
        {"path": f"assets/crop_{i}.png", "kind": "icon", "width": 40, "height": 40}
        for i in range(3)
    ]
    a = _entry(tmp_path, "a", "<div><i style='background:#28c848'></i></div>", 86.0, 84.0)
    b = _entry(
        tmp_path,
        "b",
        "".join(f'<img src="assets/crop_{i}.png">' for i in range(3)),
        85.0,
        83.0,
    )
    winner, _ = core._pick_best([a, b], assets)
    assert winner is b, "弃用真实切片的稿子不能靠像素分占便宜"


def test_pick_best_keeps_high_score_when_nobody_uses_crops(tmp_path) -> None:
    """同批都没用 crop 时不扣分（没有"别人用了"的对照，不该凭空惩罚）。"""
    assets = [{"path": "assets/crop_0.png", "kind": "icon"}]
    a = _entry(tmp_path, "a", "<div>a</div>", 90.0, 90.0)
    b = _entry(tmp_path, "b", "<div>b</div>", 80.0, 80.0)
    winner, _ = core._pick_best([a, b], assets)
    assert winner is a


def test_media_missing_is_reported() -> None:
    """包里有真值框、DOM 里一张都没贴 → media-missing（t3 medium 漏手机样机的盲区）。"""
    structure = {
        "media_images": [
            {"src": "assets/media_1.png", "box": [1800, 900, 400, 300]},
        ],
        "media_texts": [],
    }
    targets = [
        {"path": "assets/media_0.png", "box": [60, 900, 458, 289]},
        {"path": "assets/media_1.png", "box": [1800, 900, 416, 297]},
    ]
    issues = core.media_placement_issues(structure, {"width": 2544, "height": 1336}, targets)
    kinds = [item["kind"] for item in issues["items"]]
    assert "media-missing" in kinds
    missing = [i for i in issues["items"] if i["kind"] == "media-missing"]
    assert missing[0]["src"] == "assets/media_0.png"


def test_media_fully_placed_has_no_missing() -> None:
    targets = [{"path": "assets/media_0.png", "box": [60, 900, 458, 289]}]
    structure = {
        "media_images": [{"src": "assets/media_0.png", "box": [60, 900, 458, 289]}],
        "media_texts": [],
    }
    issues = core.media_placement_issues(structure, {"width": 2544, "height": 1336}, targets)
    assert issues["count"] == 0


def test_choose_plan_prefers_guard_passed_higher_composite() -> None:
    from src.hybrid import loop

    plans = [
        {
            "tag": "p0",
            "applied": {"applied": [1, 2, 3, 4]},
            "candidate": {"metrics": {"within30": 90, "within15": 88}, "gate": {"hard_reasons": []}},
            "decision": {"accept": False},
            "ph_after": 0,
        },
        {
            "tag": "p1",
            "applied": {"applied": [1]},
            "candidate": {"metrics": {"within30": 91, "within15": 89}, "gate": {"hard_reasons": []}},
            "decision": {"accept": True},
            "ph_after": 0,
        },
    ]
    assert loop._choose_plan(plans)["tag"] == "p1", "过护栏的优先，不按手术条数盲选"


def test_choose_plan_treats_hard_failed_as_last_resort() -> None:
    from src.hybrid import loop

    plans = [
        {
            "tag": "p0",
            "applied": {"applied": [1, 2, 3]},
            "candidate": {"metrics": {"within30": 95, "within15": 94}, "gate": {"hard_reasons": ["canvas-overflow"]}},
            "decision": {"accept": False},
            "ph_after": 0,
        },
        {
            "tag": "p1",
            "applied": {"applied": [1]},
            "candidate": {"metrics": {"within30": 88, "within15": 86}, "gate": {"hard_reasons": []}},
            "decision": {"accept": False},
            "ph_after": 0,
        },
    ]
    assert loop._choose_plan(plans)["tag"] == "p1"


def test_empty_burn_threshold_is_45s() -> None:
    assert core.EMPTY_BURN_SECONDS == 45.0


def test_placeholder_radar_covers_large_solid_blocks() -> None:
    """雷达必须能看见 76px 的 `.ic` 与渐变填充（否则 t3 的 22 个方块全漏）。"""
    import inspect

    source = inspect.getsource(core)
    assert "rect.width > 110" in source
    assert "indexOf('url(') >= 0" in source
    assert "bigBlock && !solidFill && !gradientFill" in source


def test_reuse_dom_figma_export(tmp_path) -> None:
    run_dir = tmp_path / "run_figma"
    (run_dir / "figma").mkdir(parents=True)
    png = run_dir / "figma" / "export.png"
    png.write_bytes(b"\x89PNG\r\n\x1a\n" + b"0" * 8192)
    reused = core.reuse_dom_figma_export(run_dir)
    assert reused and reused["exit"] == 0 and reused["reused_dom_export"] is True
    assert Path(reused["export_png"]) == png

    png.write_bytes(b"tiny")
    assert core.reuse_dom_figma_export(run_dir) is None, "太小的文件不算有效导出"
