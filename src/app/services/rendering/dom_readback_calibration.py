# -*- coding: utf-8 -*-
"""DOM → Figma 的「数字标尺」确定性回读校准（零 Token、零 VLM）。

为什么需要它
------------
`--route dom` 的真值是浏览器自己的 `getBoundingClientRect()`（亚像素，`00_dom.json`），
发射端却由另一端重排：字体度量不同、Auto Layout 会挤、文本框会被自己的行宽撑限。
结果不是"画错了"，而是"画得偏了一点"——偏 1~3px 的坐标、被挤窄的容器、本该一行
却被二次折成两行的标题。这些偏差**不需要看像素也不需要模型**就能发现：把 Figma
回读的 `x/y/w/h` 和 DOM 真值逐节点相减，差值超阈值就是漂移。

判定与修法一一对应（只做能证明的修正，不猜）：
1. `coordinate-drift` —— |dx| 或 |dy| 超过容差。修：把坐标拉回 DOM 真值；
2. `container-collapse` —— 回读宽/高比 DOM 小得多。修：宽度/高度恢复成 DOM 值；
3. `unexpected-wrap` —— DOM 明确一行，回读高度却 ≥ 1.6 倍行高。修：标 `singleLine`
   并放宽到 DOM 盒宽（Figma 的 WIDTH_AND_HEIGHT 不会再折）。

三条闸门保证"确定性"：
- 位移上限 `max_shift`：超过就只记不动（多半是节点配错，不是漂移）；
- 只认名字配对成功的节点：配对不上的绝不按顺序硬套；
- 同一份输入跑两遍，第二遍必须产出空计划（见单测 `test_idempotent`）。
"""

from __future__ import annotations

from typing import Any, Mapping

CALIBRATION_SCHEMA_VERSION = "dom-readback-calibration/1.0"
DEFAULT_TOLERANCE = 1.0
DEFAULT_MAX_SHIFT = 24.0
# 容器塌缩阈值：小于这么多像素的差是取整噪声，不是 Auto Layout 挤窄。
COLLAPSE_MIN_PX = 4.0
# 意外折行的判据：回读高度超过行高这么多倍，就认为多排了一行。
WRAP_RATIO = 1.6


