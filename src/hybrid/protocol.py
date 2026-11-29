# -*- coding: utf-8 -*-
"""统一模型协议适配：思考档位 → (实际模型 ID, 请求参数)。

两个渠道族的切档协议**完全不同**，混用会静默失效（DeepSeek 默认 high，不传就等于
让它自由思考；Claude 5.5 系则靠模型名后缀切档，多传 `reasoning_effort` 反而可能被
中转丢弃）：

- **Claude 5.5 系**（`claude-opus-5-5` / `claude-sonnet-5-5`）：不传 `reasoning_effort`，
  档位全部靠模型名后缀。**裸 ID 等价于 `-high`，且该族不支持关闭思考**：
  `none` 与 `low` 统一落到 `-low`（真正的最低档），`medium` → `-medium`，
  `high`/`max` → `-high`。商业预设与降级链**禁止发出裸 ID**。
- **DeepSeek 系**（`deepseek-v4.1-flash`）：模型名固定，必须显式 `reasoning_effort`；
  `none` 传 `reasoning_effort="none"`（并附 `thinking.type=disabled` 兼容回退）。
  该族**没有 medium 档**（`none/low/high/max`），上层传 medium 一律映射为 low。

`high` 不在三档商业预设里使用，但 CLI 的 `--reasoning-effort` 仍保留它（向后兼容）。
"""

from __future__ import annotations

import re
from typing import Any

#: Claude 5.5 系的后缀档；**没有裸 ID 档**（裸 ID 实际等于 high）
CLAUDE_EFFORT_SUFFIXES = ("low", "medium", "high")
#: Claude 降到最低思考档时用的后缀
CLAUDE_MIN_SUFFIX = "low"
#: Claude 最低档仍空烧时的跨模型兜底（同网关发裸 ID 会反向升回 high）
CROSS_FALLBACK_MODEL = "deepseek-v4.1-flash"
#: DeepSeek 支持的真实档位（没有 medium）
DEEPSEEK_EFFORTS = ("none", "low", "high", "max")
#: 三档商业预设里禁止出现的档位（high 单档就能把 20000 预算烧光）
COMMERCE_FORBIDDEN_EFFORTS = {"high", "max"}

_CLAUDE_SUFFIX_RE = re.compile(r"-(low|medium|high|max)$")


def channel_of(model: str) -> str:
    """粗分渠道族：`claude` / `deepseek` / `other`。"""
    name = str(model or "").strip().lower()
    if name.startswith("claude") or "anthropic" in name:
        return "claude"
    if "deepseek" in name:
        return "deepseek"
    return "other"


def base_model_id(model: str) -> str:
    """剥掉思考档后缀（`claude-sonnet-5-5-low` → `claude-sonnet-5-5`）。"""
    return _CLAUDE_SUFFIX_RE.sub("", str(model or "").strip())


def resolve_model_thinking(model: str, effort: str = "") -> tuple[str, dict[str, Any]]:
    """把 `(模型, 思考档)` 解析成实际要发的 `(模型 ID, 额外请求参数)`。

    `effort` 接受 `""`（不干预）/`none`/`low`/`medium`/`high`/`max`。
    返回值里的参数是**原样合并进 chat.completions.create** 的，调用方不要再自己拼。
    """
    raw = str(model or "").strip()
    level = str(effort or "").strip().lower()
    family = channel_of(raw)

    if family == "claude":
        core_id = base_model_id(raw)
        # 裸 ID 在该渠道等价 `-high`，所以 none / 未指定也一律给 `-low`；
        # 想显式要 high 只能传 "high"/"max"（仅 CLI 兼容，商业预设禁用）。
        if level == "medium":
            suffix = "medium"
        elif level in ("high", "max"):
            suffix = "high"
        else:
            suffix = CLAUDE_MIN_SUFFIX
        return f"{core_id}-{suffix}", {}

    if family == "deepseek":
        if level == "medium":
            level = "low"          # 该族没有 medium，按规范映射到 low
        # 注意：**不要**把 `reasoning_effort` 放到顶层——本项目 openai==1.3.5 的
        # `Completions.create()` 不认这个 kwarg（会直接 TypeError），只有走
        # `extra_body` 才能透传给网关。v1.9 第一次并发实测就是栽在这。
        if level in (None, "", "none"):
            return raw, {
                "extra_body": {
                    "thinking": {"type": "disabled"},
                    "reasoning_effort": "none",
                }
            }
        if level in DEEPSEEK_EFFORTS:
            return raw, {"extra_body": {"reasoning_effort": level}}
        return raw, {"extra_body": {"thinking": {"type": "disabled"}}}

    # 未知渠道族：不改模型名，档位也走 extra_body
    return raw, ({"extra_body": {"reasoning_effort": level}} if level and level != "none" else {})


def _deepseek_none_params() -> dict[str, Any]:
    return {
        "extra_body": {
            "thinking": {"type": "disabled"},
            "reasoning_effort": "none",
        }
    }


def downgrade_to_none(model: str) -> tuple[str, dict[str, Any]]:
    """空烧熔断的降档链。

    - Claude `-medium` / `-high`（含裸 ID）→ 同模型 `-low`；
    - Claude `-low` **绝不剥后缀回裸 ID**（那等于升回 high）→ 跨模型
      `deepseek-v4.1-flash` + `reasoning_effort=none`；
    - DeepSeek → 同模型 + `none`。
    """
    raw = str(model or "").strip()
    if channel_of(raw) == "claude":
        core_id = base_model_id(raw)
        match = _CLAUDE_SUFFIX_RE.search(raw.lower())
        current = match.group(1) if match else "high"
        if current != CLAUDE_MIN_SUFFIX:
            return f"{core_id}-{CLAUDE_MIN_SUFFIX}", {}
        return CROSS_FALLBACK_MODEL, _deepseek_none_params()
    return resolve_model_thinking(raw, "none")


def is_forbidden_in_commerce(effort: str) -> bool:
    return str(effort or "").strip().lower() in COMMERCE_FORBIDDEN_EFFORTS


def route_spec(model: str, effort: str = "", *, role: str = "") -> dict[str, Any]:
    """一条"渠道路由"的描述（并发池里的最小执行单元）。

    `model` 用**带后缀的 ID 或裸 ID** 都行：解析时会先剥后缀再按 `effort` 重拼，
    所以 `claude-sonnet-5-5-low` + `effort="low"` 与 `claude-sonnet-5-5` + `effort="low"`
    等价，写配置时不容易写重。
    """
    resolved, params = resolve_model_thinking(model, effort)
    return {
        "model": resolved,
        "requested_model": str(model or "").strip(),
        "effort": str(effort or "").strip().lower(),
        "family": channel_of(model),
        "params": params,
        "role": role,
    }
