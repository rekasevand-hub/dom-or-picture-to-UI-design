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

import numpy as np

import logging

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
import unicodedata
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parents[2]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

_log = logging.getLogger(__name__)

SCHEMA_VERSION = "hybrid-grounding-pack/2.5"
# 提示词里给模型看的附图最大边长。v2.5 附图带 40px 外置刻度尺，刻度数字就是
# 原图 CSS 像素——缩得越少数字越清楚。2560 让 1920 页 1:1、2544 页只缩到 0.99。
PROMPT_IMAGE_MAX_EDGE = 2560
# 素材候选：面积与"非平坦度"双门槛，用来挑 Logo / 头像 / 插画这类真实位图。
ASSET_MIN_AREA = 900
#: 一页最多切多少张小素材。原来 8 张：58同城 这种"22 个服务图标"的页面只够切到
#: 前 8 个（按面积降序），剩下的模型只能画纯色块/字母占位（v1.9 实测两轮都栽在这）。
#: 18 张仍差 6 个，提到 26 后实测覆盖 9/10 个服务图标（唯一漏的"家具维修"与
#: 热门徽章粘连，属连通域合并，不是上限问题）。
ASSET_MAX_COUNT = 26
ASSET_MAX_AREA_RATIO = 0.08
ASSET_VARIANCE_MIN = 26.0
# Round 1 的重试次数：同一 prompt 上模型偶尔会把深色页写成浅色，重试一次取较好的那份。
ROUND1_ATTEMPTS = 2
# 结构门禁：绝对定位元素占可见元素的比例上限。超过即判定"绝对定位 div 海洋"（结构退化）。
ABSOLUTE_RATIO_MAX = 0.15
# 结构门禁：文案覆盖率下限。低于此值说明它在"贴图/留白"，不是在还原页面。
TEXT_COVERAGE_MIN = 0.60
# 文本-控件碰撞：交叠占较小一方面积的比例。过半 + 像素面积够大 → 硬失败；
# 其余只记 warning（轻微压边很常见，不该一票否决）。
LABEL_OVERLAP_HARD_RATIO = 0.5
LABEL_OVERLAP_HARD_AREA = 1200
# 门禁原因分级：硬失败是"这份稿子不能用"，软失败只是"有瑕疵"。
# 择优时硬失败仍一票否决；软失败只扣分，不再无条件压倒分数更高的候选。
HARD_REASONS = {
    "aborted-runaway",
    "output-truncated",
    "absolute-ratio",
    "text-coverage",
    "label-overlap",
}
SOFT_REASONS = {"canvas-overflow", "nav-missing", "layout-drift"}
#: `within15` 落后同批最佳多少分算"整页失真"（只罚分，不否决）。
W15_COLLAPSE_DROP = 15.0
W15_COLLAPSE_PENALTY = 3.0
#: 每处 `media-*` 几何问题的扣分（重贴/压字/漂移/出界）。
#: 媒体贴错（重贴/叠字/漂移/出界）每条扣 3 分：4 张图全贴串就是 -12，
#: 足以压过"别处多修了两个像素"的噪声，让归位正确的稿子在 _pick_best 里必胜。
MEDIA_ISSUE_PENALTY = 3.0
#: 宽高比错配单独再扣一次：横幅填进正方形卡片是"看得见但不致命"的假，
#: 与重贴/压字不同级，扣分要更轻、但要能压过"别处多修两像素"。
MEDIA_ASPECT_PENALTY = 2.0
#: 整页纵向/横向系统性漂移：锚点中位误差超过这个像素就算"骨架错位"。
#: 45px ≈ 一个 14px 字号行的三倍行高，肉眼能直接看出"整块往下掉了"。
LAYOUT_DRIFT_MEDIAN_PX = 45.0
LAYOUT_DRIFT_PENALTY = 2.5
#: v2.2：漂移扣分随中位误差**渐进增长**再封顶。固定 2.5 的问题是同批四稿
#: 全触发时等于大家一起减 2.5，对排序毫无区分度（p5 实测 16/16 触发、
#: median_err 71~225 却被拉平）。线性段从 45px 起步，到 180px 触顶。
LAYOUT_DRIFT_PENALTY_MAX = 4.6
LAYOUT_DRIFT_FULL_PX = 180.0
#: `crop_*` 切片错位（头像/点赞/刮刮乐小人跑到别的区块）。单条 1.2 分、总封顶
#: 4.0 分：图标页动辄十几个切片，逐条扣会把分值淹掉；但一张都不管又等于放任
#: "看得见但不致命"的假。封顶保证最多扣掉一个媒体图的量级。
CROP_DRIFT_CENTRE = 150
CROP_DRIFT_PENALTY = 1.2
CROP_DRIFT_PENALTY_CAP = 4.0
#: 媒体问题总扣分封顶。旧口径逐条 3 分，10 条就是 -30：p5 实测一稿把
#: 30 分的版面差距整个淹掉，选出"媒体零错误但版面更差"的稿子。
MEDIA_ISSUE_PENALTY_CAP = 12.0
#: 锚点几何扣分：出画布每个 -2；匹配率落后最佳 >0.08 或中位误差多 40px 各 -2。
ANCHOR_OFFSCREEN_PENALTY = 2.0
ANCHOR_RATE_PENALTY = 2.0
ANCHOR_ERR_PENALTY = 2.0
SOFT_REASON_PENALTY = 0.75
# 关思考档的两个止损阀：默认输出上限收口到 20000，正文超过 36000 字符直接掐流。
# 依据：`none` 档实测出现过 58,749 字符的失控生成，白烧 229s 还被 max_tokens 截断。
# 10000 → 14000 → 20000：58同城那类密集门户的 R1 正文在 14000 上仍会被截断
# （finish=length，整份作废、白烧 106s）；20000 仍远小于 36000 的失控阀。
NO_THINKING_MAX_TOKENS = 20000
RUNAWAY_CHARS = 36000
# 表格识别：连续多少行同列数才当表；列数下限刻意取 3——两列且每行两格，多半是
# "标签 | 取值"的表单行，不是数据表（FluxWeaver 的表单正是这个形状）。
TABLE_MIN_ROWS = 3
TABLE_MIN_COLS = 3
# 只剩一两个字的容器不值得单独成一个区块：ERP 页的物理检测会给每个"取值"套一个
# 小卡片（"auto_backup"、"2026-11-02 3:30:00"…），单独成块会把「标签 | 取值」
# 拆到两个区块里，模型只能靠猜。小于这个面积占比且只有一行文字的，直接退回
# 页级桶，按视觉行重新成组。
MIN_SECTION_AREA_RATIO = 0.02

from . import protocol as _protocol
from . import ruler as _ruler

from src.app.utils.unicode_image import imread_unicode, imwrite_unicode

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


def _looks_like_input_box(patch, box: list[int], texts: list[dict]) -> bool:
    """细长矩形 + 大片同色底 + 内含 OCR 文字 —— 这是控件，不是插图。

    v2 把 FluxWeaver 顶栏的输入框、工具栏按钮都裁成了 assets，模型照着贴图，
    页面上就出现"auto_backup 截图""暂停自动刷新 截图"。判据用实测分布定：
    控件的宽高比普遍 ≥1.9、纯色占比 ≥0.55，且框内一定有字；而图标/印章/Logo
    的宽高比接近 1、或者框内没有文字。
    """
    import numpy as np

    x, y, w, h = (int(v) for v in box)
    if w <= 0 or h <= 0:
        return False
    inside = [
        item
        for item in texts
        if item["box"][0] >= x - 2
        and item["box"][0] + item["box"][2] <= x + w + 2
        and item["box"][1] >= y - 2
        and item["box"][1] + item["box"][3] <= y + h + 2
    ]
    if not inside:
        return False  # 图标 / 插画 / 印章：框内没有文字
    flat = patch.reshape(-1, patch.shape[-1]).astype(float)
    median = np.median(flat, axis=0)
    close = float((np.abs(flat - median).max(axis=1) <= 12).mean())
    aspect = w / float(h)
    if aspect >= 3.0:
        return True  # 极宽 + 有字：输入框 / 工具栏 / 按钮条，一律不进素材
    if aspect >= 1.9 and close >= 0.5:
        return True
    inner = patch[3:-3, 3:-3] if h > 10 and w > 10 else patch
    inner_std = float(np.std(inner.reshape(-1, patch.shape[-1]))) if inner.size else 0.0
    if inner_std < 8.0:
        return True  # 内部近乎全平：空输入框
    span = max((float(item["box"][2]) for item in inside), default=0.0)
    return span >= 0.5 * w and inner_std < 30.0


#: 品牌块候选的最大字高（OCR 框高）：全框都不超过它就是"纯小字页眉工具条"。
#: 22px 是 16~17px 正文对应的 OCR 框高（框比字形高约 10%），再大就可能是字标。
LOGO_PLAIN_TEXT_MAX_H = 22
#: 框内"明显彩色"像素占比达到它就当成彩色图形标志，即便全是小字也放行。
LOGO_COLOUR_BLOCK_MIN = 0.03


def _colour_block_ratio(patch) -> float:
    """框内"明显彩色"像素占比（饱和度够高、亮度不贴黑白两端）。"""
    import cv2
    import numpy as np

    if patch is None or getattr(patch, "size", 0) == 0:
        return 0.0
    if patch.ndim != 3:
        return 0.0
    hsv = cv2.cvtColor(patch, cv2.COLOR_RGB2HSV)
    sat = hsv[..., 1].astype(np.float32)
    val = hsv[..., 2].astype(np.float32)
    colourful = (sat >= 70) & (val >= 40) & (val <= 245)
    return float(colourful.mean())


def _ink_runs(flags, *, min_gap: int = 8) -> list[tuple[int, int]]:
    """一维布尔投影的连续段（段间空隙 ≥min_gap 就断开）。"""
    segments: list[tuple[int, int]] = []
    start = -1
    gap = 0
    for index in range(len(flags)):
        if flags[index]:
            if start < 0:
                start = index
            gap = 0
        elif start >= 0:
            gap += 1
            if gap >= min_gap:
                segments.append((start, index - gap + 1))
                start = -1
                gap = 0
    if start >= 0:
        segments.append((start, len(flags)))
    return [seg for seg in segments if seg[1] > seg[0]]


def _ink_row_segments(ink, *, min_gap: int = 8) -> list[tuple[int, int]]:
    """墨迹行投影的连续段。"""
    return _ink_runs(ink.any(axis=1), min_gap=min_gap)


def _ink_col_span(ink, *, min_width: int = 16, join_gap: int = 24) -> tuple[int, int] | None:
    """墨迹列投影的"主体"左右界。

    先把长横线摘掉再投影：一条横贯整行的浅色分割线会让 `any(axis=0)` 处处为真，
    把左界拉到 x=0，裁出来的品牌块左边就带上一大片空白。摘线后再丢掉宽度
    <min_width 的碎段，并把间距 ≤join_gap 的相邻段并起来（同一个品牌锁定组合
    内部的图形与字标之间不会有更大的缝）。
    """
    import cv2
    import numpy as np

    arr = (np.asarray(ink).astype(np.uint8)) * 255
    rules = cv2.morphologyEx(arr, cv2.MORPH_OPEN, np.ones((1, 25), np.uint8))
    clean = (cv2.subtract(arr, rules) > 0) if rules.any() else (arr > 0)
    runs = [
        seg
        for seg in _ink_runs(clean.sum(axis=0) >= 2, min_gap=1)
        if seg[1] - seg[0] >= min_width
    ]
    if not runs:
        # 实心色块（艺术字底、彩色标）摘掉长横线后只剩两条 1~2px 的竖边，
        # 过不了宽度门。这时退回"未摘线"的投影：横线污染只可能发生在
        # 有贯穿线的页面上，而那种页面上面那一步已经能给出结果。
        runs = [
            seg
            for seg in _ink_runs((arr > 0).any(axis=0), min_gap=1)
            if seg[1] - seg[0] >= min_width
        ]
    if not runs:
        return None
    left, right = runs[0]
    for start, end in runs[1:]:
        if start - right <= join_gap:
            right = end
        else:
            break
    return int(left), int(right)


def _brand_logo_asset(
    image, canvas: tuple[int, int], macro: dict, texts: list[dict], out_dir: Path
):
    """抠顶栏左上角的完整品牌块（**不**先按 OCR 框挖空）。

    v2 先把 OCR 文本框从掩膜里抠掉再找连通域，FluxWeaver 的汽车 Logo 字标被挖走、
    剩下的弧形过不了面积门槛，整块 Logo 漏出 assets——模型只好拿 CSS 画两条弧，
    到 Figma 就变成两条平色带。

    这里换成"墨迹裁剪"：在顶栏左上角找有墨的行段，取**最高的那一行段**当品牌块
    （页眉工具行只有 20~30px，品牌字标通常 60~120px），再横向并上紧邻的字标。

    v1.8 修正两处（均为通用规则，不看页面）：
    1. `plain` 布局没有 topbar，旧代码把头部区域压到 48px，只看得到顶部的
       "其他【切换城市】"工具行，Logo 根本没进视野；
    2. 过滤只在候选**打分之后**做，且判据是"细长条 + 有字"——横排艺术字字标
       也被一起杀了。改成候选阶段逐个过：**仅**剔除"框内所有 OCR 字高 ≤22px
       且没有彩色图形/多色块"的纯小字工具条，被剔除时由次优候选递补。
    """
    import cv2
    import numpy as np

    width, height = canvas
    topbar_h = int((macro.get("topbar") or {}).get("height") or 0)
    # 没有顶栏（plain 布局）时，品牌块会落到 y≈90~200：窗口必须够高才看得见它，
    # 否则只截到最上面那行"其他【切换城市】"工具条。有顶栏的页面沿用 v1.7 的窗口
    # 与裁切范围（顶栏高 + 6，上限 160），已验收页面一像素都不动。
    plain_shell = topbar_h < 24
    if plain_shell:
        area_h = int(min(height, max(topbar_h + 6, 240)))
    else:
        area_h = int(min(height, max(topbar_h + 6, 48), 160))
    area_w = int(min(width, 420))
    if area_w < 80 or area_h < 24:
        return None, None

    zone = image[0:area_h, 0:area_w]
    gray = cv2.cvtColor(zone, cv2.COLOR_RGB2GRAY)
    lap = cv2.Laplacian(cv2.GaussianBlur(gray, (5, 5), 0), cv2.CV_32F, ksize=3)
    ink = cv2.blur(np.abs(lap), (9, 9)) > 10.0
    if not ink.any():
        return None, None

    # 品牌图形区上限 260px（再宽就不是图标而是整条导航了）
    icon_zone = min(area_w, 260)
    icon_ink = ink[:, :icon_zone]
    cols = np.where(icon_ink.any(axis=0))[0]
    if cols.size == 0:
        return None, None
    x0, x1 = int(cols.min()), int(cols.max()) + 1

    # 行段候选：按高度降序。只有"最高段明显压过其余段"时才改用段边界，
    # 否则维持原来的全部墨迹外接框（避免把顶栏细线一起算进来时误裁）。
    segments = _ink_row_segments(ink)
    spans: list[tuple[int, int]] = []
    segmented = False
    # 行段只在 plain 布局启用：那里顶部有一行独立的"其他【切换城市】"工具行；
    # 有顶栏的页面整条顶栏就是一块品牌区，按段切反而会切掉上下沿。
    # 所有段都进候选（按高度降序）：最优段若是纯小字工具条被剔除，次优段自动递补，
    # 不至于因为"最上面那行是工具行"就把品牌块整个置空。
    if plain_shell and len(segments) >= 2:
        ordered = sorted(segments, key=lambda seg: -(seg[1] - seg[0]))
        tallest = ordered[0][1] - ordered[0][0]
        runner = ordered[1][1] - ordered[1][0]
        if tallest >= 1.6 * max(1, runner):
            spans = [tuple(seg) for seg in ordered]
            segmented = True
    if not spans:
        rows = np.where(icon_ink.any(axis=1))[0]
        if rows.size == 0:
            return None, None
        spans = [(int(rows.min()), int(rows.max()) + 1)]

    logo_text_boxes = [[int(v) for v in it["box"]] for it in texts]
    assets_dir = out_dir / "assets"
    for seg_y0, seg_y1 in spans:
        seg_y0 = max(0, seg_y0)
        seg_y1 = min(area_h, seg_y1)
        cy0, cy1 = seg_y0, seg_y1
        if segmented:
            # 分段胜出时，列投影也只看这一段：整区域的列投影会被顶栏边框/滚动条
            # 从 x=0 拉起来，裁出来的品牌块左边带一大片空白。
            span = _ink_col_span(ink[seg_y0:seg_y1, :icon_zone])
            if span is None:
                continue
            cx0, cx1 = span
        else:
            cx0, cx1 = x0, x1
        # 只并"紧贴图形右侧"的字标（24px 内）；菜单项离得远，不会被拉进来
        for tb in logo_text_boxes:
            if tb[1] + tb[3] > cy1 + 10 or tb[1] < cy0 - 10:
                continue
            if tb[0] <= cx1 + 24 and tb[0] + tb[2] >= cx0 - 8:
                cx0 = min(cx0, tb[0])
                cy0 = min(cy0, tb[1])
                cx1 = max(cx1, tb[0] + tb[2])
                cy1 = max(cy1, tb[1] + tb[3])

        pad_x, pad_y = 6, 4
        bx0 = max(0, cx0 - pad_x)
        by0 = max(0, cy0 - pad_y)
        bx1 = min(width, cx1 + pad_x)
        by1 = min(area_h, cy1 + pad_y)
        bw = bx1 - bx0
        bh = by1 - by0
        if bw < 72 or bh < 20 or bw * bh > width * height * 0.05:
            continue

        # 纯小字页眉工具条（"其他【切换城市 广州】登录 注册"）不是品牌块：
        # 框内所有 OCR 字都不高、又没有彩色图形 —— 让模型用文字正常排。
        # 含大字号品牌艺术字或彩色图形标志的一律放行（横排艺术字不得误杀）。
        patch = image[by0:by1, bx0:bx1]
        colour = _colour_block_ratio(patch)
        inside_heights = [
            tb[3]
            for tb in logo_text_boxes
            if tb[0] >= bx0 - 2
            and tb[0] + tb[2] <= bx1 + 2
            and tb[1] >= by0 - 2
            and tb[1] + tb[3] <= by1 + 2
        ]
        plain_text_only = bool(inside_heights) and max(inside_heights) <= LOGO_PLAIN_TEXT_MAX_H
        if plain_text_only and colour < LOGO_COLOUR_BLOCK_MIN:
            continue  # 纯小字工具条：换下一个候选（可能是下方的真正品牌块）

        assets_dir.mkdir(parents=True, exist_ok=True)
        _write_png(assets_dir / "brand_logo.png", patch)
        record = {
            "path": "assets/brand_logo.png",
            "width": int(bw),
            "height": int(bh),
            "placement": _placement_label([bx0, by0, bw, bh], canvas),
            "kind": "logo",
        }
        return record, [bx0, by0, bw, bh]
    return None, None


#: 已烘焙进切片的短标签：≤4 字、且 ≥55% 面积落在 crop 框内。它们和图标一起
#: 变成了像素，HTML 再写一遍就会叠出第二枚（"热门"重影实测）。识别出来后要同时
#: 从 `content_outline` 与文案覆盖率期望池里剔除——不重画的稿子不该被 coverage 扣分。
BAKED_BADGE_MIN_CHARS = 2   # 单字多半是 OCR 碎片（`源`），删掉会误伤真文案
BAKED_BADGE_MAX_CHARS = 4
BAKED_BADGE_MIN_INSIDE = 0.55


def _baked_badge_texts(box: list[int], texts: list[dict] | None) -> list[str]:
    """这个 crop 框里"已经变成像素"的短标签（图标角标 / 插画内嵌角标）。

    与 `_is_badge_text_box` 的区别：后者只判**图标尺度**的角标（用于放行含字按钮
    的过滤），这里不设尺寸上限——148×119 的插画里也可能印着 `涨薪 / 免费发布`，
    它们同样是像素，同样不该被 HTML 重画。
    """
    import re

    out: list[str] = []
    bx, by, bw, bh = (int(v) for v in box[:4])
    if bw <= 0 or bh <= 0:
        return out
    for item in texts or []:
        text = str((item or {}).get("text") or "").strip()
        if not text or not (BAKED_BADGE_MIN_CHARS <= len(text) <= BAKED_BADGE_MAX_CHARS):
            continue
        if not re.search(r"[\u4e00-\u9fffA-Za-z]", text):
            continue
        try:
            tx, ty, tw, th = (int(v) for v in (item.get("box") or []))
        except (TypeError, ValueError):
            continue
        if tw <= 0 or th <= 0:
            continue
        inside_x = min(bx + bw, tx + tw) - max(bx, tx)
        inside_y = min(by + bh, ty + th) - max(by, ty)
        if inside_x <= 0 or inside_y <= 0:
            continue
        if (inside_x * inside_y) / float(tw * th) >= BAKED_BADGE_MIN_INSIDE:
            out.append(text)
    return out


def _strip_baked_badges(outline: list[dict], counts: dict[str, int]) -> int:
    """把已烘焙角标的文案从 `content_outline` 里按**整 token** 剔除。

    `_line_texts()` 用 ` ｜ ` 连接同一行，所以这里按同一分隔符切分、只删除与角标
    完全相等的 token（`热门` 会被删，`热门服务` 不会被误伤）。返回删掉的 token 数。
    """
    removed_tokens: list[str] = []
    _strip_baked_badges.last_removed = removed_tokens  # type: ignore[attr-defined]
    remaining = {k: int(v) for k, v in (counts or {}).items() if int(v) > 0}
    if not remaining:
        return 0
    removed = 0
    for section in outline or []:
        items = section.get("items")
        if not isinstance(items, list):
            continue
        rebuilt: list[str] = []
        for line in items:
            if not isinstance(line, str):
                rebuilt.append(line)
                continue
            kept: list[str] = []
            for part in line.split(" ｜ "):
                token = part.strip()
                if remaining.get(token, 0) > 0:
                    remaining[token] -= 1
                    removed += 1
                    removed_tokens.append(token)
                    continue
                kept.append(part)
            if kept:
                rebuilt.append(" ｜ ".join(kept))
        section["items"] = rebuilt
    _strip_baked_badges.last_removed = removed_tokens  # type: ignore[attr-defined]
    return removed


def _extract_asset_crops(
    image,
    text_boxes: list[list[int]],
    out_dir: Path,
    canvas: tuple[int, int],
    texts: list[dict] | None = None,
    skip_boxes: list[list[int]] | None = None,
    boxes_out: list[list[int]] | None = None,
    profile=None,
) -> list[dict]:
    """从原图里挑"真实位图素材"并裁出来（Logo / 头像 / 插画）。

    判据刻意保守：先抹掉 OCR 文本框（文字由 HTML 原生写，裁进来只会变成糊字），
    再找"颜色不平坦 + 面积够 + 不是整块底色"的连通域。宁少不滥——多裁一块背景
    就会让模型拿它当插图用，反而更差。
    """
    import cv2
    import numpy as np

    knobs = _perc_knobs(profile)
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
        if area < knobs.asset_min_area or area > w * h * ASSET_MAX_AREA_RATIO:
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
    skip_boxes = skip_boxes or []
    kept: list[list[int]] = []
    for area, box in candidates:
        if any(_overlap_ratio(box, other) > 0.5 for other in kept):
            continue
        if any(_overlap_ratio(box, other) > 0.5 for other in skip_boxes):
            continue  # 品牌 Logo 已经单独出图，别重复
        patch = image[box[1] : box[1] + box[3], box[0] : box[0] + box[2]]
        if patch.size and _looks_like_input_box(patch, box, texts or []):
            continue
        if patch.size and _sparse_glyph(patch, box):
            continue  # 按钮里的 `→`、单个字形的碎片，不是可复用素材
        if _contains_readable_text(box, texts or [], profile=profile):
            continue  # 纯色红底 `充值` / `议价` 这类含字按钮：贴进侧栏当图标就废了
        kept.append(box)
        if len(kept) >= knobs.asset_max_count:
            break
    assets_dir = out_dir / "assets"
    assets_dir.mkdir(parents=True, exist_ok=True)
    records = []
    for order, box in enumerate(sorted(kept, key=lambda b: (b[1], b[0]))):
        x, y, bw, bh = box
        # 角标原样留在切片里：抹白会在图标右上留缺口，而模型把 HTML 角标画在
        # 图标上方、盖不住缺口（v2.0.1 实测 4 枚全露）。改为"切片自带 + 文案层剔除"。
        crop = image[y : y + bh, x : x + bw]
        baked = _baked_badge_texts(box, texts)
        name = f"crop_{order}.png"
        _write_png(assets_dir / name, crop)
        records.append(
            {
                "path": f"assets/{name}",
                "width": int(bw),
                "height": int(bh),
                "box": [int(box[0]), int(box[1]), int(bw), int(bh)],
                "baked_badges": baked,
                "placement": _placement_label(box, canvas),
                "kind": "illustration" if bw * bh > 4096 else "icon",
            }
        )
    if boxes_out is not None:
        boxes_out.extend([list(box) for box in sorted(kept, key=lambda b: (b[1], b[0]))])
    return records


#: 中大型富媒体区（图表/二维码/样机/艺术字 Logo）的切片口径。与小图标素材分开：
#: 这类区域**画不出来**（曲线、二维码、照片），必须 1:1 嵌原图；但纯文本表格、
#: 纯色卡片必须继续走原生 HTML，否则整页就退化成一张图。
MEDIA_MIN_AREA_RATIO = 0.008
MEDIA_MAX_AREA_RATIO = 0.35
MEDIA_MAX_COUNT = 6
MEDIA_EDGE_MIN = 0.025
MEDIA_TEXT_MAX_RATIO = 0.35
MEDIA_MIN_SIDE = 56
#: 长宽比上限：`max(w/h, h/w)` 超过它的都是细长边条（右侧工具栏/滚动条/分隔带），
#: 不是图表也不是配图——整条贴进去只会把一排图标压成一条。
MEDIA_MAX_ASPECT = 3.5
#: 贴住画布右缘、且窄于这个宽度的条带按滚动条/贴边工具条处理，不切。
MEDIA_EDGE_STRIP_WIDTH = 96


