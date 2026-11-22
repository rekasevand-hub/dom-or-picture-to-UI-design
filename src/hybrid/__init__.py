# -*- coding: utf-8 -*-
"""Hybrid 路线（图 → 真值包 → VLM 出 HTML → 现有 dom 发射）。

对外只有两层：
- `core`：确定性感知 / 提示词 / 模型调用 / 门禁 / 双端发射（无 CLI 依赖）
- `cli`：命令行入口与 `src.main --route hybrid` 的接线

调用方一般只需要 `from src.hybrid import run_hybrid`。
"""

from __future__ import annotations

from . import core
from .cli import PRESETS, run_hybrid, run_hybrid_from_main

__all__ = ["core", "PRESETS", "run_hybrid", "run_hybrid_from_main"]
