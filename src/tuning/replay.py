# -*- coding: utf-8 -*-
"""零 Token 离线重放：用落盘产物重算 `_pick_best()` 与 `decide()`。

两条重放路线都**不碰模型、不碰 Playwright**：

- **R1 选优**：`composition.rounds[]` 里每份候选都带 `metrics` 与完整 `gate`，
  `grounding_pack.json` 带 `assets`，所以 `_pick_best()` 可以在毫秒级重算
  （`_icon_reuse` 会回退读盘 HTML）。
- **Loop 决策**：需要 `best` 与 `candidate` 两侧的完整 `gate`。v2.4 起
  `loop_trace` 落全量 gate；更早的产物只有 8 键瘦身版，这时自动**降级**：
  `anchor_info` / `media_info` 缺失 → 对应的守卫通道失效，报告里如实标注，
  绝不假装"重放成功"。
"""

from __future__ import annotations

import copy
import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from src.tuning import objective as objective_mod

#: `decide()` 重放所需的 gate 字段。缺任意一个就降级。
_DECIDE_GATE_KEYS = ("anchors", "media_issues", "absolute_ratio", "text_coverage")
#: 老 trace 缺这些字段时按"**与上一轮相同**"处理（未知 ≠ 变少，否则会凭空造出
#: 一次"语义控件退化"回滚）。假设本身写进 `missing_fields`，报告里看得见。
_ASSUME_UNCHANGED_KEYS = ("semantic_widgets", "text_clip", "placeholder_icons")


@dataclass
class PageArtifacts:
    """一页的全部可重放材料。"""

    root: Path
    report: dict[str, Any]
    pack: dict[str, Any] | None = None
    r1_candidates: list[dict[str, Any]] = field(default_factory=list)
    loop_rounds: list[dict[str, Any]] = field(default_factory=list)
    baseline: dict[str, Any] = field(default_factory=dict)
    recorded_pick: dict[str, Any] = field(default_factory=dict)

    @property
    def assets(self) -> list[dict]:
        return list((self.pack or {}).get("assets") or [])

    @property
    def has_loop(self) -> bool:
        return bool(self.loop_rounds)


def _role(entry: dict) -> str:
    route = (entry.get("call") or {}).get("route")
    return str((route or {}).get("role") or "")


def load_page(directory: str | Path) -> PageArtifacts | None:
    """读一页产物；没有 `hybrid_report.json` 返回 None。"""
    root = Path(directory)
    report_path = root / "hybrid_report.json"
    if not report_path.is_file():
        return None
    try:
        report = json.loads(report_path.read_text(encoding="utf-8"))
    except ValueError:
        return None
    pack_path = root / "grounding_pack.json"
    pack = None
    if pack_path.is_file():
        try:
            pack = json.loads(pack_path.read_text(encoding="utf-8"))
        except ValueError:
            pack = None

    composition = report.get("composition") or {}
    rounds = list(composition.get("rounds") or [])
    loop_trace_early = report.get("loop_trace") or composition.get("loop_trace") or {}
    loop_htmls = {
        str(row.get("html") or "")
        for row in (loop_trace_early.get("rounds") or [])
        if row.get("html")
    }

    def _is_r1(entry: dict) -> bool:
        role = _role(entry)
        if role:
            return ":r1:" in role
        # 老产物没有 route.role：排除 loop 轮的 html 与最终稿，剩下的第一轮就是 R1
        html = str(entry.get("html") or "")
        if html in loop_htmls or html == str(composition.get("final_html") or ""):
            return False
        return int(entry.get("round") or 0) == 1

    r1 = [entry for entry in rounds if _is_r1(entry)]
    loop_trace = report.get("loop_trace") or composition.get("loop_trace") or {}
    loop_rounds = list(loop_trace.get("rounds") or []) if loop_trace.get("enabled") else []
    return PageArtifacts(
        root=root,
        report=report,
        pack=pack,
        r1_candidates=r1,
        loop_rounds=loop_rounds,
        baseline=dict(loop_trace.get("baseline") or {}),
        recorded_pick={
            "winner_round": composition.get("winner_round"),
            "winner_label": composition.get("winner_label"),
            "gate_passed": composition.get("gate_passed"),
        },
    )


