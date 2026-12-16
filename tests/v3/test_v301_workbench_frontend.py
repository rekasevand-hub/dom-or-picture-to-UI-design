"""v3.0.1 前端静态挂载 / 安全边界 / 健康字段与既有 API 兼容测试。"""

from __future__ import annotations

import re
import socket
import tempfile
import unittest
from pathlib import Path

from fastapi.testclient import TestClient

from src.workbench.app import create_app
from src.workbench.config import PROJECT_ROOT, WorkbenchConfig

STATIC_DIR = PROJECT_ROOT / "src" / "workbench" / "static"
REQUIRED_JS = (
    "js/app.js",
    "js/api.js",
    "js/health.js",
    "js/submit.js",
    "js/jobs.js",
    "js/compare.js",
)

EXTERNAL_ASSET_PATTERNS = (
    re.compile(r"<script[^>]+src=[\"']https?://", re.IGNORECASE),
    re.compile(r"<link[^>]+href=[\"']https?://", re.IGNORECASE),
    re.compile(r"url\(\s*[\"']?https?://", re.IGNORECASE),
    re.compile(r"@import\s+(?:url\()?\s*[\"']?https?://", re.IGNORECASE),
    re.compile(r"(?:from|import)\s+[\"']https?://", re.IGNORECASE),
    re.compile(r"https?://cdn\.", re.IGNORECASE),
)


def _unused_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _cfg(tmp: Path, **overrides) -> WorkbenchConfig:
    defaults = dict(
        host="127.0.0.1",
        port=_unused_port(),
        data_dir=Path(tmp) / "workbench_data",
        figma_bridge_host="127.0.0.1",
        figma_bridge_port=_unused_port(),
        omniparser_url=f"http://127.0.0.1:{_unused_port()}",
    )
    defaults.update(overrides)
    return WorkbenchConfig(**defaults)


def _ok_preflight(job, config):
    return {"ok": True, "checks": [], "errors": []}


def _quick_builder(job, config):
    import sys

    return [sys.executable, "-u", "-c", "print('ok')"]


def _app(cfg: WorkbenchConfig):
    return create_app(cfg, command_builder=_quick_builder, preflight_fn=_ok_preflight)


class WorkbenchFrontendStaticTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="wb_test_v301_frontend_"))
        self.cfg = _cfg(self.tmp)
        self.app = _app(self.cfg)

    def test_static_index_served_with_no_store_headers(self) -> None:
        with TestClient(self.app, client=("127.0.0.1", 50000)) as client:
            resp = client.get("/")
            self.assertEqual(resp.status_code, 200)
            self.assertIn("text/html", resp.headers["content-type"])
            cache = resp.headers.get("cache-control", "").lower()
            self.assertIn("no-store", cache)
            self.assertIn("no-cache", cache)
            self.assertEqual(resp.headers.get("pragma", "").lower(), "no-cache")
            body = resp.text
            self.assertIn("UI 复刻工作台", body)
            self.assertIn('/static/styles.css', body)
            self.assertIn('/static/js/app.js', body)
            # 关键交互挂载点存在
            for anchor in (
                'id="health-bar"',
                'id="tab-screenshot"',
                'id="tab-webpage"',
                'id="submit-form"',
                'id="job-list"',
                'id="progress-track"',
                'id="ledger-card"',
                'id="delivery-card"',
                'id="compare-divider"',
                'id="auth-overlay"',
            ):
                self.assertIn(anchor, body, anchor)

    def test_static_assets_served_with_correct_types(self) -> None:
        with TestClient(self.app, client=("127.0.0.1", 50000)) as client:
            css = client.get("/static/styles.css")
            self.assertEqual(css.status_code, 200)
            self.assertIn("text/css", css.headers["content-type"])
            self.assertIn(".compare-stage", css.text)
            self.assertIn("no-cache", css.headers.get("cache-control", "").lower())
            self.assertEqual(css.headers.get("x-content-type-options"), "nosniff")
            for rel in REQUIRED_JS:
                resp = client.get(f"/static/{rel}")
                self.assertEqual(resp.status_code, 200, rel)
                self.assertIn("javascript", resp.headers["content-type"], rel)
                self.assertGreater(len(resp.text), 200, rel)
                self.assertIn("no-cache", resp.headers.get("cache-control", "").lower(), rel)
            # 静态资源未遍历目录
            self.assertEqual(client.get("/static/").status_code, 404)
            self.assertEqual(client.get("/static/missing.js").status_code, 404)

    def test_static_path_traversal_blocked(self) -> None:
        with TestClient(self.app, client=("127.0.0.1", 50000)) as client:
            for bad in (
                "/static/%2e%2e/app.py",
                "/static/..%2F..%2Fmain.py",
                "/static/js/%2e%2e/%2e%2e/app.py",
                "/static/%2e%2e%2f%2e%2e%2fmain.py",
            ):
                resp = client.get(bad)
                self.assertEqual(resp.status_code, 404, bad)
                self.assertNotIn("FastAPI", resp.text)
                self.assertNotIn("src.workbench", resp.text)

    def test_no_external_cdn_or_build_dependencies(self) -> None:
        self.assertTrue(STATIC_DIR.is_dir())
        self.assertTrue((STATIC_DIR / "index.html").is_file())
        self.assertTrue((STATIC_DIR / "styles.css").is_file())
        for rel in REQUIRED_JS:
            self.assertTrue((STATIC_DIR / rel).is_file(), rel)
        for path in sorted(STATIC_DIR.rglob("*")):
            if not path.is_file():
                continue
            text = path.read_text(encoding="utf-8", errors="replace")
            for pattern in EXTERNAL_ASSET_PATTERNS:
                match = pattern.search(text)
                self.assertIsNone(match, f"外部资源引用出现在 {path.relative_to(STATIC_DIR)}: {match and match.group(0)}")
            self.assertNotIn("node_modules", text, str(path))
        # 原生 ES Modules：app.js 使用相对/绝对站内模块导入
        app_js = (STATIC_DIR / "js/app.js").read_text(encoding="utf-8")
        self.assertIn("from './api.js'", app_js)
        self.assertIn("from './jobs.js'", app_js)
        self.assertIn("from './compare.js'", app_js)


class WorkbenchFrontendApiCompatTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="wb_test_v301_api_"))
        self.cfg = _cfg(self.tmp)
        self.app = _app(self.cfg)

    def test_health_reports_client_is_local_without_breaking_existing_fields(self) -> None:
        with TestClient(self.app, client=("127.0.0.1", 50000)) as local:
            health = local.get("/api/health")
            self.assertEqual(health.status_code, 200)
            body = health.json()
            self.assertIs(body.get("client_is_local"), True)
            for key in (
                "status",
                "version",
                "app_version",
                "lan_mode",
                "bind",
                "urls",
                "auth_required",
                "queue",
                "services",
            ):
                self.assertIn(key, body, key)
            self.assertEqual(body["status"], "ok")
            for service in ("figma_bridge", "omniparser", "llm_key"):
                self.assertIn(service, body["services"])

            meta = local.get("/api/meta")
            self.assertEqual(meta.status_code, 200)
            self.assertEqual([tab["id"] for tab in meta.json()["tabs"]], ["screenshot", "webpage"])
            jobs = local.get("/api/jobs")
            self.assertEqual(jobs.status_code, 200)
            self.assertEqual(jobs.json()["total"], 0)
            self.assertEqual(local.get("/api/auth/status").status_code, 200)

        with TestClient(self.app, client=("192.168.8.21", 50000)) as remote:
            health = remote.get("/api/health")
            self.assertEqual(health.status_code, 200)
            self.assertIs(health.json().get("client_is_local"), False)
            # 后端权限兜底未受前端字段影响：远端启动服务仍 403
            denied = remote.post("/api/services/figma_bridge/start")
            self.assertEqual(denied.status_code, 403)
            self.assertIn("仅允许宿主机本机", denied.json()["detail"])

    def test_frontend_loads_while_api_auth_still_enforced(self) -> None:
        cfg = _cfg(self.tmp / "token_case", access_token="wb-secret-token")
        app = _app(cfg)
        with TestClient(app, client=("127.0.0.1", 50000)) as client:
            index = client.get("/")
            self.assertEqual(index.status_code, 200)
            self.assertIn("auth-overlay", index.text)
            self.assertEqual(client.get("/api/jobs").status_code, 401)
            health = client.get("/api/health")
            self.assertEqual(health.status_code, 200)
            self.assertTrue(health.json()["auth_required"])
            logged_in = client.post("/api/auth/login", json={"token": "wb-secret-token"})
            self.assertEqual(logged_in.status_code, 200)
            self.assertEqual(client.get("/api/jobs").status_code, 200)

    def test_root_and_static_do_not_shadow_api_404(self) -> None:
        with TestClient(self.app, client=("127.0.0.1", 50000)) as client:
            missing_api = client.get("/api/not-exist")
            self.assertEqual(missing_api.status_code, 404)
            self.assertNotIn("<html", missing_api.text.lower())
            self.assertEqual(client.get("/api/jobs/not-exist").status_code, 404)


if __name__ == "__main__":
    unittest.main()
