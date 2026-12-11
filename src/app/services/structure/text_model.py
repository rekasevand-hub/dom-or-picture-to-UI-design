from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

TEXT_MODEL_SCHEMA_VERSION = "dom-text-model/1.0"

_TEXT_ROLES = {
    "paragraph",
    "heading",
    "button-label",
    "input-value",
    "list-marker",
    "caption",
}
_INLINE_TAGS = {
    "a",
    "abbr",
    "b",
    "cite",
    "code",
    "em",
    "i",
    "kbd",
    "label",
    "mark",
    "s",
    "small",
    "span",
    "strong",
    "sub",
    "sup",
    "u",
    "var",
}
_STYLE_KEYS = (
    "fontSize",
    "fontWeight",
    "fontStyle",
    "fontFamily",
    "lineHeight",
    "letterSpacing",
    "textDecorationLine",
    "textColor",
    "color",
)


def _source_id(index: int, node: Mapping[str, Any]) -> str:
    for key in ("id", "domId", "sourceId"):
        value = node.get(key)
        if value is not None and str(value).strip():
            return str(value)
    return str(index)


def _source_index(node: Mapping[str, Any], fallback: int) -> int:
    value = node.get("domIndex")
    if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
        return value
    return fallback


def _parent_index(node: Mapping[str, Any]) -> int | None:
    value = node.get("pIdx")
    if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
        return value
    return None


def _normalized_style(node: Mapping[str, Any]) -> dict[str, Any]:
    source = node.get("style")
    style: dict[str, Any] = {}
    if isinstance(source, Mapping):
        style.update(source)
    for key in _STYLE_KEYS:
        value = node.get(key)
        if value not in (None, ""):
            target = "textColor" if key == "color" else key
            style[target] = value
    return style


def _normalize_run(
    run: Mapping[str, Any],
    *,
    block_index: int,
    fallback_style: Mapping[str, Any],
) -> dict[str, Any]:
    kind = str(run.get("kind") or "text")
    if kind not in {"text", "inline-image"}:
        kind = "text"
    style = dict(fallback_style)
    if isinstance(run.get("style"), Mapping):
        style.update({str(k): v for k, v in run["style"].items() if v not in (None, "")})
    text = str(run.get("text") or "")
    normalized: dict[str, Any] = {
        "kind": kind,
        "text": text,
        "style": style,
        "sourceIndex": block_index,
    }
    if kind == "inline-image":
        for key in ("assetSrc", "tag", "naturalWidth", "naturalHeight", "alt"):
            if run.get(key) not in (None, ""):
                normalized[key] = run[key]
    return normalized


def _role_for(index: int, nodes: Sequence[Mapping[str, Any]]) -> str:
    node = nodes[index]
    hint = str(node.get("textRoleHint") or "").strip()
    if hint in _TEXT_ROLES:
        return hint
    tag = str(node.get("tag") or "").lower()
    role = str(node.get("role") or "").lower()
    if tag in {"button"} or role == "button":
        return "button-label"
    if tag in {"input", "textarea"} or role in {"textbox", "searchbox"}:
        return "input-value"
    if tag in {"figcaption", "caption"}:
        return "caption"
    if tag == "li" and isinstance(node.get("listMarker"), Mapping):
        return "list-marker"

    current = _parent_index(node)
    seen: set[int] = set()
    while current is not None and 0 <= current < len(nodes) and current not in seen:
        seen.add(current)
        ancestor = nodes[current]
        ancestor_tag = str(ancestor.get("tag") or "").lower()
        ancestor_role = str(ancestor.get("role") or "").lower()
        if ancestor_tag in {"h1", "h2", "h3", "h4", "h5", "h6"} or (
            ancestor_role == "heading"
        ):
            return "heading"
        if ancestor_tag == "button" or ancestor_role == "button":
            return "button-label"
        current = _parent_index(ancestor)
    if tag in {"h1", "h2", "h3", "h4", "h5", "h6"} or role == "heading":
        return "heading"
    return "paragraph"


def _is_inline_node(node: Mapping[str, Any]) -> bool:
    display = str(node.get("display") or "").lower()
    tag = str(node.get("tag") or "").lower()
    return display in {"inline", "inline-block", "inline-flex"} or tag in _INLINE_TAGS


