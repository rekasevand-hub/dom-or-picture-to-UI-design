# -*- coding: utf-8 -*-
"""v2.4.0 `TuningProfile` / 数据集 / 离线重放 / 寻优的验收单测。

原则：这些测试**不许依赖 `output/`**（那目录被 gitignore，CI 上是空的），
所有产物都在 `tmp_path` 里现造。
"""

from __future__ import annotations

import json
from dataclasses import fields
from pathlib import Path

import pytest

from src.hybrid import core, loop
from src.tuning import dataset as dataset_mod
from src.tuning import feedback as feedback_mod
from src.tuning import objective as objective_mod
from src.tuning import replay as replay_mod
from src.tuning import search as search_mod
from src.tuning.profile import (
    CLAUSE_IDS,
    GateKnobs,
    LoopKnobs,
    PerceptionKnobs,
    ProfileError,
    RecropKnobs,
    RouterKnobs,
    TuningProfile,
)


# ── 1. 默认档案与模块常量逐位一致 ───────────────────────────────────────

def test_default_router_matches_module_constants():
    knobs = RouterKnobs()
    assert knobs.icon_field_dense == 60.0
    assert knobs.edge_dense == 0.105
    assert knobs.colorful_high == 0.09
    assert knobs.omni_score_threshold == 2


def test_default_perception_matches_module_constants():
    knobs = PerceptionKnobs()
    assert knobs.asset_min_area == core.ASSET_MIN_AREA
    assert knobs.asset_max_count == core.ASSET_MAX_COUNT
    assert knobs.media_min_area_ratio == core.MEDIA_MIN_AREA_RATIO
    assert knobs.media_max_area_ratio == core.MEDIA_MAX_AREA_RATIO
    assert knobs.media_min_side == core.MEDIA_MIN_SIDE
    assert knobs.media_max_aspect == core.MEDIA_MAX_ASPECT
    assert knobs.media_flat_top2_min == core.MEDIA_FLAT_TOP2_MIN
    assert knobs.media_flat_chroma_share_min == core.MEDIA_FLAT_CHROMA_SHARE_MIN
    assert knobs.media_groove_aspect_min == core.MEDIA_GROOVE_ASPECT_MIN
    assert knobs.sidebar_span_slack == core.SIDEBAR_SPAN_SLACK
    assert knobs.badge_max_icon_side == core.BADGE_MAX_ICON_SIDE
    assert knobs.badge_min_inside == core.BADGE_MIN_INSIDE


def test_default_gate_matches_module_constants():
    knobs = GateKnobs()
    assert knobs.composite_w30 == loop.COMPOSITE_W30
    assert knobs.composite_w15 == loop.COMPOSITE_W15
    assert knobs.w15_collapse_drop == core.W15_COLLAPSE_DROP
    assert knobs.w15_collapse_penalty == core.W15_COLLAPSE_PENALTY
    assert knobs.media_issue_penalty == core.MEDIA_ISSUE_PENALTY
    assert knobs.media_issue_penalty_cap == core.MEDIA_ISSUE_PENALTY_CAP
    assert knobs.media_aspect_penalty == core.MEDIA_ASPECT_PENALTY
    assert knobs.crop_drift_penalty == core.CROP_DRIFT_PENALTY
    assert knobs.crop_drift_penalty_cap == core.CROP_DRIFT_PENALTY_CAP
    assert knobs.layout_drift_median_px == core.LAYOUT_DRIFT_MEDIAN_PX
    assert knobs.layout_drift_full_px == core.LAYOUT_DRIFT_FULL_PX
    assert knobs.layout_drift_penalty == core.LAYOUT_DRIFT_PENALTY
    assert knobs.layout_drift_penalty_max == core.LAYOUT_DRIFT_PENALTY_MAX
    assert knobs.anchor_offscreen_penalty == core.ANCHOR_OFFSCREEN_PENALTY
    assert knobs.anchor_rate_penalty == core.ANCHOR_RATE_PENALTY
    assert knobs.anchor_err_penalty == core.ANCHOR_ERR_PENALTY
    assert knobs.soft_reason_penalty == core.SOFT_REASON_PENALTY
    assert knobs.icon_reuse_penalty == core.ICON_REUSE_PENALTY
    assert knobs.icon_reuse_penalty_cap == core.ICON_REUSE_PENALTY_CAP
    assert knobs.text_coverage_min == core.TEXT_COVERAGE_MIN
    assert knobs.absolute_ratio_max == core.ABSOLUTE_RATIO_MAX


