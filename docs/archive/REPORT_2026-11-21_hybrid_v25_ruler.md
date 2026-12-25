# v2.5：外置标尺 + 2D 行带 + 块级几何（2026-11-21 晚）

分支 `feat/hybrid-vlm-html`，模型固定 `qwen3-vl-plus`，`--rounds 1 --attempts 2`。
`omni-cv` / `--route dom` / `figma_bridge` 零 diff，只改 `scripts/hybrid_html_prototype.py` 与单测。

---

## 0. 结论先说（不粉饰）

**结构修好了 3 项，分数没涨。**

| 页面 | 指标 | v2 | **v2.5** | 变化 |
|---|---|---|---|---|
| marketplace | Ref→browser | 92.31 | **91.26** | −1.05 |
| | browser→Figma | 98.40 | **96.19** | −2.21 |
| | Ref→Figma | 92.62 | **91.31** | −1.31 |
| FluxWeaver | Ref→browser | 91.80 | **91.49** | −0.31 |
| | browser→Figma | 97.29 | **96.66** | −0.63 |
| | Ref→Figma | 92.04 | **91.80** | −0.24 |

**但门禁这条线是进步的**：FluxWeaver 的 `canvas-overflow` 从「1920→2058」变成 **彻底清零**
（画布严丝合缝 1920×826），marketplace 从「1336→2116」收到「1336→1539」；
`absolute_ratio` 两页 0.02 / 0.00；折扣章回到卡片里；Logo 回来；输入框截图不再进素材。

结论：**v2.5 的"诊断信息"质量提升了，但模型没有按这些信息改布局。**
具体原因见 §6，不是"提示词没写"，是写法与模型的注意力分配不匹配。

---

## 1. 本轮做了什么

### 1.1 外置真实像素标尺（不污染画面）
`build_ruler_image()`：顶部 + 左侧各外扩 40px 浅灰刻度带，原图**一个像素都不遮**。
每 200px 主刻度带数字（数字就是原图 CSS 像素）、每 50px 次刻度，
画布原点用 1px 红线标出。送图上限从 2048 提到 **2560**，2544 宽页基本 1:1
（`preview_scale` 1.0），刻度不会被缩糊。
Prompt 明写：标尺不属于画布、严禁画进 HTML、读数直接用不要换算。

样本：`output/v25_pack_marketplace/reference_ruler.png`（2584×1376）。

### 1.2 `grounding_pack` 升到 `2.5`
新增三块**有空间关系、无逐字坐标**的结构信息：

- **`row_bands`**：水平行带 + 左右分栏。y 重叠（或并排且 y 相近）归一条带，
  带内按 x 间隙分列，给 `w_pct` / `role` / `texts` / `layout`，还带 `fields`
  （标签 + 紧邻宽控件的配对）。
  marketplace 实测：hero 那一条是 `flex-row space-between`、两列 35% / 30%，
  左列"模型广场+副标题"、右列"搜索框"——正是需要的那句"它们在同一行"。
- **`block_hints`**：`grid_columns` / `card_width` / `card_height` / `card_gap` /
  `type_scale`（caption/body/h2/h1）/ `compact_controls`（小控件近似宽度）。
- **`floating_badge`**：卡片右上角的徽章，碎片自动合并（`5.8` + `折` → `5.8折`），
  带 `anchor:"top-right"` / `approx_size` / `rotated`，作为**卡片自己的子字段**输出，
  并从卡片文案里摘掉，避免"章画一次、字再写一次"。
- **表格**补 `col_pct`（列宽占比），Prompt 要求 `table-layout:fixed` + `colgroup` 按占比分配。

### 1.3 区块 ↔ 行带双向标注
只给 `row_bands` 不够：模型仍按 `content_outline` 的文档顺序排。
所以给每个区块标 `row`（属于第几条带），给每条带标 `sections`（这条带包含哪些区块）。
marketplace 实测：`散落文字` 与 `卡片 6` 都是 `row: 1`，`row_bands[1].sections` 正是这两个。

