# 混合路线 v2：喂法重构 + 结构门禁（2026-11-21 晚）

分支 `feat/hybrid-vlm-html`（从 `v1.1.0-dom-calibrated` 拉出），模型固定 `qwen3-vl-plus`，
`omni-cv` 与 `--route dom` 核心代码**一行未改**。本轮只改 `scripts/hybrid_html_prototype.py`
与其单测。

---

## 0. 一句话结论

1. **`browser.png → Figma` 已回到 97%+（98.40 / 97.29）**，但归因和上一轮的猜测不同：
   89.97 的主因是**画布口径不一致**（发射视口 900 vs 原图 826，纵向压扁 8.9%），
   不是"绝对定位 div 海洋"——同一份 v1 HTML 只修画布就回到 97.02。
2. v2 的真正收益在**结构**：marketplace 的 `absolute_ratio` **1.000 → 0.118**（86 个元素
   曾经全是绝对定位）、FluxWeaver **0.617 → 0.000**；语义控件 marketplace **0 → 6**、
   Axure 控件 82 → **97**、原生控件 0 → **15**。
3. 代价：marketplace 端到端 −3.4（95.98 → 92.62），FluxWeaver 持平（92.08 → 92.04）。
   视觉型页面失去"逐条坐标"这根拐杖后，块内间距靠模型目测，精度回退。

---

## 1. v2 喂法：只给四类信息，一个坐标都不给

`grounding_pack` 升到 `hybrid-grounding-pack/2.0`：

| 字段 | 内容 | v1 对比 |
|---|---|---|
| `canvas` | `width/height/background` + `preview_width/preview_scale` | 新增预览缩放比 |
| `macro_layout` | `sidebar.width` / `topbar.height` / `content.{left,top,right,bottom}` / `main_axis` / `grid_columns` | 替代 v1 的 `regions[].box` |
| `content_outline` | 按阅读顺序的区块纯文案；表格是 `{columns, rows}` 二维表；卡片网格是 `cards[][]` | 替代 v1 的 `ocr_texts[].box` |
| `assets` | `path` + `width/height` + `placement`（"左上角"…）+ `kind` | 去掉了 `box` |

逐条坐标（OCR 的 `[x,y,w,h]`）只落 `ocr_truth.json`，**仅供内部核对覆盖率**，永不进提示词。

确定性保障：

- `prompt_payload()` 只返回上面四个键；单测用正则断言序列化结果里**不存在四元数字数组**
  （`test_prompt_payload_carries_no_per_item_coordinates`）。
- 规则文本里也不再出现 `ocr_texts` / `regions[i]` / `left:` 这类话术。

表格识别（`_detect_table`，纯 CV 无模型）：先按 y 中心聚"视觉行"，再找**连续 ≥4 行、
每行同列数（≥3）**的run，再校验每列边界离散度 < 行带宽 8%、行距连续、行带高度 < 画布 75%。
FluxWeaver 一枪命中 7 列 × 5 行，表头与 JSON 单元格原样保留。

> 列数下限取 3 是刻意的：两格一行的重复结构多半是"标签 | 取值"的表单行
> （FluxWeaver 表单正是这个形状），当表喂给模型会把它写成 `<table>`。

---

## 2. 提示词：从"按 box 摆"改成"必须真排版"

`ROUND1_RULES` 重写为 4 组硬约束：

- **画布**：`html,body{W×H;overflow:hidden;background}` + 预览缩放比（见 §3）；
- **布局**：侧栏 `flex:0 0 {W}px` + 主区 `flex:1;min-width:0`；卡片 `display:grid;repeat(N,1fr)`；
  表单行 `grid-template-columns:160px 1fr`；数据表必须原生 `<table>`；
  **严禁**对主体/侧栏/顶栏/卡片/表单行/表格/单元格/按钮用 `absolute|fixed`，
  只有悬浮角标、倾斜折扣章、输入框内小图标可以，且全页 ≤15%；
- **语义**：搜索框 `input[type=search]`、按钮 `button`、表格 `table>thead>tbody`，禁止 div 冒充；
- **文案素材**：逐字取自 outline、同一段只出现一次；素材 `<img>` 按 `placement` 摆位、禁止整页贴图。

默认值改为 **`--rounds 1`**（R2 整篇重写三轮实测 93.80 / 86.34 / 76.50，稳定负收益），
保留开关与"门禁通过且分更高才采纳"的守卫。`--attempts 2` 仍然保留。

---

## 3. 一个绕过不掉的坑：画布口径

采集端视口默认 `1440×900`，画布高度取 `max(视口, 内容)`：

| 页面 | 原图 | v1 画板 | 后果 |
|---|---|---|---|
| FluxWeaver | 1920×826 | **1920×900** | 评分时 900 被压回 826，整页纵向压扁 8.9% |
| marketplace | 2544×1336 | 2544×1343 | 只差 7px，几乎无影响 |

修法（都在本脚本内，不动 `--route dom`）：

1. `clip_body()`：把 body 内容包一层 `width:W;height:H;overflow:hidden` 的裁剪盒。
   只写 `html,body{overflow:hidden}` 不够——`scrollHeight` 仍报内容高度（实测 2116），
   采集端就拿它当画布。