def test_default_loop_matches_module_constants():
    knobs = LoopKnobs()
    assert knobs.accept_gain == loop.ACCEPT_GAIN
    assert knobs.soft_accept_w30_drop == loop.SOFT_ACCEPT_W30_DROP
    assert knobs.roi_accept_diff_gain == loop.ROI_ACCEPT_DIFF_GAIN
    assert knobs.roi_accept_w30_floor == loop.ROI_ACCEPT_W30_FLOOR
    assert knobs.text_coverage_floor_drop == loop.TEXT_COVERAGE_FLOOR_DROP
    assert knobs.text_clip_tolerance_px == loop.TEXT_CLIP_TOLERANCE_PX
    assert knobs.early_stop_w30 == loop.EARLY_STOP_W30
    assert knobs.early_stop_patience == loop.EARLY_STOP_PATIENCE


def test_default_recrop_matches_recrop_config():
    knobs = RecropKnobs()
    config = loop.RecropConfig()
    assert knobs.recrop_config() == config
    for field in fields(RecropKnobs):
        assert getattr(knobs, field.name) == getattr(config, field.name)


def test_default_profile_has_no_clause_enabled():
    profile = TuningProfile.default()
    assert set(profile.clauses) == set(CLAUSE_IDS)
    assert not any(profile.clauses.values())
    assert profile.clause_block() == ""


# ── 2. 加载 / 保存 / 未知键 ──────────────────────────────────────────────

def test_json_roundtrip_is_lossless(tmp_path):
    profile = TuningProfile.default()
    path = profile.save(tmp_path / "p.json")
    again = TuningProfile.load(path)
    assert again == profile


def test_yaml_roundtrip_is_lossless(tmp_path):
    profile = TuningProfile.default().with_knob("gate", "media_issue_penalty", 4.5)
    path = profile.save(tmp_path / "p.yaml")
    assert path.is_file()
    again = TuningProfile.load(path)
    assert again.gate.media_issue_penalty == 4.5
    assert again == profile


def test_unknown_key_raises_in_strict_mode():
    with pytest.raises(ProfileError):
        TuningProfile.from_dict({"gate": {"not_a_knob": 1}})


def test_unknown_key_warns_in_loose_mode():
    with pytest.warns(UserWarning):
        profile = TuningProfile.from_dict({"gate": {"not_a_knob": 1}}, strict=False)
    assert profile.gate.media_issue_penalty == 3.0


def test_unknown_clause_is_rejected():
    with pytest.raises(ProfileError):
        TuningProfile.from_dict({"clauses": {"not_a_clause": True}})


def test_schema_version_is_ignored_on_load():
    payload = TuningProfile.default().to_dict()
    payload["schema_version"] = "tuning-profile/9.9"
    assert TuningProfile.from_dict(payload) == TuningProfile.default()


def test_partial_profile_keeps_other_layers_default():
    profile = TuningProfile.from_dict({"gate": {"media_issue_penalty": 5.0}})
    assert profile.gate.media_issue_penalty == 5.0
    assert profile.gate.media_aspect_penalty == 2.0
    assert profile.perception == PerceptionKnobs()


def test_recrop_config_passthrough(tmp_path):
    profile = TuningProfile.from_dict(
        {"recrop": {"max_ops_per_round": 1, "content_roi_score": 940.0}}
    )
    config = profile.recrop_config()
    assert config.max_ops_per_round == 1
    assert config.content_roi_score == 940.0
    assert config.min_side_px == 16


