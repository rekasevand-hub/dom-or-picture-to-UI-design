# -*- coding: utf-8 -*-
"""有界分层寻优：纯 Python 坐标下降 + 随机重启 + 分层早停。

三条纪律，比算法本身重要：

1. **只在 `Dev` 上搜索**。`Blind Holdout` 只在最后打分，一次都不参与选参。
2. **`Regression` 是硬锚点**：任何候选让硬锚点的复合分掉超过 `GUARD_TOLERANCE`，
   立刻丢弃 —— 不是扣分，是直接不进候选池。
3. **可搜层只有 `gate` / `loop`**。`router` 与 `perception` 的旋钮改的是**感知与
   渲染结果**，离线重放拿不到新的 gate，硬搜等于对着旧数据做梦。这两层要么走
   `scripts/dataset_audit.py` 的零 Token 体检，要么等下一次真跑。
"""

from __future__ import annotations

import math
import random
from dataclasses import dataclass, field
from typing import Any, Callable, Iterable, Mapping, Sequence

from src.tuning import objective as objective_mod
from src.tuning import replay as replay_mod
from src.tuning.profile import TuningProfile

#: 离线重放能真实影响的层。
REPLAYABLE_LAYERS = ("gate", "loop")

#: 每项旋钮的搜索上界（相对默认值的倍数）与绝对下限。
#: 只给 `REPLAYABLE_LAYERS` 的旋钮 —— 其余层没有离线梯度，给了也是噪声。
BOUNDS: dict[str, tuple[float, float]] = {
    # G1 综合分权重：两者联动（和为 1），只有一个自由变量
    "gate.composite_w30": (0.40, 0.80),
    "gate.composite_w15": (0.20, 0.60),
    # G2 细节塌陷罚
    "gate.w15_collapse_drop": (8.0, 25.0),
    "gate.w15_collapse_penalty": (1.0, 8.0),
    # G3 媒体罚
    "gate.media_issue_penalty": (1.0, 6.0),
    "gate.media_issue_penalty_cap": (4.0, 24.0),
    "gate.media_aspect_penalty": (0.5, 5.0),
    # G4 切片罚
    "gate.crop_drift_penalty": (0.4, 3.0),
    "gate.crop_drift_penalty_cap": (1.5, 10.0),
    # G5 漂移罚
    "gate.layout_drift_median_px": (25.0, 80.0),
    "gate.layout_drift_full_px": (120.0, 320.0),
    "gate.layout_drift_penalty": (1.0, 5.0),
    "gate.layout_drift_penalty_max": (2.0, 9.0),
    # G6 锚点罚
    "gate.anchor_offscreen_penalty": (0.5, 5.0),
    "gate.anchor_rate_penalty": (0.5, 5.0),
    "gate.anchor_err_penalty": (0.5, 5.0),
    # G7 软失败
    "gate.soft_reason_penalty": (0.25, 2.0),
    # G8 弃用切片
    "gate.icon_reuse_penalty": (0.4, 3.0),
    "gate.icon_reuse_penalty_cap": (2.0, 12.0),
    # G9 硬门禁
    "gate.text_coverage_min": (0.45, 0.75),
    "gate.absolute_ratio_max": (0.08, 0.30),
    # G10 准入
    "loop.accept_gain": (0.01, 0.40),
    "loop.soft_accept_w30_drop": (0.05, 1.20),
    # G11 ROI / 文案护栏
    "loop.roi_accept_diff_gain": (1.0, 6.0),
    "loop.roi_accept_w30_floor": (-0.30, 0.0),
    "loop.text_coverage_floor_drop": (0.001, 0.030),
    "loop.text_clip_tolerance_px": (2.0, 24.0),
    # G12 早停
    "loop.early_stop_w30": (94.0, 99.0),
    "loop.early_stop_patience": (1.0, 5.0),
}

#: 耦合组：同组旋钮**一起**改，且组内关系固定。
#: `composite_w30 + composite_w15 == 1`；`layout_drift_penalty_max >= penalty`。
COUPLINGS: tuple[tuple[str, ...], ...] = (
    ("gate.composite_w30", "gate.composite_w15"),
    ("gate.layout_drift_penalty", "gate.layout_drift_penalty_max"),
    ("loop.accept_gain", "loop.soft_accept_w30_drop"),
)

