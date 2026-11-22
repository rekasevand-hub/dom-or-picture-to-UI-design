# -*- coding: utf-8 -*-
"""多轮自主视觉闭环（Autonomous VLM Critique & Surgical Patch Loop）。

为什么要单独一层
----------------
v1.2 的 Round 2 是"整篇重写"，三轮实测稳定负收益（93.80 / 86.34 / 76.50）：
模型每重写一次，就会把上一轮做对的地方重新猜一遍。真正缺的不是"再画一次"，
而是**只看差的那几块、只动那几行**。

所以这里做四件确定性的事，把"改页面"变成可验收的工程动作：

1. **视觉焦点包**：像素热力图聚类 + 门禁故障区 → Top-N 不重叠 ROI，
   每块拼一张 1:1 左右对照切图（左原图 / 右当前渲染）＋ 一张带编号的全页缩略图。
   整图缩到 2560 边宽后，一个 24px 图标只剩几个像素；1:1 才看得见"空方框"。
2. **手术式 Patch**：只接受 `replace_html` / `replace_css` / `append_css` 三种指令，
   每条 `find` 必须在文档里**恰好命中一次**，否则整条丢弃并记账。绝不整篇重写。
3. **单调验收 + 回滚**：任何硬门禁退化直接拒收；只有"综合分净提升"或"消掉真实告警
   且分数不倒退"才更新最佳快照；否则回滚并把退化原因写进下一轮提示词。
4. **全程留痕**：每轮 ROI / Patch / 判定 / 分数 / token 都进 `loop_trace`。

红线：这一层只调用 `core` 已有的确定性能力（渲染、打分、门禁、模型调用），
不碰 `omni-cv` / `--route dom` / `figma_bridge`。
"""

from __future__ import annotations

import base64
import contextlib
import io
import json
import re
import time
from pathlib import Path
from typing import Any

from . import core

#: 每轮最多 12 条手术指令。v1 用的是 6：18 次重复贴图要 3 轮才清完，把"修红块 /
#: 叠字 / 空方框"的轮次全占了。放到 12 之后同样的活 2 轮做完。
LOOP_MAX_PATCHES = 12
#: 焦点包最多 4 块 ROI；门禁故障区优先，像素热点补位。
ROI_TOP_K = 4
#: 上下文外扩：太小模型看不出"这块在页面哪"，太大又会让切图糊成整页。
ROI_CONTEXT_PAD = 32
ROI_MIN_SIDE = 20
ROI_MAX_SIDE = 900
#: 单块 ROI 的宽度上限。左右对照图是 `2*W+间隙`，超过 ~1520 就会被视觉接口按长边
#: 再缩一次——那就不是 1:1 了，24px 的小图标会重新糊掉。所以宽区域要切片。
ROI_PAIR_MAX_WIDTH = 760
#: 热力图阈值（0-255 的通道最大差）。30 是打分口径，22 更敏感一点，用来找"轻微瑕疵"。
DIFF_HEAT_THRESHOLD = 22
DIFF_BLUR_KERNEL = 9
DIFF_DILATE_KERNEL = 9
ROI_MIN_AREA = 240

COMPOSITE_W30 = 0.6
COMPOSITE_W15 = 0.4
#: 综合分至少要涨这么多才算"净提升"（噪声量级 ~0.05）。**含等号**：
#: ERP 实测 +0.05 被 `>` 判成"无净提升"回滚，等于把真实微修按噪声掐掉。
ACCEPT_GAIN = 0.05
#: "消掉告警"时允许的分数回退（不能为了清一个软告警把页面改差）。
SOFT_ACCEPT_W30_DROP = 0.3
#: 早停阈值：这个分数以上且零告警，再改就是拿 1px 噪声赌回滚。
EARLY_STOP_W30 = 96.5

#: 「局部 ROI 收益」准入：大画布上修一枚 24px 图标，全局 within30 只动 0.00x，
#: 按全局阈值判就是"空转回滚"——但模型明明改对了。所以补一条按 ROI 判的路子。
#: 判据：至少一块被展示的 ROI 平均差下降 ≥2.5，且全局 within30 不倒退超过 0.05。
ROI_ACCEPT_DIFF_GAIN = 2.5
ROI_ACCEPT_W30_FLOOR = -0.05

#: 文案零退化：覆盖率只允许掉这么多（0.005 ≈ 55 条里丢 0 处），且**一条已命中的
#: 可读文案都不许消失**。v2 的 Gmail 就是因为"允许掉 5 个点"而钻了空子。
TEXT_COVERAGE_FLOOR_DROP = 0.005
#: 文本截断总量允许多出这么多像素（给字体度量抖动留余量）。
TEXT_CLIP_TOLERANCE_PX = 8
#: 连续多少轮没有有效采纳就停。
EARLY_STOP_PATIENCE = 2

LOOP_EFFORT_DEFAULT = "low"
LOOP_MAX_TOKENS_DEFAULT = 16384

#: 语义控件不许变少（模型很容易为了"好看"把 `<button>` 换成 div）。
SEMANTIC_WIDGET_KEYS = ("button", "input", "textarea", "select", "table")


# ── 通用小工具 ──────────────────────────────────────────────────────────────


@contextlib.contextmanager
def thinking_enabled(enabled: bool = True):
    """临时把 `core.LLM_OPTIONS["disable_thinking"]` 关掉。

    为什么要这么绕：`--hybrid-preset fast` 会把全局 `disable_thinking` 置 True（R1
    用关思考省时间），而 `call_vision` 读的是这个**全局**开关——于是闭环传
    `reasoning_effort=low` 也会被 `thinking={"type":"disabled"}` 压掉，11 次调用
    `reasoning_chars` 全 0（v1 实测）。闭环要的是"看图推理"，必须显式恢复思考。
    调用是串行的（一页一轮一次），临时改全局再还原是安全的。
    """
    if not enabled:
        yield
        return
    previous = core.LLM_OPTIONS.get("disable_thinking")
    core.LLM_OPTIONS["disable_thinking"] = False
    try:
        yield
    finally:
        core.LLM_OPTIONS["disable_thinking"] = previous


def composite_score(metrics: dict) -> float:
    """综合视觉分：`0.6*within30 + 0.4*within15`。

    within30 是"像素级像"，within15 是"细节像"。只盯 within30 会让模型倾向于
    把整块区域涂成平均色；带上 within15 才能压住"糊成一片"的偷懒解。
    """
    return round(
        COMPOSITE_W30 * float(metrics.get("within30") or 0.0)
        + COMPOSITE_W15 * float(metrics.get("within15") or 0.0),
        3,
    )


def inline_svg_count(html: str) -> int:
    """`<svg` 出现次数（含闭合写法差异，只数开标签）。"""
    return len(re.findall(r"<svg\b", html or "", flags=re.IGNORECASE))


def _union_box(boxes: list[list[int]]) -> list[int] | None:
    if not boxes:
        return None
    xs0 = min(int(b[0]) for b in boxes)
    ys0 = min(int(b[1]) for b in boxes)
    xs1 = max(int(b[0]) + int(b[2]) for b in boxes)
    ys1 = max(int(b[1]) + int(b[3]) for b in boxes)
    return [xs0, ys0, max(1, xs1 - xs0), max(1, ys1 - ys0)]


def _clip_box(box: list[int], canvas: tuple[int, int]) -> list[int]:
    width, height = canvas
    x, y, w, h = (int(v) for v in box)
    x0 = max(0, min(x, width - 1))
    y0 = max(0, min(y, height - 1))
    x1 = max(x0 + 1, min(x + w, width))
    y1 = max(y0 + 1, min(y + h, height))
    return [x0, y0, x1 - x0, y1 - y0]


def _expand(box: list[int], pad: int, canvas: tuple[int, int]) -> list[int]:
    x, y, w, h = (int(v) for v in box)
    box = [x - pad, y - pad, w + pad * 2, h + pad * 2]
    # 单框别大过整页的 70%（大过头就不叫"局部"了）
    width, height = canvas
    box[2] = min(box[2], max(ROI_MIN_SIDE, int(width * 0.7)))
    box[3] = min(box[3], max(ROI_MIN_SIDE, int(height * 0.7)))
    return _clip_box(box, canvas)


