# -*- coding: utf-8 -*-
"""v1.7.0 收尾：`media-*` 几何雷达 + `--hybrid-reuse` 不误拉闭环。"""

from __future__ import annotations

from types import SimpleNamespace

from src.hybrid import core, loop
from src.hybrid.cli import loop_rounds_from_args


# ── CLI ────────────────────────────────────────────────────────────────────


def _args(**kwargs):
    base = {"loop_rounds": None, "hybrid_reuse": False}
    base.update(kwargs)
    return SimpleNamespace(**base)


def test_reuse_without_loop_rounds_does_not_rerun_the_loop() -> None:
    assert loop_rounds_from_args(_args(hybrid_reuse=True)) == 0


def test_reuse_with_explicit_rounds_still_runs_them() -> None:
    assert loop_rounds_from_args(_args(hybrid_reuse=True, loop_rounds=2)) == 2


def test_plain_refine_still_defaults_to_the_preset() -> None:
    assert loop_rounds_from_args(_args(hybrid_reuse=False)) is None


# ── 媒体几何体检 ───────────────────────────────────────────────────────────


def _structure(images, texts=()):
    return {"media_images": list(images), "media_texts": list(texts)}


def _targets(*rows):
    return [{"path": path, "box": list(box)} for path, box in rows]


def test_media_reuse_is_flagged() -> None:
    structure = _structure(
        [
            {"src": "assets/media_0.png", "box": [100, 100, 200, 150]},
            {"src": "assets/media_0.png", "box": [800, 600, 200, 150]},
        ]
    )
    issues = core.media_placement_issues(structure, {"width": 1200, "height": 900}, [])
    assert issues["kinds"].get("media-reuse") == 1


def test_media_overlap_pair_and_text_are_flagged() -> None:
    structure = _structure(
        [
            {"src": "assets/media_0.png", "box": [100, 100, 200, 200]},
            {"src": "assets/media_1.png", "box": [150, 150, 200, 200]},
        ],
        texts=[{"t": "正文", "box": [120, 120, 150, 60]}],
    )
    issues = core.media_placement_issues(structure, {"width": 1200, "height": 900}, [])
    assert issues["kinds"].get("media-overlap", 0) >= 2


def test_media_drift_and_overflow_are_flagged() -> None:
    structure = _structure([{"src": "assets/media_0.png", "box": [960, 760, 60, 40]}])
    issues = core.media_placement_issues(
        structure,
        {"width": 1000, "height": 800},
        _targets(("assets/media_0.png", [100, 100, 300, 200])),
    )
    kinds = issues["kinds"]
    assert kinds.get("media-drift") == 1
    assert kinds.get("media-overflow") == 1


def test_clean_media_placement_has_no_issue() -> None:
    structure = _structure([{"src": "assets/media_0.png", "box": [100, 100, 300, 200]}])
    issues = core.media_placement_issues(
        structure,
        {"width": 1000, "height": 800},
        _targets(("assets/media_0.png", [100, 100, 300, 200])),
    )
    assert issues["count"] == 0


def test_media_rois_use_priority_980_and_carry_target() -> None:
    issues = [
        {"kind": "media-drift", "src": "assets/media_0.png", "box": [800, 600, 120, 80],
         "target": [100, 100, 300, 200]},
        {"kind": "media-drift", "src": "assets/media_0.png", "box": [820, 620, 120, 80],
         "target": [100, 100, 300, 200]},
    ]
    rows = loop.media_rois(issues, (1200, 900))
    assert len(rows) == 1
    assert rows[0]["score"] == loop.MEDIA_ROI_SCORE == 980
    assert rows[0]["target"] == [100, 100, 300, 200]
    assert rows[0]["count"] == 2


# ── R1 扣分与闭环准入 ──────────────────────────────────────────────────────


def _entry(w30: float, w15: float, media: int = 0) -> dict:
    return {
        "metrics": {"within30": w30, "within15": w15},
        "gate": {"hard_reasons": [], "soft_reasons": [], "warnings": [],
                 "text_coverage": 0.9, "media_issues": {"count": media}},
    }


def test_pick_best_prefers_clean_media_placement() -> None:
    dirty = _entry(90.0, 88.0, media=4)     # 组合分 88.8 - 6 = 82.8
    clean = _entry(89.0, 87.0, media=0)     # 组合分 88.2
    winner, _ = core._pick_best([dirty, clean])
    assert winner is clean


def test_decide_accepts_a_monotonic_media_reduction() -> None:
    best = _entry(88.0, 86.0, media=4)
    cand = _entry(87.9, 86.0, media=1)
    decision = loop.decide(best, cand, media_info={"before": 4, "after": 1})
    assert decision["accept"] is True
    assert "媒体贴错" in decision["detail"]


def test_decide_still_rolls_back_when_text_is_lost() -> None:
    best = _entry(88.0, 86.0, media=4)
    cand = _entry(88.2, 86.1, media=0)
    decision = loop.decide(
        best,
        cand,
        text_info={"lost": ["安全提醒"], "lost_count": 1,
                   "coverage_before": 0.9, "coverage_after": 0.9},
        media_info={"before": 4, "after": 0},
    )
    assert decision["accept"] is False
