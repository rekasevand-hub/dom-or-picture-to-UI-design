# -*- coding: utf-8 -*-
"""v2.8.0 复检链路（A1 槽位 / A2 同列模板 / A3 行内空缝）的确定性单测。

复检 OCR 一律用**桩**（按裁框宽度返回预设词框）：单测不依赖 RapidOCR，
只验证"几何判据 + 证据链"本身。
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


def _stub_recheck(monkeypatch, by_width):
    """按裁框宽度返回预设词框（左半段/右半段/整格的宽度天然不同）。"""

    def _fake(image, box, _recheck):
        rows = by_width.get(int(box[2]))
        if rows is None:
            return []
        return [
            {"text": text, "box": [box[0] + dx, box[1], dw, box[3]], "confidence": conf}
            for text, dx, dw, conf in rows
        ]

    monkeypatch.setattr(R, "_recheck", _fake)


# ── A1：图标列槽位 ──────────────────────────────────────────────────────


def test_icon_slot_strips_prefix_when_recheck_matches_tail():
    """`8往来对象`：同列 ≥3 行有图标槽 → 复检得 `往来对象` → 剥掉 `8`。"""
    img = _canvas(240, 120)
    texts = []
    for label, y in [("品物理建模", 4), ("品资源管理", 44), ("8往来对象", 84)]:
        _block(img, 4, y, 14, 18, 40)          # 图标
        _block(img, 30, y + 2, 60, 16, 60)     # 正文
        texts.append({"text": label, "box": [2, y, 130, 24]})
    core_fixed = R.repair_icon_slots(
        texts, img, recheck=lambda _p: [
            {"text": "往来对象", "bbox": [60, 168, 120, 36], "confidence": 0.95}
        ],
        evidence=core._leading_icon_evidence, blob_of=core._leading_blob,
    )
    assert core_fixed == 1
    assert texts[2]["text"] == "往来对象"
    assert texts[2]["leading_icon"] is True
    # 前两行复检对不上后缀 → 一个字都不许动
    assert texts[0]["text"] == "品物理建模" and texts[1]["text"] == "品资源管理"


def test_cjk_head_without_column_repeat_is_left_alone():
    """`工艺建模` → 复检读成 `艺建模`（字体偏淡被丢字）：汉字首字且同列不重复 → 不剥。"""
    img = _canvas(240, 120)
    texts = []
    for label, width, y in [("品物理建模", 130, 4), ("品资源管理", 130, 44), ("工艺建模", 95, 84)]:
        _block(img, 4, y, 14, 18, 40)
        _block(img, 30, y + 2, 60, 16, 60)
        texts.append({"text": label, "box": [2, y, width, 24]})
    fixed = R.repair_icon_slots(
        texts, img,
        recheck=lambda _p: [{"text": "艺建模", "bbox": [60, 168, 120, 36], "confidence": 0.99}],
        evidence=core._leading_icon_evidence, blob_of=core._leading_blob,
    )
    assert fixed == 0
    assert [t["text"] for t in texts] == ["品物理建模", "品资源管理", "工艺建模"]


# ── A2：同列跨行模板 → 驳回假位图 ───────────────────────────────────────


def _two_row_table(with_text_in_op_column=True):
    """三行数据表；操作列宽 65，前两行是文本、第三行被两块图标片占据。"""
    img = _canvas(400, 130)
    texts = [
        {"text": "物料一", "box": [10, 10, 60, 20]},
        {"text": "在用", "box": [120, 10, 40, 20]},
        {"text": "物料二", "box": [10, 50, 60, 20]},
        {"text": "停用", "box": [120, 50, 40, 20]},
        {"text": "物料三", "box": [10, 90, 60, 20]},
        {"text": "在用", "box": [120, 90, 40, 20]},
    ]
    if with_text_in_op_column:
        texts.append({"text": "编辑 删除", "box": [230, 10, 80, 20]})
        texts.append({"text": "编辑 删除", "box": [230, 50, 80, 20]})
    for x in (230, 265):
        _block(img, x, 92, 30, 16, 40)   # 第三行操作列：两块图标片
    assets = [
        {"kind": "icon", "box": [230, 92, 30, 16]},
        {"kind": "icon", "box": [265, 92, 30, 16]},
    ]
    return img, texts, assets


def test_reclaim_cell_when_same_column_is_text_elsewhere(monkeypatch):
    """同列前两行是 `编辑 删除`、第三行被切成图标片 → 复检同形后驳回切片并补文。"""
    img, texts, assets = _two_row_table()
    _stub_recheck(monkeypatch, {65: [("编辑", 2, 26, 0.99), ("删除", 37, 26, 0.99)]})

    out = R.reclaim_fake_bitmap_cells(texts, assets, img, recheck=lambda _p: [])

    assert out["cells"] == 1
    assert out["assets"] == 2          # 两块假切片都被驳回
    assert assets == []                # 同一片像素不能又当图又当字
    recovered = [t for t in texts if t.get("recovered")]
    assert len(recovered) == 1 and recovered[0]["text"] == "编辑 删除"


def test_real_image_column_is_never_reclaimed(monkeypatch):
    """真实图片列（每一行都是切片、没有一行文字）：拿不到模板就一个字都不补。"""
    img, texts, assets = _two_row_table(with_text_in_op_column=False)
    _stub_recheck(monkeypatch, {65: [("编辑", 2, 26, 0.99), ("删除", 37, 26, 0.99)]})

    out = R.reclaim_fake_bitmap_cells(texts, assets, img, recheck=lambda _p: [])

    assert out["cells"] == 0 and out["assets"] == 0
    assert len(assets) == 2


def test_fragment_shape_is_rejected(monkeypatch):
    """复检读成碎片（`口` 这类单字）或与同列不同形：不补、不驳回。"""
    img, texts, assets = _two_row_table()
    _stub_recheck(monkeypatch, {65: [("编辑", 2, 26, 0.99), ("口", 37, 12, 0.99)]})

    out = R.reclaim_fake_bitmap_cells(texts, assets, img, recheck=lambda _p: [])

    assert out["cells"] == 0 and out["assets"] == 0


def test_reclaim_skips_cell_that_already_has_text(monkeypatch):
    """这一格本来就有文字（图标是独立切片）：再补一遍会把同一句话写两次。"""
    img, texts, assets = _two_row_table()
    texts.append({"text": "删除", "box": [240, 90, 40, 20]})
    _stub_recheck(monkeypatch, {65: [("编辑", 2, 26, 0.99), ("删除", 37, 26, 0.99)]})

    out = R.reclaim_fake_bitmap_cells(texts, assets, img, recheck=lambda _p: [])

    assert out["cells"] == 0


# ── A3：行内空缝 + 半段自证 ─────────────────────────────────────────────


def _gap_line(text, first_w, gap_w, box_w, line_h=30):
    """一行两段墨迹，中间留 gap_w 的空白。返回 (图, 文本, 左半段的裁框宽度)。"""
    img = _canvas(box_w + 6, line_h + 12)
    _block(img, 4, 6, first_w, line_h - 8, 40)
    _block(img, 4 + first_w + gap_w, 6, 60, line_h - 8, 40)
    texts = [{"text": text, "box": [2, 3, box_w, line_h]}]
    wide, _line_h = R._wide_gaps(img, texts[0]["box"])
    return img, texts, (wide[0][0] if wide else 0)


def test_word_gap_inserted_when_left_half_self_proves(monkeypatch):
    """`模型广场ACCTOKEN`：左半复检恰好是前缀 → 在切口处补一个空格。"""
    img, texts, left_w = _gap_line("模型广场ACCTOKEN", 60, 12, 200)
    _stub_recheck(monkeypatch, {left_w: [("模型广场", 0, 58, 0.99)]})

    assert R.repair_word_gaps(texts, img, recheck=lambda _p: []) == 1
    assert texts[0]["text"] == "模型广场 ACCTOKEN"


def test_single_char_prefix_is_never_spaced(monkeypatch):
    """`Q附近钟点工`：左半只有一个词符 → 拒绝（防空插 `Q 附近钟点工`）。"""
    img, texts, left_w = _gap_line("Q附近钟点工", 14, 12, 200)
    _stub_recheck(monkeypatch, {left_w: [("Q", 0, 12, 0.99)]})

    assert R.repair_word_gaps(texts, img, recheck=lambda _p: []) == 0
    assert texts[0]["text"] == "Q附近钟点工"


def test_punctuation_between_cut_is_rejected(monkeypatch):
    """`corner（rc_worst`：切口中间夹着括号 → 那是括号里的新词，不是漏空格。"""
    img, texts, left_w = _gap_line("corner（rc_worst", 52, 12, 200)
    _stub_recheck(monkeypatch, {left_w: [("corner", 0, 52, 0.99)]})

    assert R.repair_word_gaps(texts, img, recheck=lambda _p: []) == 0
    assert texts[0]["text"] == "corner（rc_worst"


def test_wide_break_is_not_a_space(monkeypatch):
    """缝宽 ≥0.8×字高（破折号/分隔线）不算空格：`StarRC——三个工具` 不动。"""
    img, texts, left_w = _gap_line("StarRC一一三个工具", 60, 34, 240)
    _stub_recheck(monkeypatch, {left_w: [("StarRC", 0, 58, 0.99)]})

    assert R.repair_word_gaps(texts, img, recheck=lambda _p: []) == 0
    assert texts[0]["text"] == "StarRC一一三个工具"


def test_narrow_gap_needs_both_halves_to_agree(monkeypatch):
    """窄缝（0.22~0.32 字高）只认左右切口一致；右侧对不上就不动。"""
    img, texts, left_w = _gap_line("三种RC提取结果", 40, 6, 200)
    _stub_recheck(monkeypatch, {left_w: [("三种", 0, 38, 0.99)]})

    assert R.repair_word_gaps(texts, img, recheck=lambda _p: []) == 0
    assert texts[0]["text"] == "三种RC提取结果"


@pytest.mark.parametrize("text", ["DeepSeek", "JavaScript", "TypeScript", "GitHub", "iPhone", "MySQL"])
def test_camel_brand_is_never_spaced(monkeypatch, text):
    """合法单驼峰专名：原图里没有宽空白 → 像素层就过不了第一关。"""
    img = _canvas(220, 40)
    _block(img, 4, 8, 180, 22, 40)
    texts = [{"text": text, "box": [2, 4, 190, 30]}]
    _stub_recheck(monkeypatch, {180: [(text, 0, 178, 0.99)]})

    assert R.repair_word_gaps(texts, img, recheck=lambda _p: []) == 0
    assert texts[0]["text"] == text


def test_latin_gap_without_cjk_anchor_is_skipped(monkeypatch):
    """`ctrl+k`：全行没有可标定的 CJK↔拉丁 空格 → 拉丁内部的宽缝一律不动。"""
    img, texts, left_w = _gap_line("ctrl+k", 30, 12, 200)
    _stub_recheck(monkeypatch, {left_w: [("ctr", 0, 28, 0.99)]})

    assert R.repair_word_gaps(texts, img, recheck=lambda _p: []) == 0
    assert texts[0]["text"] == "ctrl+k"


def test_latin_gap_uses_cjk_space_as_ruler(monkeypatch):
    """同行已有 `模型|ABC` 这种只可能是空格的缝 → 用它的宽度标定 `ABC|DEF`。"""
    img = _canvas(210, 42)
    _block(img, 4, 6, 40, 22, 40)     # 模型
    _block(img, 58, 6, 40, 22, 40)    # ABC
    _block(img, 112, 6, 40, 22, 40)   # DEF
    texts = [{"text": "模型ABCDEF", "box": [2, 3, 200, 30]}]
    _stub_recheck(monkeypatch, {42: [("模型", 0, 40, 0.99)], 96: [("模型ABC", 0, 84, 0.99)]})

    assert R.repair_word_gaps(texts, img, recheck=lambda _p: []) == 1
    assert texts[0]["text"] == "模型 ABC DEF"