def split_wide_box(box: list[int], max_width: int = ROI_PAIR_MAX_WIDTH) -> list[list[int]]:
    """把过宽的 ROI 横向切片（保留 24px 重叠，避免切断一个图标）。"""
    x, y, w, h = (int(v) for v in box)
    if w <= max_width:
        return [box]
    step = max(64, max_width - 24)
    parts: list[list[int]] = []
    cursor = x
    while cursor < x + w:
        parts.append([cursor, y, min(max_width, x + w - cursor), h])
        cursor += step
    return parts


def _iou(a: list[int], b: list[int]) -> float:
    ax, ay, aw, ah = (float(v) for v in a)
    bx, by, bw, bh = (float(v) for v in b)
    ix = max(0.0, min(ax + aw, bx + bw) - max(ax, bx))
    iy = max(0.0, min(ay + ah, by + bh) - max(ay, by))
    inter = ix * iy
    if inter <= 0:
        return 0.0
    union = aw * ah + bw * bh - inter
    return inter / union if union > 0 else 0.0


def _boxes_touch(a: list[int], b: list[int], pad: int = 8) -> bool:
    ax, ay, aw, ah = (int(v) for v in a)
    bx, by, bw, bh = (int(v) for v in b)
    return not (
        ax + aw + pad < bx
        or bx + bw + pad < ax
        or ay + ah + pad < by
        or by + bh + pad < ay
    )


def _nms(candidates: list[dict], limit: int, iou: float = 0.35) -> list[dict]:
    """按 score 从高到低贪心保留；重叠的丢掉。确定性（同分按输入序）。"""
    kept: list[dict] = []
    for item in sorted(candidates, key=lambda c: (-float(c.get("score") or 0), c.get("index", 0))):
        if len(kept) >= limit:
            break
        if any(_iou(item["box"], other["box"]) > iou for other in kept):
            continue
        kept.append(item)
    return kept


# ── 组件 1：视觉焦点包 ──────────────────────────────────────────────────────


def _diff_heat(ref, cur):
    """两张同尺寸 BGR 图的"误差热度"（0-255，已做高斯平滑）。"""
    import cv2
    import numpy as np

    if ref.shape[:2] != cur.shape[:2]:
        cur = cv2.resize(cur, (ref.shape[1], ref.shape[0]), interpolation=cv2.INTER_AREA)
    diff = np.abs(ref.astype("int16") - cur.astype("int16")).max(axis=2).astype("uint8")
    kernel = (DIFF_BLUR_KERNEL, DIFF_BLUR_KERNEL)
    return cv2.GaussianBlur(diff, kernel, 0), diff


def diff_rois(
    ref_path: Path,
    render_path: Path,
    canvas: tuple[int, int],
    *,
    limit: int = ROI_TOP_K,
) -> list[dict]:
    """像素热点聚类：找"差得最多"的几块矩形。

    做法刻意简单（阈值 → 膨胀 → 连通域），因为 ROI 只需要**定位**，
    不需要语义。膨胀把相邻的碎点并成一块，避免把一行字拆成二十个 ROI。
    """
    import cv2
    import numpy as np

    ref = cv2.imread(str(ref_path))
    cur = cv2.imread(str(render_path))
    if ref is None or cur is None:
        return []
    heat, _ = _diff_heat(ref, cur)
    mask = (heat > DIFF_HEAT_THRESHOLD).astype("uint8")
    if not mask.any():
        return []
    mask = cv2.dilate(mask, np.ones((DIFF_DILATE_KERNEL, DIFF_DILATE_KERNEL), np.uint8))
    count, _labels, stats, _centroids = cv2.connectedComponentsWithStats(mask, 8)
    candidates: list[dict] = []
    for index in range(1, count):
        x, y, w, h, area = (int(v) for v in stats[index])
        if area < ROI_MIN_AREA:
            continue
        if w < ROI_MIN_SIDE and h < ROI_MIN_SIDE:
            continue
        box = _expand([x, y, w, h], ROI_CONTEXT_PAD, canvas)
        patch = heat[box[1] : box[1] + box[3], box[0] : box[0] + box[2]]
        score = float(patch.mean()) * (float(patch.size) ** 0.5) / 100.0 if patch.size else 0.0
        candidates.append({"box": box, "score": round(score, 3), "reason": "pixel-diff"})
    return _nms(candidates, limit)


def gate_rois(gate: dict, canvas: tuple[int, int]) -> list[dict]:
    """把确定性门禁的故障区变成 ROI（优先级高于像素热点）。

    这些区域是"判定为错"的地方，模型必须看到；像素热点只是"看起来差"，
    可能只是字体抗锯齿。所以门禁 ROI 先占坑，热点补位。
    """
    width, height = canvas
    result: list[dict] = []

    for item in gate.get("asset_reuse") or []:
        if not isinstance(item, dict):
            continue
        boxes = [b for b in (item.get("boxes") or []) if isinstance(b, list) and len(b) == 4]
        union = _union_box(boxes)
        if union is None:
            continue
        result.append(
            {
                "box": _expand(union, ROI_CONTEXT_PAD, canvas),
                "score": 1000.0,
                "reason": "asset-reuse x%d" % int(item.get("count") or 0),
            }
        )

    for item in gate.get("label_overlaps") or []:
        if not isinstance(item, dict):
            continue
        box = item.get("box")
        if isinstance(box, list) and len(box) == 4:
            result.append(
                {
                    "box": _expand([int(v) for v in box], ROI_CONTEXT_PAD, canvas),
                    "score": 900.0,
                    "reason": "label-overlap %.2f" % float(item.get("ratio") or 0),
                }
            )

    overflow = gate.get("canvas_overflow") or {}
    if overflow.get("height") or overflow.get("bottom_clipped"):
        result.append(
            {
                "box": _clip_box([0, height - 140, width, 140], canvas),
                "score": 850.0,
                "reason": "canvas-overflow bottom",
            }
        )
    if overflow.get("width"):
        result.append(
            {
                "box": _clip_box([width - 140, 0, 140, height], canvas),
                "score": 840.0,
                "reason": "canvas-overflow right",
            }
        )

    if gate.get("nav_missing"):
        missing = ", ".join(str(v) for v in (gate.get("nav_missing") or [])[:3])
        result.append(
            {
                "box": _clip_box([0, 0, min(420, width), height], canvas),
                "score": 830.0,
                "reason": "nav-missing: %s" % (missing or "?"),
            }
        )
    return result


def _label_font(size: int = 16):
    """找一个能写中文的字体；找不到就退默认（标签是 ASCII，能看就行）。"""
    from PIL import ImageFont

    for name in (
        "C:/Windows/Fonts/msyh.ttc",
        "C:/Windows/Fonts/msyhbd.ttc",
        "C:/Windows/Fonts/simhei.ttf",
        "/System/Library/Fonts/PingFang.ttc",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    ):
        try:
            return ImageFont.truetype(name, size)
        except Exception:  # noqa: BLE001 - 字体缺失不该让闭环挂掉
            continue
    return ImageFont.load_default()


def _to_pil(array):
    from PIL import Image

    return Image.fromarray(array[:, :, ::-1])  # BGR -> RGB


def _from_pil(image):
    import numpy as np

    return np.array(image.convert("RGB"))[:, :, ::-1].copy()  # RGB -> BGR


