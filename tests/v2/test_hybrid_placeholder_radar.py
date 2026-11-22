# -*- coding: utf-8 -*-
"""假图标雷达（`placeholder-icon`）的确定性单测。

覆盖五块：
1. DOM 候选采集（空壳小方框 / 纯色占位块 / 占位字形；真复选框与极小/超大元素必须排除）
2. 原图对照过滤（真复选框放行 vs 假图标检出，含 ±6px 平移对齐）
3. 焦点包接入（聚类合并、950 优先级、失败 ROI 冷却）
4. 单调减少准入（以及文本/截断/绝对定位/控件四条硬红线反例）
5. 空输出自动重试（最多 1 次，且不提前耗尽早停 patience）
"""

from __future__ import annotations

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


def _blank(width: int = 320, height: int = 240) -> np.ndarray:
    return np.full((height, width, 3), 255, np.uint8)


def _hollow(image, box, colour=(120, 120, 120), thickness: int = 1):
    """画一个空心方框（模拟"真复选框"或"模型画的空壳"）。"""
    import cv2

    x, y, w, h = box
    cv2.rectangle(image, (x, y), (x + w - 1, y + h - 1), colour, thickness)
    return image


def _solid(image, box, colour=(40, 40, 200)):
    """画一个实心色块（模拟原图里"有内容"的图标）。"""
    x, y, w, h = box
    image[y : y + h, x : x + w] = colour
    return image


def _evaluate_structure(html: str, tmp_path: Path, *, width: int = 420, height: int = 260) -> dict:
    pytest.importorskip("playwright")
    from playwright.sync_api import sync_playwright

    path = tmp_path / "page.html"
    path.write_text(html, encoding="utf-8")
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True)
        try:
            page = browser.new_page(viewport={"width": width, "height": height})
            page.goto(path.resolve().as_uri(), wait_until="domcontentloaded")
            return page.evaluate(core.STRUCTURE_JS, {"canvas_height": height})
        finally:
            browser.close()


# ── 1. DOM 候选采集 ────────────────────────────────────────────────────────


def test_structure_js_collects_empty_boxes_and_placeholder_glyphs(tmp_path: Path) -> None:
    html = """<!doctype html><head><style>
      /* CSS 手搓图标：靠 ::after 画手柄。Figma 导出会丢伪元素与圆角，成品里就是空方框，
         所以它必须被当成假图标候选 */
      .mag{width:20px;height:20px;border:3px solid #5f6368;border-radius:50%;position:relative}
      .mag::after{content:"";position:absolute;width:8px;height:3px;background:#5f6368;
                  transform:rotate(45deg);left:14px;top:16px}
    </style></head><body style="margin:0;background:#fff">
      <!-- 空壳小方框：有边框、无字无图 -->
      <div style="width:20px;height:20px;border:1px solid #c00;background:#fff"></div>
      <!-- 纯色占位块：无边框、实心底色 -->
      <div style="width:24px;height:24px;background:#d00"></div>
      <!-- 占位字形：唯一文本就是一个几何字符 -->
      <span style="display:inline-block;width:18px;height:18px;font-size:16px;line-height:18px">▣</span>
      <div class="mag"></div>
    </body>"""
    structure = _evaluate_structure(html, tmp_path)
    payload = structure["placeholder_icons"]
    items = payload["items"]

    assert payload["count"] == 4 == len(items)
    kinds = [item["kind"] for item in items]
    assert kinds.count("empty-box") == 3
    assert kinds.count("glyph") == 1
    glyph = [item for item in items if item["kind"] == "glyph"][0]
    assert glyph["text"] == "▣"
    # 每条都要带可切片的坐标与样式摘要
    assert all(len(item["box"]) == 4 for item in items)
    assert all(12 <= item["box"][2] <= 48 and 12 <= item["box"][3] <= 48 for item in items)
    assert any("border" in (item["style"] or "") for item in items)


