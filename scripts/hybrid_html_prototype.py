# -*- coding: utf-8 -*-
"""高精混合路线最小原型：`图 → 真值资产包 → qwen3-vl-plus HTML → 现有 --route dom → Figma/Axure`。

为什么单独一支脚本
------------------
本轮只验证"三段式能不能串起来、每一段各值多少分"，不改任何已封版路径。所以：
`omni-cv` / `dom` 的编译器、感知、发射一行都不动，全部通过**现有入口**调用
（`build_physical_plan` / `src.main` / `figma_replay.py`）。

三段各自的职责与边界：
1. **真值资产包**（确定性，无模型）：OCR 文本 + 顶层区块骨架 + 真实位图素材。
   模型拿到的只有"图 + 这些事实"，坐标不靠它猜。
2. **HTML 合成**（qwen3-vl-plus，最多 2 轮，0 Bridge 往返）：Round 1 出稿、
   浏览器内渲染打分；Round 2 拿"原图 vs Round 1"并排图精修；**Round 2 变差就回退**。
3. **双端发射**：胜出 HTML 直接喂 `--route dom`，Figma 走 `:8765` 真机导出、
   Axure 走 `.rp` 两次渲染逐字节校验。

用法：
    python scripts/hybrid_html_prototype.py --image samples/base/marketplace.png \
        --out output/hybrid_marketplace --rounds 2
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import io
import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

SCHEMA_VERSION = "hybrid-grounding-pack/2.0"
# 提示词里给模型看的附图最大边长。这个值直接影响"尺寸能不能对上"：
# 附图缩到 1400 时，模型会把**预览图像素**当成 CSS 像素，整页尺寸按 1400/2544≈0.55
# 输出（实测 marketplace 首轮：标题 48px 而非 96px、卡片高 254 而非 637）。
# 2048 让 1920 宽的页面 1:1、2544 宽的只缩 0.80，再把缩放比明确写进提示词兜底。
PROMPT_IMAGE_MAX_EDGE = 2048
# 素材候选：面积与"非平坦度"双门槛，用来挑 Logo / 头像 / 插画这类真实位图。
ASSET_MIN_AREA = 900
ASSET_MAX_AREA_RATIO = 0.08
ASSET_VARIANCE_MIN = 26.0
# Round 1 的重试次数：同一 prompt 上模型偶尔会把深色页写成浅色，重试一次取较好的那份。
ROUND1_ATTEMPTS = 2
# 结构门禁：绝对定位元素占可见元素的比例上限。超过即判定"绝对定位 div 海洋"（结构退化）。
ABSOLUTE_RATIO_MAX = 0.15
# 结构门禁：文案覆盖率下限。低于此值说明它在"贴图/留白"，不是在还原页面。
TEXT_COVERAGE_MIN = 0.60
# 表格识别：连续多少行同列数才当表；列数下限刻意取 3——两列且每行两格，多半是
# "标签 | 取值"的表单行，不是数据表（FluxWeaver 的表单正是这个形状）。
TABLE_MIN_ROWS = 3
TABLE_MIN_COLS = 3
# 只剩一两个字的容器不值得单独成一个区块：ERP 页的物理检测会给每个"取值"套一个
# 小卡片（"auto_backup"、"2026-11-02 3:30:00"…），单独成块会把「标签 | 取值」
# 拆到两个区块里，模型只能靠猜。小于这个面积占比且只有一行文字的，直接退回
# 页级桶，按视觉行重新成组。
MIN_SECTION_AREA_RATIO = 0.02


# ── 阶段一：真值资产包（v2：只给结构与文案，**不给逐条坐标**）─────────────────
#
# v1 的教训：把 46~81 条 OCR `[x,y,w,h]` 塞给模型，等于邀请它放弃 Flexbox/Grid，
# 退化成"绝对定位 div 海洋"——侧栏穿模、搜索框重复、印章重影都从这里来。
# v2 只给四类信息：canvas / macro_layout / content_outline / assets。
# 逐条坐标是**内部实现细节**（用来做表格行聚类、素材方位判定），落盘在
# `ocr_truth.json`，永不进提示词。


def _hex_colour(pixel: Any) -> str:
    return "#{:02x}{:02x}{:02x}".format(int(pixel[0]), int(pixel[1]), int(pixel[2]))


def _dominant_colour(image, box: list[int]) -> str:
    """区块主色：取盒内下采样后的中位色，比平均值更抗文字/边框干扰。"""
    import numpy as np

    x, y, w, h = (int(v) for v in box)
    h_img, w_img = image.shape[:2]
    x0, y0 = max(0, x), max(0, y)
    x1, y1 = min(w_img, x + w), min(h_img, y + h)
    if x1 <= x0 or y1 <= y0:
        return "#ffffff"
    patch = image[y0:y1:4, x0:x1:4]
    if patch.size == 0:
        return "#ffffff"
    flat = patch.reshape(-1, patch.shape[-1])
    median = np.median(flat, axis=0)
    return _hex_colour(median)


def _placement_label(box: list[int], canvas: tuple[int, int]) -> str:
    """素材的粗略方位（九宫格中文名）。**不给坐标**，只给"左上角"这种可读描述。"""
    x, y, w, h = (float(v) for v in box)
    width, height = float(canvas[0]), float(canvas[1])
    cx, cy = x + w / 2.0, y + h / 2.0
    vertical = "上" if cy < height / 3.0 else ("下" if cy > height * 2.0 / 3.0 else "中")
    horizontal = "左" if cx < width / 3.0 else ("右" if cx > width * 2.0 / 3.0 else "中")
    if vertical == "中" and horizontal == "中":
        return "画布正中"
    if vertical == "中":
        return "左侧中部" if horizontal == "左" else "右侧中部"
    if horizontal == "中":
        return "顶部居中" if vertical == "上" else "底部居中"
    return f"{horizontal}{vertical}角"


def _extract_asset_crops(
    image, text_boxes: list[list[int]], out_dir: Path, canvas: tuple[int, int]
) -> list[dict]:
    """从原图里挑"真实位图素材"并裁出来（Logo / 头像 / 插画）。

    判据刻意保守：先抹掉 OCR 文本框（文字由 HTML 原生写，裁进来只会变成糊字），
    再找"颜色不平坦 + 面积够 + 不是整块底色"的连通域。宁少不滥——多裁一块背景
    就会让模型拿它当插图用，反而更差。
    """
    import cv2
    import numpy as np

    h, w = image.shape[:2]
    rgb = cv2.cvtColor(image, cv2.COLOR_RGB2GRAY) if image.shape[2] == 3 else image
    # 局部方差图：平坦底色方差近 0，Logo/插画/照片明显更高。
    blur = cv2.GaussianBlur(rgb, (7, 7), 0)
    lap = cv2.Laplacian(blur, cv2.CV_32F, ksize=3)
    energy = cv2.blur(np.abs(lap), (15, 15))
    mask = (energy > 6.0).astype(np.uint8) * 255
    for box in text_boxes:
        try:
            x, y, bw, bh = (int(v) for v in box)
        except (TypeError, ValueError):
            continue
        cv2.rectangle(mask, (x - 2, y - 2), (x + bw + 2, y + bh + 2), 0, -1)
    mask = cv2.morphologyEx(mask, cv2.MORPH_CLOSE, np.ones((9, 9), np.uint8))
    count, labels, stats, _ = cv2.connectedComponentsWithStats(mask, 8)
    candidates = []
    for index in range(1, count):
        x, y, bw, bh, area = stats[index]
        if bw < 12 or bh < 12:
            continue
        if area < ASSET_MIN_AREA or area > w * h * ASSET_MAX_AREA_RATIO:
            continue
        # 整页级别的"连通域"不是素材，是背景：白底页上文字+控件会连成一整片，
        # 一旦把它裁成 assets/crop_0.png，模型就会 <img> 铺满全页拿到 99.86 分的
        # 假成绩（FluxWeaver 实测过），而且下游一个字都不可编辑。
        if bw > w * 0.6 and bh > h * 0.6:
            continue
        patch = image[y : y + bh, x : x + bw]
        if patch.size == 0:
            continue
        if float(np.std(patch.reshape(-1, 3))) < ASSET_VARIANCE_MIN:
            continue
        candidates.append((int(area), [int(x), int(y), int(bw), int(bh)]))
    # 大块优先；重叠超过一半的丢掉（同一张插图被切碎的概率很高）。
    candidates.sort(reverse=True)
    kept: list[list[int]] = []
    for area, box in candidates:
        if any(_overlap_ratio(box, other) > 0.5 for other in kept):
            continue
        kept.append(box)
        if len(kept) >= 8:
            break
    assets_dir = out_dir / "assets"
    assets_dir.mkdir(parents=True, exist_ok=True)
    records = []
    for order, box in enumerate(sorted(kept, key=lambda b: (b[1], b[0]))):
        x, y, bw, bh = box
        crop = image[y : y + bh, x : x + bw]
        name = f"crop_{order}.png"
        _write_png(assets_dir / name, crop)
        records.append(
            {
                "path": f"assets/{name}",
                "width": int(bw),
                "height": int(bh),
                "placement": _placement_label(box, canvas),
                "kind": "illustration" if bw * bh > 4096 else "icon",
            }
        )
    return records


def _overlap_ratio(a: list[int], b: list[int]) -> float:
    ax, ay, aw, ah = a
    bx, by, bw, bh = b
    ix = max(0, min(ax + aw, bx + bw) - max(ax, bx))
    iy = max(0, min(ay + ah, by + bh) - max(ay, by))
    inter = ix * iy
    if inter <= 0:
        return 0.0
    return inter / float(min(aw * ah, bw * bh) or 1)


def _write_png(path: Path, array) -> None:
    from PIL import Image

    Image.fromarray(array).save(path)


def _read_rgb(path: str | Path):
    from PIL import Image

    return __import__("numpy").array(Image.open(path).convert("RGB"))


def _reading_order(items: list[dict]) -> list[dict]:
    """按阅读顺序（先上后下、先左后右）排文本条目。"""
    return sorted(
        items,
        key=lambda it: (float(it["box"][1]), float(it["box"][0])),
    )


def _cluster_rows(items: list[dict]) -> list[dict]:
    """把文本条目按"视觉行"聚类（y 中心相近即同一行），行内按 x 排序。

    容差取中位字高的 0.6 倍：同一行的标签/取值高度一致，跨行的行距通常 ≥1.5 倍字高。
    """
    if not items:
        return []
    heights = sorted(float(it["box"][3]) for it in items)
    median_h = heights[len(heights) // 2] or 16.0
    tolerance = max(6.0, median_h * 0.6)
    rows: list[dict] = []
    for item in sorted(items, key=lambda it: (float(it["box"][1]) + float(it["box"][3]) / 2.0, float(it["box"][0]))):
        centre = float(item["box"][1]) + float(item["box"][3]) / 2.0
        target = None
        for row in rows:
            if abs(row["centre"] - centre) <= tolerance:
                target = row
                break
        if target is None:
            rows.append({"centre": centre, "items": [item]})
            continue
        target["items"].append(item)
        target["centre"] = sum(
            float(it["box"][1]) + float(it["box"][3]) / 2.0 for it in target["items"]
        ) / len(target["items"])
    for row in rows:
        row["items"].sort(key=lambda it: float(it["box"][0]))
    rows.sort(key=lambda row: row["centre"])
    return rows


def _line_texts(items: list[dict]) -> list[str]:
    """区块纯文案：一行一条，行内并排的多格用 `｜` 连起来（纯文本，无坐标）。"""
    lines = []
    for row in _cluster_rows(items):
        text = " ｜ ".join(str(it["text"]) for it in row["items"]).strip()
        if text:
            lines.append(text)
    return lines


def _detect_table(items: list[dict], canvas: tuple[int, int]):
    """找"行×列都对齐"的连续行带，整理成二维表（表头 + 逐行单元格）。

    判据（全部确定性，无模型）：
    - 连续 ≥ TABLE_MIN_ROWS+1 行、每行格数相同且 ≥ TABLE_MIN_COLS；
    - 每列的左右边界在行间离散度 < 行带宽度的 8%（左对齐或右对齐都算对齐）；
    - 行距连续（相邻行中心距不超过中位行距的 3 倍），断开说明是两块不相干内容；
    - 行带高度不超过画布的 75%（否则那叫正文，不叫表）。
    返回 `(table, consumed_items)` 或 None。
    """
    rows = _cluster_rows(items)
    if len(rows) < TABLE_MIN_ROWS + 1:
        return None
    best: list[dict] | None = None
    index = 0
    while index < len(rows):
        count = len(rows[index]["items"])
        end = index
        while end + 1 < len(rows) and len(rows[end + 1]["items"]) == count:
            end += 1
        run = rows[index : end + 1]
        if count >= TABLE_MIN_COLS and len(run) >= TABLE_MIN_ROWS + 1:
            if (best is None or len(run) > len(best)) and _band_is_table(run, count, canvas):
                best = run
        index = end + 1
    if not best:
        return None
    columns = [str(it["text"]) for it in best[0]["items"]]
    body = [[str(it["text"]) for it in row["items"]] for row in best[1:]]
    consumed = [it for row in best for it in row["items"]]
    table = {
        "columns": columns,
        "rows": body,
        "row_count": len(body),
        "column_count": len(columns),
    }
    return table, consumed


def _band_is_table(band: list[dict], count: int, canvas: tuple[int, int]) -> bool:
    lefts = [min(float(it["box"][0]) for it in row["items"]) for row in band]
    rights = [max(float(it["box"][0]) + float(it["box"][2]) for it in row["items"]) for row in band]
    span = max(rights) - min(lefts)
    if span <= 0:
        return False
    for column in range(count):
        starts = [float(row["items"][column]["box"][0]) for row in band]
        ends = [
            float(row["items"][column]["box"][0]) + float(row["items"][column]["box"][2])
            for row in band
        ]
        # 左对齐列看起点，右对齐列看终点——取两者中更整齐的那个。
        spread = min(max(starts) - min(starts), max(ends) - min(ends))
        if spread > span * 0.08:
            return False
    centres = [row["centre"] for row in band]
    gaps = [b - a for a, b in zip(centres, centres[1:])]
    if gaps:
        ordered = sorted(gaps)
        median_gap = ordered[len(ordered) // 2] or 1.0
        if max(gaps) > max(3.0 * median_gap, median_gap + 40.0):
            return False
    height = float(canvas[1]) if canvas else 0.0
    if height and (centres[-1] - centres[0]) > height * 0.75:
        return False
    return True


def _macro_layout(containers: list[dict], canvas: tuple[int, int], image) -> dict:
    """顶层骨架：只到"侧栏多宽 / 顶栏多高 / 主内容区起止"，不下钻到子元素。"""
    width, height = float(canvas[0]), float(canvas[1])
    sidebar = None
    topbar = None
    rest: list[dict] = []
    for node in containers:
        x, y, w, h = (float(v) for v in node["bbox"])
        if sidebar is None and x <= width * 0.02 and w <= width * 0.40 and h >= height * 0.5:
            sidebar = node
            continue
        if topbar is None and y <= height * 0.02 and h <= height * 0.20 and w >= width * 0.55:
            topbar = node
            continue
        rest.append(node)

    macro: dict[str, Any] = {}
    if sidebar is not None:
        box = [int(v) for v in sidebar["bbox"]]
        macro["sidebar"] = {
            "width": int(round(float(sidebar["bbox"][2]))),
            "background": _dominant_colour(image, box),
        }
    if topbar is not None:
        box = [int(v) for v in topbar["bbox"]]
        macro["topbar"] = {
            "height": int(round(float(topbar["bbox"][3]))),
            "background": _dominant_colour(image, box),
        }

    content = None
    for node in rest:
        w, h = float(node["bbox"][2]), float(node["bbox"][3])
        if w * h >= width * height * 0.30:
            content = node
            break
    if content is not None:
        x, y, w, h = (float(v) for v in content["bbox"])
        macro["content"] = {
            "left": int(round(x)),
            "top": int(round(y)),
            "right": int(round(x + w)),
            "bottom": int(round(y + h)),
        }
    else:
        left = 0
        if sidebar is not None:
            left = int(round(float(sidebar["bbox"][0]) + float(sidebar["bbox"][2])))
        top = 0
        if topbar is not None:
            top = int(round(float(topbar["bbox"][1]) + float(topbar["bbox"][3])))
        macro["content"] = {"left": left, "top": top, "right": int(width), "bottom": int(height)}

    if sidebar is not None:
        macro["main_axis"] = "sidebar-left"
    elif topbar is not None:
        macro["main_axis"] = "topbar"
    else:
        macro["main_axis"] = "plain"
    return macro


_SECTION_NAMES = {
    "card": "卡片",
    "header": "顶栏",
    "row": "行",
    "sidebar": "侧栏",
    "block": "区块",
    "form": "表单",
    "nav": "导航",
    "table": "表格",
    "panel": "面板",
    "list": "列表",
    "modal": "弹层",
}


def _section_label(role: str, order: int) -> str:
    return f"{_SECTION_NAMES.get(role, role)} {order}"


def _texts_inside(items: list[dict], box: list[int], used: set[int]) -> list[dict]:
    x, y, w, h = (float(v) for v in box)
    found = []
    for item in items:
        if id(item) in used:
            continue
        bx, by, bw, bh = (float(v) for v in item["box"])
        cx, cy = bx + bw / 2.0, by + bh / 2.0
        if x - 2 <= cx <= x + w + 2 and y - 2 <= cy <= y + h + 2:
            found.append(item)
    return found


def _same_card_group(a: dict, b: dict, canvas: tuple[int, int]) -> bool:
    """两个区块是不是"同规格卡片"（同 role、同尺寸、同一行）。"""
    if a.get("role") != b.get("role") or a.get("role") not in {"card", "panel"}:
        return False
    box_a, box_b = a.get("_box") or [], b.get("_box") or []
    if len(box_a) != 4 or len(box_b) != 4:
        return False
    width, height = float(canvas[0]), float(canvas[1])
    if abs(box_a[2] - box_b[2]) > max(4.0, box_a[2] * 0.05):
        return False
    if abs(box_a[3] - box_b[3]) > max(4.0, box_a[3] * 0.05):
        return False
    if abs(box_a[1] - box_b[1]) > height * 0.02:
        return False
    if abs(box_a[0] - box_b[0]) < max(4.0, width * 0.01):
        return False
    return True


def _group_card_grids(sections: list[dict], canvas: tuple[int, int]) -> tuple[list[dict], int]:
    """把相邻的同规格卡片合并成 `card-grid`，并给出列数提示（引导模型用 grid）。"""
    merged: list[dict] = []
    columns_hint = 0
    index = 0
    while index < len(sections):
        group = [sections[index]]
        cursor = index + 1
        while cursor < len(sections) and _same_card_group(sections[index], sections[cursor], canvas):
            group.append(sections[cursor])
            cursor += 1
        if len(group) >= 2:
            columns_hint = max(columns_hint, len(group))
            merged.append(
                {
                    "section": f"卡片网格（{len(group)} 个同规格卡片并排）",
                    "role": "card-grid",
                    "columns": len(group),
                    "cards": [list(item.get("items") or []) for item in group],
                }
            )
            index = cursor
            continue
        merged.append(sections[index])
        index += 1
    return merged, columns_hint


def build_grounding_pack(image_path: str | Path, out_dir: Path) -> dict[str, Any]:
    """阶段一：确定性真值资产包（不调模型，~5s）。"""
    from src.app.services.structure.physical_perception import build_physical_plan

    image_path = Path(image_path)
    out_dir.mkdir(parents=True, exist_ok=True)
    started = time.time()
    plan, report = build_physical_plan(str(image_path), omniparser_url="")
    seconds_perception = time.time() - started
    image = _read_rgb(image_path)
    height, width = image.shape[:2]
    canvas = (int(width), int(height))

    nodes = plan.get("nodes") or []
    texts = _reading_order(
        [
            {
                "box": [int(v) for v in (n.get("bbox") or [0, 0, 0, 0])],
                "text": str(n.get("text") or "").strip(),
            }
            for n in nodes
            if n.get("type") == "text" and str(n.get("text") or "").strip()
        ]
    )
    # 逐条坐标只落在 ocr_truth.json（内部核对/覆盖率用），**永不进 pack**。
    (out_dir / "ocr_truth.json").write_text(
        json.dumps(texts, ensure_ascii=False, indent=1) + "\n", encoding="utf-8"
    )

    containers = [
        n for n in nodes if n.get("type") == "container" and n.get("parent_id") is None
    ]
    containers.sort(key=lambda n: (-(n["bbox"][2] * n["bbox"][3]), n["bbox"][1], n["bbox"][0]))

    macro = _macro_layout(containers, canvas, image)
    assets = _extract_asset_crops(image, [it["box"] for it in texts], out_dir, canvas)

    used: set[int] = set()
    sections: list[dict] = []
    detected = _detect_table(texts, canvas)
    if detected:
        table, members = detected
        used.update(id(it) for it in members)
        sections.append(
            {
                "_sort": min(float(it["box"][1]) for it in members),
                "section": "数据表格",
                "role": "table",
                "table": table,
            }
        )

    for order, node in enumerate(containers, start=1):
        box = [int(v) for v in node["bbox"]]
        inside = _texts_inside(texts, box, used)
        used.update(id(it) for it in inside)
        area_share = (box[2] * box[3]) / float(width * height)
        # 没字的小容器不值得给模型（它占了 token 却没有任何可用信息）。
        if not inside and area_share < 0.04:
            continue
        role = str(node.get("role") or "block")
        if len(inside) <= 1 and area_share < MIN_SECTION_AREA_RATIO:
            # 退回页级桶：这些字会跟同一视觉行上的标签重新拼成一行。
            used.difference_update(id(it) for it in inside)
            continue
        sections.append(
            {
                "_sort": min(
                    (float(it["box"][1]) for it in inside), default=float(box[1])
                ),
                "_box": box,
                "section": _section_label(role, order),
                "role": role,
                "items": _line_texts(inside),
            }
        )

    leftover = [it for it in texts if id(it) not in used]
    if leftover:
        sections.append(
            {
                "_sort": min(float(it["box"][1]) for it in leftover),
                "section": "散落文字",
                "role": "floating",
                "items": _line_texts(leftover),
            }
        )

    sections.sort(key=lambda entry: entry["_sort"])
    outline, columns_hint = _group_card_grids(sections, canvas)
    if columns_hint:
        macro["grid_columns"] = columns_hint
    for entry in outline:
        entry.pop("_sort", None)
        entry.pop("_box", None)

    pack = {
        "schema_version": SCHEMA_VERSION,
        "image": str(image_path),
        "canvas": {
            "width": int(width),
            "height": int(height),
            # 整页底色：模型最常犯的错就是把深色页写成白底，直接把它钉进 HTML。
            "background": _dominant_colour(image, [0, 0, width, height]),
            # 附图是缩略图：**画布级**的一个比例，不是逐条坐标。
            # 不给这个数，模型会把预览图的像素当成 CSS 像素，整页按比例缩小一号。
            "preview_width": int(min(int(width), PROMPT_IMAGE_MAX_EDGE)),
            "preview_scale": round(int(width) / float(min(int(width), PROMPT_IMAGE_MAX_EDGE)), 3),
        },
        "macro_layout": macro,
        "content_outline": outline,
        "assets": assets,
        "meta": {
            "perception_seconds": round(seconds_perception, 2),
            "containers": report.containers,
            "rows": report.rows,
            "icons": report.icons,
            "omniparser": report.omniparser,
            "text_count": len(texts),
            "section_count": len(outline),
            "table_count": sum(1 for entry in outline if entry.get("table")),
            "asset_count": len(assets),
            # 这句是给验收的人看的：v2 的提示词里没有逐条像素坐标。
            "coordinates_in_prompt": False,
        },
    }
    (out_dir / "grounding_pack.json").write_text(
        json.dumps(pack, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    return pack


# ── 阶段二：HTML 合成 + 浏览器内精修 ────────────────────────────────────────


def _data_uri(path: Path, max_edge: int | None = None) -> str:
    from PIL import Image

    image = Image.open(path).convert("RGB")
    if max_edge and max(image.size) > max_edge:
        ratio = max_edge / float(max(image.size))
        image = image.resize(
            (max(1, int(image.width * ratio)), max(1, int(image.height * ratio))),
            Image.LANCZOS,
        )
    buffer = io.BytesIO()
    image.save(buffer, format="PNG")
    return "data:image/png;base64," + base64.b64encode(buffer.getvalue()).decode("ascii")


def _pack_digest(pack: dict) -> str:
    payload = json.dumps(
        {
            "canvas": pack["canvas"],
            "macro_layout": pack["macro_layout"],
            "content_outline": pack["content_outline"],
            "assets": pack["assets"],
        },
        ensure_ascii=False,
        sort_keys=True,
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


SYSTEM_PROMPT = (
    "你是资深前端工程师，负责把一张 UI 截图复刻成**单文件 HTML+CSS**。"
    "只输出 HTML 代码，不要解释，不要 Markdown 围栏。"
)

# v2 提示词：**一个像素坐标都不给**。给坐标会诱导模型退化成"绝对定位 div 海洋"，
# 侧栏穿模、搜索框重复、印章重影都是这么来的。这里只给画布尺寸、宏观骨架、
# 区块文案与真实素材，布局方式（flex/grid/table）由提示词硬约束死。
ROUND1_RULES = """硬性约束（违反任意一条都算失败）：

