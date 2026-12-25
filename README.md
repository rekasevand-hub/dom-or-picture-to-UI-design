# Figma Auto Agent · UI Workbench

**版本：`3.1.1`（v3.0 工作台系列 + v3.1.0 服务端彻底无头 Figma 交付 + v3.1.1 工作台精简与文案优化）**

把一张 UI 截图或一个网页 URL，自动还原为**可编辑的 Figma / Axure / SVG 原型**。
`v3.0` 在冻结的 v2.8.1 算法基线之上补齐了**局域网 Web 工作台**：单车道异步任务队列、
实时 SSE 进度、卷帘像素验收台、点赞 / 吐槽反馈闭环与一键交付；`v3.1.0` 起 **Figma 路线默认彻底无头**：
服务端不再依赖 `:8765`，直接产出 `.figma-plan.json`（配本地插件 1~2 秒原生落画布）与 `prototype.svg`（零插件兜底）；
Axure `--tool axure` 保持 `.rp` 产线 100% 不变。

---

## 1. 能力总览

| 路线 | 输入 | 模型消耗 | 目标工具 | 说明 |
|---|---|---|---|---|
| `hybrid` 截图复刻 | 截图（PNG/JPEG/WebP，≤20MB） | 视觉模型（三档） | `figma` / `axure` | 感知 → 接地包 → 首轮生成 → 局部闭环 → 发射；支持 `--hybrid-reuse` 零成本补发 Figma/Axure |
| `omni-cv` 纯视觉 | 截图 | 本地 CV / OmniParser | `figma` / `axure` / `svg` | 不依赖 HTML 中间稿的纯视觉路线，离线可跑 |
| `dom` 网页直出 | `http://` / `https://` URL | **零 Token** | `axure` / `figma` / `svg` | Playwright 采集真实 DOM + computed style，直接编译设计树并发射 |

**典型交付物**（每个任务目录 `output/.../out/`）：`final.html`、`12_design.json`、`13_design_ir.json`、
`prototype.rp`（Axure RP8）、`figma_plan.json`（Figma 无头导入包，`run_figma/figma_plan.json` 同源）、
`prototype.svg`、`00_screenshot.png`、`11_som.png`、`hybrid_report.json` / `manifest.json`；
工作台提供 `bundle.zip` 一键整包下载（已纳入 `figma_plan.json` 与 `prototype.svg`）。

**三条路线的定位**
- **Axure 离手**：`--tool axure` 全程在本机离线完成，提交后可以关掉浏览器，同事无需守着 Figma。
- **Figma 彻底无头（v3.1.0 默认）**：`--tool figma` 服务端不再连接 `:8765`，统一产出
  `figma_plan.json`（`schema: figma-plan/1.0`，含计划树 `ops`、图片资产 `assets`、字体请求 `fonts`）+
  `prototype.svg`。使用者在自己的电脑上把 `figma_bridge/` 打包成的轻量插件
  （build `2026-12-25-v310-headless-plan-import`，零网络 `allowedDomains: none`）导入 Figma Desktop，
  再把 `.figma-plan.json` 拖进插件窗口/选文件，1~2 秒原生落画布；不装插件或 Figma 网页版则直接拖 `prototype.svg`。
- **旧版 WS 直连桥（按需兼容）**：仍保留 `ws://127.0.0.1:8765` 的 `bridge_server` 与插件高级区；
  仅当显式设置 `WORKBENCH_FIGMA_EMITTER=legacy|auto|batch`（CLI：`--figma-emitter legacy`）或启动加
  `--with-bridge` 时才需要。
- 工作台部署在宿主机（默认 `0.0.0.0:8787`），局域网其他电脑直接浏览器访问 `http://<局域网IP>:8787`。

---

## 2. 局域网 Web 工作台快速上手

### 2.1 环境要求（务必使用 `omni` Conda 环境）

- 唯一推荐解释器：`C:/Users/lzq/.conda/envs/omni/python.exe`（Python 3.12 + `cv2 4.10` + FastAPI/uvicorn/Playwright/psutil 等已装依赖）。
- **不要使用系统 Python 3.13**：其中的 `cv2 >= 5.0` 会改变 `HoughLinesP` 返回形状，导致感知链路异常。
  工作台启动时会检测 `cv2` 版本，若 `>= 5.0` 会打印醒目中文警告（提示切换 `omni` 环境）。