def _baseline_entry(page: PageArtifacts) -> dict[str, Any]:
    """还原 Loop 起点的 `best`（含完整 gate）。

    优先用 v2.4 新落盘的 `baseline.gate`；老产物没有，就用 R1 胜出稿的 gate
    （`_loop_phase` 当年就是从它起跑的）。
    """
    baseline = dict(page.baseline or {})
    if baseline.get("gate"):
        return baseline
    # 老产物：按 html 路径对齐 R1 候选
    target = str(baseline.get("html") or "")
    for entry in page.r1_candidates:
        if target and str(entry.get("html")) == target:
            return dict(entry)
    # 按 metrics 指纹对齐：`baseline` 一定有 metrics，拿 w30/w15 在同一批 R1 候选里
    # 找那一条。**不能按"w30 最高"挑**——p4 的 R1 里有 92.76 的落选稿，按最高挑会
    # 认错起点，第一轮 delta 直接反号。
    base_metrics = baseline.get("metrics") or {}
    if base_metrics:
        want = (
            round(float(base_metrics.get("within30") or 0), 3),
            round(float(base_metrics.get("within15") or 0), 3),
        )
        for entry in page.r1_candidates:
            metrics = entry.get("metrics") or {}
            have = (
                round(float(metrics.get("within30") or 0), 3),
                round(float(metrics.get("within15") or 0), 3),
            )
            if have == want:
                return dict(entry)
    scored = [entry for entry in page.r1_candidates if entry.get("metrics")]
    if scored:
        return dict(max(scored, key=lambda e: float((e.get("metrics") or {}).get("within30") or 0)))
    return baseline


def _count(gate: dict | None, key: str) -> int | None:
    """`gate.media_issues.count` 这类嵌套计数；字段不存在返回 None（区分 0 与缺）。"""
    if not isinstance(gate, dict) or key not in gate:
        return None
    value = gate.get(key)
    if isinstance(value, dict):
        return int(value.get("count") or 0)
    if isinstance(value, (list, tuple)):
        return len(value)
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return None


@dataclass
class ReplayReport:
    """一次重放的体检结果。"""

    page: str
    r1_total: int = 0
    r1_winner: str = ""
    r1_recorded: str = ""
    r1_match: bool = False
    loop_total: int = 0
    loop_full: int = 0
    loop_degraded: int = 0
    loop_matched: int = 0
    mismatches: list[dict[str, Any]] = field(default_factory=list)
    missing_fields: list[str] = field(default_factory=list)

    @property
    def coverage(self) -> float:
        return round(self.loop_full / self.loop_total, 4) if self.loop_total else 1.0

    def as_dict(self) -> dict[str, Any]:
        return {
            "page": self.page,
            "r1": {
                "total": self.r1_total,
                "replayed_winner": self.r1_winner,
                "recorded_winner": self.r1_recorded,
                "match": self.r1_match,
            },
            "loop": {
                "total": self.loop_total,
                "full_replay": self.loop_full,
                "degraded": self.loop_degraded,
                "decisions_matched": self.loop_matched,
                "coverage": self.coverage,
                "mismatches": self.mismatches,
            },
            "missing_fields": sorted(set(self.missing_fields)),
        }


