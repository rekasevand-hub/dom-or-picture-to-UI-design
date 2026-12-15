# -*- coding: utf-8 -*-
"""v2.8.1：A1~A3 复检提速/预算与三段计时记账、text-coverage 门禁正反回归。"""
from __future__ import annotations

import time
from pathlib import Path

import numpy as np
import pytest
from PIL import Image

from src.hybrid import core
from src.hybrid import perception_repair as R


def _canvas(w=260, h=50):
    return np.full((h, w, 3), 255, dtype=np.uint8)


def _block(img, x, y, w, h, v=30):
    img[y:y + h, x:x + w, :] = v
    return img


def _gap_line(text, first_w, gap_w, box_w, line_h=30):
    img = _canvas(box_w + 6, line_h + 12)
    _block(img, 4, 6, first_w, line_h - 8, 40)
    _block(img, 4 + first_w + gap_w, 6, 60, line_h - 8, 40)
    texts = [{"text": text, "box": [2, 3, box_w, line_h]}]
    wide, _line_h = R._wide_gaps(img, texts[0]["box"])
    return img, texts, (wide[0][0] if wide else 0)


def _stub_rows(by_width, box):
    rows = by_width.get(int(box[2]))
    if not rows:
        return []
    return [
        {"text": text, "box": [box[0] + dx, box[1], dw, box[3]], "confidence": conf}
        for text, dx, dw, conf in rows
    ]


# ── 拼图批量复检：坐标还原 / 单次调用 / 预算封顶 ───────────────────────


def test_recheck_boxes_maps_coords_back_and_calls_once():
    image = _canvas(220, 120)
    calls = []

    def fake_recheck(path):
        calls.append(path)
        # 单列竖排（gap=24）：box1 在 (24,24)、box2 在 (24,88)
        return [
            {"text": "甲", "bbox": [30, 32, 20, 12], "confidence": 0.99},
            {"text": "乙", "bbox": [36, 92, 30, 16], "confidence": 0.98},
        ]

    rows = R._recheck_boxes(
        image, [[10, 10, 40, 20], [60, 20, 50, 30]], fake_recheck
    )

    assert len(calls) == 1
    assert rows[0] == [{"text": "甲", "box": [13, 14, 10, 6], "confidence": 0.99}]
    assert rows[1] == [{"text": "乙", "box": [66, 22, 15, 8], "confidence": 0.98}]


def test_recheck_boxes_budget_stops_cleanly_without_crashing():
    image = _canvas(220, 140)
    calls = []

    def fake_recheck(path):
        calls.append(path)
        return []

    rows = R._recheck_boxes(
        image,
        [[10, 10, 40, 20], [60, 20, 50, 30], [10, 80, 40, 20]],
        fake_recheck,
        call_budget=[1],
        max_height=100,
    )

    assert len(calls) == 1
    assert rows == [[], [], []]


def test_recheck_boxes_expired_deadline_falls_back_to_no_op():
    image = _canvas(220, 140)
    calls = []

    def fake_recheck(path):
        calls.append(path)
        return []

    rows = R._recheck_boxes(
        image,
        [[10, 10, 40, 20], [60, 20, 50, 30]],
        fake_recheck,
        deadline=time.monotonic() - 1.0,
    )
    assert calls == []
    assert rows == [[], []]


# ── A3 批量路径：与自证规则一致 / 纯拉丁行不烧 OCR ─────────────────────


def test_word_gap_batch_path_keeps_self_proof(monkeypatch):
    img, texts, left_w = _gap_line("模型广场ACCTOKEN", 60, 12, 200)
    by_width = {left_w: [("模型广场", 0, 58, 0.99)]}
    calls = []

    def fake_boxes(image, boxes, recheck, **kwargs):
        calls.append(len(boxes))
        return [_stub_rows(by_width, box) for box in boxes]

    monkeypatch.setattr(R, "_recheck_boxes", fake_boxes)

    assert R.repair_word_gaps(texts, img, recheck=lambda _p: [], batch=True) == 1
    assert texts[0]["text"] == "模型广场 ACCTOKEN"
    assert calls and calls[0] == 1  # 左半原框一次就自证成功，不再发第二轮


