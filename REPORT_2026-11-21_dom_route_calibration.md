# DOM → Figma/Axure 系统体检与确定性加固（2026-11-21）

**一句话**：`--route dom` 在两份新建基准页上从 **93.41 / 98.87**（within30）推到
**97.55 / 99.17**，删除线、渐变底、倾斜印章三类"从来没还原过"的视觉全部落地；
`omni-cv` 七页冻结红线 **13/6/10/14/9/3/6** 未动，全量单测 **1736 passed / 8 skipped**。

---

## 0. 环境与口径（先声明，避免数字被误读）

| 项 | 本轮实测 | 说明 |
|---|---|---|
| Figma Bridge（`:8765`） | **未在线** | Figma 进程在，但插件没有 Run，`--tool figma` 无法发射 |
| 像素口径 | `render.png`（SVG 光栅） | 与 `figma/export.png` 同一把尺子：三通道 `max` 差 >30 / >15 判不中 |
| Axure | **已跑通** | `.rp` + `axure_evidence.json`，两次独立运行逐字节一致 |
| 解释器 | `C:/Users/lzq/.conda/envs/omni/python.exe` | Python 3.12 / OpenCV 4.10.0 |

Figma 端的**几何回读校准**因此只做到"引擎 + CLI + 单测"这一层（见 §3.1）：校准逻辑
全部离线可测，接线点在 `scripts/figma_replay.py --calibrate`，等插件上线即可跑真机。
**没有**为了凑一张 Figma 截图去改默认行为——那是拿未验证的代码当已验证。

---

## 1. 基准页（新增，入仓）

| 文件 | 覆盖 |
|---|---|
| `samples/dom_bench/dom_bench_marketplace.html` | 深色底、红色高亮导航、胶囊搜索框、双列渐变/描边卡片、`line-through` 原价、`rotate(-12deg)` 双边框折扣章、内联 SVG 插画、胶囊标签、绝对定位角标、单行标题 + `line-clamp-2` 简介 |
| `samples/dom_bench/dom_bench_erp.html` | 深色侧栏 + 选中态、面包屑顶栏、三列表单（`input` / `textarea`）、紧凑按钮、多列表格（表头 / 短数字 / 长 JSON）、多层 Tailwind 嵌套 |
| `samples/dom_bench/bench.css` | Tailwind 子集（离线）。**不用 CDN**：基准页必须逐字节可复现，CDN 一抖动 Before/After 就不可比 |

配套打分器：`scripts/dom_bench_score.py`（真值 = `00_screenshot.png`，被测 = `--rendered`，
另算 DOM 真值 vs 设计稿/回读的逐节点 `|dx|,|dy|,|dw|,|dh|`、意外折行、丢字、删除线覆盖）。

---

## 2. Before / After（同一把尺子）

| 页面 | 指标 | Before | After | Δ |
|---|---|---|---|---|
| marketplace | within30 | 93.41 | **97.55** | **+4.14** |
| marketplace | within15 | 90.01 | **96.93** | **+6.92** |
| marketplace | mean | 4.857 | **1.551** | **−3.31** |
| marketplace | 意外折行 | 0 | 0 | — |
| marketplace | 删除线透传 | 0 / 2 | **2 / 2** | +2 |
| marketplace | 图层数 | 105 | 103 | −2（印章子树 → 1 张位图） |
| erp | within30 | 98.87 | **99.17** | +0.30 |
| erp | within15 | 96.89 | **97.19** | +0.30 |
| erp | mean | 1.966 | **1.596** | −0.37 |
| erp | 意外折行 | 0 | 0 | — |

逐步归因（marketplace within30）：

| 轮次 | 改动 | within30 | mean |
|---|---|---|---|
| before | — | 93.41 | 4.857 |
| a1 | 文本不再被本地估宽二次截断 + 删除线 + 单行判定不看 `clip` | 93.68 | 4.519 |
| a2/a3 | 渐变底不再是"取首停靠点当纯色" | 95.81 | 3.090 |
| a4 | 渐变方向按 CSS 角度算（原先一律竖直） | **97.42** | 1.767 |
| a6 | 倾斜印章走 2× 透明截图逃生舱 | **97.55** | 1.549 |

> `within15` 的跳变（90.01 → 96.93）几乎全部来自渐变方向：方向错的时候整块缩略图
> 都是"同一色系但明暗相反"，落在 15~30 的灰区里；方向一对，误差直接掉到 15 以下。

