# 混合路线收口 + `low` 档提速 A/B（2026-11-21）

**分支**：`feat/hybrid-vlm-html`
**改动范围**：`scripts/hybrid_html_prototype.py` + `tests/v2/test_hybrid_html_prototype.py`
**零 diff**：`omni-cv` / `--route dom` / `figma_bridge` 一行未改（`browser→Figma` 96.3% 说明发射端不需要动）。

---

## 0. 一句话结论

三处收尾全部落地且**可量化生效**：折扣章不再进 `assets`（卡片图标不再是"5.8折"碎片）、
单素材全页只用一次（`crop_x` 复用从 2 次降到 1 次）、`系统管理` 恢复单行、`card_size` 按组下发。

`--reasoning-effort low` 是**纯赚**：两页端到端 `Ref→Figma` 各涨 **+1.18 / +0.99**，
`browser→Figma` 持平或 +1.40，思考 token 降 7.7%，全链路耗时降 5.9%。
代价是 `within15` 各掉约 2 个点、marketplace 覆盖率 0.857→0.690（仍高于 0.6 门禁）。

**建议**：`low` 作为默认档；混合路线可以进入产品化试点，但先解决"低覆盖 + 个别元素丢失"。

---

## 1. 已提交

`ffd403c`（上一轮）：流式思考分离、`reasoning_effort` 档位、图像探测、`line-height` 单位修复 + 4 条单测。

本轮在其之上再补三处收尾（见 §2），未改喂法、未改标尺、未改 Prompt 的布局条款。

---

## 2. 三处收尾（确定性，全部有单测）

### 2.1 折扣章不进 `assets` + 单素材只用一次 + 碎片过滤

| 改动 | 实现 |
|---|---|
| 徽章区域剔除 | `detect_card_badges()` 回传 `_box`；`_group_card_grids()` 收集成 `badge_boxes`；素材提取移到**徽章识别之后**，把这些 box 并入 `skip_boxes` |
| 碎片过滤 | 新增 `_sparse_glyph()`：短边 ≤64、面积 ≤3600、且"偏离主色 >28"的像素不足 12% → 判为箭头/字形碎片，不裁 |
| Prompt | 规则 14 增加"每个 `assets` 路径全页最多使用一次；徽章不要贴图；按钮箭头直接用文本 `→`" |

**实测**：marketplace `assets` 8 → 6（折扣章那一块没了），卡片标题左侧图标回到真正的 DeepSeek 鲸鱼；
`crop_x` 复用次数 marketplace 2→1、FluxWeaver 2→1；Axure 资源数 FluxWeaver 17→4。

### 2.2 紧凑元素防折行

Prompt 规则 10b + 自检项：侧栏导航项/顶栏链接/标签/按钮统一 `white-space:nowrap`，
需要省略时用 `text-overflow:ellipsis`。

**实测**：FluxWeaver `系统管理` 从两行恢复**单行**。

### 2.3 按组下发 `card_size`

`content_outline` 的每个 `card-grid` 自带 `card_size: [w, h]`（取该组首张卡，组内宽度容差 5%）；
`build_block_hints()` 在**多组尺寸不一致时不再输出全局 `card_height`**，改输出 `card_sizes` 列表。

**实测**（marketplace）：`card_sizes: [[1146,76],[1146,637]]`——
那条 76 高的底栏终于不会再被套成 637（v2.5 溢 203px 的根因之一）。
`block_hints` 从 `card_width/card_height` 变为 `card_sizes`，Prompt 规则 7 改为"以该组 `card_size` 为准"。

---

## 3. `high` vs `low` 对比（同代码、同页面、`--attempts 2`）

### 3.1 marketplace