【画布】
1. 只输出一个完整 HTML 文档：`<!DOCTYPE html>` + `<html>` + `<head><style>` + `<body>`，
   CSS 全部内联在 `<style>` 里。**禁止**任何外网资源（CDN、字体链接、图标库、远程图片）。
2. 画布严格 __W__px × __H__px，底色 __BG__：
   `html,body{margin:0;padding:0;width:__W__px;height:__H__px;overflow:hidden;background:__BG__}`。
__SCALE_RULE__

【布局：必须用 flex / grid / table 真排版】
3. 页面骨架：
__SIDEBAR_RULE__
__TOPBAR_RULE__
__COLUMNS_RULE__
   表单行用 `display:grid;grid-template-columns:160px 1fr`；数据表必须用原生 `<table>`
   （`border-collapse:collapse`，列宽用 `colgroup` 或 `th{width:…}`）。
4. **严禁**对下列元素使用 `position:absolute` / `position:fixed`：页面主体、侧栏、顶栏、
   卡片容器、卡片、表单行、表单项、表格、表格单元格、按钮。
   绝对定位只允许出现在三类元素上：悬浮角标、倾斜折扣章、输入框内的小图标，
   且全页绝对定位元素不得超过可见元素的 15%。
5. 不要用负 margin 或 `transform:translate` 去"凑像素"；间距用 margin / padding / gap。
   主内容区从 y≈__CONTENT_TOP__ 到 y≈__CONTENT_BOTTOM__（高约 __CONTENT_H__px），
   卡片/表单/表格要按图占满这段高度，**整页不许出现超过画布高度 15% 的连续空白**。

