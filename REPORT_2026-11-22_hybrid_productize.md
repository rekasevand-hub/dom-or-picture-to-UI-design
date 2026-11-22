# `--route hybrid` 产品化接入与双引擎验收（2026-11-22）

**分支**：`feat/hybrid-vlm-html`
**新增**：`src/hybrid/{core,cli}.py`（模块化）+ `src/main.py --route hybrid`
**零改动**：`omni-cv` / `--route dom` / `figma_bridge` 核心路径一行未动（`12_design.json` 逐字节比对见 §5）。

---

## 0. 一句话结论

`src.main --route hybrid` 已经把整条链路收进正式入口：**两页都能从截图跑到 Figma 真机与 Axure `.rp`，
逐字节一致、无回归**；`fast` 档单页 **2.2~3.4 分钟**（VLM 30~48s/次），`Ref→Figma` **91.4~92.1**。

但**新加的底边裁切门禁抓到了一个系统性老问题**：FluxWeaver 这类高密度页几乎必然超出 826px 画布
（本次 5 组运行里 4 组报 `canvas-overflow`，裁切节点 8~49 个），门禁不再让它"看起来完整"地过关。
这是接入主干前唯一需要产品级决策的点。

---

## 1. 模块化与主入口

| 文件 | 职责 |
|---|---|
| `src/hybrid/core.py` | 确定性感知 / 素材 / 徽章 / 行带 / 提示词 / 模型调用 / 三项门禁 / 双端发射（无 CLI 依赖） |
| `src/hybrid/cli.py` | 双档预设、参数覆盖、`run_hybrid()`、`run_hybrid_from_main()`、薄 CLI `main()` |
| `src/hybrid/__init__.py` | `from src.hybrid import run_hybrid, PRESETS` |
| `scripts/hybrid_html_prototype.py` | **薄入口（34 行）**，原样透出 `core` 的全部符号（含 `_group_card_grids` 这类私有名），历史命令与 62 条单测零改动 |

主入口新增：

```
--route hybrid
--hybrid-preset {fast,quality}     默认 fast
--hybrid-attempts / --hybrid-max-tokens / --hybrid-reasoning-effort / --hybrid-no-thinking
--hybrid-model / --hybrid-base-url / --hybrid-api-key-env   （Key 只从环境变量/.env 读，不落盘）
--generate-twice                   仅 --tool axure 生效
--hybrid-reuse                     复用已有 pack/final.html 只补发射（换 --tool 重发不再调模型）
```

双档定义（`src/hybrid/cli.py: PRESETS`）：

| 预设 | 思考 | max_tokens | attempts | 实测单页 |
|---|---|---|---|---|
| `fast` | 关（`thinking.type=disabled`） | **10000** | **3** | 2.2~3.4 min |
| `quality` | `reasoning_effort=low` | 32768 | 2 | 3.8~8 min |

---

## 2. 三项确定性防护（全部有单测 + 实测证据）

### 2.1 `none` 档失控熔断

- 关思考且未显式给上限时，`max_tokens` 收口 **10000**（`NO_THINKING_MAX_TOKENS`）；
- `_stream_call()` 正文累计超过 **36000 字符**立即掐流，`finish_reason=aborted_runaway`；
- `finish_reason == "length"` 或 `aborted_runaway` → **不调 Playwright、不截图、不评分**，该 attempt 直接判无效。

**实测证据**（本次 FluxWeaver fast / deepseek r1a2）：

```
[warn] finish_reason=length：输出被 max_tokens=10000 截断，本轮判无效（跳过渲染）
[vlm ] r1a2  chars=26470  vlm=72.6s  w30=0.00 ... gate=output-truncated
```

对比上一轮同样失控的那次：**229.2s + 一次完整渲染**；现在 72.6s 就止损，且不会被选为胜出稿。

### 2.2 底边内容裁切

`STRUCTURE_JS` 直接量节点墨迹（`tr` / 控件 / 文本叶子的 `Range.getClientRects()`），
`bottom > canvas.height + 2` 即计入 `canvas-overflow`，**外层 `overflow:hidden` 也挡不住**。

**实测**：

| 产物 | 裁切节点 | 样本 |
|---|---|---|
| fast/qwen FluxWeaver r1a1 | **17** | `tr 3` bottom=839（画布 826） |
| fast/deepseek FluxWeaver r1a1 | **8** | `tr 5` bottom=843 |
| quality/qwen FluxWeaver r1a2 | **49** | `tr #` bottom=851 |
| fast/qwen marketplace 三条 | 0 | 干净 |