def replay_pick_best(page: PageArtifacts, profile=None) -> dict[str, Any]:
    """重算 R1 选优。返回 `{winner, recorded, match, ranking}`。"""
    from src.hybrid import core

    entries = copy.deepcopy(page.r1_candidates)
    if not entries:
        return {"winner": "", "recorded": "", "match": False, "ranking": []}
    winner, clean = core._pick_best(entries, page.assets, profile=profile)
    # `_pick_best` 会就地写 accepted，排序按同一把尺子复现一遍便于观察
    ranking = sorted(
        (
            {
                "label": Path(str(entry.get("html") or "?")).stem,
                "w30": float((entry.get("metrics") or {}).get("within30") or 0),
                "w15": float((entry.get("metrics") or {}).get("within15") or 0),
                "accepted": bool(entry.get("accepted")),
            }
            for entry in entries
        ),
        key=lambda row: (row["accepted"], row["w30"]),
        reverse=True,
    )
    recorded = str(page.recorded_pick.get("winner_label") or "")
    winner_label = Path(str(winner.get("html") or "?")).stem
    # 原报告里 winner_label 对 Loop 产物写作 "final"，所以 R1 只比"是否同一份 html"
    recorded_html = str(_recorded_winner_html(page))
    match = bool(recorded_html) and str(winner.get("html") or "") == recorded_html
    return {
        "winner": winner_label,
        "recorded": recorded,
        "match": match or (not recorded_html),
        "ranking": ranking,
        "clean": clean,
    }


def _recorded_winner_html(page: PageArtifacts) -> str:
    """原报告认定的 R1 胜出稿 html 路径（老产物靠 html 路径反查）。"""
    baseline_html = str((page.baseline or {}).get("html") or "")
    if baseline_html:
        return baseline_html
    target = str(page.recorded_pick.get("winner_label") or "")
    for entry in page.r1_candidates:
        if target and Path(str(entry.get("html") or "")).stem == target:
            return str(entry.get("html") or "")
    return ""


def _entry_from_gate(html: str, metrics: dict, gate: dict) -> dict[str, Any]:
    return {"html": html, "metrics": dict(metrics or {}), "gate": dict(gate or {})}


def replay_loop(page: PageArtifacts, profile=None) -> tuple[ReplayReport, list[dict[str, Any]]]:
    """逐轮重放 `decide()`，返回体检报告与逐轮明细。"""
    from src.hybrid import loop as loop_mod

    report = ReplayReport(page=str(page.root))
    details: list[dict[str, Any]] = []
    if not page.loop_rounds:
        return report, details

    baseline = _baseline_entry(page)
    best = _entry_from_gate(
        str(baseline.get("html") or ""),
        baseline.get("metrics") or {},
        baseline.get("gate") or {},
    )
    report.r1_total = len(page.r1_candidates)

    for index, row in enumerate(page.loop_rounds, start=1):
        report.loop_total += 1
        cand_gate = row.get("gate") or {}
        cand = _entry_from_gate(
            str(row.get("html") or ""),
            row.get("metrics") or {},
            cand_gate,
        )
        missing = [key for key in _DECIDE_GATE_KEYS if key not in cand_gate]
        best_gate = best.get("gate") or {}
        missing += ["best.%s" % key for key in _DECIDE_GATE_KEYS if key not in best_gate]
        # 缺"语义控件数量"这类字段时按上一轮照抄：`decide()` 的守卫通道对它做的是
        # "有没有变少"，未知照抄等于"没变"，不会伪造一次回归。
        assumed = [key for key in _ASSUME_UNCHANGED_KEYS if key not in cand_gate]
        if assumed:
            cand_gate = dict(cand_gate)
            for key in assumed:
                if key in best_gate:
                    cand_gate[key] = best_gate.get(key)
            cand["gate"] = cand_gate
            missing += ["%s(assumed)" % key for key in assumed]

        placeholder = row.get("placeholder") or {}
        ph_before = placeholder.get("confirmed_before")
        ph_after = placeholder.get("confirmed_after")
        media_before = _count(best_gate, "media_issues")
        media_after = _count(cand_gate, "media_issues")
        anchor_before = best_gate.get("anchors")
        anchor_after = cand_gate.get("anchors")

        media_info = (
            {"before": media_before, "after": media_after}
            if media_before is not None and media_after is not None
            else None
        )
        anchor_info = (
            {"before": anchor_before, "after": anchor_after}
            if isinstance(anchor_before, dict) and isinstance(anchor_after, dict)
            else None
        )
        if media_info is None and "media_issues" not in missing:
            missing.append("media_issues")
        if anchor_info is None and "anchors" not in missing:
            missing.append("anchors")

        replayed = loop_mod.decide(
            best,
            cand,
            roi_gains=row.get("roi_gains"),
            text_info=row.get("text"),
            placeholder_info=(
                {"before": int(ph_before or 0), "after": int(ph_after or 0)}
                if ph_before is not None and ph_after is not None
                else None
            ),
            media_info=media_info,
            anchor_info=anchor_info,
            structure_info=row.get("text_guard"),
            profile=profile,
        )
        recorded = row.get("decision") or {}
        matched = bool(replayed.get("accept")) == bool(recorded.get("accept"))
        degraded = bool(missing)
        report.loop_full += 0 if degraded else 1
        report.loop_degraded += 1 if degraded else 0
        report.loop_matched += 1 if matched else 0
        report.missing_fields.extend(missing)
        if not matched:
            report.mismatches.append(
                {
                    "round": row.get("round") or index,
                    "recorded": recorded.get("detail"),
                    "replayed": replayed.get("detail"),
                }
            )
        details.append(
            {
                "round": row.get("round") or index,
                "degraded": degraded,
                "missing": sorted(set(missing)),
                "recorded": {"accept": recorded.get("accept"), "detail": recorded.get("detail")},
                "replayed": {"accept": replayed.get("accept"), "detail": replayed.get("detail")},
                "match": matched,
            }
        )
        # 轨迹按**记录**的决策前进：这样单轮差异不会被前一轮的分歧放大成假阳性
        if recorded.get("accept"):
            best = cand

    return report, details