### 1.4 两处素材抠图 Bug（都在阶段一）
- **输入框被当插图**：判据换成"宽高比 ≥3 且有字"或"宽高比 ≥1.9 + 大片同色 + 有字"。
  FluxWeaver 的 `auto_backup`、`下次执行时间` 两张输入框截图**已消失**（assets 6 → 4）。
- **品牌 Logo 被 OCR 挖空**：改成"在顶栏左上角找墨迹外接框 + 并紧邻字标（24px 内），
  从原图直接裁"。FluxWeaver 的 TETUO AUTO **完整回来了**（此前完全没有）。

### 1.5 流式 / 高 max_tokens / 探测
新增 `--max-tokens`、`--thinking-budget`、`--reasoning-effort`、`--stream/--no-stream`、
`--probe-model`；`call_vision()` 自己发请求（不动 `llm_service`），
按"全量注入 → 只走 extra_body → 全不注入"三级降级，任何可选参数都不会把整轮跑挂。
报告里逐轮记 `prompt_tokens / completion_tokens / reasoning_tokens / finish_reason`。

---

## 2. v2 vs v2.5 量化对照（含 omni-cv 基线）

| 页面 | 口径 | omni-cv | v2 | **v2.5** |
|---|---|---|---|---|
| marketplace | `Ref→browser` within30/15/mean | — | 92.31 / 53.33 / 21.03 | **91.26 / 87.64 / 17.65** |
| | `browser→Figma` | — | **98.40** / 98.24 / 1.79 | 96.19 / 95.88 / 4.83 |
| | `Ref→Figma` | **95.12** | **92.62** / 53.58 / 20.48 | 91.31 / 87.56 / 17.62 |
| | `text_coverage` | — | 0.909 | 0.860 |
| | `absolute_ratio` | — | 0.118 | **0.020** |
| | `semantic_widgets` | — | 6 | 6 |
| | `canvas-overflow` | — | 1336 → 2116 | 1336 → 1539 |
| FluxWeaver | `Ref→browser` | — | 91.80 / 88.94 / 13.10 | **91.49 / 87.25 / 11.93** |
| | `browser→Figma` | — | **97.29** / 96.18 / 3.07 | 96.66 / 96.18 / 3.65 |
| | `Ref→Figma` | **95.30** | **92.04** / 88.52 / 13.21 | 91.80 / 87.64 / 11.74 |
| | `text_coverage` | — | 1.000 | 0.910 |
| | `absolute_ratio` | — | 0.000 | 0.000 |
| | `semantic_widgets` | — | 18 | **19** |
| | `canvas-overflow` | — | 1920 → 2058 | **无** |

> marketplace 的 `within15` 从 53.33 涨到 87.64：v2 那版是"整体压暗一档"的错，
> v2.5 没有这个毛病——虽然 `within30` 低一点，但**颜色/明度更准**。

---

## 3. 结构门禁与 Axure

| 页面 | 版本 | absolute | coverage | widgets | overflow | Axure 页/控件/资源 | 原生控件 | 逐字节 |
|---|---|---|---|---|---|---|---|---|
| marketplace | v2 | 0.118 | 0.909 | 6 | 1336→2116 | 1/97/9 | 14 / 1 | `9cbc7b07…` |
| | **v2.5** | **0.020** | 0.860 | 6 | 1336→1539 | 1/89/8 | **12 / 1** | `identical` |
| FluxWeaver | v2 | 0.000 | 1.000 | 18 | 1920→2058 | 1/218/8 | 5 / 12 | `48834eb6…` |
| | **v2.5** | **0.000** | 0.910 | **19** | **无** | 1/154/2 | 5 / 12 | `identical` |

两页 `self_check` / `integrity` 全 ok，`--generate-twice` 逐字节一致。

---

## 4. Token / 耗时 / finish_reason

| 页面 | 尝试 | prompt | completion | reasoning | finish | VLM | 全链路 |
|---|---|---|---|---|---|---|---|
| marketplace | r1a1（采纳） | 6276 | 2970 | — | stop | 43.3s | 149.3s |
| | r1a2 | 6276 | 2719 | — | stop | 40.5s | |
| FluxWeaver | r1a1 | 5528 | 2899 | — | stop | 45.1s | 179.2s |
| | r1a2（采纳） | 5528 | 4190 | — | stop | 61.6s | |

