# 历史文档归档（docs/archive）

本目录归档 `v2.x` 及更早期的设计说明、交接文档、实验报告与蒸馏材料，共 **39 份**（均通过 `git mv` 自仓库根目录迁入，保留完整历史）。

> v3.0 的产品入口、局域网工作台使用与发布验收请阅读仓库根 [README.md](../../README.md)。
> 冻结算法基线（`v2.8.1`）相关文档保留原名便于历史检索；`docs/v2_mentor/`、`docs/omni_cv_route.md`、`docs/superpowers/` 为测试/资产依赖，未纳入本归档。

## HANDOFF 交接文档（16）

| 文件 | 主题 |
|---|---|
| [`HANDOFF_2026-10-17_release.md`](./HANDOFF_2026-10-17_release.md) | HANDOFF — Figma_auto_agent 1.1.0 冻结发版 |
| [`HANDOFF_2026-10-17_v2_dom_step1.md`](./HANDOFF_2026-10-17_v2_dom_step1.md) | HANDOFF — 2.0 方向 2 第一步：DOM → Figma 结构补强 |
| [`HANDOFF_2026-10-18_v2_mentor.md`](./HANDOFF_2026-10-18_v2_mentor.md) | HANDOFF — Figma_auto_agent 2.0 导师问答闭环 |
| [`HANDOFF_2026-10-19_v2_r5.md`](./HANDOFF_2026-10-19_v2_r5.md) | HANDOFF — Figma_auto_agent 2.0 · R5 实验中段 |
| [`HANDOFF_2026-10-21_p1_figma_acceptance.md`](./HANDOFF_2026-10-21_p1_figma_acceptance.md) | HANDOFF - P1 Figma 独立验收、平台字体与 Auto Layout 传播 |
| [`HANDOFF_2026-10-21_p1_frame_figma.md`](./HANDOFF_2026-10-21_p1_frame_figma.md) | HANDOFF - P1 frame holdout 收口与 Figma bridge 真实回放 |
| [`HANDOFF_2026-10-21_p2_expansion.md`](./HANDOFF_2026-10-21_p2_expansion.md) | HANDOFF - P2 DPR、移动、字体、frame 与资产边界 |
| [`HANDOFF_2026-10-21_p3_p4.md`](./HANDOFF_2026-10-21_p3_p4.md) | HANDOFF - P3 编辑能力与 P4 Bridge 生产化 |
| [`HANDOFF_2026-10-22_r5_p3_namespace.md`](./HANDOFF_2026-10-22_r5_p3_namespace.md) | HANDOFF - R5-P3 Ownership Namespace, Client Identity and Ledger Lifecycle |
| [`HANDOFF_2026-10-27_dom_figma_crosssite_holdout.md`](./HANDOFF_2026-10-27_dom_figma_crosssite_holdout.md) | HANDOFF - DOM to Figma 稳定性修复与跨站 Holdout |
| [`HANDOFF_2026-11-07_grounding_v2_native_text_gate.md`](./HANDOFF_2026-11-07_grounding_v2_native_text_gate.md) | HANDOFF - Grounding v2 双门与 Native Text 优化 |
| [`HANDOFF_2026-11-08_native_text_search_and_acctoken_rerun.md`](./HANDOFF_2026-11-08_native_text_search_and_acctoken_rerun.md) | HANDOFF - Native Text 搜索校准与 ACCTOKEN 高保真重跑 |
| [`HANDOFF_2026-11-15_visual_fidelity_pass.md`](./HANDOFF_2026-11-15_visual_fidelity_pass.md) | HANDOFF — 七样本呈现层像素级收口（feat/visual-fidelity-pass） |
| [`HANDOFF_2026-11-16_phase2_physical_perception.md`](./HANDOFF_2026-11-16_phase2_physical_perception.md) | HANDOFF — 阶段二收口：三路物理分权感知 |
| [`HANDOFF_2026-11-20_phase3_physical_route.md`](./HANDOFF_2026-11-20_phase3_physical_route.md) | 交接：阶段三 physical 主链收官（2026-11-20） |
| [`HANDOFF_2026-11-21_omni_cv_release.md`](./HANDOFF_2026-11-21_omni_cv_release.md) | 交接：omni-cv 封版交付（2026-11-21） |

## REPORT 实验与验收报告（18）