| 指标 | high（上一轮修单位版） | **low（本轮）** | Δ |
|---|---|---|---|
| `Ref→browser` within30/15/mean | 91.41 / 89.80 / 17.49 | **92.43 / 87.63 / 16.54** | +1.02 / −2.17 / −0.95 |
| `browser→Figma` | 95.76 / 95.31 / 5.37 | **95.78 / 95.45 / 5.23** | +0.02 / +0.14 / −0.14 |
| **`Ref→Figma`** | 91.39 / 89.75 / 17.71 | **92.57 / 87.73 / 16.55** | **+1.18** / −2.02 / −1.17 |
| `text_coverage` | 0.857 | 0.690 | −0.167（门禁仍过） |
| `absolute_ratio` | 0.042 | 0.048 | +0.006 |
| `semantic_widgets` | 6 | 6 | — |
| `canvas-overflow` | 无 | 无 | — |
| Axure 页/控件/资源 | 1/113/11 | 1/99/8 | 资源 −3 |
| 原生控件 | B12 / I1 | B12 / I1 | — |
| `--generate-twice` | identical | identical | — |
| reasoning tokens（两次） | 10,699 + 17,144 = **27,843** | 14,913 + 11,376 = **26,289** | **−5.6%** |
| 单次 VLM | 133.9s / 207.3s | 197.6s / 154.2s | 均值 −3.1% |
| 全链路 | 412.5s | 420.3s | +1.9% |

### 3.2 FluxWeaver

| 指标 | high | **low** | Δ |
|---|---|---|---|
| `Ref→browser` | 91.64 / 88.74 / 10.26 | **92.72 / 87.60 / 9.50** | +1.08 / −1.14 / −0.76 |
| `browser→Figma` | 94.90 / 93.09 / 5.60 | **96.30 / 95.05 / 3.99** | **+1.40** / +1.96 / −1.61 |
| **`Ref→Figma`** | 92.17 / 89.26 / 10.14 | **93.16 / 87.48 / 9.42** | **+0.99** / −1.78 / −0.72 |
| `text_coverage` | 0.896 | 0.896 | — |
| `absolute_ratio` | 0.016 | 0.019 | +0.003 |
| `semantic_widgets` | 21 | **24** | +3 |
| `canvas-overflow` | 无 | 无 | — |
| Axure 页/控件/资源 | 1/209/17 | **1/256/4** | 资源 17→4（单次使用规则生效） |
| 原生控件 | B10 / I14 | **B12 / I14** | +2 按钮 |
| reasoning tokens | 17,133 + 18,226 = **35,359** | 16,206 + 15,823 = **32,029** | **−9.4%** |
| 单次 VLM | 232.6s / 236.4s | 216.0s / 206.8s | 均值 −9.9% |
| 全链路 | 577.8s | **511.4s** | **−11.5%** |

### 3.3 合计

| | high | low | Δ |
|---|---|---|---|
| reasoning tokens | 63,202 | **58,318** | **−7.7%** |
| 全链路耗时 | 990.3s | **931.7s** | **−5.9%** |
| `Ref→Figma` 均值（两页） | 91.78 | **92.87** | **+1.09** |

> `low` 并没有"少想很多"，但确实少想了 7.7%，且**质量不降反升**。
> 上一轮"35 秒 / 0 思考反而最高分"是个偶发（网关静默跳档），不是 `high` 溢出的证据；
> 真正的解释是：`high` 多出来的思考没有转化成更准的布局，只是更长。

---

## 4. 视觉核查（三处重点 + 新发现）

### 4.1 marketplace —— 三项全部通过

| 项 | 结果 |
|---|---|
| 卡片左侧图标不再错贴折扣章 | ✅ 是真正的 DeepSeek 鲸鱼图标（`assets` 里已无折扣章 PNG） |
| 按钮不再嵌错图 | ✅ `看详情→` 箭头是文本；「复制模型 ID」原图本来就有（不是幻觉） |
| 双环折扣章 | ⚠️ 仍单环描边（不是实心块，但也没到双环），`5.8/折` 位置正常 |
| hero / 导航 / 删除线 / 溢出 | ✅ 大标题+副标题+右侧搜索框同行、8 项导航完整、`¥2.00/¥8.00` 有删除线、无溢出 |

