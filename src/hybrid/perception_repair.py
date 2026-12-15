# -*- coding: utf-8 -*-
"""v2.8.0 上游感知层：列几何不变量 + 2× 局部放大复检 OCR（零词表、零 LLM）。

所有修复走同一条证据链：**2× 放大复检 OCR 的分框结果**。

复检读不出线性图标（或读成低置信单字），却把真正的词读成高置信独立框。于是
"复检框里的高置信词"就是真值，"原文本里多出来的字"就是混进来的图标。

- `repair_icon_slots()`（A1）：同一 `x` 列 ≥3 行有图标槽位证据时，对起点仍在图标槽内
  的行复检**正文区**（切点用该行自己的首簇边界）；只有复检结果恰等于原文去掉首字符
  的后缀才剥前缀。汉字首字还要求"同列重复 ≥3 行"——字体偏淡被 OCR 丢掉的首字
  （`工艺建模` → `艺建模`）在像素上和图标无法区分，只能靠这个结构信号。
- `reclaim_fake_bitmap_cells()`（A2）：一行里的小切片按**水平邻近**聚成一格；该 x 区间
  在别的数据行里是"多词多字"的文本、而这一行只剩切片时，2× 复检若读出**同形**的词
  就驳回那几块假切片并把文本补回（`编辑亡删除` 的单元格就是这样恢复的）。
- `strip_interior_icons()`（A2）：格内夹在两个词群之间的孤立图标块，复检后摘掉。
- `repair_word_gaps()`（A3）：在行内"宽空白列"处把行切两半各自复检，左半是前缀（或
  右半是后缀）才补一个空格；拉丁↔拉丁的空格还要先用同行已被证实的 CJK↔拉丁 空格
  当标尺量过。

任何一条判据不满足都保持原样：宁可留脏字，也不误杀业务文案。
"""
from __future__ import annotations

import re
import tempfile
import time
from pathlib import Path
from typing import Callable

import numpy as np

#: 复检 OCR 的最大调用次数（单页）。超了就停：感知不能因为复检变慢。
MAX_RECHECK = 24
#: A3 候选缝上限（每页最多尝试的高置信宽缝数，与旧 OCR 调用预算同量级）。
MAX_RECHECK_GAPS = 120
#: A3 拼图批量复检的单页调用上限（每次调用可同时复检多个裁框，确定性封顶）。
MAX_A3_BATCH_CALLS = 12
#: A3 单页时间软上限（秒）：逼近即停止发起新批次，已证实的切口照常收口。
A3_SOFT_SECONDS = 10.0
#: 单页 A1~A3 复检总调用上限（跨阶段确定性封顶，A1/A2 先跑、A3 后用剩余预算）。
MAX_PAGE_REPAIR_CALLS = 40
#: 单页 A1~A3 复检总时间软上限（秒，从首次复检起算）：到点后新复检返回空结果，
#: 已完成的修复照常保留，不阻塞整页感知。
PAGE_REPAIR_SOFT_SECONDS = 13.5
#: 复检放大倍数（A1/A2/A3 统一口径）。
RECHECK_SCALE = 2
#: 拼图批量复检：裁框之间/四周的留白与单张拼图画布上限（像素）。
MONTAGE_GAP = 24
MONTAGE_MAX_WIDTH = 3200
MONTAGE_MAX_HEIGHT = 3600
#: 复检框的最小置信度与最少字数：低于这条线的多半是图标被读成的单字。
MIN_CONF = 0.75
MIN_CHARS = 2
#: 合法单驼峰专名：只有一个驼峰边界、首段短（品牌/技术名），不拆不加空格。
_CAMEL_TOKEN = re.compile(r"^[A-Za-z][a-z]{1,9}[A-Z][A-Za-z]*$")


def _norm(text: str) -> str:
    return re.sub(r"[\s\u00a0]+", "", str(text or ""))


def _crop_2x(image, box: list[int]):
    x, y, w, h = (int(v) for v in box)
    height, width = image.shape[:2]
    x0, y0 = max(0, x), max(0, y)
    x1, y1 = min(width, x + w), min(height, y + h)
    if x1 - x0 < 4 or y1 - y0 < 4:
        return None
    patch = image[y0:y1, x0:x1, :]
    return np.repeat(np.repeat(patch, RECHECK_SCALE, axis=0), RECHECK_SCALE, axis=1)


