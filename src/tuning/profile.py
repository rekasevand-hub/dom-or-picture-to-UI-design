# -*- coding: utf-8 -*-
"""全链路调参档案 `TuningProfile`（v2.4.0）。

设计约束（都是踩过坑才写下来的）：

1. **只收 32 个高杠杆旋钮**，分 4 层（`router` / `perception` / `gate` / `loop`）+
   `recrop` 组 + `clauses` 布尔位。底层几何常量刻意不抽 —— 抽空了只会得到
   一个"什么都能调、什么都调不动"的面板。
2. **默认值必须与 `v2.3.0` 的模块常量逐位相同**。`tests/v2/test_v24_tuning_profile.py`
   里有一条专门的断言把 32 个值逐项绑到 `core.*` / `loop.*`，谁改了常量忘了同步，
   测试立刻红 —— 这比"记得同步"可靠。
3. **绝不修改模块级全局变量**。`default()` 产出的是一份纯数据，调用方把它显式
   传进 `decide_route` / `structure_gate` / `_pick_best` / `decide` / `run_loop`。
   R1 并发四路、Loop 并发两路各自持有自己的 profile，互不污染。
4. 不 import `src.hybrid.*`（`recrop` 走惰性解析），所以 `auto_router` 也能轻量
   引用它而不会把整条 hybrid 流水线拖进来。
"""

from __future__ import annotations

import json
import warnings
from dataclasses import asdict, dataclass, field, fields, replace
from pathlib import Path
from typing import Any, Mapping

PROFILE_SCHEMA_VERSION = "tuning-profile/1.0"

#: 顶层允许的层名。多一个就是不认识的字，严格模式下直接拒。
PROFILE_LAYERS = ("router", "perception", "gate", "loop", "recrop", "clauses")

#: 已实现的布尔条款。**默认全部 False** —— `default` profile 与 v2.3.0 逐位等价
#: 的前提就是这里没有一条默认开着的条款。
#: 已实现的布尔条款。
#:
#: v2.5 起**不再有生产条款**：`recrop_tight_boundary` 在 Flash 与 Claude 上共 4 次
#: 实测均无效（模型照抄真值框，416×110 一格没收），已下线。保留这个空底座是为了
#: 让 `TuningProfile.clauses` 的机制（加载/校验/渲染）继续可用，后续实验条款
#: 只需在这里登记 id 与 `_CLAUSE_TEXTS` 文案。
CLAUSE_IDS: tuple[str, ...] = ()


class ProfileError(ValueError):
    """配置不合法（严格模式下遇到未知键、越界值、坏条款名）。"""


# ── 四层旋钮 ──────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class RouterKnobs:
    """`auto_router.decide_route` 的三维分流阈值（P1/P2）。"""

    icon_field_dense: float = 60.0
    edge_dense: float = 0.105
    colorful_high: float = 0.09
    omni_score_threshold: int = 2


@dataclass(frozen=True)
class PerceptionKnobs:
    """感知切图 / 平涂过滤 / 沟槽拆分 / 侧栏归属 / 角标豁免（P3~P10）。"""

    asset_min_area: int = 900
    asset_max_count: int = 26
    media_min_area_ratio: float = 0.008
    media_max_area_ratio: float = 0.35
    media_min_side: int = 56
    media_max_aspect: float = 3.5
    media_flat_top2_min: float = 0.86
    media_flat_chroma_share_min: float = 0.30
    media_groove_aspect_min: float = 1.8
    sidebar_span_slack: float = 0.03
    badge_max_icon_side: int = 120
    badge_min_inside: float = 0.55


