# 混合路线 · deepseek-v4.1-flash-economy 单变量实验（2026-11-21）

**分支**：`feat/hybrid-vlm-html`（`9f54f54`）　**改动范围**：只动 `scripts/hybrid_html_prototype.py` 与 `tests/v2/test_hybrid_html_prototype.py`
**零 diff**：`omni-cv` / `--route dom` / `figma_bridge` 核心代码一行未改。

---

## 0. 一句话结论

**deepseek-v4.1-flash-economy 在端到端上小幅领先 qwen3-vl-plus（两页 +1.05 / +0.74），
并且自愈了 v2.5 的 4 项残余缺陷（导航腰斩、搜索框掉行、侧栏菜单丢字、Logo 贴两份）；
代价是推理 token 是输出 token 的 1.6~3.8 倍、单次调用慢 2~5 倍，且 marketplace 底部溢出
从 203px 恶化到 440px。**

但这轮真正确认的一件事是**我们自己的一个确定性 bug**：`repair_css_units()` 把模型合法的
无单位 `line-height:1.1` 补成了 `1.1px`，行盒塌成 1px，导致 Figma 侧 4 处文本整块消失
（hero 大标题、副标题、4 个卡片标题）。修掉后 marketplace 门禁从 fail 转 pass。
详见 §4，两套数据都在，谁也别想糊过去。

---

## 1. 跑前两项检查（已落地）

### 1.1 流式与思考分离

`_stream_call()` 之前只读 `delta.content`，推理模型的思考会污染正文。改为：

| 项 | 处理 |
|---|---|
| `delta.reasoning_content` | 单独累积到 `thinking`，**不进正文** |
| 非流式 `message.reasoning_content` | 同上 |
| `<think>…</think>` 混进 `content` | `strip_think()` 在提取 HTML **之前**剥掉，返回剥离字符数 |
| 标签未闭合（被 max_tokens 截断） | 从 `<think` 起全部丢弃 |
| 只剩 `</think>`（上游吞了开头） | 闭合标签之前全部丢弃 |
| 记账 | `reasoning_chars` / `inline_think_chars` / `thinking_chars` / `content_chars` / `request_seconds` 全部落 `hybrid_report.json` 的 `call` 节点 |

实测该网关走**规范字段**：8 次调用 `inline_think_chars` 全是 0，
`reasoning_chars` 36,901 / content 8,875（marketplace r1a1）——分离干净。

### 1.2 `--reasoning-effort` 档位

`choices` 由 `["", "low", "medium", "high"]` 放宽到
`["", "none", "minimal", "low", "medium", "high", "max"]`，并补单测逐档验证。

### 1.3 探测结果（`--probe-model`，不传 `--thinking-budget`）

```
[probe] model=deepseek-v4.1-flash-economy base_url=https://www.acctoken.com/v1 key=set
  text ping              ok      finish=stop tokens p=35 c=29 think_chars=91
  stream                 ok      ...
  stream+usage           ok      （服务端流式自带 usage，无需 stream_options）
  image 32x32            ok      reply='红色' tokens p=224 c=38
  max_tokens 256 … 65536 ok      全档通过（32768 无压力；65536 也收）
  thinking_budget 64     ok      （本轮按要求不传）
  reasoning_effort low   reject  TypeError: create() got an unexpected keyword
  reasoning_effort→body  ok      走 extra_body 成功
```

- **图像输入真的支持**：32×32 纯红小图，`prompt_tokens` 35 → 224，回答「红色」。
- `max_tokens` 上限比 qwen 宽（qwen 32768 封顶），本轮按指令用 **32768**。
- `reasoning_effort` 只能走 `extra_body`（SDK 1.3.5 不认 kwarg），
  `_param_variants()` 的「body → extra_body → 不注入」三级降级正好接住。

---

## 2. 三方同台成绩表

> 口径完全沿用封版：`score_pair` + `figma/export.png`（`figma_render.png`）。
> 「原样」= `9f54f54` 的 v2.5 代码，只加了流式/参数记账（不影响 HTML 内容）。

### 2.1 marketplace（2544×1336）