#: 回归守卫容忍度：硬锚点复合分允许的跌幅。
GUARD_TOLERANCE = 0.15
#: 坐标下降的候选倍数（相对当前值）。
STEP_FACTORS = (0.85, 1.15)
#: 每轮先探边界端点，再做局部微调。目标函数对阈值是**分段常数**：只微调 ±15%
#: 很可能整圈都不触发一次决策翻转，看起来"搜了 60 次什么也没动"。端点探测
#: 能把"门槛抬到某个值之后行为才变"这种台阶直接找到。
BOUNDARY_PROBES = True
#: 连续多少轮整圈无改进就早停。
EARLY_STOP_PATIENCE = 2


@dataclass
class Simulation:
    """一次"如果换成这个档案，最终稿会怎样"的推演结果。"""

    page: str
    record: objective_mod.PageRecord
    accepted_rounds: int = 0
    rounds: int = 0
    degraded_rounds: int = 0
    changed_decisions: int = 0
    score: float = 0.0

    def as_dict(self) -> dict[str, Any]:
        return {
            "page": self.page,
            "score": self.score,
            "accepted_rounds": self.accepted_rounds,
            "rounds": self.rounds,
            "degraded_rounds": self.degraded_rounds,
            "changed_decisions": self.changed_decisions,
        }


def simulate(page: replay_mod.PageArtifacts, profile=None) -> Simulation:
    """按**重放出来的**决策走一遍轨迹，得到"这份档案下最终会停在哪个稿"。

    与 `replay_loop()` 的区别：那里按**记录**的决策前进（用来验"重放是否忠实"），
    这里按**重放**的决策前进（用来问"换档案会不会选出别的稿"）。两者都要有。
    """
    from src.hybrid import loop as loop_mod

    baseline = replay_mod._baseline_entry(page)
    best = replay_mod._entry_from_gate(
        str(baseline.get("html") or ""),
        baseline.get("metrics") or {},
        baseline.get("gate") or {},
    )
    accepted = 0
    degraded = 0
    changed = 0
    for index, row in enumerate(page.loop_rounds, start=1):
        cand_gate = dict(row.get("gate") or {})
        best_gate = best.get("gate") or {}
        assumed = [key for key in replay_mod._ASSUME_UNCHANGED_KEYS if key not in cand_gate]
        if assumed:
            degraded += 1
            for key in assumed:
                if key in best_gate:
                    cand_gate[key] = best_gate.get(key)
        cand = replay_mod._entry_from_gate(
            str(row.get("html") or ""),
            row.get("metrics") or {},
            cand_gate,
        )
        ph_before = (row.get("placeholder") or {}).get("confirmed_before")
        ph_after = (row.get("placeholder") or {}).get("confirmed_after")
        media_before = replay_mod._count(best_gate, "media_issues")
        media_after = replay_mod._count(cand_gate, "media_issues")
        anchor_before, anchor_after = best_gate.get("anchors"), cand_gate.get("anchors")
        decision = loop_mod.decide(
            best,
            cand,
            roi_gains=row.get("roi_gains"),
            text_info=row.get("text"),
            placeholder_info=(
                {"before": int(ph_before or 0), "after": int(ph_after or 0)}
                if ph_before is not None and ph_after is not None
                else None
            ),
            media_info=(
                {"before": media_before, "after": media_after}
                if media_before is not None and media_after is not None
                else None
            ),
            anchor_info=(
                {"before": anchor_before, "after": anchor_after}
                if isinstance(anchor_before, dict) and isinstance(anchor_after, dict)
                else None
            ),
            structure_info=row.get("text_guard"),
            profile=profile,
        )
        recorded_accept = bool((row.get("decision") or {}).get("accept"))
        if bool(decision.get("accept")) != recorded_accept:
            changed += 1
        if decision.get("accept"):
            accepted += 1
            best = cand

    record = objective_mod.PageRecord.from_parts(
        best.get("metrics") or {},
        best.get("gate") or {},
    )
    absolute_ratio_max = (
        float(profile.gate.absolute_ratio_max) if profile is not None else 0.15
    )
    return Simulation(
        page=str(page.root),
        record=record,
        accepted_rounds=accepted,
        rounds=len(page.loop_rounds),
        degraded_rounds=degraded,
        changed_decisions=changed,
        score=objective_mod.score(record, absolute_ratio_max=absolute_ratio_max),
    )