【语义标签（下游要出原生交互控件）】
6. 搜索框 `<input type="search">`；表单输入 `<input>` / `<textarea>`；按钮 `<button>`；
   数据表 `<table><thead><tr><th>…</th></tr></thead><tbody><tr><td>…</td></tr></tbody></table>`。
   **禁止**用 `<div>` 冒充按钮 / 输入框 / 表格单元格。
7. `content_outline` 里 role = "table" 的区块，必须落成一张原生 `<table>`：表头用给定的
   `columns`，数据行逐行照抄，**一行不漏、一列不差**；单元格里的 JSON 原文照抄，引号不要改写。

【文案与素材】
8. 文案逐字取自 `content_outline`，不得改写、不得编造；同一段文案**只出现一次**
   （不要为了"填充背景"把整块内容复制一遍）。
9. `assets` 里的真实素材必须用 `<img src="assets/…">`（路径原样），按 `placement` 摆到对应
   方位（如左上角 Logo），宽高按 `width`/`height` 等比缩放；**禁止**用色块或假 SVG 替代，
   更**禁止**把素材拉伸成整页背景。
10. 配色用 hex；渐变用 `linear-gradient`；圆角/描边/阴影按图还原。字体栈统一：
    `'Noto Sans SC','Open Sans','Microsoft YaHei',sans-serif`。