def test_experiment_profile_is_retired():
    """v2.5：`recrop_tight_boundary` 4 次实证无效，示例档案随之下线。"""
    path = Path("profiles") / "exp_tight_recrop.json"
    assert not path.is_file()
    with pytest.raises(ProfileError):
        TuningProfile.default().with_clause("recrop_tight_boundary", True)


# ── 3. 提示词条款 ───────────────────────────────────────────────────────

def test_clause_block_is_generic_and_opt_in(monkeypatch):
    """条款机制本身要能用；生产条款在 v2.5 已全部下线（只留空底座）。

    这里用一个**测试专用**条款验证机制：登记 id + 文案 → 开启后进提示词，
    关闭时 `default` 的提示词逐字不变。
    """
    from src.tuning import profile as profile_mod

    monkeypatch.setattr(profile_mod, "CLAUSE_IDS", ("test_clause",))
    monkeypatch.setattr(
        profile_mod, "_CLAUSE_TEXTS", {"test_clause": "- 测试条款：只用于机制验证。"}
    )

    default_text = loop._LOOP_RULES.format(
        round=1, w30=90.0, w15=80.0, max_patches=12, profile_clauses=""
    )
    assert "本档案额外约束" not in default_text

    profile = TuningProfile.default().with_clause("test_clause", True)
    enabled = loop._LOOP_RULES.format(
        round=1, w30=90.0, w15=80.0, max_patches=12, profile_clauses=profile.clause_block()
    )
    assert "本档案额外约束" in enabled
    assert "测试条款" in enabled
    # 条款文案不许出现页面名或写死像素
    for banned in ("p5", "p4", "t3", "416", "110"):
        assert banned not in enabled


# ── 4. 五层 CLI 透传 ────────────────────────────────────────────────────

def test_main_parser_accepts_profile():
    from src.main import _build_parser

    args = _build_parser().parse_args(["--image", "x.png", "--profile", "p.json"])
    assert args.profile == "p.json"


def test_hybrid_cli_parser_accepts_profile():
    from src.hybrid.cli import _parser

    args = _parser().parse_args(
        ["--image", "x.png", "--out", "tmp", "--profile", "p.yaml"]
    )
    assert args.profile == "p.yaml"


@pytest.mark.parametrize(
    "target",
    [
        "src.hybrid.cli.run_hybrid",
        "src.hybrid.core.run_once",
        "src.hybrid.core._loop_phase",
        "src.hybrid.loop.run_loop",
        "src.hybrid.loop.score_html",
        "src.hybrid.loop.decide",
        "src.hybrid.core.structure_gate",
        "src.hybrid.core.gate_with_anchors",
        "src.pipeline.auto_router.decide_route",
    ],
)
def test_profile_is_threaded_through_signature(target):
    import importlib
    import inspect

    module_name, _, attr = target.rpartition(".")
    func = getattr(importlib.import_module(module_name), attr)
    params = inspect.signature(func).parameters
    assert "profile" in params
    assert params["profile"].default is None


def test_run_hybrid_from_main_forwards_profile(monkeypatch):
    from src.hybrid import cli

    captured: dict = {}

    def fake_run_hybrid(*args, **kwargs):
        captured.update(kwargs)
        return {"composition": {}, "emit": {}, "total_seconds": 0.0}

    monkeypatch.setattr(cli, "run_hybrid", fake_run_hybrid)
    profile = TuningProfile.default().with_knob("gate", "media_issue_penalty", 4.0)

    class Args:
        hybrid_preset = "refine"
        generate_twice = False
        hybrid_model = ""
        hybrid_base_url = ""
        hybrid_api_key_env = ""
        hybrid_attempts = 0
        hybrid_max_tokens = 0
        hybrid_reasoning_effort = ""
        tier = ""
        hybrid_no_thinking = False
        hybrid_reuse = True
        loop_rounds = 1
        loop_reasoning_effort = ""
        loop_max_tokens = 0
        loop_from_html = ""

    class Config:
        output_dir = "tmp-out"

    monkeypatch.setattr(cli, "_profile_from_args", lambda args: profile)
    code = cli.run_hybrid_from_main(Args(), Config(), tool="figma", images=["x.png"])
    assert code == 0
    assert captured.get("profile") is profile


