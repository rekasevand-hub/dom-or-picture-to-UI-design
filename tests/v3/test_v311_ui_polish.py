"""v3.1.1 工作台精简与 UI 文案优化测试（零 LLM / 不触网 / 不依赖前置服务）。

覆盖：
- 档位 → 预设自动映射（economy→fast / medium→refine / flagship→refine；显式 preset 仍生效）；
- 服务端移除本地实时打包：未配置 COS 时 `/api/plugin/info` 报 unconfigured、`/api/plugin/download` 503；
  已配置 COS 时 302 重定向；`scripts/build_figma_plugin.py` 离线打包脚本保留；
- 前端静态文案与结构：顶栏 `Figma 桥接` / `OmniParser 本地挂载`、路线 `LLM`（route 仍 hybrid）、
  无预设下拉框、档位含定价/耗时提示、交付栏去掉重复「获取 Figma 插件」、插件弹层去本地打包表述；
- 版本单一真源 `VERSION == 3.1.1`。
"""

from __future__ import annotations

import base64
import json
import socket
import shutil
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from fastapi.testclient import TestClient

from src.app.version import app_version
from src.workbench import __version__ as wb_version
from src.workbench.app import create_app
from src.workbench.config import PROJECT_ROOT, WorkbenchConfig
from src.workbench.schemas import (
    WorkbenchInputError,
    derive_hybrid_preset,
    normalize_image_job_options,
)
from src.workbench.worker import build_engine_command

STATIC_DIR = PROJECT_ROOT / "src" / "workbench" / "static"
PNG_BYTES = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
)


def _unused_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _base_cfg(tmp: Path, **overrides) -> WorkbenchConfig:
    defaults = dict(
        host="127.0.0.1",
        port=_unused_port(),
        data_dir=Path(tmp) / "workbench_data",
        max_queue=50,
        max_upload_bytes=20 * 1024 * 1024,
        figma_bridge_host="127.0.0.1",
        figma_bridge_port=_unused_port(),
        omniparser_url=f"http://127.0.0.1:{_unused_port()}",
        sse_poll_seconds=0.03,
        sse_heartbeat_seconds=1.0,
        artifact_poll_seconds=0.1,
    )
    defaults.update(overrides)
    return WorkbenchConfig(**defaults)


def _ok_preflight(job, config):
    return {"ok": True, "checks": [], "errors": []}


def _quick_builder(job, config):
    return [sys.executable, "-u", "-c", "print('[pack ] quick -> ok')"]


def _wait_terminal(client: TestClient, job_id: str, timeout: float = 15.0) -> dict:
    terminal = {"succeeded", "failed", "cancelled", "interrupted"}
    deadline = time.time() + timeout
    last: dict | None = None
    while time.time() < deadline:
        last = client.get(f"/api/jobs/{job_id}").json()
        if last.get("status") in terminal:
            return last
        time.sleep(0.04)
    raise AssertionError(f"任务未在 {timeout}s 内进入终态: {last!r}")


