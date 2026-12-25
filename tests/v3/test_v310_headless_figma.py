"""v3.1.0 服务端彻底无头 Figma 交付测试（零 LLM / 不依赖 :8765）。

覆盖：
- FigmaPlanAdapter：零 bridge 配置 / 零 websocket 产出 figma_plan.json + prototype.svg（schema / assets / fonts / ops）；
- adapter_factory plan 分支 + RenderingController supports_export_png 门禁；
- 无 :8765 下 `dom --tool figma` 与 `hybrid --hybrid-reuse`（本地 p4 产物零 LLM 复用）真实 CLI 全通；
- `/api/plugin/info` & `/api/plugin/download`（COS 重定向 + 本地实时打包兜底）、`/api/health` / `/api/meta` 无头字段；
- `scripts/build_figma_plugin.py` zip 验真（manifest id / allowedDomains none / README / build 号 / 确定性 sha256）；
- artifacts 新角色（figma_plan / run_figma/prototype.svg）、bundle.zip 纳入与 result_summary.figma_plan；
- worker.build_engine_env 为 tool=figma 注入 FIGMA_EMITTER=plan；
- 插件端本地导入 Node 行为测试（tests/bridge/test_v310_local_plan_import.js）。
"""

from __future__ import annotations

import base64
import hashlib
import io
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from fastapi.testclient import TestClient

from src.workbench.app import create_app
from src.workbench.config import PROJECT_ROOT, WorkbenchConfig
from src.workbench.plugin_package import (
    build_plugin_zip_bytes,
    plugin_build_info,
    read_bridge_build,
)

TINY_PNG_B64 = (
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
)
EXPECTED_BRIDGE_BUILD = "2026-12-25-v310-headless-plan-import"


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _fixture_design() -> dict:
    return {
        "canvas": {"width": 320, "height": 200, "background": "#ffffff"},
        "_meta": {"title": "v310 headless fixture"},
        "elements": [
            {
                "id": "root",
                "type": "container",
                "name": "Root",
                "x": 0,
                "y": 0,
                "width": 320,
                "height": 200,
                "style": {"fillColor": "#ffffff"},
            },
            {
                "id": "title",
                "type": "text",
                "name": "Title",
                "x": 16,
                "y": 16,
                "width": 200,
                "height": 24,
                "text": "Hello 世界",
                "fontFamily": "Arial",
                "fontSize": 16,
                "fontWeight": 400,
                "textColor": "#111111",
                "style": {"fontFamily": "Arial", "fontSize": 16, "fontWeight": 400, "textColor": "#111111"},
            },
            {
                "id": "pic",
                "type": "image",
                "name": "Pic",
                "x": 16,
                "y": 64,
                "width": 32,
                "height": 32,
                "imageBase64": TINY_PNG_B64,
                "style": {},
            },
        ],
    }


class FigmaPlanAdapterTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="v310_plan_"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)

    def test_plan_adapter_zero_config_zero_network_writes_plan_and_svg(self) -> None:
        from src.app.services.rendering.figma_plan_adapter import FigmaPlanAdapter

        out_dir = self.tmp / "out"
        # 不存在的 FIGMA_BRIDGE_CONFIG + 禁止 socket 连接：证明零配置、零网络依赖
        with mock.patch.dict(os.environ, {"FIGMA_BRIDGE_CONFIG": str(self.tmp / "missing.json")}):
            with mock.patch("socket.create_connection", side_effect=AssertionError("no network allowed")):
                adapter = FigmaPlanAdapter(out_dir)
                self.assertFalse(adapter.supports_export_png)
                adapter.connect()
                adapter.render_design(_fixture_design())

        plan_path = out_dir / "figma_plan.json"
        svg_path = out_dir / "prototype.svg"
        self.assertTrue(plan_path.is_file())
        self.assertTrue(svg_path.is_file())
        plan = json.loads(plan_path.read_text(encoding="utf-8"))
        self.assertEqual(plan["schema"], "figma-plan/1.0")
        self.assertEqual(plan["bridge_build"], EXPECTED_BRIDGE_BUILD)
        self.assertEqual(plan["bridge_build"], read_bridge_build(PROJECT_ROOT))
        self.assertEqual(plan["canvas"], {"width": 320, "height": 200})
        self.assertIsInstance(plan["design_name"], str)
        self.assertTrue(plan["ops"])
        ops_kinds = {op["op"] for op in plan["ops"]}
        self.assertTrue({"create_frame", "create_text", "create_image"} <= ops_kinds, ops_kinds)
        self.assertEqual(plan["stats"]["ops"], len(plan["ops"]))
        self.assertEqual(plan["stats"]["images"], 1)
        self.assertEqual(plan["stats"]["fonts"], len(plan["fonts"]))
        expected_sha = hashlib.sha256(base64.b64decode(TINY_PNG_B64)).hexdigest()
        self.assertIn(expected_sha, plan["assets"])
        self.assertEqual(plan["assets"][expected_sha], TINY_PNG_B64)
        self.assertTrue(any("Arial" in str(font.get("family")) for font in plan["fonts"]))
        image_ops = [op for op in plan["ops"] if op["op"] == "create_image"]
        self.assertEqual(image_ops[0]["params"]["imageHashRef"], expected_sha)
        svg_text = svg_path.read_text(encoding="utf-8")
        self.assertTrue(svg_text.lstrip().startswith("<?xml"))
        self.assertIn("<svg", svg_text)
        self.assertIn("data:image/png;base64,", svg_text)
        self.assertEqual(adapter.batch_metrics.get("mode"), "plan")
        self.assertEqual(adapter.plan_stats["images"], 1)
        self.assertGreater(adapter.plan_stats["planBytes"], 0)
        self.assertGreater(adapter.plan_stats["svgBytes"], 0)
        # native audit 同源计数（文本/图片）仍可读
        self.assertEqual(adapter.last_native_render_report.get("status"), "pass")

    def test_factory_and_rendering_controller_plan_mode_skips_export_hook(self) -> None:
        from src.app.controllers.rendering_controller import RenderingController
        from src.app.services.rendering.adapter_factory import build_adapter
        from src.app.services.rendering.figma_plan_adapter import FigmaPlanAdapter

        out_dir = self.tmp / "controller_out"
        cfg = SimpleNamespace(
            figma_emitter="plan",
            output_dir=out_dir,
            svg_font_stack=None,
            delivery_profile="legacy",
            figma_bridge_url="ws://127.0.0.1:1",
        )
        adapter = build_adapter("figma", cfg)
        self.assertIsInstance(adapter, FigmaPlanAdapter)
        with mock.patch("socket.create_connection", side_effect=AssertionError("no network allowed")):
            RenderingController(cfg).render(_fixture_design(), "figma")
        self.assertTrue((out_dir / "figma_plan.json").is_file())
        self.assertTrue((out_dir / "prototype.svg").is_file())
        self.assertFalse((out_dir / "figma" / "export.png").exists())

    def test_build_engine_env_injects_figma_emitter_only_for_figma(self) -> None:
        from src.workbench.worker import build_engine_env

        cfg = WorkbenchConfig(data_dir=self.tmp / "data")
        self.assertEqual(cfg.figma_emitter, "plan")
        env = build_engine_env({"tool": "figma"}, cfg, base_env={"KEEP": "1"})
        self.assertEqual(env["FIGMA_EMITTER"], "plan")
        self.assertEqual(env["PYTHONUNBUFFERED"], "1")
        self.assertEqual(env["KEEP"], "1")
        env_ax = build_engine_env({"tool": "axure"}, cfg, base_env={"FIGMA_EMITTER": "batch"})
        self.assertEqual(env_ax["FIGMA_EMITTER"], "batch")
        legacy = WorkbenchConfig(data_dir=self.tmp / "data2", figma_emitter="legacy")
        self.assertEqual(build_engine_env({"tool": "figma"}, legacy, base_env={})["FIGMA_EMITTER"], "legacy")
        ws_alias = WorkbenchConfig(data_dir=self.tmp / "data3", figma_emitter="ws")
        self.assertEqual(ws_alias.figma_emitter, "legacy")
        self.assertFalse(ws_alias.figma_headless)
        bad = WorkbenchConfig(data_dir=self.tmp / "data4", figma_emitter="nonsense")
        self.assertEqual(bad.figma_emitter, "plan")


class HeadlessCliTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="v310_cli_"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)

    def test_main_help_exposes_plan_emitter(self) -> None:
        result = subprocess.run(
            [sys.executable, "-m", "src.main", "--help"],
            cwd=str(PROJECT_ROOT),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=60,
        )
        self.assertEqual(result.returncode, 0)
        self.assertIn("--figma-emitter", result.stdout)
        self.assertIn("plan", result.stdout)

    def test_dom_tool_figma_headless_without_bridge(self) -> None:
        page = self.tmp / "page.html"
        page.write_text(
            """<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8"><title>v310 headless smoke</title>
<style>
  body{margin:0;font-family:Arial,"Microsoft YaHei",sans-serif;background:#f5f7fb;color:#1f2937}
  header{height:60px;background:#101114;color:#fafafa;display:flex;align-items:center;padding:0 32px;gap:24px}
  header .logo{font-size:17px;font-weight:700}
  header nav{display:flex;gap:18px;font-size:13px;color:#a1a1aa}
  main{width:960px;margin:28px auto;background:#fff;border:1px solid #d7deea;border-radius:10px;padding:26px}
  h1{margin:0 0 10px;font-size:28px}
  p{font-size:14px;line-height:1.7}
  .row{display:flex;gap:12px;margin-top:18px}
  .card{flex:1;border:1px solid #e2e8f0;border-radius:8px;padding:14px;background:#fbfdff}
  button{background:#2563eb;color:#fff;border:0;border-radius:6px;padding:9px 16px;font-size:14px}
  input{border:1px solid #cbd5e1;border-radius:6px;padding:9px 12px;font-size:14px}
</style></head>
<body>
<header><div class="logo">Workbench Headless Smoke</div><nav><span>总览</span><span>项目</span><span>数据集</span><span>设置</span></nav></header>
<main>
  <h1>服务端无头 Figma 交付冒烟</h1>
  <p>这是一张用于验证 v3.1.0 无头计划包与 SVG 双产出的本地测试页面，全程不连接 :8765。</p>
  <div class="row">
    <div class="card"><h2>计划包</h2><p>figma_plan.json 与批次物化同源。</p></div>
    <div class="card"><h2>SVG 兜底</h2><p>prototype.svg 可直接拖入 Figma。</p></div>
    <div class="card"><h2>零 Token</h2><p>DOM 直出无需模型调用。</p></div>
  </div>
  <div class="row" style="align-items:center"><input value="请输入项目名称" aria-label="项目名称"><button>开始生成</button></div>
</main>
</body></html>""",
            encoding="utf-8",
        )
        out_dir = self.tmp / "dom_figma"
        env = os.environ.copy()
        env["FIGMA_EMITTER"] = "plan"
        env["FIGMA_BRIDGE_URL"] = f"ws://127.0.0.1:{_free_port()}"
        env["PYTHONUNBUFFERED"] = "1"
        result = subprocess.run(
            [
                sys.executable,
                "-u",
                "-m",
                "src.main",
                "--url",
                page.resolve().as_uri(),
                "--route",
                "dom",
                "--tool",
                "figma",
                "--output-dir",
                str(out_dir),
            ],
            cwd=str(PROJECT_ROOT),
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=180,
        )
        self.assertEqual(result.returncode, 0, f"stdout={result.stdout[-1500:]}\nstderr={result.stderr[-1500:]}")
        plan_path = out_dir / "figma_plan.json"
        svg_path = out_dir / "prototype.svg"
        self.assertTrue(plan_path.is_file())
        self.assertTrue(svg_path.is_file())
        self.assertTrue((out_dir / "12_design.json").is_file())
        self.assertTrue((out_dir / "manifest.json").is_file())
        self.assertTrue((out_dir / "00_screenshot.png").is_file())
        self.assertFalse((out_dir / "figma" / "export.png").exists())
        plan = json.loads(plan_path.read_text(encoding="utf-8"))
        self.assertEqual(plan["schema"], "figma-plan/1.0")
        self.assertEqual(plan["bridge_build"], EXPECTED_BRIDGE_BUILD)
        self.assertEqual(plan["stats"]["ops"], len(plan["ops"]))
        self.assertGreater(plan["stats"]["ops"], 0)
        self.assertIn("figma plan ->", result.stderr + result.stdout)
        self.assertIn("prototype.svg", result.stderr + result.stdout)

    def test_hybrid_reuse_p4_headless_plan_without_bridge(self) -> None:
        source_dir = PROJECT_ROOT / "output" / "_v280_upstream" / "flagship" / "p4"
        image_path = Path("C:/Users/lzq/OneDrive/图片/测试4.png")
        if not (source_dir / "grounding_pack.json").is_file() or not image_path.is_file():
            self.skipTest("p4 复用样本或原始截图不在本机")
        out_dir = self.tmp / "reuse_p4"
        out_dir.mkdir(parents=True, exist_ok=True)
        for name in ("grounding_pack.json", "hybrid_report.json", "final.html"):
            shutil.copy2(source_dir / name, out_dir / name)
        assets_src = source_dir / "assets"
        if assets_src.is_dir():
            shutil.copytree(assets_src, out_dir / "assets", dirs_exist_ok=True)
        env = os.environ.copy()
        env["FIGMA_EMITTER"] = "plan"
        env["FIGMA_BRIDGE_URL"] = f"ws://127.0.0.1:{_free_port()}"
        env["PYTHONUNBUFFERED"] = "1"
        result = subprocess.run(
            [
                sys.executable,
                "-u",
                "-m",
                "src.main",
                "--route",
                "hybrid",
                "--tool",
                "figma",
                "--image",
                str(image_path),
                "--output-dir",
                str(out_dir),
                "--hybrid-preset",
                "fast",
                "--tier",
                "medium",
                "--hybrid-reuse",
            ],
            cwd=str(PROJECT_ROOT),
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=240,
        )
        self.assertEqual(result.returncode, 0, f"stdout={result.stdout[-1500:]}\nstderr={result.stderr[-1500:]}")
        self.assertIn("[hybrid] figma(plan)=0", result.stdout)
        plan_path = out_dir / "run_figma" / "figma_plan.json"
        svg_path = out_dir / "run_figma" / "prototype.svg"
        self.assertTrue(plan_path.is_file())
        self.assertTrue(svg_path.is_file())
        self.assertFalse((out_dir / "run_figma" / "figma" / "export.png").exists())
        report = json.loads((out_dir / "hybrid_report.json").read_text(encoding="utf-8"))
        export = (report.get("emit") or {}).get("figma_export") or {}
        self.assertEqual(export.get("mode"), "plan")
        self.assertEqual(export.get("exit"), 0)
        self.assertEqual(export.get("plan_path"), "run_figma/figma_plan.json")
        self.assertEqual(export.get("svg_path"), "run_figma/prototype.svg")
        self.assertGreater(export.get("plan_bytes", 0), 0)
        self.assertGreater(export.get("svg_bytes", 0), 0)
        self.assertIsNone((report.get("emit") or {}).get("figma_vs_ref"))
        self.assertIsNone((report.get("emit") or {}).get("figma_vs_browser"))
        self.assertIsNotNone((report.get("emit") or {}).get("quality"))
        plan = json.loads(plan_path.read_text(encoding="utf-8"))
        self.assertEqual(plan["schema"], "figma-plan/1.0")
        self.assertEqual(plan["stats"]["ops"], len(plan["ops"]))
        self.assertGreater(plan["stats"]["ops"], 50)
        self.assertTrue(plan["fonts"])
        svg_text = svg_path.read_text(encoding="utf-8")
        self.assertIn("<svg", svg_text)


class PluginAndWorkbenchTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="v310_plugin_"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)

    def _base_cfg(self, **overrides) -> WorkbenchConfig:
        defaults = dict(
            host="127.0.0.1",
            port=_free_port(),
            data_dir=self.tmp / "data",
            figma_bridge_host="127.0.0.1",
            figma_bridge_port=_free_port(),
            omniparser_url=f"http://127.0.0.1:{_free_port()}",
        )
        defaults.update(overrides)
        return WorkbenchConfig(**defaults)

    def test_build_script_zip_contents_and_determinism(self) -> None:
        out_dir = self.tmp / "dist"
        result = subprocess.run(
            [sys.executable, "scripts/build_figma_plugin.py", "--out", str(out_dir)],
            cwd=str(PROJECT_ROOT),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=60,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        zips = list(out_dir.glob("*.zip"))
        self.assertEqual(len(zips), 1)
        zip_path = zips[0]
        self.assertEqual(zip_path.name, f"figma-workbench-plugin-{EXPECTED_BRIDGE_BUILD}.zip")
        self.assertIn("sha256=", result.stdout)
        with zipfile.ZipFile(zip_path) as archive:
            names = set(archive.namelist())
            self.assertEqual(names, {"manifest.json", "code.js", "ui.html", "README.txt"})
            manifest = json.loads(archive.read("manifest.json").decode("utf-8"))
            self.assertEqual(manifest["id"], "ui-reconstruct-bridge-wb")
            self.assertEqual(manifest["name"], "UI Workbench Bridge (2026-12-25)")
            self.assertEqual(manifest["networkAccess"]["allowedDomains"], ["none"])
            self.assertEqual(manifest["main"], "code.js")
            self.assertEqual(manifest["ui"], "ui.html")
            code = archive.read("code.js").decode("utf-8")
            self.assertIn(f'BRIDGE_BUILD = "{EXPECTED_BRIDGE_BUILD}"', code)
            self.assertIn("handleImportLocalPlan", code)
            self.assertIn("import-local-plan", code)
            ui = archive.read("ui.html").decode("utf-8")
            for element_id in ("bridge-url", "plugin-token", "save-connect", "status", "error"):
                self.assertIn(f'id="{element_id}"', ui)
            for new_id in ("plan-file", "plan-dropzone", "local-status", "local-result", "plugin-build"):
                self.assertIn(f'id="{new_id}"', ui)
            readme = archive.read("README.txt").decode("utf-8")
            self.assertIn("Import plugin from manifest", readme)
            self.assertIn(EXPECTED_BRIDGE_BUILD, readme)
            self.assertIn("Figma Desktop", readme)
        # 确定性：连续两次打包 sha256 一致
        data1, meta1 = build_plugin_zip_bytes(PROJECT_ROOT)
        data2, meta2 = build_plugin_zip_bytes(PROJECT_ROOT)
        self.assertEqual(data1, data2)
        self.assertEqual(meta1["sha256"], meta2["sha256"])
        self.assertEqual(meta1["sha256"], hashlib.sha256(zip_path.read_bytes()).hexdigest())

    def test_plugin_endpoints_local_fallback_and_cos_redirect(self) -> None:
        cfg = self._base_cfg()
        app = create_app(cfg)
        with TestClient(app, client=("127.0.0.1", 50000)) as client:
            info_resp = client.get("/api/plugin/info")
            self.assertEqual(info_resp.status_code, 200)
            info = info_resp.json()
            self.assertEqual(info["bridge_build"], EXPECTED_BRIDGE_BUILD)
            self.assertEqual(info["filename"], f"figma-workbench-plugin-{EXPECTED_BRIDGE_BUILD}.zip")
            self.assertEqual(info["download_url"], "/api/plugin/download")
            self.assertEqual(info["local_url"], "/api/plugin/download")
            self.assertEqual(info["source"], "local")
            self.assertEqual(info["allowed_domains"], "none")
            self.assertTrue(info["desktop_only"])
            self.assertEqual(len(info["import_steps"]), 3)
            self.assertGreater(info["size"], 0)
            self.assertEqual(len(info["sha256"]), 64)

            dl = client.get("/api/plugin/download", follow_redirects=False)
            self.assertEqual(dl.status_code, 200)
            self.assertIn("application/zip", dl.headers.get("content-type", ""))
            self.assertIn(
                f'filename="figma-workbench-plugin-{EXPECTED_BRIDGE_BUILD}.zip"',
                dl.headers.get("content-disposition", ""),
            )
            expected_bytes, _ = build_plugin_zip_bytes(PROJECT_ROOT)
            self.assertEqual(dl.content, expected_bytes)
            self.assertEqual(hashlib.sha256(dl.content).hexdigest(), info["sha256"])
            with zipfile.ZipFile(io.BytesIO(dl.content)) as archive:
                self.assertIn("manifest.json", archive.namelist())

            health = client.get("/api/health").json()
            self.assertIs(health["figma_headless"], True)
            self.assertEqual(health["figma_emitter"], "plan")
            self.assertEqual(health["figma_plugin"]["source"], "local")
            self.assertEqual(health["figma_plugin"]["download_url"], "/api/plugin/download")
            meta = client.get("/api/meta").json()
            self.assertIs(meta["figma_headless"], True)
            self.assertEqual(meta["figma_emitter"], "plan")
            self.assertEqual(meta["figma_plugin"]["bridge_build"], EXPECTED_BRIDGE_BUILD)

        cos_url = "https://cos.example.com/figma-workbench-plugin-latest.zip"
        cos_cfg = self._base_cfg(
            data_dir=self.tmp / "data_cos", plugin_download_url=cos_url
        )
        cos_app = create_app(cos_cfg)
        with TestClient(cos_app, client=("127.0.0.1", 50000)) as client:
            info = client.get("/api/plugin/info").json()
            self.assertEqual(info["download_url"], cos_url)
            self.assertEqual(info["source"], "cos")
            self.assertEqual(info["local_url"], "/api/plugin/download")
            dl = client.get("/api/plugin/download", follow_redirects=False)
            self.assertEqual(dl.status_code, 302)
            self.assertEqual(dl.headers.get("location"), cos_url)
            health = client.get("/api/health").json()
            self.assertEqual(health["figma_plugin"]["source"], "cos")
            self.assertEqual(health["figma_plugin"]["download_url"], cos_url)

    def test_artifacts_roles_bundle_and_plan_summary(self) -> None:
        from src.workbench.artifacts import (
            build_bundle_zip,
            build_result_summary,
            collect_bundle_files,
            list_artifacts,
            role_paths_present,
        )

        job_dir = self.tmp / "job_fig"
        out_dir = job_dir / "out"
        out_dir.mkdir(parents=True)
        plan = {
            "schema": "figma-plan/1.0",
            "bridge_build": EXPECTED_BRIDGE_BUILD,
            "design_name": "Fixture",
            "canvas": {"width": 100, "height": 80},
            "stats": {"ops": 3, "images": 1, "fonts": 2},
            "assets": {"a" * 64: TINY_PNG_B64},
            "fonts": [],
            "ops": [],
        }
        (out_dir / "figma_plan.json").write_text(json.dumps(plan), encoding="utf-8")
        (out_dir / "prototype.svg").write_text("<svg xmlns='http://www.w3.org/2000/svg'/>", encoding="utf-8")
        (out_dir / "12_design.json").write_text(json.dumps({"canvas": {"width": 100, "height": 80}, "elements": []}), encoding="utf-8")
        (out_dir / "00_screenshot.png").write_bytes(b"\x89PNG\r\n\x1a\n")
        (out_dir / "manifest.json").write_text(
            json.dumps({"route": "dom", "seconds": 3.2, "title": "Fixture"}), encoding="utf-8"
        )
        job = {"route": "dom", "tool": "figma", "kind": "url", "exit_code": 0}
        roles = role_paths_present(out_dir)
        self.assertEqual(roles.get("figma_plan"), "figma_plan.json")
        self.assertEqual(roles.get("prototype_svg"), "prototype.svg")
        summary = build_result_summary(job, out_dir, exit_code=0)
        self.assertEqual(summary["figma_plan"]["ops"], 3)
        self.assertEqual(summary["figma_plan"]["images"], 1)
        self.assertEqual(summary["figma_plan"]["fonts"], 2)
        self.assertEqual(summary["figma_plan"]["size_bytes"], (out_dir / "figma_plan.json").stat().st_size)
        self.assertEqual(summary["figma_plan"]["bridge_build"], EXPECTED_BRIDGE_BUILD)
        artifacts = list_artifacts(job_dir, job_id="job_fig")
        by_role = {item["role"]: item for item in artifacts if item.get("role")}
        self.assertIn("figma_plan", by_role)
        self.assertIn("prototype_svg", by_role)
        bundle_names = [name for name, _ in collect_bundle_files(job_dir)]
        self.assertIn("figma_plan.json", bundle_names)
        self.assertIn("prototype.svg", bundle_names)
        with zipfile.ZipFile(io.BytesIO(build_bundle_zip(job_dir))) as archive:
            self.assertIn("figma_plan.json", archive.namelist())
            self.assertIn("prototype.svg", archive.namelist())

        # hybrid run_figma 下的同源路径
        hybrid_out = self.tmp / "job_hyb" / "out"
        (hybrid_out / "run_figma").mkdir(parents=True)
        (hybrid_out / "run_figma" / "figma_plan.json").write_text(json.dumps(plan), encoding="utf-8")
        (hybrid_out / "run_figma" / "prototype.svg").write_text("<svg/>", encoding="utf-8")
        hybrid_roles = role_paths_present(hybrid_out)
        self.assertEqual(hybrid_roles.get("figma_plan"), "run_figma/figma_plan.json")
        self.assertEqual(hybrid_roles.get("prototype_svg"), "run_figma/prototype.svg")

    def test_plugin_local_import_node_behaviour(self) -> None:
        node = shutil.which("node")
        if node is None:
            self.skipTest("node 不可用")
        script = PROJECT_ROOT / "tests" / "bridge" / "test_v310_local_plan_import.js"
        result = subprocess.run(
            [node, str(script)],
            cwd=str(PROJECT_ROOT),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=60,
        )
        self.assertEqual(result.returncode, 0, f"{result.stdout}\n{result.stderr}")
        self.assertIn("v310 local plan import completed", result.stdout)



class WorkbenchDotenvConfigTests(unittest.TestCase):
    """v3.1.0 补丁：工作台 `from_env()` 兜底读取仓库根 `.env`（真实环境变量优先，不写 os.environ）。"""

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="wb_dotenv_"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)

    def _clean_env(self) -> mock._patch:
        patcher = mock.patch.dict(os.environ, {}, clear=False)
        patcher.start()
        self.addCleanup(patcher.stop)
        for key in list(os.environ.keys()):
            if key.startswith("WORKBENCH_"):
                os.environ.pop(key, None)
        return patcher

    def test_from_env_reads_dotenv_fallback_and_real_env_wins(self) -> None:
        self._clean_env()
        dotenv_path = self.tmp / ".env"
        dotenv_path.write_text(
            "# 注释行应被跳过\n"
            "WORKBENCH_HOST=127.0.0.1\n"
            "WORKBENCH_PORT=9123\n"
            "WORKBENCH_FIGMA_EMITTER=legacy\n"
            "WORKBENCH_PLUGIN_DOWNLOAD_URL=\"https://cos.example.com/figma-plugin/plugin-x.zip\"\n"
            "VISION_API_KEY=should-not-enter-os-environ\n",
            encoding="utf-8",
        )
        before = dict(os.environ)
        cfg = WorkbenchConfig.from_env(env_path=dotenv_path)
        self.assertEqual(cfg.host, "127.0.0.1")
        self.assertEqual(cfg.port, 9123)
        self.assertEqual(cfg.figma_emitter, "legacy")
        self.assertFalse(cfg.figma_headless)
        self.assertEqual(
            cfg.plugin_download_url, "https://cos.example.com/figma-plugin/plugin-x.zip"
        )
        self.assertEqual(cfg.plugin_download_source, "cos")
        # 不污染进程环境（避免影响子进程 / 其他单测）
        self.assertEqual(dict(os.environ), before)
        self.assertNotIn("WORKBENCH_PLUGIN_DOWNLOAD_URL", os.environ)
        self.assertNotIn("VISION_API_KEY", os.environ)

        # 真实环境变量优先于 .env；空字符串视为未设置 → 回落 .env
        with mock.patch.dict(
            os.environ,
            {
                "WORKBENCH_PORT": "9999",
                "WORKBENCH_PLUGIN_DOWNLOAD_URL": "https://override.example.com/o.zip",
                "WORKBENCH_FIGMA_EMITTER": "",
            },
            clear=False,
        ):
            cfg2 = WorkbenchConfig.from_env(env_path=dotenv_path)
        self.assertEqual(cfg2.port, 9999)
        self.assertEqual(cfg2.plugin_download_url, "https://override.example.com/o.zip")
        self.assertEqual(cfg2.plugin_download_source, "cos")
        self.assertEqual(cfg2.figma_emitter, "legacy")

        # 非法 URL 被 __post_init__ 拦掉 → 回退本地打包
        dotenv_bad = self.tmp / ".env.bad"
        dotenv_bad.write_text(
            "WORKBENCH_PLUGIN_DOWNLOAD_URL=ftp://bad.example.com/x.zip\n", encoding="utf-8"
        )
        cfg3 = WorkbenchConfig.from_env(env_path=dotenv_bad)
        self.assertIsNone(cfg3.plugin_download_url)
        self.assertEqual(cfg3.plugin_download_source, "local")

    def test_from_env_missing_dotenv_keeps_defaults_and_local_source(self) -> None:
        self._clean_env()
        cfg = WorkbenchConfig.from_env(env_path=self.tmp / "missing.env")
        self.assertEqual(cfg.host, "0.0.0.0")
        self.assertEqual(cfg.port, 8787)
        self.assertEqual(cfg.figma_emitter, "plan")
        self.assertTrue(cfg.figma_headless)
        self.assertIsNone(cfg.plugin_download_url)
        self.assertEqual(cfg.plugin_download_source, "local")

    def test_env_example_documents_workbench_keys(self) -> None:
        text = (PROJECT_ROOT / ".env.example").read_text(encoding="utf-8")
        for key in (
            "WORKBENCH_HOST=",
            "WORKBENCH_PORT=",
            "WORKBENCH_ACCESS_TOKEN=",
            "WORKBENCH_FIGMA_EMITTER=",
            "WORKBENCH_PLUGIN_DOWNLOAD_URL=",
            "WORKBENCH_OMNIPARSER_URL=",
        ):
            self.assertIn(key, text)


if __name__ == "__main__":
    unittest.main()