---

## 3. 四项改动

### 3.1 数字标尺回读校准（确定性、零 Token）

新增 `src/app/services/rendering/dom_readback_calibration.py`：

- 真值 = `00_dom.json` 的 `getBoundingClientRect()`；被测 = Figma 回读树 `absolute − 画板原点`；
  按**图层名逐个配对**（同名节点按顺序消耗，不按位置硬套）；
- 三条规则：`coordinate-drift`（|dx|/|dy| > 1px）、`container-collapse`（回读比真值窄/矮 > 4px）、
  `unexpected-wrap`（DOM 单行、回读高度 ≥ 1.6×行高 → 标 `singleLine` + 放宽到 DOM 盒宽）；
- 三条闸门：位移上限 24px（超限只记账不动手）、配对不上绝不硬套、**幂等**（同一份计划套第二次返回 0）。

CLI：`scripts/dom_readback_calibrate.py --run <dir> [--apply]`，落
`readback_calibration.json` / `12_design_calibrated.json`。

**实测暴露的一个反直觉事实**：DOM 路线的设计稿几何本来就等于 DOM 真值（编译器从 DOM
抄的），所以"坐标漂移/容器塌缩"多数时候**不在设计稿这一侧**——回读偏了，改设计稿没有
意义。校准器因此把这类节点如实记成 `already-correct` 而不是假装修好了；真正能改的是
`unexpected-wrap`（补 `singleLine`），以及设计稿自己写错的坐标（编译器 bug，单测
`test_coordinate_drift_restores_design_when_design_itself_is_wrong` 覆盖）。

单测：`tests/v2/test_dom_readback_calibration.py`（7 条，含幂等与超限跳过）。

### 3.2 排版真值：不再用估宽改写浏览器排好的行

| 位置 | 改法 | 为什么 |
|---|---|---|
| `text_wrap.fit_measured_lines` | 只做**行数钳制**，删掉"逐行按估算字宽再截一次 + 补省略号" | 行是浏览器在自己的字体与盒宽里排出来的；估算只要偏宽一点（`ellipsize` 还预留两个字宽），一行明明放得下的字就被砍掉末尾。ERP 基准页上一版渲染里"基础信息"只剩"基…"、"物料编码 *" 只剩"物料编码 *…" |
| `adapter_base._single_line_text` | 单行判定只认 `textEmLines == 1`，不再被 `clip` / `clipToBounds` / 祖先容量否决 | 那些字段说明"外层会不会裁"，跟"这行字要不要折"无关。把它们当否决条件，等于让每个住在 `overflow:hidden` 卡片里的标题都退化成固定宽 + 自动高——正是跨端意外折行的入口 |
| `capture.DOM_JS` | 新增 `textDecoration`（`underline` / `line-through`）、`bgPaint`（纯渐变 paint）、`escape` 候选标记 | 删除线与渐变原先**根本没有采**（`styleSnapshot` 里有，但没进节点字段），下游无从透传 |
| `style_utils.build_style` | 新增 `textDecoration`、`bgPaint` → `gradient`（结构化：`type/cssAngle/angle/stops/detailedStops`） | 两端各拿各的口径：SVG 按 `cssAngle` 算方向向量，Figma 读 `angle` 与停靠点 |
| `svg_adapter` | `<linearGradient gradientUnits="userSpaceOnUse">`，方向按 CSS `(sinθ, −cosθ)`、长度 `|w·sinθ| + |h·cosθ|` | 用 `objectBoundingBox` 会把非正方形盒子拉斜；竖版缩略图（542×132）尤其明显 |
| `figma_bridge/code.js` | `applyTextDecoration()` → `textDecoration = STRIKETHROUGH / UNDERLINE` | Figma 的 `textDecoration` 是单值枚举，两头都有时取删除线（它承载语义） |

`outline`（双边框折扣章的描边外圈）**没有**做原生透传：它落在 §3.3 的逃生舱里。

### 3.3 超纲 CSS 原子的 2× 透明截图逃生舱

- 采集端（`capture_escape_rasters`）：候选 = 非零 `rotate/skew` 的矩阵、`clip-path` /
  `backdrop-filter` / `filter` / `mask`；**只留最外层**候选、跳过交互控件、跳过 >1200px 的大区块；
  带文字的小原子（≤120×120，如印章）放行——它们的字是装饰的一部分。
