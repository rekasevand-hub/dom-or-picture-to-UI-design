# 高精混合路线最小原型（Image → 真值资产包 → qwen3-vl-plus HTML → --route dom → Figma/Axure）

**一句话**：三段式跑通了、可量化、可复现；**但要老实说：这一版没打赢 `omni-cv`**。
两页端到端 `Ref → Figma` 是 94.36 / 89.32，基线是 95.12 / 95.30。赢的地方是
**Axure 原生控件语义**（input/button 直接来自 HTML 语义标签）与**可编辑的结构**，
输的地方是密集数据页的还原精度与"浏览器 → Figma"这一段的二次损失。

分支：`feat/hybrid-vlm-html`（从标签 `v1.1.0-dom-calibrated` 拉出）。
`omni-cv` / `dom` 的核心路径**一行未改**，原型全部是新增文件。

---

## 1. 里程碑封签

| 项 | 值 |
|---|---|
| 合入 | `feat/dom-figma-calibration` → `main`（fast-forward 到 `6818501`） |
| 标签 | **`v1.1.0-dom-calibrated`**（annotated，仅本地，未 push） |
| 新分支 | **`feat/hybrid-vlm-html`**（从标签拉出） |
| 工作区 | 干净（无临时图/日志混入；`output/` `.workbuddy/` 均在 ignore 内） |
| 插件 | `manifest.json` id = `ui-reconstruct-bridge-wb`、`code.js` 带 `BRIDGE_BUILD`，保持可运行 |

---

## 2. 三段式成绩单

### 2.1 marketplace（深色落地页：渐变 / 删除线 / 倾斜章）

| 段 | 指标 | 值 |
|---|---|---|
| 阶段一 真值资产包 | 耗时 / OCR / 区块 / 素材 | **8.0s** / 46 条 / 7 块 / 8 张 |
| Round 1（第 1 次） | within30 / within15 / mean / VLM | 95.16 / 93.54 / 10.706 / **94s** |
| Round 1（第 2 次，采纳） | within30 / within15 / mean / VLM | **95.85 / 92.60 / 9.832 / 97s** |
| Round 2（精修） | within30 / within15 / mean / VLM | 93.80 / 93.63 / 15.612 / 97s → **未采纳（守卫回退 R1）** |
| 浏览器 → Figma 真机 | within30 / within15 / mean | **95.62 / 95.20 / 4.97** |
| **端到端 Ref → Figma** | within30 / within15 / mean | **94.36 / 90.87 / 11.352** |
| omni-cv 基线 | within30 / mean | **95.12 / 6.651**（同一把尺子复算，与封版一致） |
| 全链路耗时 | VLM 288s + 发射 17s + 导出 9s | ≈ **314s**（不含 axure 两次） |

### 2.2 FluxWeaver（高密度后台表单 + 5 行 JSON 表格）

| 段 | 指标 | 值 |
|---|---|---|
| 阶段一 真值资产包 | 耗时 / OCR / 区块 / 素材 | **6.0s** / 81 条 / 10 块 / 6 张 |
| Round 1（采纳） | within30 / within15 / mean / VLM | **90.94 / 89.28 / 11.359 / 184s** |
| 文案覆盖率 | 逐字命中 ocr_texts | **0.925**（81 条里 75 条原样出现） |
| Round 2（精修） | within30 / within15 / mean / VLM | 86.34 / 85.74 / 28.636 / 31s → **未采纳** |
| 浏览器 → Figma 真机 | within30 / within15 / mean | **89.97 / 86.66 / 14.04** |
| **端到端 Ref → Figma** | within30 / within15 / mean | **89.32 / 84.96 / 15.238** |
| omni-cv 基线 | within30 | **95.30**（封版）/ 96.13（盘上那次导出复算） |
| 全链路耗时 | VLM 215s + 发射 + 导出 | ≈ **280s** |

> 结论一眼可见：**视觉型页面（marketplace）已经追平基线（94.36 vs 95.12，差 0.76）；
> 数据型页面（FluxWeaver）差 6 分**。差的不是"画得像不像"，是密集小字号与表格行的
> 定位精度——这正是 CV + OCR 直接把文本框钉在像素上的强项。

---

## 3. 肉眼四联对照

`output/_bench/final/hybrid_{marketplace,fluxweaver}_four_way.png`：
`原图 | 混合 browser.png | 混合 Figma 真机 export.png | omni-cv 基线 export.png`。

肉眼结论：
- marketplace：混合稿的暗色底、双列卡片、渐变、印章、删除线都在位；差异集中在
  小字号字重与卡片内边距，属于"看着几乎一样但像素对不齐"。
- FluxWeaver：混合稿**结构对、比例不对**——侧栏偏窄、表单整体右移、表格行高偏紧；
  基线稿的框线/间距明显更贴。这张图的失分是几何，不是配色。

---

## 4. Axure `.rp`（含原生控件语义）