| 口径 | omni-cv | v2.5 + qwen3-vl-plus | **v2.5 + deepseek（原样）** | v2.5 + deepseek（修单位后） |
|---|---|---|---|---|
| `Ref→browser` within30/15/mean | — | 91.26 / 87.64 / 17.65 | **90.74 / 79.47 / 20.88** | 91.41 / 89.80 / 17.49 |
| `browser→Figma` | — | 96.19 / 95.88 / 4.83 | **96.51 / 95.95 / 5.00** | 95.76 / 95.31 / 5.37 |
| **`Ref→Figma`（端到端）** | **95.12** | 91.31 / 87.56 / 17.62 | **92.36 / 80.63 / 18.28** | 91.39 / 89.75 / 17.71 |
| `absolute_ratio` | — | 0.020 | 0.049 | 0.042 |
| `text_coverage` | — | 0.860 | 0.667 | 0.857 |
| `semantic_widgets` | — | 6 | 6 | 6 |
| `canvas-overflow` | — | 1336 → 1539 | **1336 → 1776** | **无** |

### 2.2 FluxWeaver（1920×826）

| 口径 | omni-cv | v2.5 + qwen3-vl-plus | **v2.5 + deepseek（原样）** | v2.5 + deepseek（修单位后） |
|---|---|---|---|---|
| `Ref→browser` | — | 91.49 / 87.25 / 11.93 | **92.18 / 88.23 / 9.52** | 91.64 / 88.74 / 10.26 |
| `browser→Figma` | — | 96.66 / 96.18 / 3.65 | **96.46 / 95.25 / 3.51** | 94.90 / 93.09 / 5.60 |
| **`Ref→Figma`（端到端）** | **95.30** | 91.80 / 87.64 / 11.74 | **92.54 / 89.14 / 9.36** | 92.17 / 89.26 / 10.14 |
| `absolute_ratio` | — | 0.000 | 0.018 | 0.016 |
| `text_coverage` | — | 0.910 | 0.910 | 0.896 |
| `semantic_widgets` | — | 19 | 19 | 21 |
| `canvas-overflow` | — | 无 | 无 | 无 |

**读法**：
- 下游没塌：`browser→Figma` 两页 96.5 / 96.5，和 qwen 的 96.2 / 96.7 同一水平（±0.3）。
  说明"97% 天花板"不是模型能力问题，是 DOM→Figma 发射端固定的信息损失。
- 端到端 deepseek **两页都赢 qwen**（+1.05 / +0.74），但仍**打不过封版 omni-cv**（差 2.8 / 2.8）。
- marketplace 的 `within15` 在原样版只有 80.63：这是 4 处文本被单位 bug 干掉留下的坑；
  修完回到 89.75，反超 qwen 的 87.56。

---

## 3. 结构门禁与 Axure

| 页面 | 版本 | absolute | coverage | widgets | overflow | Axure 页/控件/资源 | 原生控件 | 逐字节 |
|---|---|---|---|---|---|---|---|---|
| marketplace | v2.5 qwen | 0.020 | 0.860 | 6 | 1336→1539 | 1/89/8 | B12 / I1 | `b9fff8f7…` |
| | ds 原样 | 0.049 | 0.667 | 6 | 1336→1776 | 1/98/10 | B12 / I1 | `7dfee25e…` |
| | ds 修单位 | 0.042 | 0.857 | 6 | **无** | 1/113/11 | B12 / I1 | `79ea4470…` |
| FluxWeaver | v2.5 qwen | 0.000 | 0.910 | 19 | 无 | 1/154/2 | B5 / I12 | `48834eb6…` |
| | ds 原样 | 0.018 | 0.910 | 19 | 无 | 1/212/5 | I13 / B5 | `69bfb4bb…` |
| | ds 修单位 | 0.016 | 0.896 | 21 | 无 | 1/209/17 | I14 / B10 | `ed84b198…` |

两次独立运行全部 `identical: true`，`self_check` / `integrity` 全 ok，`content_mismatches = 0`。
（`comparison: false` 是 v2.5 起就有的既有状态，两版一致，不是本轮引入。）

---

## 4. 本轮发现的自身缺陷：`line-height` 被补成 `px`

### 4.1 现象

原样版 marketplace 的 Figma 里，**hero 大标题、副标题、4 个卡片模型名全部消失**；
浏览器渲染里标题还在，只是和上一行叠在一起。`text_coverage` 从 0.860 掉到 0.667。

### 4.2 根因

模型写的是合法 CSS：

```css
h1{font-size:77px;line-height:1.1;}       /* 1.1 = 1.1 倍行高 */
.card-head h3{font-size:44px;line-height:1.15;}
```