class PresetAutoMappingTests(unittest.TestCase):
    def test_derive_hybrid_preset_mapping(self) -> None:
        self.assertEqual(derive_hybrid_preset("economy"), "fast")
        self.assertEqual(derive_hybrid_preset("medium"), "refine")
        self.assertEqual(derive_hybrid_preset("flagship"), "refine")
        self.assertEqual(derive_hybrid_preset(" MEDIUM "), "refine")
        self.assertEqual(derive_hybrid_preset(None), "refine")
        self.assertEqual(derive_hybrid_preset(""), "refine")
        self.assertEqual(derive_hybrid_preset("unknown-tier"), "refine")

    def test_normalize_image_options_auto_preset_by_tier(self) -> None:
        cases = [
            (None, None, "refine", None),
            ("economy", None, "fast", "economy"),
            ("medium", None, "refine", "medium"),
            ("flagship", None, "refine", "flagship"),
            ("economy", "quality", "quality", "economy"),
            ("flagship", "fast", "fast", "flagship"),
            ("medium", "refine", "refine", "medium"),
        ]
        for tier, preset, expect_preset, expect_tier in cases:
            options = normalize_image_job_options(
                route="hybrid", tool="figma", preset=preset, tier=tier
            )
            self.assertEqual(options["preset"], expect_preset, (tier, preset))
            self.assertEqual(options["tier"], expect_tier, (tier, preset))

        with self.assertRaises(WorkbenchInputError):
            normalize_image_job_options(route="hybrid", tool="figma", preset="turbo")
        with self.assertRaises(WorkbenchInputError):
            normalize_image_job_options(route="hybrid", tool="figma", tier="ultra")
        with self.assertRaises(WorkbenchInputError):
            normalize_image_job_options(
                route="omni-cv", tool="svg", preset="fast"
            )

    def test_api_job_preset_derived_from_tier(self) -> None:
        tmp = Path(tempfile.mkdtemp(prefix="wb_v311_preset_"))
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        cfg = _base_cfg(tmp)
        app = create_app(
            cfg, command_builder=_quick_builder, preflight_fn=_ok_preflight
        )
        with TestClient(app, client=("127.0.0.1", 50000)) as client:
            def submit(data: dict):
                resp = client.post(
                    "/api/jobs",
                    files={"image": ("t.png", PNG_BYTES, "image/png")},
                    data=data,
                )
                self.assertEqual(resp.status_code, 201, resp.text)
                body = resp.json()
                done = _wait_terminal(client, body["id"])
                self.assertEqual(done["status"], "succeeded", done.get("error"))
                return body

            economy = submit({"route": "hybrid", "tool": "figma", "tier": "economy"})
            self.assertEqual(economy["preset"], "fast")
            self.assertEqual(economy["tier"], "economy")

            medium = submit({"route": "hybrid", "tool": "figma", "tier": "medium"})
            self.assertEqual(medium["preset"], "refine")
            self.assertEqual(medium["tier"], "medium")

            flagship = submit({"route": "hybrid", "tool": "figma", "tier": "flagship"})
            self.assertEqual(flagship["preset"], "refine")
            self.assertEqual(flagship["tier"], "flagship")

            default_tier = submit({"route": "hybrid", "tool": "figma"})
            self.assertEqual(default_tier["preset"], "refine")
            self.assertIsNone(default_tier["tier"])

            explicit = submit(
                {"route": "hybrid", "tool": "figma", "tier": "economy", "preset": "quality"}
            )
            self.assertEqual(explicit["preset"], "quality")
            self.assertEqual(explicit["tier"], "economy")

            bad = client.post(
                "/api/jobs",
                files={"image": ("t.png", PNG_BYTES, "image/png")},
                data={"route": "hybrid", "tool": "figma", "preset": "turbo"},
            )
            self.assertEqual(bad.status_code, 422)

    def test_engine_command_derives_preset_when_missing(self) -> None:
        tmp_job_dir = str(PROJECT_ROOT / "output" / "unused_job_dir")
        cfg = _base_cfg(Path(tempfile.gettempdir()) / "wb_v311_cmd")
        base_req = json.dumps(
            {
                "route": "hybrid",
                "tool": "figma",
                "image_path": "/tmp/a.png",
                "generate_twice": False,
            }
        )

        def cmd_for(preset, tier):
            job = {
                "kind": "image",
                "route": "hybrid",
                "tool": "figma",
                "preset": preset,
                "tier": tier,
                "request_json": base_req,
                "job_dir": tmp_job_dir,
            }
            return build_engine_command(job, cfg)

        cmd_economy = cmd_for(None, "economy")
        self.assertEqual(cmd_economy[cmd_economy.index("--hybrid-preset") + 1], "fast")
        self.assertEqual(cmd_economy[cmd_economy.index("--tier") + 1], "economy")

        cmd_flagship = cmd_for(None, "flagship")
        self.assertEqual(cmd_flagship[cmd_flagship.index("--hybrid-preset") + 1], "refine")

        cmd_default = cmd_for(None, None)
        self.assertEqual(cmd_default[cmd_default.index("--hybrid-preset") + 1], "refine")
        self.assertNotIn("--tier", cmd_default)

        cmd_explicit = cmd_for("quality", "economy")
        self.assertEqual(cmd_explicit[cmd_explicit.index("--hybrid-preset") + 1], "quality")

        reuse_job = {
            "kind": "reuse",
            "route": "hybrid",
            "tool": "axure",
            "preset": None,
            "tier": "economy",
            "reuse_of": "src",
            "request_json": json.dumps({"route": "hybrid", "tool": "axure", "image_path": "/tmp/a.png"}),
            "job_dir": tmp_job_dir,
        }
        cmd_reuse = build_engine_command(reuse_job, cfg)
        self.assertIn("--hybrid-reuse", cmd_reuse)
        self.assertEqual(cmd_reuse[cmd_reuse.index("--hybrid-preset") + 1], "fast")


class PluginCosOnlyTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="wb_v311_plugin_"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)

    def test_unconfigured_never_packs_zip_and_rejects_download(self) -> None:
        import src.workbench.app as app_module
        import src.workbench.plugin_package as pkg_module

        # 运行期 app 不再引用打包函数（防止回退到本地实时打包）
        self.assertFalse(hasattr(app_module, "build_plugin_zip_bytes"))
        self.assertFalse(hasattr(app_module, "plugin_build_info"))

        cfg = _base_cfg(self.tmp)
        self.assertEqual(cfg.plugin_download_source, "unconfigured")
        self.assertFalse(cfg.figma_emitter == "plan" and cfg.plugin_download_url)

        def _forbidden(*args, **kwargs):  # pragma: no cover - 被调用即失败
            raise AssertionError("不应在请求期打包插件 zip")

        with mock.patch.object(pkg_module, "build_plugin_zip_bytes", side_effect=_forbidden), \
                mock.patch.object(pkg_module, "plugin_build_info", side_effect=_forbidden):
            app = create_app(cfg)
            with TestClient(app, client=("127.0.0.1", 50000)) as client:
                info_resp = client.get("/api/plugin/info")
                self.assertEqual(info_resp.status_code, 200)
                info = info_resp.json()
                self.assertIs(info["configured"], False)
                self.assertEqual(info["source"], "unconfigured")
                self.assertIsNone(info["download_url"])
                self.assertNotIn("local_url", info)
                self.assertNotIn("size", info)
                self.assertNotIn("sha256", info)
                self.assertEqual(info["allowed_domains"], "none")
                self.assertTrue(info["desktop_only"])
                self.assertEqual(len(info["import_steps"]), 3)

                dl = client.get("/api/plugin/download", follow_redirects=False)
                self.assertEqual(dl.status_code, 503)
                detail = dl.json()["detail"]
                self.assertIn("未配置插件 COS 下载地址", detail)
                self.assertIn("WORKBENCH_PLUGIN_DOWNLOAD_URL", detail)
                self.assertNotIn("application/zip", dl.headers.get("content-type", ""))

                health = client.get("/api/health").json()
                plugin = health["figma_plugin"]
                self.assertIs(plugin["configured"], False)
                self.assertEqual(plugin["source"], "unconfigured")
                self.assertIsNone(plugin["download_url"])
                meta = client.get("/api/meta").json()
                self.assertIs(meta["figma_plugin"]["configured"], False)
                self.assertEqual(meta["figma_plugin"]["source"], "unconfigured")

    def test_configured_cos_redirects_and_reports_configured(self) -> None:
        cos_url = "https://img.example.com/figma-plugin/plugin.zip"
        cfg = _base_cfg(self.tmp, plugin_download_url=cos_url)
        self.assertEqual(cfg.plugin_download_source, "cos")
        app = create_app(cfg)
        with TestClient(app, client=("127.0.0.1", 50000)) as client:
            info = client.get("/api/plugin/info").json()
            self.assertIs(info["configured"], True)
            self.assertEqual(info["source"], "cos")
            self.assertEqual(info["download_url"], cos_url)
            self.assertNotIn("local_url", info)
            dl = client.get("/api/plugin/download", follow_redirects=False)
            self.assertEqual(dl.status_code, 302)
            self.assertEqual(dl.headers.get("location"), cos_url)
            health = client.get("/api/health").json()
            self.assertIs(health["figma_plugin"]["configured"], True)
            self.assertEqual(health["figma_plugin"]["source"], "cos")
            self.assertEqual(health["figma_plugin"]["download_url"], cos_url)

    def test_offline_plugin_build_script_kept(self) -> None:
        script = PROJECT_ROOT / "scripts" / "build_figma_plugin.py"
        self.assertTrue(script.is_file())
        text = script.read_text(encoding="utf-8")
        self.assertIn("build_plugin_zip_bytes", text)
        self.assertIn("--out", text)