def test_no_profile_means_none_everywhere(monkeypatch):
    from src.hybrid import cli

    class Args:
        profile = ""

    assert cli._profile_from_args(Args()) is None


# ── 5. 数据集分桶 ───────────────────────────────────────────────────────

def _write_png(path: Path, size=(12, 8), color=(200, 30, 30)) -> Path:
    from PIL import Image

    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", size, color).save(path)
    return path


def test_split_is_deterministic_and_stable():
    import hashlib

    shas = [hashlib.sha256(str(index).encode()).hexdigest() for index in range(200)]
    first = {sha: dataset_mod.split_for(sha) for sha in shas}
    second = {sha: dataset_mod.split_for(sha) for sha in shas}
    assert first == second
    assert set(first.values()) == {"dev", "blind"}
    # 20% 盲测：200 个哈希里应当落在 30~50 之间
    assert 30 <= sum(1 for value in first.values() if value == "blind") <= 50


def test_index_append_never_reshuffles_old_entries(tmp_path):
    source = tmp_path / "pool"
    _write_png(source / "01_admin" / "a.png", color=(10, 10, 200))
    _write_png(source / "02_media" / "b.png", color=(200, 10, 10))

    index = dataset_mod.DatasetIndex.load(tmp_path / "index.json")
    stats = index.sync(source)
    assert stats["added"] == 2
    before = json.loads(json.dumps(index.entries))

    # 新增一批，老条目一个字段都不许变
    _write_png(source / "03_more" / "c.png", color=(10, 200, 10))
    _write_png(source / "03_more" / "d.png", color=(120, 120, 10))
    stats2 = index.sync(source)
    assert stats2["added"] == 2
    assert stats2["kept"] == 2
    for sha, record in before.items():
        assert index.entries[sha] == record

    # 重新加载也不能漂移
    reloaded = dataset_mod.DatasetIndex.load(tmp_path / "index.json")
    assert reloaded.entries == index.entries


def test_index_quarantines_unreadable_file(tmp_path):
    source = tmp_path / "pool"
    source.mkdir(parents=True)
    bad = source / "cat" / "broken.png"
    bad.parent.mkdir(parents=True)
    bad.write_text("not a png", encoding="utf-8")

    index = dataset_mod.DatasetIndex.load(tmp_path / "index.json")
    stats = index.sync(source)
    assert stats["quarantined"] == 1
    assert index.entries == {}


def test_index_dry_run_does_not_write(tmp_path):
    source = tmp_path / "pool"
    _write_png(source / "cat" / "a.png")
    target = tmp_path / "index.json"
    index = dataset_mod.DatasetIndex.load(target)
    index.sync(source, dry_run=True)
    assert not target.exists()


def test_regression_manifest_lists_hard_anchors():
    resolved = dataset_mod.resolve_regression(Path("samples"))
    assert set(resolved) == {"regression-redline", "regression-ood"}
    assert len(resolved["regression-redline"]) == 7
    assert len(resolved["regression-ood"]) == 3


# ── 6. 负反馈加权 ───────────────────────────────────────────────────────

def test_feedback_weights_down_and_up(tmp_path):
    path = tmp_path / "feedback.jsonl"
    path.write_text(
        "\n".join(
            [
                json.dumps({"sha256": "a" * 64, "verdict": "down"}),
                json.dumps({"sha256": "b" * 64, "verdict": "up"}),
                json.dumps({"sha256": "c" * 64, "verdict": "down"}),
                json.dumps({"sha256": "c" * 64, "verdict": "up"}),  # 后一条覆盖
                "不是 json 的坏行",
                json.dumps({"sha256": "d" * 64, "verdict": "weird"}),
            ]
        ),
        encoding="utf-8",
    )
    table = feedback_mod.read_feedback(path)
    assert set(table) == {"a" * 64, "b" * 64, "c" * 64}
    weights = feedback_mod.sample_weights(path=path)
    assert weights["a" * 64] == feedback_mod.DOWN_WEIGHT
    assert weights["b" * 64] == feedback_mod.UP_WEIGHT
    assert weights["c" * 64] == feedback_mod.UP_WEIGHT