- 可选前置服务：OmniParser（`:8000`，`omni-cv` 路线必需）；Figma Bridge（`:8765`）**仅旧直连桥模式需要**，
  v3.1.0 默认无头模式下不再检查也不再要求它在线。工作台顶栏实时显示 `Figma 桥接` / `OmniParser 本地挂载` / `LLM`
  与队列状态；仅宿主机本机（`127.0.0.1`）可点「启动」一键拉起所需本地服务。

### 2.2 一键启动（Windows）

```bat
scripts\start_workbench.bat
:: 可选透传参数：
scripts\start_workbench.bat --port 8787
:: 旧直连桥模式才需要：scripts\start_workbench.bat --with-bridge --port 8787
```

或 PowerShell：

```powershell
powershell -ExecutionPolicy Bypass -File scripts\start_workbench.ps1
powershell -ExecutionPolicy Bypass -File scripts\start_workbench.ps1 --port 8787
```

脚本按以下顺序自动定位 `omni` 解释器，**找不到时明确报错退出，绝不回退系统 Python 3.13**：
`%CONDA_PREFIX%\python.exe` → `%USERPROFILE%\.conda\envs\omni\python.exe` →
`%USERPROFILE%\miniconda3\envs\omni\python.exe` → `%USERPROFILE%\anaconda3\envs\omni\python.exe`。

### 2.3 手动启动与 CLI 参数

```bash
# 在仓库根目录执行（omni 解释器）
C:/Users/lzq/.conda/envs/omni/python.exe -m src.workbench --open-browser
# 或安装后使用 console script
figma-workbench --host 0.0.0.0 --port 8787 --data-dir output/_workbench --open-browser
```

| 参数 | 默认 | 环境变量 | 说明 |
|---|---|---|---|
| `--host` | `0.0.0.0` | `WORKBENCH_HOST` | 监听地址；`0.0.0.0` 即允许局域网访问 |
| `--port` | `8787` | `WORKBENCH_PORT` | 监听端口 |
| `--data-dir` | `output/_workbench` | `WORKBENCH_DATA_DIR` | 数据库 / 任务 / 上传 / 反馈数据目录 |
| `--with-bridge` | 关闭 | — | 旧直连桥模式按需启用：启动前检测 `:8765`，未监听时自启 Figma Bridge 并在退出时回收自启子进程（无头默认不需要） |
| `--open-browser` | 关闭 | — | 服务就绪后自动打开 `http://127.0.0.1:<port>` |

以上 `WORKBENCH_*` 与下方其他环境变量可直接写进仓库根目录的 `.env`（与 `src.main` 同一份 `.env`）：
优先级为 **真实环境变量 > `.env` > 默认值**；工作台启动时会自动读取 `.env`（不写 `os.environ`，不影响子进程既有口径），
`scripts\start_workbench.bat` 与 `python -m src.workbench` 均生效。

其他环境变量：`WORKBENCH_ACCESS_TOKEN`（共享访问口令，可选）、`WORKBENCH_MAX_QUEUE`（默认 50）、
`WORKBENCH_MAX_UPLOAD_BYTES`（默认 20MB）、`WORKBENCH_ALLOW_LOCAL_PATHS=1`（仅本机回环调试允许 `image_path`）、
`WORKBENCH_ALLOW_REMOTE_SERVICE_CONTROL=1`（放开服务控制，默认仅宿主机本机）、
`WORKBENCH_FIGMA_EMITTER`（默认 `plan` 无头；设 `legacy|auto|batch` 回退旧 WS 直连桥）、
`WORKBENCH_PLUGIN_DOWNLOAD_URL`（Figma 插件包 COS 下载链接；v3.1.1 起为唯一插件分发来源：未配置时 `/api/plugin/download` 返回 503，服务端不再本地打包）、
`WORKBENCH_FIGMA_BRIDGE_HOST/PORT`、`WORKBENCH_OMNIPARSER_URL`。