def write_pair_image(
    ref_path: Path,
    render_path: Path,
    box: list[int],
    out_path: Path,
    *,
    index: int,
    reason: str,
    mean_diff: float,
) -> Path | None:
    """拼一张 1:1 的左右对照切图：左=原图 ROI，右=当前渲染 ROI。

    **不缩放**是这套机制的关键——整图送进模型时会被压到 2560 边宽，
    24px 的图标只剩几个像素；1:1 才看得出"这是个空方框"。
    """
    import cv2
    import numpy as np

    ref = cv2.imread(str(ref_path))
    cur = cv2.imread(str(render_path))
    if ref is None or cur is None:
        return None
    if ref.shape[:2] != cur.shape[:2]:
        cur = cv2.resize(cur, (ref.shape[1], ref.shape[0]), interpolation=cv2.INTER_AREA)
    x, y, w, h = (int(v) for v in box)
    h = max(1, min(h, ref.shape[0] - y))
    w = max(1, min(w, ref.shape[1] - x))
    left = ref[y : y + h, x : x + w].copy()
    right = cur[y : y + h, x : x + w].copy()

    header_h = 30
    gap = 6
    canvas = np.full((h + header_h, w * 2 + gap, 3), 245, np.uint8)
    canvas[header_h:, 0:w] = left
    canvas[header_h:, w + gap : w * 2 + gap] = right
    # 左右各一条细边，避免同色区域看不出分界
    cv2.rectangle(canvas, (0, header_h), (w - 1, header_h + h - 1), (200, 200, 200), 1)
    cv2.rectangle(canvas, (w + gap, header_h), (w * 2 + gap - 1, header_h + h - 1), (200, 200, 200), 1)

    label = "ROI #%d  (%d,%d,%dx%d)  %s  diff=%.1f" % (
        index,
        x,
        y,
        w,
        h,
        reason,
        mean_diff,
    )
    cv2.putText(canvas, label, (6, 20), cv2.FONT_HERSHEY_SIMPLEX, 0.52, (20, 20, 20), 1, cv2.LINE_AA)
    cv2.putText(canvas, "REF", (6, header_h + 16), cv2.FONT_HERSHEY_SIMPLEX, 0.42, (0, 0, 200), 1)
    cv2.putText(
        canvas,
        "NOW",
        (w + gap + 6, header_h + 16),
        cv2.FONT_HERSHEY_SIMPLEX,
        0.42,
        (0, 0, 200),
        1,
    )
    out_path.parent.mkdir(parents=True, exist_ok=True)
    cv2.imwrite(str(out_path), canvas)
    return out_path


def write_overview(render_path: Path, boxes: list[list[int]], out_path: Path, *, width: int = 900) -> Path | None:
    """全页定位缩略图：在当前渲染上画编号红框，告诉模型"这几块在页面哪"。"""
    import cv2

    cur = cv2.imread(str(render_path))
    if cur is None:
        return None
    height_px, width_px = cur.shape[:2]
    ratio = min(1.0, width / float(width_px or 1))
    thumb = cv2.resize(
        cur,
        (max(1, int(width_px * ratio)), max(1, int(height_px * ratio))),
        interpolation=cv2.INTER_AREA,
    )
    for number, box in enumerate(boxes, start=1):
        x = int(box[0] * ratio)
        y = int(box[1] * ratio)
        w = max(6, int(box[2] * ratio))
        h = max(6, int(box[3] * ratio))
        cv2.rectangle(thumb, (x, y), (x + w, y + h), (0, 0, 220), 2)
        cv2.putText(
            thumb,
            str(number),
            (x + 3, max(14, y - 5)),
            cv2.FONT_HERSHEY_SIMPLEX,
            0.6,
            (0, 0, 220),
            2,
            cv2.LINE_AA,
        )
    out_path.parent.mkdir(parents=True, exist_ok=True)
    cv2.imwrite(str(out_path), thumb)
    return out_path


def roi_category(reason: str) -> str:
    """把 ROI 的 reason 归一成类别（`asset-reuse x18` → `asset-reuse`）。"""
    return str(reason or "").split()[0] if str(reason or "").strip() else "unknown"


def build_focus_pack(
    ref_path: Path,
    render_path: Path,
    canvas: tuple[int, int],
    gate: dict,
    out_dir: Path,
    *,
    round_index: int,
    deprioritise: set[str] | None = None,
) -> dict:
    """每轮渲染完就生成一次"视觉焦点包"：ROI + 对照切图 + 定位缩略图。

    `deprioritise` 是**上一轮把分拉低的那几类门禁区**（如 `canvas-overflow`）。
    它们这轮直接让位：ERP 实测连续两轮都只盯着底部溢出墙，表头错字与侧栏空方框
    一次都没被看过——让位一轮，槽位就给到高像素差异区。
    """
    started = time.time()
    folder = Path(out_dir) / ("loop_r%d" % round_index)
    folder.mkdir(parents=True, exist_ok=True)

    cooldown = {str(v) for v in (deprioritise or set()) if str(v)}
    fixed_all = [
        {**item, "score": float(item.get("score") or 0)}
        for item in gate_rois(gate, canvas)
    ]
    # 只让位**门禁类**：像素热点区不受影响（那是"看起来差"的地方，永远值得看）
    fixed = [item for item in fixed_all if roi_category(item.get("reason")) not in cooldown]
    cooled = [
        {"reason": item["reason"], "box": item["box"]}
        for item in fixed_all
        if roi_category(item.get("reason")) in cooldown
    ]
    dynamic = diff_rois(ref_path, render_path, canvas, limit=ROI_TOP_K)
    merged: list[dict] = []
    for item in fixed:
        if any(_iou(item["box"], other["box"]) > 0.5 for other in merged):
            continue
        merged.append(item)
    for item in dynamic:
        if len(merged) >= ROI_TOP_K:
            break
        if any(_iou(item["box"], other["box"]) > 0.35 for other in merged):
            continue
        if any(_boxes_touch(item["box"], other["box"], pad=4) for other in merged):
            continue
        merged.append(item)
    # 切片后再截断：宁可多给一块，也别给一张会被二次缩放的宽图
    sliced: list[dict] = []
    for item in merged:
        for part in split_wide_box(item["box"]):
            sliced.append({**item, "box": part})
            if len(sliced) >= ROI_TOP_K:
                break
        if len(sliced) >= ROI_TOP_K:
            break
    merged = sliced[:ROI_TOP_K]

    rois: list[dict] = []
    for number, item in enumerate(merged, start=1):
        box = item["box"]
        mean_diff = _roi_mean_diff(ref_path, render_path, box)
        pair = write_pair_image(
            ref_path,
            render_path,
            box,
            folder / ("roi_%d.png" % number),
            index=number,
            reason=str(item.get("reason") or ""),
            mean_diff=mean_diff,
        )
        rois.append(
            {
                "index": number,
                "box": [int(v) for v in box],
                "reason": str(item.get("reason") or ""),
                "score": round(float(item.get("score") or 0), 3),
                "mean_diff": mean_diff,
                "pair": str(pair) if pair else None,
            }
        )
    if not rois:
        # 让位之后一块都不剩（整页只有门禁故障区）：宁可看冷却区，也不能不出图
        rois_fallback = [
            {
                "index": number,
                "box": [int(v) for v in item["box"]],
                "reason": str(item.get("reason") or ""),
                "score": round(float(item.get("score") or 0), 3),
                "mean_diff": _roi_mean_diff(ref_path, render_path, item["box"]),
                "pair": None,
            }
            for number, item in enumerate(fixed_all[:ROI_TOP_K], start=1)
        ]
        for roi in rois_fallback:
            roi["pair"] = str(
                write_pair_image(
                    ref_path,
                    render_path,
                    roi["box"],
                    folder / ("roi_%d.png" % roi["index"]),
                    index=roi["index"],
                    reason=roi["reason"],
                    mean_diff=roi["mean_diff"],
                )
                or ""
            )
        rois = rois_fallback
        cooled = []

    overview = write_overview(render_path, [r["box"] for r in rois], folder / "overview.png")
    return {
        "round": round_index,
        "count": len(rois),
        "rois": rois,
        "cooled": cooled,
        "overview": str(overview) if overview else None,
        "seconds": round(time.time() - started, 2),
    }


def _roi_mean_diff(ref_path: Path, render_path: Path, box: list[int]) -> float:
    import cv2

    ref = cv2.imread(str(ref_path))
    cur = cv2.imread(str(render_path))
    if ref is None or cur is None:
        return 0.0
    if ref.shape[:2] != cur.shape[:2]:
        cur = cv2.resize(cur, (ref.shape[1], ref.shape[0]), interpolation=cv2.INTER_AREA)
    x, y, w, h = (int(v) for v in box)
    left = ref[y : y + h, x : x + w].astype("int16")
    right = cur[y : y + h, x : x + w].astype("int16")
    if left.size == 0 or right.size == 0:
        return 0.0
    return round(float(abs(left - right).max(axis=2).mean()), 2)


