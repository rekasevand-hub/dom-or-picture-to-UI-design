# `v1.6.0-auto-route`：三处工程 Bug + t3 丢字查因 + 零 Token 自动路由

> 分支 `feat/auto-route-v16`（起点 `main` = `ae4bd40` / `v1.5.0-placeholder-radar`）。
> 红线：`omni-cv` 重建算法与 `figma_bridge` 渲染逻辑未改；7 页冻结红线逐位一致。

---

## 1. 三个显性 Bug + 1 项预算

### 1.1 `--hybrid-preset refine` 的闭环被静默吃掉（P0）

**真因**：`src/hybrid/cli.py` 把"命令行没给 `--loop-rounds`"折成 `0` 传下去：
`loop_rounds=int(getattr(args, "loop_rounds", None) or 0)`。而 `resolve_options()` 把 `0` 当**显式覆盖**，
`refine` 预设自带的 `loop_rounds=4` 被清掉。冷启动盲测首跑就是这么"只有 R1、`loop_trace` 为空、
`total=121.8s`"。

**修法**：
- 新增 `cli.loop_rounds_from_args(args)`：`None` 原样返回（让预设决定），显式 `0` 仍是 `0`，负数夹到 0；
- 接线改成 `loop_rounds=loop_rounds_from_args(args)`。

**验证**：`--route hybrid --hybrid-preset refine`（**不传** `--loop-rounds`）实跑日志：

```
[loop] 起点 r1a3  w30=92.29  rounds=4  effort=low  max_tokens=16384
[loop] r1  rois=4  patch 1/4  ...  ->  回滚（无净提升）
[loop] r2  rois=4  patch 3/3  ...  ->  回滚（无净提升）
[hybrid] loop rounds=2 accepted=0 stop=no-progress final_w30=92.29
```

单测：`tests/v2/test_hybrid_refine_wiring.py`（4 条）——不传 → 4；`--loop-rounds 0` → 0；`fast` → 0；负数夹 0。

### 1.2 `--route omni-cv --tool figma` 只画不导出（P1）

**真因**：`RenderingController.render()` 只有 `adapter.render_design(design)`，**没有导出**。
hybrid 路线自带 `export_figma()`，omni-cv / dom 走主入口时只能拿到 Figma 里的一块画板，拿不到 `export.png`
（冷启动盲测里只能用封版脚本 `scripts/image_figma_mvp.py` 补基线）。

**修法**（`src/app/controllers/rendering_controller.py`，不动任何重建/绘制算法）：
- `_capture_root_frame()`：包一层 `create_frame` 记住根画板 id，并把 `flush()` 临时置空
  （Figma 适配器的 flush 会断开连接，导出必须发生在它之后；与 `figma_score._KeepAliveAdapter` 同一手法）；
- `_export_figma_png()`：`export_frame(nodeId=根画板, scale=1)` → `<output_dir>/figma/export.png`；
- 仅 `tool == "figma"` 且适配器有 `_send` 时启用；导出失败只告警，不影响已画好的稿。

**验证**：

| 场景 | 结果 |
|---|---|
| `--route omni-cv --tool figma`（ASCII 路径） | `[emit] figma export -> …/figma/export.png`，147,612 B，2544×1336 |
| `--route auto --tool figma`（**中文路径**，落到 omni-cv） | `export.png` 59,559 B |

单测：`tests/v2/test_omni_figma_export.py`（4 条：正常导出 / 导出失败不带崩 / axure 不触发 / 渲染抛错仍断开）。

### 1.3 Windows 中文路径读图失败（P1）

**真因**：`cv2.imread` / `cv2.imwrite` 在 Windows 走 ANSI 路径，`…\图片\测试1.png` 静默返回 `None`，
主链路只报"无法读取图片/截图"。

**修法**：新增 `src/app/utils/unicode_image.py`：