启动横幅会打印：版本号（与根 `VERSION` 单一真源）、本机地址 `http://127.0.0.1:<port>`、
局域网分享地址 `http://<LAN_IP>:<port>`、Windows 防火墙放行提示，以及默认无头 Figma 交付说明
（`figma_plan.json` + `prototype.svg`；`--with-bridge` 仅旧直连模式按需启用）。
按 `Ctrl+C`（`SIGINT / SIGTERM`）优雅退出，仅回收工作台本次自启的前置子进程。

### 2.4 局域网共享与防火墙

1. 宿主机以默认 `--host 0.0.0.0 --port 8787` 启动，横幅会列出 `http://<LAN_IP>:8787`。
2. 局域网同事在浏览器打开该地址即可提交任务、围观队列、卷帘验收与下载交付物。
3. Windows 首次访问被拦截时，以管理员身份放行入站 TCP 8787：

```bat
netsh advfirewall firewall add rule name="Figma Workbench" dir=in action=allow protocol=TCP localport=8787
```

4. 可选口令保护：宿主机设置 `WORKBENCH_ACCESS_TOKEN=你的口令` 后重启，界面会弹出访问口令遮罩；
   API 支持 `HttpOnly; SameSite=Lax` Cookie（`POST /api/auth/login`）或 `Authorization: Bearer <token>`。
   未配置口令时同一局域网可免密访问。

### 2.5 页面布局与工作流（极简双主题）

- **顶栏**：`Figma 桥接` / `OmniParser 本地挂载` / `LLM` / 队列与版本号（读取 `/api/health.version`，当前 `v3.1.1`），
  10 秒轮询 + 手动刷新；右端「Figma 插件」入口、明暗主题（记忆在浏览器 `localStorage`）与退出按钮。
- **左栏**：上段提交台（主 Tab「截图复刻」：复刻路线 `LLM`（提交 `route=hybrid`）/ `Omni-CV`，
  拖拽 / 点击 / `Ctrl+V` 粘贴截图；`LLM` 路线只选档位（`economy · $0.20` / `medium · $0.50 · ~2 min` /
  `flagship · $0.70 · ~3-4 min`），**v3.1.1 起已去掉「预设」下拉**，由后端按档位自动映射
  `economy → fast`、`medium → refine`、`flagship → refine`（API 显式传 `preset` 仍生效）；
  次 Tab「网页直出」：`dom` URL 零 Token；选 Figma 时显示一行克制说明，不再弹 `:8765` 离线警告）；
  下段单车道任务队列，按署名与排队位次辨认归属。
- **右栏**：动作条（状态、7 节点进度、交付按钮 `.rp` / `导入包` / `SVG` / `HTML` / `bundle.zip` /
  `零成本复用` / `重试` / `取消` 与赞 / 踩按钮；`获取 Figma 插件` 已收敛到顶栏「Figma 插件」入口）→
  单行指标带（无 Figma 导出分时不显示空 `—`，改为展示 `Figma 计划包 N ops · M 图` 体量）→ 全幅
  **卷帘像素验收台**（支持 REF / 浏览器截图 / Figma 导出 / `prototype.svg` 对照；卷帘 / 并排、适应 / 100%、
  拖拽分割线 0–100%）→ 底部可折叠等宽终端日志抽屉。
- 任务状态机：`queued → running(preparing → perception → r1 → loop → emit) → succeeded | failed | cancelled | interrupted`；
  服务重启时残留的 `running` 任务自动标为 `interrupted`（不会自动重跑付费任务）。
- 关键 API：`/api/health`、`/api/meta`、`/api/jobs`（提交/列表/详情/取消/重试/复用）、
   `/api/jobs/{id}/events`（SSE）、`/api/jobs/{id}/logs`、`/api/jobs/{id}/report`、
   `/api/jobs/{id}/artifacts[/path]`、`/api/jobs/{id}/bundle.zip`、`/api/jobs/{id}/feedback`、`/api/feedback`、
   `/api/plugin/info`、`/api/plugin/download`。

### 2.6 点赞 / 吐槽反馈闭环（团队吐槽沉淀）

