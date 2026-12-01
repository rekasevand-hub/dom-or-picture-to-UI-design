"""v2.0.1 切片保真：坐标轴刻度吸收 + 角标（热门）粘连处理。

两条都只改感知切片（零 Token、纯确定性），因此全部断言都落在函数级：
- `_absorb_axis_labels`：图表左/顶刻度必须吸回切片，页面别处的时间戳不许吸；
- `_is_badge_text_box` / `_contains_readable_text`：图标上的"热门"不算含字按钮；
- `_erase_badge_overlay`：角标像素抹成底色，图标像素不动。
"""

from __future__ import annotations

import numpy as np
import pytest

from src.hybrid import core


def _text(box, text):
    return {"box": list(box), "text": text}


# ── 坐标轴刻度吸收 ───────────────────────────────────────────────────────


def test_absorb_left_axis_label_expands_box() -> None:
    """`500` 压在切片左缘：切片要往左长到能容下整串数字。"""
    box = [1936, 432, 480, 320]
    texts = [_text([1918, 495, 49, 29], "500")]
    out = core._absorb_axis_labels(box, texts, (2544, 1336))
    assert out[0] <= 1918, out
    assert out[1] == box[1], "只有左缘需要长"
    assert out[0] + out[2] == box[0] + box[2], "右缘不许动"


def test_absorb_top_axis_label_expands_up_and_left() -> None:
    """`1000` 在切片上方且更靠左：顶边与左缘要一起放宽。"""
    box = [1915, 432, 480, 320]
    texts = [_text([1904, 345, 62, 33], "1000")]
    out = core._absorb_axis_labels(box, texts, (2544, 1336))
    assert out[1] <= 345, out
    assert out[0] <= 1904, out


def test_absorb_ignores_far_away_timestamp() -> None:
    """页面别处的时间戳（`16:54`）不是这张图的刻度，绝不能把整块区域吸进来。"""
    box = [1840, 1015, 416, 297]
    texts = [_text([309, 965, 45, 19], "16:54")]
    out = core._absorb_axis_labels(box, texts, (2544, 1336))
    assert out == box


def test_absorb_ignores_cjk_and_big_text() -> None:
    box = [1000, 400, 400, 300]
    texts = [
        _text([980, 480, 60, 28], "家装服务"),      # 汉字：不是刻度
        _text([960, 410, 120, 60], "12345"),        # 太大：是标题不是刻度
    ]
    assert core._absorb_axis_labels(box, texts, (2544, 1336)) == box


def test_absorb_respects_neighbour_overlap() -> None:
    """吸收后会压到隔壁卡片时，宁可放弃吸收。"""
    box = [700, 400, 400, 300]
    neighbour = [600, 400, 120, 300]
    out = core._absorb_axis_labels(
        box, [_text([660, 480, 40, 24], "1,000")], (2544, 1336), [neighbour]
    )
    assert out == box


# ── 角标识别与抹除 ───────────────────────────────────────────────────────


def test_badge_detected_on_icon_scale_asset() -> None:
    box = [1827, 715, 105, 90]                     # 家电维修：105×90 图标
    assert core._is_badge_text_box(box, _text([1882, 724, 48, 31], "热门")) is True


def test_badge_not_detected_on_illustration_text() -> None:
    """148×119 的插画里"涨薪"是画作内容，不是角标——抹掉会擦出白块。"""
    box = [140, 349, 148, 119]
    assert core._is_badge_text_box(box, _text([209, 360, 56, 30], "涨薪")) is False


def test_badge_not_detected_for_numeric_tick() -> None:
    box = [1827, 715, 105, 90]
    assert core._is_badge_text_box(box, _text([1830, 720, 40, 24], "500")) is False


def test_contains_readable_text_ignores_badge() -> None:
    """家具维修（95×78）曾被"热门"误判成含字按钮而整枚被吞。"""
    box = [2075, 715, 95, 78]
    texts = [_text([2119, 724, 52, 31], "热门")]
    assert core._contains_readable_text(box, texts) is False

    # 真·含字按钮（文字占满整块）仍然要被挡掉
    button = [100, 700, 120, 44]
    assert core._contains_readable_text(button, [_text([108, 708, 100, 30], "立即充值")]) is True


