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
import hashlib
import io
import json
import os
import re
import shutil
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from src.app.utils.unicode_image import imread_cached, imread_unicode, imwrite_unicode

from . import core, ruler as _ruler

#: 每轮最多 12 条手术指令。v1 用的是 6：18 次重复贴图要 3 轮才清完，把"修红块 /
#: 叠字 / 空方框"的轮次全占了。放到 12 之后同样的活 2 轮做完。
LOOP_MAX_PATCHES = 12
#: 焦点包最多 4 块 ROI；门禁故障区优先，像素热点补位。
#: 每轮最多抓 5 块：v1.8 起 layout-drift 也要进得来。4 块时 t2 的 3 个 media-drift
#: 加 1 个假图标就把槽占满，锚点漂移永远排不上（雷达只报警、从不驱动修复）。
ROI_TOP_K = 5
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

#: 假图标 ROI 的优先级：仅次于 `asset-reuse`（1000），高于 `label-overlap`（900）。
#: 一枚 24px 的空方框在像素分里几乎看不见，但它是最刺眼的"这页是 AI 画的"信号。
PLACEHOLDER_ICON_SCORE = 950.0
#: 原图对照的"干净"阈值：±6px 平移搜索下最小局部均差低于此值，说明原图该处本来
#: 就是空框/同色块（邮件列表勾选列、图表色块图例），不算假图标。
PLACEHOLDER_CLEAN_DIFF = 12.0
#: 平移对齐搜索半径（两边排版整体错位 2~4px 是常态）。
PLACEHOLDER_ALIGN_PAD = 6
#: 相邻假图标聚类半径：一行 12 个复选框要并成一块 ROI，不能占满 4 个槽位。
PLACEHOLDER_CLUSTER_PAD = 8
#: 形态判据的参数（见 `_is_hollow_frame`）。这些值是在 Gmail / ERP 两页原图上量的：
#: 真复选框 = 墨迹填充 0.25~0.30、中心 0、四角有墨；放大镜/刷新/文件夹/红方块在
#: 「中心有墨」「四角没墨」「彩色」三条里至少踩中一条。
PLACEHOLDER_INK_TOL = 18
PLACEHOLDER_FRAME_FILL = 0.32
PLACEHOLDER_FRAME_CENTRE = 0.06
PLACEHOLDER_FRAME_ASPECT = 1.6
PLACEHOLDER_FRAME_CHROMA = 26
#: 形态搜索半径（行距漂移 8~20px 很常见）；步长 2 省一半时间，2px 内的错位不影响形态判定。
#: 20px 是量出来的：16px 时 Gmail 的"全选"复选框与首行复选框仍会被误判成假图标。
PLACEHOLDER_FRAME_PAD = 20
PLACEHOLDER_FRAME_STRIDE = 2

#: 空输出自动重试次数：模型偶发"0 条 patch + 空 content"，那不是"无进展"，
#: 是接口抽风，重试一次比直接耗掉 patience 划算。
LOOP_EMPTY_RETRY = 1

#: 文案零退化：覆盖率只允许掉这么多（0.005 ≈ 55 条里丢 0 处），且**一条已命中的
#: 可读文案都不许消失**。v2 的 Gmail 就是因为"允许掉 5 个点"而钻了空子。
TEXT_COVERAGE_FLOOR_DROP = 0.005
#: 文本截断总量允许多出这么多像素（给字体度量抖动留余量）。
TEXT_CLIP_TOLERANCE_PX = 8
#: 连续多少轮没有有效采纳就停。
EARLY_STOP_PATIENCE = 2


def _has_geometry_defect(best: dict, focus: dict, knobs) -> bool:
    """这一轮值不值得升档：只看**几何/结构**硬伤，不看内容措辞。

    升档（换 opus-medium）一次就是 $0.06~0.08，只有当门禁真的量出了"位置错了"
    ——锚点中位误差超门槛，或焦点区里还挂着 media-drift / layout-drift——
    才付这笔钱。覆盖率不够、少两句文案这类问题，换更强的模型也救不回来。
    """
    anchors = (best.get("gate") or {}).get("anchors") or {}
    try:
        median_err = float(anchors.get("median_err_px") or 0.0)
    except (TypeError, ValueError):
        median_err = 0.0
    if median_err >= float(knobs.escalation_min_median_err_px):
        return True
    for roi in focus.get("rois") or []:
        reason = str(roi.get("reason") or "")
        if "media-drift" in reason or "layout-drift" in reason or "crop-drift" in reason:
            return True
    return False


def should_escalate(
    patience: int,
    has_route: bool,
    done: bool,
    *,
    patience_limit: int = EARLY_STOP_PATIENCE,
) -> bool:
    """连续回滚触顶时，是否把本轮让给 opus-medium 破局（只给一次）。"""
    return patience >= int(patience_limit) and bool(has_route) and not done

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


def _loop_knobs(profile):
    """Loop 层旋钮：给了 profile 就用，没给新建默认（值等于模块常量）。"""
    from src.tuning.profile import LoopKnobs

    return profile.loop if profile is not None else LoopKnobs()


