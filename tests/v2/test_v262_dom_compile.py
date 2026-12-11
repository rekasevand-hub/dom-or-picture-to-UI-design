# -*- coding: utf-8 -*-
"""v2.6.2 DOM 编译器收口：隐藏子树 / 空内容伪元素成层 / 空文本清理。

`<details>` 与 `content-visibility:hidden` 的跳过发生在采集 JS 里（浏览器侧），
这里锁 Python 侧的三个可单测点：
1. 空内容装饰性伪元素只在"绝对定位 + 有 inset + 有尺寸 + 有绘制"时成层；
2. 有文字内容 / 无尺寸 / 全透明 / 非绝对定位 一律不成层（防 Tailwind 工具类垃圾层）；
3. 落盘前清理零宽空 TEXT，不动任何非空文本。
"""

from __future__ import annotations

import pytest

from src.app.services.som.direct_design import _drop_empty_texts
from src.app.services.structure.providers.dom import _pseudo_decoration


def _node(**kw):
    base = {"x": 400, "y": 99, "w": 2144, "h": 1236, "pageBg": "rgb(242, 242, 245)"}
    base.update(kw)
    return base


# ── 空内容装饰性伪元素 ──────────────────────────────────────────────

def _scroll_thumb():
    return {
        "content": '""',
        "display": "block",
        "position": "absolute",
        "backgroundColor": "rgb(183, 183, 185)",
        "backgroundImage": "none",
        "width": "16.1406px",
        "height": "33.5312px",
        "top": "0px",
        "right": "0px",
        "bottom": "1202.73px",
        "left": "2127.88px",
        "borderRadius": "0px 0px 0px 7.4531px",
        "borderColor": "rgb(0, 0, 0)",
        "borderWidth": "0px",
        "opacity": "1",
    }


def test_decorative_pseudo_becomes_layer():
    """t7 右上滚动滑块：`inset:0 0 auto auto` + 尺寸 + 底色 + 单角圆角。"""
    layer = _pseudo_decoration(_node(), _scroll_thumb(), "#f2f2f5", 2544, 1336)
    assert layer is not None
    assert layer["bbox"] == [2527, 99, 16, 33]
    assert layer["style"]["fillColor"] == "#b7b7b9"
    assert layer["style"]["borderRadiusCorners"] == [0, 0, 0, 7]


def test_pseudo_with_text_is_not_a_decoration():
    """有文字内容的伪元素走原有资产通道，不能重复成层。"""
    pseudo = _scroll_thumb()
    pseudo["content"] = '"删除"'
    assert _pseudo_decoration(_node(), pseudo, "#ffffff", 2544, 1336) is None


def test_pseudo_without_size_is_skipped():
    pseudo = _scroll_thumb()
    pseudo["width"] = "0px"
    assert _pseudo_decoration(_node(), pseudo, "#ffffff", 2544, 1336) is None


def test_transparent_pseudo_is_skipped():
    pseudo = _scroll_thumb()
    pseudo["backgroundColor"] = "rgba(0, 0, 0, 0)"
    pseudo["backgroundImage"] = "none"
    pseudo["borderWidth"] = "0px"
    assert _pseudo_decoration(_node(), pseudo, "#ffffff", 2544, 1336) is None


def test_non_absolute_pseudo_is_skipped():
    pseudo = _scroll_thumb()
    pseudo["position"] = "static"
    assert _pseudo_decoration(_node(), pseudo, "#ffffff", 2544, 1336) is None


def test_border_only_pseudo_is_a_layer():
    pseudo = _scroll_thumb()
    pseudo["backgroundColor"] = "rgba(0, 0, 0, 0)"
    pseudo["borderWidth"] = "2px"
    pseudo["borderColor"] = "rgb(223, 224, 234)"
    layer = _pseudo_decoration(_node(), pseudo, "#ffffff", 2544, 1336)
    assert layer is not None and layer["style"]["borderWidth"] == 2


# ── 空文本清理 ─────────────────────────────────────────────────────

def test_empty_text_is_dropped():
    elements = [
        {"type": "text", "text": "", "x": 400, "y": 99},
        {"type": "text", "text": "   ", "x": 500, "y": 99},
        {"type": "text", "text": "折线图", "x": 600, "y": 99},
        {"type": "container", "text": "", "x": 700, "y": 99},
    ]
    kept, dropped = _drop_empty_texts(elements)
    assert dropped == 2
    assert [el.get("text") for el in kept] == ["折线图", ""]


def test_non_text_elements_never_dropped():
    elements = [{"type": "image", "text": ""}, {"type": "container", "text": ""}]
    kept, dropped = _drop_empty_texts(elements)
    assert dropped == 0 and len(kept) == 2


@pytest.mark.parametrize("text", ["A", "0", "…", "·"])
def test_visible_text_kept(text):
    kept, dropped = _drop_empty_texts([{"type": "text", "text": text}])
    assert dropped == 0 and kept[0]["text"] == text