def _extract_media_assets(
    image,
    text_boxes: list[list[int]],
    out_dir: Path,
    canvas: tuple[int, int],
    *,
    skip_boxes: list[list[int]] | None = None,
    texts: list[dict] | None = None,
    profile=None,
) -> tuple[list[dict], list[list[int]]]:
    """切出"必须嵌原图才不失真"的中大型视觉区（零 Token、纯确定性）。

    为什么不用整图连通域：渐变顶栏、分隔线、阴影会把整页连成一条条横带，
    真正要切的图表反而被并进顶栏。这里改成**网格热度图**：16px 一格的边缘
    密度 + OCR 文字覆盖率，先判"这一格是不是复杂图形"，再在格子级别上合并成块。

    判据（全部通用，不看页面）：
    - 面积占画布 0.8%~35%，短边 ≥56px，高 ≥90px，长宽比 ≤8（顶栏/分隔线被挡掉）；
    - 去掉 OCR 文字后仍有 ≥5% 边缘密度（曲线/网格/照片满足，纯色卡片不满足）；
    - OCR 覆盖率 ≤28%（纯文字表格被这条挡掉）；
    - 横向长线 ≥8 条且非横向边缘占比 <45% 的，判为表格，不切；
    - 与已切 Logo/徽章重叠 >50% 的不重复切。

    返回 `(records, boxes)`；`kind` 固定为 `media`，另带 `media_type`。
    """
    import cv2
    import numpy as np

    knobs = _perc_knobs(profile)
    height, width = int(canvas[0]), int(canvas[1])
    if image is None or getattr(image, "size", 0) == 0:
        return [], []
    h, w = image.shape[:2]
    canvas_area = float(max(1, width * height))

    gray = cv2.cvtColor(image, cv2.COLOR_RGB2GRAY) if image.ndim == 3 else image
    edges = cv2.Canny(gray, 60, 150)
    cell = 16
    cols, rows = max(1, w // cell), max(1, h // cell)

    # 长横线先摘掉再做热度图：表格的分隔线、卡片的上边线都是横的，留着它们会把
    # 图表和右边的表格连成一整块（实测：一块 840×300 的"图表"里一半是表格）。
    # 图表自己也有网格线，但曲线/柱体/竖轴是竖的与斜的，摘掉横线后仍然有热度。
    horizontal_rules = cv2.morphologyEx(edges, cv2.MORPH_OPEN, np.ones((1, 25), np.uint8))
    heat_edges = cv2.subtract(edges, horizontal_rules)
    ink = (heat_edges > 0).astype(np.float32)
    # 按格子累加边缘像素
    ink_sum = cv2.resize(ink, (cols, rows), interpolation=cv2.INTER_AREA)
    text_mask = np.zeros((h, w), np.float32)
    for box in text_boxes or []:
        try:
            bx, by, bw, bh = (int(v) for v in box)
        except (TypeError, ValueError):
            continue
        cv2.rectangle(text_mask, (max(0, bx - 2), max(0, by - 2)),
                      (min(w - 1, bx + bw + 2), min(h - 1, by + bh + 2)), 1.0, -1)
    text_cell = cv2.resize(text_mask, (cols, rows), interpolation=cv2.INTER_AREA)
    std_map = cv2.resize(
        cv2.blur(gray.astype(np.float32), (9, 9)), (cols, rows), interpolation=cv2.INTER_AREA
    )

    hot = (
        (ink_sum >= 0.02)
        & (text_cell <= 0.6)
    )
    grid = (hot.astype(np.uint8)) * 255
    grid = cv2.morphologyEx(grid, cv2.MORPH_CLOSE, np.ones((3, 3), np.uint8))
    count, labels, stats, _ = cv2.connectedComponentsWithStats(grid, 8)

    skip = list(skip_boxes or [])
    headline_boxes: list[list[int]] = []
    candidates: list[list[int]] = []
    for index in range(1, count):
        gx, gy, gw, gh, _area = (int(v) for v in stats[index])
        x, y = gx * cell, gy * cell
        bw, bh = min(w - x, gw * cell), min(h - y, gh * cell)
        if bw < knobs.media_min_side or bh < max(knobs.media_min_side, 90):
            continue
        ratio = (bw * bh) / canvas_area
        if ratio < knobs.media_min_area_ratio or ratio > knobs.media_max_area_ratio:
            continue
        if max(bw / float(bh), bh / float(bw)) > knobs.media_max_aspect:
            continue
        if x + bw >= width - 24 and bw <= MEDIA_EDGE_STRIP_WIDTH:
            continue  # 贴右边极窄条：滚动条 / 贴边工具条
        if bw > w * 0.92 and bh > h * 0.92:
            continue
        box = [x, y, bw, bh]
        if any(_overlap_ratio(box, other) > 0.5 for other in skip):
            continue
        crop_edges = edges[y : y + bh, x : x + bw]
        if crop_edges.size == 0:
            continue
        if float((crop_edges > 0).mean()) < MEDIA_EDGE_MIN:
            continue
        text_ratio = _text_cover_ratio(box, text_boxes or [])
        if text_ratio > MEDIA_TEXT_MAX_RATIO:
            continue
        # 大字号常规文本为主的块（吸底文字横幅、大标题卡片）不切：这些字必须由
        # HTML 原生画。判据只看"框内最大的那段 OCR 文本有多高"，与文案无关。
        if text_ratio >= 0.06 and _max_text_height(box, text_boxes or []) >= max(26, int(bh * 0.06)):
            # 大字横幅：整块不切（文字要可编辑），但里面可能压着二维码/样机/图表，
            # 掩掉 OCR 文本后再做一次子连通域，把非文本部分单独切出来。
            headline_boxes.append(box)
            continue
        if _looks_like_rule_grid(crop_edges) and text_ratio > 0.10:
            continue  # 表格：横线为主 + 有文字 → 保持可编辑
        candidates.append(box)

    # 大字横幅里的非文本块（二维码/样机/图表）要单独切出来。这里必须按**面积降序**
    # 取前几个：连通域是按扫描顺序返回的，按原顺序截断会把页面下方的大横幅整个漏掉
    # （t3 底部横幅的二维码就是这么丢的）。
    headline_boxes.sort(key=lambda b: b[2] * b[3], reverse=True)
    for parent in headline_boxes[:5]:
        for child in _sub_regions_after_masking(
            image, edges, parent, text_boxes or [], canvas_area, profile=profile
        ):
            if any(_overlap_ratio(child, other) > 0.5 for other in skip):
                continue
            candidates.append(child)

    candidates.sort(key=lambda b: b[2] * b[3], reverse=True)
    # v2.1：先沿竖直沟槽把"多卡合并块"拆开，再滤掉平涂彩底的横幅残片，
    # 最后**重新按面积排序**——拆出来的碎片必须先跟原候选一起比面积，
    # 否则邻卡的大图会被碎片的先占位挤掉（p5 的 3 SETS 商品卡就是这么丢的）。
    candidates = _split_media_grooves(image, candidates, profile=profile)
    candidates = [
        box for box in candidates if not _looks_like_flat_panel(image, box, profile=profile)
    ]
    candidates.sort(key=lambda b: b[2] * b[3], reverse=True)
    picked: list[list[int]] = []
    for box in candidates:
        if any(_overlap_ratio(box, other) > 0.5 for other in picked):
            continue
        picked.append(box)
        if len(picked) >= MEDIA_MAX_COUNT:
            break
    picked = [
        _absorb_axis_labels(box, texts, canvas, [o for o in picked if o is not box])
        for box in picked
    ]

    assets_dir = out_dir / "assets"
    assets_dir.mkdir(parents=True, exist_ok=True)
    # 编号必须按**阅读顺序**（行带 → 从左到右），不能按面积也不能按 (y, x) 硬排：
    # 同一行卡片的 y 会因为标题多一行差出几十像素，硬排会把最左边那张排到最后，
    # 模型按 media_0/1/2 顺序填图时就系统性错位（t2 三张分时图循环贴串就是这么来的）。
    ordered = _reading_order_boxes(picked)
    records: list[dict] = []
    for order, box in enumerate(ordered):
        x, y, bw, bh = box
        crop = image[y : y + bh, x : x + bw]
        name = f"media_{order}.png"
        _write_png(assets_dir / name, crop)
        records.append(
            {
                "path": f"assets/{name}",
                "width": int(bw),
                "height": int(bh),
                # 精确目标坐标：多图并列卡片靠它绝对定位，不再靠 placement 猜
                "box": [int(x), int(y), int(bw), int(bh)],
                # 最近的一条 OCR 标题：给模型"这张图属于哪个卡片"的对号入座依据
                "near": _nearby_title(box, texts or [{"box": b} for b in (text_boxes or [])]),
                "placement": _placement_label(box, canvas),
                "kind": "media",
                "media_type": _media_type(crop),
            }
        )
    return records, ordered


#: 坐标轴刻度文字的尺码/位置窗：热力图把刻度字当"文字"抹掉，图表切片就会
#: 从绘图区起切——左缘丢掉 `500` 的首位、顶边丢掉整条 `1000` 刻度线。
#: 这里只按几何把**紧邻**切片的数字刻度吸回切片，不做任何页面特判。
AXIS_LABEL_MAX_CHARS = 8
AXIS_LABEL_MAX_HEIGHT_RATIO = 0.20
AXIS_LABEL_LEFT_GAP_RATIO = 0.20
AXIS_LABEL_LEFT_INSIDE_RATIO = 0.09
AXIS_LABEL_TOP_GAP_RATIO = 0.42
AXIS_LABEL_TOP_INSIDE_RATIO = 0.14


def _absorb_axis_labels(
    box: list[int],
    texts: list[dict] | None,
    canvas: tuple[int, int],
    others: list[list[int]] | None = None,
) -> list[int]:
    """把紧贴图表切片的坐标轴刻度（左侧纵轴、顶部刻度）吸进切片。

    `1000 / 500 / 0` 这类刻度字在热力图上被当文字抹掉，连通域因此从绘图区
    起切：`media_3.png` 曾把 `500` 切成 `00`、并整条漏掉 `1000` 刻度线与
    图表顶部。判据只看「短数字 + 贴着边缘 + 高度远小于切片」，与页面无关。
    """
    import re

    bx, by, bw, bh = (int(v) for v in box[:4])
    if bw <= 0 or bh <= 0:
        return list(box)
    x0, y0 = bx, by
    x1, y1 = bx + bw, by + bh
    width, height = int(canvas[0]), int(canvas[1])
    for item in texts or []:
        text = str((item or {}).get("text") or "").strip()
        if not text or len(text) > AXIS_LABEL_MAX_CHARS:
            continue
        if re.search(r"[\u4e00-\u9fff]", text) or not re.search(r"\d", text):
            continue  # 刻度一定是数字串（含 `-9%`、`1,000`），汉字不是刻度
        try:
            tx, ty, tw, th = (int(v) for v in (item.get("box") or []))
        except (TypeError, ValueError):
            continue
        if tw <= 0 or th <= 0:
            continue
        if th > max(18, AXIS_LABEL_MAX_HEIGHT_RATIO * bh):
            continue  # 和切片同级的大字是标题，不是刻度
        centre_y = ty + th / 2.0
        if (
            by + 4 <= centre_y <= by + bh - 4
            and tx < bx
            and bx - AXIS_LABEL_LEFT_GAP_RATIO * bw <= tx + tw <= bx + AXIS_LABEL_LEFT_INSIDE_RATIO * bw
        ):
            x0 = min(x0, tx - 3)
            continue
        if (
            ty + th <= by + 4
            and ty >= by - AXIS_LABEL_TOP_GAP_RATIO * bh
            and tx + tw <= bx + AXIS_LABEL_TOP_INSIDE_RATIO * bw
            # 必须**贴着**这个切片的刻度栏：只按"在框左边 + 是数字"筛，页面别处
            # 的时间戳（`16:54`）也会满足条件，把整块不相干区域吸进来（实测）。
            and tx + tw >= bx - AXIS_LABEL_LEFT_GAP_RATIO * bw
        ):
            # 顶部刻度（`1000`）比左侧刻度更靠左，横坐标也要跟着放宽，
            # 否则只补回刻度线、首位仍然被切（v2.0.1 首轮实测）。
            y0 = min(y0, ty - 3)
            x0 = min(x0, max(int(bx - AXIS_LABEL_LEFT_GAP_RATIO * bw), int(tx) - 3))
    if x0 == bx and y0 == by:
        return list(box)
    x0, y0 = max(0, x0), max(0, y0)
    x1, y1 = min(width, x1), min(height, y1)
    expanded = [int(x0), int(y0), int(x1 - x0), int(y1 - y0)]
    if expanded[2] <= 0 or expanded[3] <= 0:
        return list(box)
    if max(expanded[2] / float(expanded[3]), expanded[3] / float(expanded[2])) > MEDIA_MAX_ASPECT:
        return list(box)  # 吸完变细长条，说明吸错了，放弃
    ratio = (expanded[2] * expanded[3]) / float(max(1, width * height))
    if ratio > MEDIA_MAX_AREA_RATIO:
        return list(box)
    if any(_overlap_ratio(expanded, other) > 0.5 for other in (others or [])):
        return list(box)  # 吸到隔壁卡片里了，放弃
    return expanded


def _reading_order_boxes(boxes: list[list[int]]) -> list[list[int]]:
    """按「行带 → 同行从左到右」排；同一视觉行的卡片允许几十像素的 y 抖动。"""
    ordered = sorted(boxes, key=lambda b: (b[1], b[0]))
    rows: list[dict] = []
    for box in ordered:
        centre_y = float(box[1]) + float(box[3]) / 2.0
        half = float(box[3]) / 2.0
        if rows:
            last = rows[-1]
            tol = max(48.0, 0.6 * max(half, last["half"]))
            if abs(centre_y - last["cy"]) <= tol:
                last["items"].append(box)
                last["cy"] = sum(float(b[1]) + float(b[3]) / 2.0 for b in last["items"]) / len(
                    last["items"]
                )
                last["half"] = max(last["half"], half)
                continue
        rows.append({"cy": centre_y, "half": half, "items": [box]})
    out: list[list[int]] = []
    for row in rows:
        out.extend(sorted(row["items"], key=lambda b: b[0]))
    return out


def _nearby_title(box: list[int], texts: list[dict]) -> str:
    """media 框上方（或框内上部）最近的一条 OCR 文字，当作"它属于哪个卡片"的锚。

    优先级：**含汉字** > 在框上方 > 更靠上 > 字号更大。卡片标题永远是中文短句，
    而紧贴框顶的那行是 `7554.37 -1.77% -135.97` 这种数字串——只按字号或距离排，
    数字串会赢（它的 OCR 框反而更高），模型就会拿数值当标题。
    """
    import re

    bx, by, bw, bh = (int(v) for v in box[:4])
    best: tuple[int, int, int, int, str] | None = None
    for item in texts or []:
        try:
            tx, ty, tw, th = (int(v) for v in item.get("box") or [])
        except (TypeError, ValueError):
            continue
        text = str(item.get("text") or "").strip()
        if len(text) < 2:
            continue  # 单字多半是图标旁的碎字，不是标题
        overlap = min(bx + bw, tx + tw) - max(bx, tx)
        if overlap < min(24, 0.25 * bw):
            continue
        above = by - 160 <= ty + th <= by + 2
        inside = by - 4 <= ty and ty + th <= by + 0.8 * bh
        if not (above or inside):
            continue
        cjk = 1 if re.search(r"[\u4e00-\u9fff]", text) else 0
        candidate = (cjk, 1 if above else 0, -ty, th, text)
        if best is None or candidate[:4] > best[:4]:
            best = candidate
    return (best[4][:24] if best else "")


def _max_text_height(box: list[int], text_boxes: list[list[int]]) -> int:
    """框内（重叠 ≥50%）最大那段 OCR 文本框的高度。"""
    tallest = 0
    for other in text_boxes:
        try:
            ox, oy, ow, oh = (int(v) for v in other)
        except (TypeError, ValueError):
            continue
        left, top = max(box[0], ox), max(box[1], oy)
        right = min(box[0] + box[2], ox + ow)
        bottom = min(box[1] + box[3], oy + oh)
        if right <= left or bottom <= top:
            continue
        if (right - left) * (bottom - top) < 0.5 * max(1, ow * oh):
            continue
        tallest = max(tallest, int(oh))
    return tallest




def _sub_regions_after_masking(
    image,
    edges,
    parent: list[int],
    text_boxes: list[list[int]],
    canvas_area: float,
    *,
    profile=None,
) -> list[list[int]]:
    """把父块里的 OCR 文本挖空，再在剩余区域做子连通域（找二维码/样机/图表）。

    只在"整块因大字文本被拒"时调用。子块仍要过面积下限、长宽比 ≤3.5、
    边缘密度与右缘窄条四道门——避免把横幅的纯底色边角切出来。
    """
    import cv2
    import numpy as np

    knobs = _perc_knobs(profile)
    px, py, pw, ph = [int(v) for v in parent]
    if pw < 80 or ph < 60:
        return []
    crop = edges[py : py + ph, px : px + pw]
    mask = (crop > 0).astype(np.uint8) * 255
    for box in text_boxes:
        try:
            bx, by, bw, bh = (int(v) for v in box)
        except (TypeError, ValueError):
            continue
        cv2.rectangle(
            mask,
            (bx - px - 4, by - py - 4),
            (bx - px + bw + 4, by - py + bh + 4),
            0,
            -1,
        )
    mask = cv2.morphologyEx(mask, cv2.MORPH_CLOSE, np.ones((13, 13), np.uint8))
    count, _labels, stats, _centroids = cv2.connectedComponentsWithStats(mask, 8)
    out: list[list[int]] = []
    for index in range(1, count):
        x, y, w, h, _area = (int(v) for v in stats[index])
        if w < knobs.media_min_side or h < knobs.media_min_side:
            continue
        if max(w / float(h), h / float(w)) > knobs.media_max_aspect:
            continue
        if (w * h) / canvas_area < knobs.media_min_area_ratio:
            continue
        gx, gy = px + x, py + y
        if float((crop[y : y + h, x : x + w] > 0).mean()) < MEDIA_EDGE_MIN:
            continue
        if gx + w >= image.shape[1] - 24 and w <= MEDIA_EDGE_STRIP_WIDTH:
            continue
        out.append([gx, gy, w, h])
    return out


def _text_cover_ratio(box: list[int], text_boxes: list[list[int]]) -> float:
    """OCR 文本框覆盖了这块区域的多少（0~1）。"""
    area = float(max(1, box[2] * box[3]))
    covered = 0.0
    for other in text_boxes:
        try:
            ox, oy, ow, oh = (int(v) for v in other)
        except (TypeError, ValueError):
            continue
        left = max(box[0], ox)
        top = max(box[1], oy)
        right = min(box[0] + box[2], ox + ow)
        bottom = min(box[1] + box[3], oy + oh)
        if right > left and bottom > top:
            covered += float(right - left) * float(bottom - top)
    return min(1.0, covered / area)


def _looks_like_rule_grid(crop_edges) -> bool:
    """裁剪区是不是"横线为主"的表格（横线 ≥8 条且非横向边缘 <45%）。"""
    import cv2
    import numpy as np

    if crop_edges is None or crop_edges.size == 0:
        return False
    h, w = crop_edges.shape[:2]
    total = float((crop_edges > 0).sum())
    if total <= 0:
        return False
    lines = cv2.HoughLinesP(
        crop_edges,
        1,
        np.pi / 180,
        threshold=40,
        minLineLength=max(40, int(w * 0.45)),
        maxLineGap=4,
    )
    if lines is None:
        return False
    horizontal = sum(1 for x1, y1, x2, y2 in lines[:, 0] if abs(int(y2) - int(y1)) <= 2)
    if horizontal < 8:
        return False
    mask = np.zeros_like(crop_edges)
    for x1, y1, x2, y2 in lines[:, 0]:
        cv2.line(mask, (int(x1), int(y1)), (int(x2), int(y2)), 255, 3)
    covered = float(((crop_edges > 0) & (mask > 0)).sum())
    return (covered / total) >= 0.55


# ── v2.1：平涂横幅残片过滤 + 合并块竖直沟槽拆分 ─────────────────────────
#
# 陌生页实测（p5）：绿底白字的"为什么选择 T…"公告横幅被切成左右两半，
# 当成 2 张商品图塞进商品卡；三合一的商品图（牛肉干 + 灰沙发 + 折叠梯）
# 被当成一张 1161×448 的宽图整块贴回去。两者都是"热力图只认边缘密度、
# 不认这块到底是图形还是色块"的必然结果。
#
# 判据全部与页面无关：
# - 平涂：一两个量化色占满 ≥86%、95% 像素落在 ≤24 种量化色内，且其中
#   有一种**彩色**（S≥0.35）占到 ≥30% —— 这是"色带/横幅"；折线图的底是
#   近白色（S≈0）、二维码是黑白（S≈0），都不会命中。
# - 沟槽：宽高比 >1.8 的候选里，存在**贯通全高、零边缘、低方差**的窄列带，
#   把多张商品图隔开。要求整块的行墨迹覆盖 ≥75% —— 文字行块（行间空白
#   也零墨迹）达不到这个值，不会被切开。
MEDIA_FLAT_TOP2_MIN = 0.86
MEDIA_FLAT_COLOURS_MAX = 24
MEDIA_FLAT_CHROMA_MIN = 0.35
MEDIA_FLAT_CHROMA_SHARE_MIN = 0.30
MEDIA_GROOVE_ASPECT_MIN = 1.8
MEDIA_GROOVE_ROW_COVER_MIN = 0.75
MEDIA_GROOVE_STD_MAX = 6.0
MEDIA_GROOVE_MIN_PX = 8
MEDIA_GROOVE_MAX_WIDTH_RATIO = 0.16
MEDIA_GROOVE_FRAGMENT_MIN_RATIO = 0.18


def _perc_knobs(profile) -> "PerceptionKnobs":
    """感知层旋钮：给了 profile 就用它的，没给就新建一份默认（值等于模块常量）。

    刻意**不**写回模块级常量：R1 四路 / Loop 两路并发时，任何一次写全局都会
    污染同批其他候选。默认值与模块常量的一致性由 `test_v24_tuning_profile.py` 绑定。
    """
    from src.tuning.profile import PerceptionKnobs

    return profile.perception if profile is not None else PerceptionKnobs()


def _gate_knobs(profile) -> "GateKnobs":
    """门禁 / 选优层旋钮（同上：显式透传，不碰全局）。"""
    from src.tuning.profile import GateKnobs

    return profile.gate if profile is not None else GateKnobs()


def _looks_like_flat_panel(image, box: list[int], *, profile=None) -> bool:
    """这块是不是"平涂彩底 + 文字"的 UI 横幅（而不是图形素材）。

    只做色彩统计，不做连通域：横幅的彩底会被白色标题切成好几段，按"最大
    单色块"判会把字多的那一半漏掉（p5 左右两半一漏一抓就是这么来的）。
    改用**跨步采样**而非缩放：面积均值会把字缘混出新颜色，c95 一超标就漏判。
    """
    import cv2
    import numpy as np

    knobs = _perc_knobs(profile)
    x, y, w, h = (int(v) for v in box[:4])
    if w <= 0 or h <= 0:
        return False
    crop = image[max(0, y) : y + h, max(0, x) : x + w]
    if crop.size == 0 or crop.ndim != 3:
        return False
    step = max(1, int(max(crop.shape[1], crop.shape[0]) / 240.0))
    quant = (crop[::step, ::step] // 16 * 16).astype(np.int16)
    colours, counts = np.unique(quant.reshape(-1, 3), axis=0, return_counts=True)
    order = np.argsort(-counts)
    share = counts[order] / float(counts.sum())
    if float(share[:2].sum()) < knobs.media_flat_top2_min:
        return False
    if int(np.searchsorted(np.cumsum(share), 0.95) + 1) > MEDIA_FLAT_COLOURS_MAX:
        return False
    for rank, index in enumerate(order[:3]):
        if float(share[rank]) < knobs.media_flat_chroma_share_min:
            continue
        hsv = cv2.cvtColor(np.uint8([[colours[index]]]), cv2.COLOR_RGB2HSV)[0, 0]
        if float(hsv[1]) / 255.0 >= MEDIA_FLAT_CHROMA_MIN:
            return True
    return False


def _media_grooves(crop) -> list[tuple[int, int]]:
    """找出贯通全高的均匀竖直沟槽，返回 `[(x0, width)]`（裁剪块内坐标）。"""
    import cv2
    import numpy as np

    if crop is None or crop.size == 0:
        return []
    gray = cv2.cvtColor(crop, cv2.COLOR_RGB2GRAY) if crop.ndim == 3 else crop
    ink = (cv2.Canny(gray, 60, 150) > 0).sum(axis=0)
    _height, width = gray.shape[:2]
    runs: list[tuple[int, int]] = []
    x = 0
    while x < width:
        if ink[x] == 0:
            end = x
            while end < width and ink[end] == 0:
                end += 1
            runs.append((x, end - x))
            x = end
        else:
            x += 1
    grooves: list[tuple[int, int]] = []
    for x0, run_width in runs:
        if x0 <= 2 or x0 + run_width >= width - 2:
            continue  # 贴边的空白是页边距，不是沟槽
        if run_width < MEDIA_GROOVE_MIN_PX:
            continue
        if run_width > max(32, int(width * MEDIA_GROOVE_MAX_WIDTH_RATIO)):
            continue
        if float(gray[:, x0 : x0 + run_width].std()) > MEDIA_GROOVE_STD_MAX:
            continue
        if float(ink[:x0].mean()) < 0.5 or float(ink[x0 + run_width :].mean()) < 0.5:
            continue
        grooves.append((x0, run_width))
    return grooves


def _split_media_grooves(image, boxes: list[list[int]], *, profile=None) -> list[list[int]]:
    """宽连通域沿竖直沟槽拆成多块；过窄的边缘碎片直接丢弃。"""
    import cv2

    knobs = _perc_knobs(profile)
    out: list[list[int]] = []
    for box in boxes:
        x, y, w, h = (int(v) for v in box[:4])
        if w <= 0 or h <= 0 or (w / float(h)) <= knobs.media_groove_aspect_min:
            out.append(list(box))
            continue
        crop = image[y : y + h, x : x + w]
        if crop.size == 0:
            out.append(list(box))
            continue
        gray = cv2.cvtColor(crop, cv2.COLOR_RGB2GRAY) if crop.ndim == 3 else crop
        rows = (cv2.Canny(gray, 60, 150) > 0).sum(axis=1)
        if float((rows > 0).mean()) < MEDIA_GROOVE_ROW_COVER_MIN:
            out.append(list(box))  # 文字行块：行间空白也零墨迹，不拆
            continue
        grooves = _media_grooves(crop)
        if not grooves:
            out.append(list(box))
            continue
        cuts = [0] + [start + run // 2 for start, run in grooves] + [w]
        pieces: list[list[int]] = []
        for index in range(len(cuts) - 1):
            left, right = cuts[index], cuts[index + 1]
            if right - left < max(24, int(w * MEDIA_GROOVE_FRAGMENT_MIN_RATIO)):
                continue  # 过窄的边缘碎片（多半是邻卡的边条）
            pieces.append([x + left, y, right - left, h])
        if len(pieces) < 2:
            out.append(list(box))
            continue
        out.extend(pieces)
    return out


def _media_type(patch) -> str:
    """给提示词用的粗分类：二维码/网格、照片插画、图表。"""
    import cv2
    import numpy as np

    if patch is None or patch.size == 0:
        return "chart"
    gray = cv2.cvtColor(patch, cv2.COLOR_RGB2GRAY) if patch.ndim == 3 else patch
    edges = cv2.Canny(gray, 60, 150)
    density = float((edges > 0).mean())
    saturation = 0.0
    if patch.ndim == 3:
        hsv = cv2.cvtColor(patch, cv2.COLOR_RGB2HSV)
        saturation = float(hsv[..., 1].mean()) / 255.0
    # 二维码的实际边缘密度只有 0.10~0.13（大片深色底摊薄了），而折线/K 线图
    # 只有 0.03~0.05。按 0.22 判永远判不到二维码，模型会把它当"图表"去重画。
    if density > 0.09 and saturation < 0.12:
        return "code-grid"          # 二维码 / 高密度黑白图形
    if saturation > 0.32:
        return "photo"              # 照片 / 插画 / 彩色样机
    return "chart"                  # 折线 / K 线 / 柱状 / 仪表盘



#: 含字小素材的判定窗：短边 ≤ 96、面积 ≤ 30000（按钮/角标/状态胶囊的尺码）。
TEXT_ICON_MAX_SIDE = 96
TEXT_ICON_MAX_AREA = 30000
TEXT_ICON_COVER_MIN = 0.18
#: 角标（"热门"/"新品"/"NEW"）判据：短文本 + 矮 + 贴在候选框顶端带。
#: 它是图标右上角的一枚小胶囊，和图标连成一个连通域是常态——既不能因为它
#: 把整枚图标判成"含字按钮"，也不能让它跟着切片贴进 HTML（会和原生角标双层）。
BADGE_TEXT_MAX_CHARS = 4
BADGE_TEXT_MAX_HEIGHT = 40
BADGE_TOP_BAND = 0.42
BADGE_MIN_INSIDE = 0.55
#: 角标只长在**图标尺度**的素材上。148×119 的插画里也可能有"涨薪/免费发布"这类
#: 短字（它们属于画作本身），按角标抹掉会把插画擦出白块——用面积/边长把这类挡掉。
BADGE_MAX_ICON_SIDE = 120
BADGE_MAX_ICON_AREA = 14000


def _is_badge_text_box(box: list[int], item: dict, *, profile=None) -> bool:
    """这条 OCR 文本是不是候选框内的一枚角标（几何判据，不看具体文案）。"""
    import re

    knobs = _perc_knobs(profile)
    text = str((item or {}).get("text") or "").strip()
    if not text or len(text) > BADGE_TEXT_MAX_CHARS:
        return False
    if not re.search(r"[\u4e00-\u9fffA-Za-z]", text):
        return False  # 纯数字/符号是刻度，不是角标
    try:
        tx, ty, tw, th = (int(v) for v in (item.get("box") or []))
    except (TypeError, ValueError):
        return False
    if th <= 0 or tw <= 0:
        return False
    bx, by, bw, bh = (int(v) for v in box[:4])
    if max(bw, bh) > knobs.badge_max_icon_side or bw * bh > BADGE_MAX_ICON_AREA:
        return False  # 插画/横幅里的短字是画作内容，不是角标
    if th > min(BADGE_TEXT_MAX_HEIGHT, max(18, int(0.55 * bh))):
        return False
    if ty > by + BADGE_TOP_BAND * bh or ty + th < by:
        return False  # 只认顶端带（角标压在图标上沿）
    inside_x = min(bx + bw, tx + tw) - max(bx, tx)
    inside_y = min(by + bh, ty + th) - max(by, ty)
    if inside_x <= 0 or inside_y <= 0:
        return False
    return (inside_x * inside_y) / float(tw * th) >= knobs.badge_min_inside


def _contains_readable_text(
    box: list[int], texts: list[dict], *, profile=None
) -> bool:
    """这个候选框里是否"本身就是一段字"（含字按钮/角标），而不是图标。

    纯色红底、白字的 `充值` 按钮，和一枚红色图标在像素上几乎一样；区别只有 OCR
    能不能读出字。读得出来 → 它是控件，必须由 HTML 的 `<button>` + 文字还原，
    裁成 PNG 贴到侧栏只会得到一枚"错位的红按钮"（t1 实测踩过）。
    """
    width, height = int(box[2]), int(box[3])
    if min(width, height) > TEXT_ICON_MAX_SIDE or width * height > TEXT_ICON_MAX_AREA:
        return False
    area = float(max(1, width * height))
    covered = 0.0
    for item in texts:
        text = str((item or {}).get("text") or "").strip()
        if len(text) < 1:
            continue
        # 角标是"图标上贴着的小胶囊"，不是这块素材本身的文字：它把整枚图标
        # 判成含字按钮，t3 的"家具维修"就是这么被吞掉的（徽章 OCR = 热门）。
        if _is_badge_text_box(box, item, profile=profile):
            continue
        try:
            tx, ty, tw, th = (int(v) for v in item.get("box") or [])
        except (TypeError, ValueError):
            continue
        left = max(box[0], tx)
        top = max(box[1], ty)
        right = min(box[0] + width, tx + tw)
        bottom = min(box[1] + height, ty + th)
        if right <= left or bottom <= top:
            continue
        covered += float(right - left) * float(bottom - top)
    return covered / area >= TEXT_ICON_COVER_MIN


def _sparse_glyph(patch, box: list[int]) -> bool:
    """小块 + 大面积留白 → 是箭头/单字形碎片，不是可复用素材。

    按钮里的 `→`、标签旁的小三角会被连通域当成"图标"裁出来，模型再把它塞回按钮里，
    看起来就像按钮里嵌了张错图。判据：短边 ≤64、面积 ≤3600，且"偏离自身主色 >28"
    的像素不足 12%——真图标（实心/多彩）占比远高于此。
    """
    import numpy as np

    if min(int(box[2]), int(box[3])) > 64 or int(box[2]) * int(box[3]) > 3600:
        return False
    flat = np.asarray(patch).reshape(-1, 3)
    if flat.size == 0:
        return False
    base = np.median(flat, axis=0)
    delta = np.abs(flat.astype(np.int16) - base.astype(np.int16)).max(axis=1)
    return float((delta > 28).mean()) < 0.12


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
    starts = [
        sorted(float(row["items"][column]["box"][0]) for row in best)[len(best) // 2]
        for column in range(len(columns))
    ]
    ends = [
        sorted(
            float(row["items"][column]["box"][0]) + float(row["items"][column]["box"][2])
            for row in best
        )[len(best) // 2]
        for column in range(len(columns))
    ]
    widths = [max(24.0, ends[i] - starts[i]) for i in range(len(columns))]
    total = sum(widths) or 1.0
    table = {
        "columns": columns,
        "rows": body,
        "row_count": len(body),
        "column_count": len(columns),
        # 列宽占比：给 `table-layout:fixed` 的 colgroup 用，避免右侧撑爆画布
        "col_pct": [round(width / total * 100.0, 1) for width in widths],
    }
    return table, consumed


HEADER_ONLY_MIN_COLS = 5


def _detect_header_only_table(
    items: list[dict], canvas: tuple[int, int], texts: list[dict] | None = None
) -> tuple[dict, list[dict]] | None:
    """只有表头的空表（`rows: []`）。

    holdout_erp 底部就是"一行表头 + 一大片空态"，旧逻辑要求 ≥4 行同列数才算表，
    于是 `table_count=0`，模型自己编表头，出现 `免备料品↑ / 虚拟件↑` 这种错乱。
    判据全是确定性的：≥5 个等高短标题、横跨 ≥50% 画布宽、位于画布下半部、
    正下方 300px 内几乎没有别的文字（空态区）。
    """
    width, height = float(canvas[0]), float(canvas[1])
    rows = _cluster_rows(items)
    if not rows:
        return None
    pool = texts if texts is not None else items
    for row in rows:
        cells = row["items"]
        if len(cells) < HEADER_ONLY_MIN_COLS:
            continue
        if row["centre"] < height * 0.45:
            continue
        heights = sorted(float(cell["box"][3]) for cell in cells)
        median_h = heights[len(heights) // 2] or 1.0
        if max(heights) > median_h * 1.45 or min(heights) < median_h * 0.6:
            continue
        texts_only = [str(cell["text"]).strip() for cell in cells]
        if any(len(text) > 10 or not text for text in texts_only):
            continue
        left = min(float(cell["box"][0]) for cell in cells)
        right = max(float(cell["box"][0]) + float(cell["box"][2]) for cell in cells)
        if right - left < width * 0.5:
            continue
        # 列间距要均匀（表头才有的节奏），避免把一排导航胶囊当成表头
        centres = sorted(float(cell["box"][0]) + float(cell["box"][2]) / 2.0 for cell in cells)
        gaps = [b - a for a, b in zip(centres, centres[1:])]
        if gaps:
            median_gap = sorted(gaps)[len(gaps) // 2] or 1.0
            if max(gaps) > median_gap * 2.2:
                continue
        bottom = max(float(cell["box"][1]) + float(cell["box"][3]) for cell in cells)
        below = [
            item
            for item in pool
            if bottom + 4 < float(item["box"][1]) < min(height, bottom + 300)
        ]
        if len(below) > 2:
            continue
        starts = [float(cell["box"][0]) for cell in cells]
        ends = [float(cell["box"][0]) + float(cell["box"][2]) for cell in cells]
        widths = [max(24.0, ends[i] - starts[i]) for i in range(len(cells))]
        total = sum(widths) or 1.0
        table = {
            "columns": texts_only,
            "rows": [],
            "row_count": 0,
            "column_count": len(texts_only),
            "col_pct": [round(w / total * 100.0, 1) for w in widths],
            "empty": True,
        }
        return table, list(cells)
    return None


EMPTY_STATE_WORDS = ("暂无数据", "暂无内容", "暂无记录", "无数据", "No data", "No Data")


def _detect_empty_table(
    texts: list[dict], containers: list[dict], canvas: tuple[int, int]
) -> tuple[dict, list[dict]] | None:
    """只有空态、OCR 又没读到表头的空表。

    holdout_erp 的表头是极浅的灰字，OCR 一条都没抓到，`table_count=0`，
    模型于是用 div 拼表头、列宽各写各的。这里退一步：只认"空态文案 + 它所在的
    大容器"，告诉模型"这是个空表、区域多大"，**列名让模型从图里读**（不编造）。
    """
    width, height = float(canvas[0]), float(canvas[1])
    for item in texts:
        text = str(item.get("text") or "").strip()
        if text not in EMPTY_STATE_WORDS and not any(
            word in text for word in EMPTY_STATE_WORDS
        ):
            continue
        x, y, w, h = (float(v) for v in item["box"])
        host = None
        for node in containers:
            bx, by, bw, bh = (float(v) for v in node["bbox"])
            if bx <= x and by <= y and x + w <= bx + bw and y + h <= by + bh:
                if bw >= width * 0.55 and bh >= height * 0.12:
                    if host is None or bw * bh < host[2] * host[3]:
                        host = [bx, by, bw, bh]
        if host is None:
            continue
        return (
            {
                "columns": [],
                "rows": [],
                "row_count": 0,
                "column_count": 0,
                "col_pct": [],
                "empty": True,
                "region": [int(round(host[2])), int(round(host[3]))],
                "note": "空表：表头列名从图里读，不要编造；不要用 div 冒充表格",
            },
            [item],
        )
    return None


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


def _column_ink_coverage(image, x0: int, x1: int, y0: int, y1: int, background) -> float:
    """某一列区间里"与主底色明显不同"的行占比（用来找通高侧栏）。"""
    import numpy as np

    zone = image[y0:y1, x0:x1]
    if zone.size == 0:
        return 0.0
    diff = np.abs(zone.astype(np.int16) - np.array(background, dtype=np.int16)).max(axis=2)
    return float((diff > 24).mean())


def _detect_sidebar_pixels(image, canvas: tuple[int, int], topbar_h: int):
    """容器层没识别出侧栏时的**像素兜底**（深色/带高亮条的侧栏常整块糊成一片）。

    判据：从 x=0 起连续若干列的"非底色像素占比"都 > 0.55，且宽度 40~45% 画布宽。
    返回 `(width, background, [x,y,w,h])` 或 `None`。
    """
    import numpy as np

    height, width = image.shape[:2]
    if width <= 0 or height <= 0:
        return None
    y0 = max(0, int(topbar_h))
    if height - y0 < height * 0.3:
        y0 = 0
    body = image[y0:height, int(width * 0.5) :]
    if body.size == 0:
        return None
    background = [int(v) for v in np.median(body.reshape(-1, 3), axis=0)]
    # 与容器判据同门槛（≤40% 画布宽）。这里还多一条**必须有边界**：一列列
    # "非页面底色"一直延伸到上限、找不到分界线的，那是主区的整块背景栅格，
    # 不是侧栏——p5 的商品栅格底色（#f7f7f7 vs 页面 #edd3d2）就是这么被判成
    # 1144px 侧栏的，提示词里一写，模型就把左半边整片留白。
    limit = int(width * 0.40)
    run = 0
    best = 0
    step = 2
    for x in range(0, limit, step):
        coverage = _column_ink_coverage(image, x, x + step, y0, height, background)
        if coverage > 0.55:
            run += step
            best = max(best, run)
        else:
            if run >= 40:
                break
            run = 0
    if best < 40 or best >= limit - step:
        return None
    zone = image[y0:height, 0:best]
    colour = [int(v) for v in np.median(zone.reshape(-1, 3), axis=0)]
    return int(best), "#%02x%02x%02x" % tuple(colour), [0, int(y0), int(best), int(height - y0)]


def _detect_topbar_pixels(image, canvas: tuple[int, int], sidebar_w: int):
    """容器层没识别出顶栏时的像素兜底：从 y=0 起连续"整行异色"的横带。"""
    import numpy as np

    height, width = image.shape[:2]
    x0 = max(0, int(sidebar_w))
    if width - x0 < width * 0.3:
        x0 = 0
    body = image[int(height * 0.4) :, x0:]
    if body.size == 0:
        return None
    background = [int(v) for v in np.median(body.reshape(-1, 3), axis=0)]
    limit = int(height * 0.22)
    run = 0
    best = 0
    step = 2
    for y in range(0, limit, step):
        band = image[y : y + step, x0:width]
        diff = np.abs(band.astype(np.int16) - np.array(background, dtype=np.int16)).max(axis=2)
        if float((diff > 24).mean()) > 0.55:
            run += step
            best = max(best, run)
        else:
            if run >= 24:
                break
            run = 0
    if best < 24:
        return None
    zone = image[0:best, x0:width]
    colour = [int(v) for v in np.median(zone.reshape(-1, 3), axis=0)]
    return int(best), "#%02x%02x%02x" % tuple(colour), [int(x0), 0, int(width - x0), int(best)]


def _macro_layout(containers: list[dict], canvas: tuple[int, int], image) -> dict:
    """顶层骨架：侧栏/顶栏尺寸 + **外壳拓扑**（顶栏横跨整幅 vs 侧栏通高）。

    `shell_mode` 是这一轮补的：AtomGit 原图是"全宽顶栏在上、侧栏从顶栏下沿开始"，
    之前只给了 sidebar/topbar 两个数，模型默认画成"通高侧栏在左"，于是左上角品牌块
    被右挤一条侧栏宽、右列被画布裁掉。拓扑必须显式告诉模型，不能让它猜。
    """
    width, height = float(canvas[0]), float(canvas[1])
    sidebar = None
    topbar = None
    rest: list[dict] = []
    for node in containers:
        x, y, w, h = (float(v) for v in node["bbox"])
        if sidebar is None and x <= width * 0.02 and w <= width * 0.40 and h >= height * 0.45:
            sidebar = node
            continue
        if topbar is None and y <= height * 0.02 and h <= height * 0.20 and w >= width * 0.55:
            topbar = node
            continue
        rest.append(node)

    sbox = [int(v) for v in sidebar["bbox"]] if sidebar is not None else None
    tbox = [int(v) for v in topbar["bbox"]] if topbar is not None else None
    s_bg = _dominant_colour(image, sbox) if sbox else ""
    t_bg = _dominant_colour(image, tbox) if tbox else ""

    # 像素兜底：深色/高亮条侧栏在容器层经常整块糊成一片（holdout_erp 实测 sidebar=null）
    if sbox is None:
        found = _detect_sidebar_pixels(image, canvas, tbox[3] if tbox else 0)
        if found:
            s_width, s_bg, sbox = found
    if tbox is None:
        found = _detect_topbar_pixels(image, canvas, sbox[2] if sbox else 0)
        if found:
            t_height, t_bg, tbox = found

    macro: dict[str, Any] = {}
    if sbox is not None:
        macro["sidebar"] = {"width": int(sbox[2]), "background": s_bg}
    if tbox is not None:
        macro["topbar"] = {"height": int(tbox[3]), "background": t_bg}

    # 外壳拓扑：顶栏是否横跨整幅画布（含侧栏左沿上方）
    shell_mode = "plain"
    if tbox is not None and tbox[0] <= width * 0.02 and tbox[2] >= width * 0.9:
        shell_mode = "header-top"
    elif sbox is not None and sbox[1] <= height * 0.02 and sbox[3] >= height * 0.9:
        shell_mode = "sidebar-full"
    elif tbox is not None:
        shell_mode = "header-top"
    elif sbox is not None:
        shell_mode = "sidebar-full"
    macro["shell_mode"] = shell_mode

    content = None
    for node in rest:
        w, h = float(node["bbox"][2]), float(node["bbox"][3])
        if w * h >= width * height * 0.30:
            # 只认"贴着外壳下沿开始"的大块：ERP 里最大的块是底部表格区（y≈647），
            # 拿它当主内容会把"主区从 647 开始"写进提示词，整页骨架直接错。
            top_limit = (tbox[3] if tbox else 0) + height * 0.25
            if float(node["bbox"][1]) > top_limit:
                continue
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
        if shell_mode == "sidebar-full" and sbox is not None:
            left = int(sbox[2])
        top = int(tbox[3]) if tbox is not None else 0
        macro["content"] = {"left": left, "top": top, "right": int(width), "bottom": int(height)}

    # 拓扑与内容盒必须自洽：header-top 时主区从 x=0 起（侧栏在顶栏下方另算）
    if shell_mode == "header-top" and sbox is not None:
        macro["content"]["left"] = 0
    if shell_mode == "sidebar-full" and sbox is not None:
        macro["content"]["left"] = int(sbox[2])

    if sidebar is not None or sbox is not None:
        macro["main_axis"] = "sidebar-left"
    elif topbar is not None or tbox is not None:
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


def _group_card_grids(
    sections: list[dict], canvas: tuple[int, int], texts: list[dict] | None = None
) -> tuple[list[dict], int, list[list[int]], list[list[int]]]:
    """把相邻的同规格卡片合并成 `card-grid`，并附上每张卡自己的悬浮徽章。

    返回 `(outline, columns_hint, card_boxes, badge_boxes)`：`badge_boxes` 用于把
    已被识别成徽章的连通域从 `assets` 里剔掉。
    """
    merged: list[dict] = []
    columns_hint = 0
    card_boxes: list[list[int]] = []
    badge_boxes: list[list[int]] = []
    index = 0
    while index < len(sections):
        group = [sections[index]]
        cursor = index + 1
        while cursor < len(sections) and _same_card_group(sections[index], sections[cursor], canvas):
            group.append(sections[cursor])
            cursor += 1
        if len(group) >= 2:
            columns_hint = max(columns_hint, len(group))
            cards = []
            sizes: list[list[int]] = []
            for item in group:
                box = list(item.get("_box") or [])
                if box:
                    card_boxes.append(box)
                    sizes.append([int(box[2]), int(box[3])])
                badges = (
                    detect_card_badges(box, texts, canvas)
                    if box and texts
                    else []
                )
                for badge in badges:
                    if badge.get("_box"):
                        badge_boxes.append(badge["_box"])
                    badge.pop("_box", None)  # 内部坐标，绝不进 pack
                fragments = {
                    fragment
                    for badge in badges
                    for fragment in badge.pop("_fragments", [])
                }
                items = [
                    line
                    for line in (item.get("items") or [])
                    if line.strip() not in fragments
                ]
                cards.append({"items": items, "badges": badges})
            # 同规格卡片的宽度容差 5%（`_same_card_group` 已判过），取首张即可代表本组。
            # 关键是**每组自己的尺寸**——全页共用一个中位数会把 76 高的底栏也套成 637。
            grid_size = sizes[0] if sizes else []
            entry = {
                "_band_y": min(
                    (float(item.get("_band_y") or item["_sort"]) for item in group),
                    default=0.0,
                ),
                "section": f"卡片网格（{len(group)} 个同规格卡片并排）",
                "role": "card-grid",
                "columns": len(group),
                "cards": cards,
            }
            if grid_size:
                entry["card_size"] = grid_size
            merged.append(entry)
            index = cursor
            continue
        merged.append(sections[index])
        index += 1
    for entry in merged:
        # `_box` 只服务于分组，绝不进 pack
        entry.pop("_box", None)
    return merged, columns_hint, card_boxes, badge_boxes


# ── v2.5：外置标尺 / 2D 行带 / 块级几何 / 卡片徽章 ────────────────────────
#
# v2 把逐条坐标删干净之后，模型失去了"这段字该放在哪一行"的锚点，出现
# hero 与搜索框拆行、徽章挂到页面根部、按钮拉满整列这类错位。
# v2.5 的解法是**换成空间结构而不是空间坐标**：
#   - 外置刻度尺：读数就是原图 CSS 像素，画面本体一个像素都不遮；
#   - row_bands：水平行带 + 左右分栏拓扑（谁和谁同一行）；
#   - block_hints：块级尺寸、字号阶梯、紧凑按钮宽度；
#   - floating_badge：卡片内徽章（含碎片合并），挂在卡片上而不是页面根部。
# 逐条文字的 [x,y,w,h] 仍然绝不进提示词。

RULER_PAD = 40
RULER_MAJOR = 200
RULER_MINOR = 50
RULER_BG = (242, 242, 242)
RULER_INK = (20, 20, 20)
# 徽章：相对卡片的"右上角"区域与面积上限
BADGE_REGION_X = 0.55
BADGE_REGION_Y = 0.45
BADGE_AREA_RATIO_MAX = 0.18
# 行带：太矮/太大的块不进骨架（页级包装层会把所有行并成一条）
BAND_SKIP_HEIGHT_RATIO = 0.5
BAND_SKIP_AREA_RATIO = 0.25
BAND_MERGE_GAP_RATIO = 0.03
BAND_MAX = 10


def _ruler_font(size: int):
    from PIL import ImageFont

    for candidate in (
        "C:/Windows/Fonts/arial.ttf",
        "C:/Windows/Fonts/segoeui.ttf",
        "/System/Library/Fonts/Supplemental/Arial.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    ):
        try:
            return ImageFont.truetype(candidate, size)
        except OSError:
            continue
    return ImageFont.load_default()


def build_ruler_image(image, out_path: Path) -> dict:
    """在图像**外侧**加刻度边栏（顶部 + 左侧各 40px），画面本体零遮挡。

    刻度数字是**原图 CSS 像素**：模型读到 600 就是画布上的 600，不需要按比例换算。
    这也是"外置标尺"相对"画面内打网格"的唯一优势——既不糊字，又能直接读数。
    """
    from PIL import Image, ImageDraw

    height, width = image.shape[:2]
    pad = RULER_PAD
    sheet = Image.new("RGB", (width + pad, height + pad), RULER_BG)
    sheet.paste(Image.fromarray(image), (pad, pad))
    draw = ImageDraw.Draw(sheet)
    font = _ruler_font(16)

    for x in range(0, width + 1, RULER_MINOR):
        major = x % RULER_MAJOR == 0
        tick = 12 if major else 5
        draw.line([(pad + x, pad - tick), (pad + x, pad - 1)], fill=RULER_INK, width=1)
        if major and x < width:
            draw.text((pad + x + 3, 6), str(x), fill=RULER_INK, font=font)
    for y in range(0, height + 1, RULER_MINOR):
        major = y % RULER_MAJOR == 0
        tick = 12 if major else 5
        draw.line([(pad - tick, pad + y), (pad - 1, pad + y)], fill=RULER_INK, width=1)
        if major and y < height:
            draw.text((2, pad + y + 1), str(y), fill=RULER_INK, font=font)

    # 画布原点与边界：一条 1px 的红线，方便模型把 "0" 对到画面左上角
    draw.rectangle([pad - 1, pad - 1, pad + width, pad + height], outline=(190, 60, 60), width=1)
    draw.text((4, 6), "0", fill=(190, 60, 60), font=font)
    sheet.save(out_path)
    return {
        "path": str(out_path),
        "width": int(sheet.width),
        "height": int(sheet.height),
        "pad": pad,
        "major": RULER_MAJOR,
        "minor": RULER_MINOR,
    }


def _short(text: str, limit: int = 22) -> str:
    text = " ".join(str(text or "").split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _band_columns(members: list[dict], canvas: tuple[int, int]) -> list[dict]:
    """把一条行带里的块按 x 聚成列（列内再按 x 排序）。"""
    width = float(canvas[0])
    gap_limit = max(12.0, width * 0.008)
    columns: list[dict] = []
    for block in sorted(members, key=lambda item: item["box"][0]):
        x, _y, w, _h = (float(v) for v in block["box"])
        if columns and x <= columns[-1]["_right"] + gap_limit:
            column = columns[-1]
            column["_members"].append(block)
            column["_right"] = max(column["_right"], x + w)
        else:
            columns.append({"_left": x, "_right": x + w, "_members": [block]})
    out = []
    for column in columns:
        texts: list[str] = []
        for block in column["_members"]:
            for text in block.get("texts") or []:
                if text and text not in texts:
                    texts.append(text)
        out.append(
            {
                "w_pct": max(5, int(round((column["_right"] - column["_left"]) / width * 20)) * 5),
                "role": str(column["_members"][0].get("role") or "block"),
                "texts": [_short(text) for text in texts[:4]],
                "_left": column["_left"],
                "_right": column["_right"],
            }
        )
    return out


def build_row_bands(
    containers: list[dict], texts: list[dict], canvas: tuple[int, int]
) -> list[dict]:
    """把页面压成 8~10 条"水平行带 + 左右分栏"，解决"这段字属于哪一行"。"""
    width, height = float(canvas[0]), float(canvas[1])
    page_area = width * height
    blocks: list[dict] = []
    for node in containers:
        box = [int(v) for v in node["bbox"]]
        if box[2] * box[3] >= BAND_SKIP_AREA_RATIO * page_area:
            continue  # 页级包装层：留着会把所有行并成一条
        if box[3] >= BAND_SKIP_HEIGHT_RATIO * height:
            continue  # 侧栏/整列容器同理
        blocks.append({"box": box, "role": str(node.get("role") or "block"), "texts": []})

    for item in texts:
        cx = float(item["box"][0]) + float(item["box"][2]) / 2.0
        cy = float(item["box"][1]) + float(item["box"][3]) / 2.0
        owner = None
        for block in blocks:
            x, y, w, h = block["box"]
            if x <= cx <= x + w and y <= cy <= y + h:
                if owner is None or w * h < owner[0]:
                    owner = (w * h, block)
        if owner is not None:
            owner[1]["texts"].append(item["text"])
        else:
            blocks.append({"box": list(item["box"]), "role": "text", "texts": [item["text"]]})

    blocks.sort(key=lambda block: (block["box"][1], block["box"][0]))
    merge_gap = max(12.0, height * BAND_MERGE_GAP_RATIO)
    bands: list[dict] = []
    for block in blocks:
        y0 = float(block["box"][1])
        y1 = y0 + float(block["box"][3])
        same_row = False
        bx0, _by0, bw, _bh = (float(v) for v in block["box"])
        if bands:
            last = bands[-1]
            overlap = min(last["_y1"], y1) - max(last["_y0"], y0)
            # 只有"横向并排"才算同一行；上下堆叠即使 y 重叠很多也不能并
            x_disjoint = last["_x1"] <= bx0 or (bx0 + bw) <= last["_x0"]
            same_row = x_disjoint and overlap >= 0.5 * min(
                last["_y1"] - last["_y0"], y1 - y0
            )
        too_tall = bands and (max(bands[-1]["_y1"], y1) - bands[-1]["_y0"]) > height * 0.35
        if bands and (same_row or (not too_tall and y0 <= bands[-1]["_y1"] + merge_gap)):
            bands[-1]["_members"].append(block)
            bands[-1]["_y1"] = max(bands[-1]["_y1"], y1)
            bands[-1]["_x0"] = min(bands[-1]["_x0"], bx0)
            bands[-1]["_x1"] = max(bands[-1]["_x1"], bx0 + bw)
        else:
            bands.append(
                {
                    "_y0": y0,
                    "_y1": y1,
                    "_x0": bx0,
                    "_x1": bx0 + bw,
                    "_members": [block],
                }
            )

    result: list[dict] = []
    for band in bands:
        columns = _band_columns(band["_members"], canvas)
        if not columns:
            continue
        starts_at_edge = columns[0]["_left"] <= width * 0.12
        ends_at_edge = columns[-1]["_right"] >= width * 0.88
        if len(columns) >= 2:
            layout = "flex-row space-between" if starts_at_edge and ends_at_edge else "flex-row"
        else:
            layout = "flex-column"
        entry = {
            "y_range": [int(round(band["_y0"])), int(round(band["_y1"]))],
            "band_height": int(round(band["_y1"] - band["_y0"])),
            "layout": layout,
            "columns": [
                {"w_pct": column["w_pct"], "role": column["role"], "texts": column["texts"]}
                for column in columns
            ],
        }
        fields = _band_fields(columns)
        if fields:
            entry["fields"] = fields
        result.append(entry)

    # 行带太多会稀释重点：按"带高 × 列数"取前 BAND_MAX 条，再按 y 还原阅读顺序
    result.sort(key=lambda item: -item["band_height"] * max(1, len(item["columns"])))
    keep = result[:BAND_MAX]
    keep.sort(key=lambda item: item["y_range"][0])
    return keep


def _band_fields(columns: list[dict]) -> list[dict]:
    """行带里"标签 + 紧邻的宽控件"配对（表单行的跨列与控件宽提示）。"""
    fields: list[dict] = []
    for index in range(len(columns) - 1):
        label_column = columns[index]
        control_column = columns[index + 1]
        label = (label_column.get("texts") or [""])[0]
        if not label or len(label) > 12:
            continue
        label_width = label_column["_right"] - label_column["_left"]
        control_width = control_column["_right"] - control_column["_left"]
        gap = control_column["_left"] - label_column["_right"]
        # 标签窄、控件宽、且两者紧邻 → 一条表单行
        if label_width <= 180 and control_width >= 120 and -8 <= gap <= 80:
            fields.append({"label": label, "control_width": int(round(control_width))})
    return fields[:6]


def build_block_hints(
    card_boxes: list[list[int]],
    texts: list[dict],
    canvas: tuple[int, int],
    macro: dict,
    bands: list[dict] | None = None,
    card_sizes: list[list[int]] | None = None,
) -> dict:
    """块级尺寸与字号阶梯——给"多大"的锚点，不给"在哪"的坐标。"""
    width, height = (float(canvas[0]), float(canvas[1]))
    hints: dict[str, Any] = {}
    if macro.get("grid_columns"):
        hints["grid_columns"] = int(macro["grid_columns"])
    if card_boxes:
        widths = sorted(box[2] for box in card_boxes)
        heights = sorted(box[3] for box in card_boxes)
        # 多组不同规格的卡片网格时，**绝不能**给一个全页中位数：marketplace 只有一组
        # 卡（637 高），底栏那条 76 高的横条也会被套成 637，直接把页面撑到画布外。
        sizes = sorted({tuple(int(v) for v in size) for size in (card_sizes or []) if size})
        if len(sizes) <= 1:
            hints["card_width"] = int(round(widths[len(widths) // 2]))
            hints["card_height"] = int(round(heights[len(heights) // 2]))
        else:
            hints["card_sizes"] = [list(size) for size in sizes]
        # 同一行两张卡之间的水平间隙
        gaps = []
        for left in card_boxes:
            for right in card_boxes:
                if left is right:
                    continue
                if abs(left[1] - right[1]) <= height * 0.02 and right[0] > left[0]:
                    gaps.append(right[0] - (left[0] + left[2]))
        if gaps:
            hints["card_gap"] = int(round(sorted(gaps)[len(gaps) // 2]))

    heights = sorted(float(item["box"][3]) for item in texts if item["box"][3] > 0)
    if heights:
        def pick(ratio: float) -> int:
            index = min(len(heights) - 1, max(0, int(round(ratio * (len(heights) - 1)))))
            return int(round(heights[index]))

        hints["type_scale"] = {
            "caption": pick(0.15),
            "body": pick(0.50),
            "h2": pick(0.85),
            "h1": pick(0.97),
        }

    # 紧凑控件/标签：宽度明显小于容器的小盒子，给近似宽度而不是 flex:1 拉满。
    # 表单标签（fields.label）要排除——它们的宽度由列宽决定，不是控件宽度。
    labels = {
        field["label"]
        for band in bands or []
        for field in band.get("fields") or []
    }
    compact = []
    for item in texts:
        text = str(item["text"]).strip()
        w, h = int(item["box"][2]), int(item["box"][3])
        if not (2 <= len(text) <= 10 and 32 <= w <= 190 and h <= 48):
            continue
        if text in labels:
            continue
        compact.append({"text": _short(text, 10), "width": w})
    compact.sort(key=lambda item: item["width"])
    if compact:
        hints["compact_controls"] = compact[:6]
    return hints


def _merge_badge_texts(fragments: list[dict]) -> str:
    """把同一枚印章里的碎片拼回一句：`5.8` + `折` → `5.8折`。"""
    parts = [str(item["text"]).strip() for item in fragments if str(item["text"]).strip()]
    if not parts:
        return ""
    merged = parts[0]
    for part in parts[1:]:
        if len(part) <= 2 or part in {"折", "%", "off", "OFF"}:
            merged += part
        else:
            merged += " " + part
    return merged


def _union_box(boxes: list[list[int]]) -> list[int]:
    x0 = min(box[0] for box in boxes)
    y0 = min(box[1] for box in boxes)
    x1 = max(box[0] + box[2] for box in boxes)
    y1 = max(box[1] + box[3] for box in boxes)
    return [int(x0), int(y0), int(x1 - x0), int(y1 - y0)]


def detect_card_badges(card_box: list[int], texts: list[dict], canvas: tuple[int, int]) -> list[dict]:
    """卡片右上角的悬浮徽章/折扣章（含碎片合并），作为卡片自己的子字段。

    "挂到卡片上"这件事只能靠结构说：v2 里有 8.8 章跑到画布右上角被裁、5.8 章消失，
    根因就是模型不知道它是卡片的一部分。
    """
    cx, cy, cw, ch = (float(v) for v in card_box)
    area = cw * ch
    if area <= 0:
        return []
    inside = []
    for item in texts:
        x, y, w, h = (float(v) for v in item["box"])
        mx, my = x + w / 2.0, y + h / 2.0
        if not (cx <= mx <= cx + cw and cy <= my <= cy + ch):
            continue
        if mx < cx + cw * BADGE_REGION_X or my > cy + ch * BADGE_REGION_Y:
            continue
        inside.append(item)
    if not inside:
        return []

    # 按"x 区间重叠 + y 相邻"聚簇：同一枚印章的 `5.8` 与 `折` 会落在同一簇
    clusters: list[list[dict]] = []
    for item in sorted(inside, key=lambda it: (it["box"][1], it["box"][0])):
        placed = False
        for cluster in clusters:
            box = _union_box([entry["box"] for entry in cluster])
            if (
                item["box"][0] < box[0] + box[2] + 12
                and item["box"][0] + item["box"][2] > box[0] - 12
                and item["box"][1] <= box[1] + box[3] + 24
            ):
                cluster.append(item)
                placed = True
                break
        if not placed:
            clusters.append([item])

    badges = []
    for cluster in clusters:
        box = _union_box([entry["box"] for entry in cluster])
        if box[2] * box[3] > area * BADGE_AREA_RATIO_MAX:
            continue
        # 碎片纵向堆叠且整体接近方形 → 典型的倾斜方章
        text = _merge_badge_texts(cluster)
        stacked = len(cluster) >= 2 and (
            max(entry["box"][1] for entry in cluster) > min(entry["box"][1] for entry in cluster)
        )
        aspect = box[2] / float(box[3] or 1)
        rotated = bool(stacked and 0.5 <= aspect <= 2.0)
        # 徽章得像个徽章：要么是倾斜方章，要么文字够短且带数字/折扣字样。
        # 否则会把"输出·峰时"这种列头当成徽章（marketplace 实测踩过）。
        looks_like_badge = rotated or (
            len(text) <= 8 and any(ch.isdigit() for ch in text)
        ) or ("折" in text or "%" in text)
        if not looks_like_badge:
            continue
        badges.append(
            {
                "text": text,
                "anchor": "top-right",
                "approx_size": [int(box[2]), int(box[3])],
                "rotated": rotated,
                "_fragments": [str(entry["text"]).strip() for entry in cluster],
                # 内部用：把这个区域从 assets 里剔掉（别再把折扣章当图标贴回卡片）
                "_box": [int(v) for v in box],
            }
        )
    badges.sort(key=lambda badge: -badge["approx_size"][0])
    return badges[:2]


#: 侧栏文本确定性归属的容差：中心必须落在侧栏跨度内，右沿最多越界 3%。
SIDEBAR_SPAN_SLACK = 0.03
SIDEBAR_TOP_SLACK = 6.0


def _sidebar_span_texts(
    texts: list[dict], macro: dict, canvas: tuple[int, int], *, profile=None
) -> list[dict]:
    """侧栏跨度内的全部 OCR 文本，按 y 排序（纯几何，不看文案）。

    为什么要在分段**之前**把侧栏文本圈定：容器分组是"同规格同尺寸"驱动的，
    侧栏中间那条激活态高亮（BOM 的青条）会把菜单切成两个容器，于是下半截
    菜单被当成"卡片"塞进主区，`sidebar` 段只剩上半截——p4 实测 13 项漏 5 项，
    `nav-missing` 也就跟着漏判。侧栏一旦被 `macro_layout` 检出宽度，归属就该
    按几何确定性决定，不该交给容器聚类。
    """
    knobs = _perc_knobs(profile)
    sidebar = macro.get("sidebar") or {}
    side_w = float(sidebar.get("width") or 0)
    if side_w <= 0 or not texts:
        return []
    # "侧栏"要真的像导航列：宽度不超过画布 40%（与 `_macro_layout` 的容器判据同门槛），
    # 且左沿成列——否则那是主区的商品栅格列（p5 的 1144px 假侧栏就是这么来的）。
    if side_w > float(canvas[0]) * 0.40:
        return []
    shell = str(macro.get("shell_mode") or "")
    top_h = float((macro.get("topbar") or {}).get("height") or 0) if shell == "header-top" else 0.0
    picked: list[dict] = []
    for item in texts:
        try:
            x, y, w, h = (float(v) for v in item["box"])
        except (KeyError, TypeError, ValueError):
            continue
        if w <= 0 or h <= 0:
            continue
        if x + w / 2.0 > side_w:
            continue  # 中心已越出侧栏跨度：主区内容
        if x + w > side_w * (1.0 + knobs.sidebar_span_slack):
            continue  # 主体越界：跨栏块，不能整条塞进侧栏
        if y + h / 2.0 < top_h - SIDEBAR_TOP_SLACK:
            continue  # 顶栏通高：品牌字标/账号区属于 header
        picked.append(item)
    picked.sort(key=lambda entry: (float(entry["box"][1]), float(entry["box"][0])))
    # 菜单是一列：至少 4 行共用同一条左沿（±12px）。散落的商品文案凑不出来，
    # 这条把"假侧栏"挡在门外，也顺带挡住单行标题。
    edges = sorted(float(entry["box"][0]) for entry in picked)
    best = 0
    for index, left in enumerate(edges):
        count = 0
        for other in edges[index:]:
            if other - left > 12.0:
                break
            count += 1
        best = max(best, count)
    if best < 4:
        return []
    return picked


def _inside_sidebar_span(
    box: list[int], macro: dict, canvas: tuple[int, int], *, profile=None
) -> bool:
    """容器是不是整个落在侧栏跨度里（落在里面的已被 `_sidebar_span_texts` 接管）。"""
    knobs = _perc_knobs(profile)
    sidebar = macro.get("sidebar") or {}
    side_w = float(sidebar.get("width") or 0)
    if side_w <= 0:
        return False
    shell = str(macro.get("shell_mode") or "")
    top_h = float((macro.get("topbar") or {}).get("height") or 0) if shell == "header-top" else 0.0
    try:
        x, y, w, _h = (float(v) for v in box[:4])
    except (TypeError, ValueError):
        return False
    return x + w <= side_w * (1.0 + knobs.sidebar_span_slack) and y >= top_h - 2


def _link_sections_to_bands(outline: list[dict], bands: list[dict]) -> None:
    """给每个区块标上它所属的行带序号（双向），让"同一行"这件事有两个来源互相印证。"""
    for index, band in enumerate(bands):
        band["sections"] = []
    for section in outline:
        y0 = section.get("_band_y")
        if y0 is None:
            continue
        for index, band in enumerate(bands):
            top, bottom = band["y_range"]
            if top - 8 <= y0 <= bottom + 8:
                section["row"] = index
                band["sections"].append(section.get("section"))
                break


def build_grounding_pack(
    image_path: str | Path, out_dir: Path, *, profile=None
) -> dict[str, Any]:
    """阶段一：确定性真值资产包（不调模型，~5s）。"""
    from src.app.services.structure.physical_perception import build_physical_plan

    image_path = Path(image_path)
    out_dir.mkdir(parents=True, exist_ok=True)
    started = time.time()
    plan, report = build_physical_plan(str(image_path), omniparser_url="")
    seconds_perception = time.time() - started  # 仅内部基础感知段，落盘见 meta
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
    # OCR 脏字清洗：伪图标前缀（`口删除`/`山导入`）剥离，英文粘连补齐空格。
    # 必须在 `_outline_texts` / 覆盖率分母之前做——否则门禁会逼着模型照抄脏字。
    texts, pseudo_icons_stripped, latin_space_fixed = _clean_ocr_labels(texts, image)
    # v2.8.0 上游感知：列几何不变量 + 2× 局部放大复检 OCR（零 LLM、零词表）。
    # 只有"复检结果与原文本严格一致/互为后缀"时才动手，任何拿不准的都保持原样。
    from src.app.services.structure.image_contract import extract_ocr_observations
    from src.hybrid import perception_repair as _repair

    repair_state = {"calls": 0, "clock_started": None}
    repair_seconds = {"A1": 0.0, "A2": 0.0, "A3": 0.0}
    repair_calls_by_stage = {"A1": 0, "A2": 0, "A3": 0}

    def _ocr_recheck(path: str) -> list[dict]:
        # 单页确定性安全上限：A1/A2 先跑（图标槽位与假位图优先），A3 后用剩余预算；
        # 触达总调用上限或时间软上限后新复检返回空结果（=该处证据不足，保持原样）。
        now = time.time()
        if repair_state["clock_started"] is None:
            repair_state["clock_started"] = now
        if repair_state["calls"] >= int(_repair.MAX_PAGE_REPAIR_CALLS):
            return []
        if now - float(repair_state["clock_started"]) >= float(_repair.PAGE_REPAIR_SOFT_SECONDS):
            return []
        repair_state["calls"] += 1
        return extract_ocr_observations(path)

    def _timed_repair(stage: str, fn, *args, **kwargs):
        calls_before = repair_state["calls"]
        started_repair = time.time()
        try:
            return fn(*args, **kwargs)
        finally:
            repair_seconds[stage] += time.time() - started_repair
            repair_calls_by_stage[stage] += repair_state["calls"] - calls_before

    icon_slot_fixed = _timed_repair(
        "A1",
        _repair.repair_icon_slots,
        texts,
        image,
        recheck=_ocr_recheck,
        evidence=_leading_icon_evidence,
        blob_of=_leading_blob,
        batch=True,
    )
    interior_icons_fixed = _timed_repair(
        "A2",
        _repair.strip_interior_icons,
        texts,
        image,
        recheck=_ocr_recheck,
    )
    word_gaps_fixed = _timed_repair(
        "A3",
        _repair.repair_word_gaps,
        texts,
        image,
        recheck=_ocr_recheck,
        batch=True,
    )

    containers = [
        n for n in nodes if n.get("type") == "container" and n.get("parent_id") is None
    ]
    containers.sort(key=lambda n: (-(n["bbox"][2] * n["bbox"][3]), n["bbox"][1], n["bbox"][0]))

    macro = _macro_layout(containers, canvas, image)
    # 侧栏行数的像素兜底：OCR 把菜单项读丢/读错时，这是唯一还能对上的信号
    pixel_sidebar_rows = sidebar_rows_pixel(image, canvas, macro)
    # 品牌块先出图（它要按**未掩膜**的原图裁）
    logo_record, logo_box = _brand_logo_asset(image, canvas, macro, texts, out_dir)
    # 像素标尺：骨架 / 取色 / 主色板（零 Token，纯 NumPy，单页 <30ms）
    pixel_ruler = _ruler.measure(image, [it["box"] for it in texts])
    # 外置刻度尺参考图（送模型的就是这张，画面本体零遮挡）
    ruler = build_ruler_image(image, out_dir / "reference_ruler.png")

    used: set[int] = set()
    sections: list[dict] = []
    # v2.1：侧栏跨度内的文本先按几何确定性圈定，容器分组不再有机会把它们
    # 抢去当"卡片"（激活态高亮条会把侧栏切成两截，下半截菜单就是这么丢的）。
    sidebar_texts = _sidebar_span_texts(texts, macro, canvas, profile=profile)
    used.update(id(it) for it in sidebar_texts)
    detected = (
        _detect_table(texts, canvas)
        or _detect_header_only_table(texts, canvas, texts)
        or _detect_empty_table(texts, containers, canvas)
    )
    if detected:
        table, members = detected
        used.update(id(it) for it in members)
        sections.append(
            {
                "_sort": min(float(it["box"][1]) for it in members),
                "section": "数据表格" if not table.get("empty") else "空表（仅表头）",
                "role": "table",
                # 列宽占比 + 对齐：确定性几何量，零 Token。R1 提示词拿它约束
                # `table-layout: fixed` + `<colgroup>`，避免模型自己猜列宽。
                "table": {**table, "column_profile": _table_column_profile(texts, table, members)},
            }
        )

    for order, node in enumerate(containers, start=1):
        box = [int(v) for v in node["bbox"]]
        # 侧栏跨度内的容器已被 `sidebar_texts` 接管，再认领一次只会生成一个空段。
        if sidebar_texts and _inside_sidebar_span(box, macro, canvas, profile=profile):
            continue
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
        band_y = min((float(it["box"][1]) for it in inside), default=float(box[1]))
        sections.append(
            {
                "_sort": band_y,
                "_band_y": band_y,
                "_box": box,
                "section": _section_label(role, order),
                "role": role,
                "items": _line_texts(inside),
            }
        )

    leftover = [it for it in texts if id(it) not in used]
    if leftover:
        leftover_y = min(float(it["box"][1]) for it in leftover)
        sections.append(
            {
                "_sort": leftover_y,
                "_band_y": leftover_y,
                "section": "散落文字",
                "role": "floating",
                "items": _line_texts(leftover),
            }
        )

    if sidebar_texts:
        sidebar_y = min(float(it["box"][1]) for it in sidebar_texts)
        sections.append(
            {
                "_sort": sidebar_y,
                "_band_y": sidebar_y,
                "section": "侧栏 1",
                "role": "sidebar",
                "items": _line_texts(sidebar_texts),
            }
        )

    sections.sort(key=lambda entry: entry["_sort"])
    outline, columns_hint, card_boxes, badge_boxes = _group_card_grids(sections, canvas, texts)
    if columns_hint:
        macro["grid_columns"] = columns_hint
    for entry in outline:
        entry.pop("_sort", None)
        entry.pop("_box", None)

    # 通用素材放到徽章识别**之后**：已被判成浮动徽章的连通域必须从 assets 里剔掉，
    # 否则模型会把"5.8折"的章面 PNG 当成品牌图标贴到卡片标题左边（实测踩过）。
    skip_boxes = [box for box in ([logo_box] if logo_box else []) + badge_boxes if box]
    # 中大型富媒体区先切：曲线/二维码/样机画不出来，只能 1:1 嵌原图。
    # 切过的区域不进小图标池，否则坐标轴刻度会被当成"可复用图标"再贴一次。
    media_assets, media_boxes = _extract_media_assets(
        image,
        [it["box"] for it in texts],
        out_dir,
        canvas,
        skip_boxes=skip_boxes,
        texts=texts,
        profile=profile,
    )
    asset_boxes: list[list[int]] = []
    crop_records = _extract_asset_crops(
        image,
        [it["box"] for it in texts],
        out_dir,
        canvas,
        texts=texts,
        skip_boxes=skip_boxes + media_boxes,
        boxes_out=asset_boxes,
        profile=profile,
    )
    assets = media_assets + ([logo_record] if logo_record else []) + crop_records
    # v2.8.0 A2：同列跨行结构不一致的格（同列多数行是文本、个别行被切成图标片）——
    # 复检验真后把文本写回 texts 并驳回那几块假切片。必须在 assets 生成之后：
    # "这一列有没有别的行是文本"和"这块切片能不能被复检读出同形词"都依赖它。
    reclaimed = _timed_repair(
        "A2",
        _repair.reclaim_fake_bitmap_cells,
        texts,
        assets,
        image,
        recheck=_ocr_recheck,
    )
    cells_recovered = int(reclaimed.get("cells") or 0)
    cell_duplicate_assets = int(reclaimed.get("assets") or 0)
    if cells_recovered:
        texts = _reading_order(texts)
    # 逐条坐标只落在 ocr_truth.json（内部核对/覆盖率用），**永不进 pack**。
    (out_dir / "ocr_truth.json").write_text(
        json.dumps(texts, ensure_ascii=False, indent=1) + "\n", encoding="utf-8"
    )
    # 已烘焙进 crop 的短标签（`热门` / `涨薪` / `免费发布`）不能再出现在文案清单里：
    # 模型只会照着清单逐字排，清单一撤它就不会叠第二枚。
    baked_counts: dict[str, int] = {}
    for record in crop_records:
        for text in record.get("baked_badges") or []:
            baked_counts[text] = baked_counts.get(text, 0) + 1
    baked_removed = _strip_baked_badges(outline, baked_counts)
    # 图片化资产的框（logo + media + crop）：锚点差分要把落在这些框里的 OCR 文本
    # 整体剔除——它们是图片像素，被 1:1 嵌图取代不算"文字丢失"。
    image_asset_boxes: list[list[int]] = []
    if logo_record and logo_box:
        image_asset_boxes.append([int(v) for v in logo_box])
    image_asset_boxes.extend([int(v) for v in box] for box in media_boxes)
    image_asset_boxes.extend([int(v) for v in box] for box in asset_boxes)
    # 裁框边缘避让外部独立文案（图片内部的烘焙字不受影响）。
    text_boxes_for_avoid = [
        [int(v) for v in (t.get("box") or [])[:4]] for t in texts if isinstance(t.get("box"), (list, tuple))
    ]
    if text_boxes_for_avoid:
        image_asset_boxes = [
            _shrink_box_away_from_texts(box, text_boxes_for_avoid) for box in image_asset_boxes
        ]

    # v2.5：2D 行带 + 块级几何（有空间关系，没有逐字坐标）
    row_bands = build_row_bands(containers, texts, canvas)
    grid_sizes = [entry["card_size"] for entry in outline if entry.get("card_size")]
    block_hints = build_block_hints(
        card_boxes, texts, canvas, macro, row_bands, card_sizes=grid_sizes
    )
    # 把"哪个区块属于哪一行"显式写出来：否则模型按文档顺序排，右边那栏会掉到下一段
    _link_sections_to_bands(outline, row_bands)
    for entry in outline:
        entry.pop("_band_y", None)

    # v2.8.1 记账口径：`perception_seconds` 是包含 A1~A3 全部复检在内的全段感知墙钟；
    # `base` = 全段 - A1~A3（其余确定性感知）；`repair` = A1~A3 之和；调用次数带分项。
    total_perception_s = time.time() - started
    repair_total_s = sum(repair_seconds.values())
    base_perception_s = max(0.0, total_perception_s - repair_total_s)
    repair_calls_total = sum(repair_calls_by_stage.values())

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
            "preview_width": int(ruler["width"]),
            "preview_scale": round(
                int(width) / float(max(1, ruler["width"] - ruler["pad"])), 3
            ),
            # 外置刻度尺的规格：读数就是原图 CSS 像素
            "ruler": {
                "pad": ruler["pad"],
                "major": ruler["major"],
                "minor": ruler["minor"],
                "sheet_width": ruler["width"],
                "sheet_height": ruler["height"],
            },
        },
        "macro_layout": macro,
        "row_bands": row_bands,
        "block_hints": block_hints,
        "content_outline": outline,
        "baked_badges": {
            "counts": baked_counts,
            "removed_tokens": baked_removed,
            "removed": list(getattr(_strip_baked_badges, "last_removed", [])),
        },
        "assets": assets,
        "pixel_ruler": {
            "skeleton": pixel_ruler["skeleton"],
            "palette": pixel_ruler["palette"],
            "text_probe": pixel_ruler["text_probe"][:48],
            "seconds": pixel_ruler["seconds"],
        },
        "meta": {
            "perception_seconds": round(total_perception_s, 2),
            "perception_base_seconds": round(base_perception_s, 2),
            "perception_repair_seconds": round(repair_total_s, 2),
            "repair_ocr_calls": {
                "total": int(repair_calls_total),
                "A1": int(repair_calls_by_stage["A1"]),
                "A2": int(repair_calls_by_stage["A2"]),
                "A3": int(repair_calls_by_stage["A3"]),
            },
            "perception_physical_seconds": round(seconds_perception, 2),
            "containers": report.containers,
            "rows": report.rows,
            "icons": report.icons,
            "omniparser": report.omniparser,
            "text_count": len(texts),
            "section_count": len(outline),
            "table_count": sum(1 for entry in outline if entry.get("table")),
            "band_count": len(row_bands),
            "badge_count": sum(
                len(card.get("badges") or [])
                for entry in outline
                for card in entry.get("cards") or []
            ),
            "block_hints": sorted(block_hints),
            "asset_count": len(assets),
            "media_asset_count": len(media_assets),
            # 真值框：闭环/门禁拿它核对"贴到哪、多大"
            "media_assets": [
                {"path": record["path"], "box": [int(v) for v in box]}
                for record, box in zip(media_assets, media_boxes)
            ],
            "brand_logo": bool(logo_record),
            # 逐框清单（logo / media / crop）：锚点差分与闭环守卫按它剔除"图片里的字"
            "image_asset_boxes": [[int(v) for v in box] for box in image_asset_boxes],
            # 完全落在图片资产框内的 OCR 文案：它们由 `<img>` 像素承担，
            # 不该出现在 HTML 覆盖率的分母里（否则富媒体页会被永久扣分）。
            "media_baked_texts": _texts_inside_boxes(texts, image_asset_boxes),
            # 跨版型确定性量尺：区带/公共边距/多栏占比/等比卡片行（零模型）。
            "layout_metrics": _layout_metrics(texts, image, canvas, image_asset_boxes),
            "pseudo_icons_stripped": int(pseudo_icons_stripped),
            "latin_space_fixed": int(latin_space_fixed),
            # v2.8.0 复检链路：每一项都是"复检与原文本一致才算数"的确定性修复
            "icon_slot_fixed": int(icon_slot_fixed),
            "cells_recovered": int(cells_recovered),
            "interior_icons_fixed": int(interior_icons_fixed),
            "word_gaps_fixed": int(word_gaps_fixed),
            "cell_duplicate_assets": int(cell_duplicate_assets),
            "sidebar_rows_pixel": int(pixel_sidebar_rows),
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
            "row_bands": pack.get("row_bands"),
            "block_hints": pack.get("block_hints"),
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

【画布与标尺】
1. 只输出一个完整 HTML 文档：`<!DOCTYPE html>` + `<html>` + `<head><style>` + `<body>`，
   CSS 全部内联在 `<style>` 里。**禁止**任何外网资源（CDN、字体链接、图标库、远程图片）。
2. 画布严格 __W__px × __H__px，底色 __BG__：
   `html,body{margin:0;padding:0;width:__W__px;height:__H__px;overflow:hidden;background:__BG__}`。
__RULER_RULE__

【布局：必须用 flex / grid / table 真排版】
4. 页面骨架（外壳拓扑 = __SHELL_MODE__）：
__SHELL_RULE__
__SIDEBAR_RULE__
__TOPBAR_RULE__
__COLUMNS_RULE__
5. **严禁**对下列元素使用 `position:absolute` / `position:fixed`：页面主体、侧栏、顶栏、
   卡片容器、卡片、表单行、表单项、表格、表格单元格、按钮。
   绝对定位只允许出现在三类元素上：悬浮角标、倾斜折扣章、输入框内的小图标，
   且全页绝对定位元素不得超过可见元素的 15%。
6. `row_bands` 是**同一水平行**的清单（区块上的 `row` 字段与 band 的 `sections`
   字段互为印证：同一个 row 里的区块必须并排成一行，**不要**按文档顺序把它们竖着排）：一条 band 里的 `columns` 必须并排落在同一行
   （`display:flex` + `justify-content:space-between`，或按 `w_pct` 分配列宽），
   **不许**让右栏掉到下一段——截图里"大标题 + 右侧搜索框"就是同一行。
   `y_range` 只用来判断上下顺序与段间距，**不是**给你写绝对定位的坐标。
7. `block_hints` 给的是块级尺寸：卡片网格用 `repeat(__COLS__,minmax(0,1fr))`；
   **单卡高度以 `content_outline` 里该 `card-grid` 自带的 `card_size: [w,h]` 为准**
   （不同区块的卡片尺寸可能差很大，`block_hints.card_height` 只是兜底）；
   字号按 `type_scale`（caption / body / h2 / h1）；
   `compact_controls` 里的小控件按它给的宽度渲染，**不要 `flex:1` 拉满整列**。
8. 表单行用 `display:grid;grid-template-columns:160px 1fr`；band 里的
   `fields[].control_width` 是该输入框的近似宽度。
9. 数据表必须原生 `<table>` 且 `width:100%;table-layout:fixed`，列宽用
   `<colgroup><col style="width:28%"><col style="width:14%">…</colgroup>` 按表格自带的
   `col_pct` 分配（每个 col 的宽度 = 该列 col_pct），
   单元格 `overflow:hidden`。**严禁**表格比画布宽（会右溢被裁）。
   若某 table 节点 `empty:true`：仍然要画 `<table>`——表头列名**从图里逐字读**，
   不要编造、不要用 div 拼；表体放一行空态（`暂无数据`），列数按图上竖线等分。
10. 全页每个区块**只画一次**：不许把卡片区、表格、按钮行在页面底部再画一遍
   （重复块会把内容撑到画布外，底部被裁掉）。
10b. **紧凑元素不许意外折行**：侧栏导航项、顶栏链接、标签、按钮统一
   `white-space:nowrap`（侧栏 `系统管理` 被折成两行就是这么来的）；
   需要省略时用 `text-overflow:ellipsis;overflow:hidden`，不要靠换行塞进去。

【徽章】
11. `content_outline` 里每张 card 的 `badges` 必须挂在**该卡片内部**：卡片
    `position:relative`，徽章 `position:absolute` 贴 `top/right`（`anchor`）。
    **禁止**挂到页面根部——那会跑到画布角落被裁掉。倾斜章用
    `transform:rotate(-12deg)`，不要贴图。
    若原图是**双框印章**（内环 + 外环），用 `box-shadow: inset 0 0 0 3px <色>`
    或嵌套一个内框来实现双环，**不要**画成实心块、也不要只描一圈。

【语义标签（下游要出原生交互控件）】
12. 搜索框 `<input type="search">`；表单输入 `<input>` / `<textarea>`；按钮 `<button>`；
    数据表 `<table><thead><tr><th>…</th></tr></thead><tbody><tr><td>…</td></tr></tbody></table>`。
    **禁止**用 `<div>` 冒充按钮 / 输入框 / 表格单元格。
    **凡图上有搜索框或主操作按钮（写邮件 / 登录 / 新建 / 搜索 / 提交 / 保存），
    必须落成原生 `<input>` / `<button>`**——哪怕它只包着一张图标；图标做 `<img>`，
    控件本体仍要是 `<button>`。下拉用 `<select>`，多行输入用 `<textarea>`。

【文案与素材】
13. 文案逐字取自 `content_outline`，不得改写、不得编造；同一段文案**只出现一次**。
    **同一行内的"标签+数值"必须用嵌套 `<span>` 串成一句**
    （`<span>上涨：<span class="u">328</span></span>`），不要给每个数值单独建 flex 子项，
    也不要用 `<b>`/`<strong>` 当 flex 的直接子项——发射端会把这行转成固定高度 auto-layout，
    30px 的字塞进 32px 行高时**数字会整段丢失**（浏览器看得见、Figma 里没有）。
    同理，任何一行的高度不得小于行内最大字号的 1.6 倍。
    整行必须 `white-space:nowrap` 且**总宽度 ≤ 容器宽度**：先收窄左右 margin，再把字号
    降到放得下（最小 24px），**绝不允许折行或被裁掉**——`平盘：640` 掉到第二行就是错。
14. `assets` 里的真实素材必须用 `<img src="assets/…">`（路径原样）：`kind:"logo"` 的
    放左上角、按 `width/height` 原尺寸，别拉伸；其余按 `placement` 摆位。
    **每个 `assets` 路径全页最多使用一次**（同一张图贴两处＝错）；
    徽章/折扣章**不要**贴图，用 CSS 画——**唯一例外**是记录里带 `baked_badges` 的
    `crop_*` 切片：那枚角标已经是图片像素（如 `["热门"]`），直接嵌图即可，
    **严禁**再手写 `<span>` 叠一枚（会同一位置出现两枚错位胶囊）。
    按钮里的箭头直接用文本 `→`，不要用素材图。
    **带数字/文案的彩色胶囊（如 `19 个新会话`、`推广`、`置顶`）必须用文字 + 背景色实现，
    严禁退化成无字实心色块**；抠图没覆盖到的小图标，宁可画 CSS 形状或省略，也不要拿碎图画纯色方块。
    **`kind:"icon"` / `"illustration"` 的切片是原图 1:1 像素**（多色图标、艺术字、照片级小图）：
    对应位置的图标**必须**用 `<img src="assets/crop_N.png" width=… height=…>` 贴回，尺寸按记录值；
    **严禁**用 `<div>`/`<i>` 配纯色或 `linear-gradient` 圆角块冒充图标——那是肉眼可见的假，
    本轮会按"弃用素材"直接扣分（同批别人用了 8 张、你一稿一张没用，扣满 6 分）。
    **禁止**用色块或假 SVG 替代真实素材，更**禁止**把素材拉伸成整页背景。
    切片里若原本压着"热门/新品"这类角标（记录里 `baked_badges` 非空），**角标已随切片
    1:1 贴回**，且它的文案已从 `content_outline` 里剔除：直接嵌图，不要再画角标文字。
14b. `kind:"media"` 是**只能 1:1 嵌原图**的中大型视觉区（`media_type`: `chart` 折线/
    K 线/柱状/仪表盘、`code-grid` 二维码/高密度黑白图形、`photo` 照片/手机样机/插画）：
    - **按记录里的 `box:[x,y,w,h]` 绝对定位**：媒体一律
      `position:absolute; left:x px; top:y px; width:w px; height:h px`（父级要
      `position:relative` 且不能有 padding/transform），**不要**用 flex/文档流估位置。
      这是全篇唯一允许用坐标的字段，多图并列时必须逐张对号入座；
    - 记录里的 `near` 是**它自己那张卡片最近的标题文字**：`near` 不同的两张图
      **绝不能互换**——恒生/国企/红筹这类并列卡片，图放错卡片比不贴更糟；
    - **严禁**用 CSS/SVG 手绘折线、柱状、四宫格、假二维码去"示意"——曲线和二维码画不出来；
    - 图表**外层**的卡片边框、标题、KPI 大数字、坐标轴文字标签仍用原生 HTML 写，
      只把内部绘图区交给这张图；不要把整张卡片塞成一张图（可编辑性优先）。
    - 切片里**已经带着坐标刻度/数字**的，不要再在它上面叠一层 HTML 刻度文字——
      双层数字会糊成一片；刻度只在切片没有自带时才补。
    - **层叠顺序**：`position:absolute` 的媒体若落在吸底横幅 / 浮层区域内，必须
      （a）把它写进那个容器的 DOM 里（横幅底色在下、图在上），或（b）给它
      `z-index` 高于横幅底色。否则不透明的横幅底色会把整张图整块盖掉——
      页面上只剩文字、二维码"凭空消失"，而 HTML 里其实还在。
    - `media` 图与其它素材一样：全页只用一次，`width/height` 按记录值，不拉伸。
15. 配色用 hex；渐变用 `linear-gradient`；圆角/描边/阴影按图还原。字体栈统一：
    `'Noto Sans SC','Open Sans','Microsoft YaHei',sans-serif`。
    暗色界面必须有**多阶层次**：画布 / 卡片 / 表头各用一档明确不同的暗灰，并配
    `1px` 低对比边框（比所在底色亮 8~12 级）；**禁止**整片同色死黑，也**禁止**在暗底上用纯白描边。

【浮层】
16. 跨屏吸底横幅（Sticky / Overlay Banner）、贴边悬浮挂件（客服/返回顶部/二维码浮窗）：
    作为**独立顶层块**放置——`position:absolute` 贴到它的真实位置，或 `position:sticky`；
    **不要**塞进底部普通文档流，否则会把下方正文整体挤上去。
    `absolute` 只给这类浮层用，其余布局仍用 flex/grid/table。

【数据表格】
- 一律 `table-layout:fixed` + `<colgroup><col style="width:N%">`，列宽按真值包
  `column_profile.col_widths_pct` **显式分配**（合计 100%）；没有给就用等分，
  **禁止**让浏览器自动算列宽——自动算在导出端会把右侧列挤没。
- 表头与单元格分别设 `text-align`：真值包给了 `header_align` 就照它，
  没给就表头居中、正文左对齐；**不要**整表统一用一种对齐。
- 单元格里放多个操作项（图标 + 文字）时用 `display:flex; gap:8px;`，
  不许让它们首尾相顶或叠在一起。
- 分组表（一根总表头下再分若干组）用**独立的分组表头行**
  （`<tr class="group"><td colspan=N>组名</td></tr>`），**不要**把组名塞进第一列；
  列宽仍由 `<colgroup>` 的百分比给。

【多列表单与原生控件】
- 多列表单优先 `display:grid`，标签列用固定比例（如 `grid-template-columns: 120px 1fr`）
  并 `text-align:right`，控件列占满剩余宽度。
- 下拉框用原生 `<select>` + `appearance:none`，箭头用**内联 `<svg>`** 绝对定位；
  **禁止**用 CSS border 三角形或渐变画箭头（导出端会静默丢失或变灰块）。
- 未勾选复选框：干净白底 + 浅灰 1px 边框 + `appearance:none`，不要用字符符号冒充。

【矢量图标卫生】
- 常规 UI 图标（菜单、工具栏、排序、操作列、状态）一律用**极简单 `<path>` 的
  24×24 内联 `<svg>`**，`fill="none" stroke="currentColor"`，随文字颜色走。
- **严禁**拿汉字（如 `山`、`文`）、空方框（`□`、`■`）、几何符号（`▲`、`※`、`▣`）
  冒充图标——它们在导出端要么变成缺字空洞，要么变成色块。
- 纯文字按钮与表格操作格**不许**用切片位图占位：它们必须是真 `<button>` / `<td>` 文本，
  图标只作为同行的小 `<svg>`。
- **严禁**用 `border-x-transparent` 之类的零宽高边框三角形画装饰；
  需要三角就用 `<svg><path d="…"/></svg>`。

【通栏与等比卡片流】
- 通栏（header/nav/满宽色带）**背景铺满整宽**，内层内容统一共享同一个左右内边距
  `content_inset_x`（真值包给了就用它），不要每个区块各写一套 padding。
- 单行导航/工具条里的每一项都要 `whitespace-nowrap` + `shrink-0`：宁可让行内滚动，
  也不许让"登录/创作/关注"这类短项被挤成两行。
- 横向重复的等宽卡片（商品卡、奖品卡、图文卡）一律
  `display:grid; grid-template-columns: repeat(N, minmax(0, 1fr)); gap:Xpx`，
  图片区写明确宽高比（`aspect-ratio` 或固定高度）+ `object-fit: cover`，
  **禁止**用 `flex` + 各卡自定义宽度拼出来（列宽会随内容抖动）。
- 凡 `display:grid` 的单元格、凡带 `text-overflow:ellipsis` 的容器，**一律补 `min-width:0`**：
  否则一个长标题就把整列撑爆，省略号永远不出现。
- 多级字号的价格（`$9.46`）用 `display:flex; align-items:baseline;` 拆成
  `<span>` 分别设字号，小数字号那一截也要能单行显示。

【非对称多栏与防左缘裁切】
- 多栏页面用 `display:grid; grid-template-columns: minmax(0,1fr) 320px;`（侧栏定宽、
  主栏可收缩），主栏必须补 `min-width:0`，外层给显式左右 `padding`。
- **严禁**用负外边距、`transform: translateX(-50%)` 的超宽定宽居中容器把正文
  推到画布外——左侧一旦裁切，正文首字就永远找不回来。
- 左文右按钮的摘要卡用 `grid-template-columns: minmax(0,1fr) auto`，
  按钮加 `whitespace-nowrap`；角标一律挂在 `position:relative` 的父元素内部，
  **不要**用负 `top/right` 挂到父元素之外（越界部分会被裁掉）。

【提交前自检】
- 卡片、表单、表格里有没有 `position:absolute`？有 → 改成 flex/grid/table。
- 页面里有没有 `<button>` / `<input>` / `<table>`？原图有控件就必须有。
- 有没有同一段文字、同一块卡片区写了两遍？有 → 删掉重复的。
- 表格有没有比画布宽？有 → `table-layout:fixed` + `col_pct`。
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

    ruler = canvas.get("ruler") or {}
    if ruler:
        pad = int(ruler.get("pad") or 0)
        major = int(ruler.get("major") or 200)
        minor = int(ruler.get("minor") or 50)
        ruler_rule = (
            f"3. 附图**顶部与左侧各有 {pad}px 刻度尺**：那是尺寸参考，**不属于画布**，\n"
            f"   严禁把刻度尺、刻度数字、边框画进 HTML。尺上的数字就是原图 CSS 像素\n"
            f"   （每 {major} 一个大刻度、每 {minor} 一个小刻度），读到的就是\"离左/上边多少 px、多宽多高\"，\n"
            f"   直接照抄，不要按附图比例再换算。"
        )
    else:
        ruler_rule = "3. 附图与画布 1:1，图上量到多少就写多少。"

    if scale > 1.02:
        scale_note = (
            f"\n   附图宽 {preview}px 是缩放后的参考图（含刻度尺），画布宽 {width}px；\n"
            f"   刻度数字已经是原图 CSS 像素，按数字读数即可，不要自己再乘 {scale:g}。"
        )
    else:
        scale_note = ""
    ruler_rule += scale_note

    shell_mode = str(macro.get("shell_mode") or "")
    if shell_mode == "header-top":
        shell_rule = (
            "   - **顶栏横跨整幅画布**（左上角品牌块在侧栏正上方）：\n"
            "     `body>.app{display:flex;flex-direction:column}` → `<header>` 宽 100% →\n"
            "     `<div class=\"body-row\">{display:flex;flex:1;min-height:0}` 里放侧栏 + 主区。\n"
            "     **严禁**把侧栏做成通高——那会把左上角品牌块右挤一条侧栏宽，右列被画布裁掉。\n"
            "     侧栏高度 = 画布高 − 顶栏高，从顶栏下沿开始。"
        )
    elif shell_mode == "sidebar-full":
        shell_rule = (
            "   - **侧栏通高在左**（从 y=0 到底）：`.app{display:flex}` → `<aside>` 通高 →\n"
            "     `<main>{display:flex;flex-direction:column;flex:1;min-width:0}`，主区第一行才是顶栏。\n"
            "     顶栏**只覆盖主区宽度**，不要横跨侧栏上方。"
        )
    else:
        shell_rule = "   - 本页没有稳定的顶栏/侧栏外壳，按图中实际分块排。"

    if sidebar:
        position = "顶栏下沿开始" if shell_mode == "header-top" else "从 y=0 通高"
        row_class = ".body-row" if shell_mode == "header-top" else "body>.app"
        sidebar_rule = (
            f"   - 左侧有 {sidebar}px 宽侧栏（{position}）：`{row_class}{{display:flex}}`，"
            f"侧栏 `flex:0 0 {sidebar}px`，主区 `flex:1;min-width:0`（别忘了 min-width:0，"
            f"否则表格会把主区撑破）。"
        )
    else:
        sidebar_rule = "   - 本页没有侧栏，不要凭空加一条。"
    if topbar:
        scope = "横跨整幅画布" if shell_mode == "header-top" else "只在主区上方"
        topbar_rule = (
            f"   - 顶栏{scope}（高约 {topbar}px，`display:flex;align-items:center`），"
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
        ("__RULER_RULE__", ruler_rule),
        ("__COLS__", str(columns) if columns >= 2 else "N"),
        ("__COLS__", str(columns) if columns >= 2 else "N"),
        ("__CONTENT_TOP__", str(content_top)),
        ("__CONTENT_BOTTOM__", str(content_bottom)),
        ("__CONTENT_H__", str(max(0, content_bottom - content_top))),
        ("__SHELL_MODE__", shell_mode or "plain"),
        ("__SHELL_RULE__", shell_rule),
        ("__SIDEBAR_RULE__", sidebar_rule),
        ("__TOPBAR_RULE__", topbar_rule),
        ("__COLUMNS_RULE__", columns_rule),
    ):
        rules = rules.replace(token, value)
    return rules



def _ruler_brief(pack: dict) -> str:
    """把 `pixel_ruler` 压成给 R1 的紧凑摘要（无标尺数据时返回空串）。"""
    data = pack.get("pixel_ruler") or {}
    if not data.get("skeleton") and not data.get("palette"):
        return ""
    try:
        return _ruler.compact_brief(
            data.get("skeleton") or {},
            data.get("palette") or {},
            data.get("text_probe") or [],
        )
    except Exception:  # noqa: BLE001 - 标尺只是增强，坏了不能拖垮生成
        return ""


def prompt_payload(pack: dict) -> dict:
    """喂给模型的全部事实——**只有四类**，没有任何逐条坐标。"""
    return {
        "canvas": pack["canvas"],
        "macro_layout": pack["macro_layout"],
        "row_bands": pack.get("row_bands") or [],
        "block_hints": pack.get("block_hints") or {},
        "content_outline": pack["content_outline"],
        "assets": pack["assets"],
    }


def _user_round1(pack: dict, image_uri: str) -> list[dict]:
    facts = json.dumps(prompt_payload(pack), ensure_ascii=False, indent=1)
    rules = _rules_for(pack["canvas"], pack["macro_layout"])
    brief = _ruler_brief(pack)
    if brief:
        rules += (
            "\n\n【实测标尺（像素真值，优先于目测）】\n"
            + brief
            + "\n落布局时，**每条色带的起止 Y 与底色都要逐条还原**：`y0..y1` 是绝对像素位置，"
            "顶栏、彩色导航条、底部吸底横幅的上下边界必须卡在这些整数上，"
            "不允许整体上缩、也不允许把色带压矮或丢掉；分栏宽度、块底色与文字 Hex 同理；"
            "正文仍用语义化 flex/grid 流式排，不要为对齐把整页写成 absolute。"
        )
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


# ── 模型调用：流式 / 高 max_tokens / 思考预算 / 探测 ──────────────────────
#
# 为什么不直接改 `llm_service.call_vlm`：那条路是 omni-cv 的生产入口，本轮只碰
# 原型脚本。这里自己发请求，好处是能按需注入 `stream` / `thinking_budget` /
# `reasoning_effort`，并把 usage 逐次记账（prompt / completion / reasoning）。

LLM_OPTIONS: dict[str, Any] = {
    "max_tokens": 0,          # 0 = 用 cfg.vision_max_tokens
    "stream": True,
    "thinking_budget": 0,     # 0 = 不注入
    "reasoning_effort": "",   # "" = 不注入
    "disable_thinking": False,  # True = 按网关支持情况关思考
}


def _usage_dict(usage: Any) -> dict:
    if usage is None:
        return {}
    if isinstance(usage, dict):
        details = usage.get("completion_tokens_details") or {}
        return {
            "prompt_tokens": usage.get("prompt_tokens"),
            "completion_tokens": usage.get("completion_tokens"),
            "reasoning_tokens": (details or {}).get("reasoning_tokens"),
            "total_tokens": usage.get("total_tokens"),
        }
    details = getattr(usage, "completion_tokens_details", None)
    reasoning = getattr(details, "reasoning_tokens", None) if details else None
    return {
        "prompt_tokens": getattr(usage, "prompt_tokens", None),
        "completion_tokens": getattr(usage, "completion_tokens", None),
        "reasoning_tokens": reasoning,
        "total_tokens": getattr(usage, "total_tokens", None),
    }


def _param_variants(
    thinking_budget: int, reasoning_effort: str, disable_thinking: bool = False
) -> list[dict]:
    """参数注入的降级顺序：显式关思考 → 全量 → 只走 extra_body → 全不注入。

    不同网关对 `reasoning_effort` / `thinking_budget` / `thinking` 的接受位置不一致，
    有的直接 400 拒收未知字段。按"能给就给、给不了就退"的顺序试，别让一个可选参数
    把整轮跑挂。
    """
    variants: list[dict] = []
    if disable_thinking:
        # OpenAI 兼容层常见两种关思考写法，先试结构化的 `thinking.type`，再退档位
        variants.append({"extra_body": {"thinking": {"type": "disabled"}}})
        variants.append({"extra_body": {"reasoning_effort": "none"}})
    if thinking_budget > 0 or reasoning_effort:
        head: dict = {"extra_body": {}}
        if thinking_budget > 0:
            head["extra_body"]["thinking_budget"] = int(thinking_budget)
        if reasoning_effort:
            head["reasoning_effort"] = reasoning_effort
        variants.append(head)
        soft: dict = {"extra_body": {}}
        if thinking_budget > 0:
            soft["extra_body"]["thinking_budget"] = int(thinking_budget)
        if reasoning_effort:
            soft["extra_body"]["reasoning_effort"] = reasoning_effort
        variants.append(soft)
    variants.append({})
    return variants


_THINK_BLOCK_RE = re.compile(r"<think\b[^>]*>[\s\S]*?</think\s*>", re.IGNORECASE)
_THINK_OPEN_RE = re.compile(r"<think\b[^>]*>[\s\S]*$", re.IGNORECASE)
_THINK_CLOSE_RE = re.compile(r"^[\s\S]*?</think\s*>", re.IGNORECASE)


def strip_think(text: str) -> tuple[str, int]:
    """剥掉混在正文里的 `<think>…</think>` 思考块，返回 `(正文, 剥离字符数)`。

    推理模型的网关行为不统一：有的走 `delta.reasoning_content`（规范），有的把
    `<think>` 直接拼进 `content`。后者如果不剥，`extract_html` 会先撞上思考文本里
    的伪 `<html>` 片段，整页就废了。
    """
    source = str(text or "")
    lowered = source.lower()
    # 注意：只看 `<think` 会漏掉"上游吞了开头、只剩 </think>"的情况
    if "<think" not in lowered and "</think" not in lowered:
        return source, 0
    cleaned = _THINK_BLOCK_RE.sub("", source)
    # 截断导致标签未闭合：开头有 <think 没结尾，去掉从这里到末尾的全部内容
    cleaned = _THINK_OPEN_RE.sub("", cleaned)
    # 只有闭合标签（思考被上游裁掉了开头）：去掉闭合标签之前的部分
    if "</think" in cleaned.lower():
        cleaned = _THINK_CLOSE_RE.sub("", cleaned)
    return cleaned, max(0, len(source) - len(cleaned))


#: 空烧熔断：正文 0 字且连续这么久只收到思考/静默，就主动断开这条流。
#: 依据：v1.8 实测 t1 的 R2 烧 409.6s（reasoning 56582 字符、content 0 字），
#: t2 的 R1 烧 389.3s；两页合计白烧 13 分钟。deepseek 默认 `reasoning_effort=high`，
#: 一旦"关思考"参数变体被网关忽略，就会退回这个黑洞。
EMPTY_BURN_SECONDS = 45.0
#: Claude 5.5 系在长上下文里会先流 3~6k 字 reasoning 再落笔，45s 会把它正常思考掐死
#: （v1.9 实测：opus/sonnet 在 45s 时 reasoning 已 3.4k/5.2k 字、正文 0）。
#: 100s 仍能拦住"烧满 32768 / 400s"的黑洞。
EMPTY_BURN_SECONDS_CLAUDE = 100.0
#: Claude `-low` 的最低思考档也会先流一点 reasoning，但比 medium 短得多；
#: 60s 还没落笔基本可判空烧（45s 实测会误杀，100s 又浪费 40s）。
EMPTY_BURN_SECONDS_CLAUDE_LOW = 60.0


def _empty_burn_for(model: str) -> float:
    """按模型族/档位给空烧阈值：Claude-low 60s、Claude-medium/high 100s、其余 45s。

    裸 ID 在该渠道等价 `-high`，所以没后缀时按 100s 处理。
    """
    name = str(model or "").lower()
    if "claude" not in name:
        return EMPTY_BURN_SECONDS
    if name.endswith("-low"):
        return EMPTY_BURN_SECONDS_CLAUDE_LOW
    return EMPTY_BURN_SECONDS_CLAUDE


def _stream_call(
    client,
    payload: dict,
    *,
    empty_burn_seconds: float = EMPTY_BURN_SECONDS,
    sink: dict | None = None,
) -> tuple[str, str, Any, str, bool]:
    """流式请求。返回 `(正文, 思考文本, usage, finish_reason, aborted)`（五元组不变）。

    空烧标志走 `sink`（可变 dict）而不是扩签名：现有调用方与 mock 单测按五元组
    解包，扩元组会把它们全弄挂（v1.9 第一版就踩过）。

    `reasoning_content` 与 `content` 严格分流：只有 `content` 参与 HTML 合成，
    思考只用于记账（字数/耗时），避免推理文本污染页面。

    `aborted=True` 表示正文超过 `RUNAWAY_CHARS` 被**主动掐断**：关思考档实测出现过
    5.8 万字符的失控生成，白烧 229s 还被 max_tokens 截断，这种 attempt 必须尽早止损。

    `empty_burn=True` 表示**只思考不落笔**：正文仍是 0 字、已过 `empty_burn_seconds`，
    主动断开。调用方据此降档到 `none` 重发一次（见 `call_vision`）。
    """
    chunks: list[str] = []
    thoughts: list[str] = []
    usage = None
    finish = ""
    total_chars = 0
    aborted = False
    empty_burn = False
    started = time.time()
    stream = client.chat.completions.create(**payload)
    for event in stream:
        used = getattr(event, "usage", None)
        if used is not None:
            usage = used
        for choice in getattr(event, "choices", None) or []:
            if getattr(choice, "finish_reason", None):
                finish = str(choice.finish_reason)
            delta = getattr(choice, "delta", None)
            if delta is None:
                continue
            thinking = getattr(delta, "reasoning_content", None)
            if thinking:
                thoughts.append(str(thinking))
            piece = getattr(delta, "content", None)
            if piece:
                chunks.append(str(piece))
                total_chars += len(str(piece))
                if total_chars > RUNAWAY_CHARS:
                    aborted = True
                    break
        if aborted:
            break
        # 只在"一个字正文都没出"时才判空烧：已经开始落笔的流不掐，交给 RUNAWAY_CHARS
        if not chunks and empty_burn_seconds > 0 and (time.time() - started) > empty_burn_seconds:
            empty_burn = True
            break
    if aborted:
        finish = "aborted_runaway"
    elif empty_burn:
        finish = "aborted_empty_burn"
    if sink is not None:
        sink["empty_burn"] = bool(empty_burn)
    return "".join(chunks), "".join(thoughts), usage, finish, aborted


def call_vision(
    messages: list[dict],
    cfg,
    *,
    max_tokens: int | None = None,
    stream: bool | None = None,
    thinking_budget: int | None = None,
    reasoning_effort: str | None = None,
    route: dict | None = None,
) -> tuple[str, dict, dict]:
    """调一次视觉模型，返回 `(text, usage, call_info)`。

    `route` 是 `protocol.route_spec()` 的产物（并发池的最小执行单元）：
    给它就**完全按 route 的模型 ID 与参数发**，不再走 `_param_variants` 的试探链
    （Claude 5.5 系靠模型名后缀切档，多传 `reasoning_effort` 会被中转静默丢弃）。
    不给则维持 v1.8 的旧行为，mock 单测与老调用零改动。
    """
    import openai

    if not getattr(cfg, "vision_api_key", None):
        raise ValueError("VISION_API_KEY 未配置，无法调用多模态模型")

    tokens = int(max_tokens or LLM_OPTIONS["max_tokens"] or 0)
    no_think_early = bool(LLM_OPTIONS.get("disable_thinking"))
    if not tokens:
        # 关思考时默认收口到 14000：没有思考约束的模型容易一路写下去
        tokens = NO_THINKING_MAX_TOKENS if no_think_early else int(cfg.vision_max_tokens)
    use_stream = LLM_OPTIONS["stream"] if stream is None else bool(stream)
    budget = int(thinking_budget if thinking_budget is not None else LLM_OPTIONS["thinking_budget"])
    effort = str(
        reasoning_effort if reasoning_effort is not None else LLM_OPTIONS["reasoning_effort"]
    ).strip()
    no_think = bool(LLM_OPTIONS.get("disable_thinking"))

    # route 自带渠道信息时必须用它建客户端：Claude 在 127.0.0.1:8045、DeepSeek 在
    # acctoken，只换 model 名会把 Claude 的请求发到 DeepSeek 网关（404 model_not_found）。
    client = openai.OpenAI(
        base_url=str((route or {}).get("base_url") or cfg.vision_base_url),
        api_key=str((route or {}).get("api_key") or cfg.vision_api_key),
        timeout=cfg.vision_timeout,
    )
    core = {
        "model": cfg.vision_model,
        "messages": messages,
        "temperature": float(getattr(cfg, "vision_temperature", 0.1)),
        "max_tokens": tokens,
    }
    if route:
        core["model"] = str(route.get("model") or core["model"])
        no_think = str(route.get("effort") or "") == "none"
        effort = str(route.get("effort") or "")
        base_variants = [dict(route.get("params") or {})] or [{}]
    else:
        base_variants = _param_variants(budget, effort, no_think)

    errors: list[str] = []
    empty_burn_hits = 0
    # 降档链最多两级：Claude-medium → Claude-low → deepseek(none)。
    # 只给一级的话，medium 熔断降到 low 后再烧就无路可走。
    downgrades_left = 2
    burn_seconds = float(
        LLM_OPTIONS.get("empty_burn_seconds") or _empty_burn_for(core["model"])
    )
    # 注：本环境 openai==1.3.5 不认 `stream_options` 这个 kwarg，但服务端流式响应
    # 自带 usage（实测 p/c/total 都在），所以不需要额外注入。
    for variant in base_variants:
        pending: list[dict] = [variant]
        while pending:
            current = pending.pop(0)
            retry_after_burn = False
            for mode in (("stream",) if use_stream else ()) + ("plain",):
                payload = {**core, **current}
                if mode == "stream":
                    payload["stream"] = True
                try:
                    started = time.time()
                    aborted = False
                    burn_sink: dict = {}
                    empty_burn = False
                    if payload.get("stream"):
                        raw_text, thinking, usage, finish, aborted = _stream_call(
                            client, payload, empty_burn_seconds=burn_seconds, sink=burn_sink
                        )
                        empty_burn = bool(burn_sink.get("empty_burn"))
                    else:
                        response = client.chat.completions.create(**payload)
                        message = response.choices[0].message
                        raw_text = message.content or ""
                        thinking = str(getattr(message, "reasoning_content", "") or "")
                        usage = response.usage
                        finish = str(response.choices[0].finish_reason or "")
                    elapsed = time.time() - started
                    if empty_burn:
                        # 只思考不落笔：按降档链重发（medium→low→deepseek，最多两级）
                        empty_burn_hits += 1
                        up_model = core["model"]
                        down_model, down_params = _protocol.downgrade_to_none(up_model)
                        # 同模型也可能降档（deepseek low→none 只是换 params），
                        # 所以不能只比 model 名。
                        if (
                            downgrades_left > 0
                            and burn_seconds > 0
                            and (down_model != up_model or down_params != current)
                        ):
                            downgrades_left -= 1
                            retry_after_burn = True
                            # 跨模型降档（Claude-low → deepseek）必须同时换客户端：
                            # 只改 model 名会把 deepseek 的请求发到 Claude 中转（404）。
                            if _protocol.channel_of(up_model) != _protocol.channel_of(down_model):
                                from . import tiers as _tiers

                                conf = _tiers.channel_config(
                                    _protocol.channel_of(down_model), dict(os.environ)
                                )
                                client = openai.OpenAI(
                                    base_url=conf["base_url"],
                                    api_key=conf["api_key"],
                                    timeout=cfg.vision_timeout,
                                )
                            core["model"] = down_model
                            if not LLM_OPTIONS.get("empty_burn_seconds"):
                                burn_seconds = _empty_burn_for(down_model)
                            pending.insert(0, dict(down_params))
                            break
                    text, inline_think = strip_think(raw_text)
                    return text, _usage_dict(usage), {
                        "max_tokens": tokens,
                        "stream": bool(payload.get("stream")),
                        "thinking_budget": budget or None,
                        "reasoning_effort": effort or None,
                        "disable_thinking": no_think or None,
                        "mode": mode,
                        "model": str(payload.get("model") or ""),
                        "route": (
                            {
                                "model": route.get("model"),
                                "effort": route.get("effort"),
                                "family": route.get("family"),
                                "role": route.get("role"),
                            }
                            if route
                            else None
                        ),
                        "params": sorted(k for k in payload if k not in {"messages"}),
                        "finish_reason": finish,
                        "aborted_runaway": bool(aborted),
                        # 空烧熔断遥测：本条 attempt 是否被掐、本次调用累计掐了几次
                        "aborted_empty_burn": bool(empty_burn) or None,
                        "empty_burn_hits": empty_burn_hits or None,
                        "empty_burn_seconds": burn_seconds if empty_burn_hits else None,
                        # 思考记账：分离字段的字数 + 正文里剥离出的 `<think>` 字数
                        "reasoning_chars": len(thinking or ""),
                        "inline_think_chars": int(inline_think),
                        "thinking_chars": len(thinking or "") + int(inline_think),
                        "content_chars": len(text),
                        "request_seconds": round(elapsed, 2),
                    }
                except Exception as exc:  # noqa: BLE001 - 逐个组合降级重试
                    errors.append(
                        "%s/%s: %s: %s"
                        % (
                            mode,
                            ",".join(sorted(current)) or "none",
                            type(exc).__name__,
                            exc,
                        )
                    )
                    continue
            if retry_after_burn:
                continue

    raise RuntimeError("视觉模型调用失败（已尝试全部参数组合）：\n" + "\n".join(errors[-4:]))


def probe_model(
    cfg,
    *,
    ladder: tuple[int, ...] = (256, 1024, 4096, 8192, 16384, 32768, 65536),
) -> int:
    """轻量探测：不跑管线、不传大图，用极短文本 ping 出这个端点到底支持什么。"""
    import openai

    ping = [{"role": "user", "content": "ping，只回复 ok"}]
    print(
        "[probe] model=%s base_url=%s key=%s"
        % (cfg.vision_model, cfg.vision_base_url, "set" if cfg.vision_api_key else "missing")
    )
    if not getattr(cfg, "vision_api_key", None):
        print("[probe] 缺 Key，无法探测")
        return 1

    client = openai.OpenAI(
        base_url=cfg.vision_base_url, api_key=cfg.vision_api_key, timeout=cfg.vision_timeout
    )

    def attempt(label: str, **kwargs) -> tuple[bool, str]:
        try:
            payload = {
                "model": cfg.vision_model,
                "messages": ping,
                "temperature": 0,
                **kwargs,
            }
            if payload.get("stream"):
                text, thinking, usage, finish, _aborted = _stream_call(client, payload)
                extra = f"chars={len(text)}"
            else:
                response = client.chat.completions.create(**payload)
                message = response.choices[0].message
                text = message.content or ""
                thinking = str(getattr(message, "reasoning_content", "") or "")
                usage = _usage_dict(response.usage)
                finish = response.choices[0].finish_reason
                extra = ""
            usage = usage if isinstance(usage, dict) else _usage_dict(usage)
            detail = "finish=%s tokens p=%s c=%s r=%s think_chars=%s %s" % (
                finish,
                usage.get("prompt_tokens"),
                usage.get("completion_tokens"),
                usage.get("reasoning_tokens"),
                len(thinking),
                extra,
            )
            print("  %-22s ok      %s" % (label, detail))
            return True, detail
        except Exception as exc:  # noqa: BLE001
            message = str(exc).replace("\n", " ")[:160]
            print("  %-22s reject  %s: %s" % (label, type(exc).__name__, message))
            return False, message

    def attempt_vision() -> tuple[bool, str]:
        """32×32 纯红小图，确认端点真的接受 image_url（多模态准入）。"""
        try:
            from PIL import Image

            buffer = io.BytesIO()
            Image.new("RGB", (32, 32), (220, 20, 20)).save(buffer, format="PNG")
            uri = "data:image/png;base64," + base64.b64encode(buffer.getvalue()).decode("ascii")
            messages = [
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": "这张图是什么颜色？只回复颜色名。"},
                        {"type": "image_url", "image_url": {"url": uri}},
                    ],
                }
            ]
            payload = {
                "model": cfg.vision_model,
                "messages": messages,
                "temperature": 0,
                # 推理模型会先思考再回答，32 太小会被思考吃光（实测 reply 为空）
                "max_tokens": 256,
            }
            # 按当前档位探测，确保"关思考 + 看图"能同时成立
            if LLM_OPTIONS.get("disable_thinking"):
                payload["extra_body"] = {"thinking": {"type": "disabled"}}
            elif LLM_OPTIONS.get("reasoning_effort"):
                payload["extra_body"] = {"reasoning_effort": LLM_OPTIONS["reasoning_effort"]}
            response = client.chat.completions.create(**payload)
            message = response.choices[0].message
            text = (message.content or "").strip().replace("\n", " ")[:40]
            usage = _usage_dict(response.usage)
            print(
                "  %-22s ok      reply=%r tokens p=%s c=%s"
                % ("image 32x32", text, usage.get("prompt_tokens"), usage.get("completion_tokens"))
            )
            return True, f"reply={text!r} p={usage.get('prompt_tokens')}"
        except Exception as exc:  # noqa: BLE001
            message = str(exc).replace("\n", " ")[:200]
            print("  %-22s reject  %s: %s" % ("image 32x32", type(exc).__name__, message))
            return False, f"{type(exc).__name__}: {message}"

    supported: list[str] = []
    rejected: list[str] = []

    ok_text, _ = attempt("text ping", max_tokens=64)
    if ok_text:
        supported.append("text")

    ok_stream, _ = attempt("stream", max_tokens=64, stream=True)
    if ok_stream:
        supported.append("stream")

    ok_usage, _ = attempt(
        "stream+usage", max_tokens=64, stream=True,
        extra_body={"stream_options": {"include_usage": True}},
    )
    if ok_usage:
        supported.append("stream+extra_body.usage")

    # 多模态准入：有些网关只代理纯文本模型，图片输入会 400/422。用 32×32 纯红小图
    # 探一次最便宜——不通过就没必要跑管线（省掉两页几十万 token）。
    ok_image, image_detail = attempt_vision()
    (supported if ok_image else rejected).append("image_input")
    if not ok_image:
        print("[probe] 端点不接受图像输入，停止后续探测/运行")
        return 2
    if ok_image:
        print("[probe] image_input ok：%s" % image_detail)

    max_ok = 0
    for value in ladder:
        ok, _ = attempt(f"max_tokens {value}", max_tokens=value)
        if ok:
            max_ok = max(max_ok, value)
        else:
            break
    if max_ok:
        supported.append(f"max_tokens<={max_ok}")

    ok_budget, _ = attempt(
        "thinking_budget 64", max_tokens=64, extra_body={"thinking_budget": 64}
    )
    (supported if ok_budget else rejected).append("thinking_budget")

    def effort_probe(label: str, **kwargs) -> tuple[bool, int, int]:
        """关思考探测。判据用 `reasoning_content` 字数——该网关不回报
        `completion_tokens_details.reasoning_tokens`（永远是 None），只能看正文流。"""
        try:
            payload = {
                "model": cfg.vision_model,
                "messages": ping,
                "temperature": 0,
                "max_tokens": 256,
                **kwargs,
            }
            response = client.chat.completions.create(**payload)
            message = response.choices[0].message
            usage = _usage_dict(response.usage)
            text = (message.content or "").strip()
            thinking = str(getattr(message, "reasoning_content", "") or "")
            print(
                "  %-24s ok      think_chars=%d c=%s chars=%d"
                % (label, len(thinking), usage.get("completion_tokens"), len(text))
            )
            return True, len(thinking), len(text)
        except Exception as exc:  # noqa: BLE001
            detail = str(exc).replace("\n", " ")[:150]
            print("  %-24s reject  %s: %s" % (label, type(exc).__name__, detail))
            return False, -1, 0

    configured = LLM_OPTIONS["reasoning_effort"] or "low"
    probes = [
        ("effort none", {"extra_body": {"reasoning_effort": "none"}}),
        ("thinking.type=disabled", {"extra_body": {"thinking": {"type": "disabled"}}}),
        ("effort %s" % configured, {"extra_body": {"reasoning_effort": configured}}),
    ]
    zero_thinking: list[str] = []
    for label, kwargs in probes:
        ok, think_chars, chars = effort_probe(label, **kwargs)
        (supported if ok else rejected).append(label)
        if ok and think_chars == 0 and chars > 0:
            zero_thinking.append(label)
    print(
        "[probe] 关思考生效: %s"
        % (", ".join(zero_thinking) if zero_thinking else "无（各档位仍在输出 reasoning_content）")
    )

    print("[probe] 支持: %s" % (", ".join(supported) or "无"))
    print("[probe] 不支持/未接受: %s" % (", ".join(rejected) or "无"))
    return 0


def extract_html(raw: str) -> str:
    """从模型输出里取出 HTML 文档；顺便把常见的外网引用剔掉（离线可渲染）。"""
    # 兜底：`call_vision` 已剥离过，这里再保一次，避免直接调用时被思考文本带偏
    text = strip_think(str(raw or ""))[0]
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
    # 前置边界不能少：`height` 会匹配到 `line-height` 的尾巴，把合法行高补成 px
    r"(?<![-\w])(?P<prop>left|top|right|bottom|width|height|margin|margin-left|margin-top|"
    r"margin-right|margin-bottom|padding|padding-left|padding-top|padding-right|"
    r"padding-bottom|border-radius|font-size|gap)"
    r"\s*:\s*(?P<value>-?\d+(?:\.\d+)?)(?=$|[;\"'])",
    re.IGNORECASE,
)


def repair_css_units(html: str) -> tuple[str, int]:
    """给无单位的长度补 `px`。

    模型经常写 `style="left:424;top:133;width:240px"`——`left:424` 在 CSS 里**整条无效**，
    浏览器直接当没写，元素全部塌到 (0,0)。FluxWeaver 那版就是这样：DOM 采出来 152 个
    元素的 bbox 全是 `[0,0,…]`，下游判定互相遮挡后只剩 3 个容器，Axure 只出 4 个控件。
    这类错误纯属手滑，修起来是确定性的：只给"数字后面直接跟引号/分号"的补 px。

    **`line-height` / `letter-spacing` 必须排除**：这两个属性本来就允许无单位（1.5 =
    1.5 倍行高、2 = 2px 字距）。补成 `1.5px` 会让行盒塌成 1.5px——浏览器里文字仍会
    溢出可见，但 DOM 采到的高度是 1.5，Figma 侧按这个高度裁切，整块文字直接消失。
    2026-11-21 的 deepseek 单变量实验就踩在这里（h1/h3/副标题 4 处全丢）。
    """
    fixes = 0

    def replace(match: re.Match) -> str:
        nonlocal fixes
        fixes += 1
        return f"{match.group('prop')}:{match.group('value')}px"

    return _UNITLESS_RE.sub(replace, html), fixes


STRUCTURE_JS = """(cfg) => {
  const sidebarW = (cfg && cfg.sidebar_width) || 0;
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
  const clip = document.getElementById('hybrid-clip');

  // ── 文本-控件碰撞：正文文字压在按钮/输入框上（`以auto用户身份执行` 压按钮）──
  // 只取"最内层文本容器"（自己直接含文本节点、没有含文字的子元素），否则外层
  // 容器会连带整段区域造成大量误报；控件内部的文字（按钮 label）不算。
  const isTextLeaf = (el) => {
    if (!el.childNodes) return false;
    let hasText = false, hasChildWithText = false;
    for (const node of el.childNodes) {
      if (node.nodeType === 3 && node.textContent.trim()) hasText = true;
      if (node.nodeType === 1 && node.textContent && node.textContent.trim()) hasChildWithText = true;
    }
    return hasText && !hasChildWithText;
  };
  const controls = Array.from(document.querySelectorAll('button,input,textarea,select'))
    .map((el) => ({el, rect: el.getBoundingClientRect(), tag: el.tagName.toLowerCase()}))
    .filter((item) => item.rect.width >= 8 && item.rect.height >= 8);
  const overlaps = [];
  if (controls.length) {
    const range = document.createRange();
    const candidates = Array.from(document.querySelectorAll('body *')).filter((el) => {
      if (el.closest('button,input,textarea,select')) return false;
      if (!isTextLeaf(el)) return false;
      const rect = el.getBoundingClientRect();
      return rect.width >= 4 && rect.height >= 4;
    });
    for (const el of candidates) {
      // 用 Range 量**文字墨迹**：`white-space:nowrap` + `overflow:visible` 时
      // getBoundingClientRect 还是 66px，但文字实际已经压到隔壁按钮上了
      range.selectNodeContents(el);
      const rects = Array.from(range.getClientRects()).filter(
        (rect) => rect.width >= 2 && rect.height >= 2
      );
      for (const rect of rects) {
        const area = rect.width * rect.height;
        if (area <= 0) continue;
        for (const control of controls) {
          // 控件嵌在这个文字容器里（`<label><input>文案</label>`）不算碰撞，
          // 但同一段文字压到**别的**控件仍要算——只跳过这一个控件。
          if (el.contains(control.el)) continue;
          const cx = Math.max(0, Math.min(rect.right, control.rect.right) - Math.max(rect.left, control.rect.left));
          const cy = Math.max(0, Math.min(rect.bottom, control.rect.bottom) - Math.max(rect.top, control.rect.top));
          const inter = cx * cy;
          if (inter < 400) continue;
          const ratio = inter / Math.min(area, control.rect.width * control.rect.height);
          // 完全包含（搜索框里的 `/` 快捷键、图标）是**有意嵌套**，不算碰撞
          if (ratio >= 0.95) continue;
          if (ratio < 0.15) continue;
          overlaps.push({
            text: (el.textContent || '').trim().slice(0, 24),
            tag: control.tag,
            ratio: Math.round(ratio * 100) / 100,
            inter: Math.round(inter),
            // 碰撞框（文字那一侧）：闭环要据此切 1:1 对照图。
            box: [Math.round(rect.x), Math.round(rect.y),
                  Math.round(rect.width), Math.round(rect.height)],
          });
        }
      }
    }
  }
  overlaps.sort((a, b) => b.ratio - a.ratio);

  // 侧栏里有几段可见文字（导航行数兜底：OCR 把 `PC端` 读成 `d` 时只能靠这个）
  let sidebarTexts = 0;
  if (sidebarW > 0) {
    const seen = new Set();
    for (const el of document.querySelectorAll('body *')) {
      if (el.closest('button,input,textarea,select')) continue;
      if (!isTextLeaf(el)) continue;
      const rect = el.getBoundingClientRect();
      if (rect.width < 2 || rect.height < 2) continue;
      if (rect.right > sidebarW + 8) continue;
      const text = (el.textContent || '').trim();
      if (!text) continue;
      seen.add(text);
    }
    sidebarTexts = seen.size;
  }

  // 底边裁切：外层 `overflow:hidden` 会让 scrollHeight 看不到被吞掉的整行
  // （FluxWeaver 第 5 行就是这么被 826px 画布腰斩而不报警的）。
  // 这里直接量**节点墨迹**的 bottom：tr / 控件 / 文本叶子，超过画布 +2px 就记账。
  let bottomClipped = 0;
  const bottomSamples = [];
  const canvasH = (cfg && cfg.canvas_height) || 0;
  if (canvasH > 0) {
    const range2 = document.createRange();
    const seen = new Set();
    const note = (el, rect, kind) => {
      if (rect.height < 2 || rect.bottom <= canvasH + 2) return;
      bottomClipped += 1;
      const text = (el.textContent || '').trim().slice(0, 16);
      const key = kind + '|' + text;
      if (bottomSamples.length < 5 && !seen.has(key)) {
        seen.add(key);
        bottomSamples.push({kind, text, bottom: Math.round(rect.bottom)});
      }
    };
    for (const el of document.querySelectorAll('tr')) note(el, el.getBoundingClientRect(), 'tr');
    for (const el of document.querySelectorAll('button,input,textarea,select')) {
      note(el, el.getBoundingClientRect(), el.tagName.toLowerCase());
    }
    for (const el of document.querySelectorAll('body *')) {
      if (!isTextLeaf(el)) continue;
      range2.selectNodeContents(el);
      for (const rect of range2.getClientRects()) note(el, rect, 'text');
    }
  }
  // 素材复用：同一个 `assets/…` 图片在可见 DOM 里被贴了几次。
  // 模型见过"一枚小圆标"之后很容易把它当万能图标，一排贴 18 次——像素分掉得不多
  // （面积小），但页面语义明显是错的，所以单独记一条可定位的软告警。
  const assetMap = new Map();
  for (const el of document.querySelectorAll('img[src^="assets/"]')) {
    const rect = el.getBoundingClientRect();
    if (rect.width < 2 || rect.height < 2) continue;
    const st = window.getComputedStyle(el);
    if (st.display === 'none' || st.visibility === 'hidden') continue;
    if (parseFloat(st.opacity || '1') === 0) continue;
    const src = el.getAttribute('src') || '';
    const row = assetMap.get(src) || {src: src, count: 0, boxes: []};
    row.count += 1;
    if (row.boxes.length < 24) {
      row.boxes.push([Math.round(rect.x), Math.round(rect.y),
                      Math.round(rect.width), Math.round(rect.height)]);
    }
    assetMap.set(src, row);
  }
  // 背景图里的素材复用：`background-image:url(assets/x.png)` 同样会被一排贴满，
  // 但它不是 `<img>`，上面那圈扫描看不见。url 里切出 `assets/…` 做同口径 key。
  for (const el of document.querySelectorAll('body *')) {
    const bg = window.getComputedStyle(el).backgroundImage || '';
    if (bg.indexOf('assets/') < 0) continue;
    const rect = el.getBoundingClientRect();
    if (rect.width < 2 || rect.height < 2) continue;
    const counted = new Set();
    const re = /url\\((['"]?)([^'")]+)\\1\\)/g;
    let match;
    while ((match = re.exec(bg)) !== null) {
      const raw = match[2] || '';
      const at = raw.indexOf('assets/');
      if (at < 0) continue;
      const src = raw.slice(at);
      if (counted.has(src)) continue;
      counted.add(src);
      const row = assetMap.get(src) || {src: src, count: 0, boxes: []};
      row.count += 1;
      if (row.boxes.length < 24) {
        row.boxes.push([Math.round(rect.x), Math.round(rect.y),
                        Math.round(rect.width), Math.round(rect.height)]);
      }
      assetMap.set(src, row);
    }
  }
  const assetReuse = Array.from(assetMap.values()).filter((row) => row.count > 1);

  // 文本被容器挤掉多少（nowrap 但内容比盒子宽）：这是"文字看不见"的确定性指纹。
  // 用 scrollWidth-clientWidth **累加**，不是数元素个数——同一个元素被多挤 170px 和
  // 10px 不是一回事。Gmail 的 `.c4` 就是这么丢掉 "Welcome to Figma for Education" 的：
  // 旁边的 `.c3` 从 220 撑到 390，`.c4` 被挤成两行，发射端按 lines 出字只剩第二行。
  let textClipPx = 0;
  const textClipSamples = [];
  for (const el of document.querySelectorAll('body *')) {
    const csClip = window.getComputedStyle(el);
    if (csClip.whiteSpace !== 'nowrap') continue;
    if (el.clientWidth < 8) continue;
    if (el.scrollWidth <= el.clientWidth + 2) continue;
    const clippedText = (el.textContent || '').trim();
    // 没有文字的元素挤出去的是**子元素**（图标行/缩略图条），不是"文字看不见"。
    // p5 实测：一条纯图标 nowrap 行撑出 140px，把 +13.7 分的补丁判成退化回滚。
    if (!clippedText) continue;
    const px = el.scrollWidth - el.clientWidth;
    textClipPx += px;
    if (textClipSamples.length < 5) {
      textClipSamples.push({
        text: clippedText.slice(0, 24),
        px: Math.round(px),
      });
    }
  }
  // `assets/media_*` 的实际落位：闭环/门禁拿它与真值框逐张核对（重贴/重叠/漂移/出界）
  const mediaImages = [];
  for (const el of document.querySelectorAll('img[src*="assets/media_"]')) {
    const r = el.getBoundingClientRect();
    if (r.width < 2 || r.height < 2) continue;
    const raw = el.getAttribute('src') || '';
    const at = raw.indexOf('assets/');
    const key = at >= 0 ? raw.slice(at, at + raw.indexOf('.png', at) + 4 - at) : raw;
    mediaImages.push({
      src: key,
      box: [Math.round(r.x), Math.round(r.y), Math.round(r.width), Math.round(r.height)],
    });
  }
  // `assets/crop_*` 是"整块切下来的图标/插图"，位置错了就是"头像跑到别人卡片里"。
  // 这类错位在像素分上只掉一点点（小图只占几十像素），但肉眼一眼假，必须单独锚定。
  // v2.3：把 `assets/brand_logo.png` 这类**非 media 的整图素材**也一起采集。
  // 它们多数没有真值框（不做漂移判定），但"当前渲染框"是闭环判断"这张图是不是
  // 摆错了/超尺寸了"的唯一依据——p5 的 logo 被渲染成 416×110 占满顶栏就是靠它发现。
  const cropImages = [];
  for (const el of document.querySelectorAll('img[src*="assets/"]')) {
    const rawEl = el.getAttribute('src') || '';
    if (rawEl.indexOf('assets/media_') >= 0) continue;   // media 走 media_images
    const r = el.getBoundingClientRect();
    if (r.width < 2 || r.height < 2) continue;
    const at = rawEl.indexOf('assets/');
    const key = at >= 0 ? rawEl.slice(at, at + rawEl.indexOf('.png', at) + 4 - at) : rawEl;
    cropImages.push({
      src: key,
      box: [Math.round(r.x), Math.round(r.y), Math.round(r.width), Math.round(r.height)],
      natural: [el.naturalWidth || 0, el.naturalHeight || 0],
    });
  }
  // 可见文本块（给 media-overlap 判"压住正文"、给锚点差分当 NOW 侧真值用）
  const mediaTexts = [];
  for (const el of document.querySelectorAll('body *')) {
    const own = Array.from(el.childNodes).filter((n) => n.nodeType === 3 && (n.textContent || '').trim());
    if (!own.length) continue;
    if (Array.from(el.children).some((c) => (c.textContent || '').trim())) continue;
    // 用 Range 取"文本自身"的矩形：元素盒是块级盒，`width:100%` 的单元格/行容器
    // 能把 4 个字的文本报成 590px 宽，锚点中心一算就偏出 280px（假漂移）。
    let r = el.getBoundingClientRect();
    try {
      const range = document.createRange();
      range.selectNodeContents(el);
      const rr = range.getBoundingClientRect();
      if (rr.width >= 4 && rr.height >= 4) r = rr;
    } catch (err) {}
    if (r.width < 8 || r.height < 6) continue;
    const txt = own.map((n) => n.textContent).join('').replace(/\\s+/g, ' ').trim();
    if (!txt) continue;
    mediaTexts.push({t: txt.slice(0, 24), box: [Math.round(r.x), Math.round(r.y), Math.round(r.width), Math.round(r.height)]});
    if (mediaTexts.length >= 400) break;
  }

  assetReuse.sort((a, b) => b.count - a.count);

  // 假图标雷达：模型画不出图标时留下两类确定性痕迹——
  //   1) `empty-box`：空壳小方框 / 纯色占位块。12~48px、近似方形、内部无字无图，
  //      但有可见边框或非透明实心底色（`<div class="ico">` 只有背景色的那种）。
  //   2) `glyph`：直接拿几何占位字符当图标（`□ ▣ ○ ●`），去空白后只有一个字符。
  // 必须排除真复选框（`<input type=checkbox|radio>`、`[role=checkbox]`）——邮件列表
  // 的勾选列在原图里本来就是一排空框，误报会把 12 个真控件当成 12 个假图标。
  // 这里只做**候选**采集，误伤由 `loop.filter_placeholder_icons` 用原图逐块复核。
  const PLACEHOLDER_GLYPHS = '□▢■▣◻◼◽◾⬜⬛○●◯▪▫';
  const pAlpha = (colour) => {
    const low = String(colour || '').trim().toLowerCase();
    if (!low) return 0;
    if (low === 'transparent') return 0;
    const cut = low.lastIndexOf(',');
    if (low.indexOf('rgba(') === 0 && cut > 0) {
      const value = parseFloat(low.slice(cut + 1, low.length - 1));
      return isNaN(value) ? 1 : value;
    }
    return 1;
  };
  const pHidden = (el) => {
    const st = window.getComputedStyle(el);
    if (st.display === 'none' || st.visibility === 'hidden') return true;
    return parseFloat(st.opacity || '1') === 0;
  };
  const pOverlap = (a, b) => {
    const ix = Math.max(0, Math.min(a[0] + a[2], b[0] + b[2]) - Math.max(a[0], b[0]));
    const iy = Math.max(0, Math.min(a[1] + a[3], b[1] + b[3]) - Math.max(a[1], b[1]));
    const inter = ix * iy;
    if (inter <= 0) return 0;
    return inter / Math.max(1, a[2] * a[3] + b[2] * b[3] - inter);
  };
  const placeholderItems = [];
  const pPush = (item) => {
    if (placeholderItems.length >= 60) return;
    for (const seen of placeholderItems) {
      if (seen.kind === item.kind && pOverlap(seen.box, item.box) > 0.85) return;
    }
    placeholderItems.push(item);
  };
  for (const el of document.querySelectorAll('body *')) {
    if (placeholderItems.length >= 60) break;
    const name = el.tagName.toLowerCase();
    if (name === 'input' || name === 'textarea' || name === 'select' || name === 'option') continue;
    if (name === 'img' || name === 'svg' || name === 'canvas' || name === 'video') continue;
    if (el.getAttribute('role') === 'checkbox' || el.getAttribute('role') === 'radio') continue;
    // `<label><input type=checkbox>文案</label>` 这种包装层同样不算假图标
    if (el.closest('[role="checkbox"],[role="radio"]')) continue;
    if (el.closest('input[type="checkbox"],input[type="radio"]')) continue;
    const rect = el.getBoundingClientRect();
    if (rect.width < 12 || rect.height < 12) continue;   // 极小圆点（状态点、分隔点）
    // 110 而不是 48：多色/带笔画的图标常被画成 52~80px 的圆角块（`.ic{76px}`），
    // 48 的上限让它们整批漏网；更大的面板/图片位由下面的"无字无子元素"判据挡掉。
    if (rect.width > 110 || rect.height > 110) continue;
    if (rect.right <= 0 || rect.bottom <= 0) continue;
    const style = window.getComputedStyle(el);
    const box = [Math.round(rect.x), Math.round(rect.y),
                 Math.round(rect.width), Math.round(rect.height)];
    const raw = (el.textContent || '').replace(/\\s+/g, '');
    if (el.children.length === 0 && raw.length === 1 && PLACEHOLDER_GLYPHS.indexOf(raw) >= 0) {
      pPush({
        kind: 'glyph',
        text: raw,
        box: box,
        style: 'font-size:' + style.fontSize + ';color:' + style.color,
      });
      continue;
    }
    // 彩色方块里塞一个汉字/字母当图标（`<i class="ic">保</i>`）：这是"纯色块"的变体，
    // 只是为了躲过"无字实心块"的判据。原图那里是多色插画时，ref_diff 会确认它是假的。
    const solidish = pAlpha(style.backgroundColor) >= 0.05
      || String(style.backgroundImage || '').indexOf('gradient') >= 0;
    if (raw.length === 1 && solidish && rect.width >= 28 && rect.width <= 110) {
      const tileRatio = rect.width / Math.max(1, rect.height);
      if (tileRatio >= 0.6 && tileRatio <= 1.7) {
        pPush({
          kind: 'letter-tile',
          text: raw,
          box: box,
          style: 'bg:' + style.backgroundColor + ';radius:' + style.borderTopLeftRadius,
        });
        continue;
      }
    }
    if (raw) continue;                                   // 有可见文字的不是占位块
    if (el.querySelector('img,svg')) continue;            // 里面有真图/真 svg
    // 有子元素就别在父层判：父层是个"套壳"，真正画东西的是子元素。
    // **伪元素不算"画了东西"**：`::after` 画的放大镜手柄、`::before` 画的键盘按键
    // 在 Figma 导出里会整段消失，只留一个空方框——那正是这一层要抓的东西。
    if (el.children.length) continue;
    const bgImage = String(style.backgroundImage || 'none');
    // 只有 `url(...)` 才算"画了东西"；`linear-gradient` 只是**纯色块的另一种写法**，
    // 恰恰是模型偷懒画图标最常用的形态（`<i style="background:linear-gradient(...)">`）。
    if (bgImage && bgImage.indexOf('url(') >= 0) continue;
    // 「实心底色」或「闭合边框」。**四边必须等宽同色且有 alpha**：
    // CSS 三角（`border-top:12px solid;border-left:9px transparent`）四边不等宽、
    // 颜色也不一致，那是一个画好的下拉箭头，不是空壳。
    const bwSides = [style.borderTopWidth, style.borderRightWidth,
                     style.borderBottomWidth, style.borderLeftWidth].map((v) => parseFloat(v || '0'));
    const bcSides = [style.borderTopColor, style.borderRightColor,
                     style.borderBottomColor, style.borderLeftColor];
    const uniformFrame = bwSides.every((v) => Math.abs(v - bwSides[0]) < 0.6)
      && bcSides.every((c) => String(c) === String(bcSides[0]))
      && bwSides[0] >= 1 && pAlpha(bcSides[0]) >= 0.1;
    const solidFill = pAlpha(style.backgroundColor) >= 0.05;
    const gradientFill = bgImage.indexOf('gradient') >= 0;
    // 大尺寸（48~110px）只抓**实心/渐变填充**：80px 的 1px 边框空框通常是图片位/
    // 面板占位，不是"画不出来的图标"；而 `<i style="background:…#…">` 那种必须抓。
    const bigBlock = rect.width > 48 || rect.height > 48;
    if (bigBlock && !solidFill && !gradientFill) continue;
    if (!uniformFrame && !solidFill && !gradientFill) continue;
    const ratio = rect.width / Math.max(1, rect.height);
    if (ratio < 0.5 || ratio > 2.0) continue;
    pPush({
      kind: 'empty-box',
      text: '',
      box: box,
      style: 'bg:' + style.backgroundColor + ';border:' + style.borderTopWidth + ' '
        + style.borderTopStyle + ';radius:' + style.borderTopLeftRadius,
    });
  }
  placeholderItems.sort((a, b) => (a.box[1] - b.box[1]) || (a.box[0] - b.box[0]));

  // ── 可见文本清单（多重集）+ 两个"隐性丢字"指纹 ───────────────────────────
  // 为什么不再只看 OCR 集合：`text_delta` 比的是"命中集合"，同一个词在页面别处
  // 还有副本时，删掉一处 Set 差集是空的（AtomGit 的 `推荐` 侧栏也有）。这里按
  // **可见叶子文本片段**逐条列出来，闭环侧做 Counter，频次掉一份就回滚。
  const fragments = [];
  const leafTextOf = (el) => {
    // 只取"自己直接含文本、且没有含文本的子元素"的叶子，父子不重复采。
    // `<svg>` 里的 `<text>` 是**图形**不是文案流：既不让父节点变成"混合内容"，
    // 也不该自己进片段表（否则 `Cj`/`his` 会顶掉 `Cangjie`/`HiS` 的频次）。
    let own = '';
    let childHasText = false;
    for (const node of el.childNodes) {
      if (node.nodeType === 3) own += node.textContent || '';
      else if (node.nodeType === 1 && node.tagName.toLowerCase() !== 'svg'
               && (node.textContent || '').trim()) childHasText = true;
    }
    if (!own.trim() || childHasText) return '';
    return own.replace(/\\s+/g, ' ').trim();
  };
  // 隐性丢字 1：单行混合内容（直接文本 + 内联富文本子节点）——发射端量到的"一行"
  // 只覆盖直接文本，前缀（`<b>安全提醒</b>`）会被当成多余片段丢掉。
  // 判据与编译器同源：直接文本那一行占了盒子 80% 以上宽，编译器就会相信它。
  const mixedRunRisk = [];
  // 隐性丢字 2：子元素纵向顶出 `overflow:hidden` 父级——父带被裁成 scrollHeight，
  // 子文本整体上移/下移出画（AtomGit 的 8 枚胶囊就是这么整排消失的）。
  const clippedText = [];
  // 单行容器行数表：`1 行 → 2 行` 是"首行被发射端吃掉"的前兆（Gmail 老毛病）
  const textLines = [];
  const normalizeFrag = (value) => {
    // 去掉首尾的非字母数字（emoji / 符号字形）：`📁生产管理` 与换成 svg 后的
    // `生产管理` 是同一份文案，不能算"丢了一份"。
    let out = String(value || '');
    out = out.replace(/^[^\\p{L}\\p{N}]+/u, '').replace(/[^\\p{L}\\p{N}]+$/u, '');
    return out.trim();
  };
  for (const el of document.querySelectorAll('body *')) {
    if (el.closest('svg')) continue;   // svg 内部的 <text> 是图形，不是文案流
    const rect = el.getBoundingClientRect();
    if (rect.width < 2 || rect.height < 2) continue;
    const lineCountOf = () => {
      const rangeL = document.createRange();
      rangeL.selectNodeContents(el);
      const tops = new Set(
        Array.from(rangeL.getClientRects())
          .filter((r) => r.width >= 2 && r.height >= 2)
          .map((r) => Math.round(r.top / 2) * 2),
      );
      return Math.max(1, tops.size);
    };
    const txt = normalizeFrag(leafTextOf(el));
    if (txt && Array.from(txt).some((ch) => /[\\p{L}\\p{N}]/u.test(ch))) {
      if (fragments.length < 4000) {
        fragments.push(txt.length > 80 ? txt.slice(0, 80) : txt);
      }
      if (textLines.length < 900) {
        // m=0：叶子节点。它自己折成几行，发射端能按自己的行框全画出来，不算丢字。
        textLines.push({t: txt.slice(0, 40), n: lineCountOf(), m: 0});
      }
    }
    // 1) 单行混合内容：直接文本行宽 / 盒宽 ≥ 0.8
    const ownNodes = Array.from(el.childNodes)
      .filter((n) => n.nodeType === 3 && (n.textContent || '').trim());
    const richChild = Array.from(el.children).some(
      (child) => (child.textContent || '').trim()
        && ['inline', 'inline-block'].includes(window.getComputedStyle(child).display),
    );
    if (ownNodes.length && richChild && textLines.length < 900) {
      // m=1：混合内容。发射端量到的"行"只覆盖直接文本，折行时前缀整段消失，
      // 所以这一类的 1 行→2 行才是真退化（v1.4 Gmail 的 `安全提醒`）。
      textLines.push({
        t: normalizeFrag(el.textContent).slice(0, 40) || (ownNodes[0].textContent || '').trim().slice(0, 40),
        n: lineCountOf(),
        m: 1,
      });
    }
    if (ownNodes.length && richChild && el.clientWidth > 0) {
      const rangeM = document.createRange();
      rangeM.setStart(ownNodes[0], 0);
      rangeM.setEnd(ownNodes[ownNodes.length - 1],
                    (ownNodes[ownNodes.length - 1].textContent || '').length);
      const rs = Array.from(rangeM.getClientRects()).filter((r) => r.width >= 2 && r.height >= 2);
      const tops = new Set(rs.map((r) => Math.round(r.top / 2) * 2));
      if (tops.size === 1 && rs.length) {
        const ownW = Math.max(...rs.map((r) => r.width));
        if (ownW >= el.clientWidth * 0.8 && mixedRunRisk.length < 12) {
          const sample = (el.textContent || '').replace(/\\s+/g, ' ').trim();
          mixedRunRisk.push({
            text: sample.length > 40 ? sample.slice(0, 40) : sample,
            box: [Math.round(rect.x), Math.round(rect.y),
                  Math.round(rect.width), Math.round(rect.height)],
            ratio: Math.round((ownW / Math.max(1, el.clientWidth)) * 100) / 100,
          });
        }
      }
    }
    // 2) 纵向裁切：自身是 clip 容器，内容比盒子高 → 记第一条可见子文本
    const stClip = window.getComputedStyle(el);
    const clipY = ['hidden', 'clip'].includes(stClip.overflowY)
      || ['hidden', 'clip'].includes(stClip.overflow);
    if (clipY && el.clientHeight >= 8 && el.scrollHeight > el.clientHeight + 4) {
      let sample = '';
      for (const child of el.querySelectorAll('*')) {
        const t = (child.textContent || '').replace(/\\s+/g, ' ').trim();
        if (t) { sample = t.slice(0, 40); break; }
      }
      if (clippedText.length < 12) {
        clippedText.push({
          text: sample,
          box: [Math.round(rect.x), Math.round(rect.y),
                Math.round(rect.width), Math.round(rect.height)],
          overflow: Math.round(el.scrollHeight - el.clientHeight),
        });
      }
    }
  }
  // 输入框里的字不在 `innerText` 里：`<input placeholder="桌布">` 在文案覆盖与导航
  // 核对里会被判成"丢字"（p5 紫栏搜索框实测：候选明明写了桌布，gate 仍报 nav-missing）。
  // 取 `value`，空则取 `placeholder`；密码框跳过。只进文案多重集，不进 media_texts
  // ——那不是"正文"，不该参与 media-overlap 的压字判定。
  const inputTexts = [];
  for (const el of document.querySelectorAll('input,textarea')) {
    const inputType = String(el.getAttribute('type') || '').toLowerCase();
    if (inputType === 'password') continue;
    const boxIn = el.getBoundingClientRect();
    if (boxIn.width < 8 || boxIn.height < 6) continue;
    const styleIn = window.getComputedStyle(el);
    if (el.hidden || styleIn.visibility === 'hidden' || styleIn.display === 'none') continue;
    const rawIn = String(el.value || '').trim()
      || String(el.getAttribute('placeholder') || '').trim();
    const txtIn = normalizeFrag(rawIn);
    if (!txtIn) continue;
    inputTexts.push(txtIn);
    if (fragments.length < 4000) {
      fragments.push(txtIn.length > 80 ? txtIn.slice(0, 80) : txtIn);
    }
    if (textLines.length < 900) {
      textLines.push({t: txtIn.slice(0, 40), n: 1, m: 0});
    }
  }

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
    // 导航完整性核对用：可见文本（innerText 已排除 display:none）。
    // 追加输入框的 value/placeholder —— `innerText` 不含表单值，p5 紫栏搜索框
    // 里的「桌布」因此被判成 nav-missing，属于纯口径缺陷。
    body_text: (
      (document.body.innerText || '') + (inputTexts.length ? ' ' + inputTexts.join(' ') : '')
    ).slice(0, 20000),
    label_overlaps: overlaps.slice(0, 5),
    sidebar_text_count: sidebarTexts,
    bottom_clipped: bottomClipped,
    bottom_clipped_samples: bottomSamples,
    // 同一素材被贴了多次的清单（count > 1）：闭环据此切图并让模型换成 inline svg
    asset_reuse: assetReuse.slice(0, 8),
    media_images: mediaImages.slice(0, 40),
    media_texts: mediaTexts.slice(0, 400),
    crop_images: cropImages.slice(0, 60),
    // 假图标候选（空壳小方框 / 纯色占位块 / 占位字形）：闭环拿原图逐块复核后再动手
    placeholder_icons: {count: placeholderItems.length, items: placeholderItems.slice(0, 60)},
    // 文本截断总量（px）：闭环用它守"文字不许被挤掉"
    text_clip_px: Math.round(textClipPx),
    text_clip_samples: textClipSamples,
    // 可见叶子文本片段（多重集口径）：同名副本掩盖丢字时，只能靠频次发现
    text_fragments: fragments.slice(0, 4000),
    // 单行容器行数：`1 → 2` 即"首行被吃掉"的前兆
    text_lines: textLines.slice(0, 900),
    // 两处"浏览器看得见、发射端看不见"的隐性丢字指纹
    mixed_run_risk: mixedRunRisk,
    clipped_text: clippedText,
  };
}"""


def render_html(
    html_path: Path, png_path: Path, width: int, height: int, sidebar_width: int = 0
) -> dict:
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
            structure = page.evaluate(
                STRUCTURE_JS,
                {"sidebar_width": int(sidebar_width or 0), "canvas_height": int(height)},
            ) or {}
        except Exception as exc:  # noqa: BLE001 - 度量失败不该让整轮渲染失败
            structure = {"error": f"{type(exc).__name__}: {exc}"}
        # 只截视口：页面溢出多少都按画布裁，和"用户看到的第一屏"一致。
        page.screenshot(
            path=str(png_path),
            clip={"x": 0, "y": 0, "width": int(width), "height": int(height)},
        )
        browser.close()
    return {"console_errors": errors[:5], "structure": structure}


def _normalise_text(text: str) -> str:
    """文案比对口径：全/半角、空格、常见标点差异都不是"漏字"。

    模型写 `¥1.16`、原图 OCR 是 `￥1.16`；写 `1017 新版`、原图是 `1017新版`——
    逐字比较会把这两类都算成漏字，覆盖率被格式噪声压低 10~17 个点（实测
    marketplace 0.857 vs 0.690 的差里有一大半是这个）。NFKC 负责货币符与
    全角字母数字，再去掉所有空白与标点差异。
    """
    value = unicodedata.normalize("NFKC", str(text or ""))
    value = value.translate(_PUNCT_MAP)
    return re.sub(r"\s+", "", value)


_PUNCT_MAP = str.maketrans(
    {
        "，": ",",
        "。": ".",
        "、": ",",
        "；": ";",
        "：": ":",
        "（": "(",
        "）": ")",
        "【": "[",
        "】": "]",
        "「": '"',
        "」": '"',
        "“": '"',
        "”": '"',
        "‘": "'",
        "’": "'",
        "—": "-",
        "–": "-",
        "－": "-",
        "／": "/",
        "　": " ",
        "・": "·",
    }
)

# 导航项判定：只认顶栏右侧与侧栏里的短文案，品牌字标（左侧大 logo 区）不参与，
# 否则模型把 logo 画成图就会被误判成"漏导航"。
NAV_MAX_CHARS = 8
#: 导航清单上限。12 → 16：ERP 这类"侧栏 8 项 + 底部 5 项 + 分组标题"的页面
#: 正好 16 条，卡在 12 会把底部 5 项漏出清单，`nav-missing` 也就永远看不见它们。
NAV_LABEL_MAX = 16


def sidebar_rows_pixel(image, canvas: tuple[int, int], macro: dict) -> int:
    """侧栏菜单行数的**像素兜底**（OCR 漏框/读错时用）。

    做法：侧栏区域取灰度 → 与中位底色差 >45 记为墨迹 → 行投影成"墨迹带" →
    只保留高度 8~64px 的带 → 按相邻带间距聚类，取最常见间距所在的那串。
    这样能自然排除侧栏顶部的搜索框提示语（间距不一致）与分隔线（太矮）。
    """
    import cv2
    import numpy as np

    height, width = image.shape[:2]
    sidebar_w = int((macro.get("sidebar") or {}).get("width") or 0)
    topbar_h = int((macro.get("topbar") or {}).get("height") or 0)
    if sidebar_w <= 16 or sidebar_w > width * 0.5:
        return 0
    zone = image[topbar_h:height, 0:sidebar_w]
    if zone.size == 0:
        return 0
    gray = cv2.cvtColor(zone, cv2.COLOR_RGB2GRAY)
    background = float(np.median(gray))
    ink = np.abs(gray.astype(np.int16) - int(background)) > 45
    row_ink = ink.sum(axis=1)
    threshold = max(3, int(sidebar_w * 0.04))
    active = row_ink >= threshold
    bands: list[tuple[int, int]] = []
    start = None
    for index, on in enumerate(active):
        if on and start is None:
            start = index
        elif not on and start is not None:
            bands.append((start, index))
            start = None
    if start is not None:
        bands.append((start, len(active)))

    merged: list[tuple[int, int]] = []
    for start, end in bands:
        if end - start < 4:
            continue
        if merged and start - merged[-1][1] <= 6:
            merged[-1] = (merged[-1][0], end)
        else:
            merged.append((start, end))
    centres = [(start + end) / 2.0 for start, end in merged if 8 <= end - start <= 64]
    if not centres:
        return 0
    if len(centres) < 3:
        return len(centres)
    gaps = [second - first for first, second in zip(centres, centres[1:])]
    buckets: dict[int, list[float]] = {}
    for gap in gaps:
        buckets.setdefault(int(round(gap / 8.0)) * 8, []).append(gap)
    best = max(buckets.values(), key=len)
    return min(12, len(best) + 1)


NAV_NOISE_PREFIXES = "广AaIiJjLl1|丨"


def _clean_nav_label(text: str) -> str:
    """去掉图标紧贴文字时被 OCR 粘进来的孤立噪点前缀。

    `广配方管理` → `配方管理`、`A报警管理` → `报警管理`。
    只在前缀是**单个孤立字符**、且去掉后仍是 ≥3 字的 CJK 词时才动。
    """
    value = str(text or "").strip()
    if len(value) >= 4:
        head, rest = value[0], value[1:]
        rest_cjk = sum(1 for ch in rest if "\u4e00" <= ch <= "\u9fff")
        if head in NAV_NOISE_PREFIXES and rest_cjk >= 3 and rest_cjk >= len(rest) - 1:
            return rest.strip()
    return value


def _nav_present(label: str, body: str) -> bool:
    """导航项是否出现在 DOM 文本里（容忍 OCR 粘上去的 1~2 个噪点前缀）。"""
    candidates = [label]
    if len(label) >= 4:
        candidates.extend([label[1:], label[2:]])
    return any(
        len(candidate) >= 2 and _normalise_text(candidate) in body
        for candidate in candidates
    )


def nav_expectations(pack: dict, texts: list[dict]) -> dict:
    """导航完整性核对清单（确定性，无模型）。

    两个来源互相印证：
    1. **文案清单**：`content_outline` 里 `header` / `sidebar` 区块的短文案
       （`｜` 拆开，2~8 字，纯拉丁超 6 字的多半是品牌字标，丢掉）。
    2. **侧栏行数**：按 OCR 框的 x 左沿聚类（同一列、间距规律），得到"应该有几行菜单"。
       这一条是为了接住 OCR 本身读错的情况——FluxWeaver 的 `PC端` 被 OCR 读成 `d`，
       文案清单里根本没有它，只能靠行数兜底。
    """
    width = float((pack.get("canvas") or {}).get("width") or 0)
    macro = pack.get("macro_layout") or {}
    topbar_h = float((macro.get("topbar") or {}).get("height") or 0)
    sidebar_w = float((macro.get("sidebar") or {}).get("width") or 0)

    labels: list[str] = []
    for section in pack.get("content_outline") or []:
        if str(section.get("role") or "") not in {"header", "sidebar"}:
            continue
        for line in section.get("items") or []:
            for part in str(line).split("｜"):
                text = part.strip()
                if not (2 <= len(text) <= NAV_MAX_CHARS):
                    continue
                if not any(ch.isalnum() for ch in text):
                    continue
                # 纯拉丁的长串是品牌字标（TETUORUTO），模型会画成图，不该算导航
                if not any("\u4e00" <= ch <= "\u9fff" for ch in text) and len(text) > 6:
                    continue
                text = _clean_nav_label(text)
                if len(text) < 2:
                    continue
                if text not in labels:
                    labels.append(text)

    sidebar_rows = 0
    if sidebar_w > 0:
        inside = []
        for item in texts:
            try:
                x, y, w, h = (float(v) for v in item["box"])
            except (KeyError, TypeError, ValueError):
                continue
            if y < topbar_h - 4 or x + w > sidebar_w + 8:
                continue
            text = str(item.get("text") or "").strip()
            if not text:
                continue
            inside.append((x, text))
        if inside:
            # x 左沿聚成一组（±10px），取成员最多的那组的行数
            groups: dict[int, list[str]] = {}
            for x, text in inside:
                key = int(round(x / 10.0))
                groups.setdefault(key, []).append(text)
            # 合并相邻桶，避免 49/50 被拆成两组
            merged: list[tuple[float, list[str]]] = []
            for key in sorted(groups):
                bucket = groups[key]
                centre = key * 10.0
                if merged and abs(centre - merged[-1][0]) <= 14:
                    merged[-1] = (merged[-1][0], merged[-1][1] + bucket)
                else:
                    merged.append((centre, list(bucket)))
            sidebar_rows = max(len(bucket) for _centre, bucket in merged)
    # 像素兜底与 OCR 取更稳值：**取较小值**当"至少要有几行"。
    # 多级侧栏里分组标题/子菜单会把 OCR 计数抬得很高（AtomGit 13 vs 实际渲染 25），
    # 用较小值当上界才不会误杀；FluxWeaver 的 OCR=4 / 像素=4 仍能抓住丢 `PC端`（4→3）。
    pixel_rows = int((pack.get("meta") or {}).get("sidebar_rows_pixel") or 0)
    if pixel_rows >= 2:
        sidebar_rows = min(sidebar_rows, pixel_rows) if sidebar_rows else pixel_rows
    return {
        "labels": labels[:NAV_LABEL_MAX],
        "sidebar_rows": int(sidebar_rows),
        "sidebar_rows_pixel": int(pixel_rows),
    }


#: `media_*` 的几何判据（全部按"框重叠比例 / 中心偏移 / 缩放比"定义，与页面无关）
MEDIA_REUSE_MAX = 1
MEDIA_OVERLAP_PAIR = 0.15      # 两张 media 互叠：占较小框面积
MEDIA_OVERLAP_TEXT = 0.20      # media 压文字：占 media 面积
MEDIA_DRIFT_CENTRE = 120       # 中心偏移 px
MEDIA_SCALE_MIN = 0.55
MEDIA_SCALE_MAX = 1.8
#: 图片原始宽高比 vs 渲染槽位宽高比的偏离倍数上限。横幅（2.4:1）被塞进
#: 正方形商品卡（1:1）是 2.4 倍——这种"拉伸填坑"在像素分上只掉一点，
#: 但视觉上是明显的假，必须单独记一条并扣分。
MEDIA_ASPECT_RATIO_MAX = 1.75


def _box_overlap_area(a: list[int], b: list[int]) -> float:
    left, top = max(a[0], b[0]), max(a[1], b[1])
    right = min(a[0] + a[2], b[0] + b[2])
    bottom = min(a[1] + a[3], b[1] + b[3])
    if right <= left or bottom <= top:
        return 0.0
    return float(right - left) * float(bottom - top)


def media_placement_issues(
    structure: dict,
    canvas: dict | None,
    media_targets: list[dict] | None,
) -> dict:
    """`assets/media_*` 的落位体检：重贴 / 互叠 / 压字 / 漂移 / 出界。

    全部拿"渲染框 vs 原图真值框"做确定性比较，不看页面语义：
    - `media-reuse`：同一张 `media_*.png` 可见 DOM 里出现 >1 次；
    - `media-overlap`：两张 media 互叠 >15%（较小框），或压住可见文本 >20%（media 面积）；
    - `media-drift`：中心偏移 >120px，或宽/高缩放比跑出 [0.55, 1.8]；
    - `media-overflow`：框越出画布。
    """
    images = [item for item in (structure.get("media_images") or []) if isinstance(item, dict)]
    texts = [item for item in (structure.get("media_texts") or []) if isinstance(item, dict)]
    targets = {
        str(item.get("path")): [int(v) for v in item.get("box") or []]
        for item in (media_targets or [])
        if isinstance(item, dict) and isinstance(item.get("box"), list)
    }
    width = int((canvas or {}).get("width") or 0)
    height = int((canvas or {}).get("height") or 0)

    issues: list[dict] = []
    seen: dict[str, int] = {}
    for item in images:
        box = item.get("box")
        if not (isinstance(box, list) and len(box) == 4):
            continue
        src = str(item.get("src") or "")
        seen[src] = seen.get(src, 0) + 1
        if width > 0 and height > 0:
            if box[0] < -2 or box[1] < -2 or box[0] + box[2] > width + 2 or box[1] + box[3] > height + 2:
                issues.append({"kind": "media-overflow", "src": src, "box": box[:4]})
        target = targets.get(src)
        if target and len(target) == 4:
            cx, cy = box[0] + box[2] / 2.0, box[1] + box[3] / 2.0
            tx, ty = target[0] + target[2] / 2.0, target[1] + target[3] / 2.0
            sx = box[2] / float(max(1, target[2]))
            sy = box[3] / float(max(1, target[3]))
            if (
                abs(cx - tx) > MEDIA_DRIFT_CENTRE
                or abs(cy - ty) > MEDIA_DRIFT_CENTRE
                or not (MEDIA_SCALE_MIN <= sx <= MEDIA_SCALE_MAX)
                or not (MEDIA_SCALE_MIN <= sy <= MEDIA_SCALE_MAX)
            ):
                issues.append(
                    {
                        "kind": "media-drift",
                        "src": src,
                        "box": box[:4],
                        "target": target[:4],
                    }
                )
            target_aspect = target[2] / float(max(1, target[3]))
            drawn_aspect = box[2] / float(max(1, box[3]))
            if target_aspect > 0 and drawn_aspect > 0:
                skew = max(drawn_aspect / target_aspect, target_aspect / drawn_aspect)
                if skew > MEDIA_ASPECT_RATIO_MAX:
                    issues.append(
                        {
                            "kind": "media-aspect",
                            "src": src,
                            "box": box[:4],
                            "target": target[:4],
                            "skew": round(float(skew), 2),
                        }
                    )
        for text in texts:
            tbox = text.get("box")
            if not (isinstance(tbox, list) and len(tbox) == 4):
                continue
            area = max(1.0, float(box[2] * box[3]))
            if _box_overlap_area(box, tbox) / area > MEDIA_OVERLAP_TEXT:
                issues.append(
                    {
                        "kind": "media-overlap",
                        "src": src,
                        "box": box[:4],
                        "text": str(text.get("t") or "")[:16],
                        "text_box": tbox[:4],
                    }
                )
                break
    for src, count in seen.items():
        if count > MEDIA_REUSE_MAX:
            issues.append({"kind": "media-reuse", "src": src, "count": count})
    for index, first in enumerate(images):
        a = first.get("box")
        if not (isinstance(a, list) and len(a) == 4):
            continue
        for second in images[index + 1 :]:
            b = second.get("box")
            if not (isinstance(b, list) and len(b) == 4):
                continue
            smaller = max(1.0, float(min(a[2] * a[3], b[2] * b[3])))
            if _box_overlap_area(a, b) / smaller > MEDIA_OVERLAP_PAIR:
                issues.append(
                    {
                        "kind": "media-overlap",
                        "src": str(first.get("src") or ""),
                        "other": str(second.get("src") or ""),
                        "box": a[:4],
                    }
                )

    kinds: dict[str, int] = {}
    for issue in issues:
        kinds[issue["kind"]] = kinds.get(issue["kind"], 0) + 1
    # 漏贴：包里给了真值框的 media，可见 DOM 里一张都找不到。
    # 这是 v1.9 实测最贵的缺陷——t3 medium 把手机样机整张漏了，像素分只掉 6 分，
    # 旧口径（只看已贴的）完全看不见。
    for src, target in targets.items():
        if src not in seen:
            issues.append({"kind": "media-missing", "src": src, "target": target[:4]})

    return {"count": len(issues), "kinds": kinds, "items": issues[:12]}


def _crop_targets(pack: dict) -> list[dict]:
    """pack 里除 `media_*` 以外的图像资产（整块切图 = 图标/插图/头像）。"""
    rows: list[dict] = []
    for asset in pack.get("assets") or []:
        if not isinstance(asset, dict):
            continue
        if str(asset.get("kind") or "") == "media":
            continue
        box = asset.get("box")
        if not (isinstance(box, list) and len(box) == 4):
            continue
        rows.append({"path": str(asset.get("path") or ""), "box": box, "kind": asset.get("kind")})
    return rows


def _band_index(value: float, bands: list[list[int]]) -> int:
    """y 落在第几条 `row_band`；带外取最近的一条，无带返回 -1。"""
    for index, band in enumerate(bands):
        if len(band) == 2 and band[0] <= value <= band[1]:
            return index
    if not bands:
        return -1
    return min(
        range(len(bands)),
        key=lambda i: min(abs(value - bands[i][0]), abs(value - bands[i][1])),
    )


def crop_placement_issues(
    structure: dict,
    canvas: dict | None,
    crop_targets: list[dict] | None,
    row_bands: list[list[int]] | None = None,
) -> dict:
    """`assets/crop_*` 的落位体检：漂移 / 缩放失真 / 跨行带。

    与 `media-drift` 同一套几何口径（中心偏移 / 缩放比 / 出界），只把阈值放宽到
    150px：crop 是"整块切下来的图标/插图"，几十像素的合法重排不该报警，但
    "右边缘滚动条跑到左栏""刮刮乐小人被塞进侧栏并缩到 0.38"必须抓得到。

    `row_bands` 是原图的 2D 行带；渲染中心与真值中心落在不同行带时单独记一条
    `band`，这是"跨区块串位"最直接的指纹（同一条带内的挪动只算微调）。

    **未引用**（声明了但渲染里一次都没出现）只写进 `unused`，由调用方当遥测
    下发，不进门禁、不扣分：`crop_10.png` 是否该用属于模型取舍，不是几何错误。
    """
    images = [
        item for item in (structure.get("crop_images") or []) if isinstance(item, dict)
    ]
    targets = {
        str(item.get("path")): [int(v) for v in item.get("box") or []]
        for item in (crop_targets or [])
        if isinstance(item, dict) and isinstance(item.get("box"), list)
    }
    bands = [
        [int(band[0]), int(band[1])]
        for band in (row_bands or [])
        if isinstance(band, (list, tuple)) and len(band) == 2
    ]
    width = int((canvas or {}).get("width") or 0)
    height = int((canvas or {}).get("height") or 0)

    issues: list[dict] = []
    seen: set[str] = set()
    for item in images:
        box = item.get("box")
        if not (isinstance(box, list) and len(box) == 4):
            continue
        src = str(item.get("src") or "")
        seen.add(src)
        target = targets.get(src)
        if not target or len(target) != 4:
            continue
        cx, cy = box[0] + box[2] / 2.0, box[1] + box[3] / 2.0
        tx, ty = target[0] + target[2] / 2.0, target[1] + target[3] / 2.0
        sx = box[2] / float(max(1, target[2]))
        sy = box[3] / float(max(1, target[3]))
        rules: list[str] = []
        if abs(cx - tx) > CROP_DRIFT_CENTRE or abs(cy - ty) > CROP_DRIFT_CENTRE:
            rules.append("drift")
        if not (MEDIA_SCALE_MIN <= sx <= MEDIA_SCALE_MAX) or not (
            MEDIA_SCALE_MIN <= sy <= MEDIA_SCALE_MAX
        ):
            rules.append("scale")
        band_now = _band_index(cy, bands)
        band_ref = _band_index(ty, bands)
        if band_now != band_ref != -1:
            rules.append("band")
        if width and height:
            if (
                box[0] < -2
                or box[1] < -2
                or box[0] + box[2] > width + 2
                or box[1] + box[3] > height + 2
            ):
                rules.append("overflow")
        if not rules:
            continue
        issues.append(
            {
                "kind": "crop-drift",
                "src": src,
                "box": box[:4],
                "target": target[:4],
                "d_center": [round(cx - tx, 1), round(cy - ty, 1)],
                "scale": [round(sx, 3), round(sy, 3)],
                "rules": rules,
            }
        )

    issues.sort(
        key=lambda row: -(
            abs(row["d_center"][0]) + abs(row["d_center"][1]) + 200 * len(row["rules"])
        )
    )
    unused = sorted(path for path in targets if path not in seen)
    kinds: dict[str, int] = {}
    for row in issues:
        kinds[row["kind"]] = kinds.get(row["kind"], 0) + 1
    return {
        "count": len(issues),
        "kinds": kinds,
        "items": issues[:24],
        "unused": unused[:24],
        "unused_count": len(unused),
        "checked": len(images),
    }


def gate_with_anchors(
    structure: dict,
    coverage: float,
    canvas: tuple[int, int],
    pack: dict,
    ocr_texts: list[dict],
    nav_expected: list[str] | None = None,
    profile=None,
) -> dict:
    """结构门禁 + 锚点几何差分的**唯一实现**（R1 候选与 Loop 产物共用）。

    v2.1 之前只有 R1 候选算 `anchors`，Loop 产物的 gate 里 `median_err_px=None`，
    于是 `layout-drift` 在 Loop 轮次从不触发——那不是"漂移修好了"，是"根本没量"。
    两处共用同一把尺子，顺带保证"Loop 起点"与"最终选优"不再各算各的。
    """
    width, height = int(canvas[0]), int(canvas[1])
    gate = structure_gate(
        structure,
        coverage,
        canvas={"width": width, "height": height},
        nav_expected=nav_expected
        if nav_expected is not None
        else nav_expectations(pack, ocr_texts),
        media_targets=(pack.get("meta") or {}).get("media_assets") or [],
        crop_targets=_crop_targets(pack),
        row_bands=[
            list(band.get("y_range") or [])
            for band in (pack.get("row_bands") or [])
            if isinstance(band, dict)
        ],
        profile=profile,
    )
    # 锚点几何差分：REF 的 OCR 锚点 ↔ NOW 的可见文本块（确定性匹配，零 Token）
    # 落在 logo/media/crop 框里的文本整体剔除：它们是图片像素，不是页面文本。
    anchors = _ruler.anchor_geometry_diff(
        ocr_texts,
        structure.get("media_texts") or [],
        (width, height),
        media_boxes=(pack.get("meta") or {}).get("image_asset_boxes") or [],
    )
    gate["anchors"] = anchors
    if anchors.get("offscreen_anchors") or _systematic_drift(anchors):
        if "layout-drift" not in gate["warnings"]:
            gate["warnings"].append("layout-drift")
    # v2.1：整页系统性漂移从"只记 warning"升格为**软门禁**——不进 HARD_REASONS
    # （陌生页全军覆没的风险太大），但要进软扣分与 Loop 的 ROI 队列，让
    # "整块往下掉 100px"能被选优与闭环看见，而不是只躺在告警里。
    if "layout-drift" in gate["warnings"]:
        if "layout-drift" not in gate["reasons"]:
            gate["reasons"].append("layout-drift")
        if "layout-drift" not in gate["soft_reasons"]:
            gate["soft_reasons"].append("layout-drift")
    return gate


def structure_gate(
    structure: dict,
    coverage: float,
    canvas: dict | None = None,
    nav_expected: list[str] | None = None,
    media_targets: list[dict] | None = None,
    crop_targets: list[dict] | None = None,
    row_bands: list[list[int]] | None = None,
    profile=None,
) -> dict:
    """结构门禁：覆盖率 + 绝对定位 + 导航完整性 + 文本/控件碰撞。

    `absolute_ratio > 0.15` 就是"绝对定位 div 海洋"的确定性指纹——v1 的 FluxWeaver
    稿子 DOM 里 152 个可见元素全部 absolute，下游判定互相遮挡后只剩 3 个容器，
    Axure 只出了 4 个控件。这个指标比看总分更早发现问题。

    本轮新增两条**零 token** 的硬信号：
    - `nav-missing`：顶栏/侧栏导航短文案必须在 DOM 文本里全量出现（拦 `PC端` 丢失）；
    - `label-overlap`：正文文字压在按钮/输入框上（拦 `以auto用户身份执行` 压按钮）。
      轻微交叠只记 warning，交叠过半且面积够大才升级成硬失败。
    """
    widgets = {str(k): int(v or 0) for k, v in (structure.get("widgets") or {}).items()}
    total_widgets = sum(widgets.values())
    ratio = float(structure.get("absolute_ratio") or 0.0)
    coverage = float(coverage)
    knobs = _gate_knobs(profile)
    reasons: list[str] = []
    warnings: list[str] = []
    if coverage < knobs.text_coverage_min:
        reasons.append("text-coverage")
    if ratio > knobs.absolute_ratio_max:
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
        # 内层 overflow:hidden 吞掉的整行：scrollHeight 看不出来，只能靠节点墨迹
        bottom_clipped = int(structure.get("bottom_clipped") or 0)
        if bottom_clipped:
            overflow["bottom_clipped"] = bottom_clipped
            overflow["samples"] = list(structure.get("bottom_clipped_samples") or [])[:5]
        if overflow:
            reasons.append("canvas-overflow")

    # 导航完整性：文案逐条核 + 侧栏行数兜底（OCR 读错时只能靠行数）
    nav = nav_expected or {}
    nav_list = list(nav.get("labels") or []) if isinstance(nav, dict) else list(nav)
    sidebar_rows = int(nav.get("sidebar_rows") or 0) if isinstance(nav, dict) else 0
    missing_nav: list[str] = []
    nav_count = {}
    if nav_list or sidebar_rows:
        body = _normalise_text(str(structure.get("body_text") or ""))
        missing_nav = [label for label in nav_list if not _nav_present(label, body)]
        sidebar_texts = int(structure.get("sidebar_text_count") or 0)
        if sidebar_rows:
            nav_count = {"expected": sidebar_rows, "actual": sidebar_texts}
        if missing_nav:
            reasons.append("nav-missing")
        elif sidebar_rows and sidebar_texts and sidebar_texts < sidebar_rows:
            # 文案清单可能被 OCR 读错（`PC端` → `d`），行数对不上同样算漏
            reasons.append("nav-missing")

    # 文本-控件碰撞
    overlaps = [item for item in (structure.get("label_overlaps") or []) if isinstance(item, dict)]
    severe = [
        item
        for item in overlaps
        if float(item.get("ratio") or 0) >= LABEL_OVERLAP_HARD_RATIO
        and int(item.get("inter") or 0) >= LABEL_OVERLAP_HARD_AREA
    ]
    if severe:
        reasons.append("label-overlap")
    elif overlaps:
        warnings.append("label-overlap")

    # 素材复用（同一 `assets/…` 被贴多次）：只记软告警——面积小、不致命，
    # 但闭环会把它当成 ROI 送进模型，让它换成语义正确的 inline svg。
    reuse = [
        item
        for item in (structure.get("asset_reuse") or [])
        if isinstance(item, dict) and int(item.get("count") or 0) > 1
    ]
    if reuse:
        warnings.append("asset-reuse")

    # 假图标候选（DOM 侧）：**只带数据、不记告警**。这些候选里混着原图本来就有的
    # 真复选框，必须先用原图逐块复核（`loop.filter_placeholder_icons`）才能定性，
    # 而门禁这一层拿不到原图。把它写进 warnings 会让 `--loop-rounds 0` 的 fast 档
    # 多出一条永远清不掉的软告警，破坏既有基线。
    placeholder_raw = structure.get("placeholder_icons") or {}
    if isinstance(placeholder_raw, dict):
        placeholder_items = placeholder_raw.get("items") or []
    elif isinstance(placeholder_raw, list):
        placeholder_items = placeholder_raw
    else:
        placeholder_items = []
    placeholder_icons = []
    for item in placeholder_items:
        if not isinstance(item, dict):
            continue
        box = item.get("box")
        if not (isinstance(box, list) and len(box) == 4):
            continue
        placeholder_icons.append(
            {
                "kind": str(item.get("kind") or "")[:16],
                "text": str(item.get("text") or "")[:4],
                "box": [int(v) for v in box],
                "style": str(item.get("style") or "")[:96],
            }
        )

    # 可见文本多重集 + 两处"浏览器看得见、发射端看不见"的隐性丢字指纹。
    # 同样**只带数据不记告警**：这些信号必须成对比较（best vs cand），单帧无法定性。
    text_fragments = [
        str(value)[:80]
        for value in (structure.get("text_fragments") or [])
        if str(value or "").strip()
    ][:4000]
    text_lines = []
    for item in structure.get("text_lines") or []:
        if not isinstance(item, dict):
            continue
        text = str(item.get("t") or "").strip()[:40]
        if not text:
            continue
        text_lines.append(
            {
                "t": text,
                "n": max(1, int(item.get("n") or 1)),
                "m": 1 if item.get("m") else 0,
            }
        )
    mixed_run_risk = []
    for item in structure.get("mixed_run_risk") or []:
        if not isinstance(item, dict):
            continue
        box = item.get("box")
        if not (isinstance(box, list) and len(box) == 4):
            continue
        mixed_run_risk.append(
            {
                "text": str(item.get("text") or "")[:40],
                "box": [int(v) for v in box],
                "ratio": float(item.get("ratio") or 0),
            }
        )
    clipped_text = []
    for item in structure.get("clipped_text") or []:
        if not isinstance(item, dict):
            continue
        box = item.get("box")
        if not (isinstance(box, list) and len(box) == 4):
            continue
        clipped_text.append(
            {
                "text": str(item.get("text") or "")[:40],
                "box": [int(v) for v in box],
                "overflow": int(item.get("overflow") or 0),
            }
        )

    media = media_placement_issues(structure, canvas, media_targets)
    if media["count"] and "media-placement" not in warnings:
        warnings.append("media-placement")
    # 切片错位：只做**软扣分 + 遥测**，不进 `reasons`。crop 的合法重排（列表里
    # 图标顺序变了、卡片间距变了）太多，当成门禁会大面积误杀。
    crop = crop_placement_issues(structure, canvas, crop_targets, row_bands)
    if crop["count"] and "crop-placement" not in warnings:
        warnings.append("crop-placement")
    # 资产全景：闭环的 `asset-content` 传感器要拿"渲染框 + 原图真值框"逐张比像素，
    # 光有"漂移了的那些"（issues）不够——内容错但位置对的图恰恰不会进 issues。
    asset_targets = {
        str(item.get("path") or ""): item.get("box")
        for item in (list(crop_targets or []) + list(media_targets or []))
        if isinstance(item, dict)
    }
    asset_boxes: list[dict] = []
    for source in ("crop_images", "media_images"):
        for item in structure.get(source) or []:
            if not isinstance(item, dict):
                continue
            src = str(item.get("src") or "")
            box = item.get("box")
            if not (src and isinstance(box, list) and len(box) == 4):
                continue
            row = {"src": src, "box": [int(v) for v in box]}
            target = asset_targets.get(src)
            if isinstance(target, list) and len(target) == 4:
                row["target"] = [int(v) for v in target]
            asset_boxes.append(row)

    hard_reasons = [reason for reason in reasons if reason in HARD_REASONS]
    soft_reasons = [reason for reason in reasons if reason in SOFT_REASONS]
    return {
        "ok": not reasons,
        "reasons": reasons,
        "hard_reasons": hard_reasons,
        "soft_reasons": soft_reasons,
        "warnings": warnings,
        "media_issues": media,
        "crop_issues": crop,
        "asset_boxes": asset_boxes,
        "absolute_ratio": round(ratio, 3),
        "absolute_elements": int(structure.get("absolute_elements") or 0),
        "visible_elements": int(structure.get("visible_elements") or 0),
        "text_coverage": round(coverage, 3),
        "semantic_widgets": {**widgets, "total": total_widgets},
        "flex_elements": int(structure.get("flex_elements") or 0),
        "grid_elements": int(structure.get("grid_elements") or 0),
        "table_rows": int(structure.get("table_rows") or 0),
        "canvas_overflow": overflow,
        "nav_expected": nav_list,
        "nav_missing": missing_nav,
        "nav_sidebar": nav_count,
        "label_overlaps": overlaps[:5],
        "text_clip": {
            "px": int(structure.get("text_clip_px") or 0),
            "samples": [
                item
                for item in (structure.get("text_clip_samples") or [])
                if isinstance(item, dict)
            ][:5],
        },
        "asset_reuse": [
            {
                "src": str(item.get("src") or ""),
                "count": int(item.get("count") or 0),
                "boxes": [
                    [int(v) for v in box]
                    for box in (item.get("boxes") or [])
                    if isinstance(box, list) and len(box) == 4
                ][:24],
            }
            for item in reuse
        ][:8],
        "placeholder_icons": placeholder_icons[:60],
        "text_fragments": text_fragments,
        "text_lines": text_lines[:900],
        "mixed_run_risk": mixed_run_risk[:12],
        "clipped_text": clipped_text[:12],
    }


def text_coverage(html: str, pack: dict) -> float:
    """HTML 里出现了多少条原始 OCR 文案（防"整页贴图"式作弊）。

    匹配口径：两边都先做 `_normalise_text`（NFKC + 去空白 + 标点归一），
    再整条包含判定。**不做模糊匹配**——`¥1.16` 与 `￥1.16`、`1017 新版` 与
    `1017新版` 视为同一条，但"两个字的差异"仍然算漏。
    """
    texts = _outline_texts(pack, exclude=set((pack.get("meta") or {}).get("media_baked_texts") or []))
    if not texts:
        return 1.0
    haystack = _normalise_text(html)
    hit = sum(1 for text in texts if _normalise_text(text) in haystack)
    return round(hit / float(len(texts)), 3)


def _texts_inside_boxes(texts: list[dict], boxes: list[list[int]]) -> list[str]:
    """返回整体落在 `boxes` 里的 OCR 文案（通用几何判定，不做任何页面特判）。

    判定用"框中心点 + 四角"：只要 OCR 框完全被某个图片资产框包住就算烘焙文字。
    只做包含关系，不做重叠比例，避免把跨在切片边界上的标题误排除。
    """
    if not boxes:
        return []
    kept: list[str] = []
    for item in texts or []:
        raw = str(item.get("text") or "").strip()
        if len(raw) < 2:
            continue
        try:
            x, y, w, h = (float(v) for v in (item.get("box") or [])[:4])
        except (TypeError, ValueError):
            continue
        for box in boxes:
            try:
                bx, by, bw, bh = (float(v) for v in box[:4])
            except (TypeError, ValueError):
                continue
            if x >= bx and y >= by and x + w <= bx + bw and y + h <= by + bh:
                kept.append(raw)
                break
    return kept


#: 纯符号型伪图标：形状本身不是汉字，出现即按图标处理。
_SYMBOL_ICON_GLYPHS = "■□▲△※▣◻◾▪●○◆◇★☆♦▶◀┼╋+＋·∙"
#: 汉字型伪图标：**必须**有图像证据（断缝/独立轮廓）才能剥离，否则会误杀
#: `山东省 / 口腔医院 / 十字路口 / 十分钟` 这类正常词。
_HANZI_ICON_GLYPHS = "口山十"
#: 兼容旧引用：两者合集。
_ICON_GLYPHS = _SYMBOL_ICON_GLYPHS + _HANZI_ICON_GLYPHS


def _script_of(ch: str) -> str:
    """单个字符的"脚本类"：CJK / 拉丁 / 数字 / 其它（标点、符号）。"""
    if not ch:
        return "other"
    code = ord(ch)
    if 0x3040 <= code <= 0x30FF or 0x4E00 <= code <= 0x9FFF or 0x3400 <= code <= 0x4DBF:
        return "cjk"
    if ch.isdigit():
        return "digit"
    if ("a" <= ch.lower() <= "z") or 0x00C0 <= code <= 0x024F:
        return "latin"
    return "other"


def _dominant_script(text: str) -> str:
    counts: dict[str, int] = {}
    for ch in text:
        script = _script_of(ch)
        if script in {"cjk", "latin", "digit"}:
            counts[script] = counts.get(script, 0) + 1
    if not counts:
        return "other"
    return max(counts.items(), key=lambda item: item[1])[0]


def _leading_blob(image, box: list[int]) -> dict | None:
    """文本框左侧"首簇"的形态证据（纯像素，零词表）。

    把框内像素按列投影切成墨迹簇，返回首簇与正文的几何/密度关系：
    - `separated`：首簇与第二簇之间有明显空白（图标与文字之间的固定间距）；
    - `dense`：首簇的墨迹填充率显著高于正文（实心图标 vs 笔画文字）。
    `血公共资源管理` 这类"图标被 OCR 读成随机汉字"就落在 separated/dense 上。
    """
    if image is None or not isinstance(box, (list, tuple)) or len(box) != 4:
        return None
    try:
        x, y, w, h = (int(v) for v in box)
    except (TypeError, ValueError):
        return None
    if w <= 6 or h <= 8:
        return None
    height, width = image.shape[:2]
    x0, y0 = max(0, x), max(0, y)
    x1, y1 = min(width, x + w), min(height, y + h)
    if x1 - x0 < 6 or y1 - y0 < 6:
        return None
    patch = image[y0:y1, x0:x1, :].astype("int16")
    median = np.median(patch.reshape(-1, 3), axis=0)
    ink_map = np.abs(patch - median).max(axis=2) > 28
    ink = ink_map.sum(axis=0)
    if ink.max() <= 0:
        return None
    filled = ink > max(1, int(ink.max() * 0.08))
    clusters: list[tuple[int, int]] = []
    start = None
    for index, value in enumerate(filled):
        if value and start is None:
            start = index
        elif not value and start is not None:
            clusters.append((start, index))
            start = None
    if start is not None:
        clusters.append((start, len(filled)))
    if len(clusters) < 2:
        return None
    first_x0, first_x1 = clusters[0]
    second_x0 = clusters[1][0]
    first_width = first_x1 - first_x0
    gap = max(0, second_x0 - first_x1)
    rows = np.where(ink[first_x0:first_x1] > 0)[0]
    first_height = int(rows.max() - rows.min() + 1) if rows.size else 0
    if first_width <= 0 or first_height <= 0:
        return None

    def fill_ratio(xa: int, xb: int) -> float:
        block = ink_map[:, xa:xb]
        return float(block.sum()) / max(1, block.size)

    body_end = min(len(filled), second_x0 + first_height * 3)
    return {
        "box_h": h,
        "first_width": first_width,
        "first_height": first_height,
        "gap": gap,
        "aspect": first_width / float(first_height),
        "fill_first": fill_ratio(first_x0, first_x1),
        "fill_body": fill_ratio(second_x0, body_end),
        "offset": first_x1 + gap,  # 正文真正的起点（相对框左缘）
    }


def _leading_icon_evidence(blob: dict | None) -> dict | None:
    """把首簇证据折成"这是图标槽位"的两个可判定条件。"""
    if not blob:
        return None
    separated = (
        blob["aspect"] <= 1.45
        and blob["gap"] >= max(2.5, blob["first_height"] * 0.30)
    )
    dense = (
        blob["first_width"] <= blob["box_h"] * 0.62
        and blob["fill_body"] > 0.02
        and blob["fill_first"] >= blob["fill_body"] * 1.6
        and blob["fill_first"] >= 0.34
    )
    if not (separated or dense):
        return None
    blob = dict(blob)
    blob["separated"] = separated
    blob["dense"] = dense
    return blob


def _trim_icon_box(box: list[int], blob: dict | None) -> list[int]:
    """图标槽位被算进文本框时，把左缘推到正文起点（保持右缘不变）。"""
    if not blob:
        return list(box)
    x, y, w, h = (int(v) for v in box)
    offset = int(blob.get("offset") or 0)
    if offset <= 0 or offset >= w - 2:
        return list(box)
    return [x + offset, y, w - offset, h]


def _fix_latin_spacing(text: str) -> str:
    """英文词被 OCR 吞掉空格时按驼峰边界补回来（无词表，纯形态规则）。

    只在"整串无空格、纯 ASCII 字母、长度 ≥ 10"时动手：`CorrelationScaleFactor`
    拆成 `Correlation Scale Factor`。短串（`Temu`、`VIP`、`OK`）一律不动。
    """
    if " " in text or len(text) < 10 or not text.isascii() or not text.isalpha():
        return text
    spaced = re.sub(r"(?<=[a-z])(?=[A-Z])", " ", text)
    spaced = re.sub(r"(?<=[A-Z])(?=[A-Z][a-z])", " ", spaced)
    # 只有一个驼峰边界的串是**品牌/专名**（`JavaScript`/`TypeScript`/`GitHub`/
    # `DeepSeek`/`MySQL`/`iPhone`），OCR 吞空格的粘连至少会跨两个词边界。
    # 少于两个边界一律不动——这是"保护合法驼峰"的通用形态判据，不是词表。
    if spaced.count(" ") < 2:
        return text
    return spaced


def _shrink_box_away_from_texts(box: list[int], text_boxes: list[list[int]]) -> list[int]:
    """位图裁框的边缘让开**外部独立文本框**（图片内部烘焙文字不动）。

    只在"文本框只被切到一部分"（交叠比例 < 55%）时才动：说明它是紧贴图片边缘的
    独立导航/正文，而不是图片里印的字。收缩方向取交叠最大的那条边，且单次收缩
    不超过该边长的 40%，避免把主体内容切没。
    """
    try:
        x, y, w, h = (int(v) for v in box[:4])
    except (TypeError, ValueError):
        return box
    if w <= 4 or h <= 4:
        return box
    for tx, ty, tw, th in text_boxes:
        ox = max(0, min(x + w, tx + tw) - max(x, tx))
        oy = max(0, min(y + h, ty + th) - max(y, ty))
        if ox <= 0 or oy <= 0:
            continue
        overlap = ox * oy
        text_area = max(1, tw * th)
        if overlap >= text_area * 0.55:
            continue  # 文案基本落在图里 → 是烘焙字，不能切
        # 右边界侵入：把 width 收到文本框左缘
        if tx >= x and tx < x + w:
            cut = (x + w) - tx
            if 2 <= cut <= w * 0.4:
                w -= cut
                continue
        if ty >= y and ty < y + h:
            cut = (y + h) - ty
            if 2 <= cut <= h * 0.4:
                h -= cut
                continue
    return [x, y, max(1, w), max(1, h)]


def _card_grids_from_assets(
    asset_boxes: list[list[int]] | None,
    canvas: tuple[int, int],
) -> list[dict]:
    """只用**图片资产框**识别等比卡片行（宁缺毋滥）。

    判定链条很窄，任何一环不满足就返回空：
    1. 同一水平行（y 桶 ±24px）里至少 3 个资产框；
    2. 尺寸相近（长边比值 ≤ 1.5）；
    3. 水平间距均匀（极差 ≤ 均值 20%）且不超过一个单元宽。
    这样导航图标、工具栏按钮、右栏菜单这些"文字框"不会再把网格认错——
    它们根本不在 `image_asset_boxes` 里；而真实商品卡/奖品卡的图片区会被认出来。
    """
    if not asset_boxes or len(asset_boxes) < 3:
        return []
    width, height = canvas
    candidates: list[list[int]] = []
    for box in asset_boxes:
        try:
            x, y, w, h = (int(v) for v in box[:4])
        except (TypeError, ValueError):
            continue
        if w <= 0 or h <= 0:
            continue
        # 满幅/整页大图不参与卡片网格；过小的图标（工具栏/状态栏）也不参与——
        # 卡片是有面积的图区，不是 24~40px 的小图标。
        if w > width * 0.5 or h > height * 0.6:
            continue
        if w < max(60, width * 0.04) or h < max(60, height * 0.04):
            continue
        candidates.append([x, y, w, h])
    # 同一排卡片的图片顶边会有 0~40px 落差（不同高宽比 + 图片内边距），
    # 按"与组内最小 y 相差 ≤ 48px"聚成一行，而不是固定分桶——固定桶会把
    # 同一排商品卡拆到两行，导致 cols 永远 <3。
    candidates.sort(key=lambda it: (it[1], it[0]))
    rows: dict[int, list[list[int]]] = {}
    for item in candidates:
        for key in rows:
            if item[1] - key <= 48:
                rows[key].append(item)
                break
        else:
            rows[item[1]] = [item]

    grids: list[dict] = []
    for _bucket, items in sorted(rows.items()):
        if len(items) < 3:
            continue
        widths = [it[2] for it in items]
        heights = [it[3] for it in items]
        if max(widths) / max(1, min(widths)) > 1.5:
            continue
        if max(heights) / max(1, min(heights)) > 1.5:
            continue
        items.sort()
        gaps = [items[i + 1][0] - (items[i][0] + items[i][2]) for i in range(len(items) - 1)]
        mean_gap = sum(gaps) / len(gaps)
        cell_w = int(round(sum(widths) / len(widths)))
        cell_h = int(round(sum(heights) / len(heights)))
        if cell_w <= 0:
            continue
        # 卡片之间要么紧贴（gap≈0，图片框含内边距），要么是均匀的小间距；
        # 判据只要求"每个间隙都不超过 0.35 个单元宽"——散落的大图不会被连成一排。
        if any(gap < -8 or gap > cell_w * 0.35 for gap in gaps):
            continue
        if mean_gap < 0:
            continue
        grids.append(
            {
                "y": int(min(it[1] for it in items)),
                "cols": len(items),
                "gap": int(round(mean_gap)),
                "cell_width": cell_w,
                "image_aspect": round(cell_w / float(cell_h), 3) if cell_h else None,
            }
        )
        if len(grids) >= 3:
            break
    return grids


def _layout_metrics(
    texts: list[dict], image, canvas: tuple[int, int], asset_boxes: list[list[int]] | None = None
) -> dict[str, Any]:
    """跨版型确定性几何量尺：区带 / 公共边距 / 多栏占比 / 等比卡片行。

    全部基于文本框与像素底色，零模型、零页面特判：
    - `bands`：按文本行的纵向空隙切"水平区带"，取每带占多数的底色；
    - `content_inset_x`：正文区最常用的左内边距（众数，抗个别满幅元素干扰）；
    - `columns`：对文本框做水平投影，按空隙切列，输出各列宽度占比；
    - `card_grids`：同一水平带上等宽且等距的框 → 列数、间距、图片宽高比。
    """
    width, height = canvas
    if not texts or width <= 0 or height <= 0:
        return {}
    boxes = [
        (int(t["box"][0]), int(t["box"][1]), int(t["box"][2]), int(t["box"][3]))
        for t in texts
        if isinstance(t.get("box"), (list, tuple)) and len(t["box"]) == 4 and t["box"][2] > 0
    ]
    if not boxes:
        return {}
    rows = sorted({(y, y + h) for _x, y, _w, h in boxes})
    # 行合并：纵向间距小于 8px 的算同一行
    merged: list[list[int]] = []
    for y0, y1 in rows:
        if merged and y0 - merged[-1][1] <= 8:
            merged[-1][1] = max(merged[-1][1], y1)
        else:
            merged.append([y0, y1])
    bands: list[dict] = []
    prev_bottom = 0
    for y0, y1 in merged:
        if y0 - prev_bottom >= 24 and bands:
            pass
        prev_bottom = y1
    # 区带按"上下留白"切：只保留纵向连续块，输出 y/height/底色
    for index, (y0, y1) in enumerate(merged):
        strip = image[max(0, y0) : min(height, max(y0 + 1, y1)), :, :]
        if strip.size:
            pixels = strip.reshape(-1, 3)
            # 取出现最多的颜色（先量化到 16 级，避免渐变色被拆散）
            quant = (pixels // 16).astype("int32")
            keys = quant[:, 0] * 256 + quant[:, 1] * 16 + quant[:, 2]
            values, counts = np.unique(keys, return_counts=True)
            best = int(values[int(np.argmax(counts))])
            rgb = (
                ((best // 256) % 16) * 16 + 8,
                ((best // 16) % 16) * 16 + 8,
                (best % 16) * 16 + 8,
            )
            bg = "#%02x%02x%02x" % rgb
        else:
            bg = None
        bands.append({"y0": int(y0), "y1": int(y1), "height": int(y1 - y0), "bg_color": bg})
        if index >= 11:
            break

    # 只统计正文起点可能出现的区域（左侧 35%），否则右侧栏/浮层会把众数带跑。
    margins = sorted(x for x, _y, _w, _h in boxes if width * 0.02 < x < width * 0.35)
    inset = 0
    if margins:
        counts = {}
        for value in margins:
            counts[value] = counts.get(value, 0) + 1
        inset = int(max(counts.items(), key=lambda kv: (kv[1], -kv[0]))[0])

    # 多栏：把所有框投影到 x 轴，找宽于 40px 的空隙
    intervals = sorted((x, x + w) for x, _y, w, _h in boxes)
    columns: list[dict] = []
    cur_start, cur_end = intervals[0]
    for start, end in intervals[1:]:
        if start - cur_end > 40:
            columns.append({"x0": cur_start, "x1": cur_end})
            cur_start, cur_end = start, end
        else:
            cur_end = max(cur_end, end)
    columns.append({"x0": cur_start, "x1": cur_end})
    total = sum(c["x1"] - c["x0"] for c in columns) or 1
    for col in columns:
        col["width_pct"] = round((col["x1"] - col["x0"]) * 100.0 / total, 1)

    # 等比卡片行：**只看图片资产框**（文字框会把导航/工具栏误认成卡片流）。
    grids = _card_grids_from_assets(asset_boxes, (width, height))

    return {
        "canvas": {"width": int(width), "height": int(height)},
        "content_inset_x": inset,
        "bands": bands,
        "columns": columns,
        "card_grids": grids,
    }


def _fix_word_gaps(text: str, box, image) -> str:
    """中英/中数混排被 OCR 吞掉词间空格时，按**像素投影**补回单个空格。

    只在"两段脚本不同 + 原图那个位置确实有一条空白列"时动手：
    - 左 CJK、右拉丁/数字，或反过来；
    - 该边界的空隙 ≥ max(2px, 0.22 × 行高)。
    合法驼峰（`JavaScript`）与 URL/版本号内部不跨脚本，天然不会被碰；
    纯拉丁驼峰仍交给 `_fix_latin_spacing`（它按大小写边界拆）。
    """
    if image is None or not isinstance(box, (list, tuple)) or len(box) != 4:
        return text
    if len(text) < 3 or " " in text or not text.isprintable():
        return text
    scripts = [_script_of(ch) for ch in text]
    boundaries = [
        index
        for index in range(1, len(text))
        if {scripts[index - 1], scripts[index]} == {"cjk", "latin"}
    ]
    if not boundaries:
        return text
    try:
        x, y, w, h = (int(v) for v in box)
    except (TypeError, ValueError):
        return text
    height, width = image.shape[:2]
    x0, y0 = max(0, x), max(0, y)
    x1, y1 = min(width, x + w), min(height, y + h)
    if x1 - x0 < 8 or y1 - y0 < 6:
        return text
    patch = image[y0:y1, x0:x1, :].astype("int16")
    median = np.median(patch.reshape(-1, 3), axis=0)
    ink = (np.abs(patch - median).max(axis=2) > 28).sum(axis=0)
    advance = (x1 - x0) / float(len(text))
    cut = max(2, int(round(advance * 0.35)))
    out = text
    inserted = 0
    for boundary in boundaries:
        centre = int(round(boundary * advance))
        lo = max(0, centre - cut)
        hi = min(len(ink), centre + cut + 1)
        if hi - lo < 2:
            continue
        window = ink[lo:hi]
        if int(window.min()) > 0:
            continue  # 这一列还有墨迹 → 两段是连着的，不能插空格
        blank = int((window == 0).sum())
        if blank < max(2, int(round(h * 0.16))):
            continue
        position = boundary + inserted
        out = out[:position] + " " + out[position:]
        inserted += 1
    return out


def _clean_ocr_labels(texts: list[dict], image=None) -> tuple[list[dict], int, int]:
    """剥离 OCR 吞进标签的"伪图标"前缀/中缀，并修词间空格（零词表）。

    v2.8.0 起**不再依赖固定汉字表**（旧实现只认 `口山十`，于是侧栏图标被读成
    `血 / 品 / 8 / 亡` 时全部漏网）。判定链全部来自像素与跨行结构：

    1. **像素证据**（`_leading_icon_evidence`）：首簇近似方形、与正文之间有
       ≥0.30×首簇高的空白（图标槽位），或首簇填充率 ≥1.6×正文（实心图标）；
    2. 再满足下列任一"它确实不是正文首字"的旁证：
       a. 首字是纯符号（■/□/▲/※…，沿用旧行为）；
       b. 首字与正文**脚本不同**（`8往来对象`：数字 vs 汉字）；
       c. 首字在**同一列多行**里重复当前缀（≥3 行，列表对齐；
          `品物理建模/品资源管理/品人员管理…`）——真实菜单项不会同列同首字；
       d. 去掉首字后的尾串在别处**独立出现**（`亡删除` 的 `删除`）。
    3. 剩余长度 ≥2 才动手；`山东省/口腔/十分/门口/血压` 这类两字词长度不足，
       且词内没有断缝，双重排除。
    4. 图标只是被 OCR 漏读（文本已是干净的 `公共资源管理`）时**不剥字**，但会标
       `leading_icon` 并把框左缘推到正文起点——图标不该算进文字盒。
    """
    items = list(texts or [])
    boxes = [list(item.get("box") or []) for item in items]
    blobs: dict[int, dict | None] = {}
    for index, item in enumerate(items):
        raw = str(item.get("text") or "").strip()
        if image is None or len(raw) < 3:
            continue
        blobs[index] = _leading_icon_evidence(_leading_blob(image, boxes[index]))
    # 同列同首字的前缀重复（列按 x0 每 8px 归并）
    column_prefix: dict[tuple[str, int], int] = {}
    for index, item in enumerate(items):
        raw = str(item.get("text") or "").strip()
        if len(raw) < 3 or not boxes[index]:
            continue
        key = (raw[0], int(round(boxes[index][0] / 8.0)))
        column_prefix[key] = column_prefix.get(key, 0) + 1
    # 同列文本长度（按 x0 每 8px 归并）：列内菜单项长度高度一致，
    # 多出一个字的那行就是"图标被读成汉字"（`品品质基础资料` 对 `生产基础资料`）。
    column_lengths: dict[int, list[int]] = {}
    for index, item in enumerate(items):
        raw = str(item.get("text") or "").strip()
        if len(raw) < 3 or not boxes[index]:
            continue
        column_lengths.setdefault(
            int(round(boxes[index][0] / 8.0)), []
        ).append(len(raw))
    # 全文语料：判断"尾串在别处独立出现"
    corpus = {
        _normalise_text(str(item.get("text") or "").strip())
        for item in items
        if len(str(item.get("text") or "").strip()) >= 2
    }
    stripped = 0
    spaced = 0
    out: list[dict] = []
    for index, item in enumerate(items):
        raw = str(item.get("text") or "").strip()
        box = boxes[index]
        fixed = _fix_latin_spacing(raw)
        spaced_text = fixed  # A3 的像素补空格暂不启用（见待办：需更强证据）
        if spaced_text != fixed:
            spaced += 1
        entry = dict(item)
        entry["text"] = spaced_text
        blob = blobs.get(index)
        head = spaced_text[0] if len(spaced_text) >= 3 else ""
        tail = spaced_text[1:]
        # 同符号连续（`★★★★★`）才是"不是图标+文字"；`品品…` 是图标又读成同一个字。
        repeat_prefix = (
            head in _SYMBOL_ICON_GLYPHS and bool(tail) and tail[0] == head
        )
        strip = False
        # 纯符号前缀不依赖图像证据（旧行为，图像缺失的老产物也照样剥）
        if head and head in _SYMBOL_ICON_GLYPHS and len(tail) >= 1 and not repeat_prefix:
            strip = True
        elif blob and head and len(tail) >= 2 and not repeat_prefix:
            column = int(round((box[0] if box else 0) / 8.0))
            # **唯一**可自动剥汉字前缀的旁证：同一列 ≥3 行都以同一个字开头
            # （`品物理建模/品资源管理/品人员管理…`）——真实菜单项不会这样。
            # 脚本切换、尾串见别处、同列更长这三条都在八页对照里误杀过
            # （`Santa Tracker`→`anta`、`K线图`→`线图`、`5款可选`→`款可选`、
            # `谷时￥0.0116`→`时￥`），一律不用。
            repeated = column_prefix.get((head, column), 0) >= 3
            strip = (
                head in _HANZI_ICON_GLYPHS
                or repeated
            )
        if strip:
            entry["text"] = tail
            entry["leading_icon"] = True
            entry["prefix_stripped"] = True
            entry["box"] = _trim_icon_box(box, blob)
            stripped += 1
        elif blob and (blob.get("separated") or head in _SYMBOL_ICON_GLYPHS):
            # 只有"图标被读成符号"才标；其余（`公共资源管理` 这类文本干净、
            # 仅框多算了图标）不改几何：裁框右移会把正文盒整体推走、拉低覆盖率。
            entry["leading_icon"] = True
        out.append(entry)
    # 清洗后可能与原有独立标签重复（`口删除` → `删除`）：按文本去重。
    seen: set[str] = set()
    deduped: list[dict] = []
    for entry in out:
        key = _normalise_text(str(entry.get("text") or ""))
        if key in seen:
            continue
        seen.add(key)
        deduped.append(entry)
    return deduped, stripped, spaced


def _table_column_profile(
    texts: list[dict], table: dict, members: list[dict]
) -> dict[str, Any]:
    """表头/正文 OCR 框 → 每列宽度占比与对齐（纯几何，零模型）。

    做法：取表头文案在 OCR 里的真实框，按 x 升序排；列边界 = 相邻表头 x 中点，
    首列左边界取表头框左沿、末列右边界取表头框右沿。这样即使表格没有线框，
    也能得到一组**加起来正好 100%** 的列宽。
    """
    columns = [str(name) for name in (table.get("columns") or [])]
    if len(columns) < 2:
        return {}
    by_text = {}
    for item in texts or []:
        raw = str(item.get("text") or "").strip()
        if raw and raw not in by_text:
            by_text[raw] = [int(v) for v in (item.get("box") or [])[:4]]
    picked: list[tuple[float, float, float, str]] = []  # (x0, x1, center, name)
    for name in columns:
        box = by_text.get(name)
        if not box or len(box) != 4:
            continue
        x, _y, w, _h = box
        picked.append((float(x), float(x + w), float(x) + w / 2.0, name))
    if len(picked) < 2:
        return {}
    picked.sort(key=lambda row: row[0])
    # 列边界：相邻两列交界取两个表头中线的中点
    boundaries = [picked[0][0]]
    for left, right in zip(picked, picked[1:]):
        boundaries.append((left[2] + right[2]) / 2.0)
    boundaries.append(picked[-1][1])
    widths = [max(0.0, boundaries[i + 1] - boundaries[i]) for i in range(len(picked))]
    total = sum(widths) or 1.0
    pct = [round(width * 100.0 / total, 1) for width in widths]
    # 对齐：表头文字中心与列中心偏差 < 12% 列宽 → center，否则 left
    align_h: list[str] = []
    for index, (_x0, _x1, center, _name) in enumerate(picked):
        column_center = (boundaries[index] + boundaries[index + 1]) / 2.0
        span = max(1.0, boundaries[index + 1] - boundaries[index])
        align_h.append("center" if abs(center - column_center) <= span * 0.12 else "left")
    return {
        "col_count": len(picked),
        "col_widths_pct": pct,
        "header_align": align_h,
        "columns": [row[3] for row in picked],
    }


def _outline_texts(pack: dict, exclude: set[str] | None = None) -> list[str]:
    """把 `content_outline` 还原成原始文案列表（去重前先去空白、丢掉单字符噪声）。

    `exclude` 是"已经烘焙进位图切片"的文案（见 `meta.media_baked_texts`）：
    它们本来就该由 `<img>` 承担，算进 HTML 覆盖率分母只会永远扣分。
    """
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
            items = card.get("items") if isinstance(card, dict) else card
            for item in items or []:
                raw.extend(part.strip() for part in str(item).split("｜"))
    texts = [text for text in raw if len(text.strip()) >= 2]
    if exclude:
        normalized = {_normalise_text(item) for item in exclude}
        texts = [text for text in texts if _normalise_text(text) not in normalized]
    return texts


def _generate_and_score(
    messages,
    out_dir: Path,
    index: int,
    width: int,
    height: int,
    cfg,
    *,
    label: str,
    background: str = "",
    route: dict | None = None,
    profile=None,
) -> dict:
    """一次 VLM 生成 + 渲染 + 打分 + 结构门禁（Round 1/2 共用）。

    截断 / 失控的 attempt **不进 Playwright**：页面必然是残的，渲染+截图+打分只是
    白烧 20~40s，还可能把"看起来很完整"的残页送进择优。
    """
    started = time.time()
    raw, usage, call_info = call_vision(messages, cfg, route=route)
    vlm_seconds = time.time() - started
    finish = str(call_info.get("finish_reason") or "")
    if finish == "length":
        print(
            "[warn] finish_reason=length：输出被 max_tokens=%s 截断，本轮判无效（跳过渲染）"
            % call_info.get("max_tokens")
        )
    elif call_info.get("aborted_runaway"):
        print(
            "[warn] 正文超过 %d 字符，已掐断流（aborted_runaway），本轮判无效（跳过渲染）"
            % RUNAWAY_CHARS
        )
    if finish == "length" or call_info.get("aborted_runaway"):
        reason = "aborted-runaway" if call_info.get("aborted_runaway") else "output-truncated"
        return {
            "round": index,
            "html": None,
            "browser_png": None,
            "vlm_seconds": round(vlm_seconds, 2),
            "total_seconds": round(time.time() - started, 2),
            "html_chars": len(raw or ""),
            "tokens": usage,
            "finish_reason": finish,
            "call": call_info,
            "console_errors": [],
            "metrics": {},
            "text_coverage": 0.0,
            "structure": {},
            "gate": {
                "ok": False,
                "reasons": [reason],
                "warnings": [],
                "absolute_ratio": 0.0,
                "absolute_elements": 0,
                "visible_elements": 0,
                "text_coverage": 0.0,
                "semantic_widgets": {"total": 0},
                "canvas_overflow": {},
                "nav_expected": [],
                "nav_missing": [],
                "nav_sidebar": {},
                "label_overlaps": [],
            },
            "usable": False,
            "skipped_render": True,
            "css_unit_fixes": 0,
            "accepted": False,
        }
    html, unit_fixes = repair_css_units(extract_html(raw))
    html = normalise_html(html, width, height, background)
    html_path = out_dir / f"{label}.html"
    html_path.write_text(html, encoding="utf-8")
    render_png = out_dir / f"{label}_browser.png"
    pack = _pack_for(out_dir)
    sidebar_width = int((pack.get("macro_layout") or {}).get("sidebar", {}).get("width") or 0)
    info = render_html(html_path, render_png, width, height, sidebar_width=sidebar_width)
    metrics = score_pair(ref_path_for(out_dir), render_png)
    coverage = text_coverage(html, pack)
    structure = info.get("structure") or {}
    gate = gate_with_anchors(
        structure,
        coverage,
        (width, height),
        pack,
        _ocr_texts_for(out_dir),
        profile=profile,
    )
    return {
        "round": index,
        "html": str(html_path),
        "browser_png": str(render_png),
        "vlm_seconds": round(vlm_seconds, 2),
        "total_seconds": round(time.time() - started, 2),
        "html_chars": len(html),
        "tokens": usage,
        "finish_reason": finish,
        "call": call_info,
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

    ref = imread_unicode(ref_path)
    new = imread_unicode(render_path)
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

    left = imread_unicode(ref_path)
    right = imread_unicode(other_path)
    if right.shape[:2] != left.shape[:2]:
        right = cv2.resize(right, (left.shape[1], left.shape[0]))
    canvas = np.concatenate(
        [left, np.full((left.shape[0], 8, 3), 255, np.uint8), right], axis=1
    )
    imwrite_unicode(out_path, canvas)
    return out_path


def _misalignment_hints(ref_path: Path, render_path: Path, limit: int = 4) -> list[str]:
    """给 Round 2 的结构化线索：把差异最大的 40×40 块换算成百分比坐标。"""
    import cv2
    import numpy as np

    ref = imread_unicode(ref_path)
    new = imread_unicode(render_path)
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



def _systematic_drift(anchors: dict, *, min_count: int = 3, min_px: int = 25) -> bool:
    """同一方向 ≥3 条锚点偏移 >25px 才算"成片漂移"（单条长文本不算）。"""
    worst = anchors.get("worst") or []
    for sign_axis in (0, 1):
        for sign in (1, -1):
            hits = 0
            for item in worst:
                value = item.get("dx") if sign_axis == 0 else item.get("dy")
                if value is not None and value * sign > min_px:
                    hits += 1
            if hits >= min_count:
                return True
    return False


def _ocr_texts_for(out_dir: Path) -> list[dict]:
    """导航清单要按坐标挑，只能读 `ocr_truth.json`（这份**永不进 pack**）。"""
    path = out_dir / "ocr_truth.json"
    if not path.is_file():
        return []
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return []


def ref_path_for(out_dir: Path) -> Path:
    """从 run 目录里的 pack 反查原图路径（_generate_and_score 只需要打分用）。"""
    pack_path = out_dir / "grounding_pack.json"
    pack = json.loads(pack_path.read_text(encoding="utf-8"))
    return Path(pack["image"])


#: 弃用真实切片（`crop_*.png`）改用纯色块的扣分：每条 1.2 分、封顶 6 分。
#: 依据：t3 flagship 弃了 8 张 crop 全画实心方块，像素分仍有 84.46——不扣分它会一直赢。
ICON_REUSE_PENALTY = 1.2
ICON_REUSE_PENALTY_CAP = 6.0


def _icon_reuse(entry: dict, assets: list[dict]) -> tuple[int, int]:
    """(用到的图标切片数, 提供的图标切片数)。只读一次 HTML，纯统计。"""
    names = [
        str(item.get("path") or "")
        for item in assets
        if str(item.get("kind") or "") in ("icon", "illustration")
        and item.get("path")
        # 细长条（分隔线、色带、16px 高的装饰条）不算图标：t2 里那条 428×16
        # 会把"没用它"的稿子白扣 6 分，反而选到低分稿。
        and int(item.get("width") or 0) >= 40
        and int(item.get("height") or 0) >= 40
    ]
    if not names:
        return (0, 0)
    html = str(entry.get("html_text") or "")
    if not html:
        path = Path(str(entry.get("html") or ""))
        if path.is_file():
            html = path.read_text(encoding="utf-8")
    used = sum(1 for name in names if Path(name).name in html)
    return (used, len(names))


def _layout_drift_penalty(median_err_px: float, flagged: bool, knobs=None) -> float:
    """`layout-drift` 的扣分：从 `LAYOUT_DRIFT_MEDIAN_PX` 到 `LAYOUT_DRIFT_FULL_PX`
    线性递增，封顶 `LAYOUT_DRIFT_PENALTY_MAX`。

    固定 −2.5 的问题是"同批四稿全触发"时等于大家一起减 2.5，排序毫无区分度：
    p5 实测 16/16 候选触发、median_err 71~225px，却被拉平成同一个分。
    渐进之后 225px 的稿要比 71px 的多扣 1.7 分，才配得上"骨架错得更狠"。
    判据触发但中位误差没到阈值（成片同向 >25px 那条）时，仍按起步价扣。
    """
    knobs = knobs or _gate_knobs(None)
    start = float(knobs.layout_drift_median_px)
    if median_err_px <= start and not flagged:
        return 0.0
    span = max(1.0, float(knobs.layout_drift_full_px) - start)
    ratio = min(1.0, max(0.0, (median_err_px - start) / span))
    base = float(knobs.layout_drift_penalty)
    return round(base + (float(knobs.layout_drift_penalty_max) - base) * ratio, 3)


def _pick_best(
    entries: list[dict], assets: list[dict] | None = None, *, profile=None
) -> tuple[dict, bool]:
    """硬失败一票否决；软失败只扣分，不再无条件压倒分数更高的候选。

    旧策略是"只要有稿子过门禁，就只在过门禁的里面挑"。OOD 实测这条会主动降分：
    AtomGit 的 r1a1/r1a2 只是轻微超框（85.11 / 85.67），却因为 r1a3 干干净净
    （85.10）而被整体排除，最后选了最低分。
    """
    knobs = _gate_knobs(profile)

    def hard(entry: dict) -> list[str]:
        gate = entry.get("gate") or {}
        return list(gate.get("hard_reasons") or [])

    def soft_count(entry: dict) -> int:
        gate = entry.get("gate") or {}
        return len(gate.get("soft_reasons") or [])

    clean = [entry for entry in entries if not hard(entry)]
    pool = clean or entries

    def within15(entry: dict) -> float:
        try:
            return float((entry.get("metrics") or {}).get("within15") or 0.0)
        except (TypeError, ValueError):
            return 0.0

    best15 = max((within15(entry) for entry in pool), default=0.0)

    def _anchors(entry: dict) -> dict:
        return (entry.get("gate") or {}).get("anchors") or {}

    best_icons = max((_icon_reuse(e, assets or [])[0] for e in pool), default=0)

    best_rate = max((float(_anchors(e).get("anchor_match_rate") or 0) for e in pool), default=0.0)
    best_med = min(
        (float(_anchors(e).get("median_err_px") or 0) for e in pool if _anchors(e)),
        default=0.0,
    )

    def composite(entry: dict) -> float:
        """与闭环同一把尺子：`0.6*w30 + 0.4*w15`。

        只看 `within30` 时，一稿可以把大片区域涂成近似色把 w30 抬上去、同时把
        字形/细节全毁掉：`smoke_refine` 里就出现过 `w15 89→37` 仍然胜出的稿子。
        w15 落后同批最佳超过 `W15_COLLAPSE_DROP` 分的，额外扣 `W15_COLLAPSE_PENALTY`
        ——不是否决，只是让"整体失真"不再能靠 w30 一点点优势赢下来。
        """
        metrics = entry.get("metrics") or {}
        try:
            w30 = float(metrics.get("within30") or 0.0)
        except (TypeError, ValueError):
            w30 = 0.0
        score = float(knobs.composite_w30) * w30 + float(knobs.composite_w15) * within15(entry)
        if best15 - within15(entry) > knobs.w15_collapse_drop:
            score -= knobs.w15_collapse_penalty
        # 媒体贴错（重贴/叠字/漂移）是"看得见的假"，一票扣分但不否决。
        # v2.2 起给总量封顶：逐条 3 分在密集页会堆到 -30，把 30 分的版面差距
        # 整个淹掉（p5 实测选了"媒体零错误但版面更差"的稿）。
        media = (entry.get("gate") or {}).get("media_issues") or {}
        issues = int(media.get("count") or 0)
        aspect_issues = int((media.get("kinds") or {}).get("media-aspect") or 0)
        media_penalty = (
            float(knobs.media_issue_penalty) * issues
            + float(knobs.media_aspect_penalty) * aspect_issues
        )
        score -= min(float(knobs.media_issue_penalty_cap), media_penalty)
        # 切片错位：单条轻扣 + 总封顶，只影响选优排序，不进任何门禁。
        crop_issues = (entry.get("gate") or {}).get("crop_issues") or {}
        crop_count = int(crop_issues.get("count") or 0)
        if crop_count > 0:
            score -= min(
                float(knobs.crop_drift_penalty_cap),
                float(knobs.crop_drift_penalty) * crop_count,
            )
        # 整页系统性漂移：中位误差超阈值（或成片同向 >25px）说明骨架错位，
        # 不是"某一行差两像素"，必须让它赢不过骨架正确的稿子。
        anchors = _anchors(entry)
        median_err = float(anchors.get("median_err_px") or 0)
        score -= _layout_drift_penalty(
            median_err,
            "layout-drift" in ((entry.get("gate") or {}).get("soft_reasons") or []),
            knobs=knobs,
        )
        # 弃用真实切片：同批里别人用了 8 张、这一稿一张没用 → 说明它在画纯色方块。
        if assets and best_icons:
            used, _total = _icon_reuse(entry, assets)
            missing = max(0, best_icons - used)
            if missing >= 2:
                score -= min(
                    float(knobs.icon_reuse_penalty_cap),
                    float(knobs.icon_reuse_penalty) * missing,
                )
        # 锚点几何：把底栏挤出画布、或大批锚点对不上的稿子，不能靠留白拿高分
        anchors = _anchors(entry)
        if anchors:
            offscreen = int(anchors.get("offscreen_anchors") or 0)
            score -= float(knobs.anchor_offscreen_penalty) * offscreen
            rate = float(anchors.get("anchor_match_rate") or 0)
            if best_rate and best_rate - rate > 0.08:
                score -= knobs.anchor_rate_penalty
            med = float(anchors.get("median_err_px") or 0)
            if best_med and med - best_med > 40:
                score -= knobs.anchor_err_penalty
        return score

    winner = max(
        pool,
        key=lambda entry: (
            composite(entry) - float(knobs.soft_reason_penalty) * soft_count(entry),
            -len((entry.get("gate") or {}).get("warnings") or []),
            entry["metrics"].get("within30", 0),
        ),
    )
    for entry in entries:
        entry["accepted"] = entry is winner
    return winner, bool(clean)


#: R1 长尾软超时：已有 ≥2 路有效结果后，最慢一路再多等这么多秒就放弃等待。
R1_TAIL_SLACK_SECONDS = 90.0


def _cfg_for_route(cfg, route: dict):
    """按 route 复制一份 cfg（模型/base_url/key 三家可能完全不同）。"""
    from dataclasses import replace

    updates: dict[str, Any] = {"vision_model": route["model"]}
    if route.get("base_url"):
        updates["vision_base_url"] = route["base_url"]
    if route.get("api_key"):
        updates["vision_api_key"] = route["api_key"]
    try:
        return replace(cfg, **updates)
    except TypeError:  # 老配置对象不是 dataclass 时退回逐字段赋值
        for name, value in updates.items():
            setattr(cfg, name, value)
        return cfg


def _fallback_route(env: dict[str, str] | None = None) -> dict:
    """兜底路由：`deepseek-v4.1-flash` + 无思考（最便宜、最稳）。"""
    from . import tiers as _tiers

    conf = _tiers.channel_config("deepseek", env or os.environ)
    model_id, params = _protocol.resolve_model_thinking(conf["model"], "none")
    return {
        "channel": "deepseek",
        "model": model_id,
        "requested_model": conf["model"],
        "effort": "none",
        "family": "deepseek",
        "params": params,
        "base_url": conf["base_url"],
        "api_key": conf["api_key"],
        "role": "fallback:deepseek",
    }


def _generate_round1_parallel(
    pack: dict,
    image_uri: str,
    out_dir: Path,
    width: int,
    height: int,
    cfg,
    routes: list[dict],
    *,
    background: str = "",
    tail_slack: float = R1_TAIL_SLACK_SECONDS,
    log_prefix: str = "r1",
    profile=None,
) -> tuple[list[dict], dict]:
    """R1 多路并发 + 长尾软超时 + 单路异常兜底。

    长尾规则：已有 **≥2 路**拿到有效稿后，最慢的那路再多等 `tail_slack` 秒就放弃，
    直接带着已完成候选进闭环。`ThreadPoolExecutor` 的线程杀不掉，所以这里只"不等"，
    剩余线程用 `shutdown(wait=False)` 放生（它们的结果会被丢弃）。
    """
    import concurrent.futures as _fut

    messages = _user_round1(pack, image_uri)
    results: list[dict] = []
    errors: list[str] = []
    started = time.time()
    pool = _fut.ThreadPoolExecutor(max_workers=max(1, len(routes)))
    futures: dict[Any, dict] = {}
    for index, route in enumerate(routes, start=1):
        cfg_i = _cfg_for_route(cfg, route)
        fut = pool.submit(
            _generate_and_score,
            messages,
            out_dir,
            1,
            width,
            height,
            cfg_i,
            label="%s%d" % (log_prefix, index),
            background=background,
            route=route,
            profile=profile,
        )
        futures[fut] = route
    pending = set(futures)
    valid = 0
    first_valid_at: float | None = None
    abandoned: list[dict] = []
    while pending:
        timeout = None
        if valid >= 2 and first_valid_at is not None:
            timeout = max(0.0, (first_valid_at + tail_slack) - time.time())
        ready, pending = _fut.wait(pending, timeout=timeout, return_when=_fut.FIRST_COMPLETED)
        if not ready:
            for fut in pending:
                route = futures[fut]
                if fut.cancel():
                    abandoned.append({"route": route.get("role"), "reason": "tail-timeout"})
                else:
                    abandoned.append({"route": route.get("role"), "reason": "tail-timeout(running)"})
            break
        for fut in ready:
            route = futures[fut]
            try:
                entry = fut.result()
            except Exception as exc:  # noqa: BLE001 - 单路失败不拖垮整页
                errors.append("%s: %s: %s" % (route.get("role"), type(exc).__name__, exc))
                print("[conc] 单路失败 %s: %s: %s" % (route.get("role"), type(exc).__name__, exc))
                continue
            if (entry.get("metrics") or {}).get("within30"):
                valid += 1
                if first_valid_at is None:
                    first_valid_at = time.time()
            results.append(entry)

    # 单路异常兜底：有效结果不足 2 份时，用 deepseek(none) 补一路
    if errors and len(results) < 2:
        try:
            route = _fallback_route()
            cfg_i = _cfg_for_route(cfg, route)
            entry = _generate_and_score(
                messages,
                out_dir,
                1,
                width,
                height,
                cfg_i,
                label="%s_fb" % log_prefix,
                background=background,
                route=route,
            )
            results.append(entry)
        except Exception as exc:  # noqa: BLE001
            errors.append("fallback: %s: %s" % (type(exc).__name__, exc))

    pool.shutdown(wait=False, cancel_futures=True)
    telemetry = {
        "routes": len(routes),
        "completed": len(results),
        "errors": errors[:4],
        "abandoned": abandoned,
        "wall_seconds": round(time.time() - started, 2),
        "tail_slack_seconds": tail_slack,
    }
    return results, telemetry


def compose_html(
    pack: dict,
    ref_path: Path,
    out_dir: Path,
    *,
    rounds: int,
    cfg,
    routes: list[dict] | None = None,
    profile=None,
) -> dict:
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

    concurrent_telemetry: dict = {}
    if routes:
        entries, concurrent_telemetry = _generate_round1_parallel(
            pack,
            image_uri,
            out_dir,
            width,
            height,
            cfg,
            routes,
            background=background,
            profile=profile,
        )
        for entry in entries:
            rounds_report.append(entry)
            print(
                "[vlm ] %s  chars=%d  vlm=%.1fs  w30=%.2f w15=%.2f mean=%.3f  gate=%s model=%s"
                % (
                    Path(str(entry.get("html") or "?")).stem,
                    entry["html_chars"],
                    entry["vlm_seconds"],
                    entry["metrics"].get("within30", 0),
                    entry["metrics"].get("within15", 0),
                    entry["metrics"].get("mean", 0),
                    "ok" if entry["gate"]["ok"] else "/".join(entry["gate"]["reasons"]),
                    (entry.get("call") or {}).get("model") or "-",
                )
            )
        print(
            "[conc] r1 routes=%d completed=%d wall=%.1fs errors=%d abandoned=%s"
            % (
                concurrent_telemetry.get("routes", 0),
                concurrent_telemetry.get("completed", 0),
                concurrent_telemetry.get("wall_seconds", 0.0),
                len(concurrent_telemetry.get("errors") or []),
                [a.get("reason") for a in concurrent_telemetry.get("abandoned") or []],
            )
        )
    attempts = 0 if routes else max(1, int(ROUND1_ATTEMPTS))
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
            profile=profile,
        )
        rounds_report.append(entry)
        print(
            "[vlm ] r1a%d  chars=%d  vlm=%.1fs  w30=%.2f w15=%.2f mean=%.3f  "
            "abs=%.0f%% widgets=%d cov=%.2f  gate=%s  tokens=%s finish=%s"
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
                entry.get("tokens") or {},
                entry.get("finish_reason"),
            )
        )

    best, gate_passed = _pick_best(rounds_report, pack.get("assets") or [], profile=profile)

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
    if not best.get("html"):
        raise RuntimeError(
            "全部 attempt 都被截断/熔断（finish_reason=length / aborted_runaway），"
            "没有可发射的 HTML——请降 attempts 或换 quality 档重跑"
        )
    final_html = out_dir / "final.html"
    shutil.copyfile(best["html"], final_html)
    return {
        "final_html": str(final_html),
        "winner_round": best["round"],
        "winner_label": Path(best["html"]).stem,
        "gate_passed": gate_passed,
        "structure_degraded": not gate_passed,
        "rounds": rounds_report,
        "concurrency": concurrent_telemetry or None,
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
    emitter = os.environ.get("FIGMA_EMITTER", "").strip().lower()
    if emitter in {"auto", "batch", "legacy", "plan"}:
        cmd.extend(["--figma-emitter", emitter])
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


def _screen_name(image_path: Path) -> str:
    """每页一个稳定的画板名前缀：`Hybrid marketplace`。

    稳定（不是时间戳）是刻意的：同一页重跑会替换自己那块画板，不同页互不影响。
    """
    stem = Path(image_path).stem or "page"
    return f"Hybrid {stem}"


def reuse_dom_figma_export(run_dir: Path) -> dict | None:
    """`emit_dom --tool figma` 已经导出的 PNG 直接复用，不再跑第二遍 replay。

    v1.9 实测：`dom_figma exit=0` 且 `figma/export.png` 已经产出，紧接着的
    `export_figma()`（replay 重新导入 + 再导出）撞上插件仍在忙 → `figma=2`。
    那张图与 replay 的产物同一来源，复用它既省 20~40s，也消除这个竞态。
    """
    png = run_dir / "figma" / "export.png"
    if not png.is_file() or png.stat().st_size < 4096:
        return None
    return {
        "exit": 0,
        "seconds": 0.0,
        "export_png": str(png),
        "reused_dom_export": True,
        "stdout_tail": ["reused figma/export.png produced by dom_figma"],
        "stderr_tail": [],
    }


def export_figma(run_dir: Path, *, timeout: int = 300, screen_name: str = "") -> dict:
    """把已发射的设计稿导出成 PNG 并同口径打分（复用 `figma_replay.py`）。

    `screen_name` 必须**按页给**：replay 画之前会按名字前缀清旧画板（一次只留一块，
    避免叠图），默认名是 `Screen`。两页都用默认名时，导出 FluxWeaver 会把
    marketplace 的画板一起删掉。这里用 `Hybrid <图名>` 作前缀，各页互不干扰。
    """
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
    if screen_name:
        cmd.extend(["--screen-name", screen_name])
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
    html_path: Path,
    out_root: Path,
    *,
    viewport: tuple[int, int] | None = None,
    twice: bool = True,
) -> dict:
    """Axure 发射。`twice=True` 时跑两次并逐字节比对（等价 `--generate-twice`）。"""
    first = emit_dom(html_path, out_root / "ax1", tool="axure", viewport=viewport)
    second = emit_dom(html_path, out_root / "ax2", tool="axure", viewport=viewport) if twice else {}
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
        "runs": [run for run in (first, second) if run],
        "twice": bool(twice),
        "identical": (bool(digest_a) and digest_a == digest_b) if twice else None,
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


def _loop_phase(
    image_path: Path,
    out_dir: Path,
    pack: dict,
    composition: dict,
    cfg,
    *,
    rounds: int,
    effort: str,
    max_tokens: int,
    stream: bool = True,
    loop_routes: list[dict] | None = None,
    escalation_route: dict | None = None,
    recrop=None,
    profile=None,
) -> dict:
    """把 Round 1 胜出稿交给多轮自主闭环，并把结果并回 composition。

    为什么并回 `composition` 而不是另起一份：发射端（`_emit_phase`）只认
    `composition["final_html"]` 与 `rounds[*].accepted` 的 `browser_png`。
    闭环胜出稿必须挂成"最后一条 accepted"，下游的 `browser→Figma` 才比的是它。
    """
    from . import loop as loop_mod

    accepted = [entry for entry in composition.get("rounds") or [] if entry.get("accepted")]
    baseline = accepted[0] if accepted else None
    if baseline is None or not baseline.get("html"):
        # 没有可用的 Round 1 稿（全被截断/熔断）→ 闭环无从下手，保持原样
        composition["loop_trace"] = {
            "enabled": True,
            "rounds": [],
            "stop_reason": "no-baseline",
        }
        return composition

    canvas = pack.get("canvas") or {}
    width = int(canvas.get("width") or 0)
    height = int(canvas.get("height") or 0)
    background = str(canvas.get("background") or "")
    nav_expected = nav_expectations(pack, _ocr_texts_for(out_dir))
    print(
        "[loop] 起点 %s  w30=%.2f  rounds=%d  effort=%s  max_tokens=%d"
        % (
            Path(str(baseline["html"])).stem,
            float((baseline.get("metrics") or {}).get("within30") or 0),
            int(rounds),
            effort or "-",
            int(max_tokens),
        )
    )
    result = loop_mod.run_loop(
        baseline=baseline,
        pack=pack,
        out_dir=out_dir,
        width=width,
        height=height,
        background=background,
        cfg=cfg,
        rounds=int(rounds),
        effort=effort,
        max_tokens=int(max_tokens),
        nav_expected=nav_expected,
        stream=stream,
        loop_routes=loop_routes,
        escalation_route=escalation_route,
        recrop=recrop,
        profile=profile,
    )

    final = result["final"]
    # 只有最终胜出稿挂 accepted；之前那些 Round 1 attempt 的 accepted 全部清掉，
    # 否则 `_emit_phase` 会取到第一份（可能已经被闭环淘汰的）渲染图。
    for entry in composition.get("rounds") or []:
        entry["accepted"] = False
    winner_round = max(
        [int(entry.get("round") or 0) for entry in composition.get("rounds") or []] or [1]
    ) + 1
    final = {**final, "round": winner_round, "accepted": True, "synthetic": True}
    composition["rounds"].append(final)
    composition["final_html"] = result["final_html"]
    composition["winner_round"] = winner_round
    composition["winner_label"] = Path(str(final.get("html") or "")).stem
    composition["gate_passed"] = bool((final.get("gate") or {}).get("ok"))
    composition["structure_degraded"] = not composition["gate_passed"]
    composition["loop_trace"] = {
        "enabled": True,
        "rounds_requested": int(rounds),
        "rounds": result["rounds"],
        "accepted_rounds": result["accepted_rounds"],
        "stop_reason": result["stop_reason"],
        "baseline": result["baseline"],
        "placeholder": result.get("placeholder") or {},
        "final": {
            "round": winner_round,
            "metrics": final.get("metrics") or {},
            "composite": loop_mod.composite_score(final.get("metrics") or {}),
            "inline_svg": int(final.get("inline_svg") or 0),
            "gate": {
                key: (final.get("gate") or {}).get(key)
                for key in (
                    "ok",
                    "reasons",
                    "warnings",
                    "absolute_ratio",
                    "text_coverage",
                    "canvas_overflow",
                    "nav_missing",
                    "asset_reuse",
                )
            },
        },
        "effort": effort or None,
        "max_tokens": int(max_tokens),
    }
    return composition


def _loop_baseline_from_html(
    html_path: Path,
    out_dir: Path,
    pack: dict,
    cfg,
) -> dict:
    """把一份现成 HTML 打成 baseline entry（`--loop-from-html` 用）。

    刻意重渲染一次而不是复用别人的截图：闭环要拿"这份 HTML 现在长什么样"当起点，
    否则 ROI 的坐标对不上。
    """
    from . import loop as loop_mod

    canvas = pack.get("canvas") or {}
    width = int(canvas.get("width") or 0)
    height = int(canvas.get("height") or 0)
    background = str(canvas.get("background") or "")
    html_text = Path(html_path).read_text(encoding="utf-8")
    target = Path(out_dir) / "final.html"
    if Path(html_path).resolve() != target.resolve():
        target.write_text(html_text, encoding="utf-8")
    entry = loop_mod.score_html(
        html_text,
        out_dir=Path(out_dir),
        label="loop_base",
        width=width,
        height=height,
        pack=pack,
        background=background,
        nav_expected=nav_expectations(pack, _ocr_texts_for(Path(out_dir))),
        cfg=cfg,
    )
    entry["round"] = 1
    entry["accepted"] = True
    print(
        "[loop] 从既有 HTML 起跑 %s  w30=%.2f w15=%.2f  gate=%s"
        % (
            Path(html_path).name,
            entry["metrics"].get("within30", 0),
            entry["metrics"].get("within15", 0),
            "ok" if entry["gate"].get("ok") else "/".join(entry["gate"].get("reasons") or []),
        )
    )
    return entry


def _cost_ledger(composition: dict, tier_info: dict | None) -> dict:
    """把每轮 token 收敛成成本账本（按模型分行，含空烧熔断计数）。"""
    from . import tiers as _tiers

    rows: list[dict] = []
    empty_burn = 0

    def _collect(entries: list[dict]) -> None:
        nonlocal empty_burn
        for entry in entries or []:
            if entry.get("synthetic"):
                # 闭环收尾会把胜出稿复制成一条 `final` 条目（html=final.html），
                # 它的 tokens/call 与胜出轮完全相同——不跳过就会把同一通调用算两遍
                # （v1.9 实测 t3 的 $0.2884 里有一半是这条复制）。
                continue
            tokens = entry.get("tokens") or {}
            call = entry.get("call") or {}
            # 以**实际发出的模型名**为准：降档/跨模型兜底后 route 里仍是原模型，
            # 按 route 计价会把 deepseek 的调用按 opus 收费。
            model = str(
                call.get("model")
                or (call.get("route") or {}).get("model")
                or (tier_info or {}).get("tier")
                or ""
            )
            empty_burn += int(call.get("empty_burn_hits") or 0) + (
                1 if call.get("aborted_empty_burn") else 0
            )
            rows.append(
                {
                    "model": model,
                    "prompt_tokens": int(tokens.get("prompt_tokens") or 0),
                    "completion_tokens": int(tokens.get("completion_tokens") or 0),
                    "reasoning_tokens": int(tokens.get("reasoning_tokens") or 0),
                    "reasoning_chars": int(call.get("reasoning_chars") or 0),
                    "seconds": float(entry.get("vlm_seconds") or 0),
                    "round": entry.get("round"),
                }
            )

    _collect(composition.get("rounds") or [])
    _collect((composition.get("loop_trace") or {}).get("rounds") or [])
    ledger = _tiers.estimate_cost(rows)
    ledger["aborted_empty_burn"] = empty_burn
    ledger["vlm_seconds_total"] = round(sum(r["seconds"] for r in rows), 1)
    ledger["calls"] = len(rows)
    ledger["tier_price_usd"] = float((tier_info or {}).get("price_usd") or 0.0)
    return ledger


def run_once(
    image_path: Path,
    out_dir: Path,
    *,
    rounds: int,
    emit: set[str],
    cfg,
    resume: bool = False,
    llm_info: dict | None = None,
    axure_twice: bool = True,
    loop_rounds: int = 0,
    loop_effort: str = "",
    loop_max_tokens: int = 0,
    loop_from_html: str = "",
    tier: str = "",
    r1_routes: list[dict] | None = None,
    loop_routes: list[dict] | None = None,
    escalation_route: dict | None = None,
    tier_info: dict | None = None,
    profile=None,
) -> dict:
    out_dir.mkdir(parents=True, exist_ok=True)
    started = time.time()
    loop_rounds = max(0, int(loop_rounds or 0))
    loop_effort = str(loop_effort or "").strip()
    loop_max_tokens = int(loop_max_tokens or 0)
    if loop_rounds and not loop_max_tokens:
        from . import loop as loop_mod

        loop_max_tokens = loop_mod.LOOP_MAX_TOKENS_DEFAULT
    if loop_rounds and not loop_effort:
        from . import loop as loop_mod

        loop_effort = loop_mod.LOOP_EFFORT_DEFAULT

    if resume:
        # 复用已产出的 pack + final.html，只补发射与打分：VLM 那几分钟不重跑。
        pack_path = out_dir / "grounding_pack.json"
        report_path = out_dir / "hybrid_report.json"
        final_html_path = out_dir / "final.html"
        if pack_path.is_file() and report_path.is_file() and final_html_path.is_file():
            print(f"[pack ] resume：复用 {pack_path.name} 与 final.html")
            previous = json.loads(report_path.read_text(encoding="utf-8"))
            # 标记"这一轮是复用发射"：`_emit_phase` 据此不覆盖首跑的真实墙钟。
            previous["reuse"] = True
            pack = json.loads(pack_path.read_text(encoding="utf-8"))
            composition = previous["composition"]
            # **不要覆盖首次生成的 `llm` 块**：补发 axure 时通常不带 --hybrid-model，
            # 覆盖会把 model / model_source / max_tokens 全记成默认值（OOD 轮踩过）。
            # 补发参数单独记在 emit_llm，不污染生成记录。
            if llm_info:
                previous["emit_llm"] = llm_info
            if loop_rounds:
                # `--hybrid-reuse --loop-rounds N`：从既有 final.html 起跑闭环，
                # 不再调 Round 1 的模型（零噪声单变量测试就用这条）。
                baseline = _loop_baseline_from_html(final_html_path, out_dir, pack, cfg)
                # 保留旧的 R1 条目（只去掉 final 复制件）：它们是真实花过的调用，
                # 丢掉会让复用跑的成本只剩 Loop 那几轮，审计时少算一大截。
                kept = _dedupe_rounds(composition.get("rounds") or [])
                composition["rounds"] = [baseline] + kept
                composition["final_html"] = str(out_dir / "final.html")
                composition["winner_round"] = 1
                composition["winner_label"] = Path(str(baseline["html"])).stem
                composition = _loop_phase(
                    image_path,
                    out_dir,
                    pack,
                    composition,
                    cfg,
                    rounds=loop_rounds,
                    effort=loop_effort,
                    max_tokens=loop_max_tokens,
                    stream=bool(LLM_OPTIONS["stream"]),
                    loop_routes=loop_routes,
                    escalation_route=escalation_route,
                    profile=profile,
                    recrop=(profile.recrop_config() if profile is not None else None),
                )
            return _emit_phase(
                image_path, out_dir, pack, composition, previous, emit, started,
                axure_twice=axure_twice,
            )
        print("[pack ] resume 失败：缺 pack/final.html，改为完整跑一遍")
    if loop_from_html:
        # `--loop-from-html`：跳过 Round 1 生成，直接从一份现成 HTML 起跑。
        # pack 优先复用输出目录里的（同页面重跑更快），没有就现建。
        pack_path = out_dir / "grounding_pack.json"
        if pack_path.is_file():
            pack = json.loads(pack_path.read_text(encoding="utf-8"))
            print(f"[pack ] 复用 {pack_path.name}（--loop-from-html）")
        else:
            print(f"[pack ] {image_path} -> {out_dir}")
            pack = build_grounding_pack(image_path, out_dir, profile=profile)
        baseline = _loop_baseline_from_html(Path(loop_from_html), out_dir, pack, cfg)
        composition = {
            "final_html": str(out_dir / "final.html"),
            "winner_round": 1,
            "winner_label": Path(str(baseline["html"])).stem,
            "gate_passed": bool((baseline.get("gate") or {}).get("ok")),
            "structure_degraded": not bool((baseline.get("gate") or {}).get("ok")),
            "rounds": [baseline],
        }
        composition = _loop_phase(
            image_path,
            out_dir,
            pack,
            composition,
            cfg,
            rounds=loop_rounds or 1,
            effort=loop_effort,
            max_tokens=loop_max_tokens,
            stream=bool(LLM_OPTIONS["stream"]),
            loop_routes=loop_routes,
            escalation_route=escalation_route,
            profile=profile,
            recrop=(profile.recrop_config() if profile is not None else None),
        )
        result: dict[str, Any] = {
            "schema_version": "hybrid-prototype/2.0",
            "image": str(image_path),
            "out": str(out_dir),
            "pack": pack["meta"],
            "pack_schema": pack.get("schema_version"),
            "llm": llm_info or {},
            "profile": (profile.to_dict() if profile is not None else {"name": "default"}),
            "composition": composition,
            "total_seconds": round(time.time() - started, 2),
            "emit": {},
        }
        return _emit_phase(
            image_path, out_dir, pack, composition, result, emit, started,
            axure_twice=axure_twice,
        )
    print(f"[pack ] {image_path} -> {out_dir}")
    pack = build_grounding_pack(image_path, out_dir, profile=profile)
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
    composition = compose_html(
        pack,
        image_path,
        out_dir,
        rounds=rounds,
        cfg=cfg,
        routes=r1_routes,
        profile=profile,
    )
    if loop_rounds:
        composition = _loop_phase(
            image_path,
            out_dir,
            pack,
            composition,
            cfg,
            rounds=loop_rounds,
            effort=loop_effort,
            max_tokens=loop_max_tokens,
            stream=bool(LLM_OPTIONS["stream"]),
            loop_routes=loop_routes,
            escalation_route=escalation_route,
            profile=profile,
            recrop=(profile.recrop_config() if profile is not None else None),
        )
    result: dict[str, Any] = {
        "schema_version": "hybrid-prototype/2.0",
        "image": str(image_path),
        "out": str(out_dir),
        "pack": pack["meta"],
        "pack_schema": pack.get("schema_version"),
        "llm": llm_info or {},
        "profile": (profile.to_dict() if profile is not None else {"name": "default"}),
        "tier": tier_info or None,
        "cost": _cost_ledger(composition, tier_info) if tier_info else None,
        "composition": composition,
        "total_seconds": round(time.time() - started, 2),
        "emit": {},
    }
    return _emit_phase(
        image_path, out_dir, pack, composition, result, emit, started, axure_twice=axure_twice
    )


def _ensure_clip(html_path: Path, width: int, height: int) -> Path:
    """确保待发射的 HTML 有定尺裁剪盒（`--resume` 复用旧产物时补一层，幂等）。"""
    html = html_path.read_text(encoding="utf-8")
    if "hybrid-clip" in html:
        return html_path
    html_path.write_text(clip_body(html, width, height), encoding="utf-8")
    return html_path

def _dedupe_rounds(rounds: list[dict]) -> list[dict]:
    """复用旧报告时剔除"胜出稿复制件"与重复调用，避免成本重复计。

    早期报告没有 `synthetic` 标记，只能靠 `html=final.html` 与调用指纹识别。
    """
    kept: list[dict] = []
    seen: set[tuple] = set()
    for entry in rounds or []:
        if entry.get("synthetic"):
            continue
        if str(entry.get("html") or "").endswith("final.html"):
            continue
        call = entry.get("call") or {}
        tokens = entry.get("tokens") or {}
        fingerprint = (
            call.get("model"),
            tokens.get("prompt_tokens"),
            tokens.get("completion_tokens"),
            call.get("request_seconds"),
        )
        if fingerprint in seen:
            continue
        seen.add(fingerprint)
        kept.append(entry)
    return kept


def _models_used(composition: dict) -> list[str]:
    """把这一页真实调用过的模型名收集起来（R1 候选 + Loop 轮次）。"""
    models: list[str] = []
    for entry in composition.get("rounds") or []:
        call = entry.get("call") or {}
        name = str(call.get("model") or "")
        if name:
            models.append(name)
    for row in (composition.get("loop_trace") or {}).get("rounds") or []:
        call = row.get("call") or {}
        for key in ("model", "main_model", "alt_model"):
            name = str(call.get(key) or "")
            if name:
                models.append(name)
        for plan in (row.get("concurrency") or {}).get("plans") or []:
            name = str(plan.get("model") or "")
            if name:
                models.append(name)
    return models


def tier_degradation(tier_info: dict | None, composition: dict) -> dict:
    """收费档是否"静默降级"：档位要求 Claude，实际一个都没用上。

    502/503/429 时链路会自动落回 deepseek 兜底，稿子照样出得来，但**收费档的
    卖点（更强模型）根本没发生**。这里如实记账，不改退出码、不改单测预期。
    """
    if not tier_info:
        return {}
    tier = str(tier_info.get("tier") or "").lower()
    expected = set()
    for key in ("r1_routes", "loop_routes"):
        for route in tier_info.get(key) or []:
            family = str(route.get("family") or route.get("channel") or "").lower()
            if family in ("opus", "sonnet", "claude"):
                expected.add(family)
    escalation = tier_info.get("escalation") or {}
    if str(escalation.get("channel") or "").lower() in ("opus", "sonnet"):
        expected.add(str(escalation.get("channel")).lower())
    if not expected:
        return {"tier_name": tier, "tier_degraded": False}
    used = _models_used(composition)
    claude_calls = [name for name in used if "claude" in name.lower()]
    if claude_calls:
        return {
            "tier_name": tier,
            "tier_degraded": False,
            "tier_models": sorted({name for name in used}),
        }
    return {
        # 键名必须避开 `tier`：`result["tier"]` 存的是档位**配置字典**，
        # 用同名字段 update 会把字典覆盖成字符串，`_cost_ledger` 随即崩。
        "tier_name": tier,
        "tier_degraded": True,
        "degraded_reason": (
            "档位要求 %s，但整页没有任何一次 Claude 调用成功（上游 502/503/429），"
            "已全部回退兜底模型" % "/".join(sorted(expected))
        ),
        "tier_models": sorted({name for name in used}),
    }


def _emit_phase(
    image_path: Path,
    out_dir: Path,
    pack: dict,
    composition: dict,
    result: dict,
    emit: set[str],
    started: float,
    *,
    axure_twice: bool = True,
) -> dict:
    final_html = Path(composition["final_html"])
    result.setdefault("emit", {})
    # 成本必须在发射前按**最终 composition** 重算：`--hybrid-reuse --loop-rounds`
    # 会沿用旧报告的 cost 块，新增的 Loop 调用不进账（v1.9 实测 t3 复用跑 2 轮后
    # 仍显示旧成本）。tier 信息沿用报告里的。
    if result.get("tier"):
        result["cost"] = _cost_ledger(composition, result.get("tier"))
        # 收费档静默兜底必须记账 + 打告警：否则旗舰档卖的是 flash 的活。
        degradation = tier_degradation(result.get("tier"), composition)
        result.update(degradation)
        if degradation.get("tier_degraded"):
            _log.warning(
                "[tier] %s 降级：%s",
                degradation.get("tier_name"),
                degradation.get("degraded_reason"),
            )
    canvas = pack.get("canvas") or {}
    viewport = (int(canvas.get("width") or 0), int(canvas.get("height") or 0))
    if viewport[0] and viewport[1]:
        final_html = _ensure_clip(final_html, viewport[0], viewport[1])
    if "figma" in emit:
        run_dir = out_dir / "run_figma"
        stale = run_dir / "figma" / "export.png"
        try:
            stale.unlink()   # 防止把上一次跑的同名旧图当成这次的产物
        except FileNotFoundError:
            pass
        dom_figma = emit_dom(
            final_html, run_dir, tool="figma", viewport=viewport
        )
        result["emit"]["dom_figma"] = dom_figma
        emitter = os.environ.get("FIGMA_EMITTER", "").strip().lower()
        if emitter == "plan":
            # v3.1.0 无头：不跑 reuse_dom_figma_export / export_figma（figma_replay.py 需要
            # :8765 与插件在线）。dom 子进程已顺带产出 run_figma/figma_plan.json + prototype.svg。
            plan_path = run_dir / "figma_plan.json"
            svg_path = run_dir / "prototype.svg"
            plan_stats: dict = {}
            plan_bytes = 0
            if plan_path.is_file():
                try:
                    plan_bytes = plan_path.stat().st_size
                    loaded = json.loads(plan_path.read_text(encoding="utf-8"))
                    plan_stats = dict(loaded.get("stats") or {})
                except Exception:  # noqa: BLE001 - 统计失败不影响主结果
                    plan_stats = {}
            export = {
                "mode": "plan",
                "exit": dom_figma.get("exit"),
                "seconds": dom_figma.get("seconds"),
                "plan_path": "run_figma/figma_plan.json" if plan_path.is_file() else None,
                "svg_path": "run_figma/prototype.svg" if svg_path.is_file() else None,
                "plan_bytes": plan_bytes,
                "svg_bytes": svg_path.stat().st_size if svg_path.is_file() else 0,
                "stats": plan_stats,
            }
        else:
            export = reuse_dom_figma_export(run_dir) or export_figma(
                run_dir, screen_name=_screen_name(image_path)
            )
        result["emit"]["figma_export"] = export
        if emitter == "plan":
            # 复用旧报告（--hybrid-reuse）时可能残留上一轮 WS 导出的分数/对照图，无头模式清零
            result["emit"]["figma_vs_browser"] = None
            result["emit"]["figma_vs_ref"] = None
        result["emit"]["figma_screen_name"] = _screen_name(image_path)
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
        result["emit"]["axure"] = emit_axure(
            final_html, out_dir, viewport=viewport, twice=axure_twice
        )
    rounds = composition.get("rounds") or []
    result["tokens"] = {
        key: sum(int((entry.get("tokens") or {}).get(key) or 0) for entry in rounds)
        for key in ("prompt_tokens", "completion_tokens", "reasoning_tokens", "total_tokens")
    }
    result["finish_reasons"] = [
        {"label": Path(entry.get("html") or "").stem, "finish_reason": entry.get("finish_reason")}
        for entry in rounds
    ]
    if composition.get("loop_trace") is not None:
        # 闭环留痕单独一块：ROI / Patch / 采纳判定 / 分数轨迹 / token。
        result["loop_trace"] = composition["loop_trace"]
    # 两条零成本质量指标：必须在 `12_design.json` **写完之后**读——放在发射前会永远
    # 读到上一轮的旧树（首跑时甚至不存在）。白底大页面靠 w30 会掩盖文本塌陷。
    design_path = out_dir / "run_figma" / "12_design.json"
    if design_path.is_file():
        try:
            from src.tuning import metrics as quality_metrics

            result.setdefault("emit", {})
            result["emit"]["quality"] = quality_metrics.quality_report(
                json.loads(design_path.read_text(encoding="utf-8")),
                int((pack.get("meta") or {}).get("text_count") or 0),
            )
        except Exception as exc:  # noqa: BLE001 - 指标失败不能影响发射
            result.setdefault("emit", {})["quality_error"] = "%s: %s" % (
                type(exc).__name__,
                str(exc)[:120],
            )

    # 复用发射（`--hybrid-reuse`，典型是补发 Axure）**不许覆盖主流程的真实墙钟**：
    # 那一轮只花了十几秒，覆盖上去会让成本/耗时账本失真（同一页两次记成 20s）。
    # 复用耗时单独记在 `reuse_runs`，主流程墙钟保留首跑值。
    elapsed = round(time.time() - started, 2)
    previous_total = result.get("total_seconds")
    if previous_total and result.get("reuse"):
        runs = list(result.get("reuse_runs") or [])
        runs.append({"emit": sorted(emit), "seconds": elapsed})
        result["reuse_runs"] = runs
        result.setdefault("axure_seconds", elapsed if "axure" in emit else None)
    else:
        result["total_seconds"] = elapsed
    (out_dir / "hybrid_report.json").write_text(
        json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    return result


def _read_env_file_value(path: Path, name: str) -> str:
    try:
        text = path.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return ""
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        if key.strip() == name:
            return value.strip().strip('"').strip("'")
    return ""


def resolve_api_key(spec: str) -> tuple[str, str, str]:
    """解析 `--api-key-env`。返回 (key, 来源标签, 变量名)。

    支持两种写法：`VISION_API_KEY`（进程环境变量）与
    `C:////path////.env   VISION_API_KEY`（从 .env 文件读同名变量）。值只进内存。
    """
    raw = str(spec or "").strip()
    if not raw:
        return "", "", "VISION_API_KEY"
    tokens = [token.strip().strip('"').strip("'") for token in raw.split() if token.strip()]
    if not tokens:
        return "", "", "VISION_API_KEY"
    candidate = tokens[0]
    name = tokens[1] if len(tokens) > 1 else "VISION_API_KEY"
    looks_like_file = (
        candidate.lower().endswith(".env") or "/" in candidate or "\\" in candidate
    )
    if looks_like_file:
        path = Path(candidate)
        if path.is_file():
            return _read_env_file_value(path, name), f"file:{path.name}#{name}", name
        return "", f"file-missing:{path.name}#{name}", name
    value = os.environ.get(candidate, "")
    return value, (f"env:{candidate}" if value else ""), candidate


def apply_llm_overrides(cfg, *, model: str = "", base_url: str = "", api_key_env: str = ""):
    """按参数覆盖视觉模型配置。返回 (cfg, 可安全落盘的描述)。

    `--api-key-env` 只从**环境变量**里取 Key：命令行传 Key 会进 shell 历史与进程表，
    落进报告就更糟。返回体只留变量名和"有没有取到"，不留值。
    """
    from dataclasses import replace

    model = str(model or "").strip()
    base_url = str(base_url or "").strip()
    key, key_source, api_key_env = resolve_api_key(api_key_env)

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
        # Key 的来源只说"从哪拿到"，值一律不落盘。
        "key_source": key_source or "config",
        # 只列**配置项**覆盖，Key 不算（它是凭据，不是选型参数）。
        "overrides": sorted(name for name in updates if name != "vision_api_key"),
    }
    return cfg, info