def composite_score(metrics: dict, profile=None) -> float:
    """综合视觉分：`0.6*within30 + 0.4*within15`。

    within30 是"像素级像"，within15 是"细节像"。只盯 within30 会让模型倾向于
    把整块区域涂成平均色；带上 within15 才能压住"糊成一片"的偷懒解。
    """
    gate = profile.gate if profile is not None else None
    if gate is not None:
        weight30, weight15 = float(gate.composite_w30), float(gate.composite_w15)
    else:
        weight30, weight15 = COMPOSITE_W30, COMPOSITE_W15
    return round(
        weight30 * float(metrics.get("within30") or 0.0)
        + weight15 * float(metrics.get("within15") or 0.0),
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


# ── 组件 1b：假图标雷达（placeholder-icon）─────────────────────────────────
#
# 为什么需要"原图对照"这一步：DOM 侧只能看见"这里有个 20×20 的空框"，看不见
# "原图这里本来就是个空框"。邮件列表的勾选列在两张图里都是空框——那是**对的**；
# 侧栏的文件夹图标画成空框——那才是假的。区别只有把两张图按同一坐标比一下才知道。


def _as_bgr(image) -> "Any":
    """接受路径或 ndarray，统一成 OpenCV BGR 数组（读不到返回 None）。"""
    import cv2
    import numpy as np

    if isinstance(image, np.ndarray):
        return image
    if image is None:
        return None
    data = imread_unicode(image)
    return data


def _mean_abs_diff(left, right) -> float:
    """两块同尺寸图的平均通道最大差（0-255，与打分口径同源）。"""
    import numpy as np

    if left is None or right is None:
        return 255.0
    if left.shape != right.shape or left.size == 0:
        return 255.0
    diff = np.abs(left.astype("int16") - right.astype("int16")).max(axis=2)
    return float(diff.mean())


def local_ref_diff(ref, cur, box: list[int], *, pad: int = PLACEHOLDER_ALIGN_PAD) -> float:
    """同一坐标上"原图 vs 当前渲染"的**最小**局部均差（允许 ±pad 平移对齐）。

    平移搜索是必须的：两次排版之间整体挪 2~4px 很常见，按死坐标比会把"同一个
    空框挪了 3px"算成巨大差异，真复选框就全被误判成假图标了。
    """
    if ref is None or cur is None:
        return 255.0
    x, y, w, h = (int(v) for v in box)
    height, width = cur.shape[:2]
    if w < 1 or h < 1:
        return 255.0
    if x < 0 or y < 0 or x + w > width or y + h > height:
        return 255.0
    target = cur[y : y + h, x : x + w]
    best = 255.0
    for dy in range(-pad, pad + 1):
        for dx in range(-pad, pad + 1):
            sx = x + dx
            sy = y + dy
            if sx < 0 or sy < 0 or sx + w > ref.shape[1] or sy + h > ref.shape[0]:
                continue
            value = _mean_abs_diff(ref[sy : sy + h, sx : sx + w], target)
            if value < best:
                best = value
                if best <= 0.5:  # 完全对齐，不必再搜
                    return 0.0
    return round(best, 2)


def filter_placeholder_icons(items, ref_img, cur_img) -> list[dict]:
    """用原图复核 DOM 候选，返回**确认的**假图标。

    两条放行判据（命中任一即认为"原图这里本来就是个空框"，不是假图标）：

    1. **像素对齐**：±6px 平移搜索下最小局部均差 `< 12`。适用于原图与渲染稿
       画法基本一致的场景（尺寸、灰度都一样）。
    2. **形态对齐**：`±PLACEHOLDER_FRAME_PAD` 邻域里能找到"空心方框"——四角有墨、
       中心是空的、整体灰阶。这一条是给**行距漂移**兜底的：Gmail 原图的复选框是
       22px 浅灰、渲染稿画成 30px 深灰，像素差恒在 48 左右，任何阈值都分不开；
       但"原图这里是一个空心方框"这个事实没变。没有它，邮件列表 12 个真复选框会被
       全判成假图标。

    只对 `empty-box` 做形态判据：`glyph` 本身就是"把字符当图标"，像素对齐已经够用。
    """
    ref = _as_bgr(ref_img)
    cur = _as_bgr(cur_img)
    if ref is None or cur is None:
        # 读不到图就不下结论：宁可这一轮不动，也不要凭 DOM 猜测去改真控件
        return []
    confirmed: list[dict] = []
    for item in items or []:
        if not isinstance(item, dict):
            continue
        box = item.get("box")
        if not (isinstance(box, list) and len(box) == 4):
            continue
        clean_box = [int(v) for v in box]
        diff = local_ref_diff(ref, cur, clean_box)
        if diff < PLACEHOLDER_CLEAN_DIFF:
            continue
        if str(item.get("kind") or "") in ("empty-box", "letter-tile"):
            at = hollow_frame_near(ref, clean_box)
            if at is not None:
                continue
        confirmed.append({**item, "ref_diff": diff})
    return confirmed


def _is_hollow_frame(patch) -> bool:
    """这块图里是不是一个"空心方框"（原图侧的形态指纹）。

    真复选框 / 空占位框的共同形态：墨迹集中在一个近方形的边框上，**中心是空的**，
    四个角都有墨，且整体是灰阶（彩色的是真图标）。放大镜、刷新、文件夹这类真图标
    要么中心有墨（图形本体），要么四角没墨（圆环），要么是彩色——三条都过不了。
    """
    import numpy as np

    if patch is None or patch.size == 0:
        return False
    gray = patch.mean(axis=2)
    background = float(np.median(gray))
    ink = np.abs(gray - background) > PLACEHOLDER_INK_TOL
    if int(ink.sum()) < 8:
        return False
    ys, xs = np.where(ink)
    y0, y1 = int(ys.min()), int(ys.max()) + 1
    x0, x1 = int(xs.min()), int(xs.max()) + 1
    bw, bh = x1 - x0, y1 - y0
    if min(bw, bh) < 10:
        return False
    if max(bw, bh) > PLACEHOLDER_FRAME_ASPECT * min(bw, bh):
        return False
    if float(ink[y0:y1, x0:x1].mean()) > PLACEHOLDER_FRAME_FILL:
        return False
    cx0, cx1 = x0 + int(bw * 0.32), x0 + int(bw * 0.68)
    cy0, cy1 = y0 + int(bh * 0.32), y0 + int(bh * 0.68)
    if float(ink[cy0:cy1, cx0:cx1].mean()) > PLACEHOLDER_FRAME_CENTRE:
        return False
    kw, kh = max(2, int(bw * 0.22)), max(2, int(bh * 0.22))
    corners = (
        float(ink[y0 : y0 + kh, x0 : x0 + kw].mean()),
        float(ink[y0 : y0 + kh, x1 - kw : x1].mean()),
        float(ink[y1 - kh : y1, x0 : x0 + kw].mean()),
        float(ink[y1 - kh : y1, x1 - kw : x1].mean()),
    )
    if sum(1 for value in corners if value >= 0.2) < 4:
        return False
    pixels = patch[ink]
    spread = float((pixels.max(axis=1).astype("int16") - pixels.min(axis=1)).mean())
    return spread <= PLACEHOLDER_FRAME_CHROMA


def hollow_frame_near(ref, box: list[int], *, pad: int = PLACEHOLDER_FRAME_PAD) -> list[int] | None:
    """在 `ref` 的 ±pad 邻域里找空心方框，返回命中的平移量（找不到返回 None）。"""
    if ref is None:
        return None
    x, y, w, h = (int(v) for v in box)
    if w < 10 or h < 10:
        return None
    height, width = ref.shape[:2]
    for dy in range(-pad, pad + 1, PLACEHOLDER_FRAME_STRIDE):
        for dx in range(-pad, pad + 1, PLACEHOLDER_FRAME_STRIDE):
            sx, sy = x + dx, y + dy
            if sx < 0 or sy < 0 or sx + w > width or sy + h > height:
                continue
            if _is_hollow_frame(ref[sy : sy + h, sx : sx + w]):
                return [dx, dy]
    return None


def placeholder_stats(gate: dict, ref_img, cur_img) -> dict:
    """DOM 候选数 → 原图过滤后确认数（闭环的 before/after 都用这个口径）。"""
    items = [item for item in (gate.get("placeholder_icons") or []) if isinstance(item, dict)]
    confirmed = filter_placeholder_icons(items, ref_img, cur_img)
    return {
        "raw": len(items),
        "confirmed": len(confirmed),
        "ignored": max(0, len(items) - len(confirmed)),
        "items": confirmed,
    }


def _cluster_boxes(boxes: list[list[int]], pad: int = PLACEHOLDER_CLUSTER_PAD) -> list[list[list[int]]]:
    """把相邻/相碰的候选框并成簇（传递闭包）。一行 12 个复选框就是一簇。"""
    clusters: list[list[list[int]]] = [[box] for box in boxes]
    changed = True
    while changed:
        changed = False
        for i in range(len(clusters)):
            for j in range(i + 1, len(clusters)):
                if any(_boxes_touch(a, b, pad) for a in clusters[i] for b in clusters[j]):
                    clusters[i].extend(clusters[j])
                    clusters.pop(j)
                    changed = True
                    break
            if changed:
                break
    return clusters


#: 媒体贴错（重贴/叠字/漂移/出界）的 ROI 优先级：仅次于 asset-reuse(1000)。
MEDIA_ROI_SCORE = 980
#: 切片错位的 ROI 优先级：低于假图标(950)与压字(900)。crop 是"小图放错地方"，
#: 像素贡献小、但肉眼一眼假；排在媒体之后，避免十几个图标把 5 个坑位占满，
#: 把真正的骨架漂移挤出去。
CROP_ROI_SCORE = 880


def media_rois(
    issues: list[dict],
    canvas: tuple[int, int],
    score: float | None = None,
) -> list[dict]:
    """把 `media-*` / `crop-*` 异常变成 1:1 焦点块（同一 src 的多次出现并成一块）。"""
    width, height = int(canvas[0]), int(canvas[1])
    grouped: dict[str, list[dict]] = {}
    for item in issues or []:
        if not isinstance(item, dict):
            continue
        box = item.get("box")
        if not (isinstance(box, list) and len(box) == 4):
            continue
        key = "%s|%s" % (item.get("kind"), item.get("src"))
        grouped.setdefault(key, []).append(item)

    rows: list[dict] = []
    for key, items in grouped.items():
        boxes = [[int(v) for v in item["box"]] for item in items]
        union = [
            min(b[0] for b in boxes),
            min(b[1] for b in boxes),
            max(b[0] + b[2] for b in boxes) - min(b[0] for b in boxes),
            max(b[1] + b[3] for b in boxes) - min(b[1] for b in boxes),
        ]
        pad = 10
        box = [
            max(0, union[0] - pad),
            max(0, union[1] - pad),
            min(width, union[0] + union[2] + pad) - max(0, union[0] - pad),
            min(height, union[1] + union[3] + pad) - max(0, union[1] - pad),
        ]
        if box[2] <= 8 or box[3] <= 8:
            continue
        first = items[0]
        rows.append(
            {
                "reason": str(first.get("kind") or "media-issue").replace("media-", "media-"),
                "box": box,
                "score": float(MEDIA_ROI_SCORE if score is None else score),
                "src": first.get("src"),
                "target": first.get("target"),
                "d_center": first.get("d_center"),
                "count": len(items),
            }
        )
    rows.sort(key=lambda item: -int(item.get("count") or 0))
    return rows



#: `layout-drift` 的 ROI 优先级：placeholder-icon(950) 与 label-overlap(900) 之间。
DRIFT_ROI_SCORE = 920


def drift_rois(anchors: dict, canvas: tuple[int, int], *, min_px: float = 25.0) -> list[dict]:
    """把"成片漂移/出画布"的锚点变成 1:1 焦点块（含 px 偏移与两侧坐标）。

    同一片区域里的多个漂移锚点会先聚成一块：一张行情表连续 5 行都上移 260px 时，
    如果给 5 个独立 ROI，它们会把槽位全吃掉，反而挤掉别的故障区。聚簇后每片只留
    1 块，文字用最有代表性的那条（偏移最大的）。
    """
    width, height = int(canvas[0]), int(canvas[1])
    rows: list[dict] = []
    for item in (anchors.get("worst") or [])[:8]:
        if not isinstance(item, dict):
            continue
        if float(item.get("err") or 0) < min_px and not item.get("offscreen"):
            continue
        try:
            ref_box = [int(v) for v in item.get("ref_box") or []]
            now_box = [int(v) for v in item.get("now_box") or []]
        except (TypeError, ValueError):
            continue
        if len(ref_box) != 4 or len(now_box) != 4:
            continue
        x0 = max(0, min(ref_box[0], now_box[0]) - 12)
        y0 = max(0, min(ref_box[1], now_box[1]) - 12)
        x1 = min(width, max(ref_box[0] + ref_box[2], now_box[0] + now_box[2]) + 12)
        y1 = min(height, max(ref_box[1] + ref_box[3], now_box[1] + now_box[3]) + 12)
        if x1 - x0 < 8 or y1 - y0 < 8:
            continue
        rows.append(
            {
                "reason": "layout-drift",
                "box": [x0, y0, x1 - x0, y1 - y0],
                "score": DRIFT_ROI_SCORE,
                "text": str(item.get("text") or "")[:20],
                "dx": int(item.get("dx") or 0),
                "dy": int(item.get("dy") or 0),
                "ref_box": ref_box,
                "now_box": now_box,
                "offscreen": bool(item.get("offscreen")),
                "err": float(item.get("err") or 0),
            }
        )
    if len(rows) <= 2:
        return rows
    merged: list[dict] = []
    for cluster in _cluster_boxes([row["box"] for row in rows], pad=120)[:2]:
        members = [row for row in rows if row["box"] in cluster]
        if not members:
            continue
        head = max(members, key=lambda row: row["err"])
        union = _union_box([row["box"] for row in members])
        if union is None:
            continue
        merged.append(
            {
                **head,
                "reason": "layout-drift x%d" % len(members),
                "box": union,
            }
        )
    return merged


def _median_hex(png_path, box: list[int]) -> str | None:
    """ROI 在某个渲染里的中位色（给"REF vs NOW 底色对照"用）。"""
    try:
        image = imread_cached(png_path)
    except Exception:  # noqa: BLE001
        return None
    if image is None or getattr(image, "size", 0) == 0:
        return None
    x, y, w, h = [int(v) for v in box]
    x0, y0 = max(0, x), max(0, y)
    x1, y1 = min(image.shape[1], x + max(2, w)), min(image.shape[0], y + max(2, h))
    if x1 <= x0 or y1 <= y0:
        return None
    import numpy as np

    patch = image[y0:y1, x0:x1].reshape(-1, image.shape[2] if image.ndim == 3 else 1)
    median = np.median(patch, axis=0)[:3]
    return "#%02x%02x%02x" % tuple(int(max(0, min(255, round(float(v))))) for v in median)


def placeholder_rois(items: list[dict], canvas: tuple[int, int]) -> list[dict]:
    """确认后的假图标 → 高优先级故障区（950，仅次于 asset-reuse 的 1000）。"""
    boxes: list[list[int]] = []
    for item in items or []:
        box = item.get("box")
        if isinstance(box, list) and len(box) == 4:
            boxes.append([int(v) for v in box])
    result: list[dict] = []
    for cluster in _cluster_boxes(boxes):
        union = _union_box(cluster)
        if union is None:
            continue
        result.append(
            {
                "box": _expand(union, ROI_CONTEXT_PAD, canvas),
                "score": PLACEHOLDER_ICON_SCORE,
                "reason": "placeholder-icon x%d" % len(cluster),
            }
        )
    return result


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

    ref = imread_cached(ref_path)
    cur = imread_cached(render_path)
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

    ref = imread_cached(ref_path)
    cur = imread_cached(render_path)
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
    # 跨图连通参考网格：每 100px 一道淡线（横跨左右两图与中缝）+ 边缘坐标数字。
    # 零 Token，只为让模型和自己都看得出"横向差多少、纵向松几行"。
    grid = (222, 208, 168)
    for offset in range(100, w, 100):
        cv2.line(canvas, (offset, header_h), (offset, header_h + h), grid, 1)
        cv2.line(canvas, (w + gap + offset, header_h), (w + gap + offset, header_h + h), grid, 1)
    for offset in range(100, h, 100):
        cv2.line(canvas, (0, header_h + offset), (canvas.shape[1], header_h + offset), grid, 1)
    for offset in range(100, w, 100):
        cv2.putText(canvas, str(offset), (offset + 2, header_h - 4),
                    cv2.FONT_HERSHEY_SIMPLEX, 0.34, (120, 120, 120), 1)
        cv2.putText(canvas, str(offset), (w + gap + offset + 2, header_h - 4),
                    cv2.FONT_HERSHEY_SIMPLEX, 0.34, (120, 120, 120), 1)
    for offset in range(100, h, 100):
        cv2.putText(canvas, str(offset), (w + gap - 30, header_h + offset - 2),
                    cv2.FONT_HERSHEY_SIMPLEX, 0.34, (120, 120, 120), 1)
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
    imwrite_unicode(out_path, canvas)
    return out_path


def write_overview(render_path: Path, boxes: list[list[int]], out_path: Path, *, width: int = 900) -> Path | None:
    """全页定位缩略图：在当前渲染上画编号红框，告诉模型"这几块在页面哪"。"""
    import cv2

    cur = imread_cached(render_path)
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
    imwrite_unicode(out_path, thumb)
    return out_path


def roi_category(reason: str) -> str:
    """把 ROI 的 reason 归一成类别（`asset-reuse x18` → `asset-reuse`）。"""
    return str(reason or "").split()[0] if str(reason or "").strip() else "unknown"


def _sizes_comparable(
    render_box: list[int], orig_box: list[int], ratio: float
) -> bool:
    """渲染尺寸与真值尺寸是否可比（缩放过的图不能拿来做像素内容比对）。"""
    if ratio <= 0:
        return True
    for now, ref in ((render_box[2], orig_box[2]), (render_box[3], orig_box[3])):
        if int(ref) <= 0:
            return False
        if abs(float(now) / float(ref) - 1.0) > ratio:
            return False
    return True


def _visible_box(box: list[int], shape) -> list[int] | None:
    """把框裁进画布；可见面积不足 60% 就放弃判定（半截出画布的图没有可比性）。"""
    if shape is None:
        return None
    height, width = shape[:2]
    x, y, w, h = (int(v) for v in box)
    left, top = max(0, x), max(0, y)
    right, bottom = min(width, x + w), min(height, y + h)
    if right <= left or bottom <= top:
        return None
    area = float(w * h) or 1.0
    if (right - left) * (bottom - top) / area < 0.6:
        return None
    return [left, top, right - left, bottom - top]


def _shifted_min_diff(
    ref,
    cur,
    box: list[int],
    *,
    tolerance: int,
    stride: int = 8,
    box_in_ref: list[int] | None = None,
) -> float:
    """在 ref 侧窗口周围 ±tolerance 的**粗网格**里找与 cur[box] 的最小局部均差。

    为什么要搜：CSS 把同一张图挪了 3px、字号差 1px 都会让死坐标比较飙到 30+，
    那不是"内容错了"。搜完之后仍很大的，才是真的把别的东西切进来了。
    先用 `stride` 粗搜（省 96% 的比对），再在最佳点附近 ±stride 做 1px 精修。

    `box_in_ref`：ref 侧的搜索原点（真值框）。给了它就等于"拿当前渲染的这块
    去 REF 的真值位置找同款内容"——位置漂移被彻底排除，只剩内容差异。
    """
    if ref is None or cur is None:
        return 255.0
    x, y, w, h = (int(v) for v in box)
    ch, cw = cur.shape[:2]
    if w < 4 or h < 4 or x < 0 or y < 0 or x + w > cw or y + h > ch:
        return 255.0
    target = cur[y : y + h, x : x + w]
    ox, oy = (int(box_in_ref[0]), int(box_in_ref[1])) if box_in_ref else (x, y)
    rh, rw = ref.shape[:2]
    best = 255.0
    best_at = (0, 0)
    steps = list(range(-tolerance, tolerance + 1, max(1, stride)))
    for dy in steps:
        for dx in steps:
            sx, sy = ox + dx, oy + dy
            if sx < 0 or sy < 0 or sx + w > rw or sy + h > rh:
                continue
            value = _mean_abs_diff(ref[sy : sy + h, sx : sx + w], target)
            if value < best:
                best, best_at = value, (dx, dy)
    # 精修：粗搜最优点附近逐像素走一遍，避免步长正好跨过真正的最小值。
    # 窗口必须**夹回 tolerance**，否则精修会悄悄把容忍度撑大（tolerance=4 时
    # 精修能走到 ±12，参数就形同虚设，单测正是这么抓到的）。
    bx, by = best_at
    for dy in range(max(-tolerance, by - stride), min(tolerance, by + stride) + 1):
        for dx in range(max(-tolerance, bx - stride), min(tolerance, bx + stride) + 1):
            sx, sy = ox + dx, oy + dy
            if sx < 0 or sy < 0 or sx + w > rw or sy + h > rh:
                continue
            value = _mean_abs_diff(ref[sy : sy + h, sx : sx + w], target)
            if value < best:
                best = value
    return round(float(best), 2)


def asset_content_mismatches(
    gate: dict,
    ref_img,
    cur_img,
    canvas: tuple[int, int],
    *,
    config: RecropConfig | None = None,
) -> list[dict]:
    """`asset-content` 传感器：找出"PNG 内容本身和原图对不上"的资产。

    这是给重裁工具配的眼睛。没有它，模型只能看到"这块看起来不对"，然后把
    内容错归因成位置错、去改 `<img>` 尺寸——p5 的 `brand_logo` 连跑 4 次都没被重裁。

    判据只有一条，且全部参数走 `RecropConfig`：在渲染框附近
    `±content_shift_tolerance_px` 的网格里找**最小**局部均差，仍大于
    `content_mismatch_min_diff` 的就是内容错（挪几像素也对不上）。
    """
    cfg = config or RecropConfig()
    targets = {
        str(item.get("src") or ""): item.get("target")
        for item in (
            (gate.get("crop_issues") or {}).get("items") or []
        ) + ((gate.get("media_issues") or {}).get("items") or [])
        if isinstance(item, dict)
    }
    rows: list[dict] = []
    for item in gate.get("asset_boxes") or []:
        if not isinstance(item, dict):
            continue
        src = str(item.get("src") or "")
        box = item.get("box")
        if not (src and isinstance(box, list) and len(box) == 4):
            continue
        orig = item.get("target") or targets.get(src)
        if isinstance(orig, list) and len(orig) == 4:
            # **有真值框**：直接比"当前渲染出来的这块"与"REF 在真值框处的那块"。
            # 这样比的是**内容**而不是位置——图贴对了、位置挪了几十像素也照样对得上，
            # 正好避开"合法重排被判成内容错"的误报（t3 的 crop_1 就是这么误报的）。
            # 先过尺寸守卫：尺寸差太多说明是被缩放，不是内容换人。
            if not _sizes_comparable(box, orig, float(cfg.content_size_tolerance_ratio)):
                continue
            visible = _visible_box([int(v) for v in box], cur_img.shape)
            if visible is None:
                continue
            diff = _shifted_min_diff(
                ref_img,
                cur_img,
                visible,
                tolerance=int(cfg.content_shift_tolerance_px),
                box_in_ref=[int(v) for v in orig][:4],
            )
            limit = float(cfg.content_mismatch_min_diff)
        else:
            # **无真值框**（logo 这类）：只能在同坐标附近找最小差，
            # 判定要更保守——容忍度加倍、门槛抬高，避免尺寸差异被判成内容错。
            visible = _visible_box([int(v) for v in box], cur_img.shape)
            if visible is None:
                continue
            diff = _shifted_min_diff(
                ref_img,
                cur_img,
                visible,
                tolerance=int(cfg.content_shift_tolerance_px) * 2,
            )
            limit = float(cfg.content_mismatch_wildcard_min_diff)
        if diff <= limit:
            continue
        union = [int(v) for v in box]
        if isinstance(orig, list) and len(orig) == 4:
            union = [
                min(box[0], orig[0]),
                min(box[1], orig[1]),
                max(box[0] + box[2], orig[0] + orig[2]) - min(box[0], orig[0]),
                max(box[1] + box[3], orig[1] + orig[3]) - min(box[1], orig[1]),
            ]
        pad = 28  # 外扩一点，模型照着切图上的 100px 网格才数得清坐标
        roi = _expand(union, pad, canvas)
        rows.append(
            {
                "reason": "asset-content",
                "box": roi,
                "score": float(cfg.content_roi_score),
                "src": src,
                "render_box": [int(v) for v in box],
                "orig_box": [int(v) for v in orig] if isinstance(orig, list) and len(orig) == 4 else None,
                "content_diff": diff,
            }
        )
    rows.sort(key=lambda row: -float(row.get("content_diff") or 0))
    return rows[: max(1, int(cfg.content_max_rois))]


def build_focus_pack(
    ref_path: Path,
    render_path: Path,
    canvas: tuple[int, int],
    gate: dict,
    out_dir: Path,
    *,
    round_index: int,
    deprioritise: set[str] | None = None,
    recrop: RecropConfig | None = None,
    profile=None,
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
    # 假图标：DOM 候选 → 原图逐块复核 → 高优先级故障区（950）。复核放在这里是因为
    # 只有这一层同时握着 ref 与当前渲染图；`gate` 里带的是未定性的原始候选。
    placeholder = placeholder_stats(gate, ref_path, render_path)
    fixed_all = [
        {**item, "score": float(item.get("score") or 0)}
        for item in (
            gate_rois(gate, canvas)
            + placeholder_rois(placeholder["items"], canvas)
            + asset_content_mismatches(
                gate,
                imread_cached(ref_path),
                imread_cached(render_path),
                canvas,
                config=recrop,
            )
            + media_rois((gate.get("media_issues") or {}).get("items") or [], canvas)
            + media_rois(
                (gate.get("crop_issues") or {}).get("items") or [],
                canvas,
                score=CROP_ROI_SCORE,
            )
            + drift_rois(gate.get("anchors") or {}, canvas)
        )
    ]
    # 按分数定序：asset-reuse(1000) → placeholder-icon(950) → label-overlap(900) → ...
    fixed_all.sort(key=lambda item: -float(item.get("score") or 0))
    # 只让位**门禁类**：像素热点区不受影响（那是"看起来差"的地方，永远值得看）
    fixed = [item for item in fixed_all if roi_category(item.get("reason")) not in cooldown]
    cooled = [
        {"reason": item["reason"], "box": item["box"]}
        for item in fixed_all
        if roi_category(item.get("reason")) in cooldown
    ]
    for item in fixed:
        if item.get("reason") in {"layout-drift", "asset-content"} or str(
            item.get("reason") or ""
        ).startswith(("media-", "crop-")):
            item["ref_bg"] = _median_hex(ref_path, item["box"])
            item["now_bg"] = _median_hex(render_path, item["box"])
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
                # `asset-content` 专属：必须把资产路径与两个框带到提示词里，
                # 否则模型只知道"这块不对"，改的还是 HTML 尺寸
                **{
                    key: item.get(key)
                    for key in ("src", "render_box", "orig_box", "content_diff")
                    if item.get(key) is not None
                },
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
        "placeholder": placeholder,
        "media": gate.get("media_issues") or {"count": 0, "kinds": {}, "items": []},
        "crop": gate.get("crop_issues") or {"count": 0, "kinds": {}, "items": []},
        "anchors": gate.get("anchors") or {},
        "overview": str(overview) if overview else None,
        "seconds": round(time.time() - started, 2),
    }


def _roi_mean_diff(ref_path: Path, render_path: Path, box: list[int]) -> float:
    import cv2

    ref = imread_cached(ref_path)
    cur = imread_cached(render_path)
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
    *,
    profile=None,
) -> dict:
    """量"这一轮补丁在被展示的 ROI 里到底改好了多少"。

    ROI 的 `mean_diff` 是**打补丁之前**那张渲染图上量的；这里在新渲染图上重量一次，
    差值就是局部收益。大画布上修一枚 24px 图标，全局 within30 只动 0.00x，
    只有按 ROI 看才知道模型真的改对了。
    """
    knobs = _loop_knobs(profile)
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
        if gain >= knobs.roi_accept_diff_gain:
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
        if op not in {"replace_html", "replace_css", "append_css"} | RECROP_OPS:
            cleaned.append({"op": op or "?", "_invalid": "unsupported-op"})
            continue
        entry = {"op": op}
        if op == "append_css":
            entry["css"] = str(item.get("css") or "")
        elif op == "re_crop_asset":
            entry["asset"] = str(item.get("asset") or "")
            entry["box"] = item.get("box")
        elif op == "crop_from_ref":
            entry["name"] = str(item.get("name") or "")
            entry["box"] = item.get("box")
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


