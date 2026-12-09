# -*- coding: utf-8 -*-
"""商业三档：`economy` / `medium` / `flagship` 的精确配置与成本账本。

设计约束：
- **只描述"用哪些模型、跑几路、跑几轮"**，不碰视觉算法（`ruler` / 切图 / 锚点 / 门禁）；
- 旧参数 `--route` / `--hybrid-preset` / `--hybrid-model` 仍然完全可用：`--tier` 只是
  在它们之上再做一次"整包覆盖"，显式给了老参数时以老参数为准（见 `cli.run_hybrid`）；
- 三档内部**禁用 `high/max` 思考档**（单档就能把 20000 预算烧光），CLI 的
  `--reasoning-effort high` 仍保留以向后兼容，只是不会被三档预设采用。
"""

from __future__ import annotations

from typing import Any

from .protocol import channel_of, resolve_model_thinking

#: 渠道定义：模型 ID + 从哪个环境变量取 base_url / key。
#: DeepSeek 走项目既有的 `VISION_BASE_URL` / `VISION_API_KEY`（`.env` 已配），
#: Claude 5.5 系走本地中转 `VISION_BASE_URL_ANTHROPIC` / `VISION_API_KEY_ANTHROPIC`。
CHANNELS: dict[str, dict[str, str]] = {
    "deepseek": {
        "model": "deepseek-v4.1-flash",
        "base_url_env": "VISION_BASE_URL",
        "api_key_env": "VISION_API_KEY",
        "default_base_url": "https://www.acctoken.com/v1",
    },
    "sonnet": {
        "model": "claude-sonnet-5-5",
        "base_url_env": "VISION_BASE_URL_ANTHROPIC",
        "api_key_env": "VISION_API_KEY_ANTHROPIC",
        "default_base_url": "http://127.0.0.1:8045/v1",
    },
    "opus": {
        "model": "claude-opus-5-5",
        "base_url_env": "VISION_BASE_URL_ANTHROPIC",
        "api_key_env": "VISION_API_KEY_ANTHROPIC",
        "default_base_url": "http://127.0.0.1:8045/v1",
    },
}

#: 三档配置。`price_usd` 是给客户看的档位价（单页），`loop_rounds` 是闭环上限。
TIERS: dict[str, dict[str, Any]] = {
    "economy": {
        "price_usd": 0.20,
        "label": "economy",
        "figma_route": "omni-cv",
        "axure_route": "hybrid",
        "r1_routes": [{"channel": "deepseek", "effort": "none"}],
        "loop_routes": [],
        "escalation": None,
        "loop_rounds": 0,
        "loop_effort": "",
        "max_tokens": 20000,
        "note": "Figma 走 omni-cv 位图重建；Axure 静默走 hybrid 单路无思考",
    },
    "medium": {
        "price_usd": 0.50,
        "label": "medium",
        "figma_route": "hybrid",
        "axure_route": "hybrid",
        # 4 路而不是 3 路：flash 单页成本只有 ~$0.0016，多一路墙钟几乎不增（并发），
        # 但能把 t3 这类密集页"漏贴媒体"的下限方差压下来。
        "r1_routes": [{"channel": "deepseek", "effort": "none"} for _ in range(4)],
        # Loop 双路都用 none + 不同 temperature：低思考档在长上下文里会先烧思考
        # （v1.9 首测 15 次空烧），用温度差制造多样性比用思考档稳定得多。
        "loop_routes": [
            {"channel": "deepseek", "effort": "none", "temperature": 0.2},
            {"channel": "deepseek", "effort": "none", "temperature": 0.75},
        ],
        "escalation": None,
        "loop_rounds": 4,
        "loop_effort": "low",
        "max_tokens": 20000,
        "note": "满血 deepseek-v4.1-flash：R1 四路无思考 + Loop 双路（none×2，温度异构）",
    },
    "flagship": {
        "price_usd": 0.70,
        "label": "flagship",
        "figma_route": "hybrid",
        "axure_route": "hybrid",
        # Claude 5.5 裸 ID 等价 -high（禁用）。R1 的 opus 用 -medium 换回完整 HTML
        # 密度：-low 实测只有 5~6k 字符，会丢顶栏/栏目头/浮栏；medium 仍远低于 high，
        # 两页折后成本 $0.09 距离 $0.22 红线还有充足空间。
        "r1_routes": [
            {"channel": "opus", "effort": "medium"},
            {"channel": "sonnet", "effort": "low"},
            {"channel": "deepseek", "effort": "none"},
        ],
        # 深度（sonnet-low）+ 极速零空烧（flash-none）：密集页上 flash-low 会
        # 每轮先烧 45s 再降 none（t2 实测 3 次），直接发 none 更快且稳定。
        "loop_routes": [
            {"channel": "sonnet", "effort": "low"},
            {"channel": "deepseek", "effort": "none"},
        ],
        "escalation": {"channel": "opus", "effort": "medium"},
        "loop_rounds": 5,
        "loop_effort": "low",
        "max_tokens": 20000,
        "note": "三模型异构：opus-medium + sonnet-low + flash-none 并发 R1；Loop sonnet-low + flash-none（零空烧），顽固漂移升档 opus-medium",
    },
}

