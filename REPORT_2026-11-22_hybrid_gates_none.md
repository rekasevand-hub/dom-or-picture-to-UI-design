# 确定性门禁补齐 + `none` 档提速验证（2026-11-22）

**分支**：`feat/hybrid-vlm-html`
**改动范围**：`scripts/hybrid_html_prototype.py` + `tests/v2/test_hybrid_html_prototype.py`
**零 diff**：`omni-cv` / `--route dom` / `figma_bridge` 一行未改。

---

## 0. 一句话结论

三项确定性门禁都**在真实旧产物上验证过**：能拦下 `PC端` 丢失与"文字压按钮"，
且对已通过稿零误报。覆盖率口径修正后，marketplace 的历史分数从 0.690 回到 **0.881**——
之前那个"掉 17 个点"大半是 `¥/￥` 与空格的格式噪声，不是模型漏字。

`none` 档（关思考）把单次 VLM 从 **154~216s 压到 24~36s**（快 5~8 倍），
但端到端掉 **1.0~1.9 分**，并且出现了 1 次 **32k token 的失控生成**（被 `max_tokens` 截断）。
结论：`none` 适合"快速草稿/预览"，`low` 仍是出稿默认；两者可以用同一套门禁做兜底。

---

## 1. 三项门禁 + 一句徽章提示

### 1.1 覆盖率去格式噪声

`text_coverage()` 匹配前对两边做同一套归一化：`NFKC`（`￥→¥`、全角数字/字母→半角）
+ 去全部空白 + 标点映射（`，。、；：（）【】「」""''——－／`）。

**重算历史产物**（同一份 HTML，只换口径）：

| 运行 | 旧口径 | **新口径** |
|---|---|---|
| v2.5 / qwen marketplace | 0.857 | **0.929** |
| ds 修单位 marketplace | 0.857 | 0.857 |
| ds low marketplace | 0.690 | **0.881** |
| ds low FluxWeaver | 0.896 | **0.910** |
| ds none marketplace | 0.929 | 0.929 |

> 也就是说上一轮"low 覆盖率掉到 0.690"里有 **0.19 是口径问题**，真实漏字只有 ~7%。
> 门禁阈值仍是 0.60，但现在的数能当验收指标用了。

### 1.2 导航完整性 `nav-missing`

两个来源：

1. **文案清单**：`content_outline` 里 `role in {header, sidebar}` 的短文案（`｜` 拆开、2~8 字、
   纯拉丁 >6 字视为品牌字标丢弃）→ 在 DOM `innerText` 里逐条核。
2. **侧栏行数**：OCR 框按 x 左沿聚类，取成员最多的那组行数作为"应该有几个月菜单"，
   与 DOM 侧栏内可见文本数比较。**这条是为了接住 OCR 自己读错的情况**——
   FluxWeaver 的 `PC端` 在 `ocr_truth.json` 里就是 `d`（x=49, y=274），文案清单里根本没有它。

**在旧产物上的实测**（不改 HTML，只跑新门禁）：

| 产物 | 文案缺失 | 侧栏行数 | 判定 |
|---|---|---|---|
| ds low FluxWeaver（丢 `PC端`） | 无 | **expected 4 / actual 3** | ❌ `nav-missing` |
| ds high FluxWeaver（4 项齐全） | 无 | 4 / 5 | ✅ 通过 |
| ds low marketplace | 无 | 无侧栏 | ✅ 通过 |

### 1.3 文本-控件碰撞 `label-overlap`

`STRUCTURE_JS` 里新增：取"最内层文本容器"，用 `Range.getClientRects()` 量**文字墨迹**
（`getBoundingClientRect` 在 `white-space:nowrap;overflow:visible` 下只有 66px，
文字实际已经压到隔壁按钮上），与 `button/input/textarea/select` 的矩形求交。

- 跳过"控件嵌在文字容器里"（`<label><input>文案</label>`）的**该控件**，不跳过整段文字；
- 跳过完全包含（`ratio ≥ 0.95`，如搜索框里的 `/` 快捷键）；
- `inter ≥ 400 且 0.15 ≤ ratio < 0.95` 记为重叠；`ratio ≥ 0.5 且 inter ≥ 1200` 升级为硬失败，
  否则只进 `warnings` 并参与 `_pick_best` 的优先级排序（扣优先级，不一票否决）。