```python
imread_unicode(path)  # np.fromfile + cv2.imdecode
imwrite_unicode(path, image)  # cv2.imencode + ndarray.tofile（自动建目录）
```

替换点（只换读/写，不改任何算法）：

| 文件 | 点位 |
|---|---|
| `src/app/utils/image_utils.py` | `load_image` / `save_image`（omni-cv 主入口 `precise_agent.load_image` 走它） |
| `src/app/services/structure/providers/cv.py:148` | CV provider 的 `cv2.imread(ctx.image_path)` |
| `src/app/services/som/annotate.py:37` | SoM 标注读图（`11_som.png`） |
| `src/hybrid/core.py` | 7 处 `imread` + 2 处 `imwrite`（打分、对照切图、缩略图） |
| `src/hybrid/loop.py` | 9 处 `imread` + 3 处 `imwrite`（ROI 切图、diff、overview） |

**首版漏了 38 处**（`image_contract` / `fidelity` / `image_enrichment` / `evidence` / `rendering`，
其中 `image_contract._rapidocr` 直接导致 59KB 残图，见 §6）。复审后已全量替换为
`imread_unicode` / `imwrite_unicode`，并加源码级护栏单测：`src/` 内再出现裸 `cv2.imread` / `cv2.imwrite` 即失败。

**验证**：`--image "C:/Users/lzq/OneDrive/图片/测试1.png"` 的 `--route omni-cv --tool figma` 全链路跑通并导出 PNG。
单测：`tests/v2/test_unicode_image.py`（7 条，含"对照组"：同一路径 `cv2.imread` 在 Windows 上返回 `None`；
含 `_rapidocr` 中文路径读图、源码级残留扫描）。

### 1.4 密集页 R1 预算 10000 → 14000

`NO_THINKING_MAX_TOKENS = 14000`（`src/hybrid/core.py`）。`RUNAWAY_CHARS = 36000` 的失控早停阀与
`finish_reason == "length"` 跳过渲染都不动。依据：冷启动 `t3`（58同城）R1a3 正常写完前就撞 10000 被截断，
整份作废（`gate=output-truncated`）。

单测：`test_hybrid_refine_wiring.py::test_no_thinking_budget_is_fourteen_thousand`。

---

## 2. t3 吸底横幅白字消失：查因报告（只读，未修）

### 2.1 现象

`更多海量招聘房产生活服务信息，扫码查看`（`.banner .txt`，白字 56px）在 R1 的 `browser.png` 里清晰可见，
在 Figma 成品里只剩一块深灰圆角矩形，文字与右侧 `→` 圆钮**同时**消失。

### 2.2 证据链（逐阶段）

| 阶段 | 文件 | 该文本 |
|---|---|---|
| HTML | `hybrid_test3/final.html:356` | `<div class="txt">更多海量招聘房产生活服务信息，扫码查看</div>` ✅ |
| DOM 采集 | `run_figma/00_dom.json[390]` | `x=380,y=1110,w=1064,h=73,color=rgb(255,255,255),parent=389`（banner） ✅ |
| SoM | `run_figma/11_som.json` | 命中 2 次 ✅ |
| **设计稿** | `run_figma/12_design.json` | **0 次** ❌；同框只剩 `container C38 div.banner` 与 `container visual-389-0` |
| Figma 图 | — | 空白深灰块（容器背景在，子元素全无） |

`12_design.json._meta`：`backdrops=1`（是另一处 `div.foot`）、`skipped_under_backdrop=11`、`skipped_occluded=21`。

### 2.3 根因（`--route dom` 发射端）

1. banner 是 `position:absolute` + `background:linear-gradient(90deg,#3a3a3a,#555)`
   （`final.html:110`）→ `structure/visual_assets.py` 的 gradient 分支（约 130~146 行）产出
   `displayMode="gradient-fill"` 的视觉资产，id 由 `visual_assets.py:186` 生成：`visual-{domIndex}-{layer}` = **`visual-389-0`**。
