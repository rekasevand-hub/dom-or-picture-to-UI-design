# -*- coding: utf-8 -*-
"""v2.8.0 上游感知层：列几何不变量 + 2× 局部放大复检 OCR（零词表、零 LLM）。

所有修复走同一条证据链：**2× 放大复检 OCR 的分框结果**。

复检读不出线性图标（或读成低置信单字），却把真正的词读成高置信独立框。于是
"复检框里的高置信词"就是真值，"原文本里多出来的字"就是混进来的图标。

- `repair_icon_slots()`（A1）：同一 `x` 列 ≥3 行有图标槽位证据时，对起点仍在图标槽内
  的行做行内复检；只有复检结果恰等于原文本去掉首字符的后缀才剥前缀。
- `repair_missing_cells()`（A2）：按**其它行**建立的列窗口，找"本行缺格但格内有墨迹"
  的数据格，复检后把文本补回表格；`strip_interior_icons()` 再按复检框把夹在词群之间
  的孤立图标摘掉（`编辑亡删除` → `编辑 删除`）。
- `repair_word_gaps()`（A3）：复检必须拆出 ≥2 个独立词框、每框 ≥2 字、词间空白
  ≥0.35×字高，且拼回去与原文逐字一致，才补一个空格。

任何一条判据不满足都保持原样：宁可留脏字，也不误杀业务文案。
"""
from __future__ import annotations

import re
import tempfile
from pathlib import Path
from typing import Callable

import numpy as np

#: 复检 OCR 的最大调用次数（单页）。超了就停：感知不能因为复检变慢。
MAX_RECHECK = 24
#: 缺格补文开关：RapidOCR 窄条碎片不可靠，默认关（详见 `repair_missing_cells`）。
RECOVER_MISSING_CELLS = False
#: 复检放大倍数（A1/A2/A3 统一口径）。
RECHECK_SCALE = 2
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
    fixed = 0
    budget = MAX_RECHECK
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
        budget -= 1
        joined = _norm(
            "".join(_norm(row["text"]) for row in _words(_recheck(image, box, recheck)))
        )
        if joined != _norm(tail):
            continue
        item["text"] = tail
        item["leading_icon"] = True
        item["box"] = [text_x, box[1], max(2, box[0] + box[2] - text_x), box[3]]
        fixed += 1
    return fixed


# ── A2：同列跨行一致性 → 缺格补文 + 中缀图标隔离 + 假位图驳回 ───────────


def _row_key(box: list[int]) -> int:
    return int(round((int(box[1]) + int(box[3]) / 2.0) / 6.0))


def _column_windows(texts: list[dict], tol: int = 24) -> list[tuple[int, int]]:
    """用**所有行**的左边界建立列：列窗口 = [本列起点-4, 下一列起点-6]。

    下一列太远时窗口最多取 260px：数据表的操作列常常只有一两枚按钮，
    拉到整行最右会把后面的空白也算进来。
    """
    starts: list[int] = []
    for item in texts:
        box = list(item.get("box") or [])
        if len(box) == 4:
            starts.append(int(box[0]))
    starts.sort()
    groups: list[list[int]] = []
    for value in starts:
        if groups and value - groups[-1][-1] <= tol:
            groups[-1].append(value)
        else:
            groups.append([value])
    # 至少 2 行同一起点才算一列（单行噪声不成列）
    columns = [int(np.median(group)) for group in groups if len(group) >= 2]
    windows: list[tuple[int, int]] = []
    for index, start_x in enumerate(columns):
        nxt = columns[index + 1] if index + 1 < len(columns) else None
        end_x = start_x + 260 if nxt is None else min(nxt - 6, start_x + 260)
        if end_x - start_x >= 24:
            windows.append((start_x - 4, end_x))
    return windows


