# -*- coding: utf-8 -*-
"""自主视觉闭环（`src/hybrid/loop.py`）的确定性单测。

覆盖四块：
1. ROI 提取（像素热点 / 门禁故障区 / 焦点包拼装）
2. Patch 严格匹配与拒收（0 次 / 多次 / 重复 CSS / 无单位修复）
3. 单调验收与回滚（硬门禁退化 / 控件变少 / 消告警 / 净提升）
4. 编排（早停、无 ROI、模型报错、CLI 预设接线）
"""

from __future__ import annotations

import json
from pathlib import Path

import numpy as np
import pytest

from src.hybrid import core, loop


# ── 造图工具 ────────────────────────────────────────────────────────────────


def _write(path: Path, array) -> Path:
    import cv2

    path.parent.mkdir(parents=True, exist_ok=True)
    cv2.imwrite(str(path), array)
    return path


def _blank(width: int = 320, height: int = 240):
    return np.full((height, width, 3), 255, np.uint8)


def _with_block(box=(100, 120, 60, 40), colour=(0, 0, 0)):
    image = _blank()
    x, y, w, h = box
    image[y : y + h, x : x + w] = colour
    return image


# ── 1. ROI ─────────────────────────────────────────────────────────────────


def test_diff_rois_locates_the_changed_block(tmp_path: Path) -> None:
    ref = _write(tmp_path / "ref.png", _with_block())
    cur = _write(tmp_path / "cur.png", _blank())  # 黑块消失
    rois = loop.diff_rois(ref, cur, (320, 240), limit=3)
    assert rois
    box = rois[0]["box"]
    # 上下文外扩 32px 后仍然应该盖住原来的方块
    assert box[0] <= 100 and box[1] <= 120
    assert box[0] + box[2] >= 160 and box[1] + box[3] >= 160
    assert rois[0]["reason"] == "pixel-diff"


def test_diff_rois_returns_nothing_for_identical_images(tmp_path: Path) -> None:
    ref = _write(tmp_path / "ref.png", _with_block())
    cur = _write(tmp_path / "cur.png", _with_block())
    assert loop.diff_rois(ref, cur, (320, 240)) == []


def test_gate_rois_prioritises_asset_reuse_and_nav() -> None:
    gate = {
        "asset_reuse": [
            {
                "src": "assets/crop_1.png",
                "count": 18,
                "boxes": [[10, 10, 24, 24], [60, 10, 24, 24], [110, 10, 24, 24]],
            }
        ],
        "label_overlaps": [{"text": "以auto用户身份执行", "ratio": 0.62, "box": [300, 200, 160, 40]}],
        "canvas_overflow": {"bottom_clipped": 3},
        "nav_missing": ["PC端"],
        "nav_sidebar": {"expected": 4, "actual": 3},
    }
    rois = loop.gate_rois(gate, (1280, 800))
    reasons = [item["reason"] for item in rois]
    assert any(r.startswith("asset-reuse x18") for r in reasons)
    assert any("label-overlap" in r for r in reasons)
    assert any("canvas-overflow" in r for r in reasons)
    assert any("nav-missing" in r for r in reasons)
    # 门禁 ROI 的分数必须高于像素热点（先占坑）
    assert all(float(item["score"]) >= 800 for item in rois)


def test_build_focus_pack_writes_one_to_one_pairs_and_overview(tmp_path: Path) -> None:
    ref = _write(tmp_path / "ref.png", _with_block())
    cur = _write(
        tmp_path / "cur.png",
        _with_block(box=(100, 120, 60, 40), colour=(40, 40, 40)),  # 颜色不同
    )
    focus = loop.build_focus_pack(ref, cur, (320, 240), {}, tmp_path, round_index=1)
    assert focus["count"] >= 1
    roi = focus["rois"][0]
    assert Path(roi["pair"]).is_file()
    assert Path(focus["overview"]).is_file()
    import cv2

    pair = cv2.imread(str(roi["pair"]))
    # 1:1 不缩放：宽度 = 2*ROI宽 + 间隙
    assert pair.shape[1] == roi["box"][2] * 2 + 6