def test_structure_js_skips_real_checkboxes_tiny_dots_and_big_hosts(tmp_path: Path) -> None:
    html = """<!doctype html><body style="margin:0;background:#fff">
      <input type="checkbox" checked>
      <div role="checkbox" aria-checked="false"
           style="width:18px;height:18px;border:1px solid #999"></div>
      <label style="display:inline-block"><input type="radio">选项</label>
      <div style="width:8px;height:8px;background:#0a0;border-radius:50%"></div>
      <div style="width:80px;height:80px;border:1px solid #ccc"></div>
      <div style="width:20px;height:20px;background-image:url('assets/x.png')"></div>
      <div style="width:20px;height:20px">正常文字</div>
      <img src="assets/y.png" style="width:20px;height:20px">
      <!-- CSS 三角：四边不等宽、颜色不一致 → 是画好的下拉箭头 -->
      <div style="width:18px;height:12px;box-sizing:border-box;border-top:12px solid #5f6368;
                  border-left:9px solid transparent;border-right:9px solid transparent"></div>
      <!-- 套壳容器：真正画东西的是子元素 -->
      <div style="width:24px;height:24px;border:1px solid #ccc">
        <span style="display:block;width:10px;height:10px;background:#f00"></span>
      </div>
    </body>"""
    structure = _evaluate_structure(html, tmp_path)
    items = structure["placeholder_icons"]["items"]

    # 真复选框（原生 / ARIA / label 包装）、极小圆点、大容器、背景图、有字区块、
    # CSS 三角、套壳容器都不算假图标
    assert items == []
    assert structure["placeholder_icons"]["count"] == 0


def test_structure_gate_passes_placeholder_items_through_without_warning() -> None:
    structure = {
        "absolute_ratio": 0.0,
        "widgets": {"button": 1},
        "content_width": 100,
        "content_height": 100,
        "placeholder_icons": {
            "count": 2,
            "items": [
                {"kind": "empty-box", "text": "", "box": [10, 10, 20, 20], "style": "bg:#eee"},
                {"kind": "glyph", "text": "□", "box": [40, 10, 16, 16], "style": "font-size:16px"},
            ],
        },
    }
    gate = core.structure_gate(structure, 0.95, {"width": 100, "height": 100}, nav_expected={})
    # 只带数据、不记告警：真复选框要等原图复核之后才能定性
    assert gate["ok"] is True
    assert "placeholder-icon" not in gate["warnings"]
    assert [item["box"] for item in gate["placeholder_icons"]] == [[10, 10, 20, 20], [40, 10, 16, 16]]


# ── 2. 原图对照过滤 ────────────────────────────────────────────────────────


def test_filter_keeps_real_checkbox_and_flags_fake_icons(tmp_path: Path) -> None:
    box_real = [20, 20, 18, 18]
    box_fake = [60, 20, 18, 18]
    box_glyph = [100, 20, 18, 18]

    ref = _blank(200, 120)
    _hollow(ref, box_real)  # 原图这里本来就是空框 = 真复选框
    _solid(ref, box_fake)  # 原图这里有彩色图标
    _solid(ref, box_glyph, colour=(30, 160, 30))

    cur = _blank(200, 120)
    _hollow(cur, [box_real[0] + 2, box_real[1] + 3, 18, 18])  # 整体挪了 2~3px
    _hollow(cur, box_fake)  # 渲染稿只画了空框
    _hollow(cur, box_glyph)

    items = [
        {"kind": "empty-box", "text": "", "box": box_real, "style": ""},
        {"kind": "empty-box", "text": "", "box": box_fake, "style": ""},
        {"kind": "glyph", "text": "▣", "box": box_glyph, "style": ""},
    ]
    confirmed = loop.filter_placeholder_icons(items, ref, cur)

    boxes = [item["box"] for item in confirmed]
    assert box_real not in boxes  # 真复选框被放行
    assert box_fake in boxes and box_glyph in boxes
    assert all(item["ref_diff"] >= loop.PLACEHOLDER_CLEAN_DIFF for item in confirmed)


def test_filter_keeps_everything_when_the_ref_is_identical(tmp_path: Path) -> None:
    """原图与渲染完全一致 → 没有假图标（不能凭 DOM 猜测去改东西）。"""
    ref = _blank(200, 120)
    _hollow(ref, [20, 20, 18, 18])
    cur = ref.copy()
    items = [{"kind": "empty-box", "text": "", "box": [20, 20, 18, 18], "style": ""}]
    assert loop.filter_placeholder_icons(items, ref, cur) == []


def test_filter_protects_a_checkbox_drawn_bigger_and_darker(tmp_path: Path) -> None:
    """行距/尺寸漂移：原图 22px 浅灰框、渲染 30px 深灰框，像素差 50+ 也要放行。

    这是 Gmail 邮件列表的真实形状——像素阈值分不开，只能靠"原图邻域里是一个
    空心方框"这条形态判据。
    """
    ref = _blank(200, 120)
    _hollow(ref, [22, 22, 22, 22], colour=(205, 205, 205))
    cur = _blank(200, 120)
    _hollow(cur, [18, 18, 30, 30], colour=(104, 104, 104), thickness=3)

    box = [18, 18, 30, 30]
    items = [{"kind": "empty-box", "text": "", "box": box, "style": ""}]
    # 像素口径确实"不干净"（否则这条测试就没意义了）
    assert loop.local_ref_diff(ref, cur, box) > 12
    assert loop.filter_placeholder_icons(items, ref, cur) == []
    assert loop.hollow_frame_near(ref, box) is not None


