# -*- coding: utf-8 -*-
"""像素标尺：正交骨架、逐元素取色、主导色板（零 Token / 纯 NumPy）。

VLM 擅长"这块是什么"，不擅长"它有多高、什么色号"。这一层把所有**可测量**的东西
先算出来：水平色带的精确 y 区间与底色、纵向分栏的 x 区间与宽度、每段文字的
前景/背景 Hex 与字高、全页主色板。模型只按真值落布局，不再靠目测。

所有计算都在缩略图上做（长边 256），单页 <30ms。
"""

from __future__ import annotations

from typing import Any

import numpy as np

#: 缩略图长边（标尺精度约 1/scale 像素，最终坐标一律换算回原图）
_SMALL_EDGE = 256
#: 相邻行/列色差超过它就算一条边界（RGB 最大通道差）
_EDGE_DELTA = 14
#: 过短的色带/分栏当噪声并进邻居
_MIN_BAND_PX = 10
_MIN_COLUMN_PX = 36


def _hex(rgb) -> str:
    r, g, b = (int(max(0, min(255, round(float(v))))) for v in rgb[:3])
    return "#%02x%02x%02x" % (r, g, b)


def _shrink(image: np.ndarray) -> tuple[Any, float]:
    """缩到长边 256（面积平均），返回 (缩略图, 缩放比)。"""
    import cv2

    height, width = image.shape[:2]
    scale = _SMALL_EDGE / float(max(height, width))
    if scale >= 1.0:
        return image, 1.0
    small = cv2.resize(
        image, (max(1, int(round(width * scale))), max(1, int(round(height * scale)))),
        interpolation=cv2.INTER_AREA,
    )
    return small, scale


def _runs(labels: list[int]) -> list[tuple[int, int]]:
    """把连续相同的标签压成 [(start, end_exclusive), …]。"""
    if not labels:
        return []
    out: list[tuple[int, int]] = []
    start = 0
    for index in range(1, len(labels)):
        if labels[index] != labels[start]:
            out.append((start, index))
            start = index
    out.append((start, len(labels)))
    return out


def _merge_short(runs: list[tuple[int, int]], minimum: int) -> list[tuple[int, int]]:
    """吞掉过短的段（并进前一段）。"""
    merged: list[tuple[int, int]] = []
    for start, end in runs:
        if merged and (end - start) < minimum:
            merged[-1] = (merged[-1][0], end)
        else:
            merged.append((start, end))
    return merged


def _median_rows(small: np.ndarray) -> np.ndarray:
    """每行的中位色（对列取中位，抗文字/图标干扰）。"""
    return np.median(small.reshape(small.shape[0], small.shape[1], -1), axis=1)


#: 行主导色采样的列数：24 列足以覆盖"全宽色带 + 局部图块"，又不至于把 16px 的文字
#: 当成一条色带。中位数在"半宽色块"上会漂到中间色，主导色不会。
_ROW_SAMPLES = 24


def _dominant_rows(small: np.ndarray, samples: int = _ROW_SAMPLES) -> np.ndarray:
    """每行的**主导色**：在等距 24 列上取样、量化后取众数桶内的均值。

    为什么不用中位数：一条横跨半页的深色横幅，中位数会被另半页的白底拉回浅灰，
    整条色带就测不出准确 Hex（t3 底部深灰吸底横幅就是这么丢的）。主导色看的是
    "这一行最多像素是什么颜色"，局部文字/图块只占少数采样点。
    """
    height, width = small.shape[:2]
    if height == 0 or width == 0:
        return np.zeros((max(1, height), 3), np.float32)
    count = int(min(max(2, samples), width))
    xs = np.linspace(0, width - 1, count).astype(int)
    picked = small[:, xs, :3].astype(np.int16)
    quantised = picked // 32
    code = quantised[..., 0] * 64 + quantised[..., 1] * 8 + quantised[..., 2]
    out = np.zeros((height, 3), np.float32)
    for y in range(height):
        codes = code[y]
        counts = np.bincount(codes, minlength=512)
        winner = int(counts.argmax())
        mask = codes == winner
        out[y] = picked[y][mask].mean(axis=0) if mask.any() else picked[y].mean(axis=0)
    return out


def _median_cols(small: np.ndarray) -> np.ndarray:
    return np.median(small.reshape(small.shape[0], small.shape[1], -1), axis=0)


