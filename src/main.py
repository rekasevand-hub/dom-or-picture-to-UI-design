"""
CLI 入口：解析参数并启动 UI 自动还原 Agent。
"""
from __future__ import annotations

import argparse
import logging
import os
import sys
from pathlib import Path

# 把项目根目录加入 PYTHONPATH，确保 src/ 包可被导入
PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from src.app.agents import ReconstructAgent
from src.app.services.structure.router import (
    PUBLIC_ROUTES,
    ROUTE_HYBRID,
    ROUTE_OMNI_CV,
    normalize_route,
)
from src.app.utils.logging_utils import setup_logging
from src.config import load_config

logger = logging.getLogger(__name__)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="UI 自动还原 Agent")
    parser.add_argument("--image", action="append", default=None, metavar="PATH",
                        help="输入图片路径（可重复：N 张不同界面的截图 -> N 页，每张一页；"
                             "同一页面不同区域的多张图要合并成 1 页；多页当前仅 Axure 支持）")
    parser.add_argument("--url", action="append", default=None, metavar="URL",
                        help="网页 URL（可重复：N 个 URL -> N 页，每个 URL 一页）")
    parser.add_argument("--route", default=None, type=normalize_route,
                        choices=list(PUBLIC_ROUTES),
                        help="实现层结构策略（不是产品路线）："
                             "auto=按输入自动选（截图走 cv 并带兜底）；"
                             "dom=网页 DOM 直出；"
                             "omni-cv=截图 → 纯 CV 物理感知（RapidOCR + OmniParser + 容器），"
                             "失败即报错、不回退（封版路线）；"
                             "hybrid=截图 → 真值包 → VLM 出 HTML → 复用 dom 发射"
                             "（先看图再排版，出可编辑 HTML；双档预设见 --hybrid-preset）")
    parser.add_argument("--omni-cv", action="store_true",
                        help=f"等价于 --route {ROUTE_OMNI_CV}；与冲突的 --route 同时出现会报错")
    # ── 自动路由（--route auto）的显式意图 ──────────────────────────────────
    parser.add_argument("--prefer-editable", action="store_true",
                        help="--route auto 时强制走 hybrid：要可编辑 HTML / 原生控件，"
                             "不追求像素分（截图专用）")
    parser.add_argument("--prefer-speed", action="store_true",
                        help="--route auto 时强制走 omni-cv：30s 级像素重建优先，"
                             "放弃可编辑语义")
    parser.add_argument("--auto-refine", action="store_true",
                        help="--route auto 命中 hybrid 时升档 refine（R1 fast + 4 轮自主闭环）")
    parser.add_argument("--fast", action="store_true",
                        help="（已废弃，参数被忽略）DOM 路线恒定 computed style 直出，保留仅为兼容旧脚本")
    parser.add_argument("--enrich", action="store_true",
                        help="（已废弃，参数被忽略）视觉补充开关从未实现，保留仅为兼容旧脚本")
    parser.add_argument("--storage-state", default=None,
                        help="Playwright 登录态 JSON：URL 抓取时复用已登录 cookie/localStorage（登录保护页面用）")
    parser.add_argument("--user-data-dir", default=None,
                        help="真实浏览器会话的持久化用户目录：无头采集被重定向/反爬拦截时，"
                             "优先用它启动有头 Chromium 重试（可复用已登录/已过验证的会话）")
    parser.add_argument("--headed-fallback", action=argparse.BooleanOptionalAction, default=None,
                        help="无头采集被拦截时是否用有头浏览器重试（默认开启；"
                             "--no-headed-fallback 关闭）")
    parser.add_argument("--login-state", default=None,
                        help="交互导出登录态：打开有头浏览器登录 --url，回车后保存到该 JSON（只导出，不跑管线）")
    parser.add_argument("--tool", default=None,
                        choices=["svg", "figma", "jsdesign", "mockingbot", "axure"],
                        help="原型工具（axure：从零生成 .rp；多输入时生成多页）")
    parser.add_argument("--figma-emitter", default=None, choices=["auto", "batch", "legacy", "plan"],
                        help="Figma 发射端：auto=握手探测（支持则 batch）/ batch / legacy / "
                             "plan=无头离线（落盘 figma_plan.json + prototype.svg，不连 :8765）")
    parser.add_argument("--ocr-engine", default=None, choices=["none", "easyocr", "tesseract"], help="OCR 引擎")
    parser.add_argument("--output-dir", default=None, help="中间产物输出目录")
    parser.add_argument("--direct-render", action="store_true", help="跳过 LLM，直接把检测组件渲染到原型工具")
    parser.add_argument("--interactive", action="store_true",
                        help="交互式选择入口：引导选择 URL/截图 与 处理路线")
    parser.add_argument("--pick-crops", action="store_true",
                        help="（仅 omni-cv 像素链路）采集后弹出框选窗口，手工框选需要"
                             "按原图像素还原的区域（图标字体/图表/任意直出画不出的块），"
                             "存 manual_crops.json；dom 路线能从 DOM 标识自动判出图标/图片，"
                             "会自动跳过。不带 --url 时用输出目录里已有的产物重渲染"
                             "（配合框选快速迭代）")
    parser.add_argument(
        "--strict-ir",
        action="store_true",
        help="设计稿违反 design-ir/2.0 契约时非零退出、阻断发射（默认只记账）",
    )
    # ── hybrid 路线（截图 → 真值包 → VLM 出 HTML → 复用 dom 发射）────────────
    parser.add_argument(
        "--tier",
        default="",
        choices=["", "economy", "medium", "flagship"],
        help="商业三档（v1.9）：economy=$0.20 / medium=$0.50 / flagship=$0.70。"
             "给了 --tier 就按档位整包覆盖路线/模型/并发/轮次；显式 --route / "
             "--hybrid-model 仍优先（向后兼容）",
    )
    parser.add_argument(
        "--hybrid-preset",
        default="fast",
        choices=["fast", "quality", "refine"],
        help="hybrid 三档：fast=关思考+max_tokens 14000+3 次择优（~1.5-2min/页）；"
             "quality=low 思考+32768+2 次（~7-9min/页）；"
             "refine=R1 fast + 3 轮自主闭环（ROI 局部 Patch，不重写整页）",
    )
    parser.add_argument(
        "--hybrid-attempts", type=int, default=0, help="覆盖预设的尝试次数（0=用预设）"
    )
    parser.add_argument(
        "--hybrid-max-tokens", type=int, default=0, help="覆盖预设的输出上限（0=用预设）"
    )
    parser.add_argument(
        "--hybrid-reasoning-effort",
        default="",
        choices=["", "none", "minimal", "low", "medium", "high", "max"],
        help="覆盖预设的思考档位（空=用预设）",
    )
    parser.add_argument(
        "--hybrid-no-thinking",
        action="store_true",
        help="hybrid 强制关思考（等价 fast 档的思考策略）",
    )
    parser.add_argument("--hybrid-model", default="", help="覆盖视觉模型名（hybrid）")
    parser.add_argument("--hybrid-base-url", default="", help="覆盖视觉模型 base_url（hybrid）")
    parser.add_argument(
        "--hybrid-api-key-env",
        default="",
        help="Key 只从环境变量/`.env 文件 + 变量名` 读取，绝不落盘明文（hybrid）",
    )
    parser.add_argument(
        "--generate-twice",
        action="store_true",
        help="Axure 生成两次并逐字节比对（仅 --tool axure 生效）",
    )
    parser.add_argument(
        "--hybrid-reuse",
        action="store_true",
        help="hybrid 复用输出目录里已有的 pack/final.html，只补发射（换 --tool 重发时用，不再调模型）",
    )
    # ── 自主视觉闭环（ROI 诊断 → 局部 Patch → 单调验收/回滚）──────────────
    parser.add_argument(
        "--loop-rounds",
        type=int,
        default=None,
        help="自主校准最大轮数（1~5；不传按预设，fast/quality=0、refine=3）",
    )
    parser.add_argument(
        "--loop-reasoning-effort",
        default="",
        choices=["", "none", "minimal", "low", "medium", "high", "max"],
        help="闭环轮次的思考档位（默认 low，与 Round 1 分开配置）",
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
        help="直接从这份 HTML 起跑闭环（跳过 Round 1 生成，做零噪声单变量测试）",
    )
    parser.add_argument(
        "--profile",
        default="",
        help="调参档案（.json/.yaml）。不传 = 默认档案，与 v2.3.0 行为逐位等价",
    )
    parser.add_argument("--debug", action="store_true", help="打印更多日志")
    return parser


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    return _build_parser().parse_args(argv)