# ── 切片流水线：角标不再进 PNG，且漏切的图标回来了 ─────────────────────


def test_extract_assets_keeps_badged_icon_with_badge_pixels(tmp_path) -> None:
    """一枚带"热门"角标的图标：切出来、角标像素原样保留、并登记 baked_badges。"""
    import cv2

    image = np.full((420, 420, 3), 255, np.uint8)
    cv2.circle(image, (110, 190), 32, (30, 120, 220), -1)         # 图标主体
    for y in range(166, 216, 10):
        cv2.line(image, (84, y), (136, y), (255, 255, 255), 3)    # 内部笔画：制造边缘
    image[156:180, 126:178] = (226, 58, 44)                       # 角标胶囊
    texts = [
        _text([126, 158, 52, 20], "热门"),
        _text([80, 240, 90, 22], "家电维修"),
    ]
    records = core._extract_asset_crops(
        image, [t["box"] for t in texts], tmp_path, (420, 420), texts=texts
    )
    icon = [r for r in records if r["width"] >= 70 and r["height"] >= 55]
    assert icon, records
    assert icon[0].get("baked_badges") == ["热门"]
    crop = core.imread_unicode(tmp_path / "assets" / icon[0]["path"].split("/")[-1])
    red = (crop[:, :, 0] > 180) & (crop[:, :, 1] < 110) & (crop[:, :, 2] < 100)
    assert not red.any(), "角标像素必须被抹干净"


# ── baked_badges：切片里已烘焙的短标签 ───────────────────────────────────


def test_baked_badge_detected_on_icon_and_illustration() -> None:
    icon = [1827, 715, 105, 90]
    assert core._baked_badge_texts(icon, [_text([1882, 724, 48, 31], "热门")]) == ["热门"]
    # 148×119 的插画里"涨薪"同样是像素（抹掉会擦出白块，所以只登记不抹除）
    illus = [140, 349, 148, 119]
    assert core._baked_badge_texts(illus, [_text([209, 360, 56, 30], "涨薪")]) == ["涨薪"]
    banner = [386, 349, 158, 107]
    assert core._baked_badge_texts(banner, [_text([416, 358, 106, 35], "免费发布")]) == ["免费发布"]


def test_baked_badge_ignores_long_text_and_partial_overlap() -> None:
    box = [140, 349, 148, 119]
    # 5 字：不是角标
    assert core._baked_badge_texts(box, [_text([150, 360, 110, 30], "家电维修中心")]) == []
    # 只有 40% 落在框内：不属于这张切片
    assert core._baked_badge_texts(box, [_text([400, 360, 100, 30], "热门")]) == []
    # 纯数字：刻度不是角标
    assert core._baked_badge_texts(box, [_text([160, 370, 40, 24], "500")]) == []


def test_strip_baked_badges_removes_only_exact_tokens() -> None:
    outline = [
        {"items": ["合租 ｜ 家电 ｜ 热门 ｜ 热门 ｜ 热门 ｜ 热门", "热门服务 ｜ 免费发布信息"]},
        {"items": ["涨薪 ｜ 免费发布"]},
    ]
    removed = core._strip_baked_badges(outline, {"热门": 4, "涨薪": 1, "免费发布": 1})
    assert removed == 6
    assert outline[0]["items"][0] == "合租 ｜ 家电"
    assert outline[0]["items"][1] == "热门服务 ｜ 免费发布信息", "长词/子串不许误伤"
    assert outline[1]["items"] == []


def test_strip_baked_badges_noop_without_counts() -> None:
    outline = [{"items": ["热门 ｜ 家电"]}]
    assert core._strip_baked_badges(outline, {}) == 0
    assert outline[0]["items"] == ["热门 ｜ 家电"]


def test_single_char_fragment_is_not_a_baked_badge() -> None:
    """单字（`源`）多半是 OCR 碎片，删掉会误伤真文案。"""
    assert core._baked_badge_texts([0, 658, 215, 179], [_text([100, 700, 20, 22], "源")]) == []