def test_build_focus_pack_caps_roi_count(tmp_path: Path) -> None:
    ref = _blank(600, 400)
    cur = _blank(600, 400)
    # 撒 6 个互不相邻的方块 → 只保留 Top-K
    for index in range(6):
        x = 20 + index * 90
        ref[40:80, x : x + 50] = (0, 0, 0)
        cur[40:80, x : x + 50] = (255, 255, 255)
    ref_p = _write(tmp_path / "ref.png", ref)
    cur_p = _write(tmp_path / "cur.png", cur)
    focus = loop.build_focus_pack(ref_p, cur_p, (600, 400), {}, tmp_path, round_index=1)
    assert 1 <= focus["count"] <= loop.ROI_TOP_K


# ── 2. Patch 协议 ──────────────────────────────────────────────────────────


def test_apply_patches_requires_exactly_one_match() -> None:
    html = "<div class='a'>X</div><div class='a'>Y</div><p>唯一</p>"
    result = loop.apply_patches(
        html,
        [
            {"op": "replace_html", "find": "唯一", "replace": "唯一!!"},
            {"op": "replace_html", "find": "class='a'", "replace": "class='b'"},  # 命中 2 次
            {"op": "replace_html", "find": "不存在", "replace": "x"},
            {"op": "replace_html", "find": "", "replace": "x"},
        ],
    )
    assert "唯一!!" in result["html"]
    assert "class='a'>X" in result["html"]  # 多次命中不替换
    assert len(result["applied"]) == 1
    reasons = [item["reason"] for item in result["rejected"]]
    assert "find-multi-2" in reasons
    assert "find-0" in reasons
    assert "empty-find" in reasons


def test_apply_patches_appends_css_once_and_dedupes() -> None:
    html = "<html><head><style>.a{color:red}</style></head><body>x</body></html>"
    first = loop.apply_patches(html, [{"op": "append_css", "css": ".b{color:blue}"}])
    assert ".b{color:blue}" in first["html"]
    assert first["html"].index(".b{color:blue}") < first["html"].index("</style>")
    second = loop.apply_patches(first["html"], [{"op": "append_css", "css": ".b{color:blue}"}])
    assert second["applied"] == []
    assert second["rejected"][0]["reason"] == "duplicate-css"


def test_apply_patches_repairs_units_in_the_new_fragment_only() -> None:
    html = (
        "<html><head><style>h1{line-height:1.1}</style></head>"
        "<body><div style='left:424;top:133'>x</div></body></html>"
    )
    result = loop.apply_patches(
        html,
        [
            {
                "op": "replace_html",
                "find": "<div style='left:424;top:133'>x</div>",
                "replace": "<div style='left:12;top:8'>y</div>",
            }
        ],
    )
    assert "left:12px" in result["html"] and "top:8px" in result["html"]
    # 合法的单位无关行高不能被补成 px（v1.3 修过的坑）
    assert "line-height:1.1}" in result["html"]
    assert result["unit_fixes"] == 2


def test_parse_patches_accepts_fenced_json_and_reports_diagnosis() -> None:
    raw = """先看 ROI #1：
```json
{"diagnosis": [{"roi": 1, "issue": "空方框"}],
 "patches": [{"op": "append_css", "css": ".x{color:red}"}]}
```"""
    ops, error = loop.parse_patches(raw)
    assert error == ""
    assert ops == [{"op": "append_css", "css": ".x{color:red}"}]
    assert loop.parse_diagnosis(raw)


def test_parse_patches_rejects_broken_output() -> None:
    assert loop.parse_patches("") == ([], "empty-output")
    assert loop.parse_patches("只有人话，没有 JSON")[1] == "no-json"
    assert loop.parse_patches('{"patches": "not-a-list"}')[1] == "patches-not-list"
    ops, error = loop.parse_patches('{"patches": [{"op": "delete_everything"}]}')
    assert error == ""
    assert ops[0]["_invalid"] == "unsupported-op"