#: 空输出时的补救提示。模型偶发只回一个空字符串/空白，追加一句"只要 JSON"就能救回来。
_EMPTY_OUTPUT_NUDGE = (
    "上一轮你返回了空内容（0 条 patch）。请**只**输出一个 JSON 对象："
    '{"diagnosis": [...], "patches": [...]}，不要解释、不要省略。'
    "至少给 1 条能逐字命中源码的 patch；如果确实没有可改之处，"
    '输出 {"diagnosis": [], "patches": []}。'
)


def is_empty_output(raw: str, ops: list[dict], parse_error: str) -> bool:
    """是不是"模型什么都没说"（而不是"说了但说错了"）。

    `parse_error == "json-invalid"` / `find-0` 属于**有效但错误的输出**，那要计入
    patience；空字符串是接口抽风，重试一次比早停划算。
    """
    if not str(raw or "").strip():
        return True
    return parse_error == "empty-output" and not ops


def merge_usage(first: dict | None, second: dict | None) -> dict:
    """两次调用的 token 记账合并（重试也要算钱）。"""
    merged = dict(first or {})
    for key, value in (second or {}).items():
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            base = merged.get(key)
            merged[key] = (base if isinstance(base, (int, float)) else 0) + value
        elif key not in merged:
            merged[key] = value
    return merged


def _count_occurrences(haystack: str, needle: str) -> int:
    if not needle:
        return 0
    return haystack.count(needle)


# ── 组件 2b：原图重裁（v2.3.0） ─────────────────────────────────────────────
#
# 上游 CV 切图是**一次性**的：切偏了（Logo 只剩半条、图标粘到邻图、刻度被切掉）
# 闭环保姆级修不了——它能改 HTML/CSS，却动不了 PNG 本身。于是模型只能干看着一张
# 错图反复贴，或者干脆改画成色块（更糟）。
#
# 两个确定性工具把"重裁"变成一次可验证的手术：
#   re_crop_asset  用原图坐标覆盖**已有**切片；
#   crop_from_ref  从原图新裁一块上游漏掉的素材。
#
# 红线：只重裁，不改上游 CV 的任何阈值/分段/常数；`_pick_best` 的惩罚权重也不动。


@dataclass(frozen=True)
class RecropConfig:
    """原图重裁的可调边界（唯一来源，不散落魔数）。

    下一版 `v2.4.0` 会把它并入全局 `TuningProfile`，所以这里刻意做成
    「纯数据 + 默认值 + 可外部注入」的形态，任何调用方都能整体替换一份。
    """

    #: 任一边小于它就算退化切片（图标最小实用尺寸；再小在 2544 宽的画布上看不出内容）。
    min_side_px: int = 16
    #: 宽**且**高都超过画布的该比例 → 判定为"贴整屏截图"作弊，直接拒。
    max_canvas_ratio: float = 0.95
    #: 单轮最多执行几条重裁（一轮里连改两张图已经够多了，再多就是重画）。
    max_ops_per_round: int = 2
    #: 整次闭环累计上限：防止十几轮下来把 assets 改得面目全非。
    max_total_ops: int = 6
    #: 是否允许 `crop_from_ref`（新裁素材）。只允许改已有切片时置 False。
    allow_new_crop: bool = True
    #: `asset-content` 传感器：局部最小像素差超过它 → 判定"PNG 内容本身切错了"。
    #: 口径与 `local_ref_diff` 一致（0~255 的通道均差，已扣除平移对齐）。
    content_mismatch_min_diff: float = 32.0
    #: 没有真值框的资产（logo 这类）用更严的门槛：只能在同坐标附近比，
    #: 尺寸差异本身就会抬高分，阈值低了一定误报（实测 erp/t2 的 logo 在 33~36）。
    content_mismatch_wildcard_min_diff: float = 90.0
    #: 真值框分支的尺寸守卫：当前渲染尺寸与真值尺寸差超过这个比例就跳过判定
    #: —— 那是"缩放"，不是"内容错"，比像素没有意义（p5 的 media 宽 462 vs 357）。
    content_size_tolerance_ratio: float = 0.25
    #: 平移容忍：CSS 挪了几像素不算内容错，只在这个半径内找最小差（粗网格步长 8）。
    content_shift_tolerance_px: int = 16
    #: `asset-content` ROI 的优先级分值：要稳稳压过像素热点、挤进 top-5，
    #: 又不能高过假图标（950），否则会把真正的画错区挤掉。
    content_roi_score: float = 930.0
    #: 单轮最多报几个 `asset-content` ROI（再多会把 5 个坑位占满）。
    content_max_rois: int = 3

    @classmethod
    def from_mapping(cls, data: dict | None) -> "RecropConfig":
        """从配置字典构造；未知键忽略，缺省用默认值（版本升级时的前向兼容）。"""
        if not isinstance(data, dict):
            return cls()
        allowed = {field: data[field] for field in cls.__dataclass_fields__ if field in data}
        return cls(**allowed)

    def clamped_box(self, box, canvas: tuple[int, int]) -> list[int] | None:
        """把 `[x, y, w, h]` 钳进画布；非 4 整数返回 None。

        钳位按**边**做（左/上/右/下各自裁），不是"把原点挪进画布再把宽高照抄"——
        后者会让越界框悄悄变大，切出比模型要求更大的区域。
        """
        if not (isinstance(box, (list, tuple)) and len(box) == 4):
            return None
        try:
            x, y, w, h = (int(round(float(v))) for v in box)
        except (TypeError, ValueError):
            return None
        width, height = int(canvas[0]), int(canvas[1])
        left = max(0, min(x, width))
        top = max(0, min(y, height))
        right = max(0, min(x + w, width))
        bottom = max(0, min(y + h, height))
        if right - left <= 0 or bottom - top <= 0:
            return None
        return [left, top, right - left, bottom - top]

    def rejects(self, box: list[int], canvas: tuple[int, int]) -> str | None:
        """几何硬阀：返回拒收原因，通过返回 None。"""
        if min(box[2], box[3]) < int(self.min_side_px):
            return "too-small"
        width, height = int(canvas[0]), int(canvas[1])
        if (
            box[2] >= width * float(self.max_canvas_ratio)
            and box[3] >= height * float(self.max_canvas_ratio)
        ):
            return "canvas-screenshot"
        return None


#: `re_crop_asset` 只允许覆盖当前任务 `assets/` 下的 png：单段、无 `..`、无绝对路径。
_ASSET_PATH_RE = re.compile(r"^assets/[A-Za-z0-9][A-Za-z0-9._-]{0,63}\.png$")
#: `crop_from_ref` 的 `name` 白名单：落盘为 `assets/loop_<name>.png`，防路径穿越。
_NEW_CROP_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,31}$")
RECROP_OPS = frozenset({"re_crop_asset", "crop_from_ref"})


def _safe_asset_name(asset: object, assets_dir: Path) -> str | None:
    """`assets/xxx.png` → `xxx.png`；不合法或文件不存在返回 None。"""
    path = str(asset or "").strip().replace("\\", "/")
    if "/./" in path or ".." in path:
        return None
    if not _ASSET_PATH_RE.match(path):
        return None
    name = path.split("/", 1)[1]
    if not (Path(assets_dir) / name).is_file():
        return None
    return name


