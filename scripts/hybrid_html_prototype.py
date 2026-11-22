# -*- coding: utf-8 -*-
"""薄 CLI 入口：混合路线（图 → 真值包 → VLM 出 HTML → 现有 dom 发射）。

实现在 `src/hybrid/`（`core` 确定性管线 + `cli` 参数与预设），这里只做两件事：
1. 把项目根塞进 `sys.path`，让历史命令 `python scripts/hybrid_html_prototype.py ...` 照旧能跑；
2. 把 `core` 的全部符号（**含下划线私有函数与常量**）透出到本模块，历史复现脚本与
   单测里 `from hybrid_html_prototype import _group_card_grids` 这种写法不用改。
"""

from __future__ import annotations

import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from src.hybrid import core as _core  # noqa: E402
from src.hybrid.cli import PRESETS, _parser, main, resolve_options, run_hybrid  # noqa: E402,F401

for _name, _value in vars(_core).items():
    if _name.startswith("__") or _name in globals():
        continue
    globals()[_name] = _value

del _name, _value

if __name__ == "__main__":
    raise SystemExit(main())