- 透明度用 `visibility` 蒙版实现（`html.__wb_esc * { visibility:hidden }` + 子树 `visible`），
  **不是** `omit_background`：后者只清画布底色，节点祖先的渐变/页面底会照旧被截进来，
  贴回去就是一块实心方块。
- 走 CDP `Page.captureScreenshot` + `clip` + `scale: 2`，落 `escapes/esc_<domIndex>.png`。
- 设计稿阶段 `structure/escape_raster.backfill_escape_rasters` 把 PNG 读成 `imageBase64`，
  标 `rasterizedFrom` / `rasterizedScale`，并清掉该图元的 `clip`（位图已含整棵子树）。
- 记账：`13_degradations.json` 出现 `css-effect-rasterized → transparent-2x-raster`，
  Figma / Axure 两端能力表都标 `false`（原生重建不了，如实记）。

实测：marketplace 两枚印章被识别（`css-transform`），文本元素 31 → 29，图层 105 → 103，
within30 97.42 → 97.55；Axure `.rp` 里 9 个资源（7 张图标裁片 + 2 张印章位图）。

### 3.4 胶水层与绝对定位：查过，**没改**

- **胶水层折叠**：上游已经有这道闸（`direct_design` 的 `skipped_transparent_containers`，
  marketplace 实测 6 个）。本轮尝试再加一道"无绘制无布局容器"过滤，实测 `folded = 0`
  ——剩下的容器要么有 `layout`（是 Auto Layout 候选），要么已被上游折掉。空转代码不留，
  已回退；结论写在这里，避免下一轮重复劳动。
- **absolute 挂帧**：Figma 桥接在 `set_autolayout` 里把**所有**子节点钉成
  `layoutPositioning = ABSOLUTE` 并复位快照坐标，所以"挂根帧"与"挂包含块父帧"在几何上
  完全等价（像素无差）。要把角标改成挂到 `div.relative` 下，需要动 `layout_plan` 的帧选择
  启发式——那会动七页红线，收益只是图层面板更好看。**判断：不改，记录在案。**

---

## 4. Axure 双端验证（同一份 marketplace 设计稿）

| 项 | 结果 |
|---|---|
| 产物 | 1 页 / 106 控件 / 9 资源，`prototype.rp` 103,326 B |
| `self_check` | **ok**（members 8/8，stores 7/7） |
| `integrity` | **ok** |
| `evidence.py` 回读 | ok（`axure_evidence.json` 落盘） |
| 逐字节确定性 | **两次独立运行 sha256 完全一致**：`91c022abf251694e…` |
| IR 闸门 | `13_degradations.json` `status=pass`，6 类降级：`auto-layout 25 / clip 21 / gradient 8 / text-decoration 9 / letter-spacing 2 / css-effect-rasterized 2` |
| `comparison` | `ok=false`，`content_mismatches=0`，差异全是 ±1px 的控件高取整（Axure 文字面板高度取整），属 RP8 固有；omni-cv 封版同样口径 |

> `scripts/axure_dom_output.py --design … --ir …` 这条**跨文件**路径在 DOM 路线上会报
> `image payload hash mismatch`：IR 里的 `payload_sha256` 取自采集期的 asset record，
> 而 DOM 路线的显示像素是"从截图裁一块"，两者本来就不是同一份字节。这条路径原本只为
> image 路线设计，DOM 路线请用 `src/main.py --route dom --tool axure`（本轮走的就是它）。

---

## 5. 零回归

| 项 | 结果 |
|---|---|
| `replay_pagegraph.py --out-suffix _gate_domcal --fresh` | **13 / 6 / 10 / 14 / 9 / 3 / 6**（与封版逐位一致） |
| `pytest tests/ -q` | **1736 passed / 8 skipped / 0 failed**（封版 1729 + 本轮新增 7 条校准单测） |

改到的共享文件（`text_wrap` / `adapter_base` / `svg_adapter` / `output_ir` / `direct_design`）
都只在 DOM 路线的新字段上开口，`omni-cv` 不产这些字段（`textEmLines` / `measuredLines` /
`bgPaint` / `rasterizedFrom` 均为 DOM 专有），因此行为逐位不变——上面两条回归就是证据。

---

## 6. 已知遗留