- **界面入口**：任务进入终态后，右侧动作条出现一对 28px 线框图标按钮（赞 / 踩）。
  - 点赞：一键记录 `verdict="up"`，按钮反色选中并带微绿点。
  - 踩：原地弹出轻量气泡，可多选 5 个槽点标签（`布局错位`、`文字/字体异常`、`图标/图片缺失`、
    `图层难编辑`、`样式偏差`）+ 最多 500 字说明（自动经 `redaction.py` 脱敏）；再次点击可查看/修改。
- **双写落盘**：
  - SQLite `workbench.db::job_feedback` 表（支持同一任务覆盖更新，旧库自动建表迁移）；
  - 追加写入 `output/_workbench/feedback.jsonl`（每行一条 JSON，历史保留，同一 `sha256` 以最后一条为准）。
- **如何查看团队吐槽数据**：
  ```powershell
  # 1) 直接看落盘文件（JSONL，一行一条）
  Get-Content output\_workbench\feedback.jsonl -Encoding UTF8
  # 2) 通过 API 查看最近 100 条（如开启口令需带 Cookie 或 Bearer）
  Invoke-RestMethod http://127.0.0.1:8787/api/feedback?limit=100 | ConvertTo-Json -Depth 6
  # 3) 让调优侧直接读取为权重表（sha256 -> 最后一条记录）
  python -c "from src.tuning.feedback import read_feedback, sample_weights; f=read_feedback('output/_workbench/feedback.jsonl'); print(len(f), sample_weights(path='output/_workbench/feedback.jsonl'))"
  ```
- **JSONL 字段**（严格兼容 `src/tuning/feedback.py::read_feedback()`）：
  ```json
  {"sha256":"<输入截图真实 sha256；URL 任务为规范化 URL 的 sha256>","verdict":"down",
   "tags":["布局错位","图层难编辑"],"note":"卡片间距需要再对齐","profile_id":"default",
   "ts":"2026-12-25T16:30:00+08:00","job_id":"…","route":"dom","tool":"axure",
   "tier":null,"preset":null,"submitted_by":"验收-八哥"}
  ```
  `feedback.jsonl` 位于 `output/` 下，天然不入 Git；`src/tuning/feedback.py` 的 `read_feedback()`
  可直接解析（`up` 权重 0.5 / `down` 权重 1.5）。

### 2.7 Figma 无头交付与本地插件（v3.1.0）

- **服务端彻底无头**：`--tool figma` 在 `dom / hybrid / omni-cv` 三条路线均默认走 `FIGMA_EMITTER=plan`，
  零 `:8765` 连接，一次产出两个交付物：
  - `figma_plan.json`（`schema: "figma-plan/1.0"`，含 `bridge_build / design_name / canvas / stats / assets / fonts / ops`；
    `hybrid` 落在 `run_figma/figma_plan.json`，`dom / omni-cv` 落在 `out/figma_plan.json`）；
  - `prototype.svg`（同源 `SVGMockAdapter` 一次渲染，零插件兜底，图片已内嵌 data URI）。
  中途的 DOM 编译仍复用既有 `src.main --route dom --tool figma` 子进程（零 LLM），
  工作台 Worker 只为 `tool == "figma"` 注入 `FIGMA_EMITTER=plan`；`--hybrid-reuse` 补发 Figma 同样无头。
- **本地插件包**：`figma_bridge/`（`manifest.id` 保持 `ui-reconstruct-bridge-wb`、`allowedDomains: ["none"]` 零网络，
  `BRIDGE_BUILD = "2026-12-25-v310-headless-plan-import"`）。打包：
  ```bat
  python scripts\build_figma_plugin.py --out output\_v310_headless_figma\plugin_dist
  rem 产物：figma-workbench-plugin-2026-12-25-v310-headless-plan-import.zip
  rem 根目录含 manifest.json / code.js / ui.html / README.txt（3 步导入指南）
  ```
