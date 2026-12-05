# -*- coding: utf-8 -*-
"""防刷分复合目标（确定性，零模型）。

为什么不能只用 `w30`：把一大片区域涂成平均色能把 within30 抬上去，同时把字形、
细边框、图标细节全毁掉 —— `smoke_refine` 里出现过 `w15 89→37` 仍然"提分"的稿子。
所以这里把**细节分、锚点几何、文案覆盖**一起算，并对"w15 塌陷"与"绝对定位海"
直接扣分。

四项各自归一化到 0~100 之后加权，权重写死在 `OBJECTIVE_WEIGHTS` 里，改它等于改
目标函数本身（寻优结果不可比），所以**不放进 `TuningProfile`**。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Iterable, Mapping

from src.tuning import feedback as feedback_mod

#: 四项权重（合计 1.0）。改这三个数就是换了一把尺子，历史结论不可比。
OBJECTIVE_WEIGHTS: dict[str, float] = {
    "pixel": 0.55,
    "anchor": 0.20,
    "text": 0.15,
    "media": 0.10,
}

#: w15 落后 w30 超过这个分就算"细节塌了"（涂色刷分的典型指纹）。
DETAIL_COLLAPSE_GAP = 12.0
#: 塌陷每 1 分的扣分，封顶 `DETAIL_COLLAPSE_PENALTY_CAP`。
DETAIL_COLLAPSE_PENALTY = 0.35
DETAIL_COLLAPSE_PENALTY_CAP = 6.0
#: 锚点中位误差的归一化尺度：到这个像素数就扣满。
ANCHOR_ERR_SCALE_PX = 200.0
#: 每处媒体 / 切片问题的扣分与封顶。
MEDIA_PENALTY = 1.2
MEDIA_PENALTY_CAP = 8.0
CROP_PENALTY = 0.8
CROP_PENALTY_CAP = 5.0
#: 每枚确认假图标的扣分与封顶。
PLACEHOLDER_PENALTY = 0.6
PLACEHOLDER_PENALTY_CAP = 6.0
#: 绝对定位占比超限后的扣分系数（每超出 1% 扣 1 分，封顶 6）。
ABSOLUTE_RATIO_PENALTY = 1.0
ABSOLUTE_RATIO_PENALTY_CAP = 6.0


def _num(value: Any, default: float = 0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


@dataclass(frozen=True)
class PageRecord:
    """从落盘产物里抽出来的一行"可打分事实"。"""

    w30: float = 0.0
    w15: float = 0.0
    anchor_match_rate: float = 0.0
    median_err_px: float = 0.0
    text_coverage: float = 0.0
    media_issues: int = 0
    crop_issues: int = 0
    placeholder_icons: int = 0
    absolute_ratio: float = 0.0

    @classmethod
    def from_parts(
        cls,
        metrics: Mapping[str, Any] | None,
        gate: Mapping[str, Any] | None,
        *,
        placeholder_icons: int | None = None,
    ) -> "PageRecord":
        metrics = metrics or {}
        gate = gate or {}
        anchors = gate.get("anchors") or {}
        if placeholder_icons is None:
            raw = gate.get("placeholder_icons")
            if isinstance(raw, Mapping):
                placeholder_icons = int(raw.get("count") or raw.get("confirmed") or 0)
            elif isinstance(raw, (list, tuple)):
                placeholder_icons = len(raw)
            else:
                placeholder_icons = int(raw or 0)
        return cls(
            w30=_num(metrics.get("within30")),
            w15=_num(metrics.get("within15")),
            anchor_match_rate=_num(anchors.get("anchor_match_rate")),
            median_err_px=_num(anchors.get("median_err_px")),
            text_coverage=_num(gate.get("text_coverage")),
            media_issues=int(
                (gate.get("media_issues") or {}).get("count") or 0
                if isinstance(gate.get("media_issues"), Mapping)
                else 0
            ),
            crop_issues=int(
                (gate.get("crop_issues") or {}).get("count") or 0
                if isinstance(gate.get("crop_issues"), Mapping)
                else 0
            ),
            placeholder_icons=int(placeholder_icons or 0),
            absolute_ratio=_num(gate.get("absolute_ratio")),
        )


def components(record: PageRecord) -> dict[str, float]:
    """四项归一化子分（都给到 0~100，便于人看）。"""
    pixel = 0.6 * record.w30 + 0.4 * record.w15
    anchor = 100.0 * max(0.0, min(1.0, record.anchor_match_rate))
    # 中位误差按 200px 归一：200px 以上一律 0 分，不鼓励"错得更多但匹配率更高"。
    anchor -= 100.0 * min(1.0, record.median_err_px / ANCHOR_ERR_SCALE_PX) * 0.35
    text = 100.0 * max(0.0, min(1.0, record.text_coverage))
    media = 100.0
    media -= min(60.0, MEDIA_PENALTY * 10.0 * record.media_issues)
    media -= min(40.0, CROP_PENALTY * 10.0 * record.crop_issues)
    return {
        "pixel": round(pixel, 4),
        "anchor": round(max(0.0, anchor), 4),
        "text": round(text, 4),
        "media": round(max(0.0, media), 4),
    }


def score(record: PageRecord, *, absolute_ratio_max: float = 0.15) -> float:
    """复合分（0~100 量级），扣除刷分守卫项。"""
    parts = components(record)
    total = sum(OBJECTIVE_WEIGHTS[key] * parts[key] for key in OBJECTIVE_WEIGHTS)

    # 守卫 1：细节塌陷（涂色刷分）
    gap = record.w30 - record.w15
    if gap > DETAIL_COLLAPSE_GAP:
        total -= min(DETAIL_COLLAPSE_PENALTY_CAP, DETAIL_COLLAPSE_PENALTY * (gap - DETAIL_COLLAPSE_GAP))

    # 守卫 2：确认假图标
    if record.placeholder_icons > 0:
        total -= min(PLACEHOLDER_PENALTY_CAP, PLACEHOLDER_PENALTY * record.placeholder_icons)

    # 守卫 3：绝对定位海（结构退化）
    if absolute_ratio_max > 0 and record.absolute_ratio > absolute_ratio_max:
        over = (record.absolute_ratio - absolute_ratio_max) * 100.0
        total -= min(ABSOLUTE_RATIO_PENALTY_CAP, ABSOLUTE_RATIO_PENALTY * over)

    return round(max(0.0, total), 4)


def weighted_mean(
    scores: Iterable[tuple[str, float]],
    *,
    weights: Mapping[str, float] | None = None,
) -> float:
    """按样本权重的加权均值。权重来自 `feedback.jsonl`（down 1.5 / up 0.5）。"""
    total_weight = 0.0
    total = 0.0
    for sha, value in scores:
        weight = float((weights or {}).get(sha, 1.0) or 1.0)
        total += float(value) * weight
        total_weight += weight
    if total_weight <= 0:
        return 0.0
    return round(total / total_weight, 4)


def score_pages(
    pages: Iterable[tuple[str, PageRecord]],
    *,
    feedback_path: str | None = None,
    absolute_ratio_max: float = 0.15,
) -> dict[str, float]:
    """一批页面的复合分：`{sha/tag: score}`（不做加权，加权在 `weighted_mean`）。"""
    return {
        str(key): score(record, absolute_ratio_max=absolute_ratio_max)
        for key, record in pages
    }


def objective_for(
    pages: Iterable[tuple[str, PageRecord]],
    *,
    feedback_path: str | None = None,
    absolute_ratio_max: float = 0.15,
) -> float:
    """带负反馈权重的聚合目标（寻优器的标量返回值）。"""
    rows = [(str(key), score(record, absolute_ratio_max=absolute_ratio_max)) for key, record in pages]
    weights = feedback_mod.sample_weights([key for key, _ in rows], path=feedback_path)
    return weighted_mean(rows, weights=weights)


__all__ = [
    "ABSOLUTE_RATIO_PENALTY_CAP",
    "ANCHOR_ERR_SCALE_PX",
    "DETAIL_COLLAPSE_GAP",
    "MEDIA_PENALTY_CAP",
    "OBJECTIVE_WEIGHTS",
    "PageRecord",
    "components",
    "objective_for",
    "score",
    "score_pages",
    "weighted_mean",
]