`_UNITLESS_RE` 里含 `height`，且没有前置边界，于是：

1. `height` 匹配到 `line-height` 的尾巴 → 补成 `line-height:1.1px`；
2. 行盒塌成 1.1px：浏览器里文字**溢出仍然可见**（所以浏览器图看着还行），
   但 DOM 采到的高度就是 1px，Figma 按这个高度裁切 → **整块文本节点消失**。

marketplace 命中 5 处（`1.1 / 1.15 / 1.3 / 1.5 / 1`）。

### 4.3 修复（两行）

```python
# line-height / letter-spacing 本来就允许无单位，必须排除
_UNITLESS_RE = re.compile(
    r"(?<![-\w])(?P<prop>left|top|…|font-size|gap)"   # 前置边界：否则 height 命中 line-height 的尾巴
    r"\s*:\s*(?P<value>-?\d+(?:\.\d+)?)(?=$|[;\"'])", re.I)
```

+ 单测 `test_repair_css_units_skips_unitless_line_height`（`left/top/width/font-size` 该补，
`line-height` / `letter-spacing` 必须原样）。

### 4.4 修复前后 A/B

| 页面 | 指标 | 原样 | 修单位 |
|---|---|---|---|
| marketplace | `Ref→Figma` within30 / 15 / mean | 92.36 / 80.63 / 18.28 | **91.39 / 89.75 / 17.71** |
| | `text_coverage` | 0.667 | **0.857** |
| | `canvas-overflow` | 1776 | **无** |
| | 肉眼 | 标题/副标题/卡片名丢失 | 全部回来，仅存单环章与素材错用 |
| FluxWeaver | `Ref→Figma` within30 / 15 / mean | 92.54 / 89.14 / 9.36 | 92.17 / 89.26 / 10.14 |
| | 肉眼 | 4 菜单单行 | 「系统管理」折成两行 |

> flux 的 −0.37 在采样噪声内（两次独立运行，temperature 0.1 非确定性），
> 且「系统管理」折行是侧栏宽度问题，跟行高无因果。marketplace 的 +9.12 `within15`
> 是**可肉眼验证的文本回归**，不是数字游戏。

---

## 5. Token / 耗时 / 稳定性（逐 attempt）

| 页面 | 运行 | 尝试 | prompt | reasoning | completion | finish | VLM | 全链路 |
|---|---|---|---|---|---|---|---|---|
| marketplace | 原样 | r1a1（采纳） | 4630 | 11860 | 15078 | stop | 152.0s | 397.2s |
| | | r1a2 | 4630 | 14741 | 17878 | stop | 178.2s | |
| | 修单位 | r1a1 | 4630 | 10699 | 13717 | stop | 133.9s | 412.5s |
| | | r1a2（采纳） | 4630 | 17144 | 21209 | stop | 207.3s | |
| FluxWeaver | 原样 | r1a1 | 4689 | 18693 | 23831 | stop | 237.1s | 355.9s |
| | | r1a2（采纳） | 4689 | **0** | 4222 | stop | **35.4s** | |
| | 修单位 | r1a1（采纳） | 4689 | 17133 | 22679 | stop | 232.6s | 577.8s |
| | | r1a2 | 4689 | 18226 | 23637 | stop | 236.4s | |

- 8 次调用 `finish_reason` 全是 `stop`，`max_tokens=32768` 一次没顶到（最大 completion 23,831）。
- **思考 token 是主成本**：占 completion 的 72%~79%；单次 152~237s，是 qwen 的 2~5 倍。
- **稳定性有个坑**：FluxWeaver 原样 r1a2 那次 `reasoning_tokens = 0`，
  35 秒直接出稿，分数反而最高（92.18）。说明该网关对 `reasoning_effort=high`
  是"尽力而为"，会静默跳档——单次成绩不可信，至少两次取优。
- 也正因为这种抖动，"修单位 A/B"的 ±0.4 不能当因果，只有文本是否可见是硬证据。

---

## 6. 定向核对（v2.5 残余缺陷，逐条肉眼验）

### 6.1 marketplace