2. `som/direct_design.py:1598-1694` 把它落成 `container`（与 banner 同框 1500×300）；容器是 overlay 且有
   不透明底色时，被记入 `emitted_plates`（`direct_design.py:1261-1262`）。
3. 文本元素带 `clip`（来自 hybrid 稿统一的 `#hybrid-clip` 的 `clipToBounds`），进入
   `direct_design.py:1481-1487` 的遮挡判定：`_covered_by_plate(element, vis, emitted_plates)`。
4. `direct_design.py:838-847` 的实现：**非 overlay** 的元素只要被任一 plate 覆盖就返回 True
   （"普通图元先画，浮层必在其后落笔"）。banner 里的 `.txt` 是 `position:static`（`overlay=False`），
   于是被判成"被自己父级的底色盖住"，`skipped_occluded += 1` 整条丢弃；`→` 圆钮同理。

### 2.4 最小复现（证明触发条件是 clip 祖先，不是渐变）

| 变体 | 内容 | 结果 |
|---|---|---|
| `output/_cold_start_v15/probe/banner.html` | 渐变 banner + 纯色 banner，两行白字，无 clip 包裹 | 两行文字**都在** |
| `…/probe/banner_clip_top.html` | 同上 + `<div id="hybrid-clip" style="position:relative;overflow:hidden">` | 两行文字**全丢**，`skipped_occluded=2` |
| `…/probe/banner_bottom.html` | 渐变 banner 改成 `bottom:` 定位，仍无 clip | 两行文字**都在** |

→ 触发链是「**有 clipToBounds 的祖先**（hybrid 稿必有 `#hybrid-clip`）+ 父级是有底色的 overlay + 子元素是静态文本」，
与"渐变"或"bottom 定位"本身无关。所有 hybrid 稿都包 `#hybrid-clip`，所以这类块在 Figma 里会整块消失。

### 2.5 处置

**根因在 `--route dom` 发射端**（`direct_design.py:1481` 的调用条件 + `:843` 的判定），`src/hybrid/loop.py` 无责
（该轮 loop 的 `text_guard` 四栏全空、`text_delta` 未报丢字，因为文本在 DOM/SoM 里都在）。
按本轮红线**不跨线修改**，只留证；建议下一轮单独立项，两个候选方向：
① `_covered_by_plate` 排除"自己的祖先容器"生成的 plate；② 只有 `overlay=True` 的元素才做 plate 遮挡判定。

---

## 3. `--route auto`：零 Token 自动路由器

### 3.1 模块

`src/pipeline/auto_router.py`（+ `src/pipeline/__init__.py`），每次判定约 0.3~0.8s，**不调用任何模型**。

```python
decide_route(image, tool=..., prefer_editable=..., prefer_speed=..., refine=...)
  -> RouteDecision(selected_route, hybrid_preset, mode, features, reasons, score)
```

**判定顺序**（显式意图 > 视觉特征）：

1. `--tool axure` → `hybrid`（`mode=editable`）——要原生可编辑控件，只有 hybrid 给得了；
2. `--prefer-editable` → `hybrid`；`--prefer-speed` → `omni-cv`；
3. 否则平衡模式打分：命中 ≥2 条判给 `omni-cv`，否则 `hybrid`（`fast`，`--auto-refine` 时 `refine`）。

**特征**（全部由图直接算，尺度无关：先缩到长边 512）：

| 特征 | 含义 | 判据 |
|---|---|---|
| `icon_density` | 彩色小连通块个数 /10 万像素（形态学开运算去掉彩色细笔画） | ≥ **60** 命中 |
| `edge_density` | Canny 边缘像素占比（视觉杂乱度） | ≥ **0.105** 命中 |
| `colorful_ratio` | 高饱和（S≥70,V≥50）像素占比 | ≥ **0.09** 命中 |
| `grid_score` | 长直线总长 /（画布宽+高）/8（规则网格/表格） | 仅作 hybrid 侧解释 |
| `text_stroke_ratio` | 边缘里属于小连通域（≤40px）的占比（文字笔画） | 仅作 hybrid 侧解释 |
| `dark_ratio` | 暗像素占比（深色主题） | 仅记录 |

