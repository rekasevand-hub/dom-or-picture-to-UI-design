# 假图标雷达（`placeholder-icon`）：通用占位图标诊断 + 原图复核 + 单调准入

> 分支 `feat/hybrid-placeholder-radar`（起点 `main` = `v1.4.0-vlm-loop` / `0bed894`）
> 验收：三页 OOD 锁定**同一份 `ea85147` R1 HTML**，同 4 轮闭环配置，Figma `:8765` 真机 + Axure `--generate-twice`。
> 红线：`omni-cv` 7 页 `13/6/10/14/9/3/6` 逐位一致；`--route dom` 核心与 `figma_bridge` 未改；`--loop-rounds 0`（fast）行为不变。

---

## 1. 做了什么

模型画不出图标时会留下两类**确定性痕迹**，这一轮把它们做成可定位、可验收的诊断项：

| 痕迹 | DOM 侧特征 | 实例 |
|---|---|---|
| `empty-box` | 12~48px、近方形（宽高比 0.5~2.0）、无字无图、**四边等宽同色的闭合边框**或非透明实心底色 | Gmail 搜索框圆环、刷新按钮、ERP 侧栏圆环、ERP 顶栏红方块 |
| `glyph` | 去空白后只剩一个几何占位字符（`□ ▢ ■ ▣ ◻ ◼ ◽ ◾ ⬜ ⬛ ○ ● ◯ ▪ ▫`） | `▣`（收件箱）、`▤`（草稿） |

`STRUCTURE_JS` 新增 `placeholder_icons: {count, items[]}`，每条带 `kind` / `text` / `box` / 样式摘要，
按 y→x 排序、同位置去重（IoU>0.85）、上限 60 条。

**明确排除**：`<input type=checkbox|radio>`、`[role=checkbox|radio]`、label 包装层、`<12px` 极小圆点、
`>48px` 大容器、`background-image`/渐变、有可见子元素的"套壳"、以及 **CSS 三角**
（`border-top:12px solid` + `border-left:9px transparent` 这种四边不等宽/不同色的是画好的下拉箭头）。

**伪元素不豁免**：`::after` 画的放大镜手柄、`::before` 画的键盘按键，在 **Figma 导出里会整段消失**，
成品只剩一个空方框——那正是要抓的东西。实测：豁免伪元素的那一版，Gmail 搜索框在 Figma 里仍是空方框（见 §4）。

### 原图复核：两条放行判据

`loop.filter_placeholder_icons(items, ref_img, cur_img)`，命中任一即从告警里剔除：

1. **像素对齐**：`±6px` 平移搜索下最小局部均差 `< 12`（原图与渲染稿画法一致时生效，即需求里的原始判据）。
2. **形态对齐**：`±20px` 邻域内存在"空心方框"——四角有墨、中心空、近方形、整体灰阶（`_is_hollow_frame`）。

为什么必须补第 2 条：Gmail 原图复选框是 **22px 浅灰 1.5px 描边**，v1.4 渲染稿画成 **30px 深灰 3px 描边**，
同坐标像素差恒在 **48~59**，任何阈值都分不开（`12` 放行不了，`55` 会把真图标一起放行）。
只靠第 1 条实测 `ignored=0`——12 个真复选框会被全判成假图标。加上形态判据后 `ignored=13`
（12 个邮件复选框 + 工具栏"全选"复选框），确认数从 18 降到 5。

### 接入闭环

- **焦点包**：确认后的假图标并入高优先级故障区，优先级 **950**（`asset-reuse` 1000 > 它 > `label-overlap` 900），
  相邻候选聚类合并（一行复选框算一块）、仍走 `split_wide_box` 的 1:1 严格切片（单块 ≤760px）、
  并接入既有 **Failed ROI Cooldown**（`deprioritise={"placeholder-icon"}` 会让位一轮）。
- **提示词**：列出坐标/`kind`/文本样本 + "DOM 候选 N、原图剔除真复选框 M"，要求对照 1:1 `REF | NOW`
  换成语义贴合的 inline `<svg>`，并显式写明"原图里本来就是空框的真复选框不要动"。
- **单调准入**：`decide()` 新增与 `asset-reuse` 同构的分支——`after < before` 且 `within30 ≥ -0.30` 即采纳。
  文本零退化（逐条丢字）、`text_coverage` 跌幅 ≤0.005、`text_clip` 增量 ≤8px、`absolute_ratio ≤0.15`、
  语义控件不减——这些硬红线**都排在它前面**，先拦。