def page_record(page: PageArtifacts, *, use_final: bool = True) -> objective_mod.PageRecord:
    """把一页的最终事实抽成可打分的 `PageRecord`。"""
    composition = page.report.get("composition") or {}
    round_id = composition.get("winner_round")
    candidates = [
        entry
        for entry in (composition.get("rounds") or [])
        if int(entry.get("round") or 0) == int(round_id or 0)
    ]
    final = None
    for entry in candidates:
        if entry.get("accepted"):
            final = entry
            break
    if final is None:
        loop_final = (page.report.get("loop_trace") or {}).get("final") or {}
        if loop_final:
            final = loop_final
    if final is None and candidates:
        final = candidates[-1]
    if final is None:
        return objective_mod.PageRecord()
    return objective_mod.PageRecord.from_parts(final.get("metrics") or {}, final.get("gate") or {})


def replay_directory(
    directory: str | Path,
    profile=None,
    *,
    feedback_path: str | None = None,
) -> dict[str, Any] | None:
    """一页的完整重放：R1 选优 + Loop 决策 + 复合分。"""
    page = load_page(directory)
    if page is None:
        return None
    pick = replay_pick_best(page, profile)
    loop_report, details = replay_loop(page, profile)
    loop_report.r1_total = len(page.r1_candidates)
    report = ReplayReport(
        page=str(page.root),
        r1_total=len(page.r1_candidates),
        r1_winner=pick["winner"],
        r1_recorded=pick["recorded"],
        r1_match=pick["match"],
        loop_total=loop_report.loop_total,
        loop_full=loop_report.loop_full,
        loop_degraded=loop_report.loop_degraded,
        loop_matched=loop_report.loop_matched,
        mismatches=loop_report.mismatches,
        missing_fields=loop_report.missing_fields,
    )
    record = page_record(page)
    return {
        "page": str(page.root),
        "replay": report.as_dict(),
        "rounds": details,
        "objective": {
            "score": objective_mod.score(record),
            "components": objective_mod.components(record),
        },
    }


__all__ = [
    "PageArtifacts",
    "ReplayReport",
    "load_page",
    "page_record",
    "replay_directory",
    "replay_loop",
    "replay_pick_best",
]