def _load_profile_arg(parser, path: str):
    """`--profile` 的唯一读取点：不传就返回 None（= 默认档案 = v2.3.0 行为）。

    这里刻意返回 `None` 而不是 `TuningProfile.default()`：下游所有旋钮解析都用
    `if profile is not None` 分支，`None` 走的是模块常量那条老路，逐位等价有保证。
    """
    raw = str(path or "").strip()
    if not raw:
        return None
    from src.tuning.profile import ProfileError, TuningProfile

    try:
        return TuningProfile.load(raw)
    except ProfileError as exc:
        parser.error(str(exc))
        return None


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    setup_logging(logging.DEBUG if args.debug else logging.INFO)

    if args.omni_cv:
        if args.route and args.route != ROUTE_OMNI_CV:
            parser.error(
                f"--omni-cv 与 --route {args.route} 冲突："
                f"--omni-cv 等价于 --route {ROUTE_OMNI_CV}，二者只能写一个"
            )
        args.route = ROUTE_OMNI_CV

    if getattr(args, "figma_emitter", None):
        os.environ["FIGMA_EMITTER"] = str(args.figma_emitter).lower()
    config = load_config()
    if args.output_dir:
        from dataclasses import replace
        config = replace(config, output_dir=Path(args.output_dir))
    if args.storage_state:
        from dataclasses import replace
        config = replace(config, playwright_storage_state=str(Path(args.storage_state)))
    if args.user_data_dir:
        from dataclasses import replace
        config = replace(config, playwright_user_data_dir=str(Path(args.user_data_dir)))
    if args.headed_fallback is not None:
        from dataclasses import replace
        config = replace(config, playwright_headed_fallback=bool(args.headed_fallback))
    config.ensure_dirs()

    tool = args.tool or config.prototype_tool
    ocr_engine = args.ocr_engine or config.ocr_engine

    # ── v1.9 商业三档：只决定"默认走哪条路线"，显式 --route 永远优先 ──────────
    tier = str(getattr(args, "tier", "") or "").strip().lower()
    if tier:
        from src.hybrid import tiers as _tiers

        conf = _tiers.get_tier(tier)
        want = conf["figma_route"] if tool != "axure" else conf["axure_route"]
        if args.route is None:
            args.route = want
        print(
            "[tier] %s  $%.2f  tool=%s  route=%s  %s"
            % (tier, conf["price_usd"], tool, args.route, conf["note"])
        )

    if args.fast or args.enrich:
        logger.warning("--fast / --enrich 已废弃且被忽略（DOM 路线恒定直出；视觉补充未实现），可从脚本里删掉")

    # --url / --image 都可重复：N 个输入 -> N 页（每输入一页，见 归档文档 axure_rp8_plan.md §3.1）。
    # 1 个输入仍是老的单页扁平路径，既有产物形状不变。
    urls = [u for u in (args.url or []) if u]
    images = [p for p in (args.image or []) if p]

    if args.interactive:
        if len(urls) + len(images) > 1:
            parser.error("--interactive 一次只处理一个输入：多输入（重复 --url / --image）"
                         "请去掉 --interactive")
        from src.app.agents.route_select import select_interactive
        sel = select_interactive(
            config, prefill={"url": urls[0] if urls else None,
                             "image": images[0] if images else None,
                             "route": args.route, "tool": tool})
        urls = [sel["url"]] if sel["url"] else []
        images = [sel["image"]] if sel["image"] else []
        args.route = sel["route"]
        tool = sel["tool"]
        # 交互模式下无输入视为用户放弃 -> 退出码 1（不静默跑旧流程）
        if not urls and not images:
            parser.error("交互选择未给出 URL/截图")

    if args.login_state:
        if args.storage_state:
            parser.error("--login-state 与 --storage-state 请分两步使用：先 --login-state 导出登录态，再用 --storage-state 运行")
        if len(urls) != 1:
            parser.error("--login-state 需要且只支持一个 --url（在浏览器里登录的目标页面）")
        from src.app.services.structure.capture import export_login_state
        path = export_login_state(urls[0], args.login_state, config)
        logger.info("登录态已导出：%s", path)
        print(f"\n下一步：对同一 URL 加 --storage-state \"{path}\" 运行，例如：")
        print(f'python -m src.main --url "{urls[0]}" --storage-state "{path}" --route auto --tool svg')
        return 0

    if not urls and not images:
        # --pick-crops 允许不带输入重跑：直接复用输出目录里已有的 11_som.json + 截图
        if args.pick_crops:
            from src.app.agents.precise_agent import PreciseAgent
            agent = PreciseAgent(config)
            agent.rerender(tool=tool, pick_crops=True)
            return 0
        parser.error("必须提供 --url 或 --image")

    try:
        # ── 零 Token 自动路由：只对"单张截图"生效（URL / 多图仍走原路径）────────
        # 判定发生在任何模型调用之前：显式意图（--tool axure / --prefer-*）优先，
        # 否则按截图的确定性视觉特征分流（见 src/pipeline/auto_router.py）。
        auto_decision = None
        if args.route == "auto" and len(images) == 1 and not urls:
            from src.pipeline.auto_router import decide_route, format_decision, persist_decision

            auto_decision = decide_route(
                images[0],
                tool=tool,
                prefer_editable=bool(getattr(args, "prefer_editable", False)),
                prefer_speed=bool(getattr(args, "prefer_speed", False)),
                refine=bool(getattr(args, "auto_refine", False)),
                profile=_load_profile_arg(parser, getattr(args, "profile", "")),
            )
            for line in format_decision(auto_decision):
                print(line)
            if auto_decision.selected_route == "hybrid":
                args.route = ROUTE_HYBRID
                if auto_decision.hybrid_preset:
                    args.hybrid_preset = auto_decision.hybrid_preset
            else:
                args.route = ROUTE_OMNI_CV

        # hybrid 是独立管线（截图专用），不经过 PreciseAgent 的 dom/omni-cv 分支
        if args.route == ROUTE_HYBRID:
            if urls:
                parser.error("--route hybrid 只接受 --image（截图）；--url 请用 --route dom")
            from src.hybrid import run_hybrid_from_main

            code = run_hybrid_from_main(args, config, tool=tool, images=images)
            if auto_decision is not None:
                persist_decision(config.output_dir, auto_decision)
            return code

        # 多输入（N 个 URL / N 张截图）也走 PreciseAgent：它按 §3.1 组装多页。
        if urls or args.route or len(urls) + len(images) > 1:
            from src.app.agents.precise_agent import PreciseAgent
            agent = PreciseAgent(config)
            # ROUTE 环境变量也过一遍归一：历史脚本里写 ROUTE=physical 的照样跑，
            # 但会看到一条指向 --route omni-cv 的提示。
            route = args.route or normalize_route(config.route_default)
            if len(urls) + len(images) > 1:
                agent.run_many(urls=urls, images=images, route=route, tool=tool,
                               pick_crops=args.pick_crops, strict_ir=args.strict_ir)
            else:
                agent.run(url=urls[0] if urls else None,
                          image=images[0] if images else None,
                          route=route, tool=tool, pick_crops=args.pick_crops,
                          strict_ir=args.strict_ir)
            if auto_decision is not None:
                persist_decision(config.output_dir, auto_decision)
            return 0

        agent = ReconstructAgent(config)
        agent.run(
            image_path=images[0],
            tool=tool,
            ocr_engine=ocr_engine,
            direct_render=args.direct_render,
        )
        return 0
    except Exception as exc:
        # 契约阻断有独立的退出码：CI 只看"非零"分不出"跑挂了"和"稿子不合契约"。
        from src.app.services.contracts.production_gate import DesignIRGateError

        if isinstance(exc, DesignIRGateError):
            logger.error(
                "design-ir 契约违规，已阻断发射（详见输出目录的 13_design_ir.json / "
                "13_degradations.json）"
            )
            return 3
        logger.error(f"运行失败: {exc}", exc_info=args.debug)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