def evaluate(
    pages: Sequence[replay_mod.PageArtifacts],
    profile=None,
    *,
    feedback_path: str | None = None,
    absolute_ratio_max: float | None = None,
) -> dict[str, Any]:
    """一批页面的聚合目标 + 明细。"""
    sims = [simulate(page, profile) for page in pages]
    rows = [(sim.page, sim.score) for sim in sims]
    limit = (
        absolute_ratio_max
        if absolute_ratio_max is not None
        else (float(profile.gate.absolute_ratio_max) if profile is not None else 0.15)
    )
    weights = None
    if feedback_path:
        from src.tuning import feedback as feedback_mod

        weights = feedback_mod.sample_weights([key for key, _ in rows], path=feedback_path)
    score = objective_mod.weighted_mean(rows, weights=weights)
    return {
        "score": score,
        "pages": [sim.as_dict() for sim in sims],
        "absolute_ratio_max": limit,
        "count": len(sims),
    }


@dataclass
class SearchOutcome:
    best_profile: TuningProfile
    best_score: float
    baseline_score: float
    history: list[dict[str, Any]] = field(default_factory=list)
    guard_rejections: int = 0
    evaluated: int = 0

    def as_dict(self) -> dict[str, Any]:
        return {
            "best_score": self.best_score,
            "baseline_score": self.baseline_score,
            "delta": round(self.best_score - self.baseline_score, 4),
            "evaluated": self.evaluated,
            "guard_rejections": self.guard_rejections,
            "best_profile": self.best_profile.to_dict(),
            "history": self.history,
        }


def _clamp(value: float, bounds: tuple[float, float]) -> float:
    low, high = bounds
    return max(low, min(high, value))


def _apply(profile: TuningProfile, key: str, value: float) -> TuningProfile:
    layer, name = key.split(".", 1)
    if key in BOUNDS:
        value = _clamp(float(value), BOUNDS[key])
    current = getattr(getattr(profile, layer), name)
    if isinstance(current, bool):
        return profile.with_knob(layer, name, bool(value))
    if isinstance(current, int):
        return profile.with_knob(layer, name, int(round(value)))
    return profile.with_knob(layer, name, round(float(value), 4))


def apply_values(profile: TuningProfile, values: Mapping[str, float]) -> TuningProfile:
    """把 `{"gate.x": …}` 批量写进档案（返回新对象）。耦合组自动归一化。"""
    out = profile
    for key, value in values.items():
        if key not in BOUNDS:
            continue
        out = _apply(out, key, value)
    return _normalise_couplings(out)


def _normalise_couplings(profile: TuningProfile) -> TuningProfile:
    """耦合组归一化：权重和归 1；`penalty_max >= penalty`。"""
    out = profile
    total = float(out.gate.composite_w30) + float(out.gate.composite_w15)
    if total > 0:
        w30 = round(float(out.gate.composite_w30) / total, 4)
        out = out.with_knob("gate", "composite_w30", w30)
        out = out.with_knob("gate", "composite_w15", round(1.0 - w30, 4))
    if float(out.gate.layout_drift_penalty_max) < float(out.gate.layout_drift_penalty):
        out = out.with_knob(
            "gate", "layout_drift_penalty_max", float(out.gate.layout_drift_penalty)
        )
    if float(out.loop.soft_accept_w30_drop) < 0:
        out = out.with_knob("loop", "soft_accept_w30_drop", 0.0)
    return out


def searchable_keys(profile: TuningProfile, layers: Iterable[str] | None = None) -> list[str]:
    """按 `--layers` 过滤出真正可搜的键（跳过 `router`/`perception`）。"""
    wanted = set(layers or REPLAYABLE_LAYERS)
    wanted &= set(REPLAYABLE_LAYERS)
    flat = profile.flattened()
    return [key for key in BOUNDS if key.split(".", 1)[0] in wanted and key in flat]