【提交前自检】
- 卡片、表单、表格里有没有 `position:absolute`？有 → 改成 flex/grid/table。
- 页面里有没有 `<button>` / `<input>` / `<table>`？原图有控件就必须有。
- 有没有同一段文字写了两遍？有 → 删掉重复的那一份。
- 同一个视觉元素有没有做两遍（例如折扣章既画了旋转边框、又把数字单独写一遍）？
  有 → 只保留一份。拼贴式的重复（截图里只出现一次的区块被画了两次）同样算失败。
"""


def _rules_for(canvas: dict, macro: dict) -> str:
    """把画布/骨架事实填进规则（用占位替换，避开 CSS 花括号与 `str.format` 的冲突）。"""
    width = int(canvas["width"])
    height = int(canvas["height"])
    background = str(canvas.get("background") or "#ffffff")
    sidebar = int((macro.get("sidebar") or {}).get("width") or 0)
    topbar = int((macro.get("topbar") or {}).get("height") or 0)
    columns = int(macro.get("grid_columns") or 0)
    preview = int(canvas.get("preview_width") or width)
    scale = float(canvas.get("preview_scale") or 1.0)
    content = macro.get("content") or {}
    content_top = int(content.get("top") or 0)
    content_bottom = int(content.get("bottom") or height)

    if scale > 1.02:
        scale_rule = (
            f"   附图宽 {preview}px 是**缩略图**，实际画布宽 {width}px（放大 {scale:g} 倍）。\n"
            f"   你在这张图上量到的每一个长度（字号、行高、间距、圆角、图标与按钮尺寸）\n"
            f"   都要 **× {scale:g}** 之后写进 CSS——正文不是 14px 而是 {round(14 * scale)}px 这个量级。"
        )
    else:
        scale_rule = "   附图与画布 1:1，图上量到多少就写多少。"

    if sidebar:
        sidebar_rule = (
            f"   - 左侧有 {sidebar}px 宽侧栏：`body>.app{{display:flex}}`，"
            f"侧栏 `flex:0 0 {sidebar}px`，主区 `flex:1;min-width:0`（别忘了 min-width:0，"
            f"否则表格会把主区撑破）。"
        )
    else:
        sidebar_rule = "   - 本页没有侧栏，不要凭空加一条。"
    if topbar:
        topbar_rule = (
            f"   - 顶栏是主区最上面的一行（高约 {topbar}px，`display:flex;align-items:center`），"
            f"不要用绝对定位压住下面的内容。"
        )
    else:
        topbar_rule = "   - 本页没有独立顶栏。"
    if columns >= 2:
        columns_rule = (
            f"   - `content_outline` 里的 card-grid 是 **{columns} 列**："
            f"`display:grid;grid-template-columns:repeat({columns},minmax(0,1fr));gap:…`。"
        )
    else:
        columns_rule = "   - 卡片区按图判断列数，用 `display:grid;grid-template-columns:repeat(N,minmax(0,1fr))`。"

    rules = ROUND1_RULES
    for token, value in (
        ("__W__", str(width)),
        ("__H__", str(height)),
        ("__BG__", background),
        ("__SCALE_RULE__", scale_rule),
        ("__CONTENT_TOP__", str(content_top)),
        ("__CONTENT_BOTTOM__", str(content_bottom)),
        ("__CONTENT_H__", str(max(0, content_bottom - content_top))),
        ("__SIDEBAR_RULE__", sidebar_rule),
        ("__TOPBAR_RULE__", topbar_rule),
        ("__COLUMNS_RULE__", columns_rule),
    ):
        rules = rules.replace(token, value)
    return rules


def prompt_payload(pack: dict) -> dict:
    """喂给模型的全部事实——**只有四类**，没有任何逐条坐标。"""
    return {
        "canvas": pack["canvas"],
        "macro_layout": pack["macro_layout"],
        "content_outline": pack["content_outline"],
        "assets": pack["assets"],
    }


def _user_round1(pack: dict, image_uri: str) -> list[dict]:
    facts = json.dumps(prompt_payload(pack), ensure_ascii=False, indent=1)
    rules = _rules_for(pack["canvas"], pack["macro_layout"])
    return [
        {"role": "system", "content": SYSTEM_PROMPT},
        {
            "role": "user",
            "content": [
                {"type": "text", "text": rules + "\n\n```json\n" + facts + "\n```"},
                {"type": "image_url", "image_url": {"url": image_uri}},
            ],
        },
    ]


def _user_round2(pack: dict, images: list[str], metrics: dict, notes: list[str]) -> list[dict]:
    prompt = (
        "给你两张图：第一张是**原图**，第二张是你上一轮生成的页面在浏览器里的渲染结果。\n"
        f"上一轮整图均差 {metrics.get('mean'):.3f}/255，within30 {metrics.get('within30'):.2f}%，"
        f"within15 {metrics.get('within15'):.2f}%。\n"
        "请只修正**看得见的偏差**：布局错位、字号/字重、配色、边框/圆角、间距、缺失元素、换行位置。\n"
        "已知线索：" + ("；".join(notes) if notes else "（无）") + "\n\n"
        + _rules_for(pack["canvas"], pack["macro_layout"])
        + "\n输出仍然是**完整**的单文件 HTML（不要只给 diff）。"
    )
    return [
        {"role": "system", "content": SYSTEM_PROMPT},
        {
            "role": "user",
            "content": [
                {"type": "text", "text": prompt},
                *[
                    {"type": "image_url", "image_url": {"url": uri}}
                    for uri in images
                ],
            ],
        },
    ]


def extract_html(raw: str) -> str:
    """从模型输出里取出 HTML 文档；顺便把常见的外网引用剔掉（离线可渲染）。"""
    text = str(raw or "")
    fence = re.search(r"```(?:html)?\s*([\s\S]*?)```", text, re.IGNORECASE)
    if fence:
        text = fence.group(1)
    start = text.lower().find("<!doctype")
    if start < 0:
        start = text.lower().find("<html")
    if start > 0:
        text = text[start:]
    end = text.lower().rfind("</html>")
    if end >= 0:
        text = text[: end + len("</html>")]
    text = re.sub(r"<link[^>]+href=[\"']https?://[^\"']*[\"'][^>]*>", "", text, flags=re.I)
    text = re.sub(
        r"<script[^>]+src=[\"']https?://[^\"']*[\"'][^>]*>\s*</script>", "", text, flags=re.I
    )
    return text.strip()


def normalise_html(html: str, width: int, height: int, background: str = "") -> str:
    """把画布尺寸钉死：模型经常写出比原图更宽/更高的页面。

    `full_page` 截出来的图会被 score_pair 硬缩放到原图尺寸——宽 2934 缩到 1920
    等于整页横向压扁，均差直接飙到 25/255（FluxWeaver 实测 87.27 分，大半是这个）。
    所以两件事都做：① 在 `</head>` 前注入 html/body 的尺寸与 overflow（同一选择器
    下后面写的规则优先，能压住模型自己写的 body 宽度）；② 截图改成按视口裁剪。
    """
    bg = f"background:{background};" if background else ""
    style = (
        "<style id=\"hybrid-canvas\">html,body{margin:0;padding:0;"
        f"width:{int(width)}px;height:{int(height)}px;overflow:hidden;{bg}}}</style>"
    )
    if "</head>" in html.lower():
        index = html.lower().rfind("</head>")
        html = html[:index] + style + html[index:]
    elif "<body" in html.lower():
        index = html.lower().find("<body")
        html = html[:index] + style + html[index:]
    else:
        html = style + html
    return clip_body(html, width, height)


def clip_body(html: str, width: int, height: int) -> str:
    """把所有内容包进一个定尺裁剪盒。

    只写 `html,body{overflow:hidden}` 不够：`document.scrollingElement.scrollHeight`
    仍会报**内容高度**（实测 2116 vs 画布 1336），下游 `--route dom` 拿它当画布，
    Figma 导出的画板就变成 2544×2116，评分时被硬压回 1336——整页纵向压扁，
    browser→Figma 从 ~99 掉到 96。包一层 `height:H;overflow:hidden` 的盒子后，
    scrollHeight 恒等于画布高，画板与画布严丝合缝。
    """
    lowered = html.lower()
    open_index = lowered.find("<body")
    if open_index < 0:
        return html
    open_end = lowered.find(">", open_index)
    close_index = lowered.rfind("</body>")
    if open_end < 0 or close_index < 0 or close_index < open_end:
        return html
    wrapper = (
        f'<div id="hybrid-clip" style="position:relative;width:{int(width)}px;'
        f'height:{int(height)}px;overflow:hidden">'
    )
    return (
        html[: open_end + 1]
        + wrapper
        + html[open_end + 1 : close_index]
        + "</div>"
        + html[close_index:]
    )


_UNITLESS_RE = re.compile(
    r"(?P<prop>left|top|right|bottom|width|height|margin|margin-left|margin-top|"
    r"margin-right|margin-bottom|padding|padding-left|padding-top|padding-right|"
    r"padding-bottom|border-radius|font-size|line-height|gap|letter-spacing)"
    r"\s*:\s*(?P<value>-?\d+(?:\.\d+)?)(?=$|[;\"'])",
    re.IGNORECASE,
)


def repair_css_units(html: str) -> tuple[str, int]:
    """给无单位的长度补 `px`。

    模型经常写 `style="left:424;top:133;width:240px"`——`left:424` 在 CSS 里**整条无效**，
    浏览器直接当没写，元素全部塌到 (0,0)。FluxWeaver 那版就是这样：DOM 采出来 152 个
    元素的 bbox 全是 `[0,0,…]`，下游判定互相遮挡后只剩 3 个容器，Axure 只出 4 个控件。
    这类错误纯属手滑，修起来是确定性的：只给"数字后面直接跟引号/分号"的补 px。
    """
    fixes = 0

    def replace(match: re.Match) -> str:
        nonlocal fixes
        fixes += 1
        return f"{match.group('prop')}:{match.group('value')}px"

    return _UNITLESS_RE.sub(replace, html), fixes


STRUCTURE_JS = """() => {
  // 结构门禁的度量全在浏览器里算：绝对定位占比 + 语义控件数 + 真排版容器数。
  const nodes = Array.from(document.querySelectorAll('body *'));
  let visible = 0;
  let absolute = 0;
  let flex = 0;
  let grid = 0;
  for (const el of nodes) {
    const rect = el.getBoundingClientRect();
    if (rect.width < 2 || rect.height < 2) continue;
    const style = window.getComputedStyle(el);
    if (style.display === 'none' || style.visibility === 'hidden') continue;
    if (parseFloat(style.opacity || '1') === 0) continue;
    visible += 1;
    if (style.position === 'absolute' || style.position === 'fixed') absolute += 1;
    if (style.display === 'flex' || style.display === 'inline-flex') flex += 1;
    if (style.display === 'grid' || style.display === 'inline-grid') grid += 1;
  }
  const tag = (selector) => document.querySelectorAll(selector).length;
  const widgets = {
    button: tag('button'),
    input: tag('input'),
    textarea: tag('textarea'),
    select: tag('select'),
    table: tag('table'),
  };
  const doc = document.documentElement;
  // 内容真实尺寸取**裁剪盒内部**的 scroll 尺寸：裁剪盒把溢出藏起来了，
  // 直接量 documentElement 永远是画布尺寸，门禁就失效了。
  const clip = document.getElementById('hybrid-clip');
  return {
    visible_elements: visible,
    absolute_elements: absolute,
    absolute_ratio: visible ? absolute / visible : 0,
    flex_elements: flex,
    grid_elements: grid,
    widgets: widgets,
    table_rows: tag('table tr'),
    content_width: clip ? clip.scrollWidth : doc.scrollWidth,
    content_height: clip ? clip.scrollHeight : doc.scrollHeight,
    scroll_width: doc.scrollWidth,
    scroll_height: doc.scrollHeight,
    client_width: doc.clientWidth,
    client_height: doc.clientHeight,
  };
}"""


def render_html(html_path: Path, png_path: Path, width: int, height: int) -> dict:
    from playwright.sync_api import sync_playwright

    errors: list[str] = []
    structure: dict = {}
    with sync_playwright() as driver:
        browser = driver.chromium.launch()
        context = browser.new_context(
            viewport={"width": int(width), "height": int(height)}, device_scale_factor=1
        )
        page = context.new_page()
        page.on("console", lambda msg: errors.append(msg.text) if msg.type == "error" else None)
        page.goto(html_path.resolve().as_uri(), wait_until="load")
        page.wait_for_timeout(400)
        try:
            structure = page.evaluate(STRUCTURE_JS) or {}
        except Exception as exc:  # noqa: BLE001 - 度量失败不该让整轮渲染失败
            structure = {"error": f"{type(exc).__name__}: {exc}"}
        # 只截视口：页面溢出多少都按画布裁，和"用户看到的第一屏"一致。
        page.screenshot(
            path=str(png_path),
            clip={"x": 0, "y": 0, "width": int(width), "height": int(height)},
        )
        browser.close()
    return {"console_errors": errors[:5], "structure": structure}


def structure_gate(structure: dict, coverage: float, canvas: dict | None = None) -> dict:
    """结构门禁：文案覆盖率 + 绝对定位占比 + 语义控件统计。

    `absolute_ratio > 0.15` 就是"绝对定位 div 海洋"的确定性指纹——v1 的 FluxWeaver
    稿子 DOM 里 152 个可见元素全部 absolute，下游判定互相遮挡后只剩 3 个容器，
    Axure 只出了 4 个控件。这个指标比看总分更早发现问题。
    """
    widgets = {str(k): int(v or 0) for k, v in (structure.get("widgets") or {}).items()}
    total_widgets = sum(widgets.values())
    ratio = float(structure.get("absolute_ratio") or 0.0)
    coverage = float(coverage)
    reasons: list[str] = []
    if coverage < TEXT_COVERAGE_MIN:
        reasons.append("text-coverage")
    if ratio > ABSOLUTE_RATIO_MAX:
        reasons.append("absolute-ratio")
    # 画布溢出：内容比画布高/宽，下游 DOM 采集会把它当画布（Figma 画板被拉伸），
    # 评分时再被压回原尺寸——整页纵向压扁，是"看起来对但分数掉一截"的典型原因。
    overflow = {}
    if canvas:
        content_w = float(
            structure.get("content_width") or structure.get("scroll_width") or 0
        )
        content_h = float(
            structure.get("content_height") or structure.get("scroll_height") or 0
        )
        width = float(canvas.get("width") or 0)
        height = float(canvas.get("height") or 0)
        if width and content_w > width * 1.01:
            overflow["width"] = [round(width), round(content_w)]
        if height and content_h > height * 1.01:
            overflow["height"] = [round(height), round(content_h)]
        if overflow:
            reasons.append("canvas-overflow")
    return {
        "ok": not reasons,
        "reasons": reasons,
        "absolute_ratio": round(ratio, 3),
        "absolute_elements": int(structure.get("absolute_elements") or 0),
        "visible_elements": int(structure.get("visible_elements") or 0),
        "text_coverage": round(coverage, 3),
        "semantic_widgets": {**widgets, "total": total_widgets},
        "flex_elements": int(structure.get("flex_elements") or 0),
        "grid_elements": int(structure.get("grid_elements") or 0),
        "table_rows": int(structure.get("table_rows") or 0),
        "canvas_overflow": overflow,
    }


def text_coverage(html: str, pack: dict) -> float:
    """HTML 里逐字出现了多少条原始 OCR 文案（防"整页贴图"式作弊）。

    v2 的 pack 不再带逐条坐标，所以这里从 `content_outline` 还原文案集合
    （表格取每个单元格，行文案按 `｜` 拆回单元格），口径与 v1 完全一致：
    一条文案在 HTML 里**逐字**出现过才算命中，不接受模糊匹配。
    """
    texts = _outline_texts(pack)
    if not texts:
        return 1.0
    haystack = html.replace("\n", "")
    hit = sum(1 for text in texts if text in haystack)
    return round(hit / float(len(texts)), 3)


def _outline_texts(pack: dict) -> list[str]:
    """把 `content_outline` 还原成原始文案列表（去重前先去空白、丢掉单字符噪声）。"""
    raw: list[str] = []
    for section in pack.get("content_outline") or []:
        table = section.get("table")
        if isinstance(table, dict):
            raw.extend(str(cell) for cell in table.get("columns") or [])
            for row in table.get("rows") or []:
                raw.extend(str(cell) for cell in row)
            continue
        for item in section.get("items") or []:
            raw.extend(part.strip() for part in str(item).split("｜"))
        for card in section.get("cards") or []:
            for item in card:
                raw.extend(part.strip() for part in str(item).split("｜"))
    return [text for text in raw if len(text.strip()) >= 2]


def _generate_and_score(messages, out_dir: Path, index: int, width: int, height: int, cfg, *, label: str, background: str = "") -> dict:
    """一次 VLM 生成 + 渲染 + 打分 + 结构门禁（Round 1/2 共用）。"""
    from src.app.services.llm.llm_service import call_vlm

    started = time.time()
    raw = call_vlm(messages, cfg)
    vlm_seconds = time.time() - started
    html, unit_fixes = repair_css_units(extract_html(raw))
    html = normalise_html(html, width, height, background)
    html_path = out_dir / f"{label}.html"
    html_path.write_text(html, encoding="utf-8")
    render_png = out_dir / f"{label}_browser.png"
    info = render_html(html_path, render_png, width, height)
    metrics = score_pair(ref_path_for(out_dir), render_png)
    coverage = text_coverage(html, _pack_for(out_dir))
    gate = structure_gate(
        info.get("structure") or {}, coverage, canvas={"width": width, "height": height}
    )
    return {
        "round": index,
        "html": str(html_path),
        "browser_png": str(render_png),
        "vlm_seconds": round(vlm_seconds, 2),
        "total_seconds": round(time.time() - started, 2),
        "html_chars": len(html),
        "console_errors": info["console_errors"],
        "metrics": metrics,
        "text_coverage": coverage,
        "structure": info.get("structure") or {},
        "gate": gate,
        "usable": bool(gate["ok"]),
        "css_unit_fixes": unit_fixes,
        "accepted": False,
    }


def score_pair(ref_path: Path, render_path: Path) -> dict:
    from src.app.utils.pixel_metrics import compare_images
    import cv2

    ref = cv2.imread(str(ref_path))
    new = cv2.imread(str(render_path))
    if ref is None or new is None:
        return {"error": "unreadable"}
    if new.shape[:2] != ref.shape[:2]:
        new = cv2.resize(new, (ref.shape[1], ref.shape[0]), interpolation=cv2.INTER_AREA)
    report = compare_images(ref, new)
    diff = report["diff"]
    peak = diff.max(axis=2)
    return {
        "mean": round(report["mean"], 3),
        "ink_mean": round(report["ink_mean"], 3),
        "within30": round(100.0 - float((peak > 30).mean() * 100.0), 2),
        "within15": round(100.0 - float((peak > 15).mean() * 100.0), 2),
        "over30_pct": round(report["over30_pct"], 2),
    }


def _side_by_side(ref_path: Path, other_path: Path, out_path: Path) -> Path:
    import cv2
    import numpy as np

    left = cv2.imread(str(ref_path))
    right = cv2.imread(str(other_path))
    if right.shape[:2] != left.shape[:2]:
        right = cv2.resize(right, (left.shape[1], left.shape[0]))
    canvas = np.concatenate(
        [left, np.full((left.shape[0], 8, 3), 255, np.uint8), right], axis=1
    )
    cv2.imwrite(str(out_path), canvas)
    return out_path


def _misalignment_hints(ref_path: Path, render_path: Path, limit: int = 4) -> list[str]:
    """给 Round 2 的结构化线索：把差异最大的 40×40 块换算成百分比坐标。"""
    import cv2
    import numpy as np

    ref = cv2.imread(str(ref_path))
    new = cv2.imread(str(render_path))
    if new.shape[:2] != ref.shape[:2]:
        new = cv2.resize(new, (ref.shape[1], ref.shape[0]))
    diff = np.abs(new.astype(np.int16) - ref.astype(np.int16)).max(axis=2)
    height, width = diff.shape
    block = 40
    cells = []
    for y in range(0, height, block):
        for x in range(0, width, block):
            share = float((diff[y : y + block, x : x + block] > 40).mean())
            if share > 0.55:
                cells.append((share, x, y))
    cells.sort(reverse=True)
    hints = []
    for share, x, y in cells[:limit]:
        hints.append(
            "区域 x≈%d%% y≈%d%%（%d,%d）差异占比 %.0f%%"
            % (round(x * 100 / max(1, width)), round(y * 100 / max(1, height)), x, y, share * 100)
        )
    return hints


def _pack_for(out_dir: Path) -> dict:
    return json.loads((out_dir / "grounding_pack.json").read_text(encoding="utf-8"))


def ref_path_for(out_dir: Path) -> Path:
    """从 run 目录里的 pack 反查原图路径（_generate_and_score 只需要打分用）。"""
    pack_path = out_dir / "grounding_pack.json"
    pack = json.loads(pack_path.read_text(encoding="utf-8"))
    return Path(pack["image"])


def _pick_best(entries: list[dict]) -> tuple[dict, bool]:
    """门禁优先、分数次之。返回 (胜出稿, 是否至少有一份过门禁)。"""
    usable = [entry for entry in entries if (entry.get("gate") or {}).get("ok")]
    pool = usable or entries
    winner = max(pool, key=lambda entry: entry["metrics"].get("within30", 0))
    for entry in entries:
        entry["accepted"] = entry is winner
    return winner, bool(usable)


def compose_html(pack: dict, ref_path: Path, out_dir: Path, *, rounds: int, cfg) -> dict:
    """跑 1~2 轮合成；返回胜出稿与逐轮成绩。

    Round 2 默认关（`--rounds 1`）：三轮实测下来"整篇重写"是稳定负收益
    （93.80 / 86.34 / 76.50），而它要花掉一倍时间。留着是为了下一轮改成
    "局部重画"之后能直接接管。
    """
    canvas = pack["canvas"]
    width, height = int(canvas["width"]), int(canvas["height"])
    background = str(canvas.get("background") or "")
    image_uri = _data_uri(ref_path, PROMPT_IMAGE_MAX_EDGE)
    rounds_report: list[dict] = []

    attempts = max(1, int(ROUND1_ATTEMPTS))
    for attempt in range(1, attempts + 1):
        # Round 1 允许重试：同一个 prompt 上模型偶尔会把深色页面写成浅色（实测
        # marketplace 一轮 95.69、下一轮 57.82，整页亮底）。重试一次取较好的那份。
        entry = _generate_and_score(
            _user_round1(pack, image_uri),
            out_dir,
            1,
            width,
            height,
            cfg,
            label=f"r1a{attempt}",
            background=background,
        )
        rounds_report.append(entry)
        print(
            "[vlm ] r1a%d  chars=%d  vlm=%.1fs  w30=%.2f w15=%.2f mean=%.3f  "
            "abs=%.0f%% widgets=%d cov=%.2f  gate=%s"
            % (
                attempt,
                entry["html_chars"],
                entry["vlm_seconds"],
                entry["metrics"].get("within30", 0),
                entry["metrics"].get("within15", 0),
                entry["metrics"].get("mean", 0),
                entry["gate"]["absolute_ratio"] * 100.0,
                entry["gate"]["semantic_widgets"]["total"],
                entry["text_coverage"],
                "ok" if entry["gate"]["ok"] else "/".join(entry["gate"]["reasons"]),
            )
        )

    best, gate_passed = _pick_best(rounds_report)

    if rounds > 1:
        previous_png = Path(best["browser_png"])
        _side_by_side(ref_path, previous_png, out_dir / "round1_pair.png")  # 留档给人看
        messages = _user_round2(
            pack,
            [
                _data_uri(ref_path, PROMPT_IMAGE_MAX_EDGE),
                _data_uri(previous_png, PROMPT_IMAGE_MAX_EDGE),
            ],
            best["metrics"],
            _misalignment_hints(ref_path, previous_png),
        )
        entry = _generate_and_score(
            messages, out_dir, 2, width, height, cfg, label="round2", background=background
        )
        rounds_report.append(entry)
        # 防退化守卫：只有"门禁通过 + 分数更高"才换稿，否则保留 Round 1。
        if entry["gate"]["ok"] and entry["metrics"].get("within30", 0) > best["metrics"].get(
            "within30", 0
        ):
            entry["accepted"] = True
            best["accepted"] = False
            best = entry
        print(
            "[vlm ] round2  chars=%d  vlm=%.1fs  w30=%.2f  gate=%s%s"
            % (
                entry["html_chars"],
                entry["vlm_seconds"],
                entry["metrics"].get("within30", 0),
                "ok" if entry["gate"]["ok"] else "/".join(entry["gate"]["reasons"]),
                "" if entry["accepted"] else "  (未采纳)",
            )
        )

    if best is None:
        raise RuntimeError("没有任何可渲染的 HTML")
    final_html = out_dir / "final.html"
    shutil.copyfile(best["html"], final_html)
    return {
        "final_html": str(final_html),
        "winner_round": best["round"],
        "winner_label": Path(best["html"]).stem,
        "gate_passed": gate_passed,
        "structure_degraded": not gate_passed,
        "rounds": rounds_report,
    }


# ── 阶段三：双端发射 ────────────────────────────────────────────────────────


def _run(
    cmd: list[str],
    *,
    cwd: Path,
    timeout: int = 900,
    env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess:
    return subprocess.run(
        cmd, cwd=str(cwd), capture_output=True, text=True, timeout=timeout, env=env
    )


def _viewport_env(viewport: tuple[int, int] | None) -> dict[str, str] | None:
    """把 DOM 采集的视口对齐到画布尺寸（只改环境变量，不碰 `--route dom` 一行代码）。

    采集端的视口默认 1440×900，且**画布高度取 max(视口, 内容)**：
    FluxWeaver 原图只有 826 高，产出的画板却是 900——评分时 900 被压回 826，
    整页纵向压扁 8.9%，browser→Figma 白掉一截。把视口钉成画布尺寸就没有这层缩放了。
    """
    if not viewport:
        return None
    width, height = int(viewport[0]), int(viewport[1])
    if width <= 0 or height <= 0:
        return None
    env = dict(os.environ)
    env["PLAYWRIGHT_VIEWPORT_WIDTH"] = str(width)
    env["PLAYWRIGHT_VIEWPORT_HEIGHT"] = str(height)
    return env


def emit_dom(
    html_path: Path, run_dir: Path, *, tool: str, viewport: tuple[int, int] | None = None
) -> dict:
    """用现有生产入口把 HTML 送进 `--route dom`（不改任何编译器代码）。"""
    run_dir.mkdir(parents=True, exist_ok=True)
    cmd = [
        sys.executable,
        "-m",
        "src.main",
        "--url",
        html_path.resolve().as_uri(),
        "--route",
        "dom",
        "--tool",
        tool,
        "--output-dir",
        str(run_dir),
    ]
    started = time.time()
    result = _run(cmd, cwd=PROJECT_ROOT, env=_viewport_env(viewport))
    return {
        "command": " ".join(cmd[1:]),
        "viewport": list(viewport) if viewport else None,
        "exit": result.returncode,
        "seconds": round(time.time() - started, 2),
        "stdout_tail": (result.stdout or "").strip().splitlines()[-6:],
        "stderr_tail": (result.stderr or "").strip().splitlines()[-4:],
    }


def export_figma(run_dir: Path, *, timeout: int = 300) -> dict:
    """把已发射的设计稿导出成 PNG 并同口径打分（复用 figma_replay.py）。"""
    cmd = [
        sys.executable,
        str(PROJECT_ROOT / "scripts" / "figma_replay.py"),
        "--out",
        str(run_dir),
        "--design",
        "12_design.json",
        "--readback-depth",
        "8",
        "--timeout",
        str(timeout),
        "--no-font-report",
        "--no-roundtrip",
    ]
    started = time.time()
    result = _run(cmd, cwd=PROJECT_ROOT, timeout=timeout + 300)
    export_png = run_dir / "figma_render.png"
    return {
        "exit": result.returncode,
        "seconds": round(time.time() - started, 2),
        "export_png": str(export_png) if export_png.is_file() else None,
        "stdout_tail": (result.stdout or "").strip().splitlines()[-8:],
        "stderr_tail": (result.stderr or "").strip().splitlines()[-4:],
    }


def count_native_controls(design_path: Path) -> dict:
    """Axure/Figma 侧的原生交互控件统计（HTML 语义带来的净增量）。"""
    if not design_path.is_file():
        return {}
    design = json.loads(design_path.read_text(encoding="utf-8"))
    counts: dict[str, int] = {}
    for element in design.get("elements") or []:
        kind = str(element.get("type") or "").lower()
        if kind in {"button", "input"}:
            counts[kind] = counts.get(kind, 0) + 1
    return counts


def emit_axure(
    html_path: Path, out_root: Path, *, viewport: tuple[int, int] | None = None
) -> dict:
    """Axure：两次独立运行 + 逐字节比对（等价 `--generate-twice`）。"""
    first = emit_dom(html_path, out_root / "ax1", tool="axure", viewport=viewport)
    second = emit_dom(html_path, out_root / "ax2", tool="axure", viewport=viewport)
    a = out_root / "ax1" / "prototype.rp"
    b = out_root / "ax2" / "prototype.rp"
    digest_a = hashlib.sha256(a.read_bytes()).hexdigest() if a.is_file() else ""
    digest_b = hashlib.sha256(b.read_bytes()).hexdigest() if b.is_file() else ""
    evidence_path = out_root / "ax1" / "axure_evidence.json"
    evidence = (
        json.loads(evidence_path.read_text(encoding="utf-8"))
        if evidence_path.is_file()
        else {}
    )
    return {
        "runs": [first, second],
        "identical": bool(digest_a) and digest_a == digest_b,
        "sha256": digest_a,
        "size": a.stat().st_size if a.is_file() else 0,
        "self_check": (evidence.get("self_check") or {}).get("ok"),
        "integrity": (evidence.get("integrity") or {}).get("ok"),
        "comparison": (evidence.get("comparison") or {}).get("ok"),
        "content_mismatches": (evidence.get("comparison") or {}).get("content_mismatches"),
        "pages": (evidence.get("inspection") or {}).get("page_count"),
        "widgets": (evidence.get("comparison") or {}).get("widget_count"),
        "assets": (evidence.get("inspection") or {}).get("asset_count"),
        "native_controls": count_native_controls(out_root / "ax1" / "12_design.json"),
    }


# ── 编排 ────────────────────────────────────────────────────────────────────


def run_once(
    image_path: Path,
    out_dir: Path,
    *,
    rounds: int,
    emit: set[str],
    cfg,
    resume: bool = False,
    llm_info: dict | None = None,
) -> dict:
    out_dir.mkdir(parents=True, exist_ok=True)
    started = time.time()
    if resume:
        # 复用已产出的 pack + final.html，只补发射与打分：VLM 那几分钟不重跑。
        pack_path = out_dir / "grounding_pack.json"
        report_path = out_dir / "hybrid_report.json"
        final_html_path = out_dir / "final.html"
        if pack_path.is_file() and report_path.is_file() and final_html_path.is_file():
            print(f"[pack ] resume：复用 {pack_path.name} 与 final.html")
            previous = json.loads(report_path.read_text(encoding="utf-8"))
            pack = json.loads(pack_path.read_text(encoding="utf-8"))
            composition = previous["composition"]
            if llm_info:
                previous["llm"] = llm_info
            return _emit_phase(
                image_path, out_dir, pack, composition, previous, emit, started
            )
        print("[pack ] resume 失败：缺 pack/final.html，改为完整跑一遍")
    print(f"[pack ] {image_path} -> {out_dir}")
    pack = build_grounding_pack(image_path, out_dir)
    print(
        "[pack ] %.2fs  texts=%d sections=%d tables=%d assets=%d  coords_in_prompt=%s"
        % (
            pack["meta"]["perception_seconds"],
            pack["meta"]["text_count"],
            pack["meta"]["section_count"],
            pack["meta"]["table_count"],
            pack["meta"]["asset_count"],
            pack["meta"]["coordinates_in_prompt"],
        )
    )
    composition = compose_html(pack, image_path, out_dir, rounds=rounds, cfg=cfg)
    result: dict[str, Any] = {
        "schema_version": "hybrid-prototype/2.0",
        "image": str(image_path),
        "out": str(out_dir),
        "pack": pack["meta"],
        "pack_schema": pack.get("schema_version"),
        "llm": llm_info or {},
        "composition": composition,
        "total_seconds": round(time.time() - started, 2),
        "emit": {},
    }
    return _emit_phase(image_path, out_dir, pack, composition, result, emit, started)


def _ensure_clip(html_path: Path, width: int, height: int) -> Path:
    """确保待发射的 HTML 有定尺裁剪盒（`--resume` 复用旧产物时补一层，幂等）。"""
    html = html_path.read_text(encoding="utf-8")
    if "hybrid-clip" in html:
        return html_path
    html_path.write_text(clip_body(html, width, height), encoding="utf-8")
    return html_path

def _emit_phase(
    image_path: Path,
    out_dir: Path,
    pack: dict,
    composition: dict,
    result: dict,
    emit: set[str],
    started: float,
) -> dict:
    final_html = Path(composition["final_html"])
    result.setdefault("emit", {})
    canvas = pack.get("canvas") or {}
    viewport = (int(canvas.get("width") or 0), int(canvas.get("height") or 0))
    if viewport[0] and viewport[1]:
        final_html = _ensure_clip(final_html, viewport[0], viewport[1])
    if "figma" in emit:
        run_dir = out_dir / "run_figma"
        result["emit"]["dom_figma"] = emit_dom(
            final_html, run_dir, tool="figma", viewport=viewport
        )
        export = export_figma(run_dir)
        result["emit"]["figma_export"] = export
        # 胜出稿的渲染图必须从记录里取：Round 1 有重试时文件名是 r1a1/r1a2，
        # 按 "round{n}_browser.png" 拼路径会取不到（resume 时踩过一次）。
        accepted = [e for e in composition.get("rounds") or [] if e.get("accepted")]
        ref_render = (
            Path(accepted[0]["browser_png"])
            if accepted
            else out_dir / f"round{composition['winner_round']}_browser.png"
        )
        if export.get("export_png"):
            result["emit"]["figma_vs_browser"] = score_pair(ref_render, Path(export["export_png"]))
            result["emit"]["figma_vs_ref"] = score_pair(image_path, Path(export["export_png"]))
            _side_by_side(ref_render, Path(export["export_png"]), out_dir / "figma_pair.png")
    if "axure" in emit:
        result["emit"]["axure"] = emit_axure(final_html, out_dir, viewport=viewport)
    result["total_seconds"] = round(time.time() - started, 2)
    (out_dir / "hybrid_report.json").write_text(
        json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    return result


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="混合路线最小原型")
    parser.add_argument("--image", required=True, type=Path)
    parser.add_argument("--out", required=True, type=Path)
    # Round 2 是"整篇重写"，三轮实测稳定负收益（93.80 / 86.34 / 76.50）且耗时翻倍，
    # 所以默认关。留着开关是为了下一轮改成"局部重画"后能直接接管。
    parser.add_argument("--rounds", type=int, default=1, choices=[1, 2])
    parser.add_argument(
        "--attempts", type=int, default=2, help="Round 1 的重试次数（默认 2，取较好的一份）"
    )
    parser.add_argument("--resume", action="store_true", help="复用已有 pack/final.html，只补发射")
    parser.add_argument(
        "--emit",
        default="figma,axure",
        help="逗号分隔：figma / axure / none",
    )
    # 模型切换参数：本轮只用它跑 qwen3-vl-plus，下一轮单变量换模型时不必改代码。
    # Key 只认环境变量名，**任何情况下都不打印明文**。
    parser.add_argument("--model", default="", help="覆盖视觉模型名（默认沿用 VISION_MODEL）")
    parser.add_argument("--base-url", default="", help="覆盖视觉模型 base_url")
    parser.add_argument(
        "--api-key-env",
        default="",
        help="从这个环境变量读 Key（默认 VISION_API_KEY）；只记录变量名，不记录值",
    )
    return parser


def apply_llm_overrides(cfg, *, model: str = "", base_url: str = "", api_key_env: str = ""):
    """按参数覆盖视觉模型配置。返回 (cfg, 可安全落盘的描述)。

    `--api-key-env` 只从**环境变量**里取 Key：命令行传 Key 会进 shell 历史与进程表，
    落进报告就更糟。返回体只留变量名和"有没有取到"，不留值。
    """
    from dataclasses import replace

    model = str(model or "").strip()
    base_url = str(base_url or "").strip()
    api_key_env = str(api_key_env or "").strip() or "VISION_API_KEY"
    key = os.environ.get(api_key_env) or ""

    updates: dict[str, Any] = {}
    if model:
        updates["vision_model"] = model
    if base_url:
        updates["vision_base_url"] = base_url
    if key:
        updates["vision_api_key"] = key
    if updates:
        try:
            cfg = replace(cfg, **updates)
        except TypeError:  # 老配置对象不是 dataclass 时退回逐字段赋值
            for name, value in updates.items():
                setattr(cfg, name, value)

    info = {
        "model": str(getattr(cfg, "vision_model", "")),
        "base_url": str(getattr(cfg, "vision_base_url", "")),
        "api_key_env": api_key_env,
        "api_key_present": bool(getattr(cfg, "vision_api_key", None)),
        # Key 的来源只说"从环境变量取到 / 用配置里的"，值一律不落盘。
        "key_source": "env" if key else "config",
        # 只列**配置项**覆盖，Key 不算（它是凭据，不是选型参数）。
        "overrides": sorted(name for name in updates if name != "vision_api_key"),
    }
    return cfg, info


def main(argv: list[str] | None = None) -> int:
    global ROUND1_ATTEMPTS
    args = _parser().parse_args(argv)
    ROUND1_ATTEMPTS = max(1, int(args.attempts))
    from src.config import load_config

    cfg, llm_info = apply_llm_overrides(
        load_config(),
        model=getattr(args, "model", ""),
        base_url=getattr(args, "base_url", ""),
        api_key_env=getattr(args, "api_key_env", ""),
    )
    print(
        "[llm ] model=%s base_url=%s key_env=%s key_present=%s"
        % (
            llm_info["model"],
            llm_info["base_url"],
            llm_info["api_key_env"],
            llm_info["api_key_present"],
        )
    )
    emit = {item.strip() for item in str(args.emit).split(",") if item.strip() and item != "none"}
    try:
        report = run_once(
            args.image,
            args.out,
            rounds=args.rounds,
            emit=emit,
            cfg=cfg,
            resume=args.resume,
            llm_info=llm_info,
        )
    except Exception as exc:  # noqa: BLE001 - 原型失败要能看到原因
        print(f"[FAIL] {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    composition = report["composition"]
    print(
        "[done] winner=round%s  total=%.1fs  report=%s"
        % (
            composition["winner_round"],
            report["total_seconds"],
            args.out / "hybrid_report.json",
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