def repair_missing_cells(
    texts: list[dict],
    image,
    *,
    recheck: Callable | None = None,
    flat_test: Callable | None = None,
    recovered_boxes: list[list[int]] | None = None,
) -> int:
    """数据行里"列窗口内没有文字、却有平底色墨迹"的格子：2× 复检后补回文本。

    列窗口来自其它行（同列跨行对齐），不依赖表格模型；真实图片列进不来——
    照片不是平底色，`_flat_text_crop` 直接挡掉。
    """
    # **默认关闭**：RapidOCR 在窄条上会给出高置信碎片（`丁艺建模`/`06`/`主来`），
    # 补进设计树比留空格子更糟。开它需要先有一个可靠的分词器，见待办。
    if not RECOVER_MISSING_CELLS:
        return 0
    if image is None or not texts or recheck is None:
        return 0
    flat_test = flat_test or _flat_text_crop
    windows = _column_windows(texts)
    if not windows:
        return 0
    rows: dict[int, list[dict]] = {}
    for item in texts:
        box = list(item.get("box") or [])
        if len(box) == 4:
            rows.setdefault(_row_key(box), []).append(item)
    fixed = 0
    budget = MAX_RECHECK
    for _key, members in sorted(rows.items()):
        if budget <= 0:
            break
        if len(members) < 3:  # 数据行：至少 3 段文字（表单行/标题行不算）
            continue
        row_top = min(int(m["box"][1]) for m in members)
        row_bottom = max(int(m["box"][1] + m["box"][3]) for m in members)
        for x0, x1 in windows:
            if budget <= 0:
                break
            cell = [x0, row_top, max(2, x1 - x0), max(4, row_bottom - row_top)]
            # 同列跨行一致性：这一列必须在**别的行**里真有文字，否则就是空白区
            if sum(
                1
                for other_key, other_members in rows.items()
                if other_key != _key
                and any(
                    max(0, min(x1, m["box"][0] + m["box"][2]) - max(x0, m["box"][0])) > 2
                    for m in other_members
                )
            ) < 3:
                continue
            if any(
                max(0, min(cell[0] + cell[2], m["box"][0] + m["box"][2]) - max(cell[0], m["box"][0]))
                > cell[2] * 0.5
                for m in members
            ):
                continue  # 本行该列已有文字（或窗口大半被占）
            if _ink_ratio(image, cell) < 0.02:
                continue  # 真空格
            if not flat_test(image, cell):
                continue  # 照片/彩色：真实图片列
            if not (60 <= cell[2] <= 300):
                continue  # 太窄/太宽的窗口不是单元格
            budget -= 1
            found = _words(_recheck(image, cell, recheck))
            if not found:
                continue
            # 复检词必须**整框落在格内**且贴着列起点：越界的只是相邻文案的碎片
            words = [
                row
                for row in found
                if row["box"][0] >= cell[0] - 4
                and row["box"][0] + row["box"][2] <= cell[0] + cell[2] + 4
                and row["box"][1] + row["box"][3] <= cell[1] + cell[3] + 4
            ]
            if not words or words[0]["box"][0] > cell[0] + 14:
                continue
            text = " ".join(row["text"] for row in words)
            if len(_norm(text)) < 2:
                continue
            if any(_norm(text) == _norm(m["text"]) for m in members):
                continue  # 这行已经有同样文案
            texts.append({"text": text, "box": cell, "recovered": True})
            if recovered_boxes is not None:
                recovered_boxes.append(cell)
            fixed += 1
    return fixed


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


# ── A3：2× 复检词框间隙补空格 ───────────────────────────────────────────


def _leading_evidence(image, box: list[int]) -> dict | None:
    """首簇图标证据（复用 core 的像素判据；循环导入时懒加载）。"""
    try:
        from src.hybrid.core import _leading_blob, _leading_icon_evidence

        return _leading_icon_evidence(_leading_blob(image, box))
    except Exception:  # noqa: BLE001 - 判据不可用就当无证据
        return None


def _has_latin(text: str) -> bool:
    return any(ch.isascii() and ch.isalpha() for ch in text)


def repair_word_gaps(
    texts: list[dict],
    image,
    *,
    recheck: Callable | None = None,
) -> int:
    """只按 2× 复检**拆出的独立词框**补空格；单字符前缀与合法驼峰专名除外。"""
    if image is None or not texts or recheck is None:
        return 0
    fixed = 0
    budget = MAX_RECHECK
    for item in texts:
        if budget <= 0:
            break
        text = str(item.get("text") or "").strip()
        box = list(item.get("box") or [])
        if len(box) != 4 or len(text) < 4 or " " in text or not _has_latin(text):
            continue
        if _CAMEL_TOKEN.match(text):
            continue
        clusters, line_h = _ink_clusters(image, box)
        if line_h <= 0 or len(clusters) < 2:
            continue
        if not any(
            clusters[index + 1][0] - clusters[index][1] >= max(2, int(line_h * 0.35))
            for index in range(len(clusters) - 1)
        ):
            continue
        budget -= 1
        words = _words(_recheck(image, box, recheck))
        if len(words) < 2:
            continue
        if _norm("".join(_norm(row["text"]) for row in words)) != _norm(text):
            continue  # 复检必须与原文逐字一致，只多空格
        line_h = int(np.median([row["box"][3] for row in words])) or box[3]
        if not all(
            words[index + 1]["box"][0]
            - (words[index]["box"][0] + words[index]["box"][2])
            >= 0.35 * line_h
            for index in range(len(words) - 1)
        ):
            continue
        item["text"] = " ".join(row["text"].strip() for row in words)
        fixed += 1
    return fixed
