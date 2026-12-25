# `--route dom` 外科手术：inline `<svg>` 逃生舱 + 小胶囊文字保真

分支 `feat/dom-svg-and-badges`（自 `main` = `ea85147`）｜零 Token 确定性 A/B｜2026-11-22

---

## 0. 一句话结论

| 项 | 结果 |
|---|---|
| inline `<svg>` 2× 透明逃生舱 | ✅ 夹具页 6/6 图标落成 image、颜色正确、2× RGBA、两次运行 `.rp` 逐字节一致 |
| 小胶囊文字保真 | ✅ 5 页共找回 **15 条可读文案**（Gmail 胶囊 + 计数、AtomGit 5 枚「新/热」角标、ERP 数字、FluxWeaver 「刘」） |
| `browser→Figma` | **没有上涨**（90.52 / 93.08 / 95.92 … 与 Before 差 ≤0.05）。原因见 §4：**残余误差不是"缺元素"，是文字落字基线 −5px 的亚像素差**；±2px 容差下五页均 ≥99.1% |
| 零回归 | 冻结红线 `13/6/10/14/9/3/6` 逐位一致；全量单测 **1805 passed / 8 skipped / 0 failed**；`omni-cv` / `figma_bridge` / `src/hybrid/` 零 diff |

---

## 1. 改动清单

| 文件 | 改动 |
|---|---|
| `src/app/services/structure/capture.py` | DOM_JS 新增 `svgHasPaint()` 与 `inline-svg` 逃生舱候选；`rec.escapePad = 0`；`capture_escape_rasters` 尊重 per-node pad |
| `src/app/services/structure/text_model.py` | 内联子节点吞并加两道否决（自己画底色/描边、父级 text 不含其字）；只救"可读文字" |
| `src/app/services/structure/svg_materialization.py` | 已走逃生舱的 svg 不再独立栅格化（避免黑块盖真像素） |
| `src/app/services/contracts/output_ir.py` | 降级账本注释补 `inline-svg` 成因（无行为变化） |
| `src/app/agents/precise_agent.py` | 回填日志文案（无行为变化） |
| `samples/dom_bench/svg_icons.html` | 新增自包含夹具页（页内 sprite + `currentColor` + 彩色胶囊 + 角标） |
| `tests/v2/test_dom_text_model.py` | +3：色块不被吞、被父级吸收的仍吞、svg 候选判定（含 defs-only / display:none 反例） |
| `tests/v2/test_dom_svg_materialization.py` | +1：已逃生舱的 svg 不再二次栅格化 |

### 1.1 inline `<svg>` 为什么必须"截真像素"

夹具页里的图标写的是：

```html
<svg><use href="#i-search"></use></svg>   <!-- fill: currentColor -->
```

把这段 `outerHTML` 单独拿去栅格化（既有 `materialize_svg_assets` 的做法）：

| | 结果 |
|---|---|
| 独立栅格化（旧路径） | 20×20 **全不透明黑块**（`#000000` + 色散边），sprite 定义不在那段 XML 里 → `<use>` 引用落空，`currentColor` 无继承 → 黑 |
| 2× 透明截图（新路径） | 40×40 RGBA，主色 **#0b57d0 / #c5221f / #1f2328**（蓝/红/深灰），角像素 `(0,0,0,0)` |

所以判据是"可见 + 有面积 + 至少一个真图元"，产出 `escapes/esc_{domIndex}.png`，走既有 `escapePng → image 图元 → backfill` 链；`escapePad=0`（图标没有 outline 外溢，外扩 4px 会把 24px 图标缩小 1/4）。

### 1.2 胶囊文字丢失的真根因

`text_model.build_text_model()` 里：

```python
consumed_by_parent = _is_inline_descendant(index, parent, nodes)
```

`_is_inline_descendant` 在"父级就是直接父节点"时**循环一次都不进，直接 return True**。于是所有内联子节点都被当成父级的 rich-run 吞掉——但父级的 `text` 根本不含那几个字：

