# Figma Auto Agent · UI Workbench

**版本：`3.0.0`（v3.0 系列：v3.0.0 工作台后端 → v3.0.1 前端与卷帘验收台 → v3.0.2 收官发版）**

把一张 UI 截图或一个网页 URL，自动还原为**可编辑的 Figma / Axure / SVG 原型**。
`v3.0` 在冻结的 v2.8.1 算法基线之上补齐了**局域网 Web 工作台**：单车道异步任务队列、
实时 SSE 进度、卷帘像素验收台、点赞 / 吐槽反馈闭环与一键交付。

---

## 1. 能力总览

| 路线 | 输入 | 模型消耗 | 目标工具 | 说明 |
|---|---|---|---|---|
| `hybrid` 截图复刻 | 截图（PNG/JPEG/WebP，≤20MB） | 视觉模型（三档） | `figma` / `axure` | 感知 → 接地包 → 首轮生成 → 局部闭环 → 发射；支持 `--hybrid-reuse` 零成本补发 Figma/Axure |
| `omni-cv` 纯视觉 | 截图 | 本地 CV / OmniParser | `figma` / `axure` / `svg` | 不依赖 HTML 中间稿的纯视觉路线，离线可跑 |
| `dom` 网页直出 | `http://` / `https://` URL | **零 Token** | `axure` / `figma` / `svg` | Playwright 采集真实 DOM + computed style，直接编译设计树并发射 |

**典型交付物**（每个任务目录 `output/.../out/`）：`final.html`、`12_design.json`、`13_design_ir.json`、
`prototype.rp`（Axure RP8）、`prototype.svg`、`00_screenshot.png`、`11_som.png`、
`hybrid_report.json` / `manifest.json`；工作台提供 `bundle.zip` 一键整包下载。

**三条路线的定位**
- **Axure 离手**：`--tool axure` 全程在本机离线完成，提交后可以关掉浏览器，同事无需守着 Figma。
- **Figma 宿主机准离手**：`--tool figma` 需要**宿主机打开 Figma Desktop 并运行本地插件**，插件连接
  `ws://127.0.0.1:8765` 的 Figma Bridge（`figma_bridge/code.js`，build `2026-12-13-v270-bridge-upgrade`）。
- 工作台部署在宿主机（默认 `0.0.0.0:8787`），局域网其他电脑直接浏览器访问 `http://<局域网IP>:8787`。

---

## 2. 局域网 Web 工作台快速上手

### 2.1 环境要求（务必使用 `omni` Conda 环境）

- 唯一推荐解释器：`C:/Users/lzq/.conda/envs/omni/python.exe`（Python 3.12 + `cv2 4.10` + FastAPI/uvicorn/Playwright/psutil 等已装依赖）。
- **不要使用系统 Python 3.13**：其中的 `cv2 >= 5.0` 会改变 `HoughLinesP` 返回形状，导致感知链路异常。
  工作台启动时会检测 `cv2` 版本，若 `>= 5.0` 会打印醒目中文警告（提示切换 `omni` 环境）。
- 可选前置服务：Figma Bridge（`:8765`，Figma 路线必需）、OmniParser（`:8000`，`omni-cv` 路线必需）。
  工作台顶栏实时显示两者与 LLM Key 状态；仅宿主机本机（`127.0.0.1`）可点「启动」一键拉起。

### 2.2 一键启动（Windows）

```bat
scripts\start_workbench.bat
:: 可选透传参数：
scripts\start_workbench.bat --with-bridge --port 8787
```

或 PowerShell：

```powershell
powershell -ExecutionPolicy Bypass -File scripts\start_workbench.ps1
powershell -ExecutionPolicy Bypass -File scripts\start_workbench.ps1 --with-bridge --port 8787
```

脚本按以下顺序自动定位 `omni` 解释器，**找不到时明确报错退出，绝不回退系统 Python 3.13**：
`%CONDA_PREFIX%\python.exe` → `%USERPROFILE%\.conda\envs\omni\python.exe` →
`%USERPROFILE%\miniconda3\envs\omni\python.exe` → `%USERPROFILE%\anaconda3\envs\omni\python.exe`。

### 2.3 手动启动与 CLI 参数

