# -*- coding: utf-8 -*-
"""v3.1.0 无头 Figma 计划包发射器：收集 → 落盘 figma_plan.json + prototype.svg。

设计目标（与 Step 0 摸底报告方案 A 一致）：
- 完全复用 `FigmaBatchAdapter` 的收集器（`_send` 拦截 `create_*` → local id ops、
  `create_image` 拆出 base64 到 assets[sha256]、`create_vector` 归一化 SVG），
  保证计划包的 ops 与生产 `--figma-emitter batch` 经 WS 下发的 `plan.ops` **同源同字节**；
- 不做任何网络连接：`connect()` / `disconnect()` 均为 no-op，不读 `figma_bridge.config.json`，
  也不依赖 `websocket-client`（`FigmaBridgeAdapter.__init__` 的两项硬依赖全部绕开）；
- `_commit()` 写 `<output_dir>/figma_plan.json`（schema `figma-plan/1.0`），并顺带用
  生产同一套 `SVGMockAdapter` 对同源 design 产出 `<output_dir>/prototype.svg`
  （零插件兜底，零二次采集）。
- 节点渲染 / 字体 / 阴影 / 布局语义 0 改动：全部由继承的 `FigmaBridgeAdapter` 绘制逻辑产生。
"""

from __future__ import annotations

import json
import logging
import re
from pathlib import Path
from typing import Any

from src.app.services.rendering.figma_batch_adapter import (
    FigmaBatchAdapter,
    collect_fonts,
)

logger = logging.getLogger(__name__)

PLAN_SCHEMA = "figma-plan/1.0"
PLUGIN_BUILD_FALLBACK = "2026-12-25-v310-headless-plan-import"
_BRIDGE_BUILD_RE = re.compile(r'BRIDGE_BUILD\s*=\s*"([^"]+)"')
_DEFAULT_BRIDGE_BUILD_RE = re.compile(r'^\s*const\s+BRIDGE_BUILD\s*=\s*"([^"]+)"', re.MULTILINE)


def read_plugin_bridge_build(project_root: Path | None = None) -> str:
    """从 `figma_bridge/code.js` 读取 BRIDGE_BUILD（单一真源），失败回退常量。"""
    root = Path(project_root) if project_root is not None else Path(__file__).resolve().parents[4]
    code_path = root / "figma_bridge" / "code.js"
    try:
        text = code_path.read_text(encoding="utf-8")
    except OSError:
        return PLUGIN_BUILD_FALLBACK
    match = _DEFAULT_BRIDGE_BUILD_RE.search(text) or _BRIDGE_BUILD_RE.search(text)
    return match.group(1).strip() if match else PLUGIN_BUILD_FALLBACK


def _design_name(design: dict[str, Any], output_dir: Path) -> str:
    for candidate in (
        design.get("name"),
        design.get("title"),
        (design.get("canvas") or {}).get("name"),
        (design.get("_meta") or {}).get("title"),
        (design.get("_meta") or {}).get("name"),
    ):
        text = str(candidate or "").strip()
        if text:
            return text
    return output_dir.name or "Screen"