def _label_by_delta(colors: np.ndarray, delta: float = _EDGE_DELTA) -> list[int]:
    """按"与当前段首色的差"断段。

    相邻列差不行：缩略图的面积插值会把 14 级台阶摊成每列 8 级，永远触发不了阈值。
    与段首比则是累积量，渐变边界也能断开。
    """
    labels = [0]
    anchor = colors[0].astype(np.float32)
    for index in range(1, len(colors)):
        colour = colors[index].astype(np.float32)
        if float(np.abs(colour - anchor).max()) > delta:
            labels.append(labels[-1] + 1)
            anchor = colour
        else:
            labels.append(labels[-1])
    return labels


def layout_skeleton(image: np.ndarray, canvas: tuple[int, int] | None = None) -> dict:
    """正交骨架：主水平色带 + 主纵向分栏（坐标一律换算回原图）。"""
    if image is None or getattr(image, "size", 0) == 0:
        return {"bands": [], "columns": [], "seconds": 0.0}
    height, width = image.shape[:2]
    small, scale = _shrink(image)
    inv = 1.0 / scale if scale > 0 else 1.0

    rows = _dominant_rows(small)
    row_runs = _merge_short(_runs(_label_by_delta(rows)), max(1, int(_MIN_BAND_PX * scale)))
    bands = []
    for start, end in row_runs[:10]:
        y0, y1 = int(round(start * inv)), int(round(end * inv))
        if y1 - y0 < 4:
            continue
        bg = np.median(rows[start:end], axis=0)
        bands.append(
            {"y0": y0, "y1": min(height, y1), "h": max(1, y1 - y0), "bg": _hex(bg)}
        )

    # 纵向分栏只在"中间最大的一条带"里扫，避免顶栏按钮把整页切成碎条
    columns: list[dict] = []
    if bands:
        # 扫"主区"而不是"最高的那条带"：最高的常常是整片白色正文，
        # 里面没有分栏信息；去掉顶部 15% 与底部 5% 的整段更有代表性。
        s0 = int(round(small.shape[0] * 0.15))
        s1 = max(s0 + 8, int(round(small.shape[0] * 0.95)))
        if s1 - s0 >= 8:
            cols = _median_cols(small[s0:s1])
            col_runs = _merge_short(
                _runs(_label_by_delta(cols)), max(1, int(_MIN_COLUMN_PX * scale))
            )
            spans = [(a, b) for a, b in col_runs if (b - a) >= _MIN_COLUMN_PX * scale]
            if len(spans) >= 2 and sum(b - a for a, b in spans) >= 0.6 * small.shape[1]:
                for start, end in spans[:6]:
                    x0, x1 = int(round(start * inv)), int(round(end * inv))
                    if x1 - x0 < 24:
                        continue
                    bg = np.median(cols[start:end], axis=0)
                    columns.append(
                        {
                            "x0": x0,
                            "x1": min(width, x1),
                            "w": max(1, x1 - x0),
                            "bg": _hex(bg),
                            "divider": x0,
                        }
                    )
    return {"bands": bands, "columns": columns}


def probe_text_colors(image: np.ndarray, boxes: list[list[int]]) -> list[dict]:
    """逐条 OCR 框取「墨水前景 / 局部背景 / 字高 / 粗细倾向」。"""
    if image is None or getattr(image, "size", 0) == 0:
        return []
    height, width = image.shape[:2]
    rows: list[dict] = []
    for box in boxes or []:
        try:
            x, y, w, h = (int(v) for v in box)
        except (TypeError, ValueError):
            continue
        x0, y0 = max(0, x), max(0, y)
        x1, y1 = min(width, x + w), min(height, y + h)
        if x1 - x0 < 2 or y1 - y0 < 2:
            continue
        patch = image[y0:y1, x0:x1].reshape(-1, 3).astype(np.float32)
        background = np.median(patch, axis=0)
        distance = np.abs(patch - background).max(axis=1)
        ink_mask = distance > max(18.0, float(np.percentile(distance, 55)))
        if int(ink_mask.sum()) < 6:
            continue
        ink = np.median(patch[ink_mask], axis=0)
        # 局部背景：框外 6px 环带
        rx0, ry0 = max(0, x0 - 6), max(0, y0 - 6)
        rx1, ry1 = min(width, x1 + 6), min(height, y1 + 6)
        ring = image[ry0:ry1, rx0:rx1].reshape(-1, 3).astype(np.float32)
        ring_bg = np.median(ring, axis=0)
        rows.append(
            {
                "box": [x0, y0, x1 - x0, y1 - y0],
                "ink": _hex(ink),
                "bg": _hex(ring_bg),
                "font_px": int(round((y1 - y0) * 0.74)),
                "weight": "bold" if float(ink_mask.mean()) >= 0.28 else "regular",
            }
        )
    return rows