这正是上一轮"第 5 行被 826px 腰斩却报 ok"的补丁——现在它会被明确拦下。

### 2.3 侧栏菜单行数像素兜底

`sidebar_rows_pixel()`：侧栏灰度 → 与中位底色差 >45 记墨迹 → 行投影成带 → 只留 8~64px 高的带
→ 相邻间距按 8px 聚类，取最常见间距的那一串（自动排除顶部搜索提示语与分隔线）。

与 OCR 聚类行数取 `max`，但**只允许比 OCR 多 2 行以内**（防图标被当成行）。
`pack.meta.sidebar_rows_pixel` 落盘可复核。

---

## 3. 端到端成绩单（全部经 `src/main.py --route hybrid`）

> 默认模型取自 `.env` 的 `VISION_MODEL`（当前 `qwen3-vl-plus`）；`--hybrid-model` 可覆盖。
> 两组都跑了，因为**模型差异比预设差异大**。

### 3.1 `fast` + 默认模型（qwen3-vl-plus）

| | marketplace | FluxWeaver |
|---|---|---|
| 胜出 attempt | r1a2 | r1a1 |
| `Ref→browser` within30/15/mean | 90.82 / 87.22 / 18.99 | 91.23 / 87.89 / 12.88 |
| `browser→Figma` | 95.14 / 94.80 / 6.57 | **96.18 / 95.45 / 4.23** |
| **`Ref→Figma`** | **91.37** / 87.47 / 18.23 | **91.54** / 88.42 / 12.85 |
| `text_coverage`（新口径） | 0.881 | 0.925 |
| 门禁 | **ok（3/3 全过）** | `canvas-overflow`（3/3，裁切 16~17 节点） |
| Axure 页/控件/资源 | 1 / 86 / 1 | 1 / 117 / 2 |
| Axure 原生控件 | B13 / I1 | I13 / B9 |
| `--generate-twice` | identical `531092e7…` | identical `20ec15cd…` |
| 单次 VLM（3 次） | 42.7 / 29.9 / 43.0s | 48.0 / 52.9 / 39.8s |
| 全链路（含 axure 两次） | 152.2s | 172.0s |
| tokens（3 次合计） | 27,283 | 26,876 |

### 3.2 `fast` + `--hybrid-model deepseek-v4.1-flash-economy`

| | marketplace | FluxWeaver |
|---|---|---|
| 胜出 attempt | r1a3 | r1a1 |
| `Ref→browser` | 91.52 / 84.75 / 19.29 | 91.55 / 87.81 / 10.63 |
| `browser→Figma` | 95.37 / 94.89 / 5.30 | 95.12 / 93.62 / 4.83 |
| **`Ref→Figma`** | **92.11** / 85.14 / 19.01 | **92.02** / 87.65 / 10.81 |
| `text_coverage` | 0.910 | 0.910 |
| 门禁 | `canvas-overflow`（裁切 4，底 1395） | `canvas-overflow` + `nav-missing`（侧栏 4→3） |
| Axure 页/控件/资源 | 1 / 100 / 11 | 1 / 246 / 5 |
| Axure 原生控件 | B12 / I1 | I13 / B6 |
| `--generate-twice` | identical `0f52644f…` | identical `a4c285f4…` |
| 单次 VLM | 23.3 / 32.9 / 33.1s | 33.1 / **72.6s(截断)** / 33.6s |
| 全链路 | 133.2s | 201.0s |
| tokens | 25,239 | 33,016（含被截断的 14,905） |

### 3.3 `quality`（对照，FluxWeaver / qwen）

| 指标 | 值 |
|---|---|
| 胜出 | r1a1 |
| `Ref→browser` | 90.37 / 87.11 / 13.07 |
| `browser→Figma` | **96.62 / 96.30 / 4.23** |
| `Ref→Figma` | 90.74 / 87.42 / 12.85 |
| 门禁 | `canvas-overflow`（裁切 **40**） |
| 单次 VLM | 123.9s / 64.9s |
| 全链路 | 228.2s |

> 结论：**在这个页面上，quality 不是"更好"，只是"更慢"**（90.74 < fast 的 91.54）。
> 真正拉开差距的是模型：deepseek 在同一页、同一档位下 `Ref→Figma` 比 qwen 高 0.5~0.7。

---

## 4. 肉眼核对