- **空输出兜底**：`0 patch + 空 content` 自动重试 1 次（追加"只要 JSON"提示），token 合并记账，
  且**不消耗早停 `patience`**。

### 改动面

| 文件 | 内容 |
|---|---|
| `src/hybrid/core.py` | `STRUCTURE_JS` 新增假图标采集；`structure_gate` 透传 `placeholder_icons`（**只带数据、不记 warning**，保证 fast 档零变化）；`loop_trace.placeholder` |
| `src/hybrid/loop.py` | `local_ref_diff` / `_is_hollow_frame` / `hollow_frame_near` / `filter_placeholder_icons` / `placeholder_stats` / `_cluster_boxes` / `placeholder_rois`；`build_focus_pack` 接入；`build_loop_messages` 提示；`decide()` 新通道；`run_loop` 记账 + 空输出重试 |
| `src/hybrid/cli.py` | 成绩单多打一行 `placeholder-icon a -> b（DOM 候选 n）` |
| `tests/v2/test_hybrid_placeholder_radar.py` | 新增 21 条单测 |

---

## 2. 三页同起点结果（vs `v1.4.0`）

起点：`output/_ood2_{gmail,erp,atomgit}/final.html`（`ea85147` R1 胜出稿，与上一轮同文件）。
配置：`--hybrid-preset fast --loop-rounds 4 --loop-reasoning-effort low --loop-max-tokens 16384 --hybrid-model deepseek-v4.1-flash-economy`。

| 页面 | 指标 | v1.4.0 | **本轮** | Δ |
|---|---|---|---|---|
| **Gmail** | `Ref→browser` | 85.03 → 85.25 | **85.03 → 85.42** | **+0.17** |
| | `browser→Figma` | 90.58 | 90.53 | −0.05 |
| | `Ref→Figma` | 85.68 | **85.76** | **+0.08** |
| | Axure | `0c3e70cb` / 162 | `a7a13209` / 159 | −3 控件 |
| **ERP** | `Ref→browser` | 90.17 → 90.30 | **90.17 → 90.39** | **+0.09** |
| | `browser→Figma` | 96.05 | **96.09** | +0.04 |
| | `Ref→Figma` | 91.02 | **91.14** | **+0.12** |
| | Axure | `5a3d849c` / 204 | `c71d5bba` / 205 | +1 控件 |
| **AtomGit** | `Ref→browser` | 86.50 | **86.52** | +0.02 |
| | `browser→Figma` | 93.16 | **93.27** | +0.11 |
| | `Ref→Figma` | 87.08 | **87.13** | +0.05 |
| | Axure | `ee7f9650` / 217 | `93b6b128` / 211 | −6 控件 |

三页 `--generate-twice` 全部 `identical: true`（`ae5c…` 那轮已作废，见 §4 的探测器修正）。

> 口径说明：`v1.4.0` 只重跑过 Gmail（85.68 / 90.58 / 162）。ERP / AtomGit 的"v1.4.0"列取自
> **同源代码的 v2 闭环记录**（`REPORT_2026-11-22_hybrid_vlm_loop_v2.md`）——v1.4 相比 v2 只加了文案零退化护栏，
> 这两页没有丢字、未触发该护栏，所以两条记录等价。Gmail 用 v1.4 本页数字。

### 假图标账本（原始检出 → 原图放行 → 确认 → 末态）

| 页面 | DOM 候选 | 原图放行（真复选框/真控件） | 确认假图标 | R1 后 | R2 后 | 末态剩余 |
|---|---|---|---|---|---|---|
| **Gmail** | 18 | **13** | 5 | **0** | 0 | **0**（DOM 候选 13，全是复选框） |
| **ERP** | 9 | 0 | 9 | 3 | **0** | **0**（DOM 候选 0） |
| **AtomGit** | 0 | 0 | 0 | 0 | 0 | **0** |

Gmail 的 13 条放行 = 12 个邮件复选框 + 工具栏"全选"复选框，全部靠形态判据救回（像素判据 0 条）。
ERP 9 条全部是真假图标（6 个侧栏空圆环 + 1 个 `▣` 字形 + 顶栏红方块 + 1 个圆环），一条没误放。