def _flat_text(node: Mapping[str, Any]) -> str:
    return "".join(str(node.get("text") or "").split())


def _runs_text(node: Mapping[str, Any]) -> str:
    runs = node.get("richRuns")
    if not isinstance(runs, list):
        return ""
    return "".join(
        "".join(str(run.get("text") or "").split())
        for run in runs
        if isinstance(run, Mapping)
    )


def _paints_own_box(node: Mapping[str, Any]) -> bool:
    """内联子元素自己画了底色/描边（小胶囊、彩色角标）→ 不能当纯文本吃掉。

    这类"chip"在视觉上是一块带字的色块，父级文本里往往**根本没有**它的字
    （`<span class="col">推广 <span class="pill">19个新会话</span></span>`）。
    一旦按"内联子节点"吞并，色块会只剩背景、文字整段消失。
    """
    bg = str(node.get("bg") or "").strip().lower()
    if bg and bg not in {"transparent", "none", "rgba(0, 0, 0, 0)", "rgba(0,0,0,0)"}:
        return True
    try:
        border = float(str(node.get("borderWidth") or "0").split()[0].rstrip("px") or 0)
    except ValueError:
        border = 0.0
    if border > 0:
        return True
    return bool(str(node.get("boxShadow") or "").strip())


def _accounts_for(ancestor: Mapping[str, Any], child: Mapping[str, Any]) -> bool:
    """父级渲染出来的文字里是否**真的包含**子节点的字。

    只有包含才算"被父级吸收"；否则吞并就是丢字——FluxWeaver/Gmail 那类
    `flex` 列里挂着一个独立徽章，父级 text 只有自己的那半句。
    """
    child_text = _flat_text(child)
    if not child_text:
        return True  # 无字节点（纯图标盒）不涉及丢字，按老规则处理
    return child_text in _flat_text(ancestor) or child_text in _runs_text(ancestor)


def _is_readable_text(node: Mapping[str, Any]) -> bool:
    """是否"人读的文字"（字母/数字/汉字）。

    纯符号字形（`▾` `‹` `›` `▣` `⌄`）与 emoji 是图标的替代品：放出来只会多一个
    字形不同的错位墨点，反而拉低相似度；它们在浏览器里本来就是"图标"，交给
    图标回填那条链处理更合理。所以只有带可读字符的节点才值得从父级里救回来。
    """
    return any(ch.isalnum() for ch in _flat_text(node))


def _ink_box(node: Mapping[str, Any]) -> tuple[float, float, float, float] | None:
    """节点文字的墨迹盒：优先 `textEmBox`（浏览器实测行框），退到 bbox。"""
    for key in ("textEmBox",):
        box = node.get(key)
        if isinstance(box, (list, tuple)) and len(box) == 4:
            try:
                return tuple(float(value) for value in box)  # type: ignore[return-value]
            except (TypeError, ValueError):
                pass
    try:
        return (
            float(node.get("x") or 0),
            float(node.get("y") or 0),
            float(node.get("w") or 0),
            float(node.get("h") or 0),
        )
    except (TypeError, ValueError):
        return None


def _symbol_contiguous_with_parent(
    node: Mapping[str, Any],
    parent_node: Mapping[str, Any],
) -> bool:
    """纯符号子节点是否紧贴父级文字的墨迹（属于"这行文字的一部分"）。

    `▾` `›` 这类图标字形在页面里就贴在父级文字行尾（`文档 ▾`），跟父级文字是
    同一段行内流，吞进父级是对的；但 `.select` 里的下拉箭头 `⌄` 被 flex 推到
    盒子最右端，与父级文字隔了几百像素——它其实是一个**独立可见元素**，
    按"图标替代品"吞掉就等于凭空丢字形（t8 两处 `⌄` 在 2544/1600 两个口径下
    都消失）。判据只看几何：竖向有重叠 + 横向间隙不超过两倍字号。
    """
    child = _ink_box(node)
    parent = _ink_box(parent_node)
    if child is None or parent is None:
        return True  # 量不到就按老行为（吞进去），不在没有证据时改判
    cx, cy, cw, ch = child
    px, py, pw, ph = parent
    if cw <= 0 or ch <= 0 or pw <= 0 or ph <= 0:
        return True
    overlap = min(cy + ch, py + ph) - max(cy, py)
    if overlap <= 0.5 * min(ch, ph):
        return False
    if cx >= px + pw:
        gap = cx - (px + pw)
    elif px >= cx + cw:
        gap = px - (cx + cw)
    else:
        gap = 0.0
    try:
        font_size = float(
            str(parent_node.get("fontSize") or "16px").replace("px", "") or 16
        )
    except (TypeError, ValueError):
        font_size = 16.0
    return gap <= 2.0 * max(font_size, 1.0)