| 文件 | 主题 |
|---|---|
| [`REPORT_2026-11-20_phase3_closeout_phase4_ab.md`](./REPORT_2026-11-20_phase3_closeout_phase4_ab.md) | 阶段三收尾 + 阶段四 A/B 报告（2026-11-20） |
| [`REPORT_2026-11-21_dom_route_calibration.md`](./REPORT_2026-11-21_dom_route_calibration.md) | DOM → Figma/Axure 系统体检与确定性加固（2026-11-21） |
| [`REPORT_2026-11-21_hybrid_closeout_low.md`](./REPORT_2026-11-21_hybrid_closeout_low.md) | 混合路线收口 + `low` 档提速 A/B（2026-11-21） |
| [`REPORT_2026-11-21_hybrid_deepseek_flash.md`](./REPORT_2026-11-21_hybrid_deepseek_flash.md) | 混合路线 · deepseek-v4.1-flash-economy 单变量实验（2026-11-21） |
| [`REPORT_2026-11-21_hybrid_v25_ruler.md`](./REPORT_2026-11-21_hybrid_v25_ruler.md) | v2.5：外置标尺 + 2D 行带 + 块级几何（2026-11-21 晚） |
| [`REPORT_2026-11-21_hybrid_v2_feed.md`](./REPORT_2026-11-21_hybrid_v2_feed.md) | 混合路线 v2：喂法重构 + 结构门禁（2026-11-21 晚） |
| [`REPORT_2026-11-21_hybrid_vlm_html_prototype.md`](./REPORT_2026-11-21_hybrid_vlm_html_prototype.md) | 高精混合路线最小原型（Image → 真值资产包 → qwen3-vl-plus HTML → --route dom → Figma/Axure） |
| [`REPORT_2026-11-21_ir_gate_and_qa_inspector.md`](./REPORT_2026-11-21_ir_gate_and_qa_inspector.md) | design-ir/2.0 生产闸门 + 只读 QA 巡检（2026-11-21） |
| [`REPORT_2026-11-21_p0_type_and_emission.md`](./REPORT_2026-11-21_p0_type_and_emission.md) | P0 排查报告：发射端"截断"与表格字号（2026-11-21） |
| [`REPORT_2026-11-22_auto_route_v16.md`](./REPORT_2026-11-22_auto_route_v16.md) | `v1.6.0-auto-route`：三处工程 Bug + t3 丢字查因 + 零 Token 自动路由 |
| [`REPORT_2026-11-22_dom_svg_badges.md`](./REPORT_2026-11-22_dom_svg_badges.md) | `--route dom` 外科手术：inline `<svg>` 逃生舱 + 小胶囊文字保真 |
| [`REPORT_2026-11-22_hybrid_gates_none.md`](./REPORT_2026-11-22_hybrid_gates_none.md) | 确定性门禁补齐 + `none` 档提速验证（2026-11-22） |
| [`REPORT_2026-11-22_hybrid_productize.md`](./REPORT_2026-11-22_hybrid_productize.md) | `--route hybrid` 产品化接入与双引擎验收（2026-11-22） |
| [`REPORT_2026-11-22_hybrid_vlm_loop.md`](./REPORT_2026-11-22_hybrid_vlm_loop.md) | 多轮自主视觉闭环（Autonomous VLM Critique & Surgical Patch Loop） |
| [`REPORT_2026-11-22_hybrid_vlm_loop_v14.md`](./REPORT_2026-11-22_hybrid_vlm_loop_v14.md) | v1.4.0：文案零退化护栏（Gmail 漏字归因 + 复验） |
| [`REPORT_2026-11-22_hybrid_vlm_loop_v2.md`](./REPORT_2026-11-22_hybrid_vlm_loop_v2.md) | 闭环机制 v2：真思考 / 局部 ROI 准入 / 配额与冷却 |
| [`REPORT_2026-11-22_placeholder_radar.md`](./REPORT_2026-11-22_placeholder_radar.md) | 假图标雷达（`placeholder-icon`）：通用占位图标诊断 + 原图复核 + 单调准入 |
| [`REPORT_2026-11-23_v17_media_charts.md`](./REPORT_2026-11-23_v17_media_charts.md) | v1.7.0-media-charts：DOM 两处外科修复 + hybrid 媒体切片/选优 |

## DESIGN / DISTILL / NOTES / WEB_HANDOFF（5）

| 文件 | 主题 |
|---|---|
| [`DESIGN_2026-11-16_ruler_grid.md`](./DESIGN_2026-11-16_ruler_grid.md) | swarm-cursors 源码拆解 与 image → Figma 标尺改造设计说明 |
| [`DISTILL_2026-11-07_native_text_gate_for_mentor.md`](./DISTILL_2026-11-07_native_text_gate_for_mentor.md) | Grounding v2 Native-Text Gate 蒸馏包 |
| [`DISTILL_native_text_gate_evidence_2026-11-07.zip`](./DISTILL_native_text_gate_evidence_2026-11-07.zip) | 原生文本门禁证据压缩包（Native-Text Gate evidence） |
| [`NOTES_2026-11-16_dom_to_figma_swarm_reuse.md`](./NOTES_2026-11-16_dom_to_figma_swarm_reuse.md) | swarm-cursors 拆解备忘：可复用于 dom → Figma 的部分 |
| [`WEB_HANDOFF_2026-11-07_native_text_gate.md`](./WEB_HANDOFF_2026-11-07_native_text_gate.md) | Grounding v2 Native-Text Gate 网页审阅包 |