def plan_recrop_ops(
    ops: list[dict],
    *,
    canvas: tuple[int, int],
    assets_dir: Path,
    config: RecropConfig | None = None,
    remaining_total: int | None = None,
) -> dict:
    """把 recrop 指令校验成**可执行动作表**（不落盘）。

    返回 `{"actions": [...], "rejected": [...], "used": n}`：
    - `actions`：`{op, target, box, prev_box, applied: False}`，`target` 是纯文件名；
    - `rejected`：`{index, op, reason, ...}`，与 HTML patch 的拒收同形。

    所有拒绝理由都是确定性的，不看页面语义：路径不合法 / 文件不存在 / 坐标非法 /
    退化过小 / 整屏作弊 / 单轮或累计配额。
    """
    cfg = config or RecropConfig()
    assets_dir = Path(assets_dir)
    budget = int(cfg.max_ops_per_round if remaining_total is None else remaining_total)
    budget = min(budget, int(cfg.max_ops_per_round))
    actions: list[dict] = []
    rejected: list[dict] = []
    for index, item in enumerate(ops or []):
        op = str(item.get("op") or "").strip().lower()
        if op not in RECROP_OPS:
            continue
        base = {"index": index, "op": op}
        if len(actions) >= budget:
            rejected.append({**base, "reason": "quota"})
            continue
        box = cfg.clamped_box(item.get("box"), canvas)
        if box is None:
            rejected.append({**base, "reason": "bad-box"})
            continue
        reason = cfg.rejects(box, canvas)
        if reason:
            rejected.append({**base, "reason": reason, "box": box})
            continue
        if op == "re_crop_asset":
            name = _safe_asset_name(item.get("asset"), assets_dir)
            if name is None:
                rejected.append(
                    {**base, "reason": "asset-not-allowed", "asset": str(item.get("asset") or "")[:64]}
                )
                continue
            actions.append(
                {"op": op, "target": name, "box": box, "prev_box": None, "applied": False}
            )
            continue
        # crop_from_ref
        if not cfg.allow_new_crop:
            rejected.append({**base, "reason": "new-crop-disabled"})
            continue
        raw_name = str(item.get("name") or "").strip()
        if not _NEW_CROP_NAME_RE.match(raw_name):
            rejected.append({**base, "reason": "bad-name", "name": raw_name[:40]})
            continue
        target = "loop_%s.png" % raw_name
        if (assets_dir / target).exists():
            rejected.append({**base, "reason": "name-taken", "target": target})
            continue
        actions.append(
            {"op": op, "target": target, "box": box, "prev_box": None, "applied": False}
        )
    return {"actions": actions, "rejected": rejected, "used": len(actions)}


def apply_recrop_actions(
    actions: list[dict],
    *,
    ref_img,
    assets_dir: Path,
    canvas: tuple[int, int],
) -> list[dict]:
    """按动作表从原图裁剪并写盘（`assets_dir` 可以是最进沙箱）。

    返回与 `actions` 同序的结果行：`{op, target, box, prev_box, applied, bytes, sha256}`。
    `prev_box` 由调用方在写盘前补（这里只管切片本身）。
    """
    assets_dir = Path(assets_dir)
    assets_dir.mkdir(parents=True, exist_ok=True)
    results: list[dict] = []
    for action in actions:
        x, y, w, h = action["box"]
        row = {
            "op": action["op"],
            "target": action["target"],
            "box": list(action["box"]),
            "prev_box": action.get("prev_box"),
            "applied": False,
        }
        try:
            crop = ref_img[int(y) : int(y) + int(h), int(x) : int(x) + int(w)]
            if crop is None or crop.size == 0:
                row["reason"] = "empty-crop"
                results.append(row)
                continue
            target = assets_dir / action["target"]
            imwrite_unicode(target, crop)
            payload = target.read_bytes()
            row.update(
                {
                    "applied": True,
                    "bytes": len(payload),
                    "sha256": hashlib.sha256(payload).hexdigest(),
                }
            )
        except Exception as exc:  # noqa: BLE001 - 单条裁图失败不该炸整轮
            row["reason"] = "%s: %s" % (type(exc).__name__, str(exc)[:80])
        results.append(row)
    return results


def recrop_pack(pack: dict, results: list[dict]) -> dict:
    """把重裁结果写进 pack 的资产真值框，供后续轮次的 `media-drift / crop-drift` 校验。

    三处必须同步，否则下一轮会拿旧框判"漂移"从而误报：
    - `assets[i].box`（crop-drift 的目标来源）；
    - `meta.image_asset_boxes`（按 assets 顺序对齐的裸框列表）；
    - `meta.media_assets[i].box`（media-drift 的目标来源）。
    """
    updated = json.loads(json.dumps(pack))
    assets = updated.get("assets") or []
    meta = updated.setdefault("meta", {})
    boxes = meta.get("image_asset_boxes") or []
    media = meta.get("media_assets") or []
    for row in results:
        if not row.get("applied"):
            continue
        path = "assets/%s" % row["target"]
        box = list(row["box"])
        hit = False
        for index, asset in enumerate(assets):
            if str(asset.get("path") or "") != path:
                continue
            asset["box"] = box
            if index < len(boxes):
                boxes[index] = box
            hit = True
            break
        for item in media:
            if str(item.get("path") or "") == path:
                item["box"] = box
        if not hit:
            # 新裁素材：补进资产清单，后续轮次才能对它做 crop-drift 校验
            assets.append({"path": path, "kind": "loop-asset", "box": box})
            boxes.append(box)
    return updated


def _sandbox_dir(out_dir: Path, index: int, tag: str) -> Path:
    return Path(out_dir) / ("_sandbox_r%d_%s" % (index, tag))


def prepare_sandbox(out_dir: Path, index: int, tag: str) -> Path:
    """为含重裁的候选建独立资产沙箱（HTML/pack/ocr 都拷进去）。

    双路并发时两个候选会各写各的 `assets/`：原地覆写同一个目录会产生写竞争，
    渲染出来的图可能一半是旧字节一半是新字节，分数不可复现。
    """
    out_dir = Path(out_dir)
    sandbox = _sandbox_dir(out_dir, index, tag)
    # 不复用前一次同名沙箱就**整目录删除**：宿主对"单轮批量删除 >50 个文件"有安全
    # 确认闸（v2.8.0 阶段 B 在 p5 第 2 轮踩到，进程被直接截断）。同一 (轮, tag) 的
    # 沙箱本来就该是全新的，直接覆盖拷贝即可（`dirs_exist_ok=True`），旧文件会被
    # 同名覆盖，不产生删除动作。
    sandbox.mkdir(parents=True, exist_ok=True)
    src_assets = out_dir / "assets"
    if src_assets.is_dir():
        shutil.copytree(src_assets, sandbox / "assets", dirs_exist_ok=True)
    for name in ("grounding_pack.json", "ocr_truth.json"):
        src = out_dir / name
        if src.is_file():
            (sandbox / name).write_bytes(src.read_bytes())
    return sandbox


def commit_sandbox_assets(sandbox: Path, out_dir: Path, targets: list[str]) -> list[str]:
    """把胜出候选的资产变更**原子**写回主目录（临时文件 + `os.replace`）。

    只提交本轮真正改过的文件：沙箱里为渲染完整而拷贝的其他资产不动，
    `loop_*.png` 孤儿（候选没被采纳的）也不会被带回来。
    """
    sandbox_assets = Path(sandbox) / "assets"
    out_assets = Path(out_dir) / "assets"
    out_assets.mkdir(parents=True, exist_ok=True)
    committed: list[str] = []
    for name in targets:
        src = sandbox_assets / name
        if not src.is_file():
            continue
        dst = out_assets / name
        tmp = dst.with_name(dst.name + ".loop-tmp")
        tmp.write_bytes(src.read_bytes())
        os.replace(tmp, dst)
        committed.append(name)
    return committed


def drop_sandbox(sandbox: Path | None) -> None:
    """回滚：把沙箱归档到 `_dropped/`（改名，不真删）。主目录从未被写过，PNG 字节天然 100% 还原。

    宿主对"单轮批量删除 >50 个文件"有安全确认闸（v2.8.0 阶段 B 在 p5 踩到直接截断
    进程）：大沙箱直接 rmtree 会把整页判失败。归档改名零删除、语义等价——沙箱只是
    垃圾，`output/` 已 gitignore。
    """
    if sandbox is None:
        return
    # 不真删：改名归档到 `_dropped/`（`os.rename` 零删除、零开销），宿主批量删除闸
    # 永远不会因为沙箱回收打断整页。`output/` 已 gitignore，归档目录不进库。
    src = Path(sandbox)
    if not src.exists():
        return
    archive = src.parent / "_dropped"
    try:
        archive.mkdir(exist_ok=True)
        target = archive / ("%s_%d" % (src.name, int(time.time() * 1000) % 100000))
        os.replace(src, target)
    except OSError:
        pass  # 归档失败就留在原地：只是垃圾，不影响任何结果


def _patch_result(html_text: str, ops: list[dict]) -> dict:
    """一份候选的 patch 结果账——**恒带 `html` 键**。

    纯重裁候选（只有 recrop、没有 HTML 手术）的 `ops` 为空，旧代码返回的 dict 少了
    `html`，而双路择优与后续分支都读 `applied["html"]`：v2.8.0 阶段 B 在 p5 第 4 轮
    踩到 `KeyError: 'html'`，整页被截断（被否掉的还是一个成功的重裁候选）。
    """
    if ops:
        return apply_patches(html_text, ops)
    return {"html": html_text, "applied": [], "rejected": [], "unit_fixes": 0}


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
- 图标修复的**第一优先是嵌回现成的真实切片**：`assets/crop_*.png` / `assets/media_*.png`
  里已经有原图 1:1 像素，能用就必须用 `<img src="assets/crop_N.png" width=… height=…>`
  贴回原位（按记录里的尺寸，不拉伸）。
- 只有**切片没覆盖到**、且图标是单色描边/几何形时，才用 inline `<svg>`（必须带
  `viewBox`、`width`、`height`，描边图加 `fill="none" stroke="currentColor"`）。
- 把图标塞进 flex 菜单行/行内布局时，inline `<svg>` **必须显式写 `flex-shrink:0`**
  （`style="flex-shrink:0"` 或等价 CSS），同级文字标签必须保持 `white-space:nowrap`。
  少这一条会把 `生产基础资料` 这类四字菜单挤成两行，行高翻倍，比空方框更伤。
- **严禁**用纯色/渐变圆角 `<div>`/`<i>`（如 `<i style="background:#28c848"></i>`）冒充图标：
  那在 Figma 里就是一块实心方块，像素分可能不降，但肉眼一眼假，本轮会按"弃用素材"扣分。
  空方框 `□`、纯色占位块、被重复贴了多次的小 `<img>` 都属于必须修的一类。
- **假图标**（空方框 `□`、纯色方块、彩色方块里塞一个汉字/字母、`▣ ○ ●` 这类占位字形）
  必须按原图换成真实切片或
  形态与颜色贴合的 inline `<svg>`。但**真正的复选框一个都不许动**——邮件列表勾选列在原图里
  本来就是空框，把空框换成 svg 对勾会让"已读/未读"语义整个反掉。
- 同一个 `assets/…` 图片路径全页只许用一次。
- **切片内容错了 ≠ 摆错位置**，两类修法完全不同：
  - 位置/尺寸不对（内容是对的）→ 调 `<img>` 的 width/height 或外层布局；
  - 内容本身不对（`kind=logo` 的素材显示成公告条/广告，或某张切片在原图同一位置
    明显是别的东西）→ 必须 `re_crop_asset` 按参考图里的真实矩形重裁。
    **只改尺寸永远不会让内容变对**，这是本版新增工具存在的唯一理由。
- `media_issues` 里的每一张 `media_*.png` 都要回到"原图目标框"的位置与尺寸，
  **每张全页只许出现一次**，也不许压住任何文字；宁可缩小几个像素，也不要贴第二份。
- 图表切片**只能回到它所属的那张卡片**（A 卡的图贴到 B 卡＝序列对不上，比缺图更糟）；
  切片自带坐标刻度/数字时，**不要**再在上面叠一层 HTML 刻度文字。