**marketplace（fast/deepseek）**：顶栏 8 项完整、hero 标题+搜索框同行、双环折扣章（5.8/8.8 在框内）、
`¥2.00/¥8.00` 灰字删除线、卡片图标是真图标 —— 达到可交付水准；只有第三排卡片被画布底边切掉（门禁已报）。

**FluxWeaver（fast/deepseek）**：侧栏 4 项齐全单行（含 `PC端`）、`手动执行` 按钮单行无重叠、
`表内搜索` 在表格右上、表格 5 行完整 —— 但**第 5 行压在 826px 底线上**（`tr 5 bottom=843`），门禁报 `canvas-overflow`。

**FluxWeaver（fast/qwen）**：结构更差——`d` 占位菜单、表单标签与输入框叠字、按钮文字竖排；
`browser→Figma` 虽 96.18，但肉眼不可交付。

---

## 5. 零回归

| 项 | 结果 |
|---|---|
| `omni-cv` 7 页冻结红线（`--out-suffix _gate_ds5 --fresh`） | **13 / 6 / 10 / 14 / 9 / 3 / 6**，逐位一致 |
| `--route dom` 基准 | 同一份 `final.html` 重发，`12_design.json` **逐字节一致**（`ae374edb…`） |
| 全量单测（系统临时目录 `--basetemp`） | **1794 passed / 8 skipped / 0 failed** |
| 新增单测 | 熔断早停、截断跳过渲染、底边裁切门禁、侧栏像素行数、双档预设、主入口接线（6 条） |

---

## 6. 已知限制（合入 main 前需要决策）

1. **高密度页系统性超框**：FluxWeaver 5 组里 4 组超框。根因是模型按视觉间距写、不按画布压缩。
   建议下一轮加一条确定性收敛：`canvas-overflow` 时用 `--rounds 2` 打"只改间距/行高"的补丁重试，
   或在提示词里给"内容高度预算 = 画布高 - 上下留白"。
2. **装饰件在 dom 发射端的错位**：fast/qwen marketplace 的折扣章在浏览器里正常，
   Figma 里边框与文字分离（flex 居中 + rotate + `<br>` 的组合）。`--route dom` 冻结，只能靠提示词规避。
3. **模型选择比预设更关键**：建议把 `.env` 的 `VISION_MODEL` 或部署参数显式设为
   `deepseek-v4.1-flash-economy`，否则默认走 qwen 时 FluxWeaver 质量明显下降。

---

## 7. 交付物

| 文件 | 内容 |
|---|---|
| `output/_bench/final/v12_prod_fast_marketplace_figma_full.png` | 正式入口 fast/deepseek marketplace 整图（2544×1336） |
| `output/_bench/final/v12_prod_fast_fluxweaver_figma_full.png` | 正式入口 fast/deepseek FluxWeaver 整图（1920×826） |
| `output/_prod_ds_fast_marketplace` / `_prod_ds_fast_fluxweaver` | 全量产物（pack / 3 次 attempt / figma / ax1,ax2 / `hybrid_report.json`） |
| `output/_prod_fast_marketplace` / `_prod_fast_fluxweaver` | 默认模型（qwen）对照产物 |
| `output/_prod_q_fluxweaver` | quality 档对照 |

---

## 8. 验收中发现并修掉的一个缺陷：导出会误删上一页画板

**现象**：先发 marketplace、再发 FluxWeaver，Figma 里 marketplace 的画板消失。

**根因**（不是 hybrid，也不在 `--route dom`）：
`scripts/figma_replay.py` 在画之前会按**名字前缀**清旧画板（"一次只留一块，避免叠图"）：

```python
adapter._send("remove_nodes_by_name", {"name": args.screen_name, "prefix": True})
# 插件侧：figma.currentPage.children.filter(n => n.name.indexOf(name) === 0).forEach(n => n.remove())
```

hybrid 的 `export_figma()` 没传 `--screen-name`，两页都用了默认前缀 `Screen`，
于是导出 FluxWeaver 时把 marketplace 那块 `Screen 2544×1336 …` 一起清了。

**修复**：`_screen_name(image_path) -> "Hybrid <图名>"`，`export_figma(..., screen_name=...)`
只对这一页的前缀做清理。稳定命名（不带时间戳）：同页重跑替换自己，不同页共存。

**验证**（当前 Figma 页面实际节点）：

```
433:2993 | FRAME | Hybrid marketplace | 2544 x 1336
434:3454 | FRAME | Hybrid fluxweaver | 1920 x 826
```

两页同时存在；遗留的 `433:2532/2855/3131` 三块 `Screen …` 是修复前的旧板，可手工删掉。
