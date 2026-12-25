"""兼容入口：打包元数据（版本/依赖/双 console script/静态资产）统一由 pyproject.toml 声明。

版本号仍单一定义在仓库根 `VERSION`（pyproject 通过 dynamic version 读取）。
"""
from __future__ import annotations

from setuptools import setup

if __name__ == "__main__":
    setup()