- `kind:"media"` 的素材（图表曲线 / 二维码 / 手机样机 / 照片）是**只能 1:1 嵌原图**的切片：
  已经在 `<img src="assets/media_…">` 里就不要再动它，**严禁**把它换成手绘 SVG/色块；
  反过来，图表的卡片边框、标题、坐标轴文字必须留在 HTML 里，不要为了"更像"把整块换成图。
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
    {{"op": "append_css", "css": ".badge{{box-shadow:inset 0 0 0 2px #fff}}"}},
    {{"op": "re_crop_asset", "asset": "assets/brand_logo.png", "box": [22, 99, 130, 60]}},
    {{"op": "crop_from_ref", "name": "temu_logo", "box": [22, 99, 130, 60]}}
  ]
}}
```

## 原图重裁工具（只有当切片**本身**是错的才用）
对照切图带 **100px 网格与边缘坐标**，可以直接读出原图里那块内容的 `[x, y, w, h]`。
若你发现某张 `<img>` 的内容**本身切错了**，用下面两个指令重裁，比改 CSS 有用得多：

- `{{"op": "re_crop_asset", "asset": "assets/<已有文件名>.png", "box": [x, y, w, h]}}`
  用**原图坐标**重新裁剪并覆盖这张已有切片。典型场景：Logo 只切到半条 / 图标粘到了
  旁边卡片 / 切片把刻度或文字切掉了一截 / 切进来的是一条纯色边。
- `{{"op": "crop_from_ref", "name": "<英文短名>", "box": [x, y, w, h]}}`
  从原图**新裁**一块上游漏掉的素材，落盘为 `assets/loop_<短名>.png`；同一轮里
  可以用 `replace_html` 把它贴进去：`<img src="assets/loop_<短名>.png" width=… height=…>`。

**什么时候才用**：只在这张图的内容确实错了、而页面上又必须显示这块真实像素时。
**什么时候不许用**：
- 不许拿裁图替代可编辑的 HTML 文本 / 表格 / 纯 CSS 按钮——那本来就该用代码画；
- 不许为了"更像"把一整块版面裁成大图贴上去（会按整屏截图拒收）；
- 单轮最多 2 条、全局最多 6 条，超出的会被直接拒收；
- `[x, y, w, h]` 是**原图绝对像素**，任一边小于 16px 会被判退化拒收。
{profile_clauses}
- 覆盖已有切片后，**同一轮不要再写 `<img>` 的 width/height 去改它的显示尺寸**：
  切片已经是 1:1 像素，按原尺寸贴回原位即可。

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


def asset_inventory_lines(pack: dict, limit: int = 14) -> list[str]:
    """素材清单：文件名 + 类型 + 原图真值框 + 声明尺寸。

    模型能看见 `<img src="assets/…">`，但看不见"这张图**应该**来自原图哪一块"。
    p5 活靶实测：模型诊断出了「品牌位不是 TEMU logo」，却因为不知道
    `brand_logo.png` 该对应原图哪个矩形，只能去改 HTML 尺寸——素材本身仍是错的。
    """
    rows: list[str] = []
    for asset in pack.get("assets") or []:
        if not isinstance(asset, dict):
            continue
        path = str(asset.get("path") or "")
        if not path.startswith("assets/"):
            continue
        kind = str(asset.get("kind") or "asset")
        if kind == "media":
            continue  # media 有自己的 media_issues 段，别在这里重复
        box = asset.get("box")
        size = "%d×%d" % (int(asset.get("width") or 0), int(asset.get("height") or 0))
        where = (
            "原图框=(%d,%d,%d,%d)" % tuple(int(v) for v in box)
            if isinstance(box, list) and len(box) == 4
            else "原图框未知（看参考图定位）"
        )
        rows.append("- `%s`  kind=%s  %s  %s" % (path, kind, size, where))
        if len(rows) >= limit:
            break
    return rows


def build_loop_messages(
    *,
    round_index: int,
    pack: dict,
    focus: dict,
    best: dict,
    history: list[dict],
    profile=None,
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

    # 假图标：只报**原图复核后确认**的（真复选框已经被 filter 放行，不进这里）
    placeholder = focus.get("placeholder") or {}
    ph_items = [item for item in (placeholder.get("items") or []) if isinstance(item, dict)]
    if ph_items:
        gate_lines.append(
            "placeholder_icons=%d（DOM 候选 %d，原图复核剔除真复选框 %d）"
            % (
                len(ph_items),
                int(placeholder.get("raw") or 0),
                int(placeholder.get("ignored") or 0),
            )
        )

    # 锚点几何：给 px 偏移与出画布明细，让模型按具体位移改 CSS
    anchors = focus.get("anchors") or {}
    if anchors.get("worst"):
        gate_lines.append(
            "anchor: match=%.3f median=%.1fpx p90=%.1fpx offscreen=%d"
            % (
                float(anchors.get("anchor_match_rate") or 0),
                float(anchors.get("median_err_px") or 0),
                float(anchors.get("p90_err_px") or 0),
                int(anchors.get("offscreen_anchors") or 0),
            )
        )
        for item in (anchors.get("worst") or [])[:4]:
            gate_lines.append(
                "  drift %s ref=%s now=%s dx=%+d dy=%+d%s"
                % (
                    item.get("text"),
                    item.get("ref_box"),
                    item.get("now_box"),
                    int(item.get("dx") or 0),
                    int(item.get("dy") or 0),
                    "（出画布）" if item.get("offscreen") else "",
                )
            )
    for item in (focus.get("rois") or [])[:5]:
        if item.get("ref_bg") or item.get("now_bg"):
            gate_lines.append(
                "  bg %s: REF=%s NOW=%s" % (item.get("reason"), item.get("ref_bg"), item.get("now_bg"))
            )

    # 布局漂移：明确告诉模型"这不是让你重画，是调间距/行高"。锚点明细里已经给了
    # dx/dy，切图上还有 100px 网格，两条信息对得上就能直接改布局。
    drift_rois = [
        item for item in (focus.get("rois") or []) if "layout-drift" in str(item.get("reason") or "")
    ]
    if drift_rois:
        gate_lines.append(
            "layout_drift=%d 块（文字块坐标与原图差 >25px）：看 ROI %s 的左右对照，"
            "按上面的 anchor 明细调行高/间距/padding 让文字回到原位置，**不要重画整块**"
            % (len(drift_rois), ", ".join("#%d" % item["index"] for item in drift_rois))
        )
        # 大范围纵向漂移：只给"整块下调 100px"这种结论不够，必须明确到可执行的
        # 间距动作，否则模型会去重画整段（实测重画后 w30 掉 4~6 分）。
        median_err = float((focus.get("anchors") or {}).get("median_err_px") or 0)
        if median_err > core.LAYOUT_DRIFT_MEDIAN_PX:
            dys = [
                int(item.get("dy") or 0)
                for item in ((focus.get("anchors") or {}).get("worst") or [])[:8]
                if isinstance(item, dict)
            ]
            bias = sorted(dys)[len(dys) // 2] if dys else 0
            gate_lines.append(
                "  整页系统性漂移：锚点中位误差 %.0fpx，整体偏%s约 %dpx。"
                "只改间距类属性（margin / padding / gap / row-gap / line-height）与容器高度，"
                "**不改字号、不重排结构、不重画**；改完逐块核对 anchor 明细里的 ref_box。"
                % (
                    median_err,
                    "下" if bias > 0 else ("上" if bias < 0 else "移"),
                    abs(bias),
                )
            )

    # 媒体贴错：给出"原图目标框 vs 当前错位框"，让模型按坐标归位、每张只贴一次
    media = focus.get("media") or {}
    md_items = [item for item in (media.get("items") or []) if isinstance(item, dict)]
    if md_items:
        gate_lines.append("media_issues=%d" % int(media.get("count") or len(md_items)))
        for item in md_items[:4]:
            target = item.get("target")
            gate_lines.append(
                "  %s %s：当前 %s%s"
                % (
                    item.get("kind"),
                    item.get("src"),
                    item.get("box"),
                    ("，原图目标 %s" % target) if target else "",
                )
            )

    # 切片错位：头像/点赞/插图被贴到了别的区块。坐标必须一起给——只说"放错了"
    # 模型只会再猜一次；给出"当前框 vs 原图框"它才能按数值挪回去。
    crop = focus.get("crop") or {}
    cp_items = [item for item in (crop.get("items") or []) if isinstance(item, dict)]
    if cp_items:
        gate_lines.append("crop_issues=%d" % int(crop.get("count") or len(cp_items)))
        for item in cp_items[:4]:
            target = item.get("target")
            rules = "/".join(item.get("rules") or [])
            gate_lines.append(
                "  %s %s：当前 %s%s%s"
                % (
                    item.get("kind"),
                    item.get("src"),
                    item.get("box"),
                    ("，原图目标 %s" % target) if target else "",
                    ("，%s" % rules) if rules else "",
                )
            )
        gate_lines.append(
            "  切片是整块切下来的原图像素：只按坐标归位 + 按原图尺寸显示，不要改画、不要缩放。"
        )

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
        profile_clauses=(profile.clause_block() if profile is not None else ""),
    )
    prompt += "\n\n## 当前状态\n" + "\n".join(gate_lines)
    # 素材内容失配：这一节必须与资产路径强绑定。只说"这块不对"模型会去改尺寸，
    # 说"assets/brand_logo.png 的像素本身与 REF 不符，改尺寸没用"它才会重裁。
    content_rois = [
        roi for roi in rois if str(roi.get("reason") or "") == "asset-content"
    ]
    content_block = ""
    if content_rois:
        lines = []
        for roi in content_rois[:4]:
            orig = roi.get("orig_box")
            lines.append(
                "- ROI #%d  `%s`  REF 里这块的内容与你现在的图**根本对不上**"
                "（最小局部差 %.1f/255，已扣掉 ±16px 平移）"
                % (roi["index"], roi.get("src"), float(roi.get("content_diff") or 0))
            )
            lines.append(
                "    当前渲染框=%s  原图真值框=%s"
                % (roi.get("render_box") or roi.get("box"), orig if orig else "未知（按参考图定位）")
            )
        content_block = (
            "\n\n## 素材内容失配（必须重裁，改尺寸/定位无效）\n"
            + "\n".join(lines)
            + "\n这些 `<img>` 引用的 PNG **本身就是错的**：改 `width/height`、改 flex、"
            "换位置都不会让图像内容变对。正确动作是 `re_crop_asset`："
            '`{{"op":"re_crop_asset","asset":"<上面的路径>","box":[x,y,w,h]}}`，'
            "`box` 用切图上 100px 网格读出的 REF 坐标（有真值框就照抄真值框）。"
            "重裁后如显示尺寸也不对，同一轮再用 `replace_html` 把 `<img>` 的宽高改回原尺寸。"
        )

    prompt += content_block
    prompt += "\n\n## 本轮焦点区（共 %d 块）\n" % len(rois) + ("\n".join(roi_lines) or "- 无")
    icon_assets = [
        item
        for item in (pack.get("assets") or [])
        # logo 也要在这里露面：p5 的 `brand_logo.png` 切成了黑色公告条，
        # 不给它一行清单，模型只会去改 `<img>` 的宽度，不会想到重裁素材。
        if str(item.get("kind") or "") in ("icon", "illustration", "logo")
        and item.get("path")
    ]
    if icon_assets:
        # 当前渲染框：判断"这张图摆错地方/被拉成整屏"的唯一硬依据
        rendered_boxes = {
            str(row.get("src") or ""): row.get("box")
            for row in ((best.get("structure") or {}).get("crop_images") or [])
            if isinstance(row, dict)
        }
        icon_lines = []
        for item in icon_assets[:12]:
            box = item.get("box") or []
            where = (
                "  box=(%d,%d)" % (int(box[0]), int(box[1]))
                if isinstance(box, list) and len(box) == 4
                else "  " + str(item.get("placement") or "")
            )
            rendered = rendered_boxes.get(str(item.get("path") or ""))
            if isinstance(rendered, list) and len(rendered) == 4:
                where += "  当前渲染框=(%d,%d,%d,%d)" % tuple(int(v) for v in rendered)
            if item.get("baked_badges"):
                where += "  badge=%s(切片自带，勿重画)" % "/".join(item["baked_badges"])
            icon_lines.append(
                "- `%s`  %d×%d%s"
                % (
                    item["path"],
                    int(item.get("width") or 0),
                    int(item.get("height") or 0),
                    where,
                )
            )
        prompt += (
            "\n\n## 可用的图标切片（原图 1:1 切出来的真像素；`badge=热门` 表示这枚角标"
            "已经长在图里，不要再写角标文字）\n"
            + "\n".join(icon_lines)
            + "\n修复图标时**先用这些 `<img>`**，不要重画；`src` 写全 `assets/…` 路径，"
            "尺寸按上面的宽高。"
            "\n**如果某张切片的内容本身就是错的**（logo 切成了公告条、图标切到了邻图、"
            "刻度被切掉），先 `re_crop_asset` 按上面给的原图框重裁，再去调 `<img>` 尺寸；"
            "只改尺寸不会让内容变对。"
        )

    if ph_items:
        ph_lines = []
        for item in ph_items[:6]:
            box = item.get("box") or [0, 0, 0, 0]
            sample = str(item.get("text") or "").strip()
            ph_lines.append(
                "- (%d,%d) %dx%d  kind=%s%s  ref_diff=%.1f"
                % (
                    int(box[0]),
                    int(box[1]),
                    int(box[2]),
                    int(box[3]),
                    item.get("kind") or "?",
                    ("  text=%s" % sample) if sample else "",
                    float(item.get("ref_diff") or 0),
                )
            )
        prompt += (
            "\n\n## 已确认的假图标（共 %d 处，必须换真）\n" % len(ph_items)
            + "\n".join(ph_lines)
            + "\n这些坐标在原图里是**有内容的图标**（放大镜/刷新/文件夹/彩色图形），"
            "当前渲染只画了空方框或纯色块。请对照 1:1 `REF | NOW` 切图，"
            "**优先嵌回上面列出的 `assets/crop_*.png`**，切片没覆盖的再用 "
            "inline `<svg>` 画贴合形态与颜色的简洁图形。\n"
            "**例外**：邮件列表勾选列那种原图里本来就是空框的真复选框，不要动。"
        )
        if len(ph_items) > 6:
            prompt += "\n（其余 %d 处同类，优先改切图里看得见的那几块）" % (len(ph_items) - 6)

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


def text_delta(
    best_html: str,
    cand_html: str,
    pack: dict,
    *,
    best_structure: dict | None = None,
    cand_structure: dict | None = None,
) -> dict:
    """本轮丢掉了哪些**此前已命中**的可读文案。

    为什么用"命中集合差"而不是只看覆盖率：覆盖率是分母摊薄的平均值，55 条里丢 1 条
    只掉 0.018，被 0.05 的容忍一口吞掉。这里逐条比，丢一条就是一条。

    但**集合差有盲区**：同一个词在页面别处还有副本时（`推荐` 侧栏也有、`CANN` 导航
    里也有），删掉顶栏那一份，集合差是空的。所以再叠一层 DOM 可见文本的 **Counter**
    频次比对（`fragments` 字段），掉一份也记一份。
    """
    before = text_hits(best_html, pack)
    after = text_hits(cand_html, pack)
    lost = sorted(text for text in (before - after) if readable(text))
    result = {
        "lost": lost[:8],
        "lost_count": len(lost),
        "coverage_before": core.text_coverage(best_html, pack),
        "coverage_after": core.text_coverage(cand_html, pack),
    }
    if best_structure is not None and cand_structure is not None:
        result["fragments"] = text_fragment_delta(best_structure, cand_structure)
    return result


def text_fragment_delta(best_structure: dict, cand_structure: dict) -> dict:
    """DOM 可见文本的**多重集**（Counter）零退化。

    为什么集合差不够：同一个词在页面别处还有副本时（`推荐` 侧栏也有 7 份、`CANN`
    在侧栏导航里也有），删掉一处 `text_hits` 的集合差是空的。这里按"可见叶子文本
    片段"逐条数频次，**掉一份就记一份**。
    """
    before = Counter(best_structure.get("text_fragments") or [])
    after = Counter(cand_structure.get("text_fragments") or [])
    lost: list[dict] = []
    for text, count in before.items():
        if not readable(text):
            continue
        left = after.get(text, 0)
        if left < count:
            lost.append({"text": text, "before": int(count), "after": int(left)})
    lost.sort(key=lambda item: (-(item["before"] - item["after"]), item["text"]))
    return {
        "lost": [item["text"] for item in lost[:8]],
        "lost_count": len(lost),
        "pairs": lost[:8],
    }


def text_wrap_regress(best_structure: dict, cand_structure: dict) -> dict:
    """单行文本被挤成多行 / 被父级纵向裁切 / 单行混合内容丢前缀。

    三条都是"浏览器里看得见、发射端画不出来"的隐性丢字，`scrollWidth` 都测不到：

    1. `wrapped`：同一个叶子文案在 best 是 1 行、在 cand 变成 ≥2 行（首行被按
       `lines` 出字的发射端吃掉，Gmail v1.4 的老毛病）。
    2. `clipped`：`overflow:hidden` 容器内容比盒子高（`scrollHeight > clientHeight+4`），
       子元素被父带裁掉——AtomGit 8 枚胶囊整排消失就是这么来的（`.tab` 比父带高 5px）。
    3. `mixed`：单行混合内容（`<b>安全提醒</b> + 正文`）里，直接文本那一行占盒子 ≥80%
       宽时，编译器会用"只覆盖直接文本"的 `measuredLines` 出字，前缀整段丢失。
    """
    before_lines = {
        str(row.get("t") or ""): (int(row.get("n") or 1), 1 if row.get("m") else 0)
        for row in (best_structure.get("text_lines") or [])
        if isinstance(row, dict)
    }
    wrapped: list[dict] = []
    for row in cand_structure.get("text_lines") or []:
        if not isinstance(row, dict):
            continue
        text = str(row.get("t") or "")
        now = int(row.get("n") or 1)
        was = before_lines.get(text)
        # 只有**混合内容**（直接文本 + 内联富文本）的 1→2 才是真丢字：发射端量到的
        # "一行"只覆盖直接文本，折行后前缀整段消失。叶子节点自己折行能全画出来。
        if was and was[1] and was[0] == 1 and now >= 2:
            wrapped.append({"text": text, "from": was[0], "to": now})

    best_clip = [
        item for item in (best_structure.get("clipped_text") or []) if isinstance(item, dict)
    ]
    cand_clip = [
        item for item in (cand_structure.get("clipped_text") or []) if isinstance(item, dict)
    ]
    best_overflow = sum(int(item.get("overflow") or 0) for item in best_clip)
    cand_overflow = sum(int(item.get("overflow") or 0) for item in cand_clip)
    clipped: list[dict] = []
    if len(cand_clip) > len(best_clip) or cand_overflow > best_overflow + 4:
        worst = max(cand_clip, key=lambda item: int(item.get("overflow") or 0), default={})
        clipped.append(
            {
                "text": str(worst.get("text") or "")[:40],
                "overflow": int(worst.get("overflow") or 0),
                "count": [len(best_clip), len(cand_clip)],
            }
        )

    best_mixed = {
        str(item.get("text") or "")[:40]
        for item in (best_structure.get("mixed_run_risk") or [])
        if isinstance(item, dict)
    }
    mixed = [
        {
            "text": str(item.get("text") or "")[:40],
            "ratio": float(item.get("ratio") or 0),
        }
        for item in (cand_structure.get("mixed_run_risk") or [])
        if isinstance(item, dict) and str(item.get("text") or "")[:40] not in best_mixed
    ]

    return {
        "wrapped": wrapped[:6],
        "clipped": clipped[:3],
        "mixed": mixed[:6],
        "count": len(wrapped) + len(clipped) + len(mixed),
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


def _anchor_guard_metrics(before: dict, after: dict) -> dict:
    """锚点守卫的"同一批锚点"口径。

    直接比 `median_err_px` 会把**正确的替换**判成塌陷：一张走势图被 1:1 嵌图取代后，
    图里那些散落数字（成交额、涨跌幅）本来就不再是 DOM 文本，after 的池子里没有它们；
    用全页中位数比，等于拿"图内数字"给"页面文字"记过。

    这里改成只在**两轮都匹配成功的合规锚点**上比中位误差，并给出共同锚点相对基线的
    覆盖率。共同锚点不足 4 个时退回全局口径（小样本的相对比较没有意义）。
    """
    pool_before = before.get("pool") or {}
    pool_after = after.get("pool") or {}
    shared = [key for key in pool_before if key in pool_after]
    base = len(pool_before)
    if len(shared) >= 4:
        med_before = _ruler.pool_median(before, set(shared))
        med_after = _ruler.pool_median(after, set(shared))
        if med_before is not None and med_after is not None:
            return {
                "relative": True,
                "shared": len(shared),
                "base": base,
                "median_before": float(med_before),
                "median_after": float(med_after),
                "coverage": round(len(shared) / float(max(1, base)), 3),
            }
    return {
        "relative": False,
        "shared": len(shared),
        "base": base,
        "median_before": float(before.get("median_err_px") or 0),
        "median_after": float(after.get("median_err_px") or 0),
        "coverage": 1.0,
    }


def decide(
    best: dict,
    candidate: dict,
    *,
    roi_gains: dict | None = None,
    text_info: dict | None = None,
    placeholder_info: dict | None = None,
    media_info: dict | None = None,
    anchor_info: dict | None = None,
    structure_info: dict | None = None,
    profile=None,
) -> dict:
    """单调准入判定。返回 `{accept, reason, detail, deltas}`。

    接受只有两条路：
    - **净提升**：综合分涨过噪声（0.05）且没带来新的门禁失败；
    - **消告警**：真的消掉了 `asset-reuse` / `canvas-overflow` / `nav-missing`，
      且 within30 回退不超过 0.3。
    其它一律回滚——回滚是这套闭环的安全带，不是失败。

    `placeholder_info` 是"确认假图标"的前后数量（`{"before": n, "after": m}`）。
    它与 `asset-reuse` 走同一条**单调减少**通道：一道 24px 的假图标对全局像素分
    几乎无影响，按"净提升"判永远是空转回滚。
    """
    knobs = _loop_knobs(profile)
    gate_knobs = profile.gate if profile is not None else None
    coverage_min = (
        float(gate_knobs.text_coverage_min) if gate_knobs is not None else core.TEXT_COVERAGE_MIN
    )
    abs_ratio_max = (
        float(gate_knobs.absolute_ratio_max) if gate_knobs is not None else core.ABSOLUTE_RATIO_MAX
    )
    best_gate = best.get("gate") or {}
    cand_gate = candidate.get("gate") or {}
    best_metrics = best.get("metrics") or {}
    cand_metrics = candidate.get("metrics") or {}
    best_score = composite_score(best_metrics, profile)
    cand_score = composite_score(cand_metrics, profile)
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
    # 覆盖率底线改成**相对基线**：富媒体/长文页的起点稿天然可能低于全局下限，
    # 用绝对 0.60 一刀切会把后续所有合法的重裁与补丁全部锁死（整页 4 轮 0 采纳）。
    # 只要"不比当前最佳稿差太多"，就交给后面的相对跌幅与文案丢失硬门禁去判。
    if coverage_best > 0:
        coverage_min = min(coverage_min, coverage_best - float(knobs.text_coverage_floor_drop))
    if coverage_cand < coverage_min:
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
        if drop > knobs.text_coverage_floor_drop:
            return {
                "accept": False,
                "reason": "rollback",
                "detail": "覆盖率下跌 %.4f > %.3f" % (drop, knobs.text_coverage_floor_drop),
                "deltas": deltas,
            }

    # 文本被容器挤掉（nowrap 溢出总量上升）：Gmail 的 `Welcome to Figma...` 就是这么
    # 丢的——`.c3` 撑宽把 `.c4` 挤成两行，发射端按 lines 出字只剩第二行。分数反而涨了。
    clip_before = int(((best_gate.get("text_clip") or {}).get("px")) or 0)
    clip_after = int(((cand_gate.get("text_clip") or {}).get("px")) or 0)
    if clip_after > clip_before + knobs.text_clip_tolerance_px:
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

    # 文案零退化的三条**隐性**通道（`scrollWidth` 全都测不到，只有 DOM 多重集能看见）：
    #   1) 同名副本掩盖丢字 → Counter 频次下降；
    #   2) 单行被挤成多行 / 被父带纵向裁切 → 发射端按 `lines` 出字只画后半段；
    #   3) 单行混合内容（`<b>前缀</b> + 正文`）→ 编译器用只覆盖正文的 measuredLines。
    if structure_info:
        fragments = structure_info.get("fragments") or {}
        lost_fragments = [str(v) for v in (fragments.get("lost") or []) if str(v).strip()]
        if lost_fragments:
            return {
                "accept": False,
                "reason": "rollback",
                "detail": "文案频次下降 %d 条：%s"
                % (int(fragments.get("lost_count") or len(lost_fragments)),
                   " / ".join(lost_fragments[:3])),
                "deltas": deltas,
            }
        wrap = structure_info.get("wrap") or {}
        if int(wrap.get("count") or 0):
            parts: list[str] = []
            for item in (wrap.get("wrapped") or [])[:2]:
                parts.append("单行→%d 行「%s」" % (int(item.get("to") or 0), item.get("text") or ""))
            for item in (wrap.get("clipped") or [])[:1]:
                parts.append(
                    "纵向裁切 %dpx（%s）"
                    % (int(item.get("overflow") or 0), item.get("text") or "")
                )
            for item in (wrap.get("mixed") or [])[:2]:
                parts.append("单行混合内容丢前缀「%s」" % (item.get("text") or ""))
            return {
                "accept": False,
                "reason": "rollback",
                "detail": "文本排版退化：%s" % "；".join(parts),
                "deltas": deltas,
            }

    if float(cand_gate.get("absolute_ratio") or 0) > abs_ratio_max:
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
    if cleared and deltas["within30"] >= -knobs.soft_accept_w30_drop:
        return {
            "accept": True,
            "reason": "accept",
            "detail": "消掉告警：%s（within30 %+.2f）" % (",".join(cleared), deltas["within30"]),
            "deltas": deltas,
        }

    # 2b) 素材复用"单调减少"：18→12 也算进展，否则永远清不到 0（每轮只 6 条）
    if reuse_before > reuse_after >= 0 and deltas["within30"] >= -knobs.soft_accept_w30_drop:
        return {
            "accept": True,
            "reason": "accept",
            "detail": "素材复用 %d→%d（within30 %+.2f）"
            % (reuse_before, reuse_after, deltas["within30"]),
            "deltas": deltas,
        }

    # 2b-2) 假图标"单调减少"：与 asset-reuse 同一条通道。
    #       真复选框已经被原图复核放行，这里减下去的只可能是假图标；而一封 12 行的
    #       邮件列表要 3 轮才清得完，按"归零"判会把中间的正确进展全回滚掉。
    if placeholder_info:
        ph_before = max(0, int(placeholder_info.get("before") or 0))
        ph_after = max(0, int(placeholder_info.get("after") or 0))
        if ph_before > ph_after and deltas["within30"] >= -knobs.soft_accept_w30_drop:
            return {
                "accept": True,
                "reason": "accept",
                "detail": "假图标 %d→%d（within30 %+.2f）"
                % (ph_before, ph_after, deltas["within30"]),
                "deltas": deltas,
            }

    # 2b-2b) 锚点几何守卫：Patch 把整页几何搞坏（更多锚点出画布 / 中位误差暴涨 /
    #        匹配率骤降）一律回滚——这类退化常常伴随 within30 上涨，不能靠分数放行。
    #        v1.8：一律在"非媒体区、两轮都匹配成功的同一批锚点"上比较；媒体区里的
    #        OCR 数字（图表刻度/样机截图）不算文字资产，嵌图取代它们是正确行为。
    if anchor_info:
        before = anchor_info.get("before") or {}
        after = anchor_info.get("after") or {}
        if before and after:
            if int(after.get("offscreen_anchors") or 0) > int(before.get("offscreen_anchors") or 0):
                return {
                    "accept": False,
                    "reason": "rollback",
                    "detail": "锚点出画布 %d→%d" % (
                        int(before.get("offscreen_anchors") or 0),
                        int(after.get("offscreen_anchors") or 0),
                    ),
                    "deltas": deltas,
                }
            guard = _anchor_guard_metrics(before, after)
            med_before = guard["median_before"]
            med_after = guard["median_after"]
            if med_after > med_before + 8.0:
                detail = "锚点中位误差恶化 %.1f→%.1fpx" % (med_before, med_after)
                if guard["relative"]:
                    detail += "（同批 %d 个锚点）" % guard["shared"]
                return {
                    "accept": False,
                    "reason": "rollback",
                    "detail": detail,
                    "deltas": deltas,
                }
            if not guard["relative"]:
                # 小样本（共同锚点 <4）时才退回全局匹配率：那一档没有同批可比性。
                rate_before = float(before.get("anchor_match_rate") or 0)
                rate_after = float(after.get("anchor_match_rate") or 0)
                if rate_before - rate_after > 0.05:
                    return {
                        "accept": False,
                        "reason": "rollback",
                        "detail": "锚点匹配率下跌 %.3f→%.3f" % (rate_before, rate_after),
                        "deltas": deltas,
                    }

    # 2b-2c) 锚点几何收敛：出画布严格减少，或中位误差降 ≥4px 且相对改善 ≥15%
    #        与守卫同口径：只在"同一批锚点"上判，避免媒体区数字进出造成假收敛。
    if anchor_info:
        before = anchor_info.get("before") or {}
        after = anchor_info.get("after") or {}
        if before and after:
            off_before = int(before.get("offscreen_anchors") or 0)
            off_after = int(after.get("offscreen_anchors") or 0)
            guard = _anchor_guard_metrics(before, after)
            med_before = guard["median_before"]
            med_after = guard["median_after"]
            converged = (
                off_after < off_before
                or (
                    med_before - med_after >= 4.0
                    and med_before > 0
                    and (med_before - med_after) / med_before >= 0.15
                )
            )
            if converged and deltas["within30"] >= -knobs.soft_accept_w30_drop:
                return {
                    "accept": True,
                    "reason": "accept",
                    "detail": "锚点收敛（出画布 %d→%d，中位误差 %.1f→%.1fpx，within30 %+.2f）"
                    % (off_before, off_after, med_before, med_after, deltas["within30"]),
                    "deltas": deltas,
                }

    # 2b-3) `media-*` 几何异常"单调减少"：与 asset-reuse/假图标同构。
    #        重贴/叠字/漂移只要在减少就是真实进展；文案护栏排在它前面，先拦后放。
    if media_info:
        md_before = max(0, int(media_info.get("before") or 0))
        md_after = max(0, int(media_info.get("after") or 0))
        if md_before > md_after and deltas["within30"] >= -knobs.soft_accept_w30_drop:
            return {
                "accept": True,
                "reason": "accept",
                "detail": "媒体贴错 %d→%d（within30 %+.2f）"
                % (md_before, md_after, deltas["within30"]),
                "deltas": deltas,
            }

    # 2c) 局部 ROI 收益：大画布微修的专用通道
    #     「全局涨 0.05」对一枚 24px 图标是天文数字（占画布 0.02%），按全局判永远是
    #     空转回滚。这里改成看被展示的那几块：只要有一块明显变好、全局不倒退，就算数。
    if roi_gains and int(roi_gains.get("improved") or 0) >= 1:
        if deltas["within30"] >= knobs.roi_accept_w30_floor:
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
    if deltas["composite"] >= knobs.accept_gain:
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
        "detail": "无净提升（综合分 %+.2f，阈值 %.2f）"
        % (deltas["composite"], knobs.accept_gain),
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
    profile=None,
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
    gate = core.gate_with_anchors(
        info.get("structure") or {},
        coverage,
        (width, height),
        pack,
        core._ocr_texts_for(Path(out_dir)),
        nav_expected=nav_expected,
        profile=profile,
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


def _choose_plan(plans: list[dict], *, profile=None) -> dict:
    """两路候选里择优：过护栏的优先，其次综合分高，最后才看手术条数。

    两路都渲染过、都过了 `decide`，这里只做排序，不再产生任何副作用。
    """
    rendered = [plan for plan in plans if plan.get("candidate")]
    if not rendered:
        return max(plans, key=lambda p: len((p.get("applied") or {}).get("applied") or []))
    no_hard = [p for p in rendered if not ((p["candidate"].get("gate") or {}).get("hard_reasons") or [])]
    pool = no_hard or rendered

    def rank(plan: dict) -> tuple:
        cand = plan["candidate"]
        gate = cand.get("gate") or {}
        media = int((gate.get("media_issues") or {}).get("count") or 0)
        ph = int(plan.get("ph_after") or 0)
        accept = 1 if (plan.get("decision") or {}).get("accept") else 0
        comp = float(
            cand.get("composite") or composite_score(cand.get("metrics") or {}, profile)
        )
        # 媒体贴错/假图标各扣一点，避免"像素对了但图贴串"的稿子赢
        return (accept, comp - 3.0 * media - 1.0 * ph, len((plan.get("applied") or {}).get("applied") or []))

    return max(pool, key=rank)


def _is_rate_limited(exc: Exception) -> bool:
    """上游网关限流判定（`429` / `RateLimitError` / 文案带速率关键词）。"""
    name = type(exc).__name__
    if "RateLimit" in name:
        return True
    text = str(exc)
    return "429" in text or "rate limit" in text.lower() or "限流" in text


def _call_patch_with_backoff(messages, cfg, route, max_tokens, effort, stream):
    """限流时**短退避重试一次**，还不行就立刻抛出去让调用方切备路。

    旧行为是让 openai 客户端自己重试（每次 1~2s，连续多次），单路 429 能把一轮
    拖到 5 分钟还拿不到结果；这里改成"0.8s 一次 + 立即失败"，把时间让给可用备路。
    """
    try:
        return _call_patch(messages, cfg, route, max_tokens, effort, stream)
    except Exception as exc:  # noqa: BLE001 - 只对限流做退避，其他错误原样抛
        if not _is_rate_limited(exc):
            raise
        time.sleep(0.8)
        return _call_patch(messages, cfg, route, max_tokens, effort, stream)


def _call_patch(messages, cfg, route, max_tokens, effort, stream):
    """跑一次 patch 生成。`route` 给定时按 route 的模型/思考档发，否则沿用旧全局开关。

    route 失败（典型：中转没同步 `-low/-medium` 后缀，直接 404）时，**降档到裸 ID 重试
    一次**——这一路本来就是"低思考"，裸 ID 只是少一点思考预算，不该让整轮直接 model-error。
    """
    if route:
        try:
            return core.call_vision(messages, cfg, max_tokens=max_tokens, stream=stream, route=route)
        except Exception:
            model, params = core._protocol.downgrade_to_none(str(route.get("model") or ""))
            if core._protocol.channel_of(model) != core._protocol.channel_of(
                str(route.get("model") or "")
            ):
                # Claude-low 再挂 → 跨模型 deepseek(none)：连渠道一起换，
                # 不能沿用 Claude 的 base_url/api_key。
                return core.call_vision(
                    messages, cfg, max_tokens=max_tokens, stream=stream,
                    route=core._fallback_route(),
                )
            return core.call_vision(
                messages,
                cfg,
                max_tokens=max_tokens,
                stream=stream,
                route={**route, "model": model, "params": params, "effort": "none"},
            )
    # 闭环必须真思考：R1 的 fast 档把全局 disable_thinking 置了 True，
    # 不临时恢复的话 `reasoning_effort` 会被 thinking=disabled 压掉。
    with thinking_enabled(str(effort or "").strip().lower() != "none"):
        return core.call_vision(
            messages, cfg, max_tokens=max_tokens, reasoning_effort=effort, stream=stream
        )


def _dual_patch(messages, cfg, main_route, alt_route, max_tokens, effort, stream):
    """双路并发生成 patch，**单路失败完全隔离**。

    实机踩过：flagship 的 sonnet 路 429/502 时，`fut_main.result()` 直接把整轮
    抛出 `model-error`，另一路 deepseek 明明已经成功也没人用。这里改成：
    - 任一路失败只记 errors，不打断另一路；
    - 主路挂了就用第二路的结果顶上；
    - 两路全挂才用 `deepseek(none)` 补位一次（仍失败才向上抛）。
    """
    main_payload = alt_payload = None
    errors: list[str] = []
    with ThreadPoolExecutor(max_workers=2) as pool:
        fut_main = pool.submit(
            _call_patch, messages, cfg, main_route, max_tokens, effort, stream
        )
        fut_alt = (
            pool.submit(_call_patch, messages, cfg, alt_route, max_tokens, effort, stream)
            if alt_route
            else None
        )
        try:
            main_payload = fut_main.result()
        except Exception as exc:  # noqa: BLE001 - 单路失败隔离
            errors.append("main: %s: %s" % (type(exc).__name__, str(exc)[:160]))
        if fut_alt is not None:
            try:
                alt_payload = fut_alt.result()
            except Exception as exc:  # noqa: BLE001
                errors.append("alt: %s: %s" % (type(exc).__name__, str(exc)[:160]))

    if main_payload is None and alt_payload is None:
        route = core._fallback_route()
        main_payload = _call_patch_with_backoff(messages, cfg, route, max_tokens, effort, stream)
        errors.append("fallback: deepseek(none)")
    if main_payload is None:
        main_payload, alt_payload = alt_payload, None
    return main_payload, alt_payload, errors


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
    loop_routes: list[dict] | None = None,
    escalation_route: dict | None = None,
    recrop: RecropConfig | None = None,
    profile=None,
) -> dict:
    """从一份已打分的 Round 1 稿出发，跑 N 轮"诊断 → 手术 → 验收"。

    `baseline` 需要有 `html` / `browser_png` / `metrics` / `gate`（`_generate_and_score`
    的返回体即可）。返回 `{rounds, final, final_html, trace}`。
    """
    out_dir = Path(out_dir)
    ref_path = core.ref_path_for(out_dir)
    knobs = _loop_knobs(profile)
    recrop_cfg = recrop or RecropConfig()
    recrop_used = 0
    recrop_total = int(recrop_cfg.max_total_ops)
    best = dict(baseline)
    best["html_text"] = Path(best["html"]).read_text(encoding="utf-8")
    if not best.get("inline_svg"):
        best["inline_svg"] = inline_svg_count(best["html_text"])
    trace: list[dict] = []
    accepted_rounds = 0
    patience = 0
    # 破局升档只给一次机会：连续回滚触顶时不能让早停和 escalation 抢同一轮，
    # 否则 `opus-medium` 永远轮不到（v1.9 实机 t3 两轮回滚直接 no-progress 就是这个）。
    escalated_once = False
    escalate_next = False
    escalations_used = 0
    gate_deadlock = False
    stop_reason = "rounds-exhausted"
    history: list[dict] = []
    # 上一轮把分拉低的门禁类别：下一轮让位（只让一轮，之后自动恢复）
    cooldown: set[str] = set()

    for index in range(1, max(0, int(rounds)) + 1):
        round_started = time.time()
        # 每轮先置空：后面的门禁死锁判定会读它，而解析失败/空输出路径会提前 continue，
        # 不初始化就会踩 UnboundLocalError（旧单测就是这么报出来的）。
        decision: dict = {}
        focus = build_focus_pack(
            ref_path,
            Path(str(best["browser_png"])),
            (width, height),
            best.get("gate") or {},
            out_dir,
            round_index=index,
            deprioritise=cooldown,
            recrop=recrop_cfg,
            profile=profile,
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

        # 假图标基线：焦点包里的确认数就是"当前最佳稿"的数目（同一张渲染图复核出来的）
        ph_before = int((focus.get("placeholder") or {}).get("confirmed") or 0)
        md_before = int((focus.get("media") or {}).get("count") or 0)
        anchor_before = (best.get("gate") or {}).get("anchors") or {}
        messages = build_loop_messages(
            round_index=index,
            pack=pack,
            focus=focus,
            best=best,
            history=history,
            profile=profile,
        )
        vlm_started = time.time()
        main_route = loop_routes[0] if loop_routes else None
        alt_route = None
        if loop_routes and len(loop_routes) > 1:
            alt_route = loop_routes[1]
            # 破局升档（换 opus-medium）必须同时满足三条，缺一不升：
            #   1. 还没用满单页硬顶 `flagship_max_escalations`；
            #   2. **有明确几何/结构硬伤**——锚点中位误差超门槛，或焦点里还挂着
            #      未清零的 media-drift / layout-drift；
            #   3. 不是门禁死锁（上一轮整轮被判回滚且原因只有覆盖率/文案缺失，
            #      换更强的模型也救不了，只会烧钱）。
            if escalation_route and escalations_used < knobs.flagship_max_escalations:
                hard_defect = _has_geometry_defect(best, focus, knobs)
                if escalate_next and hard_defect and not gate_deadlock:
                    alt_route = escalation_route
                    escalations_used += 1
            escalate_next = False
        try:
            if alt_route is not None:
                main_payload, alt_payload, route_errors = _dual_patch(
                    messages, cfg, main_route, alt_route, max_tokens, effort, stream
                )
                raw, usage, call_info = main_payload
                if route_errors:
                    print("[loop] 单路降级：%s" % " | ".join(route_errors))
            else:
                raw, usage, call_info = _call_patch_with_backoff(
                    messages, cfg, main_route, max_tokens, effort, stream
                )
                alt_payload = None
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
        vlm_seconds_main = round(time.time() - vlm_started, 2)
        # 双路并发拿 patch（v1.9）：两份候选**各自真渲染**再过四重护栏——
        # 只按"手术条数"盲选会挑到撞护栏回滚的那一份（v1.9 首测踩过）。
        plans: list[dict] = []
        for tag, payload in (("p0", (raw, usage, call_info)), ("p1", alt_payload)):
            if not payload:
                continue
            r, u, i = payload[0], payload[1], payload[2]
            o, pe = parse_patches(r)
            html_ops = [item for item in o if str(item.get("op")) not in RECROP_OPS]
            recrop_ops = [item for item in o if str(item.get("op")) in RECROP_OPS]
            recrop = plan_recrop_ops(
                recrop_ops,
                canvas=(width, height),
                assets_dir=out_dir / "assets",
                config=recrop_cfg,
                remaining_total=max(0, recrop_total - recrop_used),
            )
            plan_pack = pack
            plan_out = out_dir
            sandbox: Path | None = None
            recrop_results: list[dict] = []
            if recrop["actions"]:
                # 含重裁的候选一律进独立沙箱：双路并发不能同时原地覆写 assets/
                sandbox = prepare_sandbox(out_dir, index, tag)
                recrop_results = apply_recrop_actions(
                    recrop["actions"],
                    ref_img=imread_cached(ref_path),
                    assets_dir=sandbox / "assets",
                    canvas=(width, height),
                )
                plan_pack = recrop_pack(pack, recrop_results)
                plan_out = sandbox
            ah = _patch_result(best["html_text"], html_ops)
            plans.append(
                {
                    "tag": tag,
                    "raw": r,
                    "usage": u,
                    "call": i,
                    "ops": o,
                    "parse_error": pe,
                    "applied": ah,
                    "candidate": None,
                    "out_dir": plan_out,
                    "pack": plan_pack,
                    "sandbox": sandbox,
                    "recrop": recrop,
                    "recrop_results": recrop_results,
                }
            )
        if len(plans) > 1:
            for plan in plans:
                if not plan["applied"]["applied"] and not plan.get("recrop_results"):
                    continue
                cand = score_html(
                    plan["applied"]["html"] or best["html_text"],
                    out_dir=plan["out_dir"],
                    label="loop_r%d_%s" % (index, plan["tag"]),
                    width=width,
                    height=height,
                    pack=plan["pack"],
                    background=background,
                    nav_expected=nav_expected,
                    cfg=cfg,
                    profile=profile,
                )
                cand["round"] = index
                cand["html_text"] = plan["applied"]["html"]
                cand["inline_svg"] = inline_svg_count(plan["applied"]["html"])
                cand["vlm_seconds"] = vlm_seconds_main
                cand["tokens"] = plan["usage"]
                cand["call"] = plan["call"]
                cand["finish_reason"] = (plan["call"] or {}).get("finish_reason")
                cand["patch"] = plan["applied"]
                cand["rois"] = focus.get("rois")
                plan["candidate"] = cand
                plan["roi"] = measure_roi_gains(
                    ref_path, Path(str(cand["browser_png"])), focus.get("rois") or [], profile=profile
                )
                plan["text"] = text_delta(
                    best["html_text"],
                    plan["applied"]["html"],
                    pack,
                    best_structure=best.get("structure") or {},
                    cand_structure=cand.get("structure") or {},
                )
                plan["structure"] = {
                    "fragments": plan["text"].get("fragments")
                    or {"lost": [], "lost_count": 0},
                    "wrap": text_wrap_regress(
                        best.get("structure") or {}, cand.get("structure") or {}
                    ),
                }
                plan["ph_after"] = int(
                    placeholder_stats(
                        cand["gate"], ref_path, Path(str(cand["browser_png"]))
                    ).get("confirmed")
                    or 0
                )
                plan["decision"] = decide(
                    best,
                    cand,
                    roi_gains=plan["roi"],
                    text_info=plan["text"],
                    placeholder_info={"before": ph_before, "after": plan["ph_after"]},
                    anchor_info={
                        "before": anchor_before,
                        "after": (cand.get("gate") or {}).get("anchors") or {},
                    },
                    media_info={
                        "before": md_before,
                        "after": int(
                            ((cand.get("gate") or {}).get("media_issues") or {}).get("count")
                            or 0
                        ),
                    },
                    structure_info=plan["structure"],
                    profile=profile,
                )
            chosen = _choose_plan(plans, profile=profile)
            # 落选的候选连沙箱一起丢：它的 loop_*.png 不能留在主目录变成孤儿
            for plan in plans:
                if plan is not chosen and plan.get("sandbox"):
                    drop_sandbox(plan["sandbox"])
                    plan["sandbox"] = None
            entry_alt = {
                "picked": chosen["tag"],
                "main_model": (call_info or {}).get("model"),
                "alt_model": (alt_payload[2] or {}).get("model") if alt_payload else None,
                "alt_route": (alt_route or {}).get("role"),
            }
        else:
            chosen = plans[0]
            entry_alt = None
        raw = chosen["raw"]
        usage = chosen["usage"]
        call_info = chosen["call"]
        ops = chosen["ops"]
        parse_error = chosen["parse_error"]
        applied_html = chosen["applied"]
        prebuilt = chosen.get("candidate")
        # 空输出自动重试一次：模型偶发"0 条 patch + 空 content"，那是接口抽风，
        # 不是"这页没救了"——直接算进 patience 会提前早停，把后面几轮机会赔掉。
        empty_retries = 0
        while (
            is_empty_output(raw, ops, parse_error) and empty_retries < LOOP_EMPTY_RETRY
        ):
            empty_retries += 1
            try:
                with thinking_enabled(str(effort or "").strip().lower() != "none"):
                    retry_raw, retry_usage, retry_info = core.call_vision(
                        list(messages) + [{"role": "user", "content": _EMPTY_OUTPUT_NUDGE}],
                        cfg,
                        max_tokens=max_tokens,
                        reasoning_effort=effort,
                        stream=stream,
                    )
            except Exception:  # noqa: BLE001 - 重试也失败就按空输出处理
                break
            usage = merge_usage(usage, retry_usage)
            raw, call_info = retry_raw, retry_info
            ops, parse_error = parse_patches(raw)
        empty_round = is_empty_output(raw, ops, parse_error)
        vlm_seconds = round(time.time() - vlm_started, 2)
        diagnosis = parse_diagnosis(raw)
        if not applied_html.get("applied"):
            # 重裁指令不走 HTML patch，纯 recrop 轮次也要能进打分
            applied_html = apply_patches(
                best["html_text"],
                [item for item in ops if str(item.get("op")) not in RECROP_OPS],
            )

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
            "placeholder": {
                "raw": int((focus.get("placeholder") or {}).get("raw") or 0),
                "ignored": int((focus.get("placeholder") or {}).get("ignored") or 0),
                "confirmed_before": ph_before,
            },
        }
        if entry_alt:
            entry["concurrency"] = {
                **entry_alt,
                "plans": [
                    {
                        "tag": plan["tag"],
                        "model": (plan.get("call") or {}).get("model"),
                        "applied": len((plan.get("applied") or {}).get("applied") or []),
                        "w30": (
                            ((plan.get("candidate") or {}).get("metrics") or {}).get("within30")
                            if plan.get("candidate")
                            else None
                        ),
                        "accept": bool((plan.get("decision") or {}).get("accept")),
                    }
                    for plan in plans
                ],
            }
        if empty_retries:
            entry["empty_retries"] = int(empty_retries)
        # 重裁留痕：操作、目标文件、前后框、状态（拒收的在 plan_recrop 里已判定）
        recrop_trace = [
            {
                "op": row.get("op"),
                "target": row.get("target"),
                "box": row.get("box"),
                "prev_box": row.get("prev_box"),
                "status": "pending" if row.get("applied") else "rejected",
                "sha256": row.get("sha256"),
                "reason": row.get("reason"),
            }
            for row in (chosen.get("recrop_results") or [])
        ]
        recrop_trace.extend(
            {
                "op": item.get("op"),
                "target": item.get("target") or item.get("asset") or item.get("name"),
                "box": item.get("box"),
                "prev_box": None,
                "status": "rejected",
                "reason": item.get("reason"),
            }
            for item in ((chosen.get("recrop") or {}).get("rejected") or [])
        )
        if recrop_trace:
            entry["recrop_ops"] = recrop_trace

        recrop_applied = bool(chosen.get("recrop_results"))
        if parse_error or (not applied_html["applied"] and not recrop_applied):
            detail = parse_error or "没有一条 patch 通过严格匹配"
            if empty_round:
                detail = "空输出（已自动重试 %d 次）" % empty_retries
            entry["decision"] = {
                "accept": False,
                "reason": "rollback",
                "detail": detail,
                "deltas": {},
            }
            for row in recrop_trace:
                if row["status"] == "pending":
                    row["status"] = "rolled-back"
            drop_sandbox(chosen.get("sandbox"))
            entry["seconds"] = round(time.time() - round_started, 2)
            trace.append(entry)
            history.append(
                {
                    "round": index,
                    "decision": "空输出" if empty_round else "回滚",
                    "detail": entry["decision"]["detail"],
                }
            )
            if empty_round:
                # 接口抽风不等于"改不动"：不耗 patience，也别把这一轮当成早停证据
                continue
            # 门禁死锁：回滚原因只由覆盖率/文案缺失引起——这类问题换更强模型无效
            detail = str((decision or {}).get("detail") or "")
            gate_deadlock = any(
                token in detail for token in ("覆盖率", "丢失文案", "文本截断")
            )
            patience += 1
            if patience >= EARLY_STOP_PATIENCE:
                if should_escalate(
                    patience,
                    bool(escalation_route),
                    escalated_once,
                    patience_limit=knobs.early_stop_patience,
                ):
                    escalated_once = True
                    escalate_next = True
                    patience = 0
                    history.append(
                        {"round": index, "decision": "升档",
                         "detail": "连续回滚，下一轮换 opus-medium 破局"}
                    )
                    continue
                stop_reason = "no-progress"
                break
            continue

        if prebuilt:
            candidate = prebuilt
        else:
            candidate = score_html(
                applied_html["html"] or best["html_text"],
                out_dir=chosen.get("out_dir") or out_dir,
                label="loop_r%d" % index,
                width=width,
                height=height,
                pack=chosen.get("pack") or pack,
                background=background,
                nav_expected=nav_expected,
                cfg=cfg,
                profile=profile,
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

        if prebuilt:
            roi_gains = chosen.get("roi") or []
            text_info = chosen.get("text") or {}
            structure_info = chosen.get("structure") or {}
            ph_after = int(chosen.get("ph_after") or 0)
            decision = chosen["decision"]
        else:
            roi_gains = measure_roi_gains(
                ref_path,
                Path(str(candidate["browser_png"])),
                focus.get("rois") or [],
                profile=profile,
            )
            text_info = text_delta(
                best["html_text"],
                applied_html["html"],
                pack,
                best_structure=best.get("structure") or {},
                cand_structure=candidate.get("structure") or {},
            )
            structure_info = {
                "fragments": text_info.get("fragments") or {"lost": [], "lost_count": 0},
                "wrap": text_wrap_regress(
                    best.get("structure") or {}, candidate.get("structure") or {}
                ),
            }
            ph_stats = placeholder_stats(
                candidate["gate"], ref_path, Path(str(candidate["browser_png"]))
            )
            ph_after = int(ph_stats.get("confirmed") or 0)
            decision = decide(
            best,
            candidate,
            roi_gains=roi_gains,
            text_info=text_info,
            placeholder_info={"before": ph_before, "after": ph_after},
            anchor_info={
                "before": anchor_before,
                "after": (candidate.get("gate") or {}).get("anchors") or {},
            },
            media_info={
                "before": md_before,
                "after": int(((candidate.get("gate") or {}).get("media_issues") or {}).get("count") or 0),
            },
            structure_info=structure_info,
            profile=profile,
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
                profile=profile,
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
                        profile=profile,
                    )
                    retry_text = text_delta(
                        best["html_text"],
                        retry_html["html"],
                        pack,
                        best_structure=best.get("structure") or {},
                        cand_structure=retry_candidate.get("structure") or {},
                    )
                    retry_structure = {
                        "fragments": retry_text.get("fragments")
                        or {"lost": [], "lost_count": 0},
                        "wrap": text_wrap_regress(
                            best.get("structure") or {}, retry_candidate.get("structure") or {}
                        ),
                    }
                    retry_ph = int(
                        placeholder_stats(
                            retry_candidate["gate"],
                            ref_path,
                            Path(str(retry_candidate["browser_png"])),
                        ).get("confirmed")
                        or 0
                    )
                    retry_decision = decide(
                        best,
                        retry_candidate,
                        roi_gains=retry_gains,
                        text_info=retry_text,
                        placeholder_info={"before": ph_before, "after": retry_ph},
                        structure_info=retry_structure,
                        profile=profile,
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
                        structure_info = retry_structure
                        decision = retry_decision
                        ph_after = retry_ph
                        applied_html = {**applied_html, **retry_candidate["patch"]}
        entry["metrics"] = candidate["metrics"]
        entry["composite"] = composite_score(candidate["metrics"], profile)
        # v2.4：**完整** gate 落盘（以前瘦身成 8 键，离线重放 decide() 时
        # anchor / media / crop / semantic_widgets / text_clip 全部丢失）。
        # 只多写元数据，推理与渲染路径完全没动。
        entry["gate"] = dict(candidate["gate"])
        # 候选 HTML/PNG 的路径显式记下来：`loop_rN_pT` 命名约定不足以还原
        # （单路是 `loop_rN`、重试是 `loop_rN_retry`，会撞名）。
        entry["html"] = str(candidate.get("html") or "")
        entry["browser_png"] = str(candidate.get("browser_png") or "")
        entry["placeholder"] = {
            **entry["placeholder"],
            "confirmed_after": ph_after,
            "removed": max(0, ph_before - ph_after),
        }
        entry["inline_svg"] = {
            "before": int(best.get("inline_svg") or 0),
            "after": int(candidate.get("inline_svg") or 0),
        }
        entry["roi_gains"] = roi_gains
        entry["text"] = text_info
        entry["text_guard"] = structure_info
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
            if recrop_applied:
                # 只有胜出且被采纳的候选才把资产变更写回主目录：
                # 输掉的那一路连字节都没碰过主目录（沙箱隔离），天然无副作用。
                committed = commit_sandbox_assets(
                    chosen["sandbox"],
                    out_dir,
                    [row["target"] for row in chosen["recrop_results"] if row.get("applied")],
                )
                recrop_used += len(committed)
                # 留痕以"**真正写回主目录的文件**"为准：`recrop_results` 只覆盖
                # 当前计划解析出的动作，重试/换解析路径时可能有漏记。
                entry["recrop_committed"] = list(committed)
                # 同步真值框，否则下一轮 media-drift / crop-drift 会拿旧框误报
                pack = recrop_pack(pack, chosen["recrop_results"])
                for row in recrop_trace:
                    if row["status"] == "pending":
                        row["status"] = "accepted"
            best = candidate
            cooldown = set()
            history.append(
                {"round": index, "decision": "采纳", "detail": decision["detail"]}
            )
        else:
            patience += 1
            if recrop_applied:
                # 回滚：删沙箱即可，主目录从未被写，旧 PNG 字节 100% 还原
                drop_sandbox(chosen.get("sandbox"))
                for row in recrop_trace:
                    if row["status"] == "pending":
                        row["status"] = "rolled-back"
            if should_escalate(
                patience,
                bool(escalation_route),
                escalated_once,
                patience_limit=knobs.early_stop_patience,
            ):
                escalated_once = True
                escalate_next = True
                patience = 0
                history.append(
                    {"round": index, "decision": "升档",
                     "detail": "连续回滚，下一轮换 opus-medium 破局"}
                )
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
            "[loop] r%d  rois=%d  patch %d/%d  w30=%.2f w15=%.2f  ph %d->%d  ->  %s（%s）"
            % (
                index,
                len(entry["rois"] or []),
                len(applied_html["applied"]),
                len(ops),
                candidate["metrics"].get("within30", 0),
                candidate["metrics"].get("within15", 0),
                ph_before,
                ph_after,
                "采纳" if decision["accept"] else "回滚",
                decision["detail"],
            )
        )

        # 假图标没清完也算"还有活没干"：不能因为 within30 高就早早收工
        if (
            float(candidate["metrics"].get("within30") or 0) >= EARLY_STOP_W30
            and not (candidate["gate"].get("warnings") or [])
            and not ph_after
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
    # 末态假图标：用胜出稿的渲染图重新复核一次，不受中途回滚的候选影响
    end_placeholder = placeholder_stats(
        best.get("gate") or {}, ref_path, Path(str(best.get("browser_png") or ""))
    )
    start_placeholder = placeholder_stats(
        baseline.get("gate") or {}, ref_path, Path(str(baseline.get("browser_png") or ""))
    )
    for entry in trace:
        entry.setdefault("composite", composite_score(entry.get("metrics") or {}) if entry.get("metrics") else None)
    return {
        "rounds": trace,
        "final": best,
        "final_html": str(final_html),
        "stop_reason": stop_reason,
        "accepted_rounds": accepted_rounds,
        "placeholder": {
            "baseline": int(start_placeholder.get("confirmed") or 0),
            "final": int(end_placeholder.get("confirmed") or 0),
            "raw": int(end_placeholder.get("raw") or 0),
        },
        "baseline": {
            "metrics": baseline.get("metrics") or {},
            "composite": composite_score(baseline.get("metrics") or {}, profile),
            "inline_svg": int(baseline.get("inline_svg") or 0),
            # v2.4：首轮 `best` 的 gate 也要在——`decide()` 的第一轮比较基准是它，
            # 缺了就只剩 metrics，锚点/媒体守卫无从重放。
            "gate": dict(baseline.get("gate") or {}),
            "html": str(baseline.get("html") or ""),
            "browser_png": str(baseline.get("browser_png") or ""),
        },
    }
