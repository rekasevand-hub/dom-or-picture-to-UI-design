"""任务启动前防空烧预检：按 route/tool 校验前置依赖。"""

from __future__ import annotations

from typing import Any

from .config import WorkbenchConfig
from .services import (
    probe_figma_bridge,
    probe_llm_key,
    probe_omniparser,
)

BRIDGE_GUIDE = (
    "Figma Bridge (:{port}) 未运行或不可达。请在宿主机执行 "
    "POST /api/services/figma_bridge/start（或手动 python -m src.app.services.bridge_server），"
    "并在 Figma 中连接插件后重试。"
)
OMNIPARSER_DOWN_GUIDE = (
    "OmniParser 服务 {url} 未运行或不可达。请先启动 OmniParser 服务"
    "（POST /api/services/omniparser/start 或 python -m "
    "src.app.services.omniparser.omniparser_server）后重试。"
)
OMNIPARSER_LOADING_GUIDE = (
    "OmniParser 服务已启动但模型尚未加载完成（model_loaded=false），请稍候重试。"
)
LLM_KEY_GUIDE = (
    "未检测到视觉模型 Key（环境变量或 .env 中的 VISION_API_KEY）。"
    "hybrid 路线需要调用视觉模型，请在宿主机配置后重试。"
)


def _check(name: str, ok: bool, detail: str) -> dict[str, Any]:
    return {"name": name, "ok": bool(ok), "detail": detail}


def run_preflight(job: dict[str, Any], config: WorkbenchConfig) -> dict[str, Any]:
    route = str(job.get("route") or "")
    tool = str(job.get("tool") or "")
    reuse = bool(job.get("reuse_of")) or job.get("kind") == "reuse"

    checks: list[dict[str, Any]] = []
    errors: list[str] = []

    emitter = str(getattr(config, "figma_emitter", "plan") or "plan").strip().lower()
    if tool == "figma" and emitter != "plan":
        # 仅显式旧直连桥模式（legacy/auto/batch/ws）才检查 :8765；
        # v3.1.0 默认无头（plan）直接放行，产出 figma_plan.json + prototype.svg。
        probe = probe_figma_bridge(config)
        ok = bool(probe.get("reachable") and probe.get("ws_ok", True))
        if not ok:
            message = BRIDGE_GUIDE.format(port=config.figma_bridge_port)
            if probe.get("ws_error"):
                message += f"（探测详情：{probe.get('ws_error')}）"
            checks.append(_check("figma_bridge", False, message))
            errors.append(message)
        else:
            checks.append(
                _check("figma_bridge", True, f"Figma Bridge 可达 ({config.figma_bridge_url})")
            )

    if route == "omni-cv":
        probe = probe_omniparser(config)
        if not probe.get("reachable") or not probe.get("ok"):
            message = OMNIPARSER_DOWN_GUIDE.format(url=config.omniparser_url)
            checks.append(_check("omniparser", False, message))
            errors.append(message)
        elif not probe.get("model_loaded"):
            checks.append(_check("omniparser", False, OMNIPARSER_LOADING_GUIDE))
            errors.append(OMNIPARSER_LOADING_GUIDE)
        else:
            checks.append(_check("omniparser", True, "OmniParser 就绪 (model_loaded=true)"))

    if route == "hybrid" and not reuse:
        probe = probe_llm_key(config)
        if not probe.get("present"):
            checks.append(_check("llm_key", False, LLM_KEY_GUIDE))
            errors.append(LLM_KEY_GUIDE)
        else:
            checks.append(
                _check("llm_key", True, f"{probe.get('env', 'VISION_API_KEY')} 已配置")
            )

    return {
        "ok": not errors,
        "checks": checks,
        "errors": errors,
    }
