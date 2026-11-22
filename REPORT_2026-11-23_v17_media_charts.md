# v1.7.0-media-charts：DOM 两处外科修复 + hybrid 媒体切片/选优

> 分支 `feat/media-charts-v17`，提交 `4f92c24`（+ 素材阈值 `96/30000` 的收尾提交）。
> 红线：`omni-cv` 重建算法未动；`--route dom` 只动指定两处；`auto_router.py` 未改。

## 1. `--route dom` 两处定点修复

### 1.1 父级 plate 自遮挡（t3 吸底横幅白字）

`emitted_plates` 多记一项来源 `domIndex`；`_covered_by_plate()` 遇到"底板来源在本元素
**祖先链**里"就跳过——那层壳就是元素自己所在的容器，不是遮挡物。

| 用例 | 修复前 | 修复后 |
|---|---|---|
| `banner_clip_top.html` | `skipped_occluded=2`，两行白字全丢 | `0`，两行都在 |
| 文本在**另一条分支**（domIndex 3） | 丢弃 | 仍然丢弃（外部浮层语义不变） |

单测：`test_text_inside_its_own_overlay_plate_is_kept` / `test_text_under_an_unrelated_overlay_is_still_occluded`。

### 1.2 历史"自动转 `…`"卡控（t2 表头 `序号`）

**查证清单**（`--route dom` / `adapter_base` / `figma_bridge` 全仓）：

| 位置 | 触发条件 | 是否真截断 | 处置 |
|---|---|---|---|
| `capture.py:499 ellipsizeText` + `:1139` 条件 | `overflow-x:hidden` + `nowrap` + `text-overflow:ellipsis` + `scrollWidth>clientWidth+1`，且无 richRuns/子元素 | **否**——Chromium 不对 `table-cell` 应用 `text-overflow`，也不裁内容；`lo=0` 时还会产出裸 `…` | **已修**：表格系 `display` 跳过改写；`lo<=0` 保留原文 |
| `text_wrap.py:179 ellipsize()` | 真折行超 `maxLines`、实测行数超 `clamp` | 是 | 保留 |
| `text_wrap.py:238 fit_measured_lines` | 单行盒且估算宽度 > 盒宽×1.03 | 是（盒高只够一行） | 保留；上游按实测字宽落框后不再误判 |
| `text_wrap.py:248` | 行数 > clamp | 是 | 保留 |
| `providers/dom.py:100` | 图层**名字**超长 | 不涉及正文 | 保留 |
| `figma_bridge/code.js`、`adapter_base.py`、`axure_adapter.py` | 无截断逻辑 | — | 无需改动 |

配套 `_nowrap_measured_width()`：nowrap 单行文本按 `textEmBox`（Range 实测 60px）落框，
不再用被裁过的 `textBox`（37px）。实测 t2 表头：`序号` 完整、宽度 37→60、裸 `…` 归零。

## 2. hybrid 三项通用能力

| 能力 | 实现 | 实测 |
|---|---|---|
| 中大型富媒体切片 | `_extract_media_assets()`：16px 网格热度图（先摘长横线）→ 连通域 → 面积/长宽比/边缘密度/文字覆盖率四道门 → `assets/media_*.png` + `media_type` | t2 4 块（3 张分时图 + 1 张柱状图），t3 5 块（二维码/样机/横幅），t1 0 块（无图表）；纯文字表格与纯色卡片不切 |
| 含字按钮过滤 | `_contains_readable_text()`：短边 ≤96、面积 ≤30000、OCR 覆盖 ≥18% → 不进图标池 | t1 `充值` 红按钮从素材池消失（7→6 张） |
| 浮层分层提示 | R1 提示词新增：吸底横幅/贴边挂件用 absolute/sticky 独立顶层块 | t3 横幅不再挤进文档流 |
| `_pick_best` 组合分 | `0.6*w30 + 0.4*w15`，w15 落后最佳 >15 分扣 3 分 | t3 R1 三稿：57.18/63.06/62.60 → 选 63.06（旧口径也选它，但 `w15 89→37` 那类不再可能胜出） |

## 3. 三页实测（`--hybrid-preset refine`，不补 `--loop-rounds`）

| 页 | R1 胜出 w30/w15 | 闭环末态 | b→F | **Ref→F (w30/w15/mean)** | omni-cv | 媒体 | Axure | 耗时 |
|---|---|---|---|---|---|---|---|---|
| t1 控制台 | 91.65 / 82.35 | 91.20 / 83.45 | 94.93 | **91.77 / 83.86 / 17.66** | 96.03 / 94.34 / 5.77 | 0 | 93 控件 | 439 s |
| t2 行情 | 89.19 / 84.79 | 89.33 / 84.87 | 95.44 | **89.56 / 85.36 / 18.12** | 94.09 / **46.24** / 15.22 | 4 | 186 控件 | 800 s |
| t3 门户 | 63.06 / 61.35 | 64.61 / 62.72 | 95.55 | **64.51 / 62.65 / 49.81** | 83.93 / 82.38 / 17.19 | 5 | 226 控件 | 789 s |