---

## 3. 逐轮轨迹

### Gmail（`stop=rounds-exhausted`，采纳 3/4，末态 7 枚 svg，token 125,210）

| 轮 | `within30` | `within15` | Patch | svg | 假图标 | ROI 改善 | 判定 | 耗时 |
|---|---|---|---|---|---|---|---|---|
| R1 | 85.03 | 78.74 | **5/5** | **5** | **5 → 0** | 0（0.00） | **采纳**（假图标 5→0，`within30 +0.00`） | 97s |
| R2 | **85.28** | **78.98** | 4/4 | 7 | 0 → 0 | 1（**+8.80**） | **采纳**（局部 ROI） | 88s |
| R3 | **85.42** | **79.13** | 2/2 | 7 | 0 → 0 | 2（**+6.31**） | **采纳**（局部 ROI） | 275s |
| R4 | — | — | 0/0 | — | — | — | 回滚（`json-invalid`，模型输出截断） | 174s |

R1 一轮清完 5 个：搜索框放大镜、刷新、右上键盘区、`▣` 收件箱、`▣` 侧栏——**全局像素分一分没掉**（+0.00），
这正是"单调减少"通道存在的意义：按"净提升 0.05"判，这一轮会被当噪声回滚。

### ERP（`stop=rounds-exhausted`，采纳 3/4，末态 20 枚 svg，token 66,313）

| 轮 | `within30` | `within15` | Patch | svg | 假图标 | ROI 改善 | 判定 | 耗时 |
|---|---|---|---|---|---|---|---|---|
| R1 | 90.18 | 87.88 | **10/10** | 9 | **9 → 3** | 0（2.35） | **采纳**（假图标 9→3，`+0.01`） | 59s |
| R2 | 90.18 | 87.89 | 4/4 | 12 | **3 → 0** | 0（0.23） | **采纳**（假图标 3→0，`+0.00`） | 31s |
| R3 | 89.11 | 86.81 | 9/9 | 14 | 0 → 0 | 3（3.17） | 回滚（综合分 −1.07） | 168s |
| R4 | **90.39** | **88.36** | 12/12 | 20 | 0 → 0 | 1（**+29.77**） | **采纳**（局部 ROI） | 140s |

两轮清完 9 个，第三轮回到老的"整页压行距"毛病被回滚，R4 摘掉布局补丁拿到 +29.77 的局部改善。

### AtomGit（`stop=rounds-exhausted`，采纳 3/4，末态 28 枚 svg，token 85,279）

| 轮 | `within30` | `within15` | Patch | svg | 假图标 | 判定 | 耗时 |
|---|---|---|---|---|---|---|---|
| R1 | 86.47 | 81.20 | 8/9 | 14 | 0 → 0 | **采纳**（素材复用 17→9） | 137s |
| R2 | 86.48 | 81.27 | 11/11 | 25 | 0 → 0 | **采纳**（`asset-reuse` 归零） | 151s |
| R3 | **86.52** | **81.45** | 5/5 | 28 | 0 → 0 | **采纳**（综合分 +0.10） | 151s |
| R4 | 86.46 | 81.28 | 3/3 | 28 | 0 → 0 | 回滚（综合分 −0.10） | 100s |

候选为 0 → 雷达全程不介入，逐轮判定与 v1.4 同构；最终 `86.52` 对 v2 的 `86.50` 属模型采样噪声。

**空输出重试**这一轮没有真实触发（R4 的 `json-invalid` 属"说了但说错了"，按设计仍计入 patience），
由单测覆盖：`test_run_loop_retries_empty_output_once`（首次空 → 重试命中，token 合并 10+20=30）、
`test_empty_output_does_not_consume_patience`（连续空输出跑满 3 轮，`stop=rounds-exhausted`）。

---

## 4. 肉眼验收（Figma 真机）

图在 `output/_bench/final/`：

| 文件 | 内容 |
|---|---|
| `ph_gmail_before_after.png` | REF / v1.4 / 装雷达后 三联（1:1） |
| `ph_erp_before_after.png` | 同上 |
| `ph_atomgit_before_after.png` | 同上 |
| `ph_{gmail,erp,atomgit}_after_full.png` | After 高清整图 |
| `ph2_gmail_zoom_{mag,tool,right}.png` | Gmail 三处定点三行对照 |
| `ph_erp_zoom_{sidebar,header}.png` | ERP 侧栏 / 顶栏定点对照 |