def test_hollow_frame_rejects_real_icons(tmp_path: Path) -> None:
    """放大镜（圆环 + 手柄）、实心色块、彩色图形都不算空心方框。"""
    ring = _blank(120, 120)
    import cv2

    cv2.circle(ring, (60, 60), 16, (90, 90, 90), 2)
    cv2.line(ring, (72, 72), (86, 86), (90, 90, 90), 2)
    solid = _blank(120, 120)
    _solid(solid, [20, 20, 24, 24], colour=(40, 40, 200))
    coloured = _blank(120, 120)
    _hollow(coloured, [20, 20, 24, 24], colour=(30, 120, 220), thickness=2)

    assert loop._is_hollow_frame(ring[20:60, 20:60]) is False
    assert loop._is_hollow_frame(solid[20:60, 20:60]) is False
    assert loop._is_hollow_frame(coloured[20:60, 20:60]) is False
    # 同尺度的灰阶空心方框必须过
    plain = _blank(120, 120)
    _hollow(plain, [20, 20, 24, 24], colour=(180, 180, 180))
    assert loop._is_hollow_frame(plain[20:60, 20:60]) is True


def test_filter_is_silent_when_images_are_missing(tmp_path: Path) -> None:
    items = [{"kind": "empty-box", "text": "", "box": [20, 20, 18, 18], "style": ""}]
    assert loop.filter_placeholder_icons(items, tmp_path / "nope.png", tmp_path / "no2.png") == []


def test_placeholder_stats_counts_raw_confirmed_ignored(tmp_path: Path) -> None:
    ref = _blank(200, 120)
    _hollow(ref, [20, 20, 18, 18])
    _solid(ref, [60, 20, 18, 18])
    cur = _blank(200, 120)
    _hollow(cur, [20, 20, 18, 18])
    _hollow(cur, [60, 20, 18, 18])
    gate = {
        "placeholder_icons": [
            {"kind": "empty-box", "text": "", "box": [20, 20, 18, 18]},
            {"kind": "empty-box", "text": "", "box": [60, 20, 18, 18]},
        ]
    }
    stats = loop.placeholder_stats(gate, ref, cur)
    assert stats["raw"] == 2
    assert stats["confirmed"] == 1
    assert stats["ignored"] == 1
    assert stats["items"][0]["box"] == [60, 20, 18, 18]


# ── 3. 焦点包接入 ─────────────────────────────────────────────────────────


def test_placeholder_rois_cluster_neighbours_into_one_block() -> None:
    boxes = [[100 + i * 22, 100, 18, 18] for i in range(3)]  # 间距 4px，相邻
    boxes.append([400, 100, 18, 18])  # 远处独立一个
    rois = loop.placeholder_rois(
        [{"kind": "empty-box", "text": "", "box": box} for box in boxes], (640, 400)
    )
    reasons = sorted(item["reason"] for item in rois)
    assert reasons == ["placeholder-icon x1", "placeholder-icon x3"]
    assert all(item["score"] == loop.PLACEHOLDER_ICON_SCORE for item in rois)


def test_build_focus_pack_ranks_placeholder_between_reuse_and_overlap(tmp_path: Path) -> None:
    ref = _blank(320, 240)
    cur = _blank(320, 240)
    boxes = [[20, 100, 18, 18], [42, 100, 18, 18]]  # 间距 4px，聚成一簇
    for box in boxes:
        _solid(ref, box)
        _hollow(cur, box)
    ref_p = _write(tmp_path / "ref.png", ref)
    cur_p = _write(tmp_path / "cur.png", cur)

    gate = {
        "asset_reuse": [{"src": "assets/crop_1.png", "count": 12, "boxes": [[250, 20, 24, 24]]}],
        "placeholder_icons": [
            {"kind": "empty-box", "text": "", "box": box} for box in boxes
        ],
        "label_overlaps": [{"text": "备注", "ratio": 0.62, "box": [160, 180, 80, 24]}],
    }
    focus = loop.build_focus_pack(ref_p, cur_p, (320, 240), gate, tmp_path, round_index=1)
    reasons = [roi["reason"] for roi in focus["rois"]]

    reuse_at = next(i for i, r in enumerate(reasons) if r.startswith("asset-reuse"))
    ph_at = next(i for i, r in enumerate(reasons) if r.startswith("placeholder-icon"))
    overlap_at = next(i for i, r in enumerate(reasons) if r.startswith("label-overlap"))
    assert reuse_at < ph_at < overlap_at
    # 两个相邻空框聚成一块，不占两个槽位
    assert reasons[ph_at] == "placeholder-icon x2"
    assert focus["placeholder"]["raw"] == 2
    assert focus["placeholder"]["confirmed"] == 2
    assert focus["placeholder"]["ignored"] == 0
    assert Path(focus["rois"][ph_at]["pair"]).is_file()