def measure_roi_gains(
    ref_path: Path,
    render_path: Path,
    rois: list[dict],
) -> dict:
    """量"这一轮补丁在被展示的 ROI 里到底改好了多少"。

    ROI 的 `mean_diff` 是**打补丁之前**那张渲染图上量的；这里在新渲染图上重量一次，
    差值就是局部收益。大画布上修一枚 24px 图标，全局 within30 只动 0.00x，
    只有按 ROI 看才知道模型真的改对了。
    """
    items: list[dict] = []
    best_gain = 0.0
    improved = 0
    for roi in rois or []:
        box = roi.get("box")
        if not isinstance(box, list) or len(box) != 4:
            continue
        before = float(roi.get("mean_diff") or 0.0)
        after = _roi_mean_diff(ref_path, render_path, box)
        gain = round(before - after, 2)
        if gain >= ROI_ACCEPT_DIFF_GAIN:
            improved += 1
        best_gain = max(best_gain, gain)
        items.append(
            {
                "index": int(roi.get("index") or 0),
                "reason": str(roi.get("reason") or ""),
                "before": round(before, 2),
                "after": round(after, 2),
                "gain": gain,
            }
        )
    return {
        "rois": items,
        "improved": improved,
        "best_gain": round(best_gain, 2),
    }


# ── 组件 2：手术式 Patch 协议 ───────────────────────────────────────────────

PATCH_SYSTEM_PROMPT = (
    "你是资深前端工程师，正在给一个已经很像的页面做**局部手术**。"
    "只允许输出 JSON，不要解释、不要 Markdown 代码块以外的文字。"
)

_JSON_BLOCK_RE = re.compile(r"```(?:json)?\s*(\{.*?\})\s*```", re.DOTALL)


def parse_patches(raw: str) -> tuple[list[dict], str]:
    """从模型输出里取出 Patch 列表。返回 `(ops, error)`。

    模型偶尔会包一层 ```json，也可能在 JSON 前后写两句人话——两种都容忍，
    但**结构不对就整轮丢弃**，绝不猜测性修复。
    """
    text = str(raw or "").strip()
    if not text:
        return [], "empty-output"
    payload = None
    match = _JSON_BLOCK_RE.search(text)
    if match:
        payload = match.group(1)
    else:
        start = text.find("{")
        end = text.rfind("}")
        if start >= 0 and end > start:
            payload = text[start : end + 1]
    if payload is None:
        return [], "no-json"
    try:
        data = json.loads(payload)
    except json.JSONDecodeError as exc:
        # 只兜底一种机械错误：尾逗号（`{"a":1,}` / `[1,2,]`）。别的结构问题不猜。
        repaired = re.sub(r",\s*([}\]])", r"\1", payload)
        try:
            data = json.loads(repaired)
        except json.JSONDecodeError:
            return [], "json-invalid: %s" % str(exc)[:80]
    if isinstance(data, dict):
        ops = data.get("patches")
        diagnosis = data.get("diagnosis")
    elif isinstance(data, list):
        ops, diagnosis = data, None
    else:
        return [], "json-shape"
    if not isinstance(ops, list):
        return [], "patches-not-list"
    cleaned: list[dict] = []
    for item in ops[:LOOP_MAX_PATCHES]:
        if not isinstance(item, dict):
            continue
        op = str(item.get("op") or "").strip().lower()
        if op not in {"replace_html", "replace_css", "append_css"}:
            cleaned.append({"op": op or "?", "_invalid": "unsupported-op"})
            continue
        entry = {"op": op}
        if op == "append_css":
            entry["css"] = str(item.get("css") or "")
        else:
            entry["find"] = str(item.get("find") or "")
            entry["replace"] = str(item.get("replace") or "")
        cleaned.append(entry)
    if isinstance(diagnosis, list):
        cleaned_diagnosis = [
            str(item)[:200] for item in diagnosis if isinstance(item, (str, dict))
        ]
    else:
        cleaned_diagnosis = []
    setattr(parse_patches, "_last_diagnosis", cleaned_diagnosis)
    return cleaned, ""


def parse_diagnosis(raw: str) -> list[str]:
    """取回上一次 `parse_patches` 顺带解析出的诊断摘要（给报告留痕）。"""
    return list(getattr(parse_patches, "_last_diagnosis", []) or [])


def _count_occurrences(haystack: str, needle: str) -> int:
    if not needle:
        return 0
    return haystack.count(needle)


def apply_patches(html: str, ops: list[dict]) -> dict:
    """严格应用 Patch：`find` 必须**恰好命中 1 次**。

    0 次 = 模型记错了原文（或上一轮已经改过）；>1 次 = 换了会污染别处。
    两种都只拒这一条，不整轮丢弃——但会记账，下一轮提示词里告诉模型。
    """
    current = str(html or "")
    applied: list[dict] = []
    rejected: list[dict] = []
    for index, item in enumerate(ops):
        op = str(item.get("op") or "")
        if item.get("_invalid"):
            rejected.append({"index": index, "op": op, "reason": item["_invalid"]})
            continue
        if op == "append_css":
            css = str(item.get("css") or "").strip()
            if not css:
                rejected.append({"index": index, "op": op, "reason": "empty-css"})
                continue
            if css in current:
                rejected.append({"index": index, "op": op, "reason": "duplicate-css"})
                continue
            block = "\n/* loop patch */\n" + css + "\n"
            lowered = current.lower()
            pos = lowered.rfind("</style>")
            if pos >= 0:
                current = current[:pos] + block + current[pos:]
            elif "</head>" in lowered:
                pos = lowered.rfind("</head>")
                current = current[:pos] + "<style>" + block + "</style>" + current[pos:]
            else:
                current = current + "<style>" + block + "</style>"
            applied.append({"index": index, "op": op, "chars": len(css)})
            continue

        find = str(item.get("find") or "")
        replace = str(item.get("replace") or "")
        if not find:
            rejected.append({"index": index, "op": op, "reason": "empty-find"})
            continue
        if find == replace:
            rejected.append({"index": index, "op": op, "reason": "no-change"})
            continue
        hits = _count_occurrences(current, find)
        if hits == 0:
            rejected.append({"index": index, "op": op, "reason": "find-0",
                             "find": find[:80]})
            continue
        if hits > 1:
            rejected.append({"index": index, "op": op, "reason": "find-multi-%d" % hits,
                             "find": find[:80]})
            continue
        current = current.replace(find, replace, 1)
        applied.append({"index": index, "op": op, "chars": len(replace)})

    # 复用已有的安全单位修复（`left:424` → `424px`），但**不重跑 normalise_html**
    # ——那会再包一层 `#hybrid-clip`，页面直接塌掉。
    current, unit_fixes = core.repair_css_units(current)
    return {
        "html": current,
        "applied": applied,
        "rejected": rejected,
        "unit_fixes": int(unit_fixes),
    }


# ── 组件 3：提示词 ─────────────────────────────────────────────────────────