def test_parse_patches_caps_patch_count() -> None:
    ops = [{"op": "append_css", "css": ".c%d{color:red}" % i} for i in range(12)]
    parsed, error = loop.parse_patches(json.dumps({"patches": ops}))
    assert error == ""
    assert len(parsed) == loop.LOOP_MAX_PATCHES


# ── 3. 单调验收 ────────────────────────────────────────────────────────────


def _entry(within30: float, within15: float, **gate) -> dict:
    base_gate = {
        "ok": True,
        "reasons": [],
        "warnings": [],
        "absolute_ratio": 0.02,
        "text_coverage": 0.9,
        "semantic_widgets": {"button": 2, "input": 1, "table": 0, "total": 3},
        "canvas_overflow": {},
        "nav_missing": [],
        "asset_reuse": [],
    }
    base_gate.update(gate)
    return {
        "metrics": {"within30": within30, "within15": within15, "mean": 5.0},
        "gate": base_gate,
        "html": "x.html",
        "browser_png": "x.png",
    }


def test_decide_accepts_net_gain() -> None:
    best = _entry(90.0, 88.0)
    cand = _entry(91.0, 89.0)
    decision = loop.decide(best, cand)
    assert decision["accept"] is True
    assert decision["reason"] == "accept"
    assert decision["deltas"]["composite"] > 0


def test_decide_rolls_back_on_new_hard_gate_failure() -> None:
    best = _entry(90.0, 88.0)
    cand = _entry(95.0, 93.0, ok=False, reasons=["absolute-ratio"], absolute_ratio=0.31)
    decision = loop.decide(best, cand)
    assert decision["accept"] is False
    assert "绝对定位" in decision["detail"] or "门禁" in decision["detail"]


def test_decide_rolls_back_when_coverage_drops_sharply() -> None:
    best = _entry(90.0, 88.0)
    cand = _entry(95.0, 93.0, text_coverage=0.80)
    decision = loop.decide(best, cand)
    assert decision["accept"] is False
    assert "覆盖率骤降" in decision["detail"]


def test_decide_rolls_back_when_semantic_widgets_disappear() -> None:
    best = _entry(90.0, 88.0)
    cand = _entry(95.0, 93.0, semantic_widgets={"button": 0, "input": 1, "table": 0, "total": 1})
    decision = loop.decide(best, cand)
    assert decision["accept"] is False
    assert "语义控件变少" in decision["detail"]


def test_decide_accepts_when_a_real_warning_is_cleared() -> None:
    best = _entry(
        90.0,
        88.0,
        warnings=["asset-reuse"],
        asset_reuse=[{"src": "assets/crop_1.png", "count": 18, "boxes": []}],
    )
    cand = _entry(89.8, 87.9)  # 分数微降 0.2，但在允许范围内
    decision = loop.decide(best, cand)
    assert decision["accept"] is True
    assert "asset-reuse" in decision["detail"]


def test_decide_rolls_back_on_tiny_gain() -> None:
    best = _entry(90.0, 88.0)
    cand = _entry(90.02, 88.01)
    decision = loop.decide(best, cand)
    assert decision["accept"] is False
    assert "无净提升" in decision["detail"]


def test_decide_rolls_back_when_render_was_skipped() -> None:
    best = _entry(90.0, 88.0)
    cand = _entry(0.0, 0.0)
    cand["skipped_render"] = True
    assert loop.decide(best, cand)["accept"] is False


def test_composite_score_weights() -> None:
    assert loop.composite_score({"within30": 100, "within15": 100}) == 100.0
    assert loop.composite_score({"within30": 90, "within15": 80}) == 86.0


# ── 4. 编排 / 早停 ─────────────────────────────────────────────────────────


def _pack(tmp_path: Path) -> dict:
    return {
        "canvas": {"width": 320, "height": 240, "background": "#ffffff"},
        "macro_layout": {},
        "content_outline": [],
        "assets": [],
        "row_bands": [],
        "block_hints": {},
    }