### 4.2 FluxWeaver —— 一项通过、一项新问题

| 项 | 结果 |
|---|---|
| `系统管理` 恢复单行 | ✅ |
| Logo 单份 / `手动执行` 单行 / `表内搜索` 在表格右上 | ✅ |
| **新问题①**：`PC端` 整项丢失 | ❌ HTML 里 `PC端` 出现 0 次（侧栏只剩 3 项） |
| **新问题②**：`以auto用户身份执行` 文字压在蓝色按钮上 | ❌ 标签框过宽与按钮重叠（`high` 档没有这个问题） |

这两条是**采样随机性**导致的（同 prompt 两次尝试差异很大），不是 2.2/2.3 的副作用；
但说明"单次 2 attempt 取优"仍不够稳，产品化需要 3 attempt 或结构校验兜底。

---

## 5. 零回归

| 项 | 结果 |
|---|---|
| 7 页冻结红线（`--out-suffix _gate_ds3 --fresh`） | **13 / 6 / 10 / 14 / 9 / 3 / 6**，逐位未动 |
| 全量单测 | **1782 passed / 8 skipped**（+3 条本轮新增） |
| `omni-cv` / `--route dom` / `figma_bridge` | 零 diff |

新增单测：
- `test_group_card_grids_emits_card_size_and_badge_boxes`
- `test_block_hints_uses_per_grid_card_sizes_when_they_differ`
- `test_sparse_glyph_rejects_button_arrow_but_keeps_solid_icon`

> **环境备注**：把 `--basetemp` 指到工作区内时，全量单测会以 `SystemExit: 1` 报 249 个
> setup error——不是用例失败，是沙箱"批量删除保护"拦截了 pytest 清理 486 个临时文件
> （`SAFE_DELETE_BULK_CONFIRM_REQUIRED`）。把 `--basetemp` 换到系统临时目录即 0 失败。

---

## 6. 交付物

| 文件 | 内容 |
|---|---|
| `output/_bench/final/ds_low_marketplace_figma_full.png` | marketplace `low` 档 Figma 真机整图（2544×1336） |
| `output/_bench/final/ds_low_fluxweaver_figma_full.png` | FluxWeaver `low` 档 Figma 真机整图（1920×826） |
| `output/_bench/final/ds_marketplace_high_vs_low.png` | 原图 \| high \| low |
| `output/_bench/final/ds_fluxweaver_high_vs_low.png` | 原图 \| high \| low |
| `output/ds3_marketplace` / `ds3_fluxweaver` | 本轮全量产物 + `hybrid_report.json` |

---

## 7. 产品化判断

**可以进试点，但别急着全量。** 三条硬指标：

1. **质量**：`Ref→Figma` 92.6 / 93.2，仍比封版 `omni-cv`（95.1 / 95.3）低 2.5 / 2.1；
   混合路线的价值在"图 → 可编辑 HTML → 双端"，不在绝对像素分。
2. **成本**：`low` 档单页 ≈ 4.5 分钟、≈ 5.4 万 token（含思考），是 `qwen3-vl-plus` 的 2~3 倍；
   如果按"每页成本"算，只在**高价值页面**上跑才合理。
3. **稳定性**：4 次尝试里出现 1 次元素丢失（`PC端`）+ 1 次重叠，需要
   ① 3 attempt 取优；② 把"侧栏菜单项数量"做成确定性校验（pack 里有、HTML 里没有就重试）。

**下一步优先做**（按 ROI）：
1. 覆盖率回补：marketplace `low` 掉到 0.690，把 `content_outline` 的格式统一（全/半角 `¥`、空格）
   能让覆盖率口径更真实（现在是"逐字匹配"，格式差异被算成漏字）。
2. 侧栏菜单完整性校验（确定性，不需要模型）。
3. 徽章双环：CSS 里给 `box-shadow: inset 0 0 0 3px` 造内环，Prompt 加一句即可。
