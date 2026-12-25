# -*- coding: utf-8 -*-
"""打包 Figma 本地插件 zip（纯标准库，零新依赖）。

用法：
    python scripts/build_figma_plugin.py
    python scripts/build_figma_plugin.py --out output/_v310_headless_figma/plugin_dist

产物：`figma-workbench-plugin-<BRIDGE_BUILD>.zip`（根目录含 manifest.json / code.js / ui.html / README.txt），
可直接上传腾讯云 COS 并配置 `WORKBENCH_PLUGIN_DOWNLOAD_URL`。
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.workbench.plugin_package import build_plugin_zip_bytes  # noqa: E402

DEFAULT_OUT = ROOT / "output" / "_v310_headless_figma" / "plugin_dist"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="打包 Figma 本地插件 zip（含 README 导入指南）")
    parser.add_argument(
        "--out",
        default=str(DEFAULT_OUT),
        help="输出目录（默认 output/_v310_headless_figma/plugin_dist）",
    )
    args = parser.parse_args(argv)
    out_dir = Path(args.out)
    if not out_dir.is_absolute():
        out_dir = ROOT / out_dir
    try:
        data, meta = build_plugin_zip_bytes(ROOT)
    except Exception as exc:  # noqa: BLE001
        print(f"[build_figma_plugin] 失败：{type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    out_dir.mkdir(parents=True, exist_ok=True)
    target = out_dir / meta["filename"]
    target.write_bytes(data)
    print(f"[build_figma_plugin] plugin zip -> {target}")
    print(f"[build_figma_plugin] bridge_build={meta['bridge_build']}")
    print(f"[build_figma_plugin] size={meta['size']} bytes  sha256={meta['sha256']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
