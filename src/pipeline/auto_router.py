# -*- coding: utf-8 -*-
"""零 Token 自动路由（`--route auto` 的判定核心）。

为什么不靠模型：路由发生在**任何生成之前**，此时只有一张截图。这里的所有特征都是
OpenCV 的确定性统计（缩到 512 长边、算一次约 0.3~0.8s），不调用视觉模型、不产生 token，
同一张图永远给同一个答案。

两条引擎的能力边界（8 页实测，见 `REPORT_2026-11-22_auto_route_v16.md`）：

- `omni-cv`：按像素/容器重建，**富媒体与超密集视觉门户**上明显更强（图片区、彩色图标场、
  横幅照片不会被"猜没"）；但它不产出可编辑语义（没有原生 button/input、没有成体系的文本层）。
- `hybrid`：截图 → 真值包 → VLM 出可编辑 HTML → dom 发射。**结构化页面**（后台/表单/邮件/
  表格/卡片列表）上文本与控件保真，能二次编辑、能出 Axure 原生控件；代价是慢 10~30 倍。

所以路由判据不是"哪个分高"，而是**这张图里有多少东西是"画不出来的像素"**：
彩色小图标场、高边缘杂乱度、大面积高彩——这些越多，越该交给像素引擎。

判定顺序（显式意图优先）：
1. `--tool axure` 或 `--prefer-editable` → hybrid（要原生可编辑控件，只有 hybrid 给得了）；
2. `--prefer-speed` → omni-cv（30s 级交付）；
3. 否则按下面的视觉特征打分（平衡模式）。
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path

import cv2
import numpy as np

from src.app.utils.unicode_image import imread_unicode

#: 特征统计用的长边（越小越快；512 已经够区分"图标场"与"文字页"）。
FEATURE_EDGE = 512

#: 阈值（8 页真实图标定，数值见报告 §3）。刻意只留两条强判据：
#: - 图标场密度：一屏里"彩色小连通块"的个数/10 万像素。门户类 107，其余 ≤18。
#: - 视觉杂乱度：Canny 边缘像素占比。门户 0.119，其余 ≤0.091。
ICON_FIELD_DENSE = 60.0
EDGE_DENSE = 0.105
COLORFUL_HIGH = 0.09

#: 平衡模式的分数门槛：命中 2 条及以上才判给像素引擎。
OMNI_SCORE_THRESHOLD = 2


@dataclass
class RouteDecision:
    """一次路由判定的完整留痕（日志 + 报告 JSON 都用这一份）。"""

    selected_route: str
    hybrid_preset: str
    mode: str
    features: dict = field(default_factory=dict)
    reasons: list[str] = field(default_factory=list)
    score: int = 0

    def as_dict(self) -> dict:
        return {
            "selected_route": self.selected_route,
            "hybrid_preset": self.hybrid_preset,
            "mode": self.mode,
            "score": self.score,
            "features": dict(self.features),
            "reasons": list(self.reasons),
        }

    def summary(self) -> str:
        return "route=%s preset=%s mode=%s score=%d | %s" % (
            self.selected_route,
            self.hybrid_preset or "-",
            self.mode,
            self.score,
            " / ".join(self.reasons) or "-",
        )


def extract_features(image_path) -> dict:
    """从截图算路由特征（纯 CV，零 token、尺度无关）。"""
    image = imread_unicode(image_path)
    if image is None:
        return {"error": "unreadable", "path": str(image_path)}
    height, width = image.shape[:2]
    small = cv2.resize(
        image,
        (FEATURE_EDGE, max(1, int(round(FEATURE_EDGE * height / float(width))))),
        interpolation=cv2.INTER_AREA,
    )
    hsv = cv2.cvtColor(small, cv2.COLOR_BGR2HSV)
    saturation = hsv[..., 1].astype(np.float32)
    value = hsv[..., 2].astype(np.float32)
    gray = cv2.cvtColor(small, cv2.COLOR_BGR2GRAY)
    total = float(small.shape[0] * small.shape[1])

    saturated = ((saturation >= 70) & (value >= 50)).astype(np.uint8)
    colorful = float(saturated.mean())

    # 去掉彩色细笔画（彩色文字/细线），只留成块的色块（图标、照片、彩条）
    opened = cv2.morphologyEx(saturated, cv2.MORPH_OPEN, np.ones((3, 3), np.uint8))
    count, _labels, stats, _centroids = cv2.connectedComponentsWithStats(opened, 8)
    icons = sum(1 for index in range(1, count) if 10 <= int(stats[index, 4]) <= 900)
    icon_density = icons / (total / 100000.0)

    edges = cv2.Canny(gray, 80, 160)
    edge_density = float((edges > 0).mean())

    lines = cv2.HoughLinesP(
        edges,
        1,
        np.pi / 180,
        threshold=60,
        minLineLength=int(0.22 * min(small.shape[:2])),
        maxLineGap=3,
    )
    long_length = 0.0 if lines is None else sum(
        float(np.hypot(int(x2) - int(x1), int(y2) - int(y1))) for x1, y1, x2, y2 in lines[:, 0]
    )
    grid_score = long_length / (small.shape[0] + small.shape[1]) / 8.0

    # 边缘里"属于小连通域"的占比：文字页高（笔画碎），图标/图片页低
    edge_count, _elabels, estats, _ec = cv2.connectedComponentsWithStats(edges, 8)
    small_edges = sum(int(estats[i, 4]) for i in range(1, edge_count) if int(estats[i, 4]) <= 40)
    text_stroke = small_edges / max(1.0, float((edges > 0).sum()))

    return {
        "size": [int(width), int(height)],
        "colorful_ratio": round(colorful, 3),
        "icon_density": round(icon_density, 1),
        "edge_density": round(edge_density, 3),
        "grid_score": round(grid_score, 2),
        "text_stroke_ratio": round(text_stroke, 3),
        "dark_ratio": round(float((value < 70).mean()), 3),
    }


def decide_route(
    image_path,
    *,
    tool: str = "",
    prefer_editable: bool = False,
    prefer_speed: bool = False,
    refine: bool = False,
    profile=None,
) -> RouteDecision:
    """判定这张图该走哪条引擎。显式意图 > 视觉特征。

    `profile` 给定时，三条分流阈值与命中门限都从 `profile.router` 读；
    不给时走模块常量（= `TuningProfile.default()`，两者由单测绑定）。
    """
    features = extract_features(image_path)
    preset = "refine" if refine else "fast"
    knobs = profile.router if profile is not None else None
    icon_dense = float(knobs.icon_field_dense) if knobs else ICON_FIELD_DENSE
    edge_dense = float(knobs.edge_dense) if knobs else EDGE_DENSE
    colorful_high = float(knobs.colorful_high) if knobs else COLORFUL_HIGH
    omni_threshold = int(knobs.omni_score_threshold) if knobs else OMNI_SCORE_THRESHOLD

    if str(tool or "").lower() == "axure":
        return RouteDecision(
            selected_route="hybrid",
            hybrid_preset=preset,
            mode="editable",
            features=features,
            reasons=["显式意图：--tool axure 需要原生可编辑控件，只有 hybrid 能产出"],
        )
    if prefer_editable:
        return RouteDecision(
            selected_route="hybrid",
            hybrid_preset=preset,
            mode="editable",
            features=features,
            reasons=["显式意图：--prefer-editable（要可编辑 HTML / 原生控件）"],
        )
    if prefer_speed:
        return RouteDecision(
            selected_route="omni-cv",
            hybrid_preset="",
            mode="speed",
            features=features,
            reasons=["显式意图：--prefer-speed（30s 级像素重建优先）"],
        )

    if features.get("error"):
        return RouteDecision(
            selected_route="hybrid",
            hybrid_preset=preset,
            mode="balanced",
            features=features,
            reasons=["特征提取失败（读不到图），保守走 hybrid（可编辑、失败可见）"],
        )

    score = 0
    reasons: list[str] = []
    if float(features["icon_density"]) >= icon_dense:
        score += 1
        reasons.append(
            "彩色图标场密集（%.1f ≥ %.1f 个/10万像素）" % (features["icon_density"], icon_dense)
        )
    if float(features["edge_density"]) >= edge_dense:
        score += 1
        reasons.append(
            "视觉杂乱度高（边缘占比 %.3f ≥ %.3f）" % (features["edge_density"], edge_dense)
        )
    if float(features["colorful_ratio"]) >= colorful_high:
        score += 1
        reasons.append("高彩区域占比大（%.3f ≥ %.3f）" % (features["colorful_ratio"], colorful_high))

    if score >= omni_threshold:
        return RouteDecision(
            selected_route="omni-cv",
            hybrid_preset="",
            mode="balanced",
            features=features,
            reasons=reasons + ["命中 %d 条富媒体判据 → 像素引擎" % score],
            score=score,
        )

    structured: list[str] = []
    if float(features["grid_score"]) >= 0.20:
        structured.append("规则网格/表格结构明显（grid=%.2f）" % features["grid_score"])
    if float(features["text_stroke_ratio"]) >= 0.30:
        structured.append("边缘以文字笔画为主（%.3f）" % features["text_stroke_ratio"])
    if not reasons:
        reasons = ["无富媒体判据命中"]
    return RouteDecision(
        selected_route="hybrid",
        hybrid_preset=preset,
        mode="balanced",
        features=features,
        reasons=reasons + (structured or ["结构化/文字主导 → 可编辑 HTML"])
        + ["富媒体判据 %d/%d → hybrid" % (score, omni_threshold)],
        score=score,
    )


def persist_decision(output_dir, decision: RouteDecision) -> Path:
    """落盘 `auto_route_decision.json`，并把它并进该次运行的报告 JSON。"""
    out = Path(output_dir)
    out.mkdir(parents=True, exist_ok=True)
    payload = decision.as_dict()
    target = out / "auto_route_decision.json"
    target.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    for name in ("hybrid_report.json", "manifest.json"):
        report = out / name
        if not report.is_file():
            continue
        try:
            data = json.loads(report.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(data, dict):
            continue
        data["auto_route_decision"] = payload
        report.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return target


def format_decision(decision: RouteDecision) -> list[str]:
    """给日志用的多行摘要。"""
    features = decision.features or {}
    lines = [
        "[auto] route=%s preset=%s mode=%s score=%d"
        % (decision.selected_route, decision.hybrid_preset or "-", decision.mode, decision.score)
    ]
    if features and not features.get("error"):
        lines.append(
            "[auto] features: icon=%.1f edge=%.3f colorful=%.3f grid=%.2f textstroke=%.3f dark=%.3f"
            % (
                float(features.get("icon_density") or 0),
                float(features.get("edge_density") or 0),
                float(features.get("colorful_ratio") or 0),
                float(features.get("grid_score") or 0),
                float(features.get("text_stroke_ratio") or 0),
                float(features.get("dark_ratio") or 0),
            )
        )
    for reason in decision.reasons:
        lines.append("[auto]   - %s" % reason)
    return lines
