"""v3.0 Web 工作台后端（局域网任务队列）。"""

from __future__ import annotations

from .config import WorkbenchConfig


def _resolve_version() -> str:
    """版本号单一真源：仓库内读取根 `VERSION`；安装态回退包元数据。"""
    try:
        from src.app.version import app_version

        value = app_version()
        if value and value != "0.0.0":
            return value
    except Exception:
        pass
    try:
        from importlib.metadata import version as _dist_version

        value = _dist_version("figma-auto-agent")
        if value:
            return value
    except Exception:
        pass
    return "3.1.1"


__version__ = _resolve_version()

__all__ = ["__version__", "WorkbenchConfig"]