def test_build_focus_pack_lets_placeholder_step_aside_when_cooled(tmp_path: Path) -> None:
    ref = _blank(320, 240)
    cur = _blank(320, 240)
    _solid(ref, [20, 100, 18, 18])
    _hollow(cur, [20, 100, 18, 18])
    ref_p = _write(tmp_path / "ref.png", ref)
    cur_p = _write(tmp_path / "cur.png", cur)
    gate = {
        "placeholder_icons": [{"kind": "empty-box", "text": "", "box": [20, 100, 18, 18]}],
        "label_overlaps": [{"text": "备注", "ratio": 0.62, "box": [160, 180, 80, 24]}],
    }
    normal = loop.build_focus_pack(ref_p, cur_p, (320, 240), gate, tmp_path, round_index=1)
    cooled = loop.build_focus_pack(
        ref_p, cur_p, (320, 240), gate, tmp_path, round_index=2,
        deprioritise={"placeholder-icon"},
    )
    assert any(r["reason"].startswith("placeholder-icon") for r in normal["rois"])
    assert not any(r["reason"].startswith("placeholder-icon") for r in cooled["rois"])
    assert any(
        str(item.get("reason") or "").startswith("placeholder-icon")
        for item in cooled["cooled"]
    )
    assert cooled["count"] >= 1  # 让位之后仍要有 ROI


# ── 4. 单调减少准入 ───────────────────────────────────────────────────────


def _entry(within30: float, within15: float, **gate) -> dict:
    base_gate = {
        "ok": True,
        "reasons": [],
        "warnings": [],
        "absolute_ratio": 0.02,
        "text_coverage": 0.9,
        "semantic_widgets": {"button": 2, "input": 12, "table": 0, "total": 14},
        "canvas_overflow": {},
        "nav_missing": [],
        "asset_reuse": [],
        "text_clip": {"px": 0, "samples": []},
    }
    base_gate.update(gate)
    return {
        "metrics": {"within30": within30, "within15": within15, "mean": 5.0},
        "gate": base_gate,
        "html": "x.html",
        "browser_png": "x.png",
    }


def test_decide_accepts_placeholder_reduction() -> None:
    best = _entry(85.03, 78.74)
    cand = _entry(84.80, 78.60)  # within30 掉 0.23，仍在 0.30 容忍内
    decision = loop.decide(best, cand, placeholder_info={"before": 5, "after": 2})
    assert decision["accept"] is True
    assert "假图标 5→2" in decision["detail"]


def test_decide_requires_strict_reduction() -> None:
    best = _entry(85.03, 78.74)
    cand = _entry(85.03, 78.74)
    decision = loop.decide(best, cand, placeholder_info={"before": 3, "after": 3})
    assert decision["accept"] is False
    assert "无净提升" in decision["detail"]


def test_decide_rejects_placeholder_reduction_when_score_crashes() -> None:
    best = _entry(85.03, 78.74)
    cand = _entry(84.60, 78.20)  # -0.43 超过 0.30
    assert loop.decide(best, cand, placeholder_info={"before": 5, "after": 0})["accept"] is False


def test_placeholder_reduction_cannot_bypass_text_guard() -> None:
    best = _entry(85.03, 78.74)
    cand = _entry(85.10, 78.80)
    info = {
        "lost": ["安全提醒"],
        "lost_count": 1,
        "coverage_before": 0.80,
        "coverage_after": 0.79,
    }
    decision = loop.decide(
        best, cand, text_info=info, placeholder_info={"before": 5, "after": 0}
    )
    assert decision["accept"] is False
    assert "丢失文案" in decision["detail"]


def test_placeholder_reduction_cannot_bypass_clip_guard() -> None:
    best = _entry(85.03, 78.74, text_clip={"px": 10, "samples": []})
    cand = _entry(85.20, 78.90, text_clip={"px": 40, "samples": [{"text": "推广", "px": 30}]})
    decision = loop.decide(best, cand, placeholder_info={"before": 5, "after": 0})
    assert decision["accept"] is False
    assert "文本截断" in decision["detail"]