def _number(value: Any, default: float = 0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def readback_index(
    readback: Mapping[str, Any] | None,
    origin: tuple[float, float] = (0.0, 0.0),
) -> dict[str, list[dict[str, float]]]:
    """回读树 → {图层名: [{x,y,w,h}, ...]}（画布坐标 = absolute − 画板原点）。

    同名节点会有多个（同一 class 的 td、重复的标签），所以按列表存、按顺序消耗；
    调用方只取"第一个还没被配走的"。
    """
    index: dict[str, list[dict[str, float]]] = {}
    if not isinstance(readback, Mapping):
        return index

    def visit(node: Mapping[str, Any]) -> None:
        name = str(node.get("name") or "")
        box = node.get("absolute")
        if name and isinstance(box, Mapping):
            index.setdefault(name, []).append(
                {
                    "x": _number(box.get("x")) - origin[0],
                    "y": _number(box.get("y")) - origin[1],
                    "w": _number(box.get("width") or node.get("width")),
                    "h": _number(box.get("height") or node.get("height")),
                }
            )
        for child in node.get("children") or []:
            if isinstance(child, Mapping):
                visit(child)

    for child in readback.get("children") or []:
        if isinstance(child, Mapping):
            visit(child)
    return index


def _dom_geometry(dom_nodes: list[dict], index: Any) -> dict[str, float] | None:
    if not isinstance(index, int) or not 0 <= index < len(dom_nodes):
        return None
    node = dom_nodes[index]
    try:
        return {
            "x": float(node["x"]),
            "y": float(node["y"]),
            "w": float(node["w"]),
            "h": float(node["h"]),
        }
    except (KeyError, TypeError, ValueError):
        return None


def _line_height(element: Mapping[str, Any]) -> float:
    style = element.get("style") if isinstance(element.get("style"), Mapping) else {}
    height = _number(style.get("lineHeight"))
    if height > 0:
        return height
    return _number(style.get("fontSize")) * 1.2


def plan_calibration(
    design: Mapping[str, Any],
    dom_nodes: list[dict],
    readback: Mapping[str, Any] | None,
    *,
    origin: tuple[float, float] = (0.0, 0.0),
    tolerance: float = DEFAULT_TOLERANCE,
    max_shift: float = DEFAULT_MAX_SHIFT,
) -> dict[str, Any]:
    """产出校准计划（不修改 design）。返回可直接落盘的 JSON。"""
    index = readback_index(readback, origin)
    consumed: dict[str, int] = {}
    entries: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    for position, element in enumerate(design.get("elements") or []):
        if not isinstance(element, Mapping):
            continue
        name = str(element.get("name") or "")
        if not name or name not in index:
            continue
        bucket = index[name]
        cursor = consumed.get(name, 0)
        if cursor >= len(bucket):
            skipped.append({"node": name, "reason": "readback-extra-name"})
            continue
        consumed[name] = cursor + 1
        measured = bucket[cursor]
        truth = _dom_geometry(dom_nodes, element.get("domIndex"))
        if truth is None:
            continue
        current = {
            "x": _number(element.get("x")),
            "y": _number(element.get("y")),
            "w": _number(element.get("width")),
            "h": _number(element.get("height")),
        }
        dx = measured["x"] - truth["x"]
        dy = measured["y"] - truth["y"]
        dw = measured["w"] - truth["w"]
        dh = measured["h"] - truth["h"]
        change: dict[str, Any] = {}
        reasons: list[str] = []
        if abs(dx) > tolerance or abs(dy) > tolerance:
            if abs(dx) > max_shift or abs(dy) > max_shift:
                skipped.append(
                    {"node": name, "reason": "shift-over-limit", "dx": dx, "dy": dy}
                )
            else:
                change["x"] = truth["x"]
                change["y"] = truth["y"]
                reasons.append("coordinate-drift")
        if dw < -COLLAPSE_MIN_PX or dh < -COLLAPSE_MIN_PX:
            change["width"] = max(truth["w"], current["w"])
            change["height"] = max(truth["h"], current["h"])
            reasons.append("container-collapse")
        single_line = int(element.get("textEmLines") or 0) == 1
        if single_line and measured["h"] >= _line_height(element) * WRAP_RATIO:
            change["width"] = max(truth["w"], measured["w"])
            change["singleLine"] = True
            reasons.append("unexpected-wrap")
        if not reasons:
            continue
        # 设计稿本来就和 DOM 真值一致（偏差只出现在回读侧）：改设计稿没有意义，
        # 如实记为 already-correct，交给下游判断要不要 detach Auto Layout。
        effective = {
            key: value
            for key, value in change.items()
            if key == "singleLine"
            or abs(
                float(value)
                - float(current.get("w" if key == "width" else "h" if key == "height" else key) or 0)
            )
            >= 0.5
        }
        if not effective:
            skipped.append({"node": name, "reason": "already-correct"})
            continue
        entries.append(
            {
                "elementIndex": position,
                "node": name,
                "elementId": str(element.get("id") or ""),
                "reasons": reasons,
                "measured": measured,
                "truth": truth,
                "before": current,
                "after": {**current, **change},
                "delta": {
                    "dx": round(dx, 2),
                    "dy": round(dy, 2),
                    "dw": round(dw, 2),
                    "dh": round(dh, 2),
                },
            }
        )
    return {
        "schema_version": CALIBRATION_SCHEMA_VERSION,
        "tolerance": tolerance,
        "maxShift": max_shift,
        "counts": {
            "compared": sum(
                1
                for element in design.get("elements") or []
                if isinstance(element, Mapping)
                and str(element.get("name") or "") in index
            ),
            "changes": len(entries),
            "skipped": len(skipped),
            "byReason": {
                reason: sum(1 for entry in entries if reason in entry["reasons"])
                for reason in (
                    "coordinate-drift",
                    "container-collapse",
                    "unexpected-wrap",
                )
            },
        },
        "entries": entries,
        "skipped": skipped[:20],
    }


def apply_calibration(design: dict, plan: Mapping[str, Any]) -> int:
    """把计划写回设计稿；返回真正改动的节点数。每个节点留 `calibrated` 审计字段。"""
    elements = design.get("elements") or []
    applied = 0
    for entry in plan.get("entries") or []:
        position = entry.get("elementIndex")
        if not isinstance(position, int) or not 0 <= position < len(elements):
            continue
        element = elements[position]
        if not isinstance(element, dict):
            continue
        after = entry.get("after") or {}
        before = entry.get("before") or {}
        changed = False
        for key in ("x", "y", "width", "height"):
            value = after.get(key)
            if not isinstance(value, (int, float)):
                continue
            # 与**元素当前值**比，而不是与计划里的 before 比：同一份计划被套第二次时
            # 目标值已经落地，这里必须返回 0（幂等，见 test_apply_is_idempotent）。
            current = _number(element.get(key))
            if abs(float(value) - current) >= 0.5:
                element[key] = int(round(float(value)))
                changed = True
        if after.get("singleLine") and not element.get("singleLine"):
            element["singleLine"] = True
            changed = True
        if changed:
            element["calibrated"] = {
                "reasons": list(entry.get("reasons") or []),
                "before": dict(before),
                "delta": dict(entry.get("delta") or {}),
            }
            applied += 1
    return applied


def calibrate_design(
    design: dict,
    dom_nodes: list[dict],
    readback: Mapping[str, Any] | None,
    *,
    origin: tuple[float, float] = (0.0, 0.0),
    tolerance: float = DEFAULT_TOLERANCE,
    max_shift: float = DEFAULT_MAX_SHIFT,
) -> dict[str, Any]:
    """一步到位：算计划 → 写回 → 返回计划（含 applied 计数）。"""
    plan = plan_calibration(
        design,
        dom_nodes,
        readback,
        origin=origin,
        tolerance=tolerance,
        max_shift=max_shift,
    )
    plan["applied"] = apply_calibration(design, plan)
    return plan