def _prepared(tmp_path: Path, monkeypatch) -> tuple[Path, dict]:
    out_dir = tmp_path / "run"
    out_dir.mkdir(parents=True, exist_ok=True)
    ref = _write(out_dir / "marketplace.png", _with_block())
    base_html = out_dir / "r1a1.html"
    base_html.write_text("<html><body><div>x</div></body></html>", encoding="utf-8")
    base_png = _write(out_dir / "r1a1_browser.png", _blank())
    # score_pair 用 ref 的拷贝名（ref_path_for 会按已知图片扩展名找）
    monkeypatch.setattr(loop.core, "ref_path_for", lambda _out: ref)
    baseline = _entry(90.0, 88.0)
    baseline.update(
        {
            "html": str(base_html),
            "browser_png": str(base_png),
            "inline_svg": 0,
        }
    )
    return out_dir, baseline


def test_run_loop_early_stops_after_two_rejections(tmp_path: Path, monkeypatch) -> None:
    out_dir, baseline = _prepared(tmp_path, monkeypatch)
    calls = {"n": 0}

    def fake_call_vision(messages, cfg, **kwargs):
        calls["n"] += 1
        # 命中 0 次的 patch → 必然被拒
        return '{"patches": [{"op": "replace_html", "find": "不存在", "replace": "x"}]}', {}, {
            "finish_reason": "stop"
        }

    monkeypatch.setattr(loop.core, "call_vision", fake_call_vision)
    result = loop.run_loop(
        baseline=baseline,
        pack=_pack(out_dir),
        out_dir=out_dir,
        width=320,
        height=240,
        cfg=object(),
        rounds=3,
    )
    assert result["stop_reason"] == "no-progress"
    assert len(result["rounds"]) == 2 == calls["n"]
    assert result["accepted_rounds"] == 0
    assert all(item["decision"]["accept"] is False for item in result["rounds"])


def test_run_loop_stops_when_there_is_no_roi(tmp_path: Path, monkeypatch) -> None:
    out_dir, baseline = _prepared(tmp_path, monkeypatch)
    # 渲染图与 ref 完全一致 → 没有像素热点，也没有门禁故障区
    same = _write(out_dir / "same.png", _with_block())
    baseline["browser_png"] = str(same)

    def boom(*args, **kwargs):  # 不该被调用
        raise AssertionError("没有 ROI 时不应该请求模型")

    monkeypatch.setattr(loop.core, "call_vision", boom)
    result = loop.run_loop(
        baseline=baseline,
        pack=_pack(out_dir),
        out_dir=out_dir,
        width=320,
        height=240,
        cfg=object(),
        rounds=3,
    )
    assert result["stop_reason"] == "no-roi"
    assert result["rounds"][0]["skipped"] == "no-roi"


def test_run_loop_accepts_a_patch_that_improves_the_score(tmp_path: Path, monkeypatch) -> None:
    out_dir, baseline = _prepared(tmp_path, monkeypatch)

    def fake_call_vision(messages, cfg, **kwargs):
        return (
            '{"patches": [{"op": "replace_html", "find": "<div>x</div>",'
            ' "replace": "<div>y</div>"}]}',
            {},
            {"finish_reason": "stop"},
        )

    monkeypatch.setattr(loop.core, "call_vision", fake_call_vision)
    scores = {"n": 0}

    def fake_score_html(html, **kwargs):
        scores["n"] += 1
        entry = _entry(92.0, 90.0) if scores["n"] == 1 else _entry(92.0, 90.0)
        entry["skipped_render"] = False
        return entry

    monkeypatch.setattr(loop, "score_html", fake_score_html)
    result = loop.run_loop(
        baseline=baseline,
        pack=_pack(out_dir),
        out_dir=out_dir,
        width=320,
        height=240,
        cfg=object(),
        rounds=1,
    )
    assert result["accepted_rounds"] == 1
    assert result["final"]["metrics"]["within30"] == 92.0
    assert Path(result["final_html"]).is_file()


# ── 5. asset-reuse 诊断（真跑一次 DOM_JS）──────────────────────────────────