1. **Figma 渐变角度口径未在线验证**：`_parse_gradient` 的 `angle` 沿用"CSS 度数"这个历史
   约定（未在本轮改成 Figma 口径）。SVG 端已用 `cssAngle` 精确对齐；Figma 端一旦在线跑，
   先用一页渐变卡片确认方向，再决定是否在 `gradientTransformForAngle` 里做 −90° 换算。
2. **回读校准未跑真机**：引擎/CLI/单测就绪，`figma_replay.py --calibrate` 接线待插件上线。
3. **QA 四桶巡检只跑了 `--no-vlm` 冒烟**（`VISION_API_KEY` 未配置）：overlay 与报告结构
   已落盘，四桶归因为 0。要真归因需配 key 后重跑：
   `python scripts/vlm_qa_inspect.py --ref … --rendered … --design … --out …`。
4. **`circle` 元素类型**：印章已走位图，页面里若出现"纯 CSS 圆形"（`border-radius: 50%` 的
   `div`），目前仍按圆角矩形画（`rx = 9999px` 在两端都能得到圆，SVG 实测无差）。

---

## 7. 复现命令

```bash
# Before/After 两页（--tool svg 是离线口径，Figma 未在线时代替 figma/export.png）
python -m src.main --url file:///.../samples/dom_bench/dom_bench_marketplace.html \
  --route dom --tool svg --output-dir output/bench_market
python scripts/dom_bench_score.py --run output/bench_market --out output/_bench/market.json

# 回归
python scripts/replay_pagegraph.py --out-suffix _gate --fresh     # 必须 13/6/10/14/9/3/6
python -m pytest tests/ -q                                       # 必须 0 failed

# Axure 双端 + 逐字节
python -m src.main --url file:///.../dom_bench_marketplace.html \
  --route dom --tool axure --output-dir output/ax_bench_market
#   再跑一次到另一个目录，比 prototype.rp 的 sha256

# 回读校准（Figma 插件上线后）
python scripts/figma_replay.py --out output/run_x --design 12_design.json --calibrate
python scripts/dom_readback_calibrate.py --run output/run_x --apply
```

---

# 追加：Figma 真机补考（同日 15:10，插件已 Run）

## A. 真机 vs 本地 SVG（同一份设计稿、同一把尺子）

| 页面 | 口径 | within30 | within15 | mean |
|---|---|---|---|---|
| marketplace | SVG 光栅 | 98.23 | 97.63 | 1.215 |
| marketplace | **Figma 真机** | **97.04** | **96.44** | **2.456** |
| erp | SVG 光栅 | 99.28 | 97.31 | 1.443 |
| erp | **Figma 真机** | **97.59** | **96.86** | **2.529** |

真机比 SVG 低 1.2~1.7 分，差在字体面（Figma 拿到的不是 Segoe UI Semibold）与
抗锯齿，不是几何——回读几何与设计稿逐节点一致（见 §B）。

回读几何偏差（DOM 真值 vs Figma 回读，按"类型 + 最近几何"配对）：

| 页面 | 配对 | mean \|dx\| | mean \|dy\| | max \|dx\| | max \|dy\| | 意外折行 |
|---|---|---|---|---|---|---|
| marketplace | 95 | 2.44 | 1.87 | 37 | 68 | 0 |
| erp | 170 | 8.77 | 6.58 | 223 | 69 | 0 |

> ERP 的 max 偏大是**同名节点**的残差：表格里成排的 `td` / `div` 图层名完全相同，
> 按名字配对时偶尔会取到相邻行的同名节点。均值（对重复行不敏感）才是可用信号。

## B. `--calibrate` A/B：三轮修正后归零，**默认关**

| 轮次 | 配对方式 | 改动 | 真机 within30 | 结论 |
|---|---|---|---|---|
| cal1 | 名字先到先得 | 18 | **88.55**（−8.5） | 负收益：控件被配到自己的文字节点，dx=padding、dw=−2×padding |
| cal2 | 名字 + 类型 | 18 | 88.55 | 仍负：文本元素与 Figma 字形盒本来就是两个口径 |
| cal3 | 文本只判折行 | 4 | 88.53 | 仍负：发丝线（1px 分隔线）被配到同名容器，1px 线被拉成 69px 面板 |
| cal4 | 以**设计稿**为漂移基准 + 发丝线护栏 | **0** | **97.04**（= 不校准） | 无操作 |

结论与决策：
1. **DOM→Figma 的发射端是忠实的**：回读与设计稿逐节点一致（design≈readback），
   所以"回读校准"在这条链路上没有可修的东西——真正会漂的是 SVG 光栅那一侧。