class UiPolishStaticTests(unittest.TestCase):
    def _read(self, rel: str) -> str:
        return (STATIC_DIR / rel).read_text(encoding="utf-8")

    def test_index_copy_tier_only_and_no_preset_select(self) -> None:
        index = self._read("index.html")
        # 顶栏文案
        self.assertIn("Figma 桥接", index)
        self.assertIn("OmniParser 本地挂载", index)
        self.assertNotIn("Figma 无头", index)
        self.assertNotIn("OmniParser :8000", index)
        # 路线文案改为 LLM，但 route 值仍为 hybrid
        self.assertIn('data-route="hybrid">LLM</button>', index)
        self.assertNotIn(">Hybrid</button>", index)
        # 移除预设下拉，档位整行展示且带定价/耗时提示
        self.assertNotIn("hybrid-preset", index)
        self.assertNotIn("preset-hint", index)
        self.assertNotIn(">预设", index)
        self.assertIn('id="hybrid-tier"', index)
        for label in (
            "economy · $0.20",
            "medium · $0.50",
            "flagship · $0.70",
        ):
            self.assertIn(label, index, label)
        # 档位选项不显示预计耗时
        self.assertNotIn("~2 min", index)
        self.assertNotIn("~3-4 min", index)
        self.assertNotIn("min</option>", index)
        self.assertNotIn("form-row-2", index)

    def test_submit_js_no_preset_submission(self) -> None:
        js = self._read("js/submit.js")
        self.assertNotIn("hybrid-preset", js)
        self.assertNotIn("hybridPreset", js)
        self.assertNotIn("PRESET_HINTS", js)
        self.assertNotIn("formData.append('preset'", js)
        self.assertIn("formData.append('tier'", js)
        self.assertIn("economy: '自动 fast'", js)
        self.assertIn("medium: '自动 refine'", js)
        self.assertIn("flagship: '自动 refine'", js)

    def test_health_js_labels(self) -> None:
        js = self._read("js/health.js")
        self.assertIn("'Figma 桥接'", js)
        self.assertIn("'OmniParser 本地挂载'", js)
        self.assertNotIn("'Figma 无头'", js)
        self.assertNotIn("'OmniParser :8000'", js)
        self.assertIn("['Figma 桥接', 'OmniParser 本地挂载', 'LLM']", js)

    def test_compare_js_delivery_bar_compact_and_no_plugin_button(self) -> None:
        js = self._read("js/compare.js")
        self.assertNotIn("plugin_guide", js)
        self.assertNotIn("openPluginGuide", js)
        self.assertNotIn("获取 Figma 插件", js)
        self.assertIn("<span>导入包</span>", js)
        self.assertIn("<span>SVG</span>", js)
        self.assertIn("<span>bundle.zip</span>", js)
        self.assertNotIn("下载 .figma-plan.json", js)
        self.assertNotIn("<span>下载 SVG</span>", js)

    def test_plugin_js_cos_only_copy(self) -> None:
        js = self._read("js/plugin.js")
        self.assertNotIn("本地实时打包", js)
        self.assertNotIn("本地打包兜底", js)
        self.assertNotIn("local_url", js)
        self.assertIn("WORKBENCH_PLUGIN_DOWNLOAD_URL", js)
        self.assertIn("COS 分发", js)
        self.assertIn("未配置", js)
        self.assertIn("configured", js)

    def test_styles_meta_sub_no_ellipsis_and_compact_gap(self) -> None:
        css = self._read("styles.css")
        meta_rule = next(
            line for line in css.splitlines() if line.startswith(".meta-sub {")
        )
        self.assertNotIn("text-overflow", meta_rule)
        self.assertNotIn("ellipsis", meta_rule)
        self.assertIn(".delivery-inline { display: flex; align-items: center; gap: 4px; }", css)


class VersionBumpTests(unittest.TestCase):
    def test_version_files_are_3_1_1(self) -> None:
        self.assertEqual(
            (PROJECT_ROOT / "VERSION").read_text(encoding="utf-8").strip(), "3.1.1"
        )
        self.assertEqual(wb_version, "3.1.1")
        self.assertEqual(app_version(), "3.1.1")

    def test_health_reports_version_3_1_1(self) -> None:
        tmp = Path(tempfile.mkdtemp(prefix="wb_v311_version_"))
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        app = create_app(_base_cfg(tmp))
        with TestClient(app, client=("127.0.0.1", 50000)) as client:
            health = client.get("/api/health").json()
            self.assertEqual(health["version"], "3.1.1")


if __name__ == "__main__":
    unittest.main()