| DOM | 父级 `text` | 子节点 | 吞并后 |
|---|---|---|---|
| `span.col` → `span.pill` | `推广` | `19个新会话`（绿底白字） | 绿条无字 |
| `div.nav-item` → `span.count` | `收件箱` | `50` | 计数消失 |
| `span.badge` | （父级 `改`/`recommended`） | `新` / `热` | 粉块无字 |

修复是通用规则（不含任何页面/文案特判）：

1. 子节点**自己画了底色/描边**（chip）→ 永不吞并；
2. 父级 `text`/`richRuns` 里**确实包含**其文字 → 才算吸收；
3. 只救"可读文字"（字母/数字/汉字）——`▾ ‹ › ▣ ⌄` 这类符号字形是图标替代品，放出来只会多一个字形不同的墨点，反而拉低相似度。

---

## 2. 同 HTML **browser→Figma** A/B（零 Token，全部 `--hybrid-reuse`）

| 页面 | Before `ea85147` | **After** | Δ | 找回可读文案 |
|---|---|---|---|---|
| holdout_gmail | 90.56 / 89.81 | **90.52 / 89.76** | −0.04 | **+3**（`19个新会话`、`50`、副标题） |
| AtomGit | 93.11 / 92.18 | **93.08 / 92.15** | −0.03 | **+10**（5 枚「新/热」+ `↓ 135` 等） |
| holdout_erp | 95.92 / 95.41 | **95.92 / 95.40** | ±0 | +1（`39`） |
| marketplace | 95.37 / 94.89 | **95.37 / 94.89** | **0（逐字节同稿）** | 0 |
| FluxWeaver | 95.12 / 93.62 | **95.12 / 93.62** | 0 | +1（`刘`） |

`Ref→Figma` 同幅变化（≤0.06）：85.48→85.44 / 87.16→87.10 / 90.90→90.90 / 92.11→92.11 / 92.02→92.02。

### 2.1 Axure `.rp`

| 页面 | Before sha / 控件 | After sha / 控件 | `identical` | `self_check` | `integrity` |
|---|---|---|---|---|---|
| gmail | `0f50fa82` / 157 | `2678115a` / **161** | ✅ | ok | ok |
| AtomGit | `1508bb78` / 193 | `14e8331d` / **203** | ✅ | ok | ok |
| ERP | `b9b1a3ba` / 191 | `80962184` / **193** | ✅ | ok | ok |
| marketplace | `0f52644f` / 100 | `0f52644f` / 100 | ✅ | ok | ok |
| FluxWeaver | `a4c285f4` / 246 | `8b6c1b70` / 252 | ✅ | ok | ok |

五页 `--generate-twice` **全部 `identical: true`**（逐字节）。

> `comparison.ok` 在两版里都是 `false`，且**失败项完全一致**（`page-order` ×1 + `widget-missing` ×9，
> 都是"文案为空"的图标 Text 控件）；`content_mismatches` 两版都是 0。所以它不是本轮引入的，
> 也不影响 .rp 的逐字节确定性。

---

## 3. 视觉证据

- Gmail 胶囊：绿色区域内白色墨迹 **312 → 1246 px**（浏览器基准 1625），文字回到胶囊里且居中。
- AtomGit：`G-Star` 旁的粉块从**空块**变成「新」；侧栏 `智能体开发` 出现「热」。
- 设计稿元素级增量：gmail 155→159、AtomGit 175→185、ERP 186→188、FluxWeaver 203→209；
  **marketplace 96→96（逐字节同稿）**，说明规则没有误伤熟图。

> 说明：五份 HTML 里 **inline `<svg>` 数量 = 0**（Gmail 的图标是 `.mag` / `.tune` CSS 形状 + `crop_*.png` 位图）。
> 所以 svg 逃生舱在这轮 A/B 上**零影响**，它的价值在真实抓取页面；本轮用夹具页 `samples/dom_bench/svg_icons.html` 完成端到端验证（6/6 图标、颜色正确、`42811fba` 两次逐字节一致）。