@dataclass(frozen=True)
class GateKnobs:
    """`structure_gate` 阈值与 `_pick_best` 综合分权重 / 扣分系数（G1~G9）。"""

    # G1 综合分权重
    composite_w30: float = 0.6
    composite_w15: float = 0.4
    # G2 整页失真罚
    w15_collapse_drop: float = 15.0
    w15_collapse_penalty: float = 3.0
    # G3 媒体贴错罚
    media_issue_penalty: float = 3.0
    media_issue_penalty_cap: float = 12.0
    media_aspect_penalty: float = 2.0
    # G4 切片错位罚
    crop_drift_penalty: float = 1.2
    crop_drift_penalty_cap: float = 4.0
    # G5 系统性漂移：起步 / 触顶 / 起步价 / 封顶
    layout_drift_median_px: float = 45.0
    layout_drift_full_px: float = 180.0
    layout_drift_penalty: float = 2.5
    layout_drift_penalty_max: float = 4.6
    # G6 锚点几何罚
    anchor_offscreen_penalty: float = 2.0
    anchor_rate_penalty: float = 2.0
    anchor_err_penalty: float = 2.0
    # G7 软失败每条
    soft_reason_penalty: float = 0.75
    # G8 弃用真实切片
    icon_reuse_penalty: float = 1.2
    icon_reuse_penalty_cap: float = 6.0
    # G9 硬门禁阈值
    text_coverage_min: float = 0.60
    absolute_ratio_max: float = 0.15


@dataclass(frozen=True)
class LoopKnobs:
    """`decide()` 单调准入阈值与早停（G10~G12）。"""

    # G10
    accept_gain: float = 0.05
    soft_accept_w30_drop: float = 0.3
    # G11
    roi_accept_diff_gain: float = 2.5
    roi_accept_w30_floor: float = -0.05
    text_coverage_floor_drop: float = 0.005
    text_clip_tolerance_px: float = 8.0
    # G12
    early_stop_w30: float = 96.5
    early_stop_patience: int = 2
    # G14 R1 思考档：Claude 5.5 系只靠**模型名后缀**切档（裸 ID == high），
    # 严禁传 `reasoning_effort`；DeepSeek 走 `extra_body.reasoning_effort`。
    # **默认空串 = 不覆盖**：沿用 `tiers.py` 里已验真的档位路由（旗舰 R1 是
    # `opus-medium + sonnet-low + flash-none`）。只有显式传 `low`/`medium` 才按
    # 模型名后缀覆盖 Claude 路由；任何情况下都不会发出裸 ID 或 `-high`。
    r1_reasoning_effort: str = ""
    # G13 破局（升档 opus）控制：单页硬顶 + 触发门槛
    #: 单页最多升档几次。超过这个数就是"用最强模型反复重画"，成本会顶穿毛利红线。
    flagship_max_escalations: int = 1
    #: 只有"锚点中位误差超过这个像素"或"仍有未清零的 media/layout drift"才值得升档。
    escalation_min_median_err_px: float = 25.0


#: `RecropConfig` 的 11 个字段默认值。这里放一份纯 dict 而不是直接持有
#: `RecropConfig` 实例，是为了让本模块保持零 hybrid 依赖；`RecropKnobs.recrop_config()`
#: 才惰性 import。两边一致性由单测绑定。
RECROP_DEFAULTS: dict[str, Any] = {
    "min_side_px": 16,
    "max_canvas_ratio": 0.95,
    "max_ops_per_round": 2,
    "max_total_ops": 6,
    "allow_new_crop": True,
    "content_mismatch_min_diff": 32.0,
    "content_mismatch_wildcard_min_diff": 90.0,
    "content_size_tolerance_ratio": 0.25,
    "content_shift_tolerance_px": 16,
    "content_roi_score": 930.0,
    "content_max_rois": 3,
}


@dataclass(frozen=True)
class RecropKnobs:
    """`RecropConfig` 的无损镜像（11 个字段，字段名逐字相同）。"""

    min_side_px: int = 16
    max_canvas_ratio: float = 0.95
    max_ops_per_round: int = 2
    max_total_ops: int = 6
    allow_new_crop: bool = True
    content_mismatch_min_diff: float = 32.0
    content_mismatch_wildcard_min_diff: float = 90.0
    content_size_tolerance_ratio: float = 0.25
    content_shift_tolerance_px: int = 16
    content_roi_score: float = 930.0
    content_max_rois: int = 3

    def recrop_config(self):
        """惰性构造成 `loop.RecropConfig`（避免 tuning ↔ hybrid 的循环 import）。"""
        from src.hybrid.loop import RecropConfig

        return RecropConfig(**asdict(self))