2. `_viewport_env()`：发射时把 `PLAYWRIGHT_VIEWPORT_WIDTH/HEIGHT` 设成画布尺寸
   （这两个是既有配置项的环境变量，不是改代码）。

单变量验证（同一份 v1 HTML，只修画布）：

| 页面 | browser→Figma（原样） | browser→Figma（只修画布） | ref→Figma（只修画布） |
|---|---|---|---|
| marketplace | 95.62 | **97.23** | **95.98** |
| FluxWeaver | 89.97 | **97.02** | **92.08** |

**结论：89.97 不是绝对定位造成的。** 上一轮把它归因到"div 海洋"是错的，这里更正。

---

## 4. 结构门禁（Playwright 内确定性度量）

`STRUCTURE_JS` 在渲染时一次取全，`structure_gate()` 判定：

| 指标 | 阈值 | 说明 |
|---|---|---|
| `text_coverage` | ≥ 0.60 | 逐条文案命中率（防整页贴图/大面积留白） |
| `absolute_ratio` | ≤ 0.15 | `absolute+fixed` / 可见元素数（"div 海洋"指纹） |
| `semantic_widgets` | 仅统计 | `button/input/textarea/select/table` 计数，进报告 |
| `canvas-overflow` | 内容 ≤ 画布 ×1.01 | **新增**：量裁剪盒内部 `scrollWidth/Height`，超了说明有内容被裁掉 |

择优规则：门禁通过者优先，其次 `within30` 高者；一组都没通过则取最高分并标
`structure_degraded=true`。

---

## 5. 同口径成绩（固定 qwen3-vl-plus）

### 5.1 逐页

| 页面 | 口径 | within30 | within15 | mean |
|---|---|---|---|---|
| **marketplace** | v1 `Ref→browser` | 95.85 | 92.60 | 9.832 |
| | **v2 `Ref→browser`**（r1a2，采纳） | **92.31** | 53.33 | 21.032 |
| | v2 `Ref→browser`（r1a1，未采纳） | 91.20 | 81.88 | 19.585 |
| | v1 `browser→Figma` | 95.62 | — | — |
| | **v2 `browser→Figma`** | **98.40** | 98.24 | 1.790 |
| | v1 `Ref→Figma` | 94.36 | — | — |
| | **v2 `Ref→Figma`** | **92.62** | 53.58 | 20.475 |
| | omni-cv 基线 `Ref→Figma` | 95.12 | — | — |
| **FluxWeaver** | v1 `Ref→browser` | 90.94 | 89.28 | 11.359 |
| | **v2 `Ref→browser`**（r1a1，采纳） | **91.80** | 88.94 | 13.103 |
| | v2 `Ref→browser`（r1a2，未采纳） | 88.60 | 84.56 | 17.929 |
| | v1 `browser→Figma` | 89.97 | — | — |
| | **v2 `browser→Figma`** | **97.29** | 96.18 | 3.071 |
| | v1 `Ref→Figma` | 89.32 | — | — |
| | **v2 `Ref→Figma`** | **92.04** | 88.52 | 13.208 |
| | omni-cv 基线 `Ref→Figma` | 95.30 | — | — |

三个口径一起看才清楚：**v2 让 `browser→Figma` 从 95.62/89.97 抬到 98.40/97.29**
（DOM 编译器的忠实度达标），但 `Ref→browser` 掉了（marketplace −3.5、FluxWeaver +0.9），
所以端到端 marketplace −1.7（对 v1）/ −3.4（对修好画布的 v1），FluxWeaver 基本持平。

### 5.2 结构指标

| 页面 | 版本 | visible | absolute | ratio | flex/grid | 语义控件 | 表格行 | coverage |
|---|---|---|---|---|---|---|---|---|
| marketplace | v1 | 86 | 86 | **1.000** | 0 / 0 | 0 | 0 | 1.000 |
| | **v2** | 85 | 10 | **0.118** | 19 / 2 | **6**（button 5 / input 1） | 0 | 0.909 |
| FluxWeaver | v1 | 188 | 116 | **0.617** | 11 / 0 | 16（b5/i10/t1/tb1） | 6 | 1.000 |
| | **v2** | 142 | 0 | **0.000** | 18 / 13 | **18**（b5/i11/t1/tb1） | **6** | 1.000 |

两个反直觉的事实：

- marketplace v1 是**纯绝对定位**（86/86），浏览器分却最高（95.85）——因为每条文字的
  `left/top/width` 都是真值，模型不需要目测。这正是"坐标拐杖"的另一面。
- FluxWeaver v1 的 absolute_ratio 是 0.617 而不是 1.0：表格和表单控件它写成了原生标签，
  但页面骨架仍然靠绝对定位。

### 5.3 耗时

| 页面 | 真值包 | VLM（2 次 attempts） | DOM→Figma 发射 | Figma 导出 | Axure ×2 | 全链路 |
|---|---|---|---|---|---|---|
| marketplace | 8.24s | 142.3s（62.8 + 79.5） | 20.2s | 11.7s | 23.7s | **210.8s** |
| FluxWeaver | 5.68s | 170.0s（81.3 + 88.7） | 25.9s | 17.4s | 23.6s | **245.4s** |