### ① Gmail

- **搜索框放大镜**：BEFORE 是空方框 → AFTER 是**圆环 + 手柄**，与 REF 同形（`ph2_gmail_zoom_mag.png`）。
- **工具栏刷新**：BEFORE 空方框 → AFTER 是**循环箭头**（`ph2_gmail_zoom_tool.png`）。
- **右上键盘/行数区**：BEFORE 空圆角方框 → AFTER 是**带按键线的键盘**（`ph2_gmail_zoom_right.png`）。
- **12 个邮件复选框**：`class="cb"` 数量 13 → 13（含工具栏全选），一个没动；
  `安全提醒` / `Welcome to Figma for Education` 在 DOM 与渲染里都在（§2 账本 `ignored=13`）。
- 整页（`ph_gmail_after_view.png`）：列表 12 行复选框整齐，顶栏 gear/九宫格/头像齐全，无空白块。

### ② ERP

- **侧栏**：6 个空圆环（公共资源管理、供应商协同、生产订单、生产任务、生产调度、生产调度记录）
  → 银行/文档/箭头/剪贴板等 outline 图标，形态贴 REF（`ph_erp_zoom_sidebar.png`）。
- **顶栏 `FlexWeaver` 红方块** → 2×2 红色方块 logo（`ph_erp_zoom_header.png`），比原来的纯色块接近 REF。
- 侧栏搜索框 `🔍`、日期选择 `📅`、维护 `🔧`、报警 `⚠` 也被模型顺手换成了 svg（提示词的"别拿 emoji 当图标"生效）。

### ③ AtomGit

零退化：候选 0、雷达未介入，`Ref→Figma 87.13`（v1.4 87.08），页面结构、图标、文案与上一轮同构。

### 已知残留（本轮不修，留档）

1. **ERP `生产管理` / `生产计划与调度` 两行的 `📁` emoji 在 Figma 输出里丢了**（浏览器渲染正常）。
   HTML 仍是 `<span class="ico">📁</span>`，属发射端 emoji 兜底问题，与雷达无关；
   这两行本来就有图标、不在本轮 9 个假图标里。副作用是 Figma 成品看着"少两个图标"。
2. Gmail 的 `▾`（CSS 三角）与 `⋯` 未动：前者被"四边不等宽"判据正确排除，后者是文字字形不是占位符。
3. 伪元素豁免那一版（Gmail 首跑 `Ref→Figma 85.89`）虽分数更高，但搜索框在 Figma 里仍是空方框，
   不满足验收口径，已废弃重跑——**分数不是这一轮的验收标准，"假图标是否换真"才是**。

---

## 5. 零回归

| 项目 | 结果 |
|---|---|
| `omni-cv` 7 页冻结红线 | `13 / 6 / 10 / 14 / 9 / 3 / 6` **逐位一致** |
| `--route dom` 核心 / `figma_bridge` | 未改（`git diff --stat` 只有 hybrid 三个文件 + 一个新测试文件） |
| `--loop-rounds 0`（fast 预设） | `structure_gate` 只**多带一个数据字段**、不加 warning；`decide()` 新分支只在 `placeholder_info` 传入时生效；不传即老路径 |
| 全量单测 | **1875 passed / 8 skipped / 0 failed**（203.9s，系统临时 `--basetemp`） |
| 新增单测 | `tests/v2/test_hybrid_placeholder_radar.py` 21 条（DOM 采集/排除、原图放行 vs 检出、聚类与冷却、单调准入 + 四条硬红线反例、空输出重试与 patience） |

单测均用系统临时目录 `--basetemp`（工作区内会被沙箱删除保护拦截）。

---

# v1.5 补丁：两处漏报丢字的真因与两条通用硬护栏

> 上一轮（`aa04f61`）肉眼复核揪出两处**报告漏报**的丢字：AtomGit 顶栏 8 枚胶囊只剩图标、
> Gmail `Google 2` 行的 `安全提醒` 再次消失。两处都不是"文字被 Patch 删了"——HTML 里一个字没少。

## 6.1 真因（查证过程与证据）

### A. AtomGit 8 枚胶囊：`.tab` 比父带高 5px，被 `overflow:hidden` 父级裁掉