_LOOP_RULES = """\
你在做**第 {round} 轮局部校准**。当前页面已经能跑，整图分数 {w30}（within30）/ {w15}（within15）。
**不要重画整页**，只输出最多 {max_patches} 条手术指令。

## 你必须先做的事
1. 逐块看 `ROI #1..#N` 的左右对照切图（**左=设计原图，右=你的页面**，都是 1:1 原始像素）。
2. 对每块写出**具体**差异：错字 / 少字 / 双图标 / 空方框 `□` / 纯色占位块 / 重复贴图 /
   缺复选框 / 行高不一致 / 间距过大 / 颜色不对。
3. 只改**看得见**的问题；看不出来的地方一律不要碰。

## 硬约束（违反会被确定性校验直接回滚）
- 不许改动页面骨架（`body > .app` 那一层的 flex/grid 结构）与画布尺寸；
- 不许新增 `position:absolute` 堆砌（`absolute_ratio` 上限 0.15）；
- 不许丢掉已有的语义控件：`<button>` / `<input>` / `<table>` 一个都不能少；
- 不许减少文案覆盖率（低于 0.60 或骤降 5 个点直接回滚）；
- 图标类视觉**优先用 inline `<svg>`**（必须带 `viewBox`、`width`、`height`，
  描边图加 `fill="none" stroke="currentColor"`）。空方框 `□`、纯色占位块、
  被重复贴了多次的小 `<img>` 都属于这一类。
- 同一个 `assets/…` 图片路径全页只许用一次。
- 修 `canvas-overflow` 时**只收缩真正溢出的那一段**（底部 footer / 空态 / 表格行高）。
  不许改整页的 `gap` / `padding` / `line-height`——那会把上方所有内容一起上移，
  像素分反而掉得更多，本轮会直接被回滚。
- 别拿 emoji 当图标（`🔧 🏆 ★` 在两端渲染都不一样），一律换 inline `<svg>`。
- 改 CSS 之前先问一句：**这条规则影响几个元素？** 超过 5 个就别改——
  那不是在修一处瑕疵，而是在挪整页。宁可只动一个 `.footer` / 一个 `.badge`。
- 修 `canvas-overflow` 时**只收缩真正溢出的那一段**（底部 footer / 空态 / 表格行高）。
  不许改整页的 `gap` / `padding` / `line-height`——那会把上方所有内容一起上移，
  像素分反而掉得更多，本轮会直接被回滚。
- 别拿 emoji 当图标（`🔧 🏆 ★` 在两端渲染都不一样），一律换 inline `<svg>`。

## 输出格式（严格 JSON，不要别的东西）
```json
{{
  "diagnosis": [
    {{"roi": 1, "issue": "卡片左侧图标是个空方框", "fix": "换成 inline svg 圆形棋子"}}
  ],
  "patches": [
    {{"op": "replace_html", "find": "<唯一精确的原文片段>", "replace": "<新片段>"}},
    {{"op": "replace_css", "find": ".card .ico{{width:24px}}", "replace": ".card .ico{{width:24px;height:24px}}"}},
    {{"op": "append_css", "css": ".badge{{box-shadow:inset 0 0 0 2px #fff}}"}}
  ]
}}
```

`find` 必须是**下面那份源码里逐字出现**的片段（含空白与属性顺序），且全篇**恰好一次**。
出现 0 次或多次，该条会被丢弃并记进下一轮提示词——所以宁可复制长一点的片段，
不要自己编选择器（编出来的 `find` 一定命中 0 次）。

改图标时最稳的写法：先在源码里找到那段标签（例如 `<span class="tic">▣</span>`），
把**整段**当 `find`，`replace` 里换成带 `viewBox/width/height` 的 inline `<svg>`。
"""


#: 源码最多喂这么多字符。再长的页面按"样式表 + 正文前半"截断——`find` 必须逐字命中，
#: 截断处会显式标注，模型就不会在看不见的区域乱写 patch。
LOOP_SOURCE_MAX_CHARS = 60000