def coordinate_descent(
    profile: TuningProfile,
    dev_pages: Sequence[replay_mod.PageArtifacts],
    regression_pages: Sequence[replay_mod.PageArtifacts],
    *,
    layers: Iterable[str] | None = None,
    rounds: int = 2,
    restarts: int = 1,
    seed: int = 0,
    feedback_path: str | None = None,
    guard_tolerance: float = GUARD_TOLERANCE,
    early_stop_patience: int = EARLY_STOP_PATIENCE,
    progress: Callable[[str], None] | None = None,
) -> SearchOutcome:
    """有界坐标下降 + 随机重启；`Regression` 掉分即丢。"""
    keys = searchable_keys(profile, layers)
    base_dev = evaluate(dev_pages, profile, feedback_path=feedback_path)
    base_reg = evaluate(regression_pages, profile, feedback_path=None)
    best = profile
    best_score = float(base_dev["score"])
    best_reg = float(base_reg["score"])
    outcome = SearchOutcome(best_profile=best, best_score=best_score, baseline_score=best_score)
    outcome.evaluated = 2

    def acceptable(candidate: TuningProfile) -> tuple[bool, float, float]:
        dev = float(evaluate(dev_pages, candidate, feedback_path=feedback_path)["score"])
        if dev <= best_score + 1e-9:
            return False, dev, best_reg
        reg = float(evaluate(regression_pages, candidate, feedback_path=None)["score"])
        if best_reg - reg > guard_tolerance:
            return False, dev, reg
        return True, dev, reg

    rng = random.Random(seed)
    patience = 0
    for pass_index in range(1, max(1, int(rounds)) + 1):
        improved_this_pass = False
        for key in keys:
            bounds = BOUNDS[key]
            # 耦合组：按组一起动，动完再归一化
            group = next((g for g in COUPLINGS if key in g), (key,))
            attempts: list[dict[str, float]] = []
            if BOUNDARY_PROBES:
                for edge in (0, 1):
                    attempts.append({name: BOUNDS[name][edge] for name in group})
            for factor in STEP_FACTORS:
                attempts.append(
                    {name: _scale(getattr_value(best, name), factor, BOUNDS[name]) for name in group}
                )
            for trial in attempts:
                factor = trial.get(key)
                candidate = apply_values(best, trial)
                ok, dev, reg = acceptable(candidate)
                outcome.evaluated += 1
                if not ok:
                    if dev > best_score + 1e-9:
                        outcome.guard_rejections += 1
                    continue
                best, best_score, best_reg = candidate, dev, reg
                improved_this_pass = True
                outcome.history.append(
                    {
                        "pass": pass_index,
                        "knob": key,
                        "factor": round(float(trial.get(key) or 0), 4),
                        "score": round(dev, 4),
                        "regression": round(reg, 4),
                    }
                )
                if progress:
                    progress(
                        "[search] +%s ×%.2f → dev %.4f / reg %.4f" % (key, factor, dev, reg)
                    )
                break
        if improved_this_pass:
            patience = 0
        else:
            patience += 1
            if patience >= early_stop_patience:
                if progress:
                    progress("[search] 连续 %d 轮无改进，早停" % patience)
                break

    # 随机重启：在已收敛点附近做一圈扰动，防止坐标下降卡在单峰假象上
    for restart in range(max(0, int(restarts))):
        jittered = best
        for key in keys:
            low, high = BOUNDS[key]
            span = (high - low) * 0.15
            jittered = _apply(jittered, key, float(getattr_value(best, key)) + rng.uniform(-span, span))
        candidate = _normalise_couplings(jittered)
        ok, dev, reg = acceptable(candidate)
        outcome.evaluated += 1
        if ok:
            best, best_score, best_reg = candidate, dev, reg
            outcome.history.append(
                {"pass": "restart%d" % (restart + 1), "knob": "*", "score": round(dev, 4)}
            )

    outcome.best_profile = best
    outcome.best_score = best_score
    return outcome


def getattr_value(profile: TuningProfile, key: str) -> float:
    layer, name = key.split(".", 1)
    return float(getattr(getattr(profile, layer), name))


def _scale(value: float, factor: float, bounds: tuple[float, float]) -> float:
    return _clamp(value * factor, bounds)


__all__ = [
    "BOUNDS",
    "COUPLINGS",
    "EARLY_STOP_PATIENCE",
    "GUARD_TOLERANCE",
    "REPLAYABLE_LAYERS",
    "SearchOutcome",
    "Simulation",
    "apply_values",
    "coordinate_descent",
    "evaluate",
    "searchable_keys",
    "simulate",
]