阈值是 8 页真实图**标定**出来的（下表即标定集），不是拍脑袋。

### 3.2 8 页零 Token 路由验收表

| 页面 | icon | edge | colorful | grid | textstroke | dark | **判定** | preset | 命中 | 与实测结论 |
|---|---|---|---|---|---|---|---|---|---|---|
| marketplace | 18.2 | 0.051 | 0.019 | 0.11 | 0.334 | 0.937 | **hybrid** | fast | 0 | ✅ 结构化深色卡片 |
| FluxWeaver | 2.7 | 0.058 | 0.197 | 0.26 | 0.252 | 0.056 | **hybrid** | fast | 1（高彩但有表格） | ✅ |
| AtomGit | 5.1 | 0.091 | 0.006 | 0.24 | 0.325 | 0.006 | **hybrid** | fast | 0 | ✅ |
| holdout_erp | 3.9 | 0.059 | 0.187 | 0.34 | 0.250 | 0.049 | **hybrid** | fast | 1 | ✅ |
| holdout_gmail | 7.0 | 0.083 | 0.006 | 0.26 | 0.366 | 0.001 | **hybrid** | fast | 0 | ✅ |
| t1 控制台 | 2.9 | 0.040 | 0.006 | 0.10 | 0.351 | 0.953 | **hybrid** | fast | 0 | ✅ 深色后台 |
| **t2 行情** | 10.2 | 0.075 | 0.018 | 0.17 | 0.348 | 0.091 | **hybrid** | fast | **0** | ✅ **与"hybrid 肉眼更强、11 列表格更锐"一致**：三张图没有形成彩色图标场，边缘也以文字笔画为主 |
| **t3 门户** | **107.5** | **0.119** | **0.120** | 0.37 | 0.223 | 0.024 | **omni-cv** | - | **3** | ✅ 强富媒体边界 |

`t3` 的判定理由（日志原样）：

```
[auto] route=omni-cv preset=- mode=balanced score=3
[auto] features: icon=107.5 edge=0.119 colorful=0.120 grid=0.37 textstroke=0.223 dark=0.024
[auto]   - 彩色图标场密集（107.5 ≥ 60.0 个/10万像素）
[auto]   - 视觉杂乱度高（边缘占比 0.119 ≥ 0.105）
[auto]   - 高彩区域占比大（0.120 ≥ 0.090）
[auto]   - 命中 3 条富媒体判据 → 像素引擎
```

`t1` / `t2` 的落点理由（各 0 命中）：

```
t1: 无富媒体判据命中 / 边缘以文字笔画为主（0.351） / 富媒体判据 0/2 → hybrid
t2: 无富媒体判据命中 / 边缘以文字笔画为主（0.348） / 富媒体判据 0/2 → hybrid
```

> 说明：`FluxWeaver` / `erp` 的 `colorful≈0.19` 来自彩色标题条或图表，只有 1 条命中；
> 它们同时 `grid≥0.26`、`textstroke≈0.25`，结构性证据把天平压回 hybrid。这正是"两条以上才判给像素引擎"的用意。

### 3.3 接线与留痕

`src/main.py` 新增三个开关：`--prefer-editable` / `--prefer-speed` / `--auto-refine`。
`--route auto` + 单张 `--image` 时先判定、打印、再分派（URL 输入仍走 dom）：
命中 hybrid → 把 `args.hybrid_preset` 设成判定值再走 `run_hybrid_from_main`；
命中 omni-cv → 走 `PreciseAgent`。

留痕三处：
- 日志 `[auto] ...`（路由 + 特征 + 逐条理由）；
- `<output>/auto_route_decision.json`；
- 合并进该次运行的报告 JSON（`hybrid_report.json` / `manifest.json` 的 `auto_route_decision` 字段）。