- **COS 分发（v3.1.1 起仅此一条路）**：把 zip 上传腾讯云 COS 后（离线打包脚本 `scripts/build_figma_plugin.py` 保留，
  供管理员打包上传）设置 `WORKBENCH_PLUGIN_DOWNLOAD_URL=https://<cos>/figma-workbench-plugin-....zip`；
  - `/api/plugin/info`：已配置返回 `configured: true, source: "cos", download_url: <url>`；未配置返回
    `configured: false, source: "unconfigured", download_url: null`（不再打包、不返回本地回退链接），
    并附 `bridge_build / filename / import_steps`；
  - `/api/plugin/download`：已配置时 `302` 重定向到 COS；未配置时直接 `503` 并提示
    「未配置插件 COS 下载地址（WORKBENCH_PLUGIN_DOWNLOAD_URL）」，**服务端绝不实时打包**；
  - 前端顶栏「Figma 插件」入口弹出引导卡片（build、3 步说明、Desktop 专用提示）：已配置展示 COS 下载按钮，
    未配置时按钮置灰并提示在 `.env` 配置 `WORKBENCH_PLUGIN_DOWNLOAD_URL`。
- **三步导入（用户侧）**：
  1. 解压插件 zip 到一个新目录 → 打开 **Figma Desktop**（仅桌面版；Figma 网页版请直接把 `prototype.svg` 拖入画布）；
  2. 菜单 `Plugins → Development → Import plugin from manifest...`，选择目录内 `manifest.json`；
  3. 运行插件，点击「导入 Figma 计划包（.figma-plan.json）」（拖拽或点选文件，零网络），1~2 秒原生落画布。
  插件内部按既有 WS 批次物化的完全相同顺序调用 `uploadImageAssets → preloadFonts → planChunk(≤96KiB) → materializePlan`，
  节点渲染/字体/阴影/布局语义 0 改动；若菜单仍显示旧插件，先删除旧版再重新导入（防 `manifest.id` 路径缓存），
  插件窗口底部显示当前 build 号供核对。
- **旧直连桥兼容**：CLI 默认仍 `--figma-emitter auto`；需要 WS 直连时显式传
  `WORKBENCH_FIGMA_EMITTER=legacy`（或 `--figma-emitter legacy --with-bridge`），插件的高级折叠区保留原 Bridge URL/Token 连接。

---

## 3. CLI 常用命令与三档速查

```bash
# 截图复刻（hybrid 可编辑；默认无头产出 figma_plan.json + prototype.svg，无需 :8765）
python -m src.main --image path/to/shot.png --output-dir output/run_p4 --tier medium --preset fast --tool figma
# 显式指定无头发射器（等价于环境变量 FIGMA_EMITTER=plan）
python -m src.main --image path/to/shot.png --output-dir output/run_p4 --tier medium --preset fast --tool figma --figma-emitter plan
# 旧 WS 直连桥模式（需要宿主机 bridge_server + 插件在线）
python -m src.main --image path/to/shot.png --output-dir output/run_p4 --tool figma --figma-emitter legacy

# 截图复刻（Axure 离手离线出）
python -m src.main --image path/to/shot.png --output-dir output/run_p4_ax --tier medium --preset fast --tool axure

# 零 LLM 复用已成功的 hybrid 任务，只补发另一种工具
python -m src.main --image path/to/shot.png --output-dir output/run_p4_ax2 --tool axure --hybrid-reuse

# 网页零 Token 直出（Axure .rp / Figma 无头计划包）
python -m src.main --route dom --url http://192.168.1.20:3000/page --output-dir output/run_dom --tool axure
FIGMA_EMITTER=plan python -m src.main --route dom --url http://192.168.1.20:3000/page --output-dir output/run_dom_fig --tool figma

# 纯视觉 omni-cv（可离线）
python -m src.main --image path/to/shot.png --output-dir output/run_cv --route omni-cv --tool svg
```

| Hybrid 档位 | 参考成本/页 | 适用场景 | 预设 | 策略 |
|---|---|---|---|---|
| `economy` | ~$0.20 | 简单页面、快速试跑 | `fast` | 关思考 + 3 次择优（~2 min） |
| `medium` | ~$0.50 | 默认均衡档 | `quality` | low 思考 + 2 次（~8 min） |
| `flagship` | ~$0.70 | 复杂版式 / 高保真 | `refine` | R1 fast + 4 轮局部闭环（更慢更稳） |

