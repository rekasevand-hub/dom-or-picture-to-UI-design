"""原型工具适配器工厂。"""
from __future__ import annotations

from pathlib import Path

from src.app.services.rendering.axure_adapter import AxureRPAdapter
from src.app.services.rendering.figma_adapter import FigmaBridgeAdapter
from src.app.services.rendering.figma_batch_adapter import FigmaBatchAdapter
from src.app.services.rendering.figma_plan_adapter import FigmaPlanAdapter
from src.app.services.rendering.html_adapter import HTMLAdapter
from src.app.services.rendering.js_design_adapter import JSDesignAdapter
from src.app.services.rendering.mocking_bot_adapter import MockingBotAdapter
from src.app.services.rendering.svg_adapter import SVGMockAdapter
from src.config import Config


def _batch_supported(url: str) -> tuple[bool, str]:
    """握手探测：旧插件没有 bridge_capabilities 时安静回退 legacy。"""
    probe = FigmaBridgeAdapter(url, timeout=6)
    try:
        probe.connect()
        caps = probe._send("bridge_capabilities", {}) or {}
        supported = "materialize_plan" in set(caps.get("capabilities") or [])
        return supported, str(caps.get("bridgeBuild") or "?")
    except Exception as exc:  # noqa: BLE001 - 探测失败只影响选择，不影响渲染
        return False, "%s: %s" % (type(exc).__name__, exc)
    finally:
        try:
            probe.disconnect()
        except Exception:
            pass


def build_adapter(tool: str, config: Config) -> "PrototypeAdapter":
    """根据配置创建对应的原型工具适配器。"""
    if tool == "figma":
        emitter = str(getattr(config, "figma_emitter", "auto") or "auto").lower()
        if emitter == "plan":
            # v3.1.0 无头：零 WS / 零 bridge 配置，落盘 figma_plan.json + prototype.svg
            output_dir = getattr(config, "output_dir", None) or Path("output")
            return FigmaPlanAdapter(
                output_dir,
                svg_font_stack=getattr(config, "svg_font_stack", None),
            )
        if emitter == "batch":
            return FigmaBatchAdapter(config.figma_bridge_url)
        if emitter == "legacy":
            return FigmaBridgeAdapter(config.figma_bridge_url)
        supported, build = _batch_supported(config.figma_bridge_url)
        if supported:
            print("[figma] emitter=auto -> batch（bridgeBuild=%s）" % build)
            return FigmaBatchAdapter(config.figma_bridge_url)
        print("[figma] emitter=auto -> legacy（插件不支持 materialize_plan：%s）" % build)
        return FigmaBridgeAdapter(config.figma_bridge_url)
    if tool == "jsdesign":
        return JSDesignAdapter(config.jsdesign_api_base, config.jsdesign_token)
    if tool == "mockingbot":
        return MockingBotAdapter(config.mockingbot_api_base, config.mockingbot_token)
    if tool == "svg":
        output = config.output_dir / "prototype.svg"
        return SVGMockAdapter(output, font_stack=config.svg_font_stack)
    if tool == "axure":
        # v2：从零生成 `.rp`（不再需要骨架 / 清单；文档级模板由写入层自带）。
        return AxureRPAdapter(config.output_dir / "prototype.rp")
    if tool == "html":
        return HTMLAdapter(config.output_dir)
    raise ValueError(f"未知的原型工具: {tool}")