def test_word_gap_batch_skips_pure_latin_lines_without_ocr(monkeypatch):
    img, texts, _left_w = _gap_line("YOURNECKBREAK", 60, 12, 220)
    calls = []

    def fake_boxes(image, boxes, recheck, **kwargs):
        calls.append(len(boxes))
        return [[] for _ in boxes]

    monkeypatch.setattr(R, "_recheck_boxes", fake_boxes)

    assert R.repair_word_gaps(texts, img, recheck=lambda _p: [], batch=True) == 0
    assert texts[0]["text"] == "YOURNECKBREAK"
    assert calls == []  # 纯拉丁且无 CJK↔拉丁标尺：整行预筛直接跳过


def test_icon_slot_batch_path_strips_only_with_tail_proof(monkeypatch):
    img = _canvas(240, 120)
    texts = []
    for label, y in [("品物理建模", 4), ("品资源管理", 44), ("8往来对象", 84)]:
        _block(img, 4, y, 14, 18, 40)
        _block(img, 30, y + 2, 60, 16, 60)
        texts.append({"text": label, "box": [2, y, 130, 24]})

    calls = []

    def fake_boxes(image, boxes, recheck, **kwargs):
        calls.append(len(boxes))
        return [
            [{"text": "往来对象", "box": [box[0], box[1], 80, box[3]], "confidence": 0.95}]
            for box in boxes
        ]

    monkeypatch.setattr(R, "_recheck_boxes", fake_boxes)

    fixed = R.repair_icon_slots(
        texts,
        img,
        recheck=lambda _p: [],
        evidence=core._leading_icon_evidence,
        blob_of=core._leading_blob,
        batch=True,
    )
    assert fixed == 1
    assert texts[2]["text"] == "往来对象"
    assert texts[0]["text"] == "品物理建模" and texts[1]["text"] == "品资源管理"
    assert len(calls) == 1


# ── 三段计时记账：meta 字段齐全且分项相加自洽 ───────────────────────────


def test_perception_accounting_meta_fields(monkeypatch, tmp_path):
    img = tmp_path / "tiny.png"
    arr = np.full((240, 360, 3), 255, dtype=np.uint8)
    arr[40:80, 60:250] = 20
    Image.fromarray(arr).save(img)

    seen = []

    def fake_ocr(_path):
        seen.append(_path)
        return []

    def fake_a1(texts, image, *, recheck, evidence=None, blob_of=None, batch=False, **_kw):
        recheck("a1-1")
        recheck("a1-2")
        return 0

    def fake_a2i(texts, image, *, recheck, min_chars=4):
        recheck("a2i-1")
        return 0

    def fake_a2r(texts, assets, image, *, recheck):
        recheck("a2r-1")
        return {"cells": 0, "assets": 0, "boxes": []}

    def fake_a3(texts, image, *, recheck, batch=False, max_gaps_per_line=6):
        recheck("a3-1")
        recheck("a3-2")
        return 0

    monkeypatch.setattr(
        "src.app.services.structure.image_contract.extract_ocr_observations", fake_ocr
    )
    monkeypatch.setattr(R, "repair_icon_slots", fake_a1)
    monkeypatch.setattr(R, "strip_interior_icons", fake_a2i)
    monkeypatch.setattr(R, "reclaim_fake_bitmap_cells", fake_a2r)
    monkeypatch.setattr(R, "repair_word_gaps", fake_a3)

    pack = core.build_grounding_pack(img, tmp_path / "out")
    meta = pack["meta"]
    calls = meta["repair_ocr_calls"]

    repair_seen = [item for item in seen if not str(item).endswith(".png")]
    assert len(repair_seen) == 6
    assert calls == {"total": 6, "A1": 2, "A2": 2, "A3": 2}
    assert meta["perception_repair_seconds"] >= 0
    assert meta["perception_base_seconds"] >= 0
    assert meta["perception_seconds"] >= meta["perception_repair_seconds"]
    assert abs(
        meta["perception_seconds"]
        - (meta["perception_base_seconds"] + meta["perception_repair_seconds"])
    ) <= 0.03