> 工作台提交台（v3.1.1 起）不再显示「预设」下拉：未显式传 `hybrid_preset` / `preset` 时由后端按档位自动映射
> `economy → fast`、`medium → refine`、`flagship → refine`（未给档位按 `medium → refine`）；外部 API 显式传 `preset` 仍按原值生效。
> 渠道约定：裸模型 ID 等价于 `-high`；`-low` 才是最低档；降档链严禁剥后缀。
> 详细参数以 `python -m src.main --help` 为准。

---

## 4. 冻结红线（贡献与发布前必读）

- **算法正式冻结**：`v2.8.1`（`a4e6e4c`）为最终算法基线；`v3.0/v3.1` 仅做工程化封装（Web 工作台、打包、CLI、文档、
  无头发射），不得改动感知、路由、渲染算法语义。
- **0 内核改动**：`src/hybrid/{perception_repair,loop,protocol,ruler,tiers}.py`、`src/hybrid/core.py` 非 emit 段、
  `src/tuning/*`、`omni-cv` 核心、Axure `.rp` 底层、`--route dom` 采集/编译语义保持冻结。
  `v3.1.0` 受控解冻仅限：新增 `figma_plan_adapter.py`（离线落盘，复用 `FigmaBatchAdapter` 收集器）、
  `main.py` 的 `--figma-emitter plan` 枚举、`hybrid` 发射段 plan 分支、`figma_bridge/` 本地导入入口与 build 号
  （`BRIDGE_BUILD = "2026-12-25-v310-headless-plan-import"`）；`code.js` 既有
  `createFrame / createText / createRectangle / createClipFrame / applyEffects / resolveFont / uploadImageAssets /
  preloadFonts / planChunk / materializePlan` 内部实现 **0 改动**。
- 严禁页面级特判、全局硬写 4px、放松 p4 文本折行护栏；严禁为凑分安装字体；严禁 `output/`、`.workbuddy/`、`.env` 入库。
- **测试/资产依赖**：`docs/v2_mentor/*`、`docs/omni_cv_route.md`、`docs/superpowers/*`、`figma_bridge.config.json`
  与 `output/` 下冻结资产不可移动或删除。

---

## 5. 发布验收命令

```bash
# 1) 全量单测（系统临时目录作为 basetemp，避免污染仓库）
python -m pytest tests -q --basetemp=%TEMP%\pytest_run -p no:cacheprovider
#    期望：2431+ passed / 8 skipped / 0 failed

# 2) v3 工作台专项测试
python -m pytest tests/v3 -q
#    含 tests/v3/test_v310_headless_figma.py（无头计划包/SVG、/api/plugin/*、插件 zip 验真）

# 2.1) Figma 本地插件 zip（产物写 output/_v310_headless_figma/plugin_dist/，不入库）
python scripts/build_figma_plugin.py

# 3) Wheel 打包（产物写到 output/_v302_release/dist/，不入库）
python -m pip wheel --no-deps --no-build-isolation -w output/_v302_release/dist .
#    校验 wheel 内含 src/workbench/static/index.html、styles.css、js/app.js 与双入口 entry_points.txt

# 4) 7 页冻结红线重放（仓库本地已备冻结重放脚本，输出目录不入库）
python output/_v21_redline.py
#    期望：frames: 13/6/10/14/9/3/6，elements: 173/141/158/168/87/47/62，redline: PASS

# 5) 8 页真实 REF 原图零 Token 感知审计（本地离线）
python scripts/audit_perception_ref.py --out output/_v302_release/audit_ref ^
  --item p4="C:/Users/lzq/OneDrive/图片/测试4.png" --item p5="C:/Users/lzq/OneDrive/图片/测试5.png" ^
  --item p6="C:/Users/lzq/OneDrive/图片/测试6.png" --item t3="C:/Users/lzq/OneDrive/图片/测试3.png" ^
  --item t7="C:/Users/lzq/OneDrive/图片/测试7.png" --item t8="C:/Users/lzq/OneDrive/图片/测试8.png" ^
  --item t9="C:/Users/lzq/OneDrive/图片/测试9.png" --item t10="C:/Users/lzq/OneDrive/图片/测试10.png"
#    期望：全部 repair_s <= 15.0s，8/8 硬反例检查 OK
```

---

## 6. 目录结构