# ── 档案本体 ──────────────────────────────────────────────────────────────

_LAYER_TYPES: dict[str, type] = {
    "router": RouterKnobs,
    "perception": PerceptionKnobs,
    "gate": GateKnobs,
    "loop": LoopKnobs,
    "recrop": RecropKnobs,
}


@dataclass(frozen=True)
class TuningProfile:
    """一份完整的调参档案。不可变，派生变体用 `dataclasses.replace`。"""

    name: str = "default"
    router: RouterKnobs = field(default_factory=RouterKnobs)
    perception: PerceptionKnobs = field(default_factory=PerceptionKnobs)
    gate: GateKnobs = field(default_factory=GateKnobs)
    loop: LoopKnobs = field(default_factory=LoopKnobs)
    recrop: RecropKnobs = field(default_factory=RecropKnobs)
    clauses: Mapping[str, bool] = field(
        default_factory=lambda: {key: False for key in CLAUSE_IDS}
    )

    # ── 构造 ──────────────────────────────────────────────────────────
    @classmethod
    def default(cls) -> "TuningProfile":
        """与 `v2.3.0` 行为逐位等价的那一份。"""
        return cls()

    @classmethod
    def from_dict(cls, data: Mapping[str, Any] | None, *, strict: bool = True) -> "TuningProfile":
        """从配置字典构造；`strict=True` 时未知键 / 未知条款一律报错。"""
        if data is None:
            return cls()
        if not isinstance(data, Mapping):
            raise ProfileError("profile 顶层必须是对象，得到 %s" % type(data).__name__)

        def _reject(where: str, key: str) -> None:
            message = "未知配置键 %s.%s" % (where, key)
            if strict:
                raise ProfileError(message)
            warnings.warn(message, stacklevel=3)

        # `schema_version` 由 `to_dict()` 写出来，读回时忽略（版本协商留给未来）。
        unknown = [
            key
            for key in data
            if key not in ("name", "schema_version") + PROFILE_LAYERS
        ]
        for key in unknown:
            _reject("profile", key)

        name = str(data.get("name") or "custom")
        kwargs: dict[str, Any] = {}
        for layer, kind in _LAYER_TYPES.items():
            raw = data.get(layer)
            if raw is None:
                continue
            if not isinstance(raw, Mapping):
                raise ProfileError("%s 必须是对象" % layer)
            allowed = {item.name for item in fields(kind)}
            for key in raw:
                if key not in allowed:
                    _reject(layer, key)
            kwargs[layer] = kind(**{k: v for k, v in raw.items() if k in allowed})
        clauses = _merge_clauses(data.get("clauses"), strict=strict)
        return cls(name=name, clauses=clauses, **kwargs)

    # ── 序列化 ────────────────────────────────────────────────────────
    def to_dict(self) -> dict[str, Any]:
        """可回灌 `from_dict` 的完整字典（含默认值，便于 diff）。"""
        return {
            "schema_version": PROFILE_SCHEMA_VERSION,
            "name": self.name,
            "router": asdict(self.router),
            "perception": asdict(self.perception),
            "gate": asdict(self.gate),
            "loop": asdict(self.loop),
            "recrop": asdict(self.recrop),
            "clauses": dict(self.clauses),
        }

    @classmethod
    def load(cls, path: str | Path, *, strict: bool = True) -> "TuningProfile":
        """读 `.json`；`.yaml/.yml` 在有 PyYAML 时也支持（无则给出明确报错）。"""
        target = Path(path)
        if not target.is_file():
            raise ProfileError("profile 不存在：%s" % target)
        text = target.read_text(encoding="utf-8")
        suffix = target.suffix.lower()
        if suffix in (".yaml", ".yml"):
            try:
                import yaml  # noqa: PLC0415 - 可选依赖，只在 .yaml 时导入
            except ModuleNotFoundError as exc:  # pragma: no cover - 环境相关
                raise ProfileError(
                    "读取 %s 需要 PyYAML：pip install pyyaml（或改用 .json）" % target.name
                ) from exc
            data = yaml.safe_load(text) or {}
        else:
            try:
                data = json.loads(text)
            except ValueError as exc:
                raise ProfileError("JSON 解析失败：%s: %s" % (target.name, exc)) from exc
        profile = cls.from_dict(data, strict=strict)
        return replace(profile, name=str(profile.name or target.stem))

    def save(self, path: str | Path) -> Path:
        """按后缀写 `.json` / `.yaml`。"""
        target = Path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        payload = self.to_dict()
        if target.suffix.lower() in (".yaml", ".yml"):
            try:
                import yaml  # noqa: PLC0415
            except ModuleNotFoundError as exc:  # pragma: no cover - 环境相关
                raise ProfileError("写 .yaml 需要 PyYAML") from exc
            target.write_text(
                yaml.safe_dump(payload, allow_unicode=True, sort_keys=False),
                encoding="utf-8",
            )
        else:
            target.write_text(
                json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
            )
        return target

    # ── 派生 / 查询 ───────────────────────────────────────────────────
    def with_knob(self, layer: str, key: str, value: Any) -> "TuningProfile":
        """返回替换了单个旋钮的新档案（原对象不变）。"""
        if layer not in _LAYER_TYPES:
            raise ProfileError("未知层 %s" % layer)
        current = getattr(self, layer)
        if not hasattr(current, key):
            raise ProfileError("未知旋钮 %s.%s" % (layer, key))
        return replace(self, **{layer: replace(current, **{key: value})})

    def with_clause(self, key: str, enabled: bool) -> "TuningProfile":
        if key not in CLAUSE_IDS:
            raise ProfileError("未知条款 %s" % key)
        clauses = dict(self.clauses)
        clauses[key] = bool(enabled)
        return replace(self, clauses=clauses)

    def clause(self, key: str) -> bool:
        return bool(self.clauses.get(key, False))

    def flattened(self, layers: tuple[str, ...] = ("router", "perception", "gate", "loop")) -> dict:
        """`{"gate.media_issue_penalty": 3.0, …}`，给寻优器当参数向量。"""
        out: dict[str, float] = {}
        for layer in layers:
            if layer not in _LAYER_TYPES:
                continue
            for key, value in asdict(getattr(self, layer)).items():
                if isinstance(value, bool):
                    continue
                out["%s.%s" % (layer, key)] = value
        return out

    def recrop_config(self):
        """等价于 `loop.RecropConfig`，供 `_loop_phase(recrop=…)` 直接用。"""
        return self.recrop.recrop_config()

    def clause_block(self) -> str:
        """把开启的条款渲染成提示词片段；全关时返回空串（`default` 逐位等价）。"""
        return render_clauses(self.clauses)


def _merge_clauses(raw: Any, *, strict: bool) -> dict[str, bool]:
    base = {key: False for key in CLAUSE_IDS}
    if raw is None:
        return base
    if not isinstance(raw, Mapping):
        raise ProfileError("clauses 必须是对象")
    for key, value in raw.items():
        if key not in CLAUSE_IDS:
            message = "未知条款 %s" % key
            if strict:
                raise ProfileError(message)
            warnings.warn(message, stacklevel=3)
            continue
        base[key] = bool(value)
    return base


# ── 条款渲染（100% 通用表述，不含页面名与像素常数）────────────────────────

#: 条款 id → 提示词文案。生产代码里**不许**出现具体页面名或写死像素。
_CLAUSE_TEXTS: dict[str, str] = {}


def render_clauses(clauses: Mapping[str, bool] | None) -> str:
    """把开启的条款拼成一段提示词；没有任何条款开启时返回空串。"""
    if not clauses:
        return ""
    lines = [
        _CLAUSE_TEXTS[key]
        for key in CLAUSE_IDS
        if clauses.get(key) and key in _CLAUSE_TEXTS
    ]
    if not lines:
        return ""
    return "\n\n## 本档案额外约束\n" + "\n".join(lines)
