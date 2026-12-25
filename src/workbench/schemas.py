"""请求模型与输入校验（上传魔数、URL 协议、任务选项组合）。"""

from __future__ import annotations

from typing import Any
from urllib.parse import urlsplit

from pydantic import BaseModel, Field

SCREENSHOT_ROUTES = ("hybrid", "omni-cv")
PAGE_ROUTES = ("dom",)
ALL_TOOLS = ("svg", "figma", "axure")
HYBRID_PRESETS = ("fast", "quality", "refine")
HYBRID_TIERS = ("economy", "medium", "flagship")
#: v3.1.1 前端移除「预设」下拉后：未显式指定 preset 时按档位自动推导
#: （economy → fast；medium / flagship → refine；未给 tier 时按引擎默认 medium → refine）。
TIER_DEFAULT_PRESET: dict[str, str] = {
    "economy": "fast",
    "medium": "refine",
    "flagship": "refine",
}
DEFAULT_TIER_PRESET = "refine"


def derive_hybrid_preset(tier: Any = None) -> str:
    """按档位推导 hybrid 预设；未知/缺省档位按 medium 口径返回 refine。"""
    tier_value = str(tier or "").strip().lower()
    return TIER_DEFAULT_PRESET.get(tier_value, DEFAULT_TIER_PRESET)

ALLOWED_TOOLS_BY_ROUTE: dict[str, tuple[str, ...]] = {
    "hybrid": ("figma", "axure"),
    "omni-cv": ("figma", "axure", "svg"),
    "dom": ("figma", "axure", "svg"),
}

DEFAULT_TOOL_BY_ROUTE: dict[str, str] = {
    "hybrid": "figma",
    "omni-cv": "svg",
    "dom": "svg",
}

STAGE_LABELS: dict[str, str] = {
    "queued": "排队中",
    "preparing": "准备中",
    "perception": "感知/采集",
    "r1": "首轮生成",
    "loop": "局部闭环",
    "emit": "发射/导出",
    "done": "完成",
}


class WorkbenchInputError(ValueError):
    """用户输入不合法（映射为 4xx，而不是 500）。"""

    def __init__(self, message: str, status_code: int = 422) -> None:
        super().__init__(message)
        self.status_code = int(status_code)


class LoginRequest(BaseModel):
    token: str = Field(..., min_length=1)