**实测**：

| 产物 | 检出 | 判定 |
|---|---|---|
| ds low FluxWeaver | `以auto用户身份执行` ∩ `button` = 0.62 / 2164px² | ❌ 硬失败 |
| ds low marketplace | 无（搜索框 `/` 已被包含规则排除） | ✅ |
| ds none FluxWeaver | 无 | ✅ |

### 1.4 双环徽章提示

Prompt 规则 11 追加：双框印章用 `box-shadow: inset 0 0 0 3px <色>` 或嵌套内框实现双环。

**实测生效**：`none` 档 marketplace 的 `5.8折` 章第一次画出了**外框 + 内框**的双环结构
（`low`/`high` 都只有单环）。

---

## 2. `none` 档探测（先探后跑）

```
image 32x32            ok      reply='红色' tokens p=198 c=1      ← 关思考下仍能看图
effort none            ok      think_chars=0 c=1 chars=2
thinking.type=disabled ok      think_chars=0 c=1 chars=2
effort low（对照）      ok      think_chars=91
```

- **该网关不回报 `completion_tokens_details.reasoning_tokens`**（永远 `None`），
  探测判据改用 `message.reasoning_content` 字数，运行期仍能从流里拿到 `reasoning_tokens`。
- 两种写法都生效：`extra_body={"thinking":{"type":"disabled"}}` 与
  `extra_body={"reasoning_effort":"none"}`。本轮用 `--no-thinking`（先试前者）。

---

## 3. `low` vs `none` 对比（同代码、同两页、`--attempts 2`）

### 3.1 marketplace

| 指标 | `low` | **`none`** | Δ |
|---|---|---|---|
| `Ref→browser` within30/15/mean | 92.43 / 87.63 / 16.54 | 90.28 / 83.48 / 21.50 | −2.15 / −4.15 |
| `browser→Figma` | 95.78 / 95.45 / 5.23 | **95.96 / 95.50 / 4.70** | +0.18 / +0.05 |
| **`Ref→Figma`** | **92.57** / 87.73 / 16.55 | 90.68 / 83.70 / 21.03 | **−1.89** |
| `text_coverage`（新口径） | 0.881 | **0.929** | +0.048 |
| `absolute_ratio` | 0.048 | 0.020 | −0.028 |
| `nav-missing` / `label-overlap` | 通过 / 通过 | 通过 / 通过 | — |
| `canvas-overflow` | 无 | **1336 → 1460** | ❌ 回归 |
| Axure 页/控件/资源 | 1/99/8 | 1/96/7 | — |
| 原生控件 | B12 / I1 | B12 / I1 | — |
| 单次 VLM | 197.6s / 154.2s | **26.8s / 24.2s** | **−85%** |
| 全链路 | 420.3s | **116.6s** | **−72%** |
| tokens（两次合计） | 42,217 | **15,854** | −62% |
| `reasoning_tokens` | 14,913 + 11,376 | **0 + 0** | −100% |

### 3.2 FluxWeaver

| 指标 | `low` | **`none`** | Δ |
|---|---|---|---|
| `Ref→browser` | 92.72 / 87.60 / 9.50 | 91.76 / 82.96 / 10.26 | −0.96 / −4.64 |
| `browser→Figma` | **96.30** / 95.05 / 3.99 | 95.62 / 94.99 / 4.28 | −0.68 |
| **`Ref→Figma`** | **93.16** / 87.48 / 9.42 | 92.20 / 83.47 / 10.21 | **−0.96** |
| `text_coverage` | 0.910 | 0.910 | — |
| `nav-missing` / `label-overlap` | ❌ 两项都中 | ✅ 通过 | **门禁补上了 low 的漏** |
| `canvas-overflow` | 无 | 无 | — |
| Axure 页/控件/资源 | 1/256/4 | 1/187/5 | — |
| 原生控件 | B12 / I14 | I9 / B6 | −7 |
| 单次 VLM | 216.0s / 206.8s | 229.2s（**截断**）/ **35.9s** | 有效次 −83% |
| 全链路 | 511.4s | 343.7s | −33% |
| tokens | 51,128 | 47,190（其中 37,673 是失控那次） | — |