def test_structure_js_reports_repeated_assets(tmp_path: Path) -> None:
    pytest.importorskip("playwright")
    from playwright.sync_api import sync_playwright

    from src.hybrid.core import STRUCTURE_JS

    html = """<!doctype html><body style="margin:0">
      <img src="assets/crop_1.png" style="width:24px;height:24px">
      <img src="assets/crop_1.png" style="width:24px;height:24px">
      <img src="assets/crop_1.png" style="width:24px;height:24px">
      <img src="assets/crop_2.png" style="width:24px;height:24px">
      <img src="assets/crop_3.png" style="width:24px;height:24px;display:none">
      <img src="assets/crop_3.png" style="width:24px;height:24px;display:none">
    </body>"""
    path = tmp_path / "reuse.html"
    path.write_text(html, encoding="utf-8")
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True)
        try:
            page = browser.new_page(viewport={"width": 400, "height": 200})
            page.goto(path.resolve().as_uri(), wait_until="domcontentloaded")
            structure = page.evaluate(STRUCTURE_JS, {"canvas_height": 200})
        finally:
            browser.close()

    reuse = {row["src"]: row for row in structure["asset_reuse"]}
    assert reuse["assets/crop_1.png"]["count"] == 3
    assert len(reuse["assets/crop_1.png"]["boxes"]) == 3
    assert "assets/crop_2.png" not in reuse  # 只用一次不算
    assert "assets/crop_3.png" not in reuse  # display:none 不计入可见 DOM


def test_structure_gate_flags_asset_reuse_as_soft_warning() -> None:
    structure = {
        "absolute_ratio": 0.0,
        "widgets": {"button": 1},
        "content_width": 100,
        "content_height": 100,
        "asset_reuse": [
            {"src": "assets/crop_1.png", "count": 18, "boxes": [[0, 0, 24, 24]]}
        ],
    }
    gate = core.structure_gate(structure, 0.95, {"width": 100, "height": 100}, nav_expected={})
    # 软告警：不影响 ok，但必须出现且带位置
    assert gate["ok"] is True
    assert "asset-reuse" in gate["warnings"]
    assert gate["asset_reuse"][0]["count"] == 18
    assert gate["asset_reuse"][0]["boxes"][0] == [0, 0, 24, 24]


# ── 6. CLI 接线 ────────────────────────────────────────────────────────────


def test_refine_preset_turns_on_four_loop_rounds() -> None:
    from src.hybrid.cli import resolve_options

    options = resolve_options("refine")
    assert options["loop_rounds"] == 4
    assert options["attempts"] == 3  # R1 仍用 fast 的便宜档
    assert options["disable_thinking"] is True
    # 显式 0 能关掉预设带来的闭环
    assert resolve_options("refine", loop_rounds=0)["loop_rounds"] == 0
    # fast 默认不开闭环（不破坏旧基准）
    assert resolve_options("fast")["loop_rounds"] == 0


def test_main_parser_wires_loop_flags() -> None:
    from src.main import _build_parser

    args = _build_parser().parse_args(
        [
            "--image",
            "x.png",
            "--route",
            "hybrid",
            "--hybrid-preset",
            "refine",
            "--loop-rounds",
            "2",
            "--loop-reasoning-effort",
            "high",
            "--loop-max-tokens",
            "8000",
            "--loop-from-html",
            "r1.html",
        ]
    )
    assert args.hybrid_preset == "refine"
    assert args.loop_rounds == 2
    assert args.loop_reasoning_effort == "high"
    assert args.loop_max_tokens == 8000
    assert args.loop_from_html == "r1.html"


def test_split_wide_box_keeps_pairs_one_to_one() -> None:
    parts = loop.split_wide_box([100, 50, 1700, 200])
    assert len(parts) == 3
    assert all(part[2] <= loop.ROI_PAIR_MAX_WIDTH for part in parts)
    assert parts[0][0] == 100
    assert parts[-1][0] + parts[-1][2] == 1800  # 覆盖到原框右缘
    assert loop.split_wide_box([0, 0, 300, 120]) == [[0, 0, 300, 120]]


