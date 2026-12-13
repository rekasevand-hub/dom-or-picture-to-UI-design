# -*- coding: utf-8 -*-
"""v2.8.0 复检链路（A1 槽位 / A2 中缀图标 / A3 词框空格）的确定性单测。

复检 OCR 用**注入的假回调**：单测不依赖 RapidOCR，只验证"几何判据 + 证据链"本身。
"""
from __future__ import annotations

import numpy as np
import pytest

from src.hybrid import core
from src.hybrid import perception_repair as R


def _canvas(w=200, h=40):
    return np.full((h, w, 3), 255, dtype=np.uint8)


def _block(img, x, y, w, h, v=30):
    img[y:y + h, x:x + w, :] = v
    return img


def _fake_recheck(words):
    """words: [(text, [x, y, w, h], conf)] → 复检回调（坐标按 2× 反算回原图）。"""
    def _call(_path):
        return [
            {
                "text": text,
                "bbox": [x * R.RECHECK_SCALE, y * R.RECHECK_SCALE,
                         w * R.RECHECK_SCALE, h * R.RECHECK_SCALE],
                "confidence": conf,
            }
            for text, (x, y, w, h), conf in words
        ]
    return _call


def test_icon_slot_strips_prefix_when_recheck_matches_tail():
    """`8往来对象`：同列 ≥3 行有图标槽 → 复检得 `往来对象` → 剥掉 `8`。"""
    img = _canvas(240, 120)
    texts = []
    for row, (label, y) in enumerate([("品物理建模", 4), ("品资源管理", 44), ("8往来对象", 84)]):
        _block(img, 4, y, 14, 18, 40)          # 图标
        _block(img, 30, y + 2, 60, 16, 60)     # 正文
        texts.append({"text": label, "box": [2, y, 130, 24]})
    core_fixed = R.repair_icon_slots(
        texts, img, recheck=_fake_recheck([("往来对象", (30, 84, 60, 18), 0.95)]),
        evidence=core._leading_icon_evidence, blob_of=core._leading_blob,
    )
    assert core_fixed == 1
    assert texts[2]["text"] == "往来对象"
    assert texts[2]["leading_icon"] is True
    # 前两行复检对不上后缀 → 一个字都不许动
    assert texts[0]["text"] == "品物理建模" and texts[1]["text"] == "品资源管理"


def test_interior_icon_dropped_only_for_cjk_gap_word():
    """`编辑亡删除` → `编辑 删除`；带标点/数字的串不动（`￥0.0232`）。"""
    img = _canvas(200, 40)
    for x in (4, 40, 76, 112, 148, 184):
        _block(img, x, 8, 18, 22, 40)
    texts = [
        {"text": "编辑亡删除", "box": [2, 4, 150, 30]},
        {"text": "￥0.0232", "box": [2, 44, 150, 30]},
    ]
    img2 = np.vstack([img, _canvas(200, 40)])
    fixed = R.strip_interior_icons(
        texts, img2,
        recheck=_fake_recheck([("编辑", (4, 4, 54, 26), 0.99), ("删除", (112, 4, 54, 26), 0.99)]),
    )
    assert fixed == 1
    assert texts[0]["text"] == "编辑 删除"
    assert texts[1]["text"] == "￥0.0232"


def test_word_gap_needs_two_real_words_and_pixel_gap():
    """`模型广场ACCTOKEN`：复检拆成两个词且中间确有空白 → 补一个空格。"""
    img = _canvas(220, 40)
    _block(img, 4, 8, 60, 22, 40)
    _block(img, 120, 8, 80, 22, 40)     # 中间 56px 空白
    texts = [{"text": "模型广场ACCTOKEN", "box": [2, 4, 210, 30]}]
    R.repair_word_gaps(texts, img, recheck=_fake_recheck(
        [("模型广场", (4, 8, 60, 22), 0.99), ("ACCTOKEN", (120, 8, 80, 22), 0.99)]
    ))
    assert texts[0]["text"] == "模型广场 ACCTOKEN"


@pytest.mark.parametrize("text", ["DeepSeek", "JavaScript", "TypeScript", "GitHub", "iPhone", "MySQL"])
def test_camel_brand_is_never_spaced(text):
    img = _canvas(220, 40)
    _block(img, 4, 8, 180, 22, 40)
    texts = [{"text": text, "box": [2, 4, 190, 30]}]
    R.repair_word_gaps(texts, img, recheck=_fake_recheck(
        [(text, (4, 8, 180, 22), 0.99)]
    ))
    assert texts[0]["text"] == text


def test_missing_cell_recovery_is_off_by_default():
    """缺格补文默认关闭：RapidOCR 窄条碎片会污染设计树（`丁艺建模`/`06`）。"""
    assert R.RECOVER_MISSING_CELLS is False