### 3.3 关键观察

1. **`none` 的速度是真的**：有效生成 24~36s，是 `low` 的 1/6~1/8，`reasoning_tokens` 稳定为 0。
2. **`none` 的质量是"肉眼几乎看不出、分数看得出"**：`browser→Figma` 几乎不变（95.96 / 95.62），
   掉的是 `Ref→browser` 的细节（within15 −4.6）。
3. **失控风险**：FluxWeaver `none` 的 r1a1 写了 **58,749 字符**、吃满 32768 token 被截断，
   白烧 229s。`low` 四轮从未出现（有思考时它会自己收敛）。**这是 `none` 产品化的主要风险。**
4. **门禁补位生效**：`low` 的 FluxWeaver 稿件两项缺陷，在 `none` 档被 `nav-missing` 拦下过一次
   （r1a1 覆盖率 0.13 + 导航全缺），说明门禁不是纸上指标。

---

## 4. 肉眼核对

**marketplace（none）**：卡片图标是真实模型图标、`5.8折` 首次画出**双环**、`¥2.00/¥8.00` 删除线在位、
按钮箭头为文本 —— 是四轮里单卡质量最好的一次；但整页仍有 124px 纵向溢出（门禁已判 fail）。

**FluxWeaver（none）**：侧栏 4 项菜单齐全且全为单行（含 `PC端`）、
`以auto用户身份执行` 与按钮不再重叠、`表内搜索` 在表格右上、表格 5 行完整。

---

## 5. 零回归

| 项 | 结果 |
|---|---|
| 7 页冻结红线（`--out-suffix _gate_ds4 --fresh`） | **13 / 6 / 10 / 14 / 9 / 3 / 6**，逐位未动 |
| 全量单测 | **1788 passed / 8 skipped**（+6 条本轮） |
| `omni-cv` / `--route dom` / `figma_bridge` | 零 diff |

新增单测：
- `test_text_coverage_ignores_currency_and_space_noise`
- `test_nav_expectations_reads_header_sidebar_and_sidebar_rows`
- `test_structure_gate_flags_nav_missing_and_label_overlap`
- `test_nav_sidebar_row_count_catches_ocr_blind_loss`
- `test_param_variants_put_disable_thinking_first`
- `test_prompt_mentions_double_ring_badge`

---

## 6. 交付物

| 文件 | 内容 |
|---|---|
| `output/_bench/final/ds_none_marketplace_figma_full.png` | `none` 档 marketplace Figma 真机整图 |
| `output/_bench/final/ds_none_fluxweaver_figma_full.png` | `none` 档 FluxWeaver Figma 真机整图 |
| `output/_bench/final/ds_marketplace_low_vs_none.png` | 原图 \| low \| none |
| `output/_bench/final/ds_fluxweaver_low_vs_none.png` | 原图 \| low \| none |
| `output/ds4_marketplace` / `ds4_fluxweaver` | 全量产物 + `hybrid_report.json` |

---

## 7. 接入 `src/main.py --route hybrid` 的建议

**可以接，但要按档位分流：**

| 场景 | 档位 | 理由 |
|---|---|---|
| 快速预览 / 批量草稿 | `none` | 25~36s/页，`browser→Figma` 仍 95.6+，门禁兜底 |
| 正式出稿 | `low` | 92.6~93.2 端到端，比 `none` 高 1~1.9，无失控记录 |
| 高价值单页 | `low` + 3 attempt | 用 `nav-missing`/`label-overlap` 做 picker 前置过滤 |

**接入前还差两件**（都在原型脚本内，不碰 `dom`）：
1. **失控防护**：`none` 档给 `max_tokens` 一个软上限（如 12000）+ 输出超长即重试；
   或者按 `finish_reason == "length"` 直接判该 attempt 无效（本轮它靠的是 gate 兜底，
   等于白烧 229s）。
2. **`nav-missing` 的 OCR 依赖**：现在侧栏行数是唯一能抓 `PC端` 的信号，
   如果某页 OCR 把整行吞掉（不是读错而是漏框），行数也会跟着少 → 仍会漏。
   更稳的做法是从**原图裁一小条侧栏**做一次像素级"菜单行数"检测（不同间距的横向墨迹带计数）。