```
src/
  main.py                 # 既有 CLI 入口（冻结，38 参数，100% 向后兼容）
  hybrid/                 # hybrid 截图复刻算法（冻结）
  app/                    # DOM 采集/编译、渲染、桥接服务（冻结；v3.1 新增 figma_plan_adapter 离线计划包）
  tuning/                 # 调优指标与 feedback.py 读取钩子（冻结）
  workbench/              # v3.0 局域网工作台（FastAPI 后端 + 零构建静态前端）
    app.py config.py db.py events.py worker.py services.py preflight.py
    auth.py artifacts.py schemas.py feedback.py plugin_package.py __main__.py
    static/               # index.html + styles.css + js/*.js（双主题原生 ES Modules）
scripts/
  start_workbench.bat / .ps1   # Windows 一键启动（自动定位 omni 解释器）
  build_figma_plugin.py        # Figma 本地插件 zip 打包（纯标准库，含 README 导入指南）
  audit_perception_ref.py      # 8 页 REF 原图零 Token 审计 CLI
docs/
  omni_cv_route.md        # omni-cv 路线说明（冻结资产）
  v2_mentor/ superpowers/ # 历史导师包与过程资料（测试依赖，勿动）
  archive/README.md       # 39 份历史根文档索引（HANDOFF / REPORT / DESIGN / DISTILL / NOTES）
```

**更多文档**
- 历史文档索引：[docs/archive/README.md](docs/archive/README.md)
- omni-cv 路线：[docs/omni_cv_route.md](docs/omni_cv_route.md)
- 反馈读取协议：`src/tuning/feedback.py`（`read_feedback` / `sample_weights`）

## 7. 版本线

| 版本 | 日期 | 内容 |
|---|---|---|
| `v3.1.1`（`feat/v311-workbench-ui-polish`） | 2026-12-25 | 工作台精简与文案优化：插件仅走 COS（未配置 503、去掉本地实时打包）；顶栏 `Figma 桥接` / `OmniParser 本地挂载`、路线 `LLM`（route 仍 hybrid）；移除预设下拉、档位整行展示并自动映射 `economy→fast / medium·flagship→refine`；交付栏简化（去重复「获取 Figma 插件」、`导入包 / SVG / bundle.zip`）；`VERSION 3.1.1` |
| `v3.1.1-workbench-dotenv`（`9968eac`） | 2026-12-25 | 工作台配置只读兜底读取根 `.env`（真实环境变量 > `.env` > 默认值，不写 `os.environ`）；`.env.example` 补 `WORKBENCH_*` 段 |
| `v3.1.0`（`feat/v310-headless-figma-delivery`） | 2026-12-25 | 服务端彻底无头 Figma 交付：`--figma-emitter plan` 落盘 `figma_plan.json` + `prototype.svg`；`figma_bridge/` 本地导入入口（`import-local-plan`，复用物化核心）；`scripts/build_figma_plugin.py` + `/api/plugin/info\|download`（COS 优先/本地兜底）；工作台默认 `WORKBENCH_FIGMA_EMITTER=plan` 不再卡 `:8765`；交付栏/卷帘/插件引导弹层 |
| `v3.0.2`（`VERSION 3.0.0`） | 2026-12-25 | 点赞/吐槽反馈闭环、2 处 UI 微调（去 A/B 浮标遮挡、终态隐藏重复「已结束」+ 动态版本号）、一键启动器、`pyproject.toml` 打包、README 重写与 39 份根文档归档 |
| `v3.0.1-workbench-frontend` | 2026-12-16 | 零构建双主题 App-Shell 前端、44px 极简顶栏、320px 双段侧栏、首屏卷帘像素验收台、可折叠终端日志抽屉 |
| `v3.0.0-workbench-backend` | 2026-12-16 | 局域网工作台后端 12 模块、单车道 FIFO 子进程 Worker、Preflight 防空烧、SSE / `bundle.zip` / `--hybrid-reuse` |
| `v2.8.1-perception-perf-and-gate` | 2026-12-16 | 算法冻结基线：感知复检剪枝与门禁收口 |
| `v2.x` 历史版本 | 2026-10 ~ 2026-11 | 见 [docs/archive/README.md](docs/archive/README.md) |