---

## 4. 上一轮"Gmail 70px 垂直位移"是误判 —— 真因是 −5px 文字基线

上一轮对比用的 `r1a1_browser.png` 是**未被采纳的 attempt 1**，winner 是 `r1a3`。用 winner 复核：

| 测量点 | browser（r1a3） | capture（00_screenshot） | Figma |
|---|---|---|---|
| 胶囊绿块 bbox | 830,229,1251,272 | 830,229,1251,272 | **830,229,1251,272** |
| 邮件行高 | 76 | 76 | **76**（分隔线 377/453/529…） |
| 分页文字墨迹 | 131–160 | 131–160 | 126–155 |
| 收件箱墨迹 | 266–298 | 266–298 | 260–292 |

**没有 70px**，也没有行高塌陷。真实残差是**每条文字在 Figma 里整体高 5px**（`fontSize 32` 时 5px，`35` 时 6px），即发射端"行框中心 + 0.375em"的基线估计与 Chromium 真实基线之差。

量化（同一份 Figma 渲染）：

| 页面 | 严格 within30 | **±2px 容差** | 最佳全局位移 |
|---|---|---|---|
| gmail | 90.52 | **99.16** | +5px → 93.69 |
| AtomGit | 93.08 | **99.90** | +3px → 94.15 |
| ERP | 95.92 | 99.62 | 0 |
| marketplace | 95.37 | 99.55 | +6px → 95.99 |
| FluxWeaver | 95.12 | 99.94 | 0 |

**所有页在 ±2px 内都 ≥99.1%**——结构、颜色、位置都对，差的是亚像素落字。这解释了为什么"补图标/补文字"无法把 90.5 拉到 95+：90.5 里 9 个点几乎全是**整页文字的系统性 5px 偏移**，补 3 个元素只影响 0.5% 面积。

要真正跨过 95%，得动**文本基线放置**（`adapter_base` 的 baseline 估计或 `figma_bridge` 的 text 定位）。这两处是封版核心渲染路径，本轮按红线**未改**，留作下一轮单独立项（可用 `text_align` 那条已有机制做 ±px 校准）。

---

## 5. 零回归

| 项 | 结果 |
|---|---|
| 7 页冻结红线 | **13 / 6 / 10 / 14 / 9 / 3 / 6** 逐位一致 |
| 全量单测（系统临时 `--basetemp`） | **1805 passed / 8 skipped / 0 failed**（+4 条） |
| `omni-cv` | 零 diff（红线走的是同一套 compiler） |
| `figma_bridge` / `src/hybrid/` | 零 diff |
| `--route dom` 基准 | `test_dom_route_benchmark` / `test_dom_quality_corpus` / `test_dom_figma_acceptance` 全绿 |
| svg 逃生舱确定性 | 同一夹具页两次独立运行 `.rp` 逐字节一致（`42811fba`） |

---

## 6. 遗留（下一轮候选，按证据排序）

1. **文字基线 −5px**（P0，收益最大）：挡着 `browser→Figma` 从 90→95。建议用已有 `text_align` 的"逐元素比一次、只接受明确变好"机制，把基线按 fontSize 分档校准，先只在 hybrid/dom 的 replay 参数里开，不动默认。
2. **Axure `comparison.ok=false` 是既有行为**（Before/After 完全一致：`page-order` ×1 + `widget-missing` ×9，都是空文案的图标 Text 控件；`content_mismatches` 两版都是 0）。本轮不动它，但值得下一轮把 `page-order` 的期望页名改成从 design 取，否则这个 ok 永远是 false、失去告警意义。
3. Figma 侧 `inline <svg>` 的 `use` + `currentColor` 已有解法（本轮），但**真实抓取页面尚未回归**：建议下一轮直接用 Gmail 原站跑一次 `--route dom`，量一下图标找回率（本轮五份 HTML 里 svg 数 = 0，只能靠夹具页证明机制）。