class FigmaPlanAdapter(FigmaBatchAdapter):
    """离线计划包发射器：与 batch 同源收集，但不连 WS，落盘 plan + SVG。"""

    #: 无头模式没有 `figma/export.png`：RenderingController 据此跳过后置导出与二次 connect
    supports_export_png = False

    def __init__(
        self,
        output_dir: str | Path,
        *,
        svg_font_stack: str | None = None,
        bridge_build: str | None = None,
        write_svg: bool = True,
        plugin_root: str | Path | None = None,
    ):
        # 刻意不调用 FigmaBridgeAdapter/FigmaBatchAdapter.__init__：
        # 它们会 load_bridge_config()（缺 figma_bridge.config.json 直接抛错）并 import websocket。
        self.output_dir = Path(output_dir)
        self.svg_font_stack = svg_font_stack
        self.bridge_build = bridge_build or read_plugin_bridge_build(
            Path(plugin_root) if plugin_root is not None else None
        )
        self.write_svg = bool(write_svg)
        self.plan_path = self.output_dir / "figma_plan.json"
        self.svg_path = self.output_dir / "prototype.svg"
        self.plan_stats: dict[str, Any] = {}
        self._init_collection_state()
        # 继承的渲染/审阅状态（最小集合，与 FigmaBridgeAdapter.__init__ 的默认值一致）
        self.ws = None
        self._root_frame_id: str | None = None
        self.bridge_url = ""
        self.timeout = 0.0
        self.config_path = None
        self._client_config = None
        self.client_id = ""
        self.client_token = None
        self.auth_token = None
        self.allow_legacy_job_ids = False
        self._websocket = None
        self._semantic_rendered: dict[str, Any] = {}
        self._semantic_componentization_attempted = False
        self.semantic_componentization_result: dict[str, Any] | None = None
        self._native_text_nodes: list[dict[str, Any]] = []
        self._native_image_nodes: list[dict[str, Any]] = []
        self._native_expected_design: dict[str, Any] | None = None
        self.last_native_audit: dict[str, Any] = {}
        self.last_native_render_report: dict[str, Any] = {}

    # ── 零网络传输层 ──────────────────────────────────────────────────────
    def connect(self) -> None:
        return

    def disconnect(self) -> None:
        return

    # ── 提交期：落盘计划包 + 同源 SVG ────────────────────────────────────
    def _commit(self) -> None:
        if not self._ops:
            return
        self.output_dir.mkdir(parents=True, exist_ok=True)
        design = self._native_expected_design or {}
        canvas = design.get("canvas") or {}
        assets = {str(sha).lower(): encoded for sha, encoded in self._assets.items()}
        fonts = collect_fonts(self._ops)
        plan = {
            "schema": PLAN_SCHEMA,
            "bridge_build": self.bridge_build,
            "design_name": _design_name(design, self.output_dir),
            "canvas": {
                "width": int(canvas.get("width") or 0),
                "height": int(canvas.get("height") or 0),
            },
            "stats": {
                "ops": len(self._ops),
                "images": len(assets),
                "fonts": len(fonts),
            },
            "assets": assets,
            "fonts": fonts,
            "ops": self._ops,
        }
        plan_text = json.dumps(plan, ensure_ascii=False)
        self.plan_path.write_text(plan_text, encoding="utf-8")

        svg_bytes = 0
        svg_error: str | None = None
        if self.write_svg and design:
            try:
                from src.app.services.rendering.svg_adapter import SVGMockAdapter

                svg_adapter = SVGMockAdapter(
                    self.svg_path, font_stack=self.svg_font_stack
                )
                svg_adapter.connect()
                svg_adapter.render_design(design)
                svg_bytes = self.svg_path.stat().st_size if self.svg_path.is_file() else 0
            except Exception as exc:  # noqa: BLE001 - SVG 兜底失败不应吞掉主计划包
                svg_error = f"{type(exc).__name__}: {exc}"
                logger.warning("plan 模式生成 prototype.svg 失败：%s", svg_error)

        self.plan_stats = {
            "mode": "plan",
            "planPath": str(self.plan_path),
            "svgPath": str(self.svg_path) if svg_bytes else None,
            "planBytes": len(plan_text.encode("utf-8")),
            "svgBytes": svg_bytes,
            "ops": len(self._ops),
            "images": len(assets),
            "fonts": len(fonts),
            "bridgeBuild": self.bridge_build,
        }
        if svg_error:
            self.plan_stats["svgError"] = svg_error
        self.batch_metrics.update(self.plan_stats)
        logger.info(
            "[emit] figma plan -> %s (%d ops, %d images, %d fonts, %d B) · svg=%s (%d B)",
            self.plan_path,
            len(self._ops),
            len(assets),
            len(fonts),
            self.plan_stats["planBytes"],
            self.svg_path.name if svg_bytes else "skipped",
            svg_bytes,
        )