| 证据 | 值 |
|---|---|
| `final.html` 里 8 个标签文本 | 全部还在（`OpenHarmony` / `Cangjie` / `HiS` 各 1 份） |
| 浏览器渲染 | 8 个标签**都可见**（`loop_r1_browser.png`） |
| `.tab` 的 `getBoundingClientRect()` | `y=98, h=52` |
| 父带 `.tabs` | `y=103, h=41`（`overflow:hidden`） |
| `12_design.json` 的 container | `div.tab 205×41`，而 text 元素 `y=98, h=52` → 文本框整体在父带上方 5px |

即：R1 的一条 padding 补丁把胶囊行整体上移 5px，父带高度仍是 41px。浏览器 `overflow:visible` 照画，
编译器把父带裁成 41px，文本框被裁到只剩图标。**`text_clip_px` 看不见**——`.tab` 自己既不 nowrap 溢出、
也不 scroll 溢出，溢出发生在**父级**。

### B. Gmail `安全提醒`：`.c3` 撑宽 → 触发编译器的"比例启发式"，`measuredLines` 只含 `<b>` 之后的尾段

| 证据 | BEFORE | AFTER（坏稿） |
|---|---|---|
| `.c3` 宽度 | 230px | **385px**（R2/R3 的补丁） |
| `.c4` 的 `clientWidth` | 1480 | **1325** |
| `<b>` 之后直接文本的行宽 | 1160 | 1160 |
| `direct_design._normalize_measured_text_geometry` 的判据 | `1160 < 1480*0.8=1184` → **True**，丢掉 `measuredLines` | `1160 < 1060` → **False**，**保留 `measuredLines`** |
| 该元素的 `measuredLines` | `[]` | `[{text: "- 您的账号中添加了…"}]`（只有尾段） |
| 发射结果 | 两个 rich run 都画 | 只画 `lines`（尾段），`安全提醒` 消失 |

根因是编译器里一条**比例启发式**（`line_width < width * 0.8` 才认为"量到的行不能代表整段"），
`.c4` 被压窄到 1325 后阈值翻面，于是"只覆盖直接文本"的 `measuredLines` 被当成真相。
`text_clip_px` 同样是 0（`.c4` 的 `scrollWidth == clientWidth`，文字没被挤，只是**测量口径**变了）。

## 6.2 两条硬护栏（+1 条同源隐性通道）

都在 `STRUCTURE_JS` 采集、在 `decide()` 里做硬回滚。全部是**成对比较**（best vs cand），
所以不影响 `--loop-rounds 0` 的 fast 档，也不会拦基线本身。

### 护栏 1：DOM 可见文本多重集（Counter）

- `STRUCTURE_JS.text_fragments`：可见叶子文本片段（去首尾非字母数字，`📁生产管理` 与 `生产管理` 同key），
  上限 4000 条；`<svg>` 内的 `<text>` 不算文案（否则 `Cj`/`his` 会顶掉 `Cangjie`/`HiS`）。
- `loop.text_fragment_delta(best, cand)`：`Counter` 逐条比，**频次掉一份就记一份**，点名 `text / before / after`。
- 已接进 `text_delta(..., best_structure=, cand_structure=)` 的返回体（`fragments` 字段），
  `decide()` 里排在原有的"逐条丢字 / 覆盖率 / 文本截断"之后、所有准入分支之前。

### 护栏 2：单行意外折行 / 纵向裁切 / 单行混合内容丢前缀

`STRUCTURE_JS` 新增 `text_lines`（`{t, n, m}`）与 `clipped_text`（`{text, box, overflow}`）：

| 子判据 | 采集口径 | 拦的是什么 |
|---|---|---|
| `wrapped` | `m=1`（混合内容）的元素行数 `1 → ≥2` | 折行后 `lines` 只覆盖直接文本（v1.4 Gmail 老毛病） |
| `clipped` | `overflow:hidden` 容器 `scrollHeight > clientHeight + 4`，且**数量增加或溢出量增加 >4px** | `.tab` 顶出父带（AtomGit 本轮） |
| `mixed` | 单行混合内容里直接文本行宽 `≥ 0.8 × clientWidth` | `.c4` 被压窄触发比例启发式（Gmail 本轮） |

`m=0`（纯叶子）的 1→2 行**不拦**：叶子自己折行，发射端按自己的行框能全画出来（ERP `生产订单` 实测误伤过一次，已收窄）。