def test_reuse_total_counts_extra_copies() -> None:
    gate = {"asset_reuse": [{"src": "a", "count": 18}, {"src": "b", "count": 3}]}
    # 18 次 = 17 次多余，3 次 = 2 次多余
    assert loop.reuse_total(gate) == 19
    assert loop.reuse_total({}) == 0


def test_decide_accepts_partial_reuse_reduction() -> None:
    """每轮最多 6 条 patch，18→12 是好进展，不能因为没归零就回滚。"""
    best = _entry(
        86.51,
        81.24,
        warnings=["asset-reuse"],
        asset_reuse=[{"src": "assets/crop_6.png", "count": 18, "boxes": []}],
    )
    cand = _entry(
        86.51,
        81.25,
        warnings=["asset-reuse"],
        asset_reuse=[{"src": "assets/crop_6.png", "count": 12, "boxes": []}],
    )
    decision = loop.decide(best, cand)
    assert decision["accept"] is True
    assert "素材复用 17→11" in decision["detail"]


def test_decide_rejects_reuse_reduction_when_score_crashes() -> None:
    best = _entry(
        86.51,
        81.24,
        warnings=["asset-reuse"],
        asset_reuse=[{"src": "assets/crop_6.png", "count": 18, "boxes": []}],
    )
    cand = _entry(
        84.0,
        79.0,
        warnings=["asset-reuse"],
        asset_reuse=[{"src": "assets/crop_6.png", "count": 12, "boxes": []}],
    )
    assert loop.decide(best, cand)["accept"] is False


def test_parse_patches_tolerates_trailing_commas() -> None:
    ops, error = loop.parse_patches('{"patches": [{"op": "append_css", "css": ".a{color:red}"},]}')
    assert error == ""
    assert ops[0]["op"] == "append_css"


# ── 7. v2：思考开关 / 局部 ROI 准入 / 失败 ROI 降权 / 背景图复用 ────────────


def test_thinking_enabled_restores_the_global_switch() -> None:
    """闭环不能被 R1 的 fast 档连坐：临时关掉 disable_thinking，用完必须还原。"""
    previous = core.LLM_OPTIONS.get("disable_thinking")
    core.LLM_OPTIONS["disable_thinking"] = True
    try:
        with loop.thinking_enabled(True):
            assert core.LLM_OPTIONS["disable_thinking"] is False
        assert core.LLM_OPTIONS["disable_thinking"] is True
        # effort=none 时不碰开关
        with loop.thinking_enabled(False):
            assert core.LLM_OPTIONS["disable_thinking"] is True
    finally:
        core.LLM_OPTIONS["disable_thinking"] = previous


def test_measure_roi_gains_detects_local_improvement(tmp_path: Path) -> None:
    ref = _write(tmp_path / "ref.png", _with_block())
    before = _write(tmp_path / "before.png", _blank())  # 黑块完全缺失
    after = _write(
        tmp_path / "after.png", _with_block(box=(100, 120, 60, 40), colour=(20, 20, 20))
    )  # 补回来一大半
    box = [100, 120, 60, 40]
    rois = [
        {
            "index": 1,
            "box": box,
            "reason": "pixel-diff",
            # 生产里这个值是打补丁前那张渲染图上量的，这里按真实口径取
            "mean_diff": loop._roi_mean_diff(ref, before, box),
        }
    ]
    gains = loop.measure_roi_gains(ref, after, rois)
    assert gains["improved"] == 1
    assert gains["best_gain"] >= loop.ROI_ACCEPT_DIFF_GAIN

    # 拿 before 当"新渲染"时不应该有任何改善
    flat = loop.measure_roi_gains(ref, before, rois)
    assert flat["improved"] == 0
    assert flat["best_gain"] <= 0


def test_decide_accepts_pure_local_gain_on_a_huge_canvas() -> None:
    """大画布微修：全局 +0.00，但 ROI 里明确变好 → 采纳。"""
    best = _entry(85.03, 78.74)
    cand = _entry(85.03, 78.74)  # 全局一模一样
    gains = {
        "rois": [{"index": 1, "reason": "pixel-diff", "before": 40.0, "after": 33.0, "gain": 7.0}],
        "improved": 1,
        "best_gain": 7.0,
    }
    decision = loop.decide(best, cand, roi_gains=gains)
    assert decision["accept"] is True
    assert "局部 ROI 改善" in decision["detail"]