| 页面 | 页/控件/资源 | self_check | integrity | 逐字节（两次独立运行） | 原生控件 |
|---|---|---|---|---|---|
| marketplace（混合） | 1 / 82 / 8 | ok | ok | **一致** `e444ec5c…` | Button 0 / TextField 0 |
| FluxWeaver（混合） | 1 / 106 / 9 | ok | ok | **一致** | **Button 5 / TextField 10** |
| FluxWeaver（omni-cv 基线） | 1 / 119 / 13 | ok | ok | 封版已验证 `461aad1a…` | Button 5 / TextField 11 |

两点必须说清：
1. **语义提升是真的**：FluxWeaver 混合稿的 15 个原生控件全部来自 HTML 的
   `<input>` / `<button>` / `<textarea>` / `<table>`，不是 CV 猜的；数量与基线几乎一致
   （15 vs 16），但来源是"作者语义"而不是"像素猜测"，可编辑性与可维护性不同。
2. **marketplace 这一轮 0 控件**：模型把搜索框和按钮写成了 `<div>`，语义标签丢了。
   原型现在会记录 `text_coverage`，但**没有**强制"必须含 input/button"——下一步应把
   "语义标签命中率"也做成采纳门槛（同 coverage 一样可测）。

---

## 5. 原型里踩到并修掉的四个坑（都有实测证据）

| 坑 | 症状 | 修法 |
|---|---|---|
| **整页贴图作弊** | FluxWeaver 一轮 `within30 = 99.86`、mean 0.192 —— 素材抽取把整页连通域裁成 `crop_0.png`，模型 `<img>` 铺满全屏 | 素材面积上限 8% + 拒绝"同时 >60% 宽高"的连通域；新增 `text_coverage` 门槛（<60% 不采纳） |
| **画布尺寸不受控** | 生成页 2934×838，评分时被硬缩到 1920×826，均差飙到 25 | `normalise_html` 把 `html/body` 尺寸/overflow 钉进 `</head>` 之后；截图改成按视口裁剪 |
| **深色页写成白底** | marketplace 连续两轮 58 分（整页亮底） | 从原图取中位色算出 `canvas.background`，同样钉进注入样式 |
| **单位漏写** | `left:424`（无 px）→ 整条 CSS 失效、元素全塌到 (0,0)，下游只认出 3 个容器、Axure 只剩 4 个控件 | `repair_css_units()` 给无单位长度补 px（FluxWeaver 一轮修了 22 处，控件数从 4 → 106） |

另外三个**判定**（不是 bug，是模型行为）：
- Round 2 精修**三次全部更差**（93.80 / 86.34 / 76.50），守卫每次都正确回退 R1。
  原因：让它"输出完整 HTML"时它会整篇重写，密集页必崩。下一步应改成"只重画缺陷区块"。
- Round 1 重试（`--attempts 2`）是必要的：同一 prompt 上 marketplace 出现过
  95.69 / 94.12 / 57.82 三种结果，取较好那份比事后解释便宜。
- 文案覆盖率是有效的负向指标：贴图作弊那轮 coverage 也只有 0.06（81 条里命中 5 条）。

---

## 6. 零回归

| 项 | 结果 |
|---|---|
| 七页冻结红线 | **13 / 6 / 10 / 14 / 9 / 3 / 6**（`replay_pagegraph.py --out-suffix _gate_hybrid --fresh`，与封版逐位一致） |
| 全量单测 | **1743 passed / 8 skipped / 0 failed**（封版 1736 + 本轮 7 条原型辅助逻辑单测） |
| `omni-cv` / `dom` 代码 | 未改动（本轮只新增 `scripts/hybrid_html_prototype.py` + 单测） |

---

## 7. 下一步（按 ROI）

1. **Round 2 改成"局部重画"**：只对差异最大的一块重生成 HTML 片段，其余字节不动 ——
   现在的"整篇重写"是负收益的唯一原因。
2. **语义标签命中率进门禁**：`<input>/<button>/<table>` 数量与 `ocr_texts` 里的控件线索
   对齐，否则 marketplace 这种页面会退化成"全 div"。
3. **浏览器 → Figma 那一段的二次损失**（95.62 / 89.97）：混合稿是绝对定位 div 海洋，
   下游 `--route dom` 的帧归组与文字落点假设和手写 HTML 不同。要么让 VLM 少用嵌套、
   要么给 dom 路线加一个"HTML 来源"的 profile（**属于下一里程碑，需先验证不改红线**）。
4. 表格区块单独走一层：用 OCR 行带 + 列簇直接生成 `<table>` 结构，模型只填样式。

---

## 8. 复现

```bash
# 单页全链路（2 轮 + 重试 + 双端）
python scripts/hybrid_html_prototype.py \
  --image samples/base/marketplace.png \
  --out output/hybrid_marketplace --rounds 2 --attempts 2 --emit figma,axure

# 只补发射与打分（复用已产出的 pack/final.html，省掉 VLM 几分钟）
python scripts/hybrid_html_prototype.py --image samples/base/marketplace.png \
  --out output/hybrid_marketplace --emit figma,axure --resume

# 回归
python scripts/replay_pagegraph.py --out-suffix _gate --fresh   # 必须 13/6/10/14/9/3/6
python -m pytest tests/ -q                                      # 必须 0 failed
```