def test_feedback_missing_file_is_safe(tmp_path):
    assert feedback_mod.read_feedback(tmp_path / "nope.jsonl") == {}
    assert feedback_mod.sample_weights(path=tmp_path / "nope.jsonl") == {}


def test_weighted_mean_uses_feedback(monkeypatch):
    weights = {"down": 1.5, "up": 0.5}
    mean = objective_mod.weighted_mean([("down", 80.0), ("up", 40.0)], weights=weights)
    assert mean == pytest.approx((80 * 1.5 + 40 * 0.5) / 2.0)


# ── 7. 复合目标防刷分 ───────────────────────────────────────────────────

def test_objective_penalises_w15_collapse():
    honest = objective_mod.PageRecord(w30=92.0, w15=88.0, text_coverage=0.9, anchor_match_rate=0.9)
    painted = objective_mod.PageRecord(w30=93.0, w15=50.0, text_coverage=0.9, anchor_match_rate=0.9)
    assert objective_mod.score(painted) < objective_mod.score(honest)


def test_objective_penalises_fake_icons_and_media():
    clean = objective_mod.PageRecord(w30=90.0, w15=85.0, text_coverage=0.9)
    dirty = objective_mod.PageRecord(
        w30=90.0, w15=85.0, text_coverage=0.9, media_issues=4, crop_issues=3, placeholder_icons=6
    )
    assert objective_mod.score(dirty) < objective_mod.score(clean) - 3.0


def test_objective_penalises_absolute_layout():
    healthy = objective_mod.PageRecord(w30=90.0, w15=85.0, text_coverage=0.9, absolute_ratio=0.05)
    div_ocean = objective_mod.PageRecord(w30=90.0, w15=85.0, text_coverage=0.9, absolute_ratio=0.6)
    assert objective_mod.score(div_ocean) < objective_mod.score(healthy)


def test_record_from_parts_reads_nested_counts():
    gate = {
        "media_issues": {"count": 2},
        "crop_issues": {"count": 3},
        "anchors": {"anchor_match_rate": 0.75, "median_err_px": 30},
        "text_coverage": 0.8,
        "absolute_ratio": 0.1,
    }
    record = objective_mod.PageRecord.from_parts({"within30": 90, "within15": 85}, gate)
    assert record.media_issues == 2
    assert record.crop_issues == 3
    assert record.anchor_match_rate == 0.75


# ── 8. 离线重放 ─────────────────────────────────────────────────────────

def _gate(**overrides):
    base = {
        "ok": True,
        "reasons": [],
        "hard_reasons": [],
        "soft_reasons": [],
        "warnings": [],
        "media_issues": {"count": 0, "kinds": {}, "items": []},
        "crop_issues": {"count": 0, "kinds": {}, "items": []},
        "absolute_ratio": 0.02,
        "text_coverage": 0.9,
        "semantic_widgets": {"button": 2, "input": 1, "table": 0},
        "text_clip": {"px": 0, "samples": []},
        "canvas_overflow": {},
        "nav_missing": [],
        "asset_reuse": [],
        "anchors": {"anchor_match_rate": 0.9, "median_err_px": 10.0, "offscreen_anchors": 0},
        "placeholder_icons": {"count": 0},
    }
    base.update(overrides)
    return base