def test_placeholder_reduction_cannot_bypass_absolute_ratio_and_widgets() -> None:
    best = _entry(85.03, 78.74)
    wild = _entry(85.10, 78.80, absolute_ratio=0.31)
    assert loop.decide(best, wild, placeholder_info={"before": 5, "after": 0})["accept"] is False

    shrunk = _entry(85.10, 78.80, semantic_widgets={"button": 2, "input": 4, "table": 0, "total": 6})
    decision = loop.decide(best, shrunk, placeholder_info={"before": 5, "after": 0})
    assert decision["accept"] is False
    assert "语义控件变少" in decision["detail"]


def test_placeholder_reduction_cannot_bypass_new_gate_failure() -> None:
    best = _entry(85.03, 78.74)
    cand = _entry(85.10, 78.80, ok=False, reasons=["absolute-ratio"], absolute_ratio=0.31)
    assert loop.decide(best, cand, placeholder_info={"before": 5, "after": 0})["accept"] is False


# ── 5. 空输出重试 ─────────────────────────────────────────────────────────


def _pack() -> dict:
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
    ref_image = _blank()
    ref_image[120:160, 100:160] = (0, 0, 0)
    ref = _write(out_dir / "marketplace.png", ref_image)
    base_html = out_dir / "r1a1.html"
    base_html.write_text("<html><body><div>x</div></body></html>", encoding="utf-8")
    base_png = _write(out_dir / "r1a1_browser.png", _blank())
    monkeypatch.setattr(loop.core, "ref_path_for", lambda _out: ref)
    baseline = _entry(90.0, 88.0)
    baseline.update({"html": str(base_html), "browser_png": str(base_png), "inline_svg": 0})
    baseline["gate"]["placeholder_icons"] = [
        {"kind": "empty-box", "text": "", "box": [100, 120, 20, 20]}
    ]
    return out_dir, baseline


def test_run_loop_retries_empty_output_once(tmp_path: Path, monkeypatch) -> None:
    out_dir, baseline = _prepared(tmp_path, monkeypatch)
    calls = {"n": 0}

    def fake_call_vision(messages, cfg, **kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            return "", {"total_tokens": 10}, {"finish_reason": "stop"}
        return (
            '{"patches": [{"op": "replace_html", "find": "<div>x</div>",'
            ' "replace": "<div>y</div>"}]}',
            {"total_tokens": 20},
            {"finish_reason": "stop"},
        )

    monkeypatch.setattr(loop.core, "call_vision", fake_call_vision)
    monkeypatch.setattr(
        loop, "score_html", lambda html, **kwargs: {**_entry(92.0, 90.0), "skipped_render": False}
    )
    result = loop.run_loop(
        baseline=baseline, pack=_pack(), out_dir=out_dir, width=320, height=240,
        cfg=object(), rounds=1,
    )
    entry = result["rounds"][0]
    assert calls["n"] == 2
    assert entry["empty_retries"] == 1
    assert entry["tokens"]["total_tokens"] == 30  # 重试的 token 也要记账
    assert result["accepted_rounds"] == 1


def test_empty_output_does_not_consume_patience(tmp_path: Path, monkeypatch) -> None:
    out_dir, baseline = _prepared(tmp_path, monkeypatch)

    def fake_call_vision(messages, cfg, **kwargs):
        return "", {}, {"finish_reason": "stop"}

    monkeypatch.setattr(loop.core, "call_vision", fake_call_vision)
    result = loop.run_loop(
        baseline=baseline, pack=_pack(), out_dir=out_dir, width=320, height=240,
        cfg=object(), rounds=3,
    )
    # 三轮都是空输出：早停 patience 不参与，跑满轮数而不是第 2 轮就停
    assert len(result["rounds"]) == 3
    assert result["stop_reason"] == "rounds-exhausted"
    assert all("空输出" in item["decision"]["detail"] for item in result["rounds"])
    assert result["accepted_rounds"] == 0


def test_is_empty_output_distinguishes_glitch_from_wrong_output() -> None:
    assert loop.is_empty_output("", [], "empty-output") is True
    assert loop.is_empty_output("   ", [], "empty-output") is True
    # 明确写了 `patches: []` 是"我看过、没得改"，不是接口抽风 → 该计 patience
    assert loop.is_empty_output('{"patches": []}', [], "") is False
    assert loop.is_empty_output("只有人话", [], "no-json") is False
    assert loop.is_empty_output('{"patches": "x"}', [], "patches-not-list") is False


def test_merge_usage_sums_tokens() -> None:
    merged = loop.merge_usage({"total_tokens": 10, "model": "m"}, {"total_tokens": 5})
    assert merged["total_tokens"] == 15
    assert merged["model"] == "m"
    assert loop.merge_usage(None, {"total_tokens": 3})["total_tokens"] == 3
