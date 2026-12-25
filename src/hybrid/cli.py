# -*- coding: utf-8 -*-
"""Hybrid 路线的命令行入口与主链接线。

两档预设（产品语义）：
- `fast`：关思考 + max_tokens=20000 + attempts=3，靠确定性门禁择优（~1.5-2min/页）
- `quality`：reasoning_effort=low + max_tokens=32768 + attempts=2（~7-9min/页）

显式参数永远覆盖预设：`--max-tokens` / `--attempts` / `--reasoning-effort` / `--no-thinking`。
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path
from typing import Any

from . import core

#: 三档预设。`attempts` 是"最多试几次"，`_pick_best` 会按门禁 → 告警 → 分数择优。
#: `refine` = fast 的 Round 1 + 4 轮自主闭环（`loop_rounds` 由 run_once 消费）。
#: 4 轮是因为单轮上限提到 12 条：18 次重复贴图 2 轮清完，剩下 2 轮留给红块/叠字/空方框。
PRESETS: dict[str, dict[str, Any]] = {
    "fast": {
        "disable_thinking": True,
        "reasoning_effort": "",
        "max_tokens": core.NO_THINKING_MAX_TOKENS,
        "attempts": 3,
        "loop_rounds": 0,
        "label": "快速可编辑原型（关思考）",
    },
    "quality": {
        "disable_thinking": False,
        "reasoning_effort": "low",
        "max_tokens": 32768,
        "attempts": 2,
        "loop_rounds": 0,
        "label": "精细出稿（low 思考）",
    },
    "refine": {
        # R1 用 fast 的便宜档拿到"能跑的稿"，再交给闭环逐轮做手术。
        # 实测（3 页 OOD）R1 用 quality 反而更慢更差，钱应该花在闭环的 ROI 上。
        "disable_thinking": True,
        "reasoning_effort": "",
        "max_tokens": core.NO_THINKING_MAX_TOKENS,
        "attempts": 3,
        "loop_rounds": 4,
        "label": "R1 fast + 4 轮自主闭环",
    },
}


#: 模型名的回退顺序：显式参数 → `HYBRID_MODEL` → `VISION_MODEL` → 配置文件默认。
#: 单独给 hybrid 一个变量名，是为了让它换模型时不必连带影响 omni-cv / dom 的配置。
HYBRID_MODEL_ENV = "HYBRID_MODEL"
FALLBACK_MODEL_ENVS = (HYBRID_MODEL_ENV, "VISION_MODEL")


def resolve_hybrid_model(explicit: str = "") -> tuple[str, str]:
    """返回 `(模型名, 来源标签)`。空模型名表示"沿用配置里的默认值"。"""
    value = str(explicit or "").strip()
    if value:
        return value, "cli"
    for name in FALLBACK_MODEL_ENVS:
        candidate = str(os.environ.get(name) or "").strip()
        if candidate:
            return candidate, f"env:{name}"
    return "", "config"


def resolve_options(
    preset: str = "",
    *,
    attempts: int | None = None,
    max_tokens: int | None = None,
    reasoning_effort: str | None = None,
    no_thinking: bool | None = None,
    loop_rounds: int | None = None,
    loop_effort: str | None = None,
    loop_max_tokens: int | None = None,
) -> dict[str, Any]:
    """预设 + 显式覆盖 → 最终选项。显式值优先，空值视为"未指定"。"""
    options: dict[str, Any] = {
        "preset": "",
        "disable_thinking": False,
        "reasoning_effort": "",
        "max_tokens": 0,
        "attempts": 2,
        "loop_rounds": 0,
        "loop_effort": "",
        "loop_max_tokens": 0,
    }
    name = str(preset or "").strip().lower()
    if name in PRESETS:
        options.update({k: v for k, v in PRESETS[name].items() if k != "label"})
        options["preset"] = name
    if attempts:
        options["attempts"] = max(1, int(attempts))
    if max_tokens:
        options["max_tokens"] = int(max_tokens)
    if reasoning_effort:
        options["reasoning_effort"] = str(reasoning_effort)
        if str(reasoning_effort) != "none":
            options["disable_thinking"] = False
    if no_thinking is not None:
        options["disable_thinking"] = bool(no_thinking)
    if loop_rounds is not None:
        options["loop_rounds"] = max(0, int(loop_rounds))
    if loop_effort:
        options["loop_effort"] = str(loop_effort)
    if loop_max_tokens:
        options["loop_max_tokens"] = int(loop_max_tokens)
    if options["disable_thinking"] and not options["max_tokens"]:
        # 关思考但没给上限：收口到 NO_THINKING_MAX_TOKENS（防失控写满 32768）
        options["max_tokens"] = core.NO_THINKING_MAX_TOKENS
    options["attempts"] = max(1, int(options["attempts"]))
    return options


def apply_options(cfg, options: dict[str, Any]) -> dict[str, Any]:
    """把选项写进 core 的全局开关，返回可落盘的 llm_info。"""
    core.ROUND1_ATTEMPTS = int(options["attempts"])
    core.LLM_OPTIONS["max_tokens"] = int(options["max_tokens"] or 0)
    core.LLM_OPTIONS["thinking_budget"] = 0
    core.LLM_OPTIONS["reasoning_effort"] = str(options["reasoning_effort"] or "")
    core.LLM_OPTIONS["disable_thinking"] = bool(options["disable_thinking"])
    return {
        "preset": options.get("preset") or None,
        "attempts": int(options["attempts"]),
        "max_tokens_effective": int(options["max_tokens"] or 0)
        or (
            core.NO_THINKING_MAX_TOKENS
            if options["disable_thinking"]
            else int(getattr(cfg, "vision_max_tokens", 0) or 0)
        ),
        "stream": core.LLM_OPTIONS["stream"],
        "thinking_budget": None,
        "reasoning_effort": core.LLM_OPTIONS["reasoning_effort"] or None,
        "disable_thinking": core.LLM_OPTIONS["disable_thinking"] or None,
        "loop_rounds": int(options.get("loop_rounds") or 0) or None,
        "loop_reasoning_effort": options.get("loop_effort") or None,
        "loop_max_tokens": int(options.get("loop_max_tokens") or 0) or None,
    }


def run_hybrid(
    image: str | Path,
    out_dir: str | Path,
    *,
    preset: str = "fast",
    emit: set[str] | tuple[str, ...] = ("figma",),
    tool: str = "",
    generate_twice: bool = False,
    model: str = "",
    base_url: str = "",
    api_key_env: str = "",
    attempts: int | None = None,
    max_tokens: int | None = None,
    reasoning_effort: str | None = None,
    no_thinking: bool | None = None,
    rounds: int = 1,
    stream: bool = True,
    resume: bool = False,
    loop_rounds: int | None = None,
    loop_effort: str | None = None,
    loop_max_tokens: int | None = None,
    loop_from_html: str = "",
    cfg: Any = None,
    tier: str = "",
    profile: Any = None,
) -> dict:
    """程序化入口：`src.main --route hybrid` 与 CLI 共用这一条路径。

    `tier` 非空时按商业三档整包覆盖：R1 并发路数、Loop 双路与升档、闭环轮次、
    max_tokens。显式 `--hybrid-model` / `--reasoning-effort` 仍然优先（向后兼容）。
    """
    from src.config import load_config

    options = resolve_options(
        preset,
        attempts=attempts,
        max_tokens=max_tokens,
        reasoning_effort=reasoning_effort,
        no_thinking=no_thinking,
        loop_rounds=loop_rounds,
        loop_effort=loop_effort,
        loop_max_tokens=loop_max_tokens,
    )
    if cfg is None:
        cfg = load_config()
    # `load_config()` 会把 .env 里的键 `setdefault` 进 os.environ，所以这里能读到
    model, model_source = resolve_hybrid_model(model)
    cfg, llm_info = core.apply_llm_overrides(
        cfg, model=model, base_url=base_url, api_key_env=api_key_env
    )
    core.LLM_OPTIONS["stream"] = bool(stream)

    r1_routes: list[dict] | None = None
    loop_routes: list[dict] | None = None
    escalation_route: dict | None = None
    tier_info: dict | None = None
    if tier:
        import os as _os

        from . import tiers as _tiers

        conf = _tiers.get_tier(tier)
        r1_routes = _tiers.build_routes(tier, "r1", dict(_os.environ))
        # R1 思考档由 profile 统一裁决（5 层透传，无全局状态）：Claude 只换模型名
        # 后缀（`none` → `-low`），DeepSeek 走 extra_body。旗舰档因此从 opus-medium
        # 降到 opus-low，用轻量规划压平单次采样方差，成本也更贴近红线。
        if profile is not None:
            _profile_for_r1 = profile
        else:
            from src.tuning.profile import TuningProfile as _TP

            _profile_for_r1 = _TP.default()
        _r1_effort = str(getattr(_profile_for_r1.loop, "r1_reasoning_effort", "") or "")
        if _r1_effort:
            r1_routes = _tiers.build_routes(
                tier, "r1", dict(_os.environ), effort_override=_r1_effort
            )
        # 为空 = 不覆盖：r1_routes 保持 tiers.py 的档位配置（旗舰 opus-medium）。
        loop_routes = _tiers.build_routes(tier, "loop", dict(_os.environ))
        esc = _tiers.build_routes(tier, "escalation", dict(_os.environ))
        escalation_route = esc[0] if esc else None
        # 档位自带的轮次/预算只在用户没显式覆盖时生效
        if not any(
            flag is not None
            for flag in (loop_rounds, loop_effort, loop_max_tokens)
        ):
            options["loop_rounds"] = conf["loop_rounds"]
            options["loop_effort"] = conf["loop_effort"]
        llm_info["max_tokens"] = int(conf["max_tokens"])
        tier_info = {
            "tier": tier,
            "price_usd": conf["price_usd"],
            "note": conf["note"],
            "r1_routes": [
                {"model": r["model"], "effort": r["effort"], "channel": r["channel"]}
                for r in r1_routes
            ],
            "loop_routes": [
                {"model": r["model"], "effort": r["effort"], "channel": r["channel"]}
                for r in loop_routes
            ],
            "escalation": (
                {"model": escalation_route["model"], "effort": escalation_route["effort"]}
                if escalation_route
                else None
            ),
        }
    llm_info.update(apply_options(cfg, options))
    llm_info["model_source"] = model_source
    if tool:
        llm_info["tool"] = tool
        llm_info["generate_twice"] = bool(generate_twice) or None
    return core.run_once(
        Path(image),
        Path(out_dir),
        rounds=int(rounds),
        emit=set(emit),
        cfg=cfg,
        resume=resume,
        llm_info=llm_info,
        axure_twice=bool(generate_twice),
        loop_rounds=int(options.get("loop_rounds") or 0),
        loop_effort=str(options.get("loop_effort") or ""),
        loop_max_tokens=int(options.get("loop_max_tokens") or 0),
        loop_from_html=str(loop_from_html or ""),
        tier=tier,
        r1_routes=r1_routes,
        loop_routes=loop_routes,
        escalation_route=escalation_route,
        tier_info=tier_info,
        profile=profile,
    )


def loop_rounds_from_args(args) -> int | None:
    """`--loop-rounds` 的解析：**没给就是 None**（让预设决定，refine=4）。

    曾经的写法是 `int(getattr(args, "loop_rounds", None) or 0)`：命令行走 `src.main`
    且不写 `--loop-rounds` 时得到 `0`，而 `resolve_options` 把 0 当"显式覆盖"，
    `--hybrid-preset refine` 自带的 4 轮会被静默吃掉（冷启动盲测实测：只有 R1、
    `loop_trace` 为空）。显式 `--loop-rounds 0` 仍然表示"关掉闭环"。

    `--hybrid-reuse` 且没写轮数时返回 `0`：复用就是"只补发射"，不该顺带把
    `refine` 的 4 轮再跑一遍；要续跑请显式 `--loop-rounds N`。
    """
    value = getattr(args, "loop_rounds", None)
    if value is None:
        # `--hybrid-reuse` 是"纯复用重发"：不写明轮数就**不跑闭环**。
        # 否则 `--hybrid-preset refine` 自带的 4 轮会跟着复用一起重烧一遍 LLM
        # （v1.7 实测：补发 Axure 多花了 8 分钟）。要接着跑就显式给 `--loop-rounds N`。
        if getattr(args, "hybrid_reuse", False):
            return 0
        return None
    return max(0, int(value))


def _profile_from_args(args):
    """`--profile` → `TuningProfile`；没传返回 None（默认行为，与 v2.3.0 等价）。"""
    raw = str(getattr(args, "profile", "") or "").strip()
    if not raw:
        return None
    from src.tuning.profile import TuningProfile

    return TuningProfile.load(raw)


def run_hybrid_from_main(args, config, *, tool: str, images: list[str]) -> int:
    """`src.main --route hybrid` 的接线：校验输入 → 跑 → 打印成绩单。"""
    if len(images) != 1:
        print(
            "[hybrid] --route hybrid 需要且仅支持一张 --image（多页请分次运行）",
            file=sys.stderr,
        )
        return 2
    if tool not in {"figma", "axure"}:
        print(
            f"[hybrid] --tool {tool} 不支持：hybrid 只出 figma / axure",
            file=sys.stderr,
        )
        return 2

    emit = {"figma"} if tool == "figma" else {"axure"}
    out_dir = Path(config.output_dir)
    try:
        report = run_hybrid(
            images[0],
            out_dir,
            preset=getattr(args, "hybrid_preset", "fast") or "fast",
            emit=emit,
            tool=tool,
            generate_twice=bool(getattr(args, "generate_twice", False)),
            model=getattr(args, "hybrid_model", "") or "",
            base_url=getattr(args, "hybrid_base_url", "") or "",
            api_key_env=getattr(args, "hybrid_api_key_env", "") or "",
            attempts=int(getattr(args, "hybrid_attempts", 0) or 0) or None,
            max_tokens=int(getattr(args, "hybrid_max_tokens", 0) or 0) or None,
            reasoning_effort=getattr(args, "hybrid_reasoning_effort", "") or None,
            tier=str(getattr(args, "tier", "") or ""),
            no_thinking=True if getattr(args, "hybrid_no_thinking", False) else None,
            resume=bool(getattr(args, "hybrid_reuse", False)),
            loop_rounds=loop_rounds_from_args(args),
            loop_effort=getattr(args, "loop_reasoning_effort", "") or "",
            loop_max_tokens=int(getattr(args, "loop_max_tokens", 0) or 0),
            loop_from_html=getattr(args, "loop_from_html", "") or "",
            profile=_profile_from_args(args),
        )
    except Exception as exc:  # noqa: BLE001 - 主链接线要给出可读原因
        print(f"[hybrid] 失败：{type(exc).__name__}: {exc}", file=sys.stderr)
        return 1

    composition = report.get("composition") or {}
    emit_report = report.get("emit") or {}
    print(
        "[hybrid] winner=%s gate=%s total=%.1fs out=%s"
        % (
            composition.get("winner_label"),
            "ok" if composition.get("gate_passed") else "degraded",
            report.get("total_seconds", 0.0),
            out_dir,
        )
    )
    if tool == "figma":
        export = emit_report.get("figma_export") or {}
        if export.get("mode") == "plan":
            plan_stats = export.get("stats") or {}
            print(
                "[hybrid] figma(plan)=%s plan=%sB svg=%sB ops=%s images=%s fonts=%s"
                % (
                    export.get("exit"),
                    export.get("plan_bytes", 0),
                    export.get("svg_bytes", 0),
                    plan_stats.get("ops"),
                    plan_stats.get("images"),
                    plan_stats.get("fonts"),
                )
            )
        else:
            print(
                "[hybrid] figma=%s  browser->figma=%s  ref->figma=%s"
                % (
                    export.get("exit"),
                    (emit_report.get("figma_vs_browser") or {}).get("within30"),
                    (emit_report.get("figma_vs_ref") or {}).get("within30"),
                )
            )
    else:
        axure = emit_report.get("axure") or {}
        print(
            "[hybrid] axure identical=%s sha=%s widgets=%s"
            % (
                axure.get("identical"),
                str(axure.get("sha256") or "")[:8],
                axure.get("widgets"),
            )
        )
    loop = composition.get("loop_trace") or {}
    if loop.get("enabled"):
        final = loop.get("final") or {}
        print(
            "[hybrid] loop rounds=%d accepted=%s stop=%s final_w30=%s composite=%s svg=%s"
            % (
                len(loop.get("rounds") or []),
                loop.get("accepted_rounds"),
                loop.get("stop_reason"),
                (final.get("metrics") or {}).get("within30"),
                final.get("composite"),
                final.get("inline_svg"),
            )
        )
        placeholder = loop.get("placeholder") or {}
        if placeholder:
            print(
                "[hybrid] placeholder-icon %s -> %s（DOM 候选 %s）"
                % (
                    placeholder.get("baseline"),
                    placeholder.get("final"),
                    placeholder.get("raw"),
                )
            )
    return 0


def _parser() -> argparse.ArgumentParser:
    """薄 CLI 入口（向下兼容历史命令）。"""
    parser = argparse.ArgumentParser(description="混合路线（图 → 真值包 → VLM → dom 发射）")
    parser.add_argument("--image", required=True, type=Path)
    parser.add_argument(
        "--profile",
        default="",
        help="调参档案（.json/.yaml）；不传 = 默认档案（与 v2.3.0 逐位等价）",
    )
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument(
        "--preset",
        default="",
        choices=["", "fast", "quality", "refine"],
        help="三档预设：fast=关思考+20000+3次；quality=low+32768+2次；"
        "refine=R1 fast + 4 轮自主闭环（默认按显式参数）",
    )
    # Round 2 是"整篇重写"，三轮实测稳定负收益（93.80 / 86.34 / 76.50）且耗时翻倍，
    # 所以默认关。留着开关是为了下一轮改成"局部重画"后能直接接管。
    parser.add_argument("--rounds", type=int, default=1, choices=[1, 2])
    parser.add_argument(
        "--attempts", type=int, default=0, help="Round 1 的重试次数（0 = 用预设/默认 2）"
    )
    parser.add_argument("--resume", action="store_true", help="复用已有 pack/final.html，只补发射")
    parser.add_argument(
        "--emit",
        default="figma,axure",
        help="逗号分隔：figma / axure / none",
    )
    # Key 只认环境变量名，**任何情况下都不打印明文**。
    parser.add_argument("--model", default="", help="覆盖视觉模型名（默认沿用 VISION_MODEL）")
    parser.add_argument("--base-url", default="", help="覆盖视觉模型 base_url")
    parser.add_argument(
        "--api-key-env",
        default="",
        help="Key 来源：变量名（VISION_API_KEY）或 `.env 文件路径 变量名`；只记录来源，不记录值",
    )
    parser.add_argument(
        "--max-tokens", type=int, default=0, help="覆盖总输出上限（默认按预设：fast=20000）"
    )
    parser.add_argument(
        "--thinking-budget",
        type=int,
        default=0,
        help="思考 token 硬上限（透传 thinking_budget / extra_body；不传不注入）",
    )
    parser.add_argument(
        "--reasoning-effort",
        default="",
        choices=["", "none", "minimal", "low", "medium", "high", "max"],
        help="思考深度档位（OpenAI 协议推理模型；不传不注入）",
    )
    parser.add_argument(
        "--no-thinking",
        dest="no_thinking",
        action="store_true",
        help="显式关闭思考：先试 extra_body.thinking={type:disabled}，再退 reasoning_effort=none",
    )
    parser.add_argument(
        "--stream",
        dest="stream",
        action="store_true",
        default=True,
        help="流式接收（默认开；高 max_tokens 长输出必须开，防网关超时）",
    )
    parser.add_argument("--no-stream", dest="stream", action="store_false", help="关闭流式")
    parser.add_argument(
        "--probe-model",
        action="store_true",
        help="只探测模型/端点支持哪些参数（极短 ping，不跑管线），然后退出",
    )
    # ── 自主视觉闭环（VLM Critique & Surgical Patch Loop）────────────────
    parser.add_argument(
        "--loop-rounds",
        type=int,
        default=None,
        help="自主校准最大轮数（默认按预设：0=关闭；1~5。每轮只出最多 6 条局部 Patch，不重写整页）",
    )
    parser.add_argument(
        "--loop-reasoning-effort",
        default="",
        choices=["", "none", "minimal", "low", "medium", "high", "max"],
        help="闭环轮次的思考档位（默认 low；与 Round 1 的档位互不影响）",
    )
    parser.add_argument(
        "--loop-max-tokens",
        type=int,
        default=0,
        help="闭环轮次的输出上限（默认 16384；强制流式）",
    )
    parser.add_argument(
        "--loop-from-html",
        default="",
        help="直接从这份 HTML 起跑闭环（跳过 Round 1 生成；做零噪声单变量测试用）",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    from src.config import load_config

    cfg = load_config()  # 先把 .env 注入 os.environ，下面才能按 HYBRID_MODEL→VISION_MODEL 回退
    model, model_source = resolve_hybrid_model(getattr(args, "model", ""))
    cfg, llm_info = core.apply_llm_overrides(
        cfg,
        model=model,
        base_url=getattr(args, "base_url", ""),
        api_key_env=getattr(args, "api_key_env", ""),
    )
    llm_info["model_source"] = model_source
    options = resolve_options(
        getattr(args, "preset", "") or "",
        attempts=int(getattr(args, "attempts", 0) or 0) or None,
        max_tokens=int(getattr(args, "max_tokens", 0) or 0) or None,
        reasoning_effort=getattr(args, "reasoning_effort", "") or None,
        no_thinking=True if getattr(args, "no_thinking", False) else None,
        loop_rounds=(
            None
            if getattr(args, "loop_rounds", None) is None
            else max(0, int(args.loop_rounds))
        ),
        loop_effort=getattr(args, "loop_reasoning_effort", "") or None,
        loop_max_tokens=int(getattr(args, "loop_max_tokens", 0) or 0) or None,
    )
    core.LLM_OPTIONS["stream"] = bool(getattr(args, "stream", True))
    core.LLM_OPTIONS["thinking_budget"] = int(getattr(args, "thinking_budget", 0) or 0)
    llm_info.update(apply_options(cfg, options))
    llm_info["thinking_budget"] = core.LLM_OPTIONS["thinking_budget"] or None

    if getattr(args, "probe_model", False):
        return core.probe_model(cfg)
    print(
        "[llm ] model=%s base_url=%s key=%s max_tokens=%d stream=%s budget=%s effort=%s nothink=%s"
        % (
            llm_info["model"],
            llm_info["base_url"],
            llm_info["key_source"],
            llm_info["max_tokens_effective"],
            llm_info["stream"],
            llm_info["thinking_budget"] or "-",
            llm_info["reasoning_effort"] or "-",
            llm_info["disable_thinking"] or "-",
        )
    )
    emit = {item.strip() for item in str(args.emit).split(",") if item.strip() and item != "none"}
    try:
        report = core.run_once(
            args.image,
            args.out,
            rounds=args.rounds,
            emit=emit,
            cfg=cfg,
            resume=args.resume,
            llm_info=llm_info,
            axure_twice=True,  # 历史行为：原型脚本的 axure 永远跑两次做逐字节比对
            profile=_profile_from_args(args),
        )
    except Exception as exc:  # noqa: BLE001 - 原型失败要能看到原因
        print(f"[FAIL] {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    composition = report["composition"]
    print(
        "[done] winner=round%s  total=%.1fs  report=%s"
        % (
            composition["winner_round"],
            report["total_seconds"],
            args.out / "hybrid_report.json",
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