#: 原价（USD / 1M tokens），按各渠道公开标价估。只用于报告里的成本账本，
#: 不参与任何决策；渠道调价时改这里即可。
CHANNEL_PRICES: dict[str, dict[str, float]] = {
    "deepseek-v4.1-flash": {"input": 0.28, "output": 0.42},
    "claude-sonnet-5-5": {"input": 3.0, "output": 15.0},
    "claude-opus-5-5": {"input": 15.0, "output": 75.0},
}
#: 折后系数（用户口径："约 0.11 折"）
DISCOUNT_RATE = 0.11
#: Claude 渠道不返回 reasoning token 明细时的字符→token 折算（中文按 1 字 ≈ 0.9 token）
CHARS_PER_TOKEN = 1.1


def get_tier(name: str) -> dict[str, Any]:
    key = str(name or "").strip().lower()
    if key not in TIERS:
        raise ValueError("未知 tier=%r（可选：%s）" % (name, " / ".join(TIERS)))
    return dict(TIERS[key])


def channel_config(channel: str, env: dict[str, str]) -> dict[str, str]:
    """取渠道的 `(model, base_url, api_key)`；env 里缺就退回默认地址/空 key。"""
    spec = CHANNELS[channel]
    base_url = env.get(spec["base_url_env"]) or spec["default_base_url"]
    api_key = env.get(spec["api_key_env"], "")
    return {"model": spec["model"], "base_url": base_url, "api_key": api_key}


def build_routes(
    tier: str,
    stage: str,
    env: dict[str, str],
    *,
    effort_override: str | None = None,
) -> list[dict[str, Any]]:
    """把档位配置展开成"可直接并发执行的 route 列表"。

    `stage` 为 `r1` / `loop` / `escalation`。每条 route 带 `model`（已按思考档切好）、
    `params`（要合并进请求体的参数）、`base_url` / `api_key`（并发池按它建客户端）。
    """
    conf = get_tier(tier)
    if stage == "r1":
        raw = conf["r1_routes"]
    elif stage == "loop":
        raw = conf["loop_routes"]
    elif stage == "escalation":
        raw = [conf["escalation"]] if conf.get("escalation") else []
    else:
        raise ValueError("未知 stage=%r" % stage)

    routes: list[dict[str, Any]] = []
    for item in raw:
        channel = item["channel"]
        if channel not in CHANNELS:
            raise ValueError("未知渠道 %r" % channel)
        chan = channel_config(channel, env)
        effort = effort_override if effort_override else item.get("effort", "")
        model_id, params = resolve_model_thinking(chan["model"], effort)
        if item.get("temperature") is not None:
            params = {**params, "temperature": float(item["temperature"])}
        routes.append(
            {
                "channel": channel,
                "model": model_id,
                "requested_model": chan["model"],
                "effort": effort,
                "family": channel_of(chan["model"]),
                "params": params,
                "base_url": chan["base_url"],
                "api_key": chan["api_key"],
                "role": "%s:%s:%s" % (tier, stage, channel),
            }
        )
    return routes


#: 思考档后缀：计价时按裸模型名匹配（`claude-opus-5-5-medium` 与裸 ID 同价）
_EFFORT_SUFFIXES = ("-low", "-medium", "-high", "-max", "-none")


def price_key(model: str) -> str:
    name = str(model or "").strip().lower()
    for suffix in _EFFORT_SUFFIXES:
        if name.endswith(suffix):
            name = name[: -len(suffix)]
            break
    return name


def estimate_cost(usage_rows: list[dict]) -> dict[str, Any]:
    """按 `usage_rows`（每条形如 `{model, prompt_tokens, completion_tokens, reasoning_chars}`）算成本。

    Claude 渠道不返回 `reasoning_tokens`：思考量按 `reasoning_chars / CHARS_PER_TOKEN`
    折算，并在结果里用 `reasoning_estimated=True` 标注口径。
    """
    detail: list[dict[str, Any]] = []
    total_raw = 0.0
    estimated = False
    for row in usage_rows or []:
        model = str(row.get("model") or "")
        key = price_key(model)
        price = CHANNEL_PRICES.get(key)
        if not price:
            continue
        prompt = int(row.get("prompt_tokens") or 0)
        output = int(row.get("completion_tokens") or 0)
        reasoning_chars = int(row.get("reasoning_chars") or 0)
        reasoning_tokens = int(row.get("reasoning_tokens") or 0)
        if not reasoning_tokens and reasoning_chars:
            reasoning_tokens = int(round(reasoning_chars / CHARS_PER_TOKEN))
            estimated = True
        # 思考 token 已经算在 completion 里时不重复计费（OpenAI 口径）
        billable_out = output if output >= reasoning_tokens else output + reasoning_tokens
        raw = (
            prompt * price["input"] + billable_out * price["output"]
        ) / 1_000_000.0
        total_raw += raw
        detail.append(
            {
                "model": model,
                "priced_as": key,
                "prompt_tokens": prompt,
                "completion_tokens": output,
                "reasoning_tokens": reasoning_tokens,
                "raw_usd": round(raw, 6),
                "discounted_usd": round(raw * DISCOUNT_RATE, 6),
            }
        )
    return {
        "rows": detail,
        "raw_usd": round(total_raw, 6),
        "discounted_usd": round(total_raw * DISCOUNT_RATE, 6),
        "discount_rate": DISCOUNT_RATE,
        "reasoning_estimated": estimated,
        "price_table": "USD/1M tokens（原价，渠道公开标价估算）",
    }