def test_decide_local_gain_still_respects_global_floor() -> None:
    best = _entry(85.03, 78.74)
    cand = _entry(84.5, 78.2)  # 全局倒退 0.53 > 0.05 底线
    gains = {"improved": 2, "best_gain": 9.0, "rois": []}
    assert loop.decide(best, cand, roi_gains=gains)["accept"] is False


def test_decide_local_gain_still_obeys_hard_gates() -> None:
    best = _entry(85.03, 78.74)
    cand = _entry(85.03, 78.74, ok=False, reasons=["absolute-ratio"], absolute_ratio=0.4)
    gains = {"improved": 3, "best_gain": 12.0, "rois": []}
    assert loop.decide(best, cand, roi_gains=gains)["accept"] is False


def test_build_focus_pack_lets_failed_gate_roi_step_aside(tmp_path: Path) -> None:
    """canvв-overflow 连续撞墙 → 下一轮让位给像素热点区。"""
    ref = _write(tmp_path / "ref.png", _with_block())
    cur = _write(tmp_path / "cur.png", _blank())
    gate = {
        "canvas_overflow": {"bottom_clipped": 4},
        "asset_reuse": [
            {"src": "assets/crop_1.png", "count": 9, "boxes": [[10, 10, 24, 24]]}
        ],
    }
    normal = loop.build_focus_pack(ref, cur, (320, 240), gate, tmp_path, round_index=1)
    cooled = loop.build_focus_pack(
        ref, cur, (320, 240), gate, tmp_path, round_index=2, deprioritise={"canvas-overflow"}
    )
    assert any("canvas-overflow" in (r["reason"] or "") for r in normal["rois"])
    assert not any("canvas-overflow" in (r["reason"] or "") for r in cooled["rois"])
    # 被让位的区域要留痕，提示词里会用到
    assert any("canvas-overflow" in (c["reason"] or "") for c in cooled["cooled"])
    # 让位之后仍然要有 ROI（asset-reuse 还在）
    assert cooled["count"] >= 1


def test_build_focus_pack_falls_back_when_everything_is_cooled(tmp_path: Path) -> None:
    ref = _write(tmp_path / "ref.png", _with_block())
    cur = _write(tmp_path / "cur.png", _with_block())  # 像素完全一致
    gate = {"canvas_overflow": {"bottom_clipped": 4}}
    focus = loop.build_focus_pack(
        ref, cur, (320, 240), gate, tmp_path, round_index=1, deprioritise={"canvas-overflow"}
    )
    # 全被让位时必须回退，不能空手去问模型
    assert focus["count"] >= 1
    assert focus["rois"][0]["reason"].startswith("canvas-overflow")


def test_structure_js_counts_background_image_reuse(tmp_path: Path) -> None:
    pytest.importorskip("playwright")
    from playwright.sync_api import sync_playwright

    from src.hybrid.core import STRUCTURE_JS

    html = """<!doctype html><body style="margin:0">
      <div style="width:24px;height:24px;background-image:url('assets/bg_1.png')"></div>
      <div style="width:24px;height:24px;background-image:url('assets/bg_1.png')"></div>
      <img src="assets/bg_1.png" style="width:24px;height:24px">
      <div style="width:24px;height:24px;background-image:url('assets/bg_2.png')"></div>
    </body>"""
    path = tmp_path / "bg.html"
    path.write_text(html, encoding="utf-8")
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True)
        try:
            page = browser.new_page(viewport={"width": 400, "height": 200})
            page.goto(path.resolve().as_uri(), wait_until="domcontentloaded")
            structure = page.evaluate(STRUCTURE_JS, {"canvas_height": 200})
        finally:
            browser.close()

    reuse = {row["src"]: row for row in structure["asset_reuse"]}
    # 2 个背景图 + 1 个 img = 同一素材 3 次
    assert reuse["assets/bg_1.png"]["count"] == 3
    assert "assets/bg_2.png" not in reuse