v2 那轮没有 Token 记账（旧代码），本轮起每次调用都有。
`finish_reason` 两次都是 `stop`，**没有被 `max_tokens` 截断**。

`--probe-model` 对 `qwen3-vl-plus` 的实测（3 秒级）：

```
text ping        ok
stream           ok
stream+usage     ok（服务端流式响应自带 usage）
max_tokens 32768 ok
max_tokens 65536 reject  400 Range of max_tokens should be [1, 32768]
thinking_budget  ok（extra_body）
reasoning_effort reject（SDK 不认 kwarg）→ 走 extra_body 后 ok
```

---

## 5. 定向缺陷核对（5 条）

| # | 问题 | 结果 |
|---|---|---|
| ① | marketplace hero 重叠 + 搜索框掉行 | **一半**：标题/副标题不再重叠；**搜索框仍掉到下一行**（见 §6.1） |
| ② | `5.8 折` / `8.8 折` 挂回卡片 | **是**：两枚章都在各自卡片右上角（`rotated:true`，CSS `rotate`），不再跑到画布角；8.8 章贴到画布右缘，略出界 |
| ③ | marketplace 底部重复卡片溢出 | **部分**：没有整块重复了，但仍溢 203px（底部 banner 行被画成整高卡片，见 §6.2） |
| ④ | FluxWeaver 表格右溢 + 按钮撑满整列 | **是**：表格 `table-layout:fixed` + `col_pct`，画布 1920×826 严丝合缝；`复制/导出/刷新` 是紧凑按钮 |
| ⑤ | FluxWeaver Logo 恢复 + 顶栏无输入框误贴 | **是**：TETUO AUTO 完整回来、输入框截图消失；但模型把 `brand_logo.png` 用了两次（左一份右一份，见 §6.3） |

---

## 6. 为什么分数没涨（诊断，下一轮直接用）

### 6.1 行带"说了"但模型没"听"：它按文档顺序排
marketplace 的 `row_bands[1]` 明确写着两列 35%/30%、`flex-row space-between`，
区块上也有 `row: 1`。模型仍然把搜索框放到了标题下方、独占一行。
说明**"同排"这件事用文字描述不够，得让它在数据里"物理同排"**——
下一轮把 `content_outline` 里同 `row` 的区块**合并成一个条目**（`row_blocks`），
而不是并列两条再靠 prompt 提醒。

### 6.2 `card_height` 是全局中位数，被套到了底部 banner
marketplace 的卡片有两种高度：637（真卡片）和 76（底部条）。`block_hints.card_height=637`
是两者的中位数上限，模型把 76 高的底部条也画成 637 → 溢出 203px。
下一轮：每个 `card-grid` 自带 `card_size: [w,h]`（分组内的真实尺寸），
`block_hints` 只作兜底。

### 6.3 `brand_logo` 被用两次
FluxWeaver 的 HTML 里 `<img src="assets/brand_logo.png">` 出现 2 次，
Figma 里就是左右各一枚 Logo。下一轮在 Prompt 里给素材加"每个 path 只能用一次"。

### 6.4 覆盖率掉了（0.909→0.860 / 1.000→0.910）
提示词从 9 条涨到 15 条、payload 多了 3.8KB 结构信息，
模型把预算挪去"摆结构"，次要文案被丢了（`text_coverage` 直接反映）。
下一轮把 `content_outline` 压成"只给文案 + row 编号"的紧凑格式，别再重复列区块名。

---

## 7. 零回归

| 项 | 结果 |
|---|---|
| 七页冻结红线 | **13 / 6 / 10 / 14 / 9 / 3 / 6**（`--out-suffix _gate_v25`） |
| 全量单测 | **1775 passed / 8 skipped / 0 failed**（v2 的 1762 + 13 条 v2.5 用例） |
| `omni-cv` / `--route dom` / `figma_bridge` | 零 diff |
