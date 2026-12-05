# -*- coding: utf-8 -*-
"""离线调参组件：`TuningProfile` 外置、离线重放、寻优与数据集分桶。

这个包**不 import** `src.hybrid.*`（除 `recrop` 的惰性解析），也不改任何模块级
全局变量：所有旋钮都靠显式参数透传，多个并发候选各自的 profile 互不可见。
"""

from __future__ import annotations

from src.tuning.profile import (
    CLAUSE_IDS,
    PROFILE_LAYERS,
    GateKnobs,
    LoopKnobs,
    PerceptionKnobs,
    ProfileError,
    RecropKnobs,
    RouterKnobs,
    TuningProfile,
)

__all__ = [
    "CLAUSE_IDS",
    "PROFILE_LAYERS",
    "GateKnobs",
    "LoopKnobs",
    "PerceptionKnobs",
    "ProfileError",
    "RecropKnobs",
    "RouterKnobs",
    "TuningProfile",
]