`--rounds 1` 相比 v1 的"R1+R2"省掉一整次整篇重写（约 80~110s）。

---

## 6. Axure 双页

| 页面 | 页/控件/资源 | self_check | integrity | 逐字节 | 原生控件 | 对照 omni-cv |
|---|---|---|---|---|---|---|
| marketplace（v2） | 1 / 97 / 9 | ok | ok | `9cbc7b07…` 两次一致 | **Button 14 / TextField 1** | 0 / 0 |
| marketplace（v1） | 1 / 82 / 8 | ok | ok | 一致 | 0 / 0 | 0 / 0 |
| FluxWeaver（v2） | 1 / 218 / 8 | ok | ok | `48834eb6…` 两次一致 | Button 5 / TextField 12 | Button 5 / TextField 11 |
| FluxWeaver（v1） | 1 / 106 / 9 | ok | ok | 一致 | Button 5 / TextField 10 | — |

`comparison.ok=false` 但 `content_mismatches=0`（±1px 控件高取整，RP8 固有），与前几轮一致。

marketplace 的 15 个控件全部来自 `<button>` / `<input type="search">`——这是 v1 完全为 0 的地方
（v1 那版模型把搜索框和按钮写成了 div）。FluxWeaver 的 v1 就已经有 16 个（5/10/1），v2 是 18 个，CV 基线 16 个——
说明**表单页 CV 本来就能猜对控件，语义标签赢的是"来源可靠"，不是数量**；
真正从 0 到 15 的是 marketplace 这种"没有输入框可猜"的视觉页。

---

## 7. 肉眼复核（`output/_bench/final/v2_*_four_way.png`）

已消除：
- **侧栏穿模**：FluxWeaver 侧栏独立成列，主内容从 x=281 起，不再被覆盖；
- **重复搜索框**：marketplace 只剩一个；
- **整页贴图**：`coverage 0.909 / 1.000`，没有 `<img>` 铺满。

仍在：
- **marketplace 的 hero 区仍用绝对定位**（badge 压住标题下沿，浏览器端就重叠），
  Figma 端标题因此被裁掉——`absolute_ratio 0.118` 刚好压在 0.15 阈值之下，门禁没拦。
- **折扣章没跟着卡片走**：8.8 章跑到画布右上角被裁，5.8 章消失（outline 里"8.8"和"折"
  被拆到不同视觉行，模型只画了一处）。
- **marketplace 底部多出一排卡片按钮**（重复实现），导致内容高 2116 > 画布 1336，
  门禁报 `canvas-overflow`，裁剪盒把多余部分裁掉。
- FluxWeaver 内容宽 2058 > 1920（表格右溢 138px），同样被 `canvas-overflow` 记下。

门禁判定（事后对 `final.html` 重测）：

| 页面 | absolute_ratio | coverage | 语义控件 | canvas-overflow | 结论 |
|---|---|---|---|---|---|
| marketplace | 0.118 ✅ | 0.909 ✅ | 6 | 1336 → 2116 ❌ | 仅溢出 |
| FluxWeaver | 0.000 ✅ | 1.000 ✅ | 18 | 1920 → 2058 ❌ | 仅溢出 |

---

## 8. 模型切换参数（本轮只做参数与单测）

`--model` / `--base-url` / `--api-key-env`，默认仍指向 `qwen3-vl-plus`。
Key 只从**环境变量**取（命令行传 Key 会进 shell 历史与进程表），报告里只落
`model / base_url / api_key_env / api_key_present / key_source`，
单测断言明文 Key 不出现在序列化结果里。

---

## 9. 零回归

| 项 | 结果 |
|---|---|
| 七页冻结红线 | **13 / 6 / 10 / 14 / 9 / 3 / 6**（`--out-suffix _gate_hybrid2`，逐位一致） |
| 全量单测 | **1762 passed / 8 skipped / 0 failed**（v1 为 1743，本轮 +19 条 v2 用例） |
| `omni-cv` / `--route dom` 核心 | 未改动（`capture.py` / `providers/dom.py` / `direct_design.py` 零 diff） |

---

## 10. 下一轮 ROI

1. **让折扣章/角标这类绝对定位元素"挂到卡片上"**：outline 里给 card 一个 `badge` 字段，
   或在提示词里要求"相对最近的卡片定位"——现在的 11.8% 全是 hero 和章。
2. **表格右侧 `overflow-x`**：FluxWeaver 2058 > 1920，给 `table{table-layout:fixed}` +
   `text-overflow:ellipsis` 的硬规则。
3. **`Ref→browser` 的块内精度**：卡片高度、间距这类"没有坐标就量不准"的量，
   下一步只能靠 `card_height` 之类的**块级**尺寸提示（仍不是逐条坐标），
   或把附图提到 1:1（marketplace 现在是 0.805 缩略图）。
4. **R2 改"局部重画"**：只重画差异最大的 2~3 个区块，替掉整篇重写。
