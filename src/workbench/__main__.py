"""`python -m src.workbench` 启动入口（默认 0.0.0.0:8787 局域网访问）。"""

from __future__ import annotations

import argparse
import sys

from . import __version__
from .app import create_app
from .config import WorkbenchConfig


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Figma Auto Agent v3.0 Web 工作台后端")
    parser.add_argument("--host", default=None, help="监听地址（默认读 WORKBENCH_HOST 或 0.0.0.0）")
    parser.add_argument("--port", type=int, default=None, help="监听端口（默认读 WORKBENCH_PORT 或 8787）")
    parser.add_argument("--data-dir", default=None, help="数据目录（默认读 WORKBENCH_DATA_DIR 或 output/_workbench）")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    config = WorkbenchConfig.from_env()
    if args.host is not None:
        config.host = args.host
    if args.port is not None:
        config.port = int(args.port)
    if args.data_dir is not None:
        from .config import _normalize_data_dir

        config.data_dir = _normalize_data_dir(args.data_dir)
    config.ensure_dirs()
    app = create_app(config)

    print(f"[workbench] v{__version__} 数据目录: {config.data_dir}")
    print(f"[workbench] 局域网模式: {'是' if config.lan_mode else '否（仅本机回环）'}")
    for url in config.advertised_urls():
        label = "本机回环" if "127.0.0.1" in url else "局域网访问"
        print(f"[workbench] {label}: {url}")
    if config.auth_required:
        print("[workbench] 访问口令: 已启用（Cookie / Bearer）")
    else:
        print("[workbench] 访问口令: 未启用（同一局域网内可免密访问）")

    import uvicorn

    uvicorn.run(app, host=config.host, port=config.port, log_level="info")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