def _is_inline_descendant(
    index: int,
    ancestor_index: int,
    nodes: Sequence[Mapping[str, Any]],
) -> bool:
    current = _parent_index(nodes[index])
    seen: set[int] = set()
    while (
        current is not None
        and current != ancestor_index
        and 0 <= current < len(nodes)
        and current not in seen
    ):
        seen.add(current)
        if not _is_inline_node(nodes[current]):
            return False
        current = _parent_index(nodes[current])
    return current == ancestor_index


def _has_inline_image(run: Mapping[str, Any], index: int) -> bool:
    tag = str(run.get("tag") or "").lower()
    return (
        str(run.get("kind") or "") == "inline-image"
        or bool(run.get("inlineImageBoundary"))
        or bool(run.get("assetSrc")) and tag in {"img", "svg"} and index >= 0
    )


def _text_bearing(node: Mapping[str, Any]) -> bool:
    if str(node.get("text") or ""):
        return True
    runs = node.get("richRuns")
    return isinstance(runs, list) and any(
        isinstance(run, Mapping)
        and (
            str(run.get("text") or "")
            or _has_inline_image(run, 0)
        )
        for run in runs
    )


def _measured_lines(node: Mapping[str, Any]) -> list[dict[str, Any]]:
    lines = node.get("textLines")
    if isinstance(lines, list):
        result = []
        for line in lines:
            if not isinstance(line, Mapping):
                continue
            text = str(line.get("text") or "")
            box = line.get("box")
            if not text:
                continue
            item: dict[str, Any] = {"text": text}
            if isinstance(box, (list, tuple)) and len(box) == 4:
                item["box"] = [int(value) for value in box]
            if isinstance(line.get("baseline"), Mapping):
                item["baseline"] = dict(line["baseline"])
            result.append(item)
        if result:
            return result
    try:
        measured_line_count = int(node.get("textEmLines") or 0)
    except (TypeError, ValueError):
        measured_line_count = 0
    box = node.get("textEmBox")
    text = str(node.get("text") or "")
    if (
        measured_line_count <= 1
        and isinstance(box, (list, tuple))
        and len(box) == 4
        and text
    ):
        line: dict[str, Any] = {
            "text": text,
            "box": [int(value) for value in box],
        }
        if isinstance(node.get("textBaseline"), Mapping):
            line["baseline"] = dict(node["textBaseline"])
        return [line]
    return []


