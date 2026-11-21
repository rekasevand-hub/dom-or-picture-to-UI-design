# -*- coding: utf-8 -*-
"""DOM 路线基准页的同口径打分器（离线、确定性）。

为什么单独一支脚本
------------------
`--route dom` 的既有验收分散在三处：`00_route_quality.json`（资产覆盖）、
`figma_replay.py`（Figma 端均差）、`dom_visual_benchmark.py`（bundle 重放）。
它们都不回答"这一稿相对 DOM 真值到底偏在哪"：偏了哪个节点、偏了多少像素、
有几处本该单行的文本折成了两行。基准页要反复跑 Before/After，必须有**同一把尺子**。

度量口径与 `omni-cv` 封版一致：
- 真值 = Playwright 采集的 `00_screenshot.png`（浏览器渲染，不是人眼）；
- 被测 = `--rendered` 给的渲染图（默认 `render.png`，Figma 跑出来就是 `figma/export.png`）；
- `within30 = 100 - over30_pct`、`within15 = 100 - over15_pct`、`mean` 为全页平均绝对差。

几何漂移另算一条独立口径：
- 真值 = `00_dom.json` 的 `getBoundingClientRect()`（亚像素）；
- 被测 = `12_design.json` 的元素盒（发射前），或 `--readback` 的 Figma 回读树（发射后）；
- 按 `domIndex` 配对（回读树按图层名 + 顺序配对），逐节点记 `|dx|,|dy|,|dw|,|dh|`。

用法：
    python scripts/dom_bench_score.py --run output/bench_market_before
    python scripts/dom_bench_score.py --run output/run_x --rendered output/run_x/figma/export.png \
        --readback output/run_x/figma/readback.json --out output/bench_score_x.json
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

SCHEMA_VERSION = "dom-bench-score/1.0"
BAD_DELTA = 30
TIGHT_DELTA = 15


def _load_json(path: Path, default: Any) -> Any:
    if not path.is_file():
        return default
    return json.loads(path.read_text(encoding="utf-8"))


def _read_image(path: Path):
    import cv2

    image = cv2.imread(str(path))
    if image is None:
        raise FileNotFoundError(f"读不到图: {path}")
    return image


def _pixel_metrics(ref, rendered) -> dict[str, float]:
    """三条像素口径；与 pixel_metrics.compare_images 同源，只多算一条 within15。"""
    import cv2
    import numpy as np

    if rendered.shape[:2] != ref.shape[:2]:
        rendered = cv2.resize(
            rendered, (ref.shape[1], ref.shape[0]), interpolation=cv2.INTER_AREA
        )
    diff = np.abs(rendered.astype(np.int16) - ref.astype(np.int16))
    peak = diff.max(axis=2)
    gray = cv2.cvtColor(ref, cv2.COLOR_BGR2GRAY)
    ink = gray < 200
    total = float(peak.size)
    return {
        "mean": float(diff.mean()),
        "ink_mean": float(diff[..., 0][ink].mean()) if ink.any() else 0.0,
        "within30": round(100.0 - float((peak > BAD_DELTA).mean() * 100.0), 2),
        "within15": round(100.0 - float((peak > TIGHT_DELTA).mean() * 100.0), 2),
        "over30_pct": round(float((peak > BAD_DELTA).mean() * 100.0), 2),
        "ink_px": int(ink.sum()),
        "pixel_count": int(total),
        "resized_to_ref": bool(rendered.shape[:2] != ref.shape[:2]),
    }


# ── 几何漂移 ────────────────────────────────────────────────────────────────


def _dom_boxes(dom_nodes: list[dict]) -> dict[int, list[float]]:
    out = {}
    for index, node in enumerate(dom_nodes):
        try:
            out[index] = [
                float(node["x"]),
                float(node["y"]),
                float(node["w"]),
                float(node["h"]),
            ]
        except (KeyError, TypeError, ValueError):
            continue
    return out


def _design_boxes(design: dict) -> dict[int, list[float]]:
    out: dict[int, list[float]] = {}
    for element in design.get("elements") or []:
        if not isinstance(element, dict):
            continue
        index = element.get("domIndex")
        if not isinstance(index, int) or isinstance(index, bool):
            continue
        try:
            box = [
                float(element.get("x") or 0),
                float(element.get("y") or 0),
                float(element.get("width") or 0),
                float(element.get("height") or 0),
            ]
        except (TypeError, ValueError):
            continue
        # 同一 DOM 节点可能出多个元素（控件底框 + 文本、textRuns）：只认面积最大的那个
        # 作为该节点的几何代表，避免"底框对上了、文本偏了"被平均掉。
        previous = out.get(index)
        if previous is None or box[2] * box[3] > previous[2] * previous[3]:
            out[index] = box
    return out


def _readback_boxes(readback: dict, origin: tuple[float, float]) -> dict[str, list[float]]:
    """回读树 → {图层名: [x, y, w, h]}（画布坐标 = absolute - 画板原点）。"""
    boxes: dict[str, list[float]] = {}

    def visit(node: dict) -> None:
        if not isinstance(node, dict):
            return
        name = str(node.get("name") or "")
        absolute = node.get("absolute")
        if name and isinstance(absolute, dict):
            try:
                boxes[name] = [
                    float(absolute.get("x") or 0) - origin[0],
                    float(absolute.get("y") or 0) - origin[1],
                    float(absolute.get("width") or node.get("width") or 0),
                    float(absolute.get("height") or node.get("height") or 0),
                ]
            except (TypeError, ValueError):
                pass
        for child in node.get("children") or []:
            visit(child)

    for child in (readback or {}).get("children") or []:
        visit(child)
    return boxes


def _drift_pairs(pairs: list[tuple[list[float], list[float]]]) -> dict[str, Any]:
    """逐对（DOM 真值, 回读盒）算 |dx|/|dy|/|dw|/|dh| 的均值与最大值。"""
    if not pairs:
        return {"matched": 0, "mean_abs_dx": None, "max_abs_dx": None}
    per_axis: dict[str, list[float]] = {"dx": [], "dy": [], "dw": [], "dh": []}
    worst = []
    for index, (truth_box, measured_box) in enumerate(pairs):
        deltas = [measured_box[i] - truth_box[i] for i in range(4)]
        per_axis["dx"].append(abs(deltas[0]))
        per_axis["dy"].append(abs(deltas[1]))
        per_axis["dw"].append(abs(deltas[2]))
        per_axis["dh"].append(abs(deltas[3]))
        worst.append((max(abs(v) for v in deltas), index, [round(v, 1) for v in deltas]))
    worst.sort(reverse=True)
    report: dict[str, Any] = {"matched": len(pairs)}
    for axis, values in per_axis.items():
        report[f"mean_abs_{axis}"] = round(sum(values) / len(values), 2)
        report[f"max_abs_{axis}"] = round(max(values), 1)
    report["worst"] = [
        {"index": key, "delta": delta, "max_abs": round(score, 1)}
        for score, key, delta in worst[:5]
    ]
    return report


def _drift(
    truth: dict[Any, list[float]], measured: dict[Any, list[float]]
) -> dict[str, Any]:
    keys = sorted(set(truth) & set(measured), key=str)
    if not keys:
        return {"matched": 0, "mean_abs_dx": None, "max_abs_dx": None}
    per_axis: dict[str, list[float]] = {"dx": [], "dy": [], "dw": [], "dh": []}
    worst = []
    for key in keys:
        a, b = truth[key], measured[key]
        deltas = [b[0] - a[0], b[1] - a[1], b[2] - a[2], b[3] - a[3]]
        per_axis["dx"].append(abs(deltas[0]))
        per_axis["dy"].append(abs(deltas[1]))
        per_axis["dw"].append(abs(deltas[2]))
        per_axis["dh"].append(abs(deltas[3]))
        worst.append((max(abs(v) for v in deltas), key, [round(v, 1) for v in deltas]))
    worst.sort(reverse=True)
    report: dict[str, Any] = {"matched": len(keys)}
    for axis, values in per_axis.items():
        report[f"mean_abs_{axis}"] = round(sum(values) / len(values), 2)
        report[f"max_abs_{axis}"] = round(max(values), 1)
    report["worst"] = [
        {"key": str(key), "delta": delta, "max_abs": round(score, 1)}
        for score, key, delta in worst[:5]
    ]
    return report


# ── 意外折行 ────────────────────────────────────────────────────────────────


def _single_line_truth(dom_nodes: list[dict]) -> dict[int, float]:
    """DOM 里明确是单行的文本节点 → {domIndex: 行高}。

    判据只用浏览器自己的排版结果：`textEmLines == 1`（Range.getClientRects 的第一行
    行框计数），或 `textLines` 只有一行。老采集没有这两个字段时退回
    `white-space: nowrap`——那是作者显式声明的"不许折行"。
    """
    truth: dict[int, float] = {}
    for index, node in enumerate(dom_nodes):
        lines = node.get("textLines")
        if isinstance(lines, list) and len(lines) > 1:
            continue
        single = int(node.get("textEmLines") or 0) == 1
        if not single:
            single = str(node.get("whiteSpace") or "").lower() == "nowrap"
        if not single:
            continue
        try:
            line_height = float(str(node.get("lineHeight") or "0").replace("px", ""))
        except ValueError:
            line_height = 0.0
        truth[index] = line_height
    return truth


def _wrap_noise(design: dict, dom_nodes: list[dict]) -> dict[str, Any]:
    """意外折行：浏览器量到 1 行，发射稿却排成多行。

    判据优先用发射稿自己的 `lines`（IR 折行结果）与 `measuredLineCount`；两者都缺时
    才退回"高度 > 1.6 倍行高"。只看高度会把**行高之外还有上下留白**的盒子（表格 td、
    侧栏菜单项，盒高 38/58 但里面就一行字）误判成折行——基准页实测 5 条全中这个坑。
    """
    truth = _single_line_truth(dom_nodes)
    offenders = []
    for element in design.get("elements") or []:
        if not isinstance(element, dict) or element.get("type") != "text":
            continue
        index = element.get("domIndex")
        if index not in truth:
            continue
        lines = element.get("lines")
        measured = element.get("measuredLineCount")
        if isinstance(lines, list) and lines:
            line_count = len(lines)
        elif isinstance(measured, int) and measured > 0:
            line_count = measured
        else:
            style = element.get("style") or {}
            line_height = float(style.get("lineHeight") or 0) or (
                float(style.get("fontSize") or 0) * 1.2
            )
            height = float(element.get("height") or 0)
            line_count = int(height / line_height) if line_height > 0 else 0
        if line_count > 1:
            style = element.get("style") or {}
            offenders.append(
                {
                    "domIndex": index,
                    "text": str(element.get("text") or "")[:40],
                    "height": round(float(element.get("height") or 0), 1),
                    "lineHeight": round(float(style.get("lineHeight") or 0), 1),
                    "lines": line_count,
                    "singleLine": bool(element.get("singleLine")),
                }
            )
    return {"count": len(offenders), "items": offenders[:10]}


# ── 文本覆盖与装饰 ──────────────────────────────────────────────────────────


def _text_coverage(dom_nodes: list[dict], design: dict) -> dict[str, Any]:
    """DOM 有可见文本、设计稿却没落任何文本的节点数（丢字/被裁的量化）。

    按钮与输入框的文字落在 `button` / `input` 元素上（控件自己带文字），所以这里
    按"任何带 text 的元素"计数，不能只看 `type == "text"`——否则每个控件都会被
    误报成丢字（基准页 ERP 曾因此虚报 9 条）。
    """
    emitted = {
        element["domIndex"]
        for element in design.get("elements") or []
        if isinstance(element, dict)
        and str(element.get("text") or "").strip()
        and isinstance(element.get("domIndex"), int)
    }
    # 被逃生舱整块位图覆盖的节点：文字已经烤进 PNG，不算"丢字"（只把原因记在
    # raster 元素上，见 design.element.rasterizedFrom）。
    raster_boxes = [
        (float(e.get("x") or 0), float(e.get("y") or 0),
         float(e.get("width") or 0), float(e.get("height") or 0))
        for e in design.get("elements") or []
        if isinstance(e, dict) and e.get("rasterizedFrom")
    ]

    def _covered_by_raster(node: dict) -> bool:
        try:
            x, y = float(node["x"]), float(node["y"])
            w, h = float(node["w"]), float(node["h"])
        except (KeyError, TypeError, ValueError):
            return False
        cx, cy = x + w / 2, y + h / 2
        return any(
            bx <= cx <= bx + bw and by <= cy <= by + bh
            for bx, by, bw, bh in raster_boxes
        )
    missing = []
    for index, node in enumerate(dom_nodes):
        text = str(node.get("text") or "").strip()
        if not text or index in emitted:
            continue
        # 图标字形（私有区码位）不算可读正文
        if all(0xE000 <= ord(ch) <= 0xF8FF for ch in text):
            continue
        if _covered_by_raster(node):
            continue
        missing.append({"domIndex": index, "text": text[:40]})
    return {"dom_text_nodes": sum(bool(str(n.get("text") or "").strip()) for n in dom_nodes),
            "emitted_text_nodes": len(emitted),
            "missing": len(missing),
            "missing_items": missing[:10]}


def _decoration_coverage(dom_nodes: list[dict], design: dict) -> dict[str, Any]:
    """`text-decoration: line-through` 的透传统计（DOM 有 vs 发射稿带）。"""
    wanted = 0
    for node in dom_nodes:
        snapshot = node.get("styleSnapshot") or {}
        if "line-through" in str(snapshot.get("textDecorationLine") or ""):
            wanted += 1
    carried = sum(
        1
        for element in design.get("elements") or []
        if isinstance(element, dict)
        and "line-through"
        in str((element.get("style") or {}).get("textDecoration") or "")
    )
    return {"dom_line_through": wanted, "emitted_line_through": carried}


def _counts(dom_nodes: list[dict], design: dict) -> dict[str, int]:
    elements = [e for e in design.get("elements") or [] if isinstance(e, dict)]
    frames = sum(
        1
        for e in elements
        if e.get("type") == "container"
        and (
            isinstance(e.get("layout"), dict)
            or (e.get("layoutChildren") is not None)
        )
    )
    return {
        "dom_nodes": len(dom_nodes),
        "design_elements": len(elements),
        "text_elements": sum(1 for e in elements if e.get("type") == "text"),
        "image_elements": sum(1 for e in elements if e.get("type") == "image"),
        "container_elements": sum(1 for e in elements if e.get("type") == "container"),
        "frames": frames,
        "autolayout_frames": int(
            ((design.get("_meta") or {}).get("autolayout_frames") or 0)
        ),
    }


def score_run(
    run_dir: Path,
    rendered: Path | None = None,
    readback: Path | None = None,
    origin: tuple[float, float] = (22000.0, 0.0),
) -> dict[str, Any]:
    ref_path = run_dir / "00_screenshot.png"
    rendered_path = rendered or (run_dir / "render.png")
    design = _load_json(run_dir / "12_design.json", {})
    dom_nodes = _load_json(run_dir / "00_dom.json", [])
    report: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "run": str(run_dir),
        "reference": str(ref_path),
        "rendered": str(rendered_path),
        "source": "readback" if readback else "design",
    }
    if ref_path.is_file() and Path(rendered_path).is_file():
        report["pixels"] = _pixel_metrics(_read_image(ref_path), _read_image(rendered_path))
    else:
        report["pixels"] = {"error": "missing-image"}

    truth = _dom_boxes(dom_nodes)
    if readback is not None and Path(readback).is_file():
        # 回读配对必须按"类型 + 最近几何"来，不能按名字先到先得：同名节点到处都是
        # （控件 = 底框 + 文字、同 class 的 td），先把名字配错再算差值，得到的是
        # 几十上百像素的假漂移（实测 dx 最大 763px）。与校准器共用同一套配对规则。
        from src.app.services.rendering.dom_readback_calibration import readback_index

        index = readback_index(_load_json(Path(readback), {}), origin)
        used: dict[str, set[int]] = {}
        pairs: list[tuple[list[float], list[float]]] = []
        for element in design.get("elements") or []:
            if not isinstance(element, dict):
                continue
            name = str(element.get("name") or "")
            bucket = index.get(name)
            if not bucket:
                continue
            taken = used.setdefault(name, set())
            candidates = [
                (position, item)
                for position, item in enumerate(bucket)
                if position not in taken
            ]
            if not candidates:
                continue
            want_text = str(element.get("type") or "").lower() == "text"
            typed = [
                item
                for item in candidates
                if (item[1].get("type") == "TEXT") == want_text
                or not item[1].get("type")
            ]
            pool = typed or candidates
            anchor_x = float(element.get("x") or 0)
            anchor_y = float(element.get("y") or 0)
            position, measured = min(
                pool,
                key=lambda item: (
                    abs(item[1]["x"] - anchor_x) + abs(item[1]["y"] - anchor_y),
                    item[0],
                ),
            )
            taken.add(position)
            box = truth.get(element.get("domIndex"))
            if box is None:
                continue
            pairs.append((box, [measured["x"], measured["y"], measured["w"], measured["h"]]))
        report["drift"] = _drift_pairs(pairs)
        report["drift"]["matched"] = len(pairs)
    report["wrap"] = _wrap_noise(design, dom_nodes)
    report["text"] = _text_coverage(dom_nodes, design)
    report["decoration"] = _decoration_coverage(dom_nodes, design)
    report["counts"] = _counts(dom_nodes, design)
    return report


def _print_row(report: dict[str, Any]) -> None:
    pixels = report.get("pixels") or {}
    drift = report.get("drift") or {}
    wrap = report.get("wrap") or {}
    text = report.get("text") or {}
    counts = report.get("counts") or {}
    deco = report.get("decoration") or {}
    name = Path(report["run"]).name
    print(
        f"{name:<26} w30 {pixels.get('within30')!s:>6} w15 {pixels.get('within15')!s:>6} "
        f"mean {pixels.get('mean')!s:>7} | drift dx {drift.get('mean_abs_dx')}"
        f"/{drift.get('max_abs_dx')} dy {drift.get('mean_abs_dy')}/{drift.get('max_abs_dy')}"
        f" | wrap {wrap.get('count')} | text {text.get('emitted_text_nodes')}"
        f"/{text.get('dom_text_nodes')} miss {text.get('missing')}"
        f" | els {counts.get('design_elements')} frames {counts.get('frames')}"
        f" | strike {deco.get('emitted_line_through')}/{deco.get('dom_line_through')}"
    )


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="DOM 路线基准页打分（离线同口径）")
    parser.add_argument("--run", required=True, type=Path, help="单页产物目录")
    parser.add_argument("--runs", nargs="*", type=Path, default=[], help="批量：多页目录")
    parser.add_argument("--rendered", type=Path, default=None)
    parser.add_argument("--readback", type=Path, default=None)
    parser.add_argument("--origin", default="22000,0", help="画板原点 x,y（回读坐标换算）")
    parser.add_argument("--out", type=Path, default=None, help="报告 JSON 落盘路径")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    origin = tuple(float(v) for v in str(args.origin).split(","))
    run_dirs = [args.run, *args.runs]
    reports = []
    for run_dir in run_dirs:
        if not run_dir.is_dir():
            print(f"[skip] 目录不存在: {run_dir}", file=sys.stderr)
            continue
        report = score_run(run_dir, args.rendered, args.readback, origin)
        reports.append(report)
        _print_row(report)
    if args.out and reports:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        payload = reports[0] if len(reports) == 1 else {
            "schema_version": SCHEMA_VERSION,
            "runs": reports,
        }
        args.out.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
        print(f"[report] {args.out}")
    return 0 if reports else 1


if __name__ == "__main__":
    raise SystemExit(main())