def _synthetic_page(tmp_path: Path, *, full_gate: bool = True, price: float = 0.0):
    """造一页"R1 两个候选 + Loop 两轮"的产物。"""
    root = tmp_path / ("full" if full_gate else "slim")
    root.mkdir(parents=True, exist_ok=True)
    (root / "assets").mkdir(exist_ok=True)

    def slim(gate):
        if full_gate:
            return gate
        keep = (
            "ok",
            "reasons",
            "warnings",
            "absolute_ratio",
            "text_coverage",
            "canvas_overflow",
            "nav_missing",
            "asset_reuse",
        )
        return {key: gate.get(key) for key in keep}

    r1a = {
        "round": 1,
        "html": str(root / "r11.html"),
        "browser_png": str(root / "r11_browser.png"),
        "metrics": {"within30": 80.0, "within15": 76.0},
        "gate": _gate(text_coverage=0.9),
        "call": {"route": {"role": "medium:r1:deepseek"}},
        "accepted": False,
    }
    r1b = {
        "round": 1,
        "html": str(root / "r12.html"),
        "browser_png": str(root / "r12_browser.png"),
        "metrics": {"within30": 84.0, "within15": 80.0},
        "gate": _gate(text_coverage=0.92),
        "call": {"route": {"role": "medium:r1:deepseek"}},
        "accepted": True,
    }
    baseline_metrics = {"within30": 84.0, "within15": 80.0}
    round1 = {
        "round": 1,
        "html": str(root / "loop_r1_p0.html"),
        "browser_png": str(root / "loop_r1_p0_browser.png"),
        "metrics": {"within30": 84.2 + price, "within15": 80.2},
        "gate": _gate(media_issues={"count": 1, "kinds": {}, "items": []}),
        "roi_gains": {"rois": [{"index": 1, "before": 40.0, "after": 10.0, "gain": 30.0}],
                      "improved": 1, "best_gain": 30.0},
        "text": {"lost": [], "lost_count": 0, "coverage_before": 0.92, "coverage_after": 0.92},
        "text_guard": {"fragments": {"lost": [], "lost_count": 0}, "wrap": {"count": 0}},
        "placeholder": {"confirmed_before": 2, "confirmed_after": 2, "raw": 3},
        "decision": {"accept": True, "reason": "accept", "detail": "局部 ROI 改善 1 块", "deltas": {}},
    }
    round2 = {
        "round": 2,
        "html": str(root / "loop_r2_p0.html"),
        "browser_png": str(root / "loop_r2_p0_browser.png"),
        "metrics": {"within30": 84.4 + price, "within15": 80.3},
        "gate": _gate(),
        "roi_gains": {"rois": [], "improved": 0, "best_gain": 0.0},
        "text": {"lost": [], "lost_count": 0, "coverage_before": 0.92, "coverage_after": 0.92},
        "text_guard": {"fragments": {"lost": [], "lost_count": 0}, "wrap": {"count": 0}},
        "placeholder": {"confirmed_before": 2, "confirmed_after": 1, "raw": 2},
        "decision": {"accept": True, "reason": "accept", "detail": "假图标 2→1", "deltas": {}},
    }
    for entry in (r1a, r1b, round1, round2):
        Path(str(entry["html"])).write_text("<html></html>", encoding="utf-8")
        Path(str(entry["browser_png"])).write_text("", encoding="utf-8")

    report = {
        "composition": {
            "final_html": str(root / "final.html"),
            "winner_round": 2,
            "winner_label": "final",
            "gate_passed": True,
            "rounds": [r1a, r1b, round1, round2],
        },
        "loop_trace": {
            "enabled": True,
            "rounds": [
                {**round1, "gate": slim(round1["gate"])},
                {**round2, "gate": slim(round2["gate"])},
            ],
            "baseline": {
                "metrics": baseline_metrics,
                "composite": 82.4,
                "inline_svg": 0,
                **(
                    {"gate": _gate(), "html": str(root / "r12.html")}
                    if full_gate
                    else {}
                ),
            },
        },
    }
    (root / "hybrid_report.json").write_text(
        json.dumps(report, ensure_ascii=False), encoding="utf-8"
    )
    (root / "grounding_pack.json").write_text(
        json.dumps(
            {
                "assets": [
                    {"path": "assets/icon_1.png", "kind": "icon", "width": 40, "height": 40},
                ],
                "canvas": {"width": 100, "height": 100},
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    return root


def test_replay_pick_best_matches_recorded_winner(tmp_path):
    root = _synthetic_page(tmp_path)
    page = replay_mod.load_page(root)
    assert page is not None
    picked = replay_mod.replay_pick_best(page)
    assert picked["winner"] == "r12"
    assert picked["match"] is True
    # 不同权重会改变排序：把 w15 权重压到 0，r12 仍然更强（w30 更高）
    heavy_w30 = TuningProfile.default().with_knob("gate", "composite_w30", 0.95)
    heavy_w30 = heavy_w30.with_knob("gate", "composite_w15", 0.05)
    picked2 = replay_mod.replay_pick_best(page, heavy_w30)
    assert picked2["winner"] == "r12"


def test_replay_loop_full_gate_is_lossless(tmp_path):
    root = _synthetic_page(tmp_path, full_gate=True)
    page = replay_mod.load_page(root)
    report, details = replay_mod.replay_loop(page)
    assert report.loop_total == 2
    assert report.loop_degraded == 0
    assert report.coverage == 1.0
    assert report.loop_matched == report.loop_total
    assert all(row["degraded"] is False for row in details)


def test_replay_loop_degrades_gracefully_on_slim_gate(tmp_path):
    root = _synthetic_page(tmp_path, full_gate=False)
    page = replay_mod.load_page(root)
    report, details = replay_mod.replay_loop(page)
    assert report.loop_total == 2
    assert report.loop_full == 0
    assert report.coverage == 0.0
    # 降级也必须是"标注清楚"，不是"假装成功"
    assert report.missing_fields
    assert any("assumed" in item for item in report.missing_fields)


def test_replay_directory_reports_objective(tmp_path):
    root = _synthetic_page(tmp_path)
    result = replay_mod.replay_directory(root)
    assert result is not None
    assert result["replay"]["r1"]["total"] == 2
    assert result["objective"]["score"] > 0


def test_simulation_follows_replayed_decisions(tmp_path):
    root = _synthetic_page(tmp_path)
    page = replay_mod.load_page(root)
    sim = search_mod.simulate(page, TuningProfile.default())
    assert sim.rounds == 2
    assert sim.accepted_rounds == 2
    assert sim.changed_decisions == 0


# ── 9. 有界寻优与回归硬拦截 ─────────────────────────────────────────────

def test_apply_values_clamps_and_normalises_couplings():
    profile = TuningProfile.default()
    out = search_mod.apply_values(
        profile,
        {"gate.composite_w30": 0.9, "gate.composite_w15": 0.9},
    )
    assert out.gate.composite_w30 + out.gate.composite_w15 == pytest.approx(1.0)

    clamped = search_mod.apply_values(profile, {"loop.accept_gain": 99.0})
    low, high = search_mod.BOUNDS["loop.accept_gain"]
    assert low <= clamped.loop.accept_gain <= high

    drift = search_mod.apply_values(
        profile,
        {"gate.layout_drift_penalty": 8.0, "gate.layout_drift_penalty_max": 2.0},
    )
    assert drift.gate.layout_drift_penalty_max >= drift.gate.layout_drift_penalty


def test_searchable_keys_excludes_non_replayable_layers():
    keys = search_mod.searchable_keys(TuningProfile.default())
    assert keys
    assert all(key.split(".", 1)[0] in search_mod.REPLAYABLE_LAYERS for key in keys)
    assert not any(key.startswith("router.") for key in keys)
    assert not any(key.startswith("perception.") for key in keys)


def test_coordinate_descent_respects_regression_guard(monkeypatch):
    """Dev 涨分但 Regression 掉分超过容忍度的候选必须被丢弃。"""
    dev_pages = [object()]
    reg_pages = [object()]

    def fake_evaluate(pages, profile=None, **kwargs):
        gain = float(profile.loop.accept_gain) if profile is not None else search_mod.BOUNDS[
            "loop.accept_gain"
        ][0]
        if pages is reg_pages:
            return {"score": 100.0 - gain * 200.0, "pages": [], "count": 1}
        return {"score": 50.0 + gain * 200.0, "pages": [], "count": 1}

    monkeypatch.setattr(search_mod, "evaluate", fake_evaluate)
    monkeypatch.setattr(search_mod, "replay_mod", search_mod.replay_mod)

    outcome = search_mod.coordinate_descent(
        TuningProfile.default(),
        dev_pages,
        reg_pages,
        layers=["loop"],
        rounds=1,
        restarts=0,
    )
    # dev 最优会让 accept_gain 尽量大，但那样 regression 早跌破容忍度 →
    # 要么拦截计数 > 0，要么最终档案没有把 accept_gain 顶到上界
    upper = search_mod.BOUNDS["loop.accept_gain"][1]
    assert outcome.guard_rejections > 0 or outcome.best_profile.loop.accept_gain < upper


def test_search_outcome_serialises_candidate_profile():
    outcome = search_mod.SearchOutcome(
        best_profile=TuningProfile.default(),
        best_score=70.0,
        baseline_score=69.0,
    )
    payload = outcome.as_dict()
    assert payload["best_profile"]["tag" if "tag" in payload["best_profile"] else "gate"]
    assert payload["delta"] == 1.0


# ── 10. 默认等价（不重跑感知，只验旋钮解析路径）────────────────────────

def test_none_and_default_profile_resolve_identically():
    from src.hybrid import core as core_mod

    assert core_mod._perc_knobs(None) == core_mod._perc_knobs(TuningProfile.default())
    assert core_mod._gate_knobs(None) == core_mod._gate_knobs(TuningProfile.default())


def test_composite_score_is_unchanged_by_default_profile():
    metrics = {"within30": 90.0, "within15": 80.0}
    assert loop.composite_score(metrics) == loop.composite_score(metrics, TuningProfile.default())


def test_profile_override_actually_changes_composite():
    metrics = {"within30": 90.0, "within15": 80.0}
    heavy = TuningProfile.default().with_knob("gate", "composite_w30", 1.0)
    heavy = heavy.with_knob("gate", "composite_w15", 0.0)
    assert loop.composite_score(metrics, heavy) == 90.0


# ── 11. 条款真的进了 Loop 提示词 ────────────────────────────────────────

def test_build_loop_messages_injects_clause_only_when_enabled(tmp_path, monkeypatch):
    """`profile` 一路传到 `build_loop_messages`，条款才会出现在提示词里。"""
    focus = {
        "count": 1,
        "rois": [{"index": 1, "box": [10, 10, 40, 20], "reason": "gate", "score": 900.0,
                  "mean_diff": 5.0, "pair": None}],
        "placeholder": {"items": [], "confirmed": 0, "raw": 0, "ignored": 0},
        "media": {"count": 0, "items": []},
        "overview": str(tmp_path / "overview.png"),
        "seconds": 0.0,
    }
    best = {"metrics": {"within30": 80.0, "within15": 76.0}, "gate": {}, "inline_svg": 0}
    base = loop.build_loop_messages(
        round_index=1, pack={"assets": []}, focus=focus, best=best, history=[]
    )
    base_text = "".join(
        str(part.get("text") or "") for part in base if isinstance(part.get("content"), str)
    )
    assert "本档案额外约束" not in json.dumps(base, ensure_ascii=False)

    from src.tuning import profile as profile_mod

    monkeypatch.setattr(profile_mod, "CLAUSE_IDS", ("test_clause",))
    monkeypatch.setattr(
        profile_mod, "_CLAUSE_TEXTS", {"test_clause": "- 测试条款：只用于机制验证。"}
    )
    profile = TuningProfile.default().with_clause("test_clause", True)
    with_clause = loop.build_loop_messages(
        round_index=1, pack={"assets": []}, focus=focus, best=best, history=[], profile=profile
    )
    flattened = json.dumps(with_clause, ensure_ascii=False)
    assert "本档案额外约束" in flattened
    assert "测试条款" in flattened