---

## 4. 集成验收

| 项 | 结果 |
|---|---|
| **中文路径 + auto → omni-cv** | `--image "C:/Users/lzq/OneDrive/图片/测试3.png" --route auto --tool figma` → `[auto] route=omni-cv … score=3`，`figma/export.png` **329,040 B**（与冷启动封版基线 md5 一致），`auto_route_decision.json` 590 B，且已并入 `manifest.json` |
| **中文路径 + omni 真机导出** | `--image "…/图片/测试1.png" --route omni-cv --tool figma` → `[emit] figma export -> …/figma/export.png`（2544×1336，**147,612 B**，与冷启动基线 md5 一致） |
| **refine 自动拉起 4 轮** | `--hybrid-preset refine`（不传 `--loop-rounds`）→ `[loop] 起点 … rounds=4`，实跑 2 轮后 `no-progress` 正常早停 |
| **7 页冻结红线** | `13 / 6 / 10 / 14 / 9 / 3 / 6` **逐位一致** |
| **全量单测** | **1919 passed / 8 skipped / 0 failed**（198.8s，系统临时 `--basetemp`） |
| **新增单测** | +27 条：`test_auto_router.py`(9) + `test_hybrid_refine_wiring.py`(5) + `test_unicode_image.py`(7) + `test_omni_figma_export.py`(6) = **27 条** |

---

## 5. 待确认后合入

- 分支 `feat/auto-route-v16`，提交后汇报；等确认再合 `main` 并打 `v1.6.0-auto-route`。
- 未做（本轮范围外）：t3 的 `direct_design` 遮挡判定（`--route dom` 红线）；
  R1 `_pick_best` 在 `w30/w15` 分裂时偏好 `w30` 的行为（`smoke_refine` 里 `w15 89→37` 仍选了 `w30` 更高的一稿）。

---

# 6. 复审返工：59KB 残图（`--route auto` → `omni-cv` 导出空白）

> 肉眼复核 `测试3.png` 经 `--route auto --tool figma` 导出的 `export.png`（59,559 B）：
> 整页约八成空白，只剩第二行红白导航、搜索框边框与底部两块灰条。而同一张图用
> `scripts/image_figma_mvp.py` 跑出的基线是 `83.93`。这一节是查因与修复。

## 6.1 三项排查的结论

| 假设 | 结论 | 证据 |
|---|---|---|
| **① `flush()` 置空导致导出早于落盘** | **真的有问题，但不是残图主因** | `figma_adapter.flush()` = `finalize_semantic_componentization()` + `disconnect()`；`dom_semantic_component_instances` 默认为 **True**，置空 flush 会让画完的 componentize 收尾批次整段不跑。不过 `_send` 是同步请求/响应，节点本身已写入，所以它**不会**造成八成空白 |
| **② 主入口与封版脚本管线不一致** | **是主因，但不在"管线"，在输入** | 主入口 `12_design.json`：`elements=8 / text=0 / image=1 / ownerCount=1 / expected=10`；封版脚本：`elements=178 / text=128 / image=10 / ownerCount=128 / expected=138`。主入口拿的就是一张"几乎什么都没识别到"的设计稿 |
| **③ 中文路径漏网读图点** | **命中，真因** | 同一张图：ASCII 路径 → 178 元素；中文路径 → 8 元素。追踪到 `image_contract._rapidocr()` 里的裸 `cv2.imread`（OpenCV 打 `can't open/read file` 后返回 `None` → OCR 返回 `[]` → 零文本 owner） |

**完整因果链**：
`中文路径` → `_rapidocr` 的 `cv2.imread` 返回 `None` → `extract_ocr_observations` 返回 `[]`
→ 场景计划只剩 1 个 owner（整图当一块素材）→ `12_design.json` 只有 8 个元素
→ 画到 Figma 就是"一块底 + 一条导航 + 几根边框" → 导出 59KB。

