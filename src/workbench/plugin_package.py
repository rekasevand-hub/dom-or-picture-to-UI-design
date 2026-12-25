"""Figma 插件包离线打包（纯标准库）：供 `scripts/build_figma_plugin.py` 生成待上传 COS 的 zip。

v3.1.1 起工作台运行期不再实时打包（插件分发只走 `WORKBENCH_PLUGIN_DOWNLOAD_URL` 的 COS 链接），
本模块仅在离线构建脚本 / 单测中使用。

单一真源：`figma_bridge/code.js` 里的 `BRIDGE_BUILD` 常量。打包产物
`figma-workbench-plugin-<BRIDGE_BUILD>.zip` 根目录含 `manifest.json / code.js / ui.html / README.txt`。
"""

from __future__ import annotations

import hashlib
import io
import re
import zipfile
from pathlib import Path
from typing import Any

PLUGIN_FILES = ("manifest.json", "code.js", "ui.html")
_BRIDGE_BUILD_RE = re.compile(r'^\s*const\s+BRIDGE_BUILD\s*=\s*"([^"]+)"', re.MULTILINE)
_ANY_BUILD_RE = re.compile(r'BRIDGE_BUILD\s*=\s*"([^"]+)"')
_FIXED_DATE_TIME = (2026, 12, 25, 0, 0, 0)


def read_bridge_build(project_root: Path | None = None) -> str:
    root = Path(project_root) if project_root is not None else Path(__file__).resolve().parents[2]
    code_path = root / "figma_bridge" / "code.js"
    try:
        text = code_path.read_text(encoding="utf-8")
    except OSError:
        return "unknown"
    match = _BRIDGE_BUILD_RE.search(text) or _ANY_BUILD_RE.search(text)
    return match.group(1).strip() if match else "unknown"


def plugin_zip_filename(build: str | None = None, project_root: Path | None = None) -> str:
    resolved = build or read_bridge_build(project_root)
    return f"figma-workbench-plugin-{resolved}.zip"


def plugin_readme(build: str) -> str:
    return (
        "UI Workbench Bridge · Figma 本地插件包\n"
        f"Bridge Build: {build}\n"
        "============================================================\n"
        "\n"
        "用途：在本地 Figma Desktop 里把工作台产出的 .figma-plan.json 1~2 秒物化为原生可编辑节点。\n"
        "插件不联网（manifest networkAccess.allowedDomains = none），仅读取你选择的本地计划包。\n"
        "\n"
        "三步导入指南：\n"
        "  1. 解压本 zip 到一个全新目录（例如 文档\\figma-workbench-plugin-2026-12-25\\）。\n"
        "  2. 打开 Figma Desktop（仅桌面版；Figma 网页版请直接把 prototype.svg 拖进画布）。\n"
        "     菜单 Plugins → Development → Import plugin from manifest...，选择本目录下的 manifest.json。\n"
        "  3. 运行插件，点击「导入 Figma 计划包（.figma-plan.json）」选择工作台下载的计划包即可。\n"
        "\n"
        "提示：\n"
        "  - 若 Figma 菜单里仍显示旧插件或新代码不生效：这是 manifest.id 缓存导致的路径复用。\n"
        "    请先在 Plugins → Development 中删除旧插件（或直接用新解压目录重新导入），再运行；\n"
        "    插件窗口底部会显示当前 build 号，请核对与本 README 顶部一致。\n"
        "  - 极简流程：不需要打开本地 WebSocket 桥（:8765）；高级区仍保留旧版桥接入口以兼容旧流程。\n"
        "  - 计划包由服务端无头产出（figma_plan.json），同时附带的 prototype.svg 可用于 Figma 网页版兜底。\n"
    )


def build_plugin_zip_bytes(project_root: Path | None = None) -> tuple[bytes, dict[str, Any]]:
    """返回 (zip 字节, 元信息)。文件与时间戳固定，便于得到稳定 sha256。"""
    root = Path(project_root) if project_root is not None else Path(__file__).resolve().parents[2]
    bridge_dir = root / "figma_bridge"
    build = read_bridge_build(root)
    filename = plugin_zip_filename(build)
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for name in (*PLUGIN_FILES, "README.txt"):
            if name == "README.txt":
                payload = plugin_readme(build).encode("utf-8")
            else:
                source = bridge_dir / name
                if not source.is_file():
                    raise FileNotFoundError(f"figma_bridge/{name} 不存在")
                payload = source.read_bytes()
            info = zipfile.ZipInfo(name, date_time=_FIXED_DATE_TIME)
            info.compress_type = zipfile.ZIP_DEFLATED
            info.external_attr = 0o644 << 16
            archive.writestr(info, payload)
    data = buffer.getvalue()
    meta = {
        "bridge_build": build,
        "filename": filename,
        "size": len(data),
        "sha256": hashlib.sha256(data).hexdigest(),
    }
    return data, meta


def plugin_build_info(project_root: Path | None = None) -> dict[str, Any]:
    _data, meta = build_plugin_zip_bytes(project_root)
    return meta