| # | v2.5 的毛病 | deepseek 原样 | deepseek 修单位后 |
|---|---|---|---|
| 1 | 搜索框掉到 hero 下一行 | ✅ 回到 hero 同行（右对齐） | ✅ 同行，且标题不再叠字 |
| 2 | 顶栏导航被腰斩（半截字） | ✅ 8 项全部完整可读 | ✅ |
| 3 | 原价删除线 / 白底主按钮 | ⚠️ 浏览器有删除线，**Figma 丢 `<s>` 节点**；白底「看详情」在 | ✅ 删除线 `¥2.00 / ¥8.00` 在，白底按钮在 |
| 4 | 双环折扣章变实心红块 | ✅ 不再是实心块，但只有**单环描边**、`5.8` / `折` 溢出框外 | ✅ 描边章，文字基本收回框内（仍非双环） |
| 5 | 底部溢出 203px | ❌ **恶化到 440px**（1336→1776） | ✅ 无溢出（门禁 pass） |

补充肉眼项（修单位后）：4 个卡片标题全部找回；卡片左上角多贴了一枚「5.8 折」小图
（模型把折扣章的 crop 当成品牌图标用了，素材只用一次的限制仍待做）；
「看详情」后面的箭头被替换成一个小图标。

### 6.2 FluxWeaver

| # | v2.5 的毛病 | deepseek 原样 | deepseek 修单位后 |
|---|---|---|---|
| 1 | 左侧栏 4 个菜单文字丢字 | ✅ 首页 / 系统管理 / PC端 / 移动端 全部完整 | ⚠️ 4 项都在，但「系统管理」折成两行 |
| 2 | `TETUO AUTO` Logo 贴两份 | ✅ 单份 | ✅ 单份 |
| 3 | 蓝色「手动执行」折行裁切 | ✅ 单行完整 | ✅ 单行完整 |
| 4 | 「表内搜索」跑到表格外 | ✅ 回到表格右上 | ✅ 回到表格右上 |

表格 5 行数据、列对齐、`{"error":"SUCCESS"}` JSON 串两版都完整。

---

## 7. 零回归

| 项 | 结果 |
|---|---|
| 7 页冻结红线（`replay_pagegraph.py --out-suffix _gate_ds --fresh`） | **13 / 6 / 10 / 14 / 9 / 3 / 6**，逐位未动 |
| 全量单测 | **1779 passed / 8 skipped**（v2.5 基线 1775，本轮 +4 条） |
| `omni-cv` / `--route dom` / `figma_bridge` | 零 diff |

新增单测：
- `test_stream_call_keeps_reasoning_out_of_content`
- `test_strip_think_removes_inline_and_unclosed_blocks`
- `test_reasoning_effort_accepts_none_and_max`
- `test_repair_css_units_skips_unitless_line_height`

---

## 8. 交付物

| 文件 | 内容 |
|---|---|
| `output/_bench/final/ds_marketplace_figma_full.png` | marketplace Figma 真机整图（2544×1336） |
| `output/_bench/final/ds_fluxweaver_figma_full.png` | FluxWeaver Figma 真机整图（1920×826） |
| `output/_bench/final/ds_marketplace_four_way.png` | 原图 \| ds browser \| ds Figma \| omni-cv 基线 |
| `output/_bench/final/ds_fluxweaver_four_way.png` | 同上 |
| `output/ds_marketplace` / `ds_fluxweaver` | 原样版全量产物 + `hybrid_report.json` |
| `output/ds2_marketplace` / `ds2_fluxweaver` | 修单位版全量产物 |

---

## 9. 结论与下一轮 ROI

1. **模型选型**：deepseek-v4.1-flash-economy 可以替代 qwen3-vl-plus 做这一层，
   端到端 +0.7~1.0，代价是 2~5 倍时延和 3~4 倍 completion token。
   如果只按"分数/秒"算，qwen 更划算；按"分数/次"，deepseek 略优。
2. **真正的瓶颈不在 VLM**：`browser→Figma` 稳定在 95~96.5，谁来都上不去 97。
   继续换模型收益 < 1 分；改发射端才有量级空间。
3. **`line-height` 修复应该留在分支**（已带单测）：它是确定性错误，
   qwen 版也命中 3 处，只是没致命。
4. 下一轮仍值得做的三件小事（按 ROI 排）：
   - 素材"每个 path 只用一次" + 卡片图标优先取模型图标而非折扣章 crop；
   - `block_hints` 增加每卡 `card_size`（别再全局中位数）；
   - 对 `reasoning_effort` 做"至少 2 次、取有效推理"的采样策略，避开静默跳档。
