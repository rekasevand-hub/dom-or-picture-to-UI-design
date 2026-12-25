"""渲染控制器：把 DesignSpec 输出到目标原型工具。"""
from __future__ import annotations

import base64
import logging
from pathlib import Path
from typing import Any

from src.app.services.contracts import DeliveryProfile
from src.app.services.delivery.runtime_delivery import (
    ContractDeliveryBundle,
    DeliveryAcceptance,
    DeliveryContractError,
    build_runtime_delivery,
    emit_runtime_delivery,
)
from src.app.services.rendering import build_adapter
from src.config import Config

logger = logging.getLogger(__name__)


def _record_root_frame(adapter) -> None:
    """记下 `render_design` 建的**根画板** id（导出真机图要用）。

    `render_design` 把根画板 id 留在局部变量里，不写回 adapter；导出只能自己抓。
    只包一层 `create_frame`（第一个被创建的就是根画板），不碰任何绘制逻辑，
    **也不碰 `flush()`**——flush 里除了 disconnect 还有 `finalize_semantic_componentization()`，
    置空它会丢掉画完之后的收尾批次（v1.6 首版就是这么把稿子导成 59KB 残图的）。
    """
    original = adapter.create_frame

    def _create_frame(spec):
        node_id = original(spec)
        if node_id and not getattr(adapter, "_root_frame_id", None):
            adapter._root_frame_id = node_id
        return node_id

    adapter.create_frame = _create_frame


def _export_figma_png(adapter, output_dir) -> dict[str, Any] | None:
    """把刚画好的画板导出成 `<output_dir>/figma/export.png`。

    为什么要补这一层：`render_design()` 只往 Figma 里画，**不导出**。hybrid 路线自己
    有 `export_figma()`，而 `--route omni-cv --tool figma` / `--route dom --tool figma`
    走这里时只画画板，用户拿不到真机图（冷启动盲测里踩过）。这里复用适配器已有的
    `export_frame`，不改任何重建/绘制算法。
    """
    frame_id = getattr(adapter, "_root_frame_id", None)
    if not frame_id or not hasattr(adapter, "_send"):
        return None
    try:
        payload = adapter._send("export_frame", {"nodeId": frame_id, "scale": 1})
    except Exception as exc:  # noqa: BLE001 - 导出失败不该把已经画好的稿子带崩
        logger.warning("Figma 画板导出失败：%s: %s", type(exc).__name__, exc)
        return None
    encoded = str((payload or {}).get("base64") or "")
    if not encoded:
        logger.warning("Figma 导出没有返回 PNG 字节（frame=%s）", frame_id)
        return None
    target = Path(output_dir) / "figma" / "export.png"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(base64.b64decode(encoded))
    print("[emit] figma export -> %s" % target)
    return {"path": str(target), "bytes": target.stat().st_size, "frame_id": frame_id}


class RenderingController:
    """负责把 DesignSpec 渲染到具体原型工具。"""

    def __init__(self, config: Config) -> None:
        self.config = config

    def render(
        self,
        design: dict[str, Any],
        tool: str,
        *,
        capture_sidecar: Any = None,
        acceptance: DeliveryAcceptance | None = None,
    ) -> ContractDeliveryBundle | None:
        delivery_profile: DeliveryProfile = self.config.delivery_profile
        bundle: ContractDeliveryBundle | None = None
        if delivery_profile == "contract-v2":
            if capture_sidecar is None or acceptance is None:
                missing = []
                if capture_sidecar is None:
                    missing.append("capture_sidecar")
                if acceptance is None:
                    missing.append("acceptance")
                raise DeliveryContractError(
                    (
                        _delivery_input_issue(
                            "missing-delivery-input",
                            ",".join(missing),
                            "contract-v2 requires validated capture evidence and acceptance input",
                        ),
                    )
                )
            bundle = build_runtime_delivery(
                capture_sidecar,
                design,
                acceptance,
                delivery_profile=delivery_profile,
            )
            emit_runtime_delivery(bundle, self.config.output_dir)

        adapter = build_adapter(tool, self.config)
        adapter.connect()
        try:
            # 只有 Figma 画板能导出真机图；axure 走 .rp，不在这里。
            # v3.1.0：无头 plan 发射器（supports_export_png=False）跳过二次 connect 与导出。
            export_hook = (
                tool == "figma"
                and hasattr(adapter, "_send")
                and getattr(adapter, "supports_export_png", True)
            )
            if export_hook:
                _record_root_frame(adapter)
            # 正常走完 render_design：末尾的 flush() 会 finalize + 断开连接，
            # 所有绘制/收尾批次都在这一步落盘。
            adapter.render_design(design)
            if export_hook:
                # 导出必须发生在 flush **之后**，否则拿到的是半张图；
                # 所以在断开后重连一次专做导出，再由 finally 统一断开。
                adapter.connect()
                _export_figma_png(adapter, self.config.output_dir)
        finally:
            adapter.disconnect()
        return bundle


def _delivery_input_issue(code: str, path: str, message: str):
    from src.app.services.contracts import ValidationIssue

    return ValidationIssue(code=code, path=path, message=message)