def build_text_model(dom_nodes: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    nodes = list(dom_nodes)
    text_indices = {index for index, node in enumerate(nodes) if _text_bearing(node)}
    consumed_indices: set[int] = set()
    block_indices: list[int] = []

    for index in sorted(text_indices):
        node = nodes[index]
        parent = _parent_index(node)
        consumed_by_parent = False
        if parent is not None and parent in text_indices:
            parent_node = nodes[parent]
            if isinstance(parent_node.get("richRuns"), list) or _is_inline_node(node):
                consumed_by_parent = _is_inline_descendant(index, parent, nodes)
            # 两道否决（顺序即优先级）：
            # 1) 自己画了底色/描边——小胶囊、彩色角标，必须是独立图元；
            # 2) 父级文字里没有这几个字——吞掉就是丢字（父级只是 flex 列，不是富文本）。
            #    但只救"可读文字"：纯符号字形是图标替代品，放出来反而更不像。
            if consumed_by_parent and _paints_own_box(node):
                consumed_by_parent = False
            if (
                consumed_by_parent
                and _is_readable_text(node)
                and not _accounts_for(parent_node, node)
            ):
                consumed_by_parent = False
            # 3) 纯符号字形只救"贴着父级文字的那一个"：被布局推到远处、自成一块的
            #    符号是独立可见元素，吞掉就是丢字形（t8 `.select` 的下拉箭头 `⌄`）。
            if (
                consumed_by_parent
                and not _is_readable_text(node)
                and not _symbol_contiguous_with_parent(node, parent_node)
            ):
                consumed_by_parent = False
            if consumed_by_parent:
                consumed_indices.add(index)
        if not consumed_by_parent:
            block_indices.append(index)

    blocks: dict[str, dict[str, Any]] = {}
    for block_position, source_index in enumerate(block_indices):
        node = nodes[source_index]
        fallback_style = _normalized_style(node)
        runs: list[dict[str, Any]] = []
        raw_runs = node.get("richRuns")
        if isinstance(raw_runs, list) and raw_runs:
            for run in raw_runs:
                if isinstance(run, Mapping):
                    runs.append(
                        _normalize_run(
                            run,
                            block_index=source_index,
                            fallback_style=fallback_style,
                        )
                    )
        elif str(node.get("text") or ""):
            runs.append(
                {
                    "kind": "text",
                    "text": str(node["text"]),
                    "style": fallback_style,
                    "sourceIndex": source_index,
                }
            )

        for child_index in sorted(text_indices):
            child = nodes[child_index]
            if child_index == source_index:
                continue
            if _parent_index(child) != source_index:
                continue
            if _has_inline_image(child, child_index):
                runs.append(
                    {
                        "kind": "inline-image",
                        "text": "",
                        "style": _normalized_style(child),
                        "sourceIndex": child_index,
                        "assetSrc": child.get("assetSrc"),
                        "tag": child.get("tag"),
                    }
                )
            elif (
                isinstance(node.get("richRuns"), list)
                and _is_inline_node(child)
                and not _paints_own_box(child)
                and not (_is_readable_text(child) and not _accounts_for(node, child))
            ):
                consumed_indices.add(child_index)

        for child_index in sorted(consumed_indices):
            if child_index in text_indices and _is_inline_descendant(
                child_index, source_index, nodes
            ):
                consumed_indices.add(child_index)

        block_id = f"text-{block_position}"
        measured_lines = _measured_lines(node)
        measured_line_count = int(node.get("textEmLines") or 0)
        if measured_lines:
            measured_line_count = max(measured_line_count, len(measured_lines))
        if node.get("textBaseline") is not None and measured_line_count == 0:
            measured_line_count = 1
        source_fields = [
            key
            for key in (
                "tag",
                "role",
                "textRoleHint",
                "listMarker",
                "text",
                "richRuns",
                "textLines",
                "textBox",
                "textEmBox",
                "textBaseline",
                "pIdx",
            )
            if key in node
        ]
        block: dict[str, Any] = {
            "id": block_id,
            "sourceIndex": source_index,
            "sourceId": _source_id(source_index, node),
            "role": _role_for(source_index, nodes),
            "text": "".join(str(run.get("text") or "") for run in runs),
            "runs": runs,
            "measuredLines": measured_lines,
            "measuredLineCount": measured_line_count,
            "style": fallback_style,
            "sourceFields": source_fields,
        }
        for key in ("textBox", "textEmBox", "textBaseline", "listMarker"):
            value = node.get(key)
            if isinstance(value, Mapping):
                block[key] = dict(value)
            elif isinstance(value, (list, tuple)):
                block[key] = list(value)
            elif value is not None:
                block[key] = value
        blocks[block_id] = block

    inline_consumed_indices = sorted(consumed_indices)
    ordered_consumed = [
        _source_id(index, nodes[index])
        for index in inline_consumed_indices
    ]
    return {
        "schema_version": TEXT_MODEL_SCHEMA_VERSION,
        "blocks": blocks,
        "inlineConsumed": ordered_consumed,
        "inlineConsumedIndices": inline_consumed_indices,
    }