2. 校准器保留（引擎 + CLI + `figma_replay --calibrate` + 7 条单测），**`dom` 路由默认关**。
   理由：零收益、多一次重画（~40s），且历史上三种朴素配对都会把已经正确的东西推歪。
3. 记进报告的三条"别踩"：① 同名节点必须按类型 + 最近几何配对；② 文本元素与 Figma
   字形盒不是同一口径（按钮文字居中，元素盒含 padding）；③ 漂移基准是**设计稿**，
   不是 DOM 真值——设计稿允许故意偏离（逃生舱外扩 4px）。

## C. 真机暴露并修掉的三个坑（都已落地）

| 坑 | 现象 | 修法 |
|---|---|---|
| Figma 渐变角度 | 卡片/缩略图渐变整体转 90° | 真机标定 `rendered = (90 − angle) mod 360` → 传 `90 − cssAngle`；marketplace 真机 within30 从 **92.65 → 97.06** |
| 逃生舱 PNG 没有 alpha | 倾斜印章在 Figma 里是一块黑方框 | `html/body` 背景要显式 `transparent`（body 背景会**传播到画布**，visibility 拦不住），再叠 CDP `setDefaultBackgroundColorOverride`；同时 clip 外扩 4px 收 `outline`，否则折扣章只剩中间的字 |
| 单行文本被派发 `lines` | 胶囊 "Figma" 在 Figma 里断成 "Figm/a" | 插件里 `lines` 分支会覆盖 `singleLine`（强制 NONE + 固定宽）。单行文本不再下发 `lines`，交给 `WIDTH_AND_HEIGHT` |

## D. `text-decoration: line-through` 已上真机（闭环）

第一次真机导出里 "¥ 499" **没有删除线**，原因是加载的插件不是本 worktree 的 bundle：

- 本 worktree `figma_bridge/code.js` 含 `applyTextDecoration` 与
  `summary.textDecoration/textAutoResize`；
- 插件回报的 `get_node_tree` **没有**这两个字段 → 跑的是 `D:/LLM-Data/.../figma_bridge/code.js`
  （11-17 那份，`grep applyTextDecoration` = 0）；
- 根因：**Figma 的 dev 插件按 manifest `id` 注册，同 id 重新 Import 不会替换已登记路径**。

处理与验证：
1. 本 worktree manifest 换 id → `ui-reconstruct-bridge-wb`（名字 "UI Reconstruct Bridge (wb)"），
   与旧条目并存；
2. `get_node_tree` 响应加 `bridgeBuild` 标记，判断"加载了哪份 bundle"不再靠猜；
3. 重新 Import + Run 后：`bridgeBuild = 2026-11-21-dom-calibration`，
   探针节点回读 `textDecoration = STRIKETHROUGH`、`textAutoResize = WIDTH_AND_HEIGHT`；
4. 真机导出放大核对："¥ 499" 已有删除线，页脚/导航的 `underline` 同时生效。

指标几乎不动（2 个小节点，±0.02）——但这说明**整条装饰线链路在 Figma 端是通的**，
不再是"只有 SVG 能画"。

## E. QA 巡检与 Axure 双页

- `vlm_qa_inspect.py --no-vlm` 两页真机导出各跑一次：报告 + `qa_overlay.png` 落盘，
  四桶计数全 0（**没有 VISION_API_KEY**，`--no-vlm` 只验通路与 overlay，不做归因）。
- Axure 两页各跑两次独立进程：

| 页面 | 页/控件/资源 | self_check | integrity | 逐字节 | comparison |
|---|---|---|---|---|---|
| marketplace | 1 / 106 / 9 | ok | ok | `bc210bcf…` 两次一致 | ok=false（content_mismatches=0，±1px 高取整） |
| erp | 1 / 176 / 7 | ok | ok | `096a6f80…` 两次一致 | ok=false（同上） |

降级账本：marketplace 6 类（auto-layout 25 / clip 21 / gradient 8 / text-decoration 9 /
letter-spacing 2 / css-effect-rasterized 2），erp 3 类（auto-layout 37 / clip 48 /
letter-spacing 12）。

## F. 复核

| 项 | 结果 |
|---|---|
| 七页冻结红线 | **13 / 6 / 10 / 14 / 9 / 3 / 6**（未动） |
| 全量单测 | **1736 passed / 8 skipped / 0 failed** |