def test_decide_accepts_gain_exactly_at_the_threshold() -> None:
    """+0.05 就是净提升的边界，不能被 `>` 判成噪声（ERP 实测踩过）。"""
    best = _entry(90.17, 87.87)
    cand = _entry(90.22, 87.92)
    assert loop.decide(best, cand)["accept"] is True


# ── 8. v1.4：文案零退化 + 文本挤压护栏 ──────────────────────────────────────


def _pack_with_texts(*texts: str) -> dict:
    return {
        "canvas": {"width": 320, "height": 240},
        "macro_layout": {},
        "content_outline": [{"section": "正文", "role": "paragraph", "items": list(texts)}],
        "assets": [],
    }


def test_text_delta_reports_lost_readable_text() -> None:
    pack = _pack_with_texts("安全提醒", "Welcome to Figma for Education", "收件箱")
    best = "<div>安全提醒</div><div>Welcome to Figma for Education</div><div>收件箱</div>"
    cand = "<div>收件箱</div>"  # 两条标题被删
    delta = loop.text_delta(best, cand, pack)
    assert delta["lost_count"] == 2
    assert "安全提醒" in delta["lost"]
    assert delta["coverage_before"] > delta["coverage_after"]


def test_text_delta_ignores_symbol_glyphs() -> None:
    pack = _pack_with_texts("▣", "收件箱")
    delta = loop.text_delta("<div>▣ 收件箱</div>", "<div>收件箱</div>", pack)
    # 符号字形换成 inline svg 不算丢字
    assert delta["lost_count"] == 0


def test_decide_rolls_back_when_a_hit_text_disappears() -> None:
    best = _entry(85.03, 78.74)
    cand = _entry(86.00, 79.50)  # 分数还涨了
    info = {
        "lost": ["安全提醒"],
        "lost_count": 1,
        "coverage_before": 0.80,
        "coverage_after": 0.78,
    }
    decision = loop.decide(best, cand, text_info=info)
    assert decision["accept"] is False
    assert "丢失文案" in decision["detail"]


def test_decide_rolls_back_on_coverage_drop_above_floor() -> None:
    best = _entry(85.03, 78.74)
    cand = _entry(86.00, 79.50)
    info = {
        "lost": [],
        "lost_count": 0,
        "coverage_before": 0.800,
        "coverage_after": 0.790,  # 掉 0.010 > 0.005
    }
    decision = loop.decide(best, cand, text_info=info)
    assert decision["accept"] is False
    assert "覆盖率下跌" in decision["detail"]


def test_decide_allows_tiny_coverage_noise() -> None:
    best = _entry(85.03, 78.74)
    cand = _entry(85.20, 78.90)
    info = {"lost": [], "lost_count": 0, "coverage_before": 0.8, "coverage_after": 0.798}
    assert loop.decide(best, cand, text_info=info)["accept"] is True


def test_decide_rolls_back_when_text_gets_squeezed() -> None:
    best = _entry(85.03, 78.74, text_clip={"px": 10, "samples": []})
    cand = _entry(85.32, 79.03, text_clip={"px": 180, "samples": [{"text": "Welcome to Figma", "px": 170}]})
    decision = loop.decide(best, cand)
    assert decision["accept"] is False
    assert "文本截断" in decision["detail"]
    assert "Welcome to Figma" in decision["detail"]


def test_width_patch_indices_only_picks_box_width_css() -> None:
    ops = [
        {"op": "replace_css", "find": "a{color:red}", "replace": "a{color:blue}"},
        {"op": "replace_css", "find": ".c3{width:220px}", "replace": ".c3{width:390px}"},
        {"op": "append_css", "css": ".x{flex:1 1 auto}"},
        {"op": "replace_html", "find": "a", "replace": "b"},
        {"op": "append_css", "css": ".y{color:#fff}"},
    ]
    assert loop.width_patch_indices(ops) == {1, 2}