def _recheck(image, box: list[int], recheck: Callable | None) -> list[dict]:
    """对 box 做一次 2× 放大复检 OCR；坐标还原回原图空间。"""
    if recheck is None:
        return []
    patch = _crop_2x(image, box)
    if patch is None:
        return []
    x, y = int(box[0]), int(box[1])
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "recheck.png"
        try:
            from PIL import Image

            Image.fromarray(patch).save(path)
        except Exception:  # noqa: BLE001 - 没有 PIL 就跳过这一条复检
            return []
        results = recheck(str(path)) or []
    out: list[dict] = []
    for item in results:
        bbox = list(item.get("bbox") or [])
        if len(bbox) != 4:
            continue
        text = str(item.get("text") or "").strip()
        if not text:
            continue
        out.append(
            {
                "text": text,
                "box": [
                    x + int(bbox[0]) // RECHECK_SCALE,
                    y + int(bbox[1]) // RECHECK_SCALE,
                    max(1, int(bbox[2]) // RECHECK_SCALE),
                    max(1, int(bbox[3]) // RECHECK_SCALE),
                ],
                "confidence": float(item.get("confidence") or 0.0),
            }
        )
    out.sort(key=lambda row: (row["box"][1], row["box"][0]))
    return out


def _recheck_boxes(
    image,
    boxes: list[list[int]],
    recheck: Callable,
    *,
    call_budget: list[int] | None = None,
    deadline: float | None = None,
    gap: int = MONTAGE_GAP,
    max_width: int = MONTAGE_MAX_WIDTH,
    max_height: int = MONTAGE_MAX_HEIGHT,
) -> list[list[dict]]:
    """一次 OCR 批量复检多个裁框（2× 放大后拼成若干张图），结果坐标还原回原图。

    与逐框 `_recheck` 同一口径：每个裁框内仍按 2× 裁切、结果框 `x,y,w,h // 2`
    加回原框起点，最后按 `(y, x)` 排序。拼图用白底、留白隔开，避免行被合并；
    超出张数预算 / 时间软上限就干净收口（剩余裁框返回空结果，不抛错）。
    """
    results: list[list[dict]] = [[] for _ in boxes]
    patches: list[tuple[int, list[int], object]] = []
    for index, box in enumerate(boxes):
        if not isinstance(box, (list, tuple)) or len(box) != 4:
            continue
        patch = _crop_2x(image, box)
        if patch is not None:
            patches.append((index, [int(v) for v in box], patch))
    if not patches:
        return results
    # 单列竖排：每张裁框独占一行（横向并排会被 DBNet 的 unclip 横向扩张并成一行，
    # 整行 OCR 文本会串到相邻裁框上）。留白 `gap`，超限自动另起拼图批次。
    batches: list[list[tuple[int, list[int], object, int, int]]] = []
    current: list[tuple[int, list[int], object, int, int]] = []
    x = y = gap
    row_h = max_x = 0
    for index, box, patch in patches:
        ph, pw = int(patch.shape[0]), int(patch.shape[1])
        del pw
        if current and y + ph + gap > max_height:
            batches.append(current)
            current = []
            y = gap
        current.append((index, box, patch, gap, y))
        y += ph + gap
        row_h = max(row_h, ph)
        max_x = max(max_x, patch.shape[1])
    if current:
        batches.append(current)
    del row_h, max_x

    for batch in batches:
        if call_budget is not None and call_budget[0] <= 0:
            break
        if deadline is not None and time.monotonic() >= deadline:
            break
        width = max(item[3] + int(item[2].shape[1]) + gap for item in batch)
        height = max(item[4] + int(item[2].shape[0]) + gap for item in batch)
        canvas = np.full((height, width, 3), 255, dtype=np.uint8)
        regions: list[tuple[int, list[int], int, int, int, int]] = []
        for index, box, patch, px, py in batch:
            ph, pw = int(patch.shape[0]), int(patch.shape[1])
            canvas[py:py + ph, px:px + pw] = patch
            regions.append((index, box, px, py, pw, ph))
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "recheck_many.png"
            try:
                from PIL import Image

                Image.fromarray(canvas).save(path)
            except Exception:  # noqa: BLE001 - 没有 PIL 就跳过这一批
                continue
            if call_budget is not None:
                call_budget[0] -= 1
            found = recheck(str(path)) or []
        for item in found:
            bbox = list(item.get("bbox") or [])
            if len(bbox) != 4:
                continue
            text = str(item.get("text") or "").strip()
            if not text:
                continue
            cx = float(bbox[0]) + float(bbox[2]) / 2.0
            cy = float(bbox[1]) + float(bbox[3]) / 2.0
            for index, box, px, py, pw, ph in regions:
                if px <= cx <= px + pw and py <= cy <= py + ph:
                    lx = int(bbox[0]) - px
                    ly = int(bbox[1]) - py
                    results[index].append(
                        {
                            "text": text,
                            "box": [
                                box[0] + lx // RECHECK_SCALE,
                                box[1] + ly // RECHECK_SCALE,
                                max(1, int(bbox[2]) // RECHECK_SCALE),
                                max(1, int(bbox[3]) // RECHECK_SCALE),
                            ],
                            "confidence": float(item.get("confidence") or 0.0),
                        }
                    )
                    break
    for rows in results:
        rows.sort(key=lambda row: (row["box"][1], row["box"][0]))
    return results


def _words(found: list[dict]) -> list[dict]:
    """复检结果里"算得上真词"的框：置信度够、≥2 字。"""
    return [
        row
        for row in found
        if row["confidence"] >= MIN_CONF and len(_norm(row["text"])) >= MIN_CHARS
    ]


def _is_word_char(char: str) -> bool:
    """被当作图标摘掉的字符必须是 CJK/拉丁/数字：标点（`，` `·` `／`）不是图标。"""
    if not char:
        return False
    if char.isdigit() or char.isalpha():
        return True
    return 0x4E00 <= ord(char) <= 0x9FFF


def _is_subsequence(shorter: str, longer: str) -> bool:
    """shorter 的每个字按序出现在 longer 里（只允许删字，不允许改字/换序）。"""
    if not shorter:
        return False
    index = 0
    for char in longer:
        if index < len(shorter) and char == shorter[index]:
            index += 1
    return index == len(shorter)


def _flat_text_crop(image, box: list[int]) -> bool:
    """这格是不是"平底色 + 细笔画文字"：照片/彩色徽标会被挡在门外。"""
    x, y, w, h = (int(v) for v in box)
    height, width = image.shape[:2]
    patch = image[max(0, y):min(height, y + h), max(0, x):min(width, x + w), :]
    if patch.size == 0:
        return False
    flat = patch.reshape(-1, 3)
    colours, counts = np.unique(flat, axis=0, return_counts=True)
    bg = colours[int(counts.argmax())]
    delta = np.abs(flat.astype("int16") - bg.astype("int16")).max(axis=1)
    # 文字格：绝大多数像素贴着底色（±18 灰阶），只有字形是墨迹。
    # 照片没有这么集中的底色，这条就把真实图片列挡在外面。
    if float((delta <= 18).mean()) < 0.55:
        return False
    return float((delta > 28).mean()) < 0.45


def _ink_ratio(image, box: list[int]) -> float:
    x, y, w, h = (int(v) for v in box)
    height, width = image.shape[:2]
    patch = image[max(0, y):min(height, y + h), max(0, x):min(width, x + w), :]
    if patch.size == 0:
        return 0.0
    median = np.median(patch.reshape(-1, 3), axis=0)
    return float((np.abs(patch.astype("int16") - median).max(axis=2) > 28).mean())


def _ink_clusters(image, box: list[int]) -> tuple[list[tuple[int, int]], int]:
    """框内按列投影切墨迹簇；返回（簇列表, 行高）。行高取**行投影**。"""
    x, y, w, h = (int(v) for v in box)
    height, width = image.shape[:2]
    patch = image[max(0, y):min(height, y + h), max(0, x):min(width, x + w), :]
    if patch.size == 0:
        return [], 0
    median = np.median(patch.reshape(-1, 3), axis=0)
    ink_map = np.abs(patch.astype("int16") - median).max(axis=2) > 28
    cols = ink_map.sum(axis=0)
    if cols.max() <= 0:
        return [], 0
    filled = cols > max(1, int(cols.max() * 0.08))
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
    rows = np.where(ink_map.sum(axis=1) > 0)[0]
    line_h = int(rows.max() - rows.min() + 1) if rows.size else 0
    return clusters, line_h


def _icon_slot_columns(
    texts: list[dict],
    image,
    *,
    blob_of: Callable,
    evidence: Callable,
    tol: int = 8,
) -> dict[int, tuple[int, int]]:
    """建立"图标列"：列号 →（图标槽右界 x_icon1, 正文左对齐线 x_text）。

    一列要成立必须 ≥3 行有图标槽位证据（`leading_icon` 或像素证据），且这些行的
    正文起点足够集中。单行噪声（`K线图` 正文里的 K）构不成列。
    """
    columns: dict[int, list[int]] = {}
    for index, item in enumerate(texts):
        box = list(item.get("box") or [])
        if len(box) == 4:
            columns.setdefault(int(round(box[0] / tol)), []).append(index)
    slots: dict[int, tuple[int, int]] = {}
    for key, members in columns.items():
        starts: list[int] = []
        for index in members:
            item = texts[index]
            box = list(item.get("box") or [])
            blob = evidence(blob_of(image, box))
            if item.get("leading_icon") or blob:
                starts.append(box[0] + int((blob or {}).get("offset") or 0))
        if len(starts) < 3:
            continue
        icon_x1 = int(np.median(starts))
        slots[key] = (icon_x1, icon_x1 + 2)
    return slots


# ── A1：列表图标槽位对齐 + 行内 2× 复检剥前缀 ───────────────────────────


def repair_icon_slots(
    texts: list[dict],
    image,
    *,
    recheck: Callable | None = None,
    evidence: Callable | None = None,
    blob_of: Callable | None = None,
    tol: int = 8,
    batch: bool = False,
) -> int:
    """图标列里"框起点仍在图标槽内"的行：行内 2× 复检恰等于"去掉首字"的后缀才剥。

    覆盖任意单次误读（`8往来对象`、`血公共资源管理`、`品物理建模`…）：复检读不出
    图标、却能读出正文，于是"多出来的那个字"就是图标。
    """
    if image is None or not texts or recheck is None or evidence is None or blob_of is None:
        return 0
    slots = _icon_slot_columns(texts, image, blob_of=blob_of, evidence=evidence, tol=tol)
    if not slots:
        return 0
    # 同列同首字的行数：汉字开头的行**只有**在这一列里重复出现时才可能是图标误读。
    # 菜单项不会同列同首字，但"字体偏淡被 OCR 丢掉首字"（`工艺建模` → `艺建模`）在
    # 像素上和图标一模一样，只能靠这个结构信号区分。
    head_counts: dict[tuple[str, int], int] = {}
    for other in texts:
        raw = str(other.get("text") or "").strip()
        obox = list(other.get("box") or [])
        if not raw or len(obox) != 4:
            continue
        head_counts[(raw[0], int(round(obox[0] / tol)))] = (
            head_counts.get((raw[0], int(round(obox[0] / tol))), 0) + 1
        )
    fixed = 0
    budget = MAX_RECHECK
    pending: list[tuple[dict, str, str, list[int], int]] = []
    for item in texts:
        if budget <= 0:
            break
        box = list(item.get("box") or [])
        if len(box) != 4:
            continue
        slot = slots.get(int(round(box[0] / tol)))
        if slot is None:
            continue
        _icon_x1, text_x = slot
        text = str(item.get("text") or "").strip()
        if len(text) < 3 or item.get("prefix_stripped"):
            continue
        if box[0] >= text_x - 2:
            continue  # 起点已在正文列：不是图标槽
        tail = text[1:]
        if len(tail) < 2:
            continue
        head = text[0]
        # 图标只会被 OCR 读成词符（数字/字母/汉字）；货币符号 `¥￥$`、标点、箭头
        # 不是图标——`¥4.64` 被 2× 复检裁掉符号读成 `4.64` 时绝不能把价格符号剥掉。
        if not _is_word_char(head):
            continue
        if "\u4e00" <= head <= "\u9fff":
            if head_counts.get((head, int(round(box[0] / tol))), 0) < 3:
                continue  # 汉字首字且同列不重复：更像"OCR 丢了个字"，不是图标
        budget -= 1
        # 复检**正文区**，不是整框：整框里还带着图标，图标会被读成字（`8往来对象` 的
        # `8` 有时读成 `83`），把真字带偏。正文区读出来是 `物理建模` 才说明首字是图标；
        # 读出 `工艺建模`（= 原文）说明图标压根没进文本，不许剥。
        # 切点用**这一行自己的**首簇边界（`blob.offset`），不用列中位 `text_x`：
        # 中位偏右时会把首字的左半边切掉，OCR 于是读成 `艺建模`，白剥一个真字。
        blob = blob_of(image, box) or {}
        cut = int(blob.get("offset") or 0)
        if cut <= 0:
            cut = text_x - box[0]
        # 留 3px 左余量：正好贴着字形边缘切会把首字的抗锯齿边裁掉，OCR 于是丢字
        # （`工艺建模` 被读成 `艺建模`，白剥一个真字）。
        cut = max(0, min(cut - 3, box[2] - 4))
        text_box = [box[0] + cut, box[1], max(2, box[2] - cut), box[3]]
        pending.append((item, text, tail, text_box, text_x))
    if not pending:
        return 0
    if batch:
        found_rows = _recheck_boxes(
            image,
            [entry[3] for entry in pending],
            recheck,
            call_budget=[MAX_RECHECK],
        )
    else:
        found_rows = [_recheck(image, entry[3], recheck) for entry in pending]
    for (item, text, tail, _text_box, text_x), found in zip(pending, found_rows):
        joined = _norm(
            "".join(_norm(row["text"]) for row in _words(found))
        )
        if joined != _norm(tail):
            continue
        if joined == _norm(text):
            continue  # 正文区读出来就是原文：图标没进文本，不许剥
        box = list(item.get("box") or [])
        item["text"] = tail
        item["leading_icon"] = True
        item["box"] = [text_x, box[1], max(2, box[0] + box[2] - text_x), box[3]]
        fixed += 1
    return fixed


# ── A2：同列跨行一致性 → 缺格补文 + 中缀图标隔离 + 假位图驳回 ───────────


def _row_key(box: list[int]) -> int:
    return int(round((int(box[1]) + int(box[3]) / 2.0) / 6.0))


def _row_groups(texts: list[dict]) -> dict[int, list[dict]]:
    """按 y 中位分组成"行"：同组至少 3 段文字才算数据行（标题/单标签行不算）。"""
    rows: dict[int, list[dict]] = {}
    for item in texts:
        box = list(item.get("box") or [])
        if len(box) == 4:
            rows.setdefault(_row_key(box), []).append(item)
    return rows


def _column_cells(
    window: tuple[int, int], rows: dict[int, list[dict]]
) -> tuple[dict[int, list[dict]], float]:
    """列窗口内有文字的"行 → 该行的词列表"，以及该列的中位字高。"""
    x0, x1 = window
    cells: dict[int, list[dict]] = {}
    heights: list[int] = []
    for key, members in rows.items():
        inside = [
            m
            for m in members
            if x0 <= m["box"][0] + m["box"][2] / 2.0 <= x1
        ]
        if not inside:
            continue
        cells[key] = inside
        heights.extend(int(m["box"][3]) for m in inside)
    return cells, (float(np.median(heights)) if heights else 0.0)


def _slice_groups(assets: list[dict], line_h: float) -> list[tuple[int, list[dict]]]:
    """把"小切片"聚成"同一格里的图标片"：**先按行，再按水平邻近**。

    一行里往往有好几列各自带小图标（状态标、按钮图标）。只按行分组会把整行并成
    一大块（p4 上从 x=1144 一直并到 2457），复检就变成"整行扫一遍"，什么也验不出来。
    同一格内的图标之间只隔几个像素，跨列的距离远大于字高，按 `1.2×字高` 切就够了。
    """
    by_row: dict[int, list[dict]] = {}
    for asset in assets:
        box = list(asset.get("box") or [])
        if len(box) != 4:
            continue
        if box[2] > 300 or (line_h > 0 and box[3] > line_h * 2.6):
            continue  # 照片/大图不是图标片
        if str(asset.get("kind") or "") in {"illustration", "logo", "photo"}:
            continue  # 插画/品牌 logo 是确定的真实图片，不参与驳回
        by_row.setdefault(_row_key(box), []).append(asset)
    reach = max(24.0, line_h * 1.2)
    groups: list[tuple[int, list[dict]]] = []
    for key, members in sorted(by_row.items()):
        members.sort(key=lambda a: int(a["box"][0]))
        cluster: list[dict] = []
        cluster_end = None
        for asset in members:
            x0 = int(asset["box"][0])
            x1 = x0 + int(asset["box"][2])
            if cluster and cluster_end is not None and x0 - cluster_end <= reach:
                cluster.append(asset)
                cluster_end = max(cluster_end, x1)
            else:
                if cluster:
                    groups.append((key, cluster))
                cluster, cluster_end = [asset], x1
        if cluster:
            groups.append((key, cluster))
    return [item for item in groups if item[1]]


def reclaim_fake_bitmap_cells(
    texts: list[dict],
    assets: list[dict],
    image,
    *,
    recheck: Callable | None = None,
) -> dict:
    """同列跨行结构不一致的格：同列多数行是文本，个别行被切成图标片 → 驳回并补文。

    触发条件（全部是几何/结构，零词表）：

    1. 取"小切片"（宽 ≤300、高 ≤2.6×字高）按行分组成"被切片占据的行"；
       **格框 = 该行这几块切片的并集**（不靠列窗口：操作列第 2 行自己没有文字，
       它参与不了建列；而图标 x0 又会把列窗口切碎，`删除` 会被切到窗外面）；
    2. 同列跨行一致性：该 x 区间在**别的数据行**里被文字占据的占
       （文本行 + 本行）≥ 60%，且至少 1 行是"多词多字"的文本行（模板来源）。
       真实图片列（商品图 / 车图 / 头像 / 品牌 logo）**每一行都是切片、一行文字
       都没有**，拿不到模板，这条天然把它们挡在外面；
    3. 该格是"平底色 + 细笔画"（`_flat_text_crop`）：照片/彩色徽标过不了；
    4. 2× 复检在该格里读出 ≥2 个高置信词，且**词数与每词字数与同列模板完全同形**
       （`编辑 删除` 的模板就是 [2,2]）—— 碎字（`口` / `丁艺`）进不来；
    5. 该行还没有同样文案。

    满足则把复检文本写回 `texts`、并驳回被它覆盖的切片（同一片像素不能又当图又当字）。
    返回 `{"cells": 补回格数, "assets": 驳回切片数, "boxes": [补回框]}`。
    """
    out = {"cells": 0, "assets": 0, "boxes": []}
    if image is None or not texts or not assets or recheck is None:
        return out
    # 行锚点按 ≥2 段文字算：数据表里有的行只有两三个格子（`编号 + 名称`），
    # 门槛定在 3 会把它们整行漏掉，离群格就永远没有行带可对。
    rows = {key: members for key, members in _row_groups(texts).items() if len(members) >= 2}
    if not rows:
        return out
    heights = [int(m["box"][3]) for members in rows.values() for m in members]
    line_h = float(np.median(heights)) if heights else 0.0
    groups = _slice_groups(assets, line_h)
    if not groups:
        return out
    budget = MAX_RECHECK
    for key, group in groups:
        if budget <= 0:
            break
        members = rows.get(key)
        if not members:
            continue  # 这一行没有别的文字锚点，不敢断定它是数据格
        union_x0 = min(int(a["box"][0]) for a in group)
        union_x1 = max(int(a["box"][0] + a["box"][2]) for a in group)
        # 同列跨行：该 x 区间在别的数据行里被文字占据的行数
        text_rows: list[list[dict]] = []
        for other_key, other in rows.items():
            if other_key == key:
                continue
            if any(
                max(
                    0,
                    min(union_x1, m["box"][0] + m["box"][2]) - max(union_x0, m["box"][0]),
                )
                >= min(m["box"][2], union_x1 - union_x0) * 0.5
                for m in other
            ):
                text_rows.append(other)
        if not text_rows:
            continue
        if len(text_rows) / float(len(text_rows) + 1) < 0.6:
            continue  # 同列多数行都被切片占据 → 这是图片列
        template = None
        for other in text_rows:
            for member in other:
                words = [w for w in str(member.get("text") or "").split() if w]
                if len(words) < 2:
                    continue
                shape = sorted(len(_norm(w)) for w in words)
                if min(shape) < 2:
                    continue
                if template is None or len(shape) > len(template):
                    template = shape
        if not template:
            continue  # 同列没有"多词多字"的文本模板：不猜
        band_top = min(int(m["box"][1]) for m in members)
        band_bottom = max(int(m["box"][1] + m["box"][3]) for m in members)
        cell = [
            union_x0,
            min(band_top, min(int(a["box"][1]) for a in group)),
            max(2, union_x1 - union_x0),
            max(int(a["box"][3]) for a in group),
        ]
        cell[3] = max(cell[3], band_bottom - cell[1])
        # 这一格已经有文字（`新建`/`删除` 的图标是独立切片、字是另一条 OCR）：
        # 再补一遍只会把同一句话写两次。
        if any(
            max(0, min(cell[0] + cell[2], m["box"][0] + m["box"][2]) - max(cell[0], m["box"][0]))
            >= cell[2] * 0.35
            for m in members
        ):
            continue
        if _ink_ratio(image, cell) < 0.02 or not _flat_text_crop(image, cell):
            continue
        budget -= 1
        words: list[dict] = []
        for candidate in (cell, _pad_box(cell)):
            found = _recheck(image, candidate, recheck)
            kept = [
                row
                for row in found
                if row["confidence"] >= 0.9
                and len(_norm(row["text"])) >= 2
                and row["box"][0] >= cell[0] - 8
                and row["box"][0] + row["box"][2] <= cell[0] + cell[2] + 8
            ]
            if len(kept) < 2:
                continue
            kept.sort(key=lambda row: row["box"][0])
            # 与同列正常行**同形**才算这一格的内容；碎片（`口` / `亡删除`）形状对不上
            if sorted(len(_norm(row["text"])) for row in kept) == template:
                words = kept
                break
        if not words:
            continue
        text = " ".join(row["text"].strip() for row in words)
        if any(_norm(text) == _norm(m.get("text")) for m in members):
            continue
        texts.append({"text": text, "box": cell, "recovered": True})
        out["boxes"].append(cell)
        out["cells"] += 1
        out["assets"] += drop_cell_duplicate_assets(assets, [cell])
    return out


def drop_cell_duplicate_assets(
    assets: list[dict], recovered_boxes: list[list[int]]
) -> int:
    """驳回"已经补回文字"的格子上那几块切片：同一片像素不能既当图又当字。"""
    if not recovered_boxes:
        return 0
    dropped = 0
    for asset in list(assets):
        box = list(asset.get("box") or [])
        if len(box) != 4:
            continue
        ax0, ay0, ax1, ay1 = box[0], box[1], box[0] + box[2], box[1] + box[3]
        area = max(1, box[2] * box[3])
        for target in recovered_boxes:
            tx0, ty0 = target[0], target[1]
            tx1, ty1 = tx0 + target[2], ty0 + target[3]
            overlap = max(0, min(ax1, tx1) - max(ax0, tx0)) * max(
                0, min(ay1, ty1) - max(ay0, ty0)
            )
            if overlap / area >= 0.6:
                assets.remove(asset)
                dropped += 1
                break
    return dropped


def strip_interior_icons(
    texts: list[dict],
    image,
    *,
    recheck: Callable | None = None,
    min_chars: int = 4,
) -> int:
    """同格 2× 复检把词读成多个独立框、且原文只是"多夹了一个字"时，摘掉那个字。

    `编辑亡删除` → 复检给 `编辑`/`删除`（高置信），`编辑删除` 是原文的**保序子序列**，
    且被删的字在原图里两侧都有图标级空白 → 改写为 `编辑 删除`。
    首字被删（`5款可选`）不在此列：那是 A1 的职责，需要列槽证据。
    """
    if image is None or not texts or recheck is None:
        return 0
    fixed = 0
    budget = MAX_RECHECK
    for item in texts:
        if budget <= 0:
            break
        text = str(item.get("text") or "").strip()
        box = list(item.get("box") or [])
        if len(box) != 4 or len(text) < min_chars or " " in text:
            continue
        # 带标点的串直接跳过：`价目牌·88个模型`、`￥0.0232` 这类串里"掉一个字符"
        # 多半是 OCR 丢标点，不是图标；操作格（`编辑亡删除`）本身没有标点。
        if any(not _is_word_char(char) for char in text):
            continue
        clusters, line_h = _ink_clusters(image, box)
        if line_h <= 0 or len(clusters) < 3:
            continue
        if not any(
            clusters[position][1] - clusters[position][0] <= line_h * 1.15
            and min(
                clusters[position][0] - clusters[position - 1][1],
                clusters[position + 1][0] - clusters[position][1],
            )
            >= max(3, int(line_h * 0.25))
            for position in range(1, len(clusters) - 1)
        ):
            continue
        budget -= 1
        words = _words(_recheck(image, box, recheck))
        if len(words) < 1:
            continue
        joined = "".join(_norm(row["text"]) for row in words)
        if not _is_subsequence(joined, _norm(text)):
            continue
        if len(joined) >= len(_norm(text)):
            continue
        # 只认"恰好摘掉 1 个汉字"：`编辑亡删除` 的 `亡`。标点、数字、货币符号掉下来
        # 都不是图标（`￥0.0232` → `23`、`共2条数据` → `条数据` 就是这么误伤的）。
        dropped = [char for char in _norm(text) if char not in set(_norm(joined))]
        if len(dropped) != 1 or not ("\u4e00" <= dropped[0] <= "\u9fff"):
            continue
        clusters, line_h = _ink_clusters(image, box)
        if line_h <= 0 or len(clusters) < 3:
            continue
        isolated = any(
            clusters[position][1] - clusters[position][0] <= line_h * 1.15
            and min(
                clusters[position][0] - clusters[position - 1][1],
                clusters[position + 1][0] - clusters[position][1],
            )
            >= max(3, int(line_h * 0.25))
            for position in range(1, len(clusters) - 1)
        )
        if not isolated:
            continue
        item["text"] = " ".join(row["text"] for row in words)
        item["interior_icon"] = True
        fixed += 1
    return fixed


# ── A3：行内"宽空白列" + 词符序列自证补空格 ─────────────────────────────

#: 行宽空白列的判据：既要是"真实词间距量级"，又要明显大于本行的字偶微缝。
#: `0.35×字高` 是词间距下限；`2.5×本行中位缝` 用来挡住窄字号下把字偶缝当空格。
GAP_RATIO_OF_LINE = 0.35
GAP_RATIO_OF_MEDIAN = 2.5
#: 窄缝档（中英之间那种 ~0.25em 的空隙）：像素证据弱，必须左右两侧切口**完全一致**。
GAP_RATIO_OF_LINE_WEAK = 0.22
#: 缝太宽（≥0.8×字高，约一个全角）就不是"一个空格"了：破折号/分隔线/多空格，
#: 一律不动（`StarRC——三个工具` 的 `——` 就落在这条线上）。
GAP_RATIO_OF_LINE_MAX = 0.8
#: 拉丁↔拉丁的空格必须"同行有标定"：先有一个被证实的 CJK↔拉丁 空格（汉字是
#: 全宽字形、侧边距≈0，那种缝只可能是空格），再用它的宽度当标尺，放宽 0.55~1.8 倍。
#: 没有标尺就不动——`秦PLUS` / `ctrl+k` 里 `L|U`、`r|l` 的缝和真空格一样宽，只能靠标尺区分。
ANCHOR_LOW = 0.55
ANCHOR_HIGH = 1.8


def _has_latin(text: str) -> bool:
    return any(ch.isascii() and ch.isalpha() for ch in text)


def _char_class(char: str) -> str:
    if not char:
        return "none"
    if char.isdigit():
        return "digit"
    if char.isascii() and char.isalpha():
        return "latin"
    if 0x4E00 <= ord(char) <= 0x9FFF:
        return "cjk"
    return "other"


def _word_seq(text: str) -> tuple[str, list[int]]:
    """只留"词符"（CJK/拉丁/数字）的字符序列，以及每个字符在原文里的下标。

    复检与原文比对时必须忽略标点与空格：RapidOCR 会把 ASCII 引号读成全角引号、
    漏掉句读，但词符是稳的。插入位置按词符序列定，再映射回原文下标。
    """
    chars: list[str] = []
    index: list[int] = []
    for position, char in enumerate(text):
        if _is_word_char(char) and char.isalnum():
            chars.append(char)
            index.append(position)
    return "".join(chars), index


def _pad_box(box: list[int]) -> list[int]:
    """复检框加竖直余量：字形上下被裁掉时 RapidOCR 会把 `等到` 读成 `金`。"""
    x, y, w, h = (int(v) for v in box)
    pad = max(2, min(8, int(round(h * 0.18))))
    return [x, y - pad, max(2, w), h + 2 * pad]


def _wide_gaps(image, box: list[int]) -> tuple[list[tuple[int, int, bool]], int]:
    """行内"宽空白列"的像素区间（相对框左缘），以及它是否达到"宽缝"档。"""
    clusters, line_h = _ink_clusters(image, box)
    if line_h <= 0 or len(clusters) < 2:
        return [], line_h
    gaps = [
        (int(clusters[i][1]), int(clusters[i + 1][0]))
        for i in range(len(clusters) - 1)
    ]
    widths = [end - start for start, end in gaps]
    # "本行中位缝"只在缝够多时才有统计意义：一行只有一两段墨迹时，中位数就是那条
    # 缝本身，会把阈值反推高、把真词间距全挡掉。
    median_gap = float(np.median(widths)) if len(widths) >= 3 else 0.0
    threshold = max(
        GAP_RATIO_OF_LINE * line_h,
        GAP_RATIO_OF_MEDIAN * median_gap,
        3.0,
    )
    ceiling = GAP_RATIO_OF_LINE_MAX * line_h
    wide = [
        (start, end, (end - start) >= threshold)
        for start, end in gaps
        if min(threshold, GAP_RATIO_OF_LINE_WEAK * line_h) <= (end - start) <= ceiling
    ]
    wide.sort(key=lambda item: item[1] - item[0], reverse=True)
    return wide, line_h


def _half_text(image, box: list[int], recheck: Callable) -> str:
    """复检半段并拼成词符序列；任何一框低于 0.9 就当这次没读到。"""
    found = _recheck(image, box, recheck)
    if not found or any(row["confidence"] < 0.9 for row in found):
        return ""
    ordered = sorted(found, key=lambda row: row["box"][0])
    return _norm_letters("".join(row["text"] for row in ordered))


def _norm_letters(text: str) -> str:
    seq, _index = _word_seq(text)
    return seq


def _apply_gaps(
    item: dict,
    image,
    recheck: Callable,
    budget: list[int],
    *,
    strong_tier: bool,
    max_gaps_per_line: int,
) -> bool:
    """对一行做"宽空白列 → 半段自证 → 补空格"，只处理指定档位的缝。"""
    text = str(item.get("text") or "").strip()
    box = list(item.get("box") or [])
    if len(box) != 4 or len(text) < 4 or not _has_latin(text):
        return False
    if "://" in text or "@" in text or "\\" in text:
        return False
    wide, line_h = _wide_gaps(image, box)
    if not wide or line_h <= 0:
        return False
    seq, raw_index = _word_seq(text)
    if len(seq) < 4:
        return False
    found_gaps: list[tuple[int, int, set[str]]] = []  # (插入下标, 缝宽, 边界类型)
    used = 0
    for start, end, strong in wide:
        if budget[0] <= 0 or used >= max_gaps_per_line:
            break
        if strong != strong_tier:
            continue
        if start < 2 or box[2] - end < 2:
            continue
        used += 1
        left_box = [box[0], box[1], start, box[3]]
        right_box = [box[0] + end, box[1], max(2, box[2] - end), box[3]]
        cut_left = 0
        for candidate in (left_box, _pad_box(left_box)):
            budget[0] -= 1
            left = _half_text(image, candidate, recheck)
            if 2 <= len(left) < len(seq) and seq.startswith(left):
                cut_left = len(left)
                break
        cut_right = 0
        # 宽缝只需一侧；窄缝必须两侧切口**完全一致**（中英之间 ~0.25em 的空隙也可能是
        # 破折号/字偶缝，单侧证据不够）。
        if strong or not cut_left:
            for candidate in (right_box, _pad_box(right_box)):
                budget[0] -= 1
                right = _half_text(image, candidate, recheck)
                if 2 <= len(right) < len(seq) and seq.endswith(right):
                    cut_right = len(seq) - len(right)
                    break
        if cut_left and cut_right and cut_left != cut_right:
            continue  # 两侧切口对不上：这一刀不干净
        if not strong and not (cut_left and cut_right):
            continue
        cut = cut_left or cut_right
        if not cut or cut < 2 or len(seq) - cut < 2:
            continue
        boundary = {_char_class(seq[cut - 1]), _char_class(seq[cut])}
        if "digit" in boundary:
            continue  # 版本号 / 编号内部不插空格
        if not (boundary == {"cjk", "latin"} or boundary == {"latin"}):
            continue  # 标点侧、CJK↔CJK 不动
        # 切口落在原文哪两个字符之间：中间夹着标点（`corner（rc_worst`）说明这里是
        # **括号/引号里的一份新词**，不是漏了空格；已经空着就是补过了，不再插。
        between = text[raw_index[cut - 1] + 1: raw_index[cut]]
        if between.strip():
            continue
        if " " in between:
            continue
        found_gaps.append((raw_index[cut], end - start, boundary))
    if not found_gaps:
        return False
    anchors = [
        width
        for _pos, width, boundary in found_gaps
        if boundary == {"cjk", "latin"}
    ] + list(item.get("_space_anchor") or [])
    insertions = []
    for position, width, boundary in found_gaps:
        if boundary == {"cjk", "latin"}:
            insertions.append(position)
        elif boundary == {"latin"}:
            if any(ANCHOR_LOW * a <= width <= ANCHOR_HIGH * a for a in anchors):
                insertions.append(position)
    if not insertions:
        return False
    if anchors:
        item["_space_anchor"] = anchors[:4]
    for position in sorted(set(insertions), reverse=True):
        text = text[:position] + " " + text[position:]
    item["text"] = text
    item["word_gap_fixed"] = True
    return True


def _half_sequence(found: list[dict]) -> str:
    """从已复检的框列表拼半段词符序列；任一框低于 0.9 视为这次没读到。"""
    if not found or any(row["confidence"] < 0.9 for row in found):
        return ""
    ordered = sorted(found, key=lambda row: row["box"][0])
    return _norm_letters("".join(row["text"] for row in ordered))


def _plausible_boundary(text: str, item: dict) -> bool:
    """轻量文本预筛：整行没有任何可能被补空格的相邻词符边界就跳过。

    强缝只接受 CJK↔拉丁（无需标尺）或拉丁↔拉丁（须同行已有 CJK↔拉丁空格作标尺）。
    纯拉丁/纯数字行（`YOURNECKBREAK`、`ctrl+k`）连标尺都拿不到，提前跳过省掉
    无效复检调用；符号/空白隔开的边界不算候选。
    """
    seq, raw = _word_seq(text)
    has_cross = False
    has_latin = False
    for index in range(1, len(seq)):
        if raw[index] != raw[index - 1] + 1:
            continue
        pair = {_char_class(seq[index - 1]), _char_class(seq[index])}
        if pair == {"cjk", "latin"}:
            has_cross = True
        elif pair == {"latin"}:
            has_latin = True
    if has_cross:
        return True
    return has_latin and bool(item.get("_space_anchor"))


def _repair_word_gaps_batch(
    texts: list[dict],
    image,
    recheck: Callable,
    *,
    max_gaps_per_line: int = 6,
) -> int:
    """A3 批量版：先拼图批量复检左右半段，再按同一自证规则补空格。"""
    started = time.monotonic()
    deadline = started + A3_SOFT_SECONDS
    call_budget = [MAX_A3_BATCH_CALLS]
    gap_budget = MAX_RECHECK_GAPS
    candidates: list[dict] = []
    for item in texts:
        text = str(item.get("text") or "").strip()
        box = list(item.get("box") or [])
        if len(box) != 4 or len(text) < 4 or not _has_latin(text):
            continue
        if "://" in text or "@" in text or "\\" in text:
            continue
        if not _plausible_boundary(text, item):
            continue
        wide, line_h = _wide_gaps(image, box)
        if not wide or line_h <= 0:
            continue
        seq, raw_index = _word_seq(text)
        if len(seq) < 4:
            continue
        picked: list[dict] = []
        used = 0
        for start, end, strong in wide:
            if used >= max_gaps_per_line or gap_budget <= 0:
                break
            if not strong:
                continue
            if start < 2 or box[2] - end < 2:
                continue
            used += 1
            gap_budget -= 1
            left_box = [box[0], box[1], start, box[3]]
            right_box = [box[0] + end, box[1], max(2, box[2] - end), box[3]]
            picked.append(
                {
                    "start": start,
                    "end": end,
                    "width": end - start,
                    "left": [left_box, _pad_box(left_box)],
                    "right": [right_box, _pad_box(right_box)],
                }
            )
        if picked:
            candidates.append(
                {"item": item, "seq": seq, "raw_index": raw_index, "gaps": picked}
            )
    if not candidates:
        for item in texts:
            item.pop("_space_anchor", None)
        return 0

    # 三轮自适应批量复检（宽缝只需一侧自证）：
    #   ① 全部候选缝的左半原框；② 左半原框没证成的，再把「左半加余量 + 右半原框」
    #   合进同一批；③ 仍没证成的，再试「右半加余量」。失败样本才进入下一轮，避免
    #   把四倍裁框都塞进 OCR。
    half_results: dict[tuple[int, int, str, int], str] = {}

    def _run_batch(specs: list[tuple[int, int, str, int, list[int]]]) -> None:
        if not specs:
            return
        boxes = [spec[4] for spec in specs]
        found = _recheck_boxes(
            image, boxes, recheck, call_budget=call_budget, deadline=deadline
        )
        for spec, rows in zip(specs, found):
            half_results[(spec[0], spec[1], spec[2], spec[3])] = _half_sequence(rows)

    def _left_ok(ci: int, gi: int, seq: str, variants: int) -> int:
        for vi in range(variants):
            left = half_results.get((ci, gi, "L", vi), "")
            if 2 <= len(left) < len(seq) and seq.startswith(left):
                return len(left)
        return 0

    def _right_ok(ci: int, gi: int, seq: str, variants: int, start: int) -> int:
        for vi in range(start, variants):
            right = half_results.get((ci, gi, "R", vi), "")
            if 2 <= len(right) < len(seq) and seq.endswith(right):
                return len(seq) - len(right)
        return 0

    first_batch: list[tuple[int, int, str, int, list[int]]] = []
    for ci, cand in enumerate(candidates):
        for gi, gap in enumerate(cand["gaps"]):
            first_batch.append((ci, gi, "L", 0, gap["left"][0]))
    _run_batch(first_batch)

    second_batch: list[tuple[int, int, str, int, list[int]]] = []
    for ci, cand in enumerate(candidates):
        for gi, gap in enumerate(cand["gaps"]):
            if _left_ok(ci, gi, cand["seq"], 1):
                continue
            second_batch.append((ci, gi, "L", 1, gap["left"][1]))
            second_batch.append((ci, gi, "R", 0, gap["right"][0]))
    _run_batch(second_batch)

    third_batch: list[tuple[int, int, str, int, list[int]]] = []
    for ci, cand in enumerate(candidates):
        for gi, gap in enumerate(cand["gaps"]):
            seq = cand["seq"]
            if _left_ok(ci, gi, seq, 2):
                continue
            if _right_ok(ci, gi, seq, 1, 0):
                continue
            third_batch.append((ci, gi, "R", 1, gap["right"][1]))
    _run_batch(third_batch)

    fixed = 0
    for ci, cand in enumerate(candidates):
        item = cand["item"]
        seq = cand["seq"]
        raw_index = cand["raw_index"]
        text = str(item.get("text") or "").strip()
        found_gaps: list[tuple[int, int, set[str]]] = []
        for gi, gap in enumerate(cand["gaps"]):
            cut = _left_ok(ci, gi, seq, len(gap["left"]))
            if not cut:
                cut = _right_ok(ci, gi, seq, len(gap["right"]), 0)
            if not cut or cut < 2 or len(seq) - cut < 2:
                continue
            boundary = {_char_class(seq[cut - 1]), _char_class(seq[cut])}
            if "digit" in boundary:
                continue
            if not (boundary == {"cjk", "latin"} or boundary == {"latin"}):
                continue
            between = text[raw_index[cut - 1] + 1:raw_index[cut]]
            if between.strip():
                continue
            if " " in between:
                continue
            found_gaps.append((raw_index[cut], gap["width"], boundary))
        if not found_gaps:
            continue
        anchors = [
            width
            for _pos, width, boundary in found_gaps
            if boundary == {"cjk", "latin"}
        ] + list(item.get("_space_anchor") or [])
        insertions = []
        for position, width, boundary in found_gaps:
            if boundary == {"cjk", "latin"}:
                insertions.append(position)
            elif boundary == {"latin"}:
                if any(ANCHOR_LOW * a <= width <= ANCHOR_HIGH * a for a in anchors):
                    insertions.append(position)
        if not insertions:
            continue
        if anchors:
            item["_space_anchor"] = anchors[:4]
        for position in sorted(set(insertions), reverse=True):
            text = text[:position] + " " + text[position:]
        item["text"] = text
        item["word_gap_fixed"] = True
        fixed += 1
    for item in texts:
        item.pop("_space_anchor", None)
    return fixed


def repair_word_gaps(
    texts: list[dict],
    image,
    *,
    recheck: Callable | None = None,
    max_gaps_per_line: int = 6,
    batch: bool = False,
) -> int:
    """行内宽空白列 + 半段复检"自证"，才补回一个空格。

    为什么不用"复检拆出的词框"当判据：DBNet 按**行**检框，2× 下整行往往仍只有
    一个框，于是旧实现 0 触发。

    为什么不用"按像素位置等比推算字下标"：同一行里 CJK 宽、拉丁窄，等比推算会
    偏一两个字符，把空格插到词中间。

    自证方式：在每个宽空白列处把行切成左右两半各自复检。只要**左半的词符序列是
    原文的前缀**（或**右半是原文的后缀**），切口就是真实词边界，插入下标由字符串
    长度精确得出 —— 不推算、不猜。OCR 漏标点/引号归一化都不影响词符序列。

    证据只走**高置信宽缝**（`>=0.35×字高` 且不大于 `0.8×字高`）：旧实现里的窄缝档
    单侧切口永远对不上两侧一致、从未产生有效修复，v2.8.1 起直接剪掉，不再空白
    烧复检预算；批量路径按「左半原框 → 左半加余量+右半原框 → 右半加余量」三轮
    自适应复检，失败样本才进入下一轮。

    护栏（任一不满足就一个字都不动）：
    - 切口两侧都必须是 ≥2 个词符的真词（单字符前缀 `Q` 一律拒绝）；
    - 边界类型必须是 CJK↔拉丁 或 拉丁↔拉丁（标点侧、数字侧不动）；
    - 含 URL / 邮箱 / 反斜杠转义的串整条跳过；单驼峰专名（`DeepSeek`/`JavaScript`/…）
      在原图里本来就没有宽空白，像素层就过不了第一关。
    - `batch=True` 时把全部候选半段拼图批量复检（单页调用封顶 + 时间软上限），
      证据判据与逐条复检完全一致；默认 `batch=False` 保持逐框路径（单测桩用）。
    """
    if image is None or not texts or recheck is None:
        return 0
    if batch:
        return _repair_word_gaps_batch(
            texts, image, recheck, max_gaps_per_line=max_gaps_per_line
        )
    budget = [MAX_RECHECK_GAPS]
    fixed = 0
    for item in texts:
        if budget[0] <= 0:
            break
        if _apply_gaps(
            item,
            image,
            recheck,
            budget,
            strong_tier=True,
            max_gaps_per_line=max_gaps_per_line,
        ):
            fixed += 1
    for item in texts:
        item.pop("_space_anchor", None)
    return fixed