# ── text-coverage 门禁：真截断稿必须被硬拒，完整稿放行 ──────────────────


def _coverage_pack():
    texts = [
        "模型广场",
        "本期好价",
        "DeepSeek V4.1 Flash",
        "月之暗面新一代旗舰，能看图",
        "输入￥19.00·输出￥95.00",
        "看详情→",
        "本期议价成果：DeepSeekV4.1Flash降到官方牌价5.8折",
        "对话与编程33",
        "价格单位：每百万tokens",
        "￥0.0232",
    ]
    return {"content_outline": [{"items": list(texts)}]}


def test_text_coverage_and_gate_reject_truncated_draft():
    pack = _coverage_pack()
    texts = pack["content_outline"][0]["items"]
    # 残缺稿只写出了前 2 条（≈0.20），其余 8 条整段缺失
    truncated_html = "<html><body>模型广场 本期好价</body></html>"
    complete_html = "<html><body>" + " ".join(texts) + "</body></html>"

    cov_bad = core.text_coverage(truncated_html, pack)
    cov_good = core.text_coverage(complete_html, pack)
    assert cov_bad == pytest.approx(0.2, abs=0.02)
    assert cov_good == 1.0

    structure = {"absolute_ratio": 0.04, "visible_elements": 12, "body_text": "模型广场 本期好价"}
    gate_bad = core.structure_gate(
        structure, cov_bad, canvas={"width": 800, "height": 1200}
    )
    gate_good = core.structure_gate(
        structure, cov_good, canvas={"width": 800, "height": 1200}
    )
    assert "text-coverage" in gate_bad["hard_reasons"]
    assert gate_bad["ok"] is False
    assert "text-coverage" not in gate_good["reasons"]


def test_high_pixel_score_truncated_draft_cannot_beat_complete_draft():
    """真截断稿（像素分高、text-coverage 硬拒）不得赢过完整稿（像素分略低）。"""
    truncated = {
        "metrics": {"within30": 93.73, "within15": 86.15},
        "gate": {
            "ok": False,
            "hard_reasons": ["text-coverage"],
            "soft_reasons": ["layout-drift"],
            "warnings": [],
        },
        "accepted": False,
    }
    complete = {
        "metrics": {"within30": 89.97, "within15": 76.94},
        "gate": {
            "ok": False,
            "hard_reasons": [],
            "soft_reasons": ["canvas-overflow", "layout-drift"],
            "warnings": [],
        },
        "accepted": False,
    }
    winner, _passed = core._pick_best([truncated, complete])
    assert winner is complete


def test_icon_slot_never_strips_currency_symbol(monkeypatch):
    """`¥4.64 ￥8.00`：货币符号不是图标，2× 复检裁掉符号也不能剥。"""
    img = _canvas(240, 120)
    texts = []
    for label, y in [("甲物理建模", 4), ("乙资源管理", 44), ("¥4.64 ￥8.00", 84)]:
        _block(img, 4, y, 14, 18, 40)
        _block(img, 30, y + 2, 60, 16, 60)
        texts.append({"text": label, "box": [2, y, 130, 24]})

    calls = []

    def fake_boxes(image, boxes, recheck, **kwargs):
        calls.append(len(boxes))
        return [
            [{"text": "4.64 ￥8.00", "box": [box[0], box[1], 80, box[3]], "confidence": 0.99}]
            for box in boxes
        ]

    monkeypatch.setattr(R, "_recheck_boxes", fake_boxes)
    fixed = R.repair_icon_slots(
        texts,
        img,
        recheck=lambda _p: [],
        evidence=core._leading_icon_evidence,
        blob_of=core._leading_blob,
        batch=True,
    )
    assert fixed == 0
    assert texts[2]["text"] == "¥4.64 ￥8.00"
    assert calls == []