def palette(image: np.ndarray, *, top: int = 6) -> dict:
    """主导色板：面积够大的表面底色 + 高对比强调色。"""
    if image is None or getattr(image, "size", 0) == 0:
        return {"surfaces": [], "accents": []}
    small, _ = _shrink(image)
    flat = small.reshape(-1, 3).astype(np.int16)
    quant = (flat // 16) * 16
    keys, counts = np.unique(quant, axis=0, return_counts=True)
    order = np.argsort(-counts)
    total = float(max(1, flat.shape[0]))
    surfaces: list[str] = []
    for index in order[: top * 3]:
        if counts[index] / total < 0.006:
            continue
        hex_value = _hex(keys[index] + 8)
        if hex_value not in surfaces:
            surfaces.append(hex_value)
        if len(surfaces) >= top:
            break
    accents: list[str] = []
    base_hex = (surfaces[0] if surfaces else "#ffffff")[1:]
    base = np.array(list(bytes.fromhex(base_hex)), dtype=np.int16)
    for index in order:
        if counts[index] / total < 0.0004:
            break
        colour = keys[index] + 8
        if int(np.abs(colour - base).max()) >= 80:
            hex_value = _hex(colour)
            if hex_value not in accents and hex_value not in surfaces:
                accents.append(hex_value)
        if len(accents) >= 4:
            break
    return {"surfaces": surfaces, "accents": accents}


def compact_brief(skeleton: dict, palette_info: dict, probes: list[dict], limit: int = 14) -> str:
    """给 R1 的紧凑摘要（控制在 ~600 字符内）。"""
    lines: list[str] = []
    bands = [b for b in (skeleton.get("bands") or []) if b.get("h", 0) >= 12][:6]
    if bands:
        lines.append(
            "色带 y(px): "
            + " | ".join("%d-%d h=%d %s" % (b["y0"], b["y1"], b["h"], b["bg"]) for b in bands)
        )
    columns = [c for c in (skeleton.get("columns") or []) if c.get("w", 0) >= 60][:5]
    if columns:
        lines.append(
            "分栏 x(px): "
            + " | ".join("%d-%d w=%d" % (c["x0"], c["x1"], c["w"]) for c in columns)
        )
    if palette_info and palette_info.get("surfaces"):
        lines.append("主色板: " + " ".join(palette_info["surfaces"][:6]))
        if palette_info.get("accents"):
            lines.append("强调色: " + " ".join(palette_info["accents"][:4]))
    if probes:
        sample = probes[:limit]
        lines.append(
            "文字取色(前%d条): " % len(sample)
            + " | ".join(
                "%s ink=%s bg=%s %dpx %s" % (row["box"][:4], row["ink"], row["bg"], row["font_px"], row["weight"])
                for row in sample[:8]
            )
        )
    return "\n".join(lines)


def measure(image: np.ndarray, boxes: list[list[int]]) -> dict:
    """一次性算完三类标尺，供感知层落盘。"""
    import time

    started = time.time()
    skeleton = layout_skeleton(image)
    probes = probe_text_colors(image, boxes)
    colours = palette(image)
    return {
        "skeleton": skeleton,
        "text_probe": probes,
        "palette": colours,
        "seconds": round(time.time() - started, 3),
    }


def _anchor_text(item: dict) -> str:
    """锚点文本：REF 侧是 `text`，DOM 侧（STRUCTURE_JS）是 `t`。"""
    return str((item or {}).get("text") or (item or {}).get("t") or "")


def _normalize_anchor(text: str) -> str:
    """锚点归一化：只留字母/数字/汉字，小写。标点与空白不参与匹配。"""
    import re

    return re.sub(r"[^0-9A-Za-z\u4e00-\u9fff]+", "", str(text or "")).lower()


def _inside_media(box: list[int], media_boxes: list[list[int]]) -> bool:
    """这个文本框是否属于媒体区（中心点在内，或 50% 以上面积被覆盖）。

    媒体区里的字（图表刻度、样机里的界面截图、二维码中央的 58）本来就是**图片的
    像素**，不是页面的可编辑文本。一旦这块被 1:1 嵌图取代，DOM 里当然找不到它们；
    把它们算进锚点池，只会把"正确的替换"记成"整片文字塌陷"。
    """
    if not media_boxes:
        return False
    x, y, w, h = (float(v) for v in box[:4])
    if w <= 0 or h <= 0:
        return False
    cx, cy = x + w / 2.0, y + h / 2.0
    area = w * h
    for mb in media_boxes:
        try:
            mx, my, mw, mh = (float(v) for v in mb[:4])
        except (TypeError, ValueError):
            continue
        if mw <= 0 or mh <= 0:
            continue
        if mx <= cx <= mx + mw and my <= cy <= my + mh:
            return True
        left, top = max(x, mx), max(y, my)
        right, bottom = min(x + w, mx + mw), min(y + h, my + mh)
        if right > left and bottom > top:
            if (right - left) * (bottom - top) / area >= 0.5:
                return True
    return False


def anchor_geometry_diff(
    ref_anchors: list[dict],
    now_anchors: list[dict],
    canvas: tuple[int, int],
    *,
    top: int = 10,
    media_boxes: list[list[int]] | None = None,
    max_px: float = 280.0,
    repeat_limit: int = 3,
) -> dict:
    """REF(OCR) ↔ NOW(DOM 可见文本) 的确定性锚点差分。

    匹配规则（顺序固定，不看分数）：
    1. 归一化文本完全相同；
    2. 同一文本多条时用"中心距离最近"一对一贪心；
    3. 一条 now 只能用一次；**距离超过 `max_px` 的不认**（记未匹配，不制造假误差）。

    口径（v1.8 收紧，都是通用规则）：
    - 落在 `media_*` / `brand_logo` / `crop_*` 框内的 OCR / DOM 文本**整体剔除**：
      它们属于图片像素，被 1:1 嵌图取代是正确行为，不该记成"文字丢了"；
    - 单字符与全页出现 >`repeat_limit` 次的高重复词仍算匹配，但**不参与**
      `median_err_px` / `p90_err_px` / `worst`：这类词在任何卡片里都有，
      最近邻贪心必然跨卡错配（"热门"从第 3 行配到第 7 行能造出 600px 假误差）；
    - 额外输出 `pool`（`{归一化文本: 该文本的中位误差}`），供下一轮做
      "同一批锚点相对基线"的守卫比较。

    返回全局指标 + 按漂移降序的 Top N 明细（含方向标签）。
    """
    width, height = int(canvas[0]), int(canvas[1])
    media_boxes = [[int(v) for v in box[:4]] for box in (media_boxes or []) if len(box) >= 4]

    def _valid(items: list[dict]) -> list[dict]:
        kept: list[dict] = []
        for item in items or []:
            if not _normalize_anchor(_anchor_text(item)):
                continue
            try:
                box = [int(v) for v in (item.get("box") or [])][:4]
            except (TypeError, ValueError):
                continue
            if len(box) != 4:
                continue
            if _inside_media(box, media_boxes):
                continue
            kept.append(item)
        return kept

    raw_refs = [r for r in (ref_anchors or []) if _normalize_anchor(_anchor_text(r))]
    raw_nows = [r for r in (now_anchors or []) if _normalize_anchor(_anchor_text(r))]
    refs = _valid(raw_refs)
    nows = _valid(raw_nows)
    media_excluded = (len(raw_refs) - len(refs)) + (len(raw_nows) - len(nows))
    if not refs:
        return {
            "anchor_match_rate": 0.0, "median_err_px": 0.0, "p90_err_px": 0.0,
            "matched": 0, "offscreen_anchors": 0, "offscreen": [], "worst": [],
            "media_excluded": media_excluded, "pool": {}, "err_anchors": 0,
        }

    # 高重复词 / 单字：认匹配，但不参与误差统计（跨卡错配的主要来源）
    from collections import Counter

    freq: Counter[str] = Counter()
    for item in refs + nows:
        freq[_normalize_anchor(_anchor_text(item))] += 1

    buckets: dict[str, list[dict]] = {}
    for item in nows:
        buckets.setdefault(_normalize_anchor(_anchor_text(item)), []).append(item)

    def centre(box) -> tuple[float, float]:
        return (float(box[0]) + float(box[2]) / 2.0, float(box[1]) + float(box[3]) / 2.0)

    used: set[int] = set()
    matched: list[dict] = []
    pool: dict[str, list[float]] = {}
    for ref in refs:
        key = _normalize_anchor(_anchor_text(ref))
        candidates = [item for item in buckets.get(key, []) if id(item) not in used]
        if not candidates:
            continue
        try:
            rbox = [int(v) for v in ref.get("box") or []]
        except (TypeError, ValueError):
            continue
        rx, ry = centre(rbox)
        best = min(
            candidates,
            key=lambda item: abs(centre(item.get("box"))[0] - rx) + abs(centre(item.get("box"))[1] - ry),
        )
        nbox = [int(v) for v in (best.get("box") or [])]
        nx, ny = centre(nbox)
        offscreen = (
            nbox[0] + nbox[2] <= 0 or nbox[1] + nbox[3] <= 0
            or nbox[0] >= width or nbox[1] >= height
        )
        # 距离上限：超出就当作没配上，绝不产出一个"跨卡 600px"的假漂移。
        # 出画布的锚点例外——它必须被报出来，否则整块内容飞出画布反而"看不见"。
        if not offscreen and abs(nx - rx) + abs(ny - ry) > max_px * 1.42:
            continue
        used.add(id(best))
        dx, dy = nx - rx, ny - ry
        err = (dx * dx + dy * dy) ** 0.5
        # 误差统计口径：单字与高重复词跨卡错配概率太高，不参与中位数；
        # 超出距离上限的虽然记了匹配，同样不进统计（它已经在上面被拦掉了，
        # 只有"出画布"会带着大误差进来——那种必须留在 worst 里被看到）。
        noisy_text = len(key) <= 1 or freq.get(key, 0) > repeat_limit
        stat_excluded = noisy_text or err > max_px
        matched.append(
            {
                "text": _anchor_text(ref)[:24],
                "ref_box": rbox[:4],
                "now_box": nbox[:4],
                "dx": int(round(dx)),
                "dy": int(round(dy)),
                "err": round(err, 1),
                "offscreen": offscreen,
                "excluded": stat_excluded,
                "repeated": noisy_text,
            }
        )
        if not stat_excluded:
            pool.setdefault(key, []).append(err)

    errs = np.array([item["err"] for item in matched if not item["excluded"]], dtype=np.float32)
    offscreen_items = [item for item in matched if item["offscreen"]]
    # 单字/高重复词不进 worst：layout-drift 的 ROI 与"系统性漂移"判定都读它，
    # 一个"热门"从第 3 行配到第 7 行就能把整页拖进假的漂移。
    worst = sorted(
        [item for item in matched if not item["repeated"]],
        key=lambda item: -item["err"],
    )[: max(1, int(top))]
    for item in worst:
        label = []
        if abs(item["dy"]) >= 4:
            label.append("偏下 +%dpx" % item["dy"] if item["dy"] > 0 else "偏上 %dpx" % item["dy"])
        if abs(item["dx"]) >= 4:
            label.append("偏右 +%dpx" % item["dx"] if item["dx"] > 0 else "偏左 %dpx" % item["dx"])
        if item["offscreen"]:
            label.append("出画布")
        item["label"] = " / ".join(label) or "对齐"
    return {
        "anchor_match_rate": round(len(matched) / float(len(refs)), 3),
        "median_err_px": round(float(np.median(errs)), 1) if errs.size else 0.0,
        "p90_err_px": round(float(np.percentile(errs, 90)), 1) if errs.size else 0.0,
        "matched": len(matched),
        "offscreen_anchors": len(offscreen_items),
        "offscreen": offscreen_items[:top],
        "worst": worst,
        "media_excluded": media_excluded,
        "err_anchors": int(errs.size),
        "pool": {key: round(float(np.median(values)), 1) for key, values in pool.items()},
    }


def pool_median(anchors: dict, keys: set[str] | None = None) -> float | None:
    """按给定锚点集合（默认全部合规锚点）算中位误差，供"相对基线"守卫使用。"""
    pool = (anchors or {}).get("pool") or {}
    values = [
        float(value)
        for key, value in pool.items()
        if isinstance(value, (int, float)) and (keys is None or key in keys)
    ]
    if not values:
        return None
    values.sort()
    middle = len(values) // 2
    if len(values) % 2:
        return values[middle]
    return (values[middle - 1] + values[middle]) / 2.0
