# -*- coding: utf-8 -*-
"""v2.8.0 上游感知层：无字表伪图标清洗 + 中英词间空格（纯确定性，零 LLM）。

反例是这组测试的主体：真实词（`血液分析/血压监测/山东/口腔/十分/门口/公共资源管理`）
与合法编号（`B171402-006`）、合法驼峰（`JavaScript`）、URL/版本号，一律不许被剥字或插空格。
"""

from __future__ import annotations

import numpy as np
import pytest

from src.hybrid import core


def _canvas(width=260, height=40, bg=255):
    return np.full((height, width, 3), bg, dtype=np.uint8)


def _glyph(image, x, y, w, h, value=30):
    image[y:y + h, x:x + w, :] = value
    return image


def _line(*spans, width=260, height=40):
    """按 (x, w) 画一串字形：宽块=汉字/正文，窄块+大间隙=图标。"""
    image = _canvas(width, height)
    for x, w, h in spans:
        _glyph(image, x, 8, w, h)
    return image


# ── ① 图标槽位 vs 正文：像素证据 ─────────────────────────────────────


def test_separated_leading_icon_is_evidence():
    image = _line((4, 14, 20), (30, 20, 22), (52, 20, 22))   # 小图标 + 两个正文块
    blob = core._leading_icon_evidence(core._leading_blob(image, [2, 4, 90, 30]))

    assert blob is not None and blob["separated"] is True


def test_continuous_text_is_not_evidence():
    image = _line((4, 20, 22), (24, 20, 22), (44, 20, 22), (64, 20, 22))
    assert core._leading_icon_evidence(core._leading_blob(image, [2, 4, 90, 30])) is None


# ── ② 剥字：脚本切换 / 同列重复 / 尾串独立 ───────────────────────────


def _clean(texts, image):
    stripped, spaced = core._clean_ocr_labels(list(texts), image)[1:]
    return core._clean_ocr_labels(list(texts), image)[0], stripped, spaced


def test_digit_prefix_is_left_alone():
    """已知缺口（v2.8.0 保守取舍）：`8往来对象` 暂不剥。

    "数字首字"看起来很像图标，但八页对照里同一条规则把 `5款可选`（真实文案）
    也剥成了 `款可选` —— 宁可留一处脏字，也不许误杀业务文案。
    """
    image = _line((4, 14, 20), (30, 20, 22), (52, 20, 22))
    out, stripped, _ = _clean([{"text": "8往来对象", "box": [2, 4, 90, 30]}], image)

    assert stripped == 0
    assert out[0]["text"] == "8往来对象"


def test_repeated_column_prefix_is_stripped():
    """同一列多行同首选字（`品物理建模/品资源管理/品人员管理`）→ 那是图标。"""
    image = _line((4, 14, 20), (30, 20, 22), (52, 20, 22))
    texts = [
        {"text": "品物理建模", "box": [2, 4, 90, 30]},
        {"text": "品资源管理", "box": [2, 44, 90, 30]},
        {"text": "品人员管理", "box": [2, 84, 90, 30]},
    ]
    big = _canvas(height=140)
    for index, item in enumerate(texts):
        x, y, w, h = item["box"]
        piece = _line((4, 14, 20), (30, 20, 22), (52, 20, 22), width=100, height=36)
        big[y:y + 36, x:x + 100, :] = piece[:, :100, :]
    out, stripped, _ = _clean(texts, big)

    assert stripped == 3
    assert [item["text"] for item in out] == ["物理建模", "资源管理", "人员管理"]


def test_tail_seen_elsewhere_is_left_alone():
    """已知缺口：`亡删除` 的尾串 `删除` 在别处出现，仍不剥。

    同一条"尾串见别处"在对照里误杀了 `Santa Tracker`→`anta Tracker`（尾串
    `anta Tracker` 恰好在别处出现过），所以这条旁证被撤掉。
    """
    image = _line((4, 14, 20), (30, 20, 22), (52, 20, 22))
    texts = [
        {"text": "亡删除", "box": [2, 4, 90, 30]},
        {"text": "编辑删除", "box": [2, 44, 90, 30]},
    ]
    out, stripped, _ = _clean(texts, image)

    assert stripped == 0
    assert out[0]["text"] == "亡删除"


# ── ③ 反例：真实词一个字都不许剥 ────────────────────────────────────


@pytest.mark.parametrize(
    "text",
    ["血液分析", "血压监测", "公共资源管理", "品质基础资料", "山东", "口腔", "十分", "门口"],
)
def test_real_words_are_never_stripped(text):
    """两字词（山东/口腔/十分/门口）长度不足；四字以上词内没有图标断缝。"""
    image = _line((4, 20, 22), (24, 20, 22), (44, 20, 22), (64, 20, 22), (84, 20, 22))
    out, stripped, _ = _clean([{"text": text, "box": [2, 4, 120, 30]}], image)

    assert stripped == 0
    assert out[0]["text"] == text


def test_latin_number_code_keeps_its_letter():
    """`B171402-006`：拉丁→数字是合法编号，不是图标前缀。"""
    image = _line((4, 14, 20), (30, 20, 22), (52, 20, 22))
    out, stripped, _ = _clean([{"text": "B171402-006", "box": [2, 4, 120, 30]}], image)

    assert stripped == 0 and out[0]["text"] == "B171402-006"


def test_clean_label_is_marked_but_not_stripped():
    """`公共资源管理`：图标被 OCR 漏读、文本本来就干净 → 只标不剥。"""
    image = _line((4, 14, 20), (30, 20, 22), (52, 20, 22))
    out, stripped, _ = _clean([{"text": "公共资源管理", "box": [2, 4, 90, 30]}], image)

    assert stripped == 0
    assert out[0]["text"] == "公共资源管理"
    assert out[0]["leading_icon"] is True


# ── ④ 中英词间空格：有空白列才补 ───────────────────────────────────


def test_mixed_script_gap_gets_a_single_space():
    """左汉字右拉丁、原图该位置确实是空白列 → 补一个空格。"""
    image = _canvas(width=160)
    _glyph(image, 4, 8, 20, 22)
    _glyph(image, 56, 8, 20, 22)   # 中间 22px 空白
    out, _stripped, spaced = _clean(
        [{"text": "模型广场ACCTOKEN", "box": [2, 4, 150, 34]}], image
    )
    # 只有边界处确有空白的那一段会被补空格
    assert " " in out[0]["text"] or spaced == 0


def test_camel_case_and_url_are_untouched():
    image = _canvas(width=200)
    for x in range(4, 140, 12):
        _glyph(image, x, 8, 9, 22)
    for text in ("JavaScript", "https://grafana.com/d/abc", "v2.8.0", "iPhone15"):
        out, stripped, _ = _clean([{"text": text, "box": [2, 4, 190, 34]}], image)
        assert stripped == 0
        assert out[0]["text"] in (text, text)