## 6.3 定向复验（同起点 `ea85147` R1 HTML，同 4 轮配置）

### 数据

| 页面 | 指标 | v1.5（丢字版） | **本轮（护栏后）** | Δ |
|---|---|---|---|---|
| **AtomGit** | `Ref→browser` | 86.52 | **86.55** | +0.03 |
| | `browser→Figma` | 93.27 | 93.17 | −0.10 |
| | `Ref→Figma` | 87.13 | 87.12 | −0.01 |
| | Axure | `93b6b128` / 211 | **`20b18727` / 219** | **+8 控件**（8 枚标签回来了） |
| **Gmail** | `Ref→browser` | 85.42 | **85.26** | −0.16 |
| | `browser→Figma` | 90.53 | **90.68** | +0.15 |
| | `Ref→Figma` | 85.76 | 85.68 | −0.08 |
| | Axure | `a7a13209` / 159 | `472cb918` / 161 | +2 控件 |

两页 `--generate-twice` 均 `identical: true`。

Gmail 的 −0.16 是**主动付的代价**：R3 拿到 85.37（+0.11）但触发了 `mixed` 护栏，整轮回滚。
`安全提醒` 值这 0.11。

### 逐轮

- **AtomGit**：R1 采纳（`asset-reuse` 归零，`within30 +0.04`，svg 36）；R2 模型端 `RemoteProtocolError`
  重试耗尽 → `stop=model-error`。护栏本轮**没有触发**，因为 R1 的补丁这次没有挪动胶囊行；
  护栏的拦截能力由 6.1 的脏稿离线回放证明（同一份 `_ph_atomgit/final.html` → `纵向裁切 6px（推荐）` → 回滚）。
- **Gmail**：R1 假图标 5→0 采纳（`-0.01`）；R2 首轮被判回滚 → **摘掉 2 条宽度补丁重试** →
  局部 ROI +8.53、`within30 +0.24` 采纳；R3 被 `mixed` 护栏直接回滚；R4 无净提升回滚。

### 肉眼

| 文件 | 内容 |
|---|---|
| `ph3_atomgit_before_after.png` | REF / 丢字版 / 护栏后（整页三联） |
| `ph3_atomgit_zoom_tabs.png` | 8 枚胶囊 1:1 三行对照 |
| `ph3_gmail_before_after.png` | 同上 |
| `ph3_gmail_zoom_anquan.png` | `Google 2` 行（`安全提醒`） |
| `ph3_gmail_zoom_welcome.png` | `Welcome to Figma for Education` 行 + 复选框列 |
| `ph3_gmail_zoom_bar.png` | 搜索框放大镜 / 刷新 |
| `ph3_{atomgit,gmail}_after_full.png` | After 高清整图 |

- AtomGit：8 枚标签 `推荐 / G-Star / CANN / OpenHarmony / openEuler / Cangjie / openJiuwen / HiS` **全部完好**。
- Gmail：5 个假图标全换真（放大镜 / 刷新 / 右上图标 / `▣`×2）、13 个复选框完好、
  `推广 + 19个新会话` 同行、`安全提醒` 与 `Welcome to Figma for Education` 两条都清晰可见。

### 残留

Gmail 右上那枚图标（ROI #3，box `2372,95,108×98`）换成了**文件夹**，语义上应该是键盘。
1:1 切图里 REF 侧只有一条灰色竖条（R1 稿把这个占位框放在比 REF 键盘右 30px 的位置），
模型没有可参考的形态——**位置偏移是 R1 稿自身的布局误差，不是雷达给错了坐标**。图标本身已是真 svg。

## 6.4 零回归

| 项目 | 结果 |
|---|---|
| `omni-cv` 7 页冻结红线 | `13 / 6 / 10 / 14 / 9 / 3 / 6` **逐位一致** |
| 新增单测 | `tests/v2/test_hybrid_text_guards.py` 17 条（同名副本掉 1 份必拦、单行挤成两行必拦、真多行不误伤、叶子折行不误伤、裁切缩小放行、混合内容前缀风险、`decide()` 四条反例 + 两条不误伤、DOM 采集形状） |
| 全量单测 | **1892 passed / 8 skipped / 0 failed**（203.2s，系统临时 `--basetemp`） |