def parse_bool(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if value is None:
        return False
    return str(value).strip().lower() in {"1", "true", "yes", "on"}


def detect_image_kind(data: bytes) -> str | None:
    """只按真实魔数识别 PNG/JPEG/WebP，返回扩展名。"""
    if not data:
        return None
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    if data.startswith(b"\xff\xd8\xff"):
        return "jpg"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "webp"
    return None


def validate_image_bytes(data: bytes, max_bytes: int) -> str:
    """校验大小与魔数；返回扩展名。"""
    if not data:
        raise WorkbenchInputError("图片内容为空")
    if len(data) > int(max_bytes):
        limit_mb = int(max_bytes) / (1024 * 1024)
        raise WorkbenchInputError(
            f"图片超过大小上限（{limit_mb:.1f} MB）", status_code=413
        )
    kind = detect_image_kind(data)
    if kind is None:
        raise WorkbenchInputError("仅支持 PNG / JPEG / WebP 图片（按文件内容校验）")
    return kind


def validate_url(value: Any) -> str:
    """网页任务只允许 http/https；严禁 file/javascript/data。"""
    if not isinstance(value, str):
        raise WorkbenchInputError("url 必须是字符串")
    text = value.strip()
    if not text:
        raise WorkbenchInputError("url 不能为空")
    if len(text) > 2048:
        raise WorkbenchInputError("url 过长（最多 2048 字符）")
    if any(ch.isspace() or ord(ch) < 0x20 for ch in text):
        raise WorkbenchInputError("url 含有空白或控制字符")
    try:
        parsed = urlsplit(text)
    except ValueError as exc:
        raise WorkbenchInputError(f"url 无法解析: {exc}") from exc
    scheme = (parsed.scheme or "").lower()
    if scheme not in {"http", "https"}:
        raise WorkbenchInputError(
            f"url 只允许 http:// 或 https://（拒绝 {scheme or '空'} 协议）"
        )
    if not parsed.netloc or not parsed.hostname:
        raise WorkbenchInputError("url 缺少主机名")
    try:
        _ = parsed.port  # 端口越界会抛 ValueError
    except ValueError as exc:
        raise WorkbenchInputError(f"url 端口不合法: {exc}") from exc
    return text


def normalize_submitted_by(value: Any) -> str:
    if value is None:
        return "anonymous"
    text = "".join(
        ch for ch in str(value).strip() if ch.isprintable() and ch not in "\r\n\t"
    )
    text = text.strip()[:64]
    return text or "anonymous"


def normalize_image_job_options(
    *,
    route: Any = None,
    tool: Any = None,
    preset: Any = None,
    tier: Any = None,
    generate_twice: Any = False,
    strict_ir: Any = False,
) -> dict[str, Any]:
    route_value = str(route or "").strip().lower()
    if not route_value:
        route_value = "hybrid"
    if route_value not in SCREENSHOT_ROUTES:
        raise WorkbenchInputError(
            f"截图任务 route 只支持 {' / '.join(SCREENSHOT_ROUTES)}"
        )
    tool_value = str(tool or "").strip().lower() or DEFAULT_TOOL_BY_ROUTE[route_value]
    allowed_tools = ALLOWED_TOOLS_BY_ROUTE[route_value]
    if tool_value not in allowed_tools:
        raise WorkbenchInputError(
            f"route={route_value} 只支持 tool: {' / '.join(allowed_tools)}"
        )

    result: dict[str, Any] = {
        "route": route_value,
        "tool": tool_value,
        "preset": None,
        "tier": None,
        "generate_twice": False,
        "strict_ir": parse_bool(strict_ir),
    }

    if route_value == "hybrid":
        tier_value = str(tier or "").strip().lower()
        if tier_value:
            if tier_value not in HYBRID_TIERS:
                raise WorkbenchInputError(
                    f"tier 只支持 {' / '.join(HYBRID_TIERS)}"
                )
            result["tier"] = tier_value
        preset_value = str(preset or "").strip().lower()
        if preset_value:
            # 显式传入 hybrid_preset 仍按原值校验（API 向后兼容）
            if preset_value not in HYBRID_PRESETS:
                raise WorkbenchInputError(
                    f"hybrid preset 只支持 {' / '.join(HYBRID_PRESETS)}"
                )
            result["preset"] = preset_value
        else:
            # 未显式指定 → 按档位自动映射（economy→fast / medium→refine / flagship→refine）
            result["preset"] = derive_hybrid_preset(tier_value or None)
        if tool_value == "axure":
            result["generate_twice"] = parse_bool(generate_twice)
    else:
        # omni-cv：不接受 hybrid 专属的 preset/tier
        if str(preset or "").strip():
            raise WorkbenchInputError("preset 仅适用于 hybrid 路线")
        if str(tier or "").strip():
            raise WorkbenchInputError("tier 仅适用于 hybrid 路线")

    return result


def normalize_page_job_options(
    *,
    route: Any = None,
    tool: Any = None,
    strict_ir: Any = False,
) -> dict[str, Any]:
    route_value = str(route or "").strip().lower() or "dom"
    if route_value not in PAGE_ROUTES:
        raise WorkbenchInputError("网页任务只支持 route=dom（零 Token 直出）")
    tool_value = str(tool or "").strip().lower() or DEFAULT_TOOL_BY_ROUTE["dom"]
    if tool_value not in ALLOWED_TOOLS_BY_ROUTE["dom"]:
        raise WorkbenchInputError(
            f"route=dom 只支持 tool: {' / '.join(ALLOWED_TOOLS_BY_ROUTE['dom'])}"
        )
    return {
        "route": route_value,
        "tool": tool_value,
        "preset": None,
        "tier": None,
        "generate_twice": False,
        "strict_ir": parse_bool(strict_ir),
    }