```bash
# 在仓库根目录执行（omni 解释器）
C:/Users/lzq/.conda/envs/omni/python.exe -m src.workbench --open-browser
# 或安装后使用 console script
figma-workbench --host 0.0.0.0 --port 8787 --data-dir output/_workbench --open-browser --with-bridge
```

| 参数 | 默认 | 环境变量 | 说明 |
|---|---|---|---|
| `--host` | `0.0.0.0` | `WORKBENCH_HOST` | 监听地址；`0.0.0.0` 即允许局域网访问 |
| `--port` | `8787` | `WORKBENCH_PORT` | 监听端口 |
| `--data-dir` | `output/_workbench` | `WORKBENCH_DATA_DIR` | 数据库 / 任务 / 上传 / 反馈数据目录 |
| `--with-bridge` | 关闭 | — | 启动前检测 `:8765`，未监听时自启 Figma Bridge 并在退出时回收自启子进程 |
| `--open-browser` | 关闭 | — | 服务就绪后自动打开 `http://127.0.0.1:<port>` |

其他环境变量：`WORKBENCH_ACCESS_TOKEN`（共享访问口令，可选）、`WORKBENCH_MAX_QUEUE`（默认 50）、
`WORKBENCH_MAX_UPLOAD_BYTES`（默认 20MB）、`WORKBENCH_ALLOW_LOCAL_PATHS=1`（仅本机回环调试允许 `image_path`）、
`WORKBENCH_ALLOW_REMOTE_SERVICE_CONTROL=1`（放开服务控制，默认仅宿主机本机）、
`WORKBENCH_FIGMA_BRIDGE_HOST/PORT`、`WORKBENCH_OMNIPARSER_URL`。

启动横幅会打印：版本号（与根 `VERSION` 单一真源）、本机地址 `http://127.0.0.1:<port>`、
局域网分享地址 `http://<LAN_IP>:<port>`、Windows 防火墙放行提示，以及 Figma 路线需宿主机打开
Figma Desktop 插件的说明。按 `Ctrl+C`（`SIGINT / SIGTERM`）优雅退出，仅回收工作台本次自启的前置子进程。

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

- **顶栏**：`Bridge :8765` / `OmniParser :8000` / `LLM` / 队列与版本号（读取 `/api/health.version`），
  10 秒轮询 + 手动刷新；右端切换明暗主题（记忆在浏览器 `localStorage`）。
- **左栏**：上段提交台（主 Tab「截图复刻」：`hybrid` 三档 / `omni-cv`，拖拽 / 点击 / `Ctrl+V` 粘贴截图；
  次 Tab「网页直出」：`dom` URL 零 Token）；下段单车道任务队列，按署名与排队位次辨认归属。
- **右栏**：动作条（状态、7 节点进度、交付按钮 `.rp` / `HTML` / `bundle.zip` / `零成本复用` / `重试` / `取消`
  与赞 / 踩按钮）→ 单行指标带 → 全幅**卷帘像素验收台**（卷帘 / 并排、适应 / 100%、拖拽分割线 0–100%）→
  底部可折叠等宽终端日志抽屉。
- 任务状态机：`queued → running(preparing → perception → r1 → loop → emit) → succeeded | failed | cancelled | interrupted`；
  服务重启时残留的 `running` 任务自动标为 `interrupted`（不会自动重跑付费任务）。
- 关键 API：`/api/health`、`/api/meta`、`/api/jobs`（提交/列表/详情/取消/重试/复用）、
   `/api/jobs/{id}/events`（SSE）、`/api/jobs/{id}/logs`、`/api/jobs/{id}/report`、
   `/api/jobs/{id}/artifacts[/path]`、`/api/jobs/{id}/bundle.zip`、`/api/jobs/{id}/feedback`、`/api/feedback`。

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

---

## 3. CLI 常用命令与三档速查

```bash
# 截图复刻（hybrid 可编辑，宿主机开 Figma 插件）
python -m src.main --image path/to/shot.png --output-dir output/run_p4 --tier medium --preset fast --tool figma

# 截图复刻（Axure 离手离线出）
python -m src.main --image path/to/shot.png --output-dir output/run_p4_ax --tier medium --preset fast --tool axure

# 零 LLM 复用已成功的 hybrid 任务，只补发另一种工具
python -m src.main --image path/to/shot.png --output-dir output/run_p4_ax2 --tool axure --hybrid-reuse

# 网页零 Token 直出
python -m src.main --route dom --url http://192.168.1.20:3000/page --output-dir output/run_dom --tool axure

# 纯视觉 omni-cv（可离线）
python -m src.main --image path/to/shot.png --output-dir output/run_cv --route omni-cv --tool svg
```

