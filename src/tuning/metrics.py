# -*- coding: utf-8 -*-
"""两条零成本质量指标：文本完整度 + 可编辑率。

`w30` 衡量的是"像素像不像"，在**大面积白底**的页面上会被稀释到几乎没有区分力：
一张把 2/3 文字做成位图、右半张表直接裁掉的稿子，像素分照样 93。

这两条指标不需要任何模型，只读 `12_design.json`：

- **文本完整度** `text_completeness`：设计树里所有**承载文字**的节点
  （`text` / `button` / `input` / `select` 等带 `text` 字段的元素）条数，
  相对 REF 的 OCR 文案条数的比例。缺字、把文字画进位图都会让它掉下去。
- **可编辑率** `editability`：`1 - IMG 节点占比`。位图逃生舱越多，交付给客户的
  稿子越"不可改"，这条是产品价值的直接度量。
"""

from __future__ import annotations

from typing import Any, Mapping

#: 承载文字的元素类型（用于文本完整度分母口径的说明，实际按 `text` 字段判断）。
TEXT_BEARING_TYPES = ("text", "button", "input", "select", "textarea", "label")


def _elements(design: Any) -> list[dict]:
    if isinstance(design, Mapping):
        raw = design.get("elements")
    else:
        raw = design
    return [item for item in (raw or []) if isinstance(item, dict)]


def text_bearing_count(design: Any) -> int:
    """设计树里有多少个**真的带字**的元素（含 button/input 等，不只是 type=text）。"""
    return sum(1 for element in _elements(design) if str(element.get("text") or "").strip())


def image_count(design: Any) -> int:
    """位图逃生舱节点数（`imageBase64` 或 `style.image`）。"""
    total = 0
    for element in _elements(design):
        if element.get("imageBase64") or (element.get("style") or {}).get("image"):
            total += 1
    return total


def text_completeness(design: Any, reference_texts: int) -> float:
    """带字节点数 ÷ REF 文案条数，封顶 1.0（多出来的是拆行，不算更好）。"""
    if reference_texts <= 0:
        return 1.0
    return round(min(1.0, text_bearing_count(design) / float(reference_texts)), 4)


def editability(design: Any) -> float:
    """`1 - 位图节点占比`；空设计返回 0。"""
    total = len(_elements(design))
    if total <= 0:
        return 0.0
    return round(1.0 - image_count(design) / float(total), 4)


def quality_report(design: Any, reference_texts: int) -> dict[str, Any]:
    """一次算全，供报告与验收表直接取用。"""
    elements = _elements(design)
    return {
        "elements": len(elements),
        "text_bearing": text_bearing_count(design),
        "images": image_count(design),
        "reference_texts": int(reference_texts),
        "text_completeness": text_completeness(design, reference_texts),
        "editability": editability(design),
    }


__all__ = [
    "TEXT_BEARING_TYPES",
    "editability",
    "image_count",
    "quality_report",
    "text_bearing_count",
    "text_completeness",
]