def _source_block(html: str, limit: int = LOOP_SOURCE_MAX_CHARS) -> str:
    text = str(html or "")
    if len(text) <= limit:
        return text
    keep_tail = max(4000, limit // 5)
    return (
        text[: limit - keep_tail]
        + "\n<!-- … 中间省略 %d 字符（不要在这段范围内写 patch）… -->\n" % (len(text) - limit)
        + text[-keep_tail:]
    )


def build_loop_messages(
    *,
    round_index: int,
    pack: dict,
    focus: dict,
    best: dict,
    history: list[dict],
) -> list[dict]:
    """拼这一轮的请求：文字事实 + ROI 对照切图 + 全页定位图。"""
    canvas = pack.get("canvas") or {}
    gate = best.get("gate") or {}
    metrics = best.get("metrics") or {}
    rois = focus.get("rois") or []
    roi_lines = []
    for roi in rois:
        roi_lines.append(
            "- ROI #%d  box=(%d,%d,%dx%d)  signal=%s"
            % (
                roi["index"],
                roi["box"][0],
                roi["box"][1],
                roi["box"][2],
                roi["box"][3],
                roi.get("reason") or "-",
            )
        )
    gate_lines = [
        "canvas=%dx%d" % (int(canvas.get("width") or 0), int(canvas.get("height") or 0)),
        "absolute_ratio=%.3f" % float(gate.get("absolute_ratio") or 0),
        "text_coverage=%.3f" % float(gate.get("text_coverage") or 0),
        "widgets=%s" % json.dumps(gate.get("semantic_widgets") or {}, ensure_ascii=False),
        "reasons=%s" % (", ".join(gate.get("reasons") or []) or "none"),
        "warnings=%s" % (", ".join(gate.get("warnings") or []) or "none"),
    ]
    if gate.get("canvas_overflow"):
        gate_lines.append("overflow=%s" % json.dumps(gate["canvas_overflow"], ensure_ascii=False)[:200])
    if gate.get("nav_missing"):
        gate_lines.append("nav_missing=%s" % ", ".join(gate["nav_missing"])[:120])
    if gate.get("asset_reuse"):
        reuse = [
            "%s x%d" % (item.get("src"), int(item.get("count") or 0))
            for item in gate["asset_reuse"][:4]
            if isinstance(item, dict)
        ]
        gate_lines.append("asset_reuse=%s" % "; ".join(reuse))

    history_lines: list[str] = []
    for item in history[-2:]:
        history_lines.append(
            "- 第 %d 轮：%s（%s）"
            % (item.get("round"), item.get("decision"), item.get("detail") or "")
        )

    prompt = _LOOP_RULES.format(
        round=round_index,
        w30=metrics.get("within30"),
        w15=metrics.get("within15"),
        max_patches=LOOP_MAX_PATCHES,
    )
    prompt += "\n\n## 当前状态\n" + "\n".join(gate_lines)
    prompt += "\n\n## 本轮焦点区（共 %d 块）\n" % len(rois) + ("\n".join(roi_lines) or "- 无")
    if history_lines:
        prompt += "\n\n## 前几轮发生了什么（别原地打转）\n" + "\n".join(history_lines)
    prompt += "\n\n先看下面这张**全页定位图**（红框=本轮焦点区编号），再看每块的 1:1 左右对照切图。"
    prompt += "\n\n## 当前页面源码（`find` 只能从这里逐字复制）\n```html\n" + _source_block(
        str(best.get("html_text") or "")
    ) + "\n```"

    content: list[dict] = [{"type": "text", "text": prompt}]
    if focus.get("overview") and Path(focus["overview"]).is_file():
        content.append(
            {
                "type": "image_url",
                "image_url": {"url": core._data_uri(Path(focus["overview"]))},
            }
        )
    for roi in rois:
        pair = roi.get("pair")
        if not pair or not Path(str(pair)).is_file():
            continue
        content.append(
            {
                "type": "text",
                "text": "ROI #%d  box=(%d,%d,%dx%d)  signal=%s"
                % (
                    roi["index"],
                    roi["box"][0],
                    roi["box"][1],
                    roi["box"][2],
                    roi["box"][3],
                    roi.get("reason") or "-",
                ),
            }
        )
        content.append(
            {
                "type": "image_url",
                "image_url": {"url": core._data_uri(Path(str(pair)))},
            }
        )
    return [
        {"role": "system", "content": PATCH_SYSTEM_PROMPT},
        {"role": "user", "content": content},
    ]


# ── 组件 4：确定性单调验收 + 回滚 ──────────────────────────────────────────


def readable(text: str) -> bool:
    """是不是"人读的文字"（含字母/数字/汉字）。纯符号字形不参与丢字判定。"""
    return any(ch.isalnum() for ch in str(text or ""))


def text_hits(html: str, pack: dict) -> set[str]:
    """这份 HTML 命中了 truth pack 里的哪些文案（与 `core.text_coverage` 同口径）。"""
    texts = core._outline_texts(pack)
    haystack = str(html or "").replace("\n", "")
    return {text for text in texts if text and text in haystack}


def text_delta(best_html: str, cand_html: str, pack: dict) -> dict:
    """本轮丢掉了哪些**此前已命中**的可读文案。

    为什么用"命中集合差"而不是只看覆盖率：覆盖率是分母摊薄的平均值，55 条里丢 1 条
    只掉 0.018，被 0.05 的容忍一口吞掉。这里逐条比，丢一条就是一条。
    """
    before = text_hits(best_html, pack)
    after = text_hits(cand_html, pack)
    lost = sorted(text for text in (before - after) if readable(text))
    return {
        "lost": lost[:8],
        "lost_count": len(lost),
        "coverage_before": core.text_coverage(best_html, pack),
        "coverage_after": core.text_coverage(cand_html, pack),
    }


#: 会改动"盒子几何"的 CSS 属性（宽高、间距、行高、栅格）。
#: 批次被判回滚时先摘掉这些补丁再试一次：模型很容易把"改图标"和"把整页往下推 24px"
#: 写在同一轮里，整批否掉会把对的那一半一起陪葬（Gmail r1 就是这个形状）。
_LAYOUT_HINTS = (
    "width:",
    "min-width:",
    "max-width:",
    "height:",
    "min-height:",
    "max-height:",
    "flex:",
    "flex-basis",
    "grid-template",
    "gap:",
    "column-gap",
    "row-gap",
    "padding:",
    "padding-",
    "margin:",
    "margin-",
    "line-height:",
)


def layout_patch_indices(ops: list[dict]) -> set[int]:
    """挑出"会挪动布局"的 CSS 补丁下标（按属性判，不看页面）。"""
    picked: set[int] = set()
    for index, op in enumerate(ops or []):
        kind = str(op.get("op") or "")
        if kind not in {"replace_css", "append_css"}:
            continue
        body = str(op.get("replace") or "") + " " + str(op.get("css") or "")
        low = body.lower().replace(" ", "")
        if any(hint.replace(" ", "") in low for hint in _LAYOUT_HINTS):
            picked.add(index)
    return picked


#: 兼容旧名（单测与历史调用）
width_patch_indices = layout_patch_indices


def reuse_total(gate: dict) -> int:
    """同一素材被重复贴的总次数（`asset-reuse` 的可比数值）。

    为什么要用"总次数"而不是"有没有"：每轮最多 6 条 patch，18 次重复不可能一轮清完。
    按"归零"当准入条件，会把"18→12"这种正确进展全部回滚掉。
    """
    total = 0
    for item in gate.get("asset_reuse") or []:
        if isinstance(item, dict):
            total += max(0, int(item.get("count") or 0) - 1)
    return total


def _widget_counts(gate: dict) -> dict[str, int]:
    widgets = gate.get("semantic_widgets") or {}
    return {key: int(widgets.get(key) or 0) for key in SEMANTIC_WIDGET_KEYS}


def widget_regression(before: dict, after: dict) -> list[str]:
    """语义控件是否变少（一个都不许少）。"""
    losses = []
    for key in SEMANTIC_WIDGET_KEYS:
        old = int(before.get(key) or 0)
        new = int(after.get(key) or 0)
        if new < old:
            losses.append("%s %d->%d" % (key, old, new))
    return losses


def decide(
    best: dict,
    candidate: dict,
    *,
    roi_gains: dict | None = None,
    text_info: dict | None = None,
) -> dict:
    """单调准入判定。返回 `{accept, reason, detail, deltas}`。

    接受只有两条路：
    - **净提升**：综合分涨过噪声（0.05）且没带来新的门禁失败；
    - **消告警**：真的消掉了 `asset-reuse` / `canvas-overflow` / `nav-missing`，
      且 within30 回退不超过 0.3。
    其它一律回滚——回滚是这套闭环的安全带，不是失败。
    """
    best_gate = best.get("gate") or {}
    cand_gate = candidate.get("gate") or {}
    best_metrics = best.get("metrics") or {}
    cand_metrics = candidate.get("metrics") or {}
    best_score = composite_score(best_metrics)
    cand_score = composite_score(cand_metrics)
    deltas = {
        "composite": round(cand_score - best_score, 3),
        "within30": round(
            float(cand_metrics.get("within30") or 0) - float(best_metrics.get("within30") or 0), 2
        ),
        "within15": round(
            float(cand_metrics.get("within15") or 0) - float(best_metrics.get("within15") or 0), 2
        ),
    }

    if candidate.get("skipped_render"):
        return {
            "accept": False,
            "reason": "reject",
            "detail": "输出被截断/熔断，未渲染",
            "deltas": deltas,
        }

    # 1) 硬门禁退化：一律拒收
    if not cand_gate.get("ok", False) and best_gate.get("ok", False):
        return {
            "accept": False,
            "reason": "rollback",
            "detail": "新门禁失败：%s" % ",".join(cand_gate.get("reasons") or []),
            "deltas": deltas,
        }
    new_reasons = [
        reason
        for reason in (cand_gate.get("reasons") or [])
        if reason not in (best_gate.get("reasons") or [])
    ]
    if new_reasons:
        return {
            "accept": False,
            "reason": "rollback",
            "detail": "新增门禁失败：%s" % ",".join(new_reasons),
            "deltas": deltas,
        }
    coverage_best = float(best_gate.get("text_coverage") or 0)
    coverage_cand = float(cand_gate.get("text_coverage") or 0)
    if coverage_cand < core.TEXT_COVERAGE_MIN:
        return {
            "accept": False,
            "reason": "rollback",
            "detail": "覆盖率跌破下限：%.3f" % coverage_cand,
            "deltas": deltas,
        }
    if coverage_best - coverage_cand > 0.05:
        return {
            "accept": False,
            "reason": "rollback",
            "detail": "覆盖率骤降 %.3f → %.3f" % (coverage_best, coverage_cand),
            "deltas": deltas,
        }
    # 文案零退化（v1.4）：丢一条已命中的可读文案，或覆盖率掉过 0.005，一律回滚。
    # 这两条比"覆盖率跌破 0.60"严得多——后者是"整页写崩"的兜底，拦不住逐条漏字。
    if text_info:
        lost = [str(v) for v in (text_info.get("lost") or []) if str(v).strip()]
        if lost:
            return {
                "accept": False,
                "reason": "rollback",
                "detail": "丢失文案 %d 条：%s" % (len(lost), " / ".join(lost[:3])),
                "deltas": deltas,
            }
        drop = float(text_info.get("coverage_before") or 0) - float(
            text_info.get("coverage_after") or 0
        )
        if drop > TEXT_COVERAGE_FLOOR_DROP:
            return {
                "accept": False,
                "reason": "rollback",
                "detail": "覆盖率下跌 %.4f > %.3f" % (drop, TEXT_COVERAGE_FLOOR_DROP),
                "deltas": deltas,
            }

    # 文本被容器挤掉（nowrap 溢出总量上升）：Gmail 的 `Welcome to Figma...` 就是这么
    # 丢的——`.c3` 撑宽把 `.c4` 挤成两行，发射端按 lines 出字只剩第二行。分数反而涨了。
    clip_before = int(((best_gate.get("text_clip") or {}).get("px")) or 0)
    clip_after = int(((cand_gate.get("text_clip") or {}).get("px")) or 0)
    if clip_after > clip_before + TEXT_CLIP_TOLERANCE_PX:
        samples = [
            str(item.get("text") or "")
            for item in ((cand_gate.get("text_clip") or {}).get("samples") or [])[:2]
        ]
        return {
            "accept": False,
            "reason": "rollback",
            "detail": "文本截断 +%dpx（%d→%d）%s"
            % (
                clip_after - clip_before,
                clip_before,
                clip_after,
                ("：" + " / ".join(samples)) if samples else "",
            ),
            "deltas": deltas,
        }

    if float(cand_gate.get("absolute_ratio") or 0) > core.ABSOLUTE_RATIO_MAX:
        return {
            "accept": False,
            "reason": "rollback",
            "detail": "绝对定位占比 %.3f 超限" % float(cand_gate.get("absolute_ratio") or 0),
            "deltas": deltas,
        }
    losses = widget_regression(_widget_counts(best_gate), _widget_counts(cand_gate))
    if losses:
        return {
            "accept": False,
            "reason": "rollback",
            "detail": "语义控件变少：%s" % ", ".join(losses),
            "deltas": deltas,
        }

    # 2) 消掉真实告警 且 分数不大幅倒退
    cleared = []
    reuse_before = reuse_total(best_gate)
    reuse_after = reuse_total(cand_gate)
    if reuse_before and not reuse_after:
        cleared.append("asset-reuse")
    if (best_gate.get("canvas_overflow") or {}) and not (cand_gate.get("canvas_overflow") or {}):
        cleared.append("canvas-overflow")
    if (best_gate.get("nav_missing") or []) and not (cand_gate.get("nav_missing") or []):
        cleared.append("nav-missing")
    if cleared and deltas["within30"] >= -SOFT_ACCEPT_W30_DROP:
        return {
            "accept": True,
            "reason": "accept",
            "detail": "消掉告警：%s（within30 %+.2f）" % (",".join(cleared), deltas["within30"]),
            "deltas": deltas,
        }

    # 2b) 素材复用"单调减少"：18→12 也算进展，否则永远清不到 0（每轮只 6 条）
    if reuse_before > reuse_after >= 0 and deltas["within30"] >= -SOFT_ACCEPT_W30_DROP:
        return {
            "accept": True,
            "reason": "accept",
            "detail": "素材复用 %d→%d（within30 %+.2f）"
            % (reuse_before, reuse_after, deltas["within30"]),
            "deltas": deltas,
        }

    # 2c) 局部 ROI 收益：大画布微修的专用通道
    #     「全局涨 0.05」对一枚 24px 图标是天文数字（占画布 0.02%），按全局判永远是
    #     空转回滚。这里改成看被展示的那几块：只要有一块明显变好、全局不倒退，就算数。
    if roi_gains and int(roi_gains.get("improved") or 0) >= 1:
        if deltas["within30"] >= ROI_ACCEPT_W30_FLOOR:
            return {
                "accept": True,
                "reason": "accept",
                "detail": "局部 ROI 改善 %d 块（最佳 %+.2f，within30 %+.2f）"
                % (
                    int(roi_gains.get("improved") or 0),
                    float(roi_gains.get("best_gain") or 0),
                    deltas["within30"],
                ),
                "deltas": deltas,
            }

    # 3) 净提升（含等号：+0.05 也是净提升，别按噪声掐掉）
    if deltas["composite"] >= ACCEPT_GAIN:
        return {
            "accept": True,
            "reason": "accept",
            "detail": "综合分 +%.2f（w30 %+.2f / w15 %+.2f）"
            % (deltas["composite"], deltas["within30"], deltas["within15"]),
            "deltas": deltas,
        }

    # 4) 也有"消了告警但分数略降"以外的情形：分数小涨但没过阈值 → 仍回滚
    return {
        "accept": False,
        "reason": "rollback",
        "detail": "无净提升（综合分 %+.2f，阈值 %.2f）" % (deltas["composite"], ACCEPT_GAIN),
        "deltas": deltas,
    }


# ── 打分（HTML → 渲染 → 分数 + 门禁）───────────────────────────────────────


def score_html(
    html: str,
    *,
    out_dir: Path,
    label: str,
    width: int,
    height: int,
    pack: dict,
    background: str = "",
    nav_expected: dict | None = None,
    cfg=None,
) -> dict:
    """把一份（已 patch 的）HTML 走一遍渲染 + 打分 + 门禁。

    与 `core._generate_and_score` 的后半段同口径，唯一区别是**没有模型调用**，
    而且不做 `normalise_html` 的重复包裹（会再套一层 `#hybrid-clip`）。
    """
    started = time.time()
    body = str(html or "")
    if "hybrid-clip" not in body:
        body = core.normalise_html(body, width, height, background)
    html_path = Path(out_dir) / ("%s.html" % label)
    html_path.write_text(body, encoding="utf-8")
    render_png = Path(out_dir) / ("%s_browser.png" % label)
    sidebar_width = int((pack.get("macro_layout") or {}).get("sidebar", {}).get("width") or 0)
    info = core.render_html(html_path, render_png, width, height, sidebar_width=sidebar_width)
    metrics = core.score_pair(core.ref_path_for(Path(out_dir)), render_png)
    coverage = core.text_coverage(body, pack)
    gate = core.structure_gate(
        info.get("structure") or {},
        coverage,
        canvas={"width": width, "height": height},
        nav_expected=nav_expected
        if nav_expected is not None
        else core.nav_expectations(pack, core._ocr_texts_for(Path(out_dir))),
    )
    return {
        "round": 0,
        "html": str(html_path),
        "browser_png": str(render_png),
        "vlm_seconds": 0.0,
        "total_seconds": round(time.time() - started, 2),
        "html_chars": len(body),
        "tokens": {},
        "finish_reason": "",
        "call": {},
        "console_errors": info.get("console_errors") or [],
        "metrics": metrics,
        "text_coverage": coverage,
        "structure": info.get("structure") or {},
        "gate": gate,
        "usable": bool(gate.get("ok")),
        "css_unit_fixes": 0,
        "accepted": False,
        "inline_svg": inline_svg_count(body),
        # 下一轮要在这份文本上继续 patch，必须把正文一起带回（别回头再读盘）
        "html_text": body,
    }


# ── 编排 ───────────────────────────────────────────────────────────────────


def run_loop(
    *,
    baseline: dict,
    pack: dict,
    out_dir: Path,
    width: int,
    height: int,
    background: str = "",
    cfg,
    rounds: int = 3,
    effort: str = LOOP_EFFORT_DEFAULT,
    max_tokens: int = LOOP_MAX_TOKENS_DEFAULT,
    nav_expected: dict | None = None,
    stream: bool = True,
) -> dict:
    """从一份已打分的 Round 1 稿出发，跑 N 轮"诊断 → 手术 → 验收"。

    `baseline` 需要有 `html` / `browser_png` / `metrics` / `gate`（`_generate_and_score`
    的返回体即可）。返回 `{rounds, final, final_html, trace}`。
    """
    out_dir = Path(out_dir)
    ref_path = core.ref_path_for(out_dir)
    best = dict(baseline)
    best["html_text"] = Path(best["html"]).read_text(encoding="utf-8")
    if not best.get("inline_svg"):
        best["inline_svg"] = inline_svg_count(best["html_text"])
    trace: list[dict] = []
    accepted_rounds = 0
    patience = 0
    stop_reason = "rounds-exhausted"
    history: list[dict] = []
    # 上一轮把分拉低的门禁类别：下一轮让位（只让一轮，之后自动恢复）
    cooldown: set[str] = set()

    for index in range(1, max(0, int(rounds)) + 1):
        round_started = time.time()
        focus = build_focus_pack(
            ref_path,
            Path(str(best["browser_png"])),
            (width, height),
            best.get("gate") or {},
            out_dir,
            round_index=index,
            deprioritise=cooldown,
        )
        if not focus.get("count"):
            stop_reason = "no-roi"
            trace.append(
                {
                    "round": index,
                    "skipped": "no-roi",
                    "seconds": round(time.time() - round_started, 2),
                }
            )
            break

        messages = build_loop_messages(
            round_index=index, pack=pack, focus=focus, best=best, history=history
        )
        vlm_started = time.time()
        try:
            # 闭环必须真思考：R1 的 fast 档把全局 disable_thinking 置了 True，
            # 不临时恢复的话 `reasoning_effort` 会被 thinking=disabled 压掉。
            with thinking_enabled(str(effort or "").strip().lower() != "none"):
                raw, usage, call_info = core.call_vision(
                    messages,
                    cfg,
                    max_tokens=max_tokens,
                    reasoning_effort=effort,
                    stream=stream,
                )
        except Exception as exc:  # noqa: BLE001 - 单轮失败不该让整页报废
            trace.append(
                {
                    "round": index,
                    "error": "%s: %s" % (type(exc).__name__, str(exc)[:180]),
                    "seconds": round(time.time() - round_started, 2),
                    "rois": focus.get("rois"),
                    "focus": {"overview": focus.get("overview")},
                }
            )
            stop_reason = "model-error"
            break
        vlm_seconds = round(time.time() - vlm_started, 2)
        ops, parse_error = parse_patches(raw)
        diagnosis = parse_diagnosis(raw)
        applied_html = apply_patches(best["html_text"], ops)

        entry: dict[str, Any] = {
            "round": index,
            "rois": focus.get("rois"),
            "focus": {"overview": focus.get("overview"), "seconds": focus.get("seconds")},
            "diagnosis": diagnosis,
            "patch": {
                "requested": len(ops),
                "applied": applied_html["applied"],
                "rejected": applied_html["rejected"],
                "unit_fixes": applied_html["unit_fixes"],
                "parse_error": parse_error,
            },
            "vlm_seconds": vlm_seconds,
            "tokens": usage,
            "finish_reason": call_info.get("finish_reason"),
            "call": call_info,
        }

        if parse_error or not applied_html["applied"]:
            entry["decision"] = {
                "accept": False,
                "reason": "rollback",
                "detail": parse_error or "没有一条 patch 通过严格匹配",
                "deltas": {},
            }
            entry["seconds"] = round(time.time() - round_started, 2)
            trace.append(entry)
            history.append(
                {
                    "round": index,
                    "decision": "回滚",
                    "detail": entry["decision"]["detail"],
                }
            )
            patience += 1
            if patience >= EARLY_STOP_PATIENCE:
                stop_reason = "no-progress"
                break
            continue

        candidate = score_html(
            applied_html["html"],
            out_dir=out_dir,
            label="loop_r%d" % index,
            width=width,
            height=height,
            pack=pack,
            background=background,
            nav_expected=nav_expected,
            cfg=cfg,
        )
        candidate["round"] = index
        candidate["html_text"] = applied_html["html"]
        candidate["inline_svg"] = inline_svg_count(applied_html["html"])
        candidate["vlm_seconds"] = vlm_seconds
        candidate["tokens"] = usage
        candidate["call"] = call_info
        candidate["finish_reason"] = call_info.get("finish_reason")
        candidate["patch"] = entry["patch"]
        candidate["rois"] = entry["rois"]

        roi_gains = measure_roi_gains(
            ref_path, Path(str(candidate["browser_png"])), focus.get("rois") or []
        )
        text_info = text_delta(best["html_text"], applied_html["html"], pack)
        decision = decide(
            best, candidate, roi_gains=roi_gains, text_info=text_info
        )

        # 文本护栏拦下时，先摘掉"会挤压文本的 CSS"再试一次：整批否掉会把同一轮里
        # 正确的重排（比如"推广 + 胶囊同行"）一起陪葬，那正是 Gmail 上一版的两难。
        retry_note = None
        if not decision["accept"]:
            drop = layout_patch_indices(ops)
            if drop and len(drop) < len(ops):
                filtered = [op for i, op in enumerate(ops) if i not in drop]
                retry_html = apply_patches(best["html_text"], filtered)
                if retry_html["applied"]:
                    retry_candidate = score_html(
                        retry_html["html"],
                        out_dir=out_dir,
                        label="loop_r%d_retry" % index,
                        width=width,
                        height=height,
                        pack=pack,
                        background=background,
                        nav_expected=nav_expected,
                        cfg=cfg,
                    )
                    retry_candidate["round"] = index
                    retry_candidate["html_text"] = retry_html["html"]
                    retry_candidate["inline_svg"] = inline_svg_count(retry_html["html"])
                    retry_candidate["vlm_seconds"] = vlm_seconds
                    retry_candidate["tokens"] = usage
                    retry_candidate["call"] = call_info
                    retry_candidate["finish_reason"] = call_info.get("finish_reason")
                    retry_candidate["patch"] = {
                        **applied_html,
                        "applied": retry_html["applied"],
                        "rejected": retry_html["rejected"],
                        "filtered_out": sorted(drop),
                    }
                    retry_gains = measure_roi_gains(
                        ref_path,
                        Path(str(retry_candidate["browser_png"])),
                        focus.get("rois") or [],
                    )
                    retry_text = text_delta(best["html_text"], retry_html["html"], pack)
                    retry_decision = decide(
                        best,
                        retry_candidate,
                        roi_gains=retry_gains,
                        text_info=retry_text,
                    )
                    retry_note = {
                        "dropped_patch_indices": sorted(drop),
                        "decision": retry_decision["detail"],
                        "accept": retry_decision["accept"],
                    }
                    if retry_decision["accept"]:
                        candidate = retry_candidate
                        roi_gains = retry_gains
                        text_info = retry_text
                        decision = retry_decision
                        applied_html = {**applied_html, **retry_candidate["patch"]}
        entry["metrics"] = candidate["metrics"]
        entry["composite"] = composite_score(candidate["metrics"])
        entry["gate"] = {
            "ok": candidate["gate"].get("ok"),
            "reasons": candidate["gate"].get("reasons"),
            "warnings": candidate["gate"].get("warnings"),
            "absolute_ratio": candidate["gate"].get("absolute_ratio"),
            "text_coverage": candidate["gate"].get("text_coverage"),
            "canvas_overflow": candidate["gate"].get("canvas_overflow"),
            "nav_missing": candidate["gate"].get("nav_missing"),
            "asset_reuse": candidate["gate"].get("asset_reuse"),
        }
        entry["inline_svg"] = {
            "before": int(best.get("inline_svg") or 0),
            "after": int(candidate.get("inline_svg") or 0),
        }
        entry["roi_gains"] = roi_gains
        entry["text"] = text_info
        if retry_note:
            entry["retry"] = retry_note
        entry["decision"] = decision
        entry["thinking"] = {
            "chars": int(call_info.get("reasoning_chars") or 0),
            "inline_chars": int(call_info.get("inline_think_chars") or 0),
            "reasoning_tokens": int((usage or {}).get("reasoning_tokens") or 0),
        }
        entry["cooled_in"] = [item.get("reason") for item in (focus.get("cooled") or [])]
        entry["seconds"] = round(time.time() - round_started, 2)
        trace.append(entry)

        if decision["accept"]:
            accepted_rounds += 1
            patience = 0
            best = candidate
            cooldown = set()
            history.append(
                {"round": index, "decision": "采纳", "detail": decision["detail"]}
            )
        else:
            patience += 1
            # 这一轮看过的门禁类别下一轮让位（像素热点不参与，否则会无 ROI 可用）
            cooldown = {
                roi_category(roi.get("reason"))
                for roi in (focus.get("rois") or [])
            } - {"pixel-diff", "unknown"}
            history.append(
                {
                    "round": index,
                    "decision": "回滚",
                    "detail": decision["detail"]
                    + (
                        "；这几类区域下轮先让位：" + ",".join(sorted(cooldown))
                        if cooldown
                        else ""
                    ),
                }
            )

        print(
            "[loop] r%d  rois=%d  patch %d/%d  w30=%.2f w15=%.2f  ->  %s（%s）"
            % (
                index,
                len(entry["rois"] or []),
                len(applied_html["applied"]),
                len(ops),
                candidate["metrics"].get("within30", 0),
                candidate["metrics"].get("within15", 0),
                "采纳" if decision["accept"] else "回滚",
                decision["detail"],
            )
        )

        if float(candidate["metrics"].get("within30") or 0) >= EARLY_STOP_W30 and not (
            candidate["gate"].get("warnings") or []
        ):
            stop_reason = "score-saturated"
            break
        if patience >= EARLY_STOP_PATIENCE:
            stop_reason = "no-progress"
            break

    final_html = out_dir / "final.html"
    if Path(str(best["html"])) != final_html:
        # 把胜出稿落到 final.html（发射端只认这个文件名）
        final_html.write_text(best["html_text"], encoding="utf-8")
        best["html"] = str(final_html)
    best["accepted"] = True
    for entry in trace:
        entry.setdefault("composite", composite_score(entry.get("metrics") or {}) if entry.get("metrics") else None)
    return {
        "rounds": trace,
        "final": best,
        "final_html": str(final_html),
        "stop_reason": stop_reason,
        "accepted_rounds": accepted_rounds,
        "baseline": {
            "metrics": baseline.get("metrics") or {},
            "composite": composite_score(baseline.get("metrics") or {}),
            "inline_svg": int(baseline.get("inline_svg") or 0),
        },
    }