首版只替换了 `image_utils` / `cv` provider / `annotate` / `hybrid` 四处，**漏了 OCR 主入口 `image_contract`**——
它恰好是整条感知链最上游的那个读图点。

## 6.2 修复

1. **中文路径全量收口**：`src/` 下再扫一遍，又替换 **38 处**（`image_contract` 7、`fidelity` 2、
   `image_enrichment` 3、`evidence` 8 个模块共 16、`rendering` 4、`profile_search` 3、`annotate` 1），
   全部改用 `imread_unicode` / `imwrite_unicode`。新增源码级护栏单测：`src/` 内出现裸
   `cv2.imread` / `cv2.imwrite` 即失败（`unicode_image.py` 除外）。
2. **`flush()` 恢复原样**：`_capture_root_frame` → `_record_root_frame`，只包 `create_frame` 记根画板，
   **不再置空 flush**。导出顺序改为：`render_design`（末尾 flush 会 finalize + 断开）
   → `adapter.connect()` 重连 → `export_frame` → `finally: disconnect`。
   即"先落盘、再导出、最后断开"，与封版脚本 `image_figma_mvp.py` 的顺序一致。
3. 单测补两条：`test_flush_runs_before_export_and_is_never_swallowed`（flush 必须被调用一次、
   且 export 排在 flush 之后、连接共两次）、`test_export_without_root_frame_is_skipped`。

## 6.3 双图实测（真实中文路径，走正式主入口）

| 页面 | 命令 | 设计稿 | 导出 | `Ref→Figma` | ±2px | 与冷启动基线 |
|---|---|---|---|---|---|---|
| **t3 门户** | `--route auto --tool figma` | 178 元素 / 128 文本 / 10 图 / owners 128 | **329,040 B** | **83.93 / 82.38** | 88.69 / 86.92 | **md5 完全一致**（`1ba557df…`）；基线 83.93 ✅ |
| **t1 控制台** | `--route omni-cv --tool figma` | 58 元素 / 45 文本 | **147,612 B** | **96.03 / 94.34** | 98.23 / 97.24 | **md5 完全一致**（`0d1d2c38…`）；基线 96.03 ✅ |

两页导出的 PNG 与冷启动封版脚本产出**逐字节相同**，说明主入口现在与封版路径完全等价。

## 6.4 一条必须记住的教训：像素分抓不住这类故障

| 版本 | `within30` | `within15` | 非白像素占比 | 视觉 |
|---|---|---|---|---|
| 参照 `测试3.png` | — | — | 31.60% | — |
| 修复后（329KB） | 83.93 | 82.38 | 28.15% | 完整 |
| **59KB 残图** | **84.92** | **83.69** | 24.48% | 八成空白 |

残图的分数**比正确稿还高 0.99 分**——因为原图本身大片留白，"什么都不画"在像素口径上不吃亏。
这类"结构性缺失"只能靠 ①肉眼 ②`12_design.json` 的 `returned / expected / ownerCount` 计数
（8/10/1 vs 178/138/128）发现。后续若要加自动闸门，应该在**设计稿阶段**比对
`returned / expected` 与 `ownerCount`，而不是在成品图上算像素——本轮未加（避免超范围），
建议下一轮与 t3 遮挡判定一并立项。

## 6.5 零回归

| 项目 | 结果 |
|---|---|
| 7 页冻结红线 | `13 / 6 / 10 / 14 / 9 / 3 / 6` 逐位一致 |
| 全量单测 | **1919 passed / 8 skipped / 0 failed**（198.8s，系统临时 `--basetemp`） |
| 新增单测 | 本轮 +4（flush 顺序 / 无根画板跳过 / `_rapidocr` 中文路径 / 源码级 imread 扫描） |
| `omni-cv` 重建算法 | 未改（只换读图/写图入口） |
| `--route dom` | 未改 |