Axure 三页 `--generate-twice` **逐字节一致**（`8f8814f5` / `35224bdc` / `821d97a2`），
`self_check`+`integrity` 全过、`content_mismatches=0`。

对比 v1.5（冷启动）：t1 93.12→91.77（−1.35）、t2 89.61→89.56（−0.05）、t3 69.11→64.51（−4.60）。

## 4. 结论（诚实版）

- **t2 是明确胜利**：`w15 85.36 vs omni 46.24`（+39.1），三张分时图是 1:1 真实曲线；`w30` 落后 4.5 属像素口径（omni 用近似色铺满，hybrid 保持白底与锐利字）。
- **t1 基本持平**：`w30 91.77 vs 96.03`，但 `充值` 错贴已消除、整页无重叠；像素差来自字体密度与留白。
- **t3 回退 4.6 分**：媒体切片把二维码/样机贴到右下角并互相重叠，底部横幅被挤出画布 → 观感仍优于 v1.6 的"白字消失"，但像素分低于 v1.5。**未达成"全面压制 omni"的商业目标。**

下一步（v1.7.1 建议）：给 `media_*` 加"只许用一次 + 必须落在原 placement + 禁止与其它 media 重叠 + 禁止超出画布"的硬约束，并在覆盖度校验里加 `media-overlap` 诊断。

## 5. 零回归

- 7 页冻结红线 `13/6/10/14/9/3/6` 逐位一致；
- 全量单测 **1931 passed / 8 skipped / 0 failed**（211.2s，系统临时 `--basetemp`；新增 12 条）；
- DOM 重发 A/B（同一份 HTML、零 Token）：AtomGit `b→F 93.17→93.15`、`Ref→F 87.12→87.04`（±2px 96.81→96.87）；
  ERP `96.09→96.09`、`91.14→91.14`；Gmail `90.68→90.68`、`85.68→85.68`。
  三页 `…` 分别为 3/0/0（无裸 `…`），`skipped_occluded` 1/0/0。
  marketplace / FluxWeaver 的 hybrid HTML 未留存（产物已被清理），本轮无法做同口径 A/B，只经红线复核。


---

# 6. 补丁：`media_*` 几何防叠与归位雷达（提交 `fdb5b29`）

## 6.1 切片收紧
- 框内存在大字号文本（最大 OCR 框高 ≥ max(26px, 6% 框高) 且文字覆盖 ≥6%）→ **不切**。
  t3 的 5 块降到 **1 块**（右侧 224×1328 图标窄栏），吸底文字横幅回到原生 HTML。

## 6.2 `media-placement` 诊断（`STRUCTURE_JS` + `structure_gate`）
`media_images` / `media_texts` 采集 + `media_placement_issues()`：
`media-reuse`（同图 >1 次）、`media-overlap`（互叠 >15% 较小框 / 压字 >20% media 面积）、
`media-drift`（中心偏移 >120px 或缩放比出 [0.55, 1.8]）、`media-overflow`（出画布）。
命中即在 `warnings` 里记 `media-placement`，明细进 `gate["media_issues"]`。

## 6.3 接入 R1 与闭环
- `_pick_best`：每处问题扣 **1.5 分**（`MEDIA_ISSUE_PENALTY`）；
- 闭环：ROI 优先级 **980**，提示词直接给"当前框 vs 原图目标框 + 每张只贴一次"；
- `decide()` 新增 `media-*` 单调减少通道，文案四条硬红线仍排在它前面。

## 6.4 `--hybrid-reuse` 不再误拉闭环
未显式给 `--loop-rounds` 时返回 `0`（纯复用重发）。t3 的 Axure 补发实测 **24.8 s** 完成、
日志只有一次"起点"（来自首次生成），不再重烧 4 轮。

## 6.5 t3 复验（同命令，不补 `--loop-rounds`）

| 指标 | v1.7 首版 | **本轮** | v1.5 基线 |
|---|---|---|---|
| Ref→Figma w30 | 64.51 | **73.12** | 69.11 |
| Ref→Figma w15 | 62.65 | 59.10 | 61.35 |
| b→Figma w30 | 95.55 | 92.02 | 93.87 |
| 媒体块 | 5 | **1** | 0 |
| Axure | 226 控件 | **182 控件** | 282 控件 |
| `--generate-twice` | 一致 | **逐字节一致**（236,704 B） | 一致 |

w30 比 v1.5 +4.01、比首版 +8.61；w15 比 v1.5 −2.25（图标区改成原图、字形覆盖减少）。
**仍未超过 omni-cv 的 83.93。**

## 6.6 残留
t3 图标池里仍有 `涨薪` / `免费发布` 两枚**图内自带文字**的红色按钮（136×88 级），
OCR 覆盖率低于 18% 阈值 → 未被 `_contains_readable_text` 拦下。下一轮可把判据从
"OCR 文本覆盖率"改成"框内高对比小字号笔画密度"，或直接对 `crop_*` 做一次 12px 以下字形检测。
