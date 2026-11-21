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
                    "type": str(node.get("type") or ""),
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
    consumed: dict[str, set[int]] = {}
    entries: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    for position, element in enumerate(design.get("elements") or []):
        if not isinstance(element, Mapping):
            continue
        name = str(element.get("name") or "")
        if not name or name not in index:
            continue
        bucket = index[name]
        # 同名节点不止一个（控件 = 底框 + 文字、同 class 的 td/标签）。按顺序硬配会把
        # 按钮的文字当成按钮本身：x/y 多出一个 padding、宽高各少两倍 padding，于是
        # 每个控件都被判成"漂移 + 塌缩"——实测 18 条全错、校准后反而 -8.5 分。
        # 这里的配法：① 类型要对得上（文本元素只配 TEXT，其它只配非 TEXT）；
        # ② 在候选里挑**离设计稿几何最近**的那个（确定性：距离相同取文档序在前）。
        used = consumed.setdefault(name, set())
        candidates = [
            (position_in_bucket, item)
            for position_in_bucket, item in enumerate(bucket)
            if position_in_bucket not in used
        ]
        if not candidates:
            skipped.append({"node": name, "reason": "readback-extra-name"})
            continue
        want_text = str(element.get("type") or "").lower() == "text"
        typed = [
            item
            for item in candidates
            if (item[1].get("type") == "TEXT") == want_text
            or not item[1].get("type")
        ]
        pool = typed or candidates
        anchor_x = _number(element.get("x"))
        anchor_y = _number(element.get("y"))
        position_in_bucket, measured = min(
            pool,
            key=lambda item: (
                abs(item[1]["x"] - anchor_x) + abs(item[1]["y"] - anchor_y),
                item[0],
            ),
        )
        used.add(position_in_bucket)
        truth = _dom_geometry(dom_nodes, element.get("domIndex"))
        if truth is None:
            continue
        current = {
            "x": _number(element.get("x")),
            "y": _number(element.get("y")),
            "w": _number(element.get("width")),
            "h": _number(element.get("height")),
        }
        # 漂移 = 回读 − **设计稿当前值**（不是 DOM 真值）。设计稿允许故意偏离 DOM
        # （逃生舱外扩 4px、控件文字居中留给字形盒），拿 DOM 当基准会把"我们说好的
        # 偏离"当成漂移来修，越修越偏——实测第一版校准 18 条全错、整页 -8.5 分。
        drift_x = measured["x"] - current["x"]
        drift_y = measured["y"] - current["y"]
        drift_w = measured["w"] - current["w"]
        drift_h = measured["h"] - current["h"]
        change: dict[str, Any] = {}
        reasons: list[str] = []
        textual = str(element.get("type") or "").lower() in {"text", "button", "input"}
        if not textual and (abs(drift_x) > tolerance or abs(drift_y) > tolerance):
            if abs(drift_x) > max_shift or abs(drift_y) > max_shift:
                skipped.append(
                    {
                        "node": name,
                        "reason": "shift-over-limit",
                        "dx": round(drift_x, 2),
                        "dy": round(drift_y, 2),
                    }
                )
            elif abs(truth["x"] - current["x"]) > tolerance or abs(
                truth["y"] - current["y"]
            ) > tolerance:
                # 只有"设计稿自己就和 DOM 不一致"才动设计稿；否则这是发射端的偏移，
                # 改设计稿只会把已经正确的东西推歪。
                change["x"] = truth["x"]
                change["y"] = truth["y"]
                reasons.append("coordinate-drift")
            else:
                skipped.append(
                    {
                        "node": name,
                        "reason": "emitter-drift-only",
                        "dx": round(drift_x, 2),
                        "dy": round(drift_y, 2),
                    }
                )
        if not textual and (drift_w < -COLLAPSE_MIN_PX or drift_h < -COLLAPSE_MIN_PX):
            # 发丝线（1~2px 分隔线）永远不做尺寸修正：它的"塌缩"多半是配到了同名容器，
            # 一改就把 1px 的线画成整块面板（实测把顶栏盖掉 69px）。
            if current["h"] > 4 and current["w"] > 4:
                target_w = max(truth["w"], current["w"])
                target_h = max(truth["h"], current["h"])
                if (
                    abs(target_w - current["w"]) > tolerance
                    or abs(target_h - current["h"]) > tolerance
                ):
                    change["width"] = target_w
                    change["height"] = target_h
                    reasons.append("container-collapse")
        single_line = int(element.get("textEmLines") or 0) == 1
        box_is_one_line = current["h"] <= _line_height(element) * WRAP_RATIO
        if (
            single_line
            and box_is_one_line
            and measured["h"] >= _line_height(element) * WRAP_RATIO
        ):
            target_w = max(truth["w"], current["w"])
            if abs(target_w - current["w"]) > tolerance:
                change["width"] = target_w
            change["singleLine"] = True
            reasons.append("unexpected-wrap")
        if not reasons:
            continue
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
                    "dx": round(drift_x, 2),
                    "dy": round(drift_y, 2),
                    "dw": round(drift_w, 2),
                    "dh": round(drift_h, 2),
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