| Hybrid 档位 | 参考成本/页 | 适用场景 | 预设 | 策略 |
|---|---|---|---|---|
| `economy` | ~$0.20 | 简单页面、快速试跑 | `fast` | 关思考 + 3 次择优（~2 min） |
| `medium` | ~$0.50 | 默认均衡档 | `quality` | low 思考 + 2 次（~8 min） |
| `flagship` | ~$0.70 | 复杂版式 / 高保真 | `refine` | R1 fast + 4 轮局部闭环（更慢更稳） |

> 渠道约定：裸模型 ID 等价于 `-high`；`-low` 才是最低档；降档链严禁剥后缀。
> 详细参数以 `python -m src.main --help` 为准。

---

## 4. 冻结红线（贡献与发布前必读）

- **算法正式冻结**：`v2.8.1`（`a4e6e4c`）为最终算法基线；`v3.0` 仅做工程化封装（Web 工作台、打包、CLI、文档），
  不得改动感知、路由、渲染算法语义。
- **0 内核改动**：`src/main.py`、`src/hybrid/*`、`src/app/*`、`src/tuning/*`、`omni-cv` 核心、
  `figma_bridge/code.js`（`BRIDGE_BUILD = "2026-12-13-v270-bridge-upgrade"`）、Axure `.rp` 底层、
  `--route dom` 采集/编译语义均保持冻结。
- 严禁页面级特判、全局硬写 4px、放松 p4 文本折行护栏；严禁为凑分安装字体；严禁 `output/`、`.workbuddy/`、`.env` 入库。
- **测试/资产依赖**：`docs/v2_mentor/*`、`docs/omni_cv_route.md`、`docs/superpowers/*`、`figma_bridge.config.json`
  与 `output/` 下冻结资产不可移动或删除。

---

## 5. 发布验收命令

```bash
# 1) 全量单测（系统临时目录作为 basetemp，避免污染仓库）
python -m pytest tests -q --basetemp=%TEMP%\pytest_run -p no:cacheprovider
#    期望：2400+ passed / 8 skipped / 0 failed

# 2) v3 工作台专项测试
python -m pytest tests/v3 -q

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
  app/                    # DOM 采集/编译、渲染、桥接服务（冻结）
  tuning/                 # 调优指标与 feedback.py 读取钩子（冻结）
  workbench/              # v3.0 局域网工作台（FastAPI 后端 + 零构建静态前端）
    app.py config.py db.py events.py worker.py services.py preflight.py
    auth.py artifacts.py schemas.py feedback.py __main__.py
    static/               # index.html + styles.css + js/*.js（双主题原生 ES Modules）
scripts/
  start_workbench.bat / .ps1   # Windows 一键启动（自动定位 omni 解释器）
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
| `v3.0.2`（`VERSION 3.0.0`） | 2026-12-25 | 点赞/吐槽反馈闭环、2 处 UI 微调（去 A/B 浮标遮挡、终态隐藏重复「已结束」+ 动态版本号）、一键启动器、`pyproject.toml` 打包、README 重写与 39 份根文档归档 |
| `v3.0.1-workbench-frontend` | 2026-12-16 | 零构建双主题 App-Shell 前端、44px 极简顶栏、320px 双段侧栏、首屏卷帘像素验收台、可折叠终端日志抽屉 |
| `v3.0.0-workbench-backend` | 2026-12-16 | 局域网工作台后端 12 模块、单车道 FIFO 子进程 Worker、Preflight 防空烧、SSE / `bundle.zip` / `--hybrid-reuse` |
| `v2.8.1-perception-perf-and-gate` | 2026-12-16 | 算法冻结基线：感知复检剪枝与门禁收口 |
| `v2.x` 历史版本 | 2026-10 ~ 2026-11 | 见 [docs/archive/README.md](docs/archive/README.md) |
