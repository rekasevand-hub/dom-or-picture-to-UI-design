"""v3.0.0 Web 工作台后端测试（无 LLM / 不触网 / 不依赖前置服务）。"""

from __future__ import annotations

import base64
import io
import json
import os
import shutil
import socket
import sys
import tempfile
import time
import unittest
import zipfile
from pathlib import Path
from unittest import mock

import psutil
from fastapi.testclient import TestClient
from filelock import FileLock, Timeout as FileLockTimeout

from src.app.utils.redaction import redact_sensitive_text
from src.workbench.app import create_app
from src.workbench.artifacts import (
    ArtifactError,
    resolve_artifact_path,
)
from src.workbench.config import PROJECT_ROOT, WorkbenchConfig
from src.workbench.db import WorkbenchDB
from src.workbench.worker import build_engine_command

PNG_BYTES = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
)


def _unused_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _base_cfg(tmp: Path, **overrides) -> WorkbenchConfig:
    data_dir = Path(tmp) / "workbench_data"
    defaults = dict(
        host="127.0.0.1",
        port=_unused_port(),
        data_dir=data_dir,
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


def _fail_preflight(job, config):
    return {"ok": False, "checks": [], "errors": ["preflight blocked"]}


def _quick_builder(job, config):
    return [sys.executable, "-u", "-c", "print('[pack ] quick -> ok')"]


def _write_script(tmp: Path, name: str, body: str) -> Path:
    path = Path(tmp) / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body, encoding="utf-8")
    return path


def _wait_until(predicate, timeout: float = 10.0, interval: float = 0.05):
    deadline = time.time() + timeout
    last = None
    while time.time() < deadline:
        try:
            last = predicate()
            if last:
                return last
        except Exception:
            last = None
        time.sleep(interval)
    raise AssertionError(f"条件超时未满足，最后值: {last!r}")


def _wait_terminal(client: TestClient, job_id: str, timeout: float = 12.0) -> dict:
    terminal = {"succeeded", "failed", "cancelled", "interrupted"}

    def _check():
        resp = client.get(f"/api/jobs/{job_id}")
        if resp.status_code != 200:
            return None
        body = resp.json()
        return body if body["status"] in terminal else None

    return _wait_until(_check, timeout=timeout)


def _pid_alive(pid: int) -> bool:
    try:
        proc = psutil.Process(int(pid))
        return proc.is_running() and proc.status() != psutil.STATUS_ZOMBIE
    except psutil.Error:
        return False


HYBRID_SCRIPT_BODY = r'''
import json, os, pathlib, sys
out = pathlib.Path(sys.argv[1])
out.mkdir(parents=True, exist_ok=True)
png = bytes.fromhex("89504e470d0a1a0a")
print("[pack ] demo -> " + str(out), flush=True)
print("[tier] fast  $0.00  tool=figma  demo", flush=True)
print("[pack ] 0.10s  texts=1 sections=1 tables=0 assets=0  coords_in_prompt=True", flush=True)
(out / "final.html").write_text("<!doctype html><html><body>demo</body></html>", encoding="utf-8")
(out / "00_screenshot.png").write_bytes(png)
(out / "prototype.rp").write_bytes(b"RP8-TEST-DATA")
print("[loop] r1  rois=1  patch 0/0  w30=90.00 w15=80.00  ph 0->0  ->  keep（ok）", flush=True)
print("[tier] fast  $0.00  tool=figma  demo2", flush=True)
run = out / "run_figma"
(run / "figma").mkdir(parents=True, exist_ok=True)
(run / "12_design.json").write_text(json.dumps({"elements": [{"type": "text", "text": "demo"}]}), encoding="utf-8")
(run / "figma" / "export.png").write_bytes(png)
report = {
  "schema_version": "hybrid-prototype/2.0",
  "total_seconds": 0.42,
  "composition": {
    "winner_label": "round1", "winner_round": 1,
    "gate_passed": True, "structure_degraded": False,
  },
  "emit": {
    "figma_vs_ref": {"within30": 91.5, "within15": 88.0, "mean": 9.1},
    "quality": {"elements": 1, "editability": 0.95, "text_completeness": 1.0},
    "axure": {
      "widgets": 12, "identical": True, "sha256": "abc123",
      "content_mismatches": 0, "native_controls": 3,
    },
  },
  "cost": {"discounted_usd": 0.0123, "raw_usd": 0.05, "calls": 2},
  "tokens": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
  "pack": {"perception_seconds": 0.1, "text_count": 1},
  "llm": {"model": "test-model", "preset": "fast"},
}
(out / "hybrid_report.json").write_text(json.dumps(report, ensure_ascii=False), encoding="utf-8")
print("[emit] figma export -> " + str(run / "figma" / "export.png"), flush=True)
print("[hybrid] winner=round1 gate=ok total=0.4s out=" + str(out), flush=True)
'''

FIFO_SCRIPT_BODY = r'''
import json, os, pathlib, sys, time
out = pathlib.Path(sys.argv[1])
log = pathlib.Path(sys.argv[2])
release = pathlib.Path(sys.argv[3])
out.mkdir(parents=True, exist_ok=True)
t0 = time.time()
print("[pack ] fifo -> out", flush=True)
deadline = time.time() + 20
while not release.exists() and time.time() < deadline:
    time.sleep(0.02)
t1 = time.time()
with log.open("a", encoding="utf-8") as handle:
    handle.write(json.dumps({"t0": t0, "t1": t1, "pid": os.getpid()}) + "\n")
print("[hybrid] winner=ok gate=ok", flush=True)
'''

CANCEL_SCRIPT_BODY = r'''
import json, os, pathlib, subprocess, sys, time
pidfile = pathlib.Path(sys.argv[1])
out = pathlib.Path(sys.argv[2])
out.mkdir(parents=True, exist_ok=True)
child = subprocess.Popen([sys.executable, "-u", "-c", "import time; time.sleep(60)"])
pidfile.write_text(json.dumps({"parent": os.getpid(), "child": child.pid}), encoding="utf-8")
print("[pack ] long -> out", flush=True)
sys.stdout.flush()
time.sleep(60)
'''

REDACT_SCRIPT_BODY = r'''
import sys
print("Authorization: Bearer TOPSECRET123", flush=True)
print("api_key=KEYVALUE123456", flush=True)
print("api_key=OTHERKEY999", file=sys.stderr, flush=True)
sys.stderr.flush()
sys.exit(1)
'''

MANIFEST_SCRIPT_BODY = r'''
import json, pathlib, sys
out = pathlib.Path(sys.argv[1])
out.mkdir(parents=True, exist_ok=True)
(out / "12_design.json").write_text(json.dumps({
  "canvas": {"width": 100, "height": 50},
  "elements": [
    {"type": "text", "text": "hello", "x": 0, "y": 0, "w": 20, "h": 10},
    {"type": "image", "imageBase64": "AAAA", "x": 0, "y": 0, "w": 10, "h": 10},
  ],
}), encoding="utf-8")
manifest = {
  "version": "1.1.0", "route": "dom", "requested_route": "dom",
  "tool": "axure", "seconds": 1.25, "input_kind": "url",
  "pages": [],
}
(out / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
evidence = {
  "comparison": {
    "ok": True, "page_count": 1, "widget_count": 42, "primary_widget_count": 40,
    "content_mismatches": 0, "asset_count": 3,
  },
  "integrity": {"ok": True, "pages": 1},
  "self_check": {"ok": True},
}
(out / "axure_evidence.json").write_text(json.dumps(evidence), encoding="utf-8")
print("[emit] axure done", flush=True)
'''


class WorkbenchConfigTests(unittest.TestCase):
    def test_defaults_lan_mode_and_env_overrides(self) -> None:
        with mock.patch.dict(os.environ, {}, clear=False):
            for key in list(os.environ.keys()):
                if key.startswith("WORKBENCH_"):
                    os.environ.pop(key, None)
            cfg = WorkbenchConfig.from_env()
        self.assertEqual(cfg.host, "0.0.0.0")
        self.assertEqual(cfg.port, 8787)
        self.assertEqual(cfg.max_queue, 50)
        self.assertEqual(cfg.max_upload_bytes, 20 * 1024 * 1024)
        self.assertTrue(cfg.lan_mode)
        self.assertFalse(cfg.auth_required)
        self.assertFalse(cfg.allow_local_paths)
        urls = cfg.advertised_urls()
        self.assertIn("http://127.0.0.1:8787", urls)

        with mock.patch.dict(
            os.environ,
            {
                "WORKBENCH_HOST": "127.0.0.1",
                "WORKBENCH_PORT": "9001",
                "WORKBENCH_DATA_DIR": "output/_wb_env_test",
                "WORKBENCH_MAX_QUEUE": "7",
                "WORKBENCH_ACCESS_TOKEN": "secret-token",
                "WORKBENCH_ALLOW_LOCAL_PATHS": "1",
                "WORKBENCH_ALLOW_REMOTE_SERVICE_CONTROL": "true",
            },
            clear=False,
        ):
            cfg2 = WorkbenchConfig.from_env()
        self.assertEqual(cfg2.host, "127.0.0.1")
        self.assertEqual(cfg2.port, 9001)
        self.assertFalse(cfg2.lan_mode)
        self.assertEqual(cfg2.max_queue, 7)
        self.assertTrue(cfg2.auth_required)
        self.assertTrue(cfg2.allow_local_paths)
        self.assertTrue(cfg2.allow_remote_service_control)
        self.assertEqual(cfg2.data_dir, (PROJECT_ROOT / "output/_wb_env_test").resolve())
        self.assertEqual(cfg2.advertised_urls(), ["http://127.0.0.1:9001"])


class WorkbenchAuthAndMetaTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="wb_test_auth_"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)

    def _app(self, cfg: WorkbenchConfig):
        return create_app(cfg, command_builder=_quick_builder, preflight_fn=_ok_preflight)

    def test_meta_tabs_health_without_token(self) -> None:
        cfg = _base_cfg(self.tmp, host="0.0.0.0")
        app = self._app(cfg)
        with TestClient(app, client=("127.0.0.1", 50000)) as client:
            status_resp = client.get("/api/auth/status")
            self.assertEqual(status_resp.status_code, 200)
            self.assertFalse(status_resp.json()["auth_required"])
            self.assertTrue(status_resp.json()["authenticated"])

            meta = client.get("/api/meta")
            self.assertEqual(meta.status_code, 200)
            body = meta.json()
            self.assertEqual([tab["id"] for tab in body["tabs"]], ["screenshot", "webpage"])
            screenshot = body["tabs"][0]
            self.assertEqual(screenshot["label"], "截图复刻")
            modes = {mode["id"]: mode for mode in screenshot["modes"]}
            self.assertEqual(modes["hybrid"]["route"], "hybrid")
            self.assertEqual(modes["hybrid"]["tiers"], ["economy", "medium", "flagship"])
            self.assertEqual(modes["hybrid"]["presets"], ["fast", "quality", "refine"])
            self.assertEqual(modes["omni-cv"]["route"], "omni-cv")
            webpage = body["tabs"][1]
            self.assertEqual(webpage["id"], "webpage")
            self.assertEqual(webpage["modes"][0]["route"], "dom")
            self.assertFalse(body["auth_required"])
            self.assertIn("figma_bridge", body["services"])
            self.assertIn("omniparser", body["services"])

            health = client.get("/api/health")
            self.assertEqual(health.status_code, 200)
            hbody = health.json()
            self.assertEqual(hbody["status"], "ok")
            self.assertEqual(hbody["version"], "3.0.0")
            self.assertTrue(hbody["lan_mode"])
            self.assertEqual(hbody["bind"], {"host": "0.0.0.0", "port": cfg.port})
            self.assertEqual(hbody["queue"]["queued"], 0)
            self.assertIsNone(hbody["queue"]["running_job_id"])
            for name in ("figma_bridge", "omniparser", "llm_key"):
                self.assertIn(name, hbody["services"])
            self.assertIn("model_loaded", hbody["services"]["omniparser"])
            self.assertIn("present", hbody["services"]["llm_key"])

    def test_optional_access_token_cookie_and_bearer(self) -> None:
        cfg = _base_cfg(self.tmp, access_token="s3cret-token")
        app = self._app(cfg)
        with TestClient(app, client=("127.0.0.1", 50000)) as client:
            self.assertEqual(client.get("/api/health").status_code, 200)
            st = client.get("/api/auth/status").json()
            self.assertTrue(st["auth_required"])
            self.assertFalse(st["authenticated"])

            self.assertEqual(client.get("/api/jobs").status_code, 401)
            self.assertEqual(client.get("/api/meta").status_code, 401)
            bad = client.post("/api/auth/login", json={"token": "wrong"})
            self.assertEqual(bad.status_code, 401)
            good = client.post("/api/auth/login", json={"token": "s3cret-token"})
            self.assertEqual(good.status_code, 200)
            set_cookie = " ".join(good.headers.get_list("set-cookie")).lower()
            self.assertIn("workbench_session=", set_cookie)
            self.assertIn("httponly", set_cookie)
            self.assertIn("samesite=lax", set_cookie)
            self.assertTrue(client.get("/api/auth/status").json()["authenticated"])
            self.assertEqual(client.get("/api/jobs").status_code, 200)

            self.assertEqual(client.post("/api/auth/logout").status_code, 200)
            self.assertEqual(client.get("/api/jobs").status_code, 401)
            bearer = client.get(
                "/api/jobs", headers={"Authorization": "Bearer s3cret-token"}
            )
            self.assertEqual(bearer.status_code, 200)
            self.assertEqual(
                client.get(
                    "/api/jobs", headers={"Authorization": "Bearer wrong"}
                ).status_code,
                401,
            )


class WorkbenchInputValidationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="wb_test_input_"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)

    def _app(self, cfg: WorkbenchConfig):
        return create_app(cfg, command_builder=_quick_builder, preflight_fn=_ok_preflight)

    def test_multipart_upload_valid_and_magic_size_checks(self) -> None:
        cfg = _base_cfg(self.tmp, max_upload_bytes=256)
        app = self._app(cfg)
        with TestClient(app, client=("127.0.0.1", 50000)) as client:
            resp = client.post(
                "/api/jobs",
                files={"image": ("我的截图.png", PNG_BYTES, "image/png")},
                data={
                    "route": "hybrid",
                    "tool": "figma",
                    "preset": "fast",
                    "submitted_by": " 张三 ",
                },
            )
            self.assertEqual(resp.status_code, 201)
            body = resp.json()
            self.assertEqual(body["kind"], "image")
            self.assertEqual(body["route"], "hybrid")
            self.assertEqual(body["tool"], "figma")
            self.assertEqual(body["submitted_by"], "张三")
            self.assertEqual(len(body["source_ip_hash"]), 12)
            self.assertNotIn("image_path", body["request"])
            self.assertTrue(body["request"]["has_image"])
            self.assertEqual(body["request"]["input_filename"], "我的截图.png")
            self.assertEqual(len(list(cfg.uploads_dir.iterdir())), 1)
            done = _wait_terminal(client, body["id"], timeout=8)
            self.assertEqual(done["status"], "succeeded")

            fake = client.post(
                "/api/jobs",
                files={"image": ("fake.png", b"not an image at all", "image/png")},
                data={"route": "hybrid", "tool": "figma"},
            )
            self.assertEqual(fake.status_code, 422)
            self.assertIn("PNG", fake.json()["detail"])

            oversize = client.post(
                "/api/jobs",
                files={"image": ("big.png", b"\x89PNG\r\n\x1a\n" + b"0" * 400, "image/png")},
                data={"route": "hybrid", "tool": "figma"},
            )
            self.assertEqual(oversize.status_code, 413)

            missing_file = client.post(
                "/api/jobs",
                data={"route": "hybrid", "tool": "figma"},
            )
            self.assertEqual(missing_file.status_code, 422)

            bad_combo = client.post(
                "/api/jobs",
                files={"image": ("a.png", PNG_BYTES, "image/png")},
                data={"route": "hybrid", "tool": "svg"},
            )
            self.assertEqual(bad_combo.status_code, 422)
            bad_tier = client.post(
                "/api/jobs",
                files={"image": ("a.png", PNG_BYTES, "image/png")},
                data={"route": "hybrid", "tool": "figma", "tier": "ultra"},
            )
            self.assertEqual(bad_tier.status_code, 422)
            bad_preset_omni = client.post(
                "/api/jobs",
                files={"image": ("a.png", PNG_BYTES, "image/png")},
                data={"route": "omni-cv", "tool": "svg", "preset": "fast"},
            )
            self.assertEqual(bad_preset_omni.status_code, 422)

            wrong_type = client.post(
                "/api/jobs", content=b"{}", headers={"Content-Type": "text/plain"}
            )
            self.assertEqual(wrong_type.status_code, 415)

    def test_default_rejects_image_path_local_path_debug_guarded(self) -> None:
        local_png = self.tmp / "local_shot.png"
        local_png.write_bytes(PNG_BYTES)
        cfg = _base_cfg(self.tmp)
        app = self._app(cfg)
        with TestClient(app, client=("127.0.0.1", 50000)) as client:
            resp = client.post(
                "/api/jobs",
                json={
                    "image_path": str(local_png),
                    "route": "hybrid",
                    "tool": "figma",
                },
            )
            self.assertEqual(resp.status_code, 403)
            self.assertIn("WORKBENCH_ALLOW_LOCAL_PATHS", resp.json()["detail"])
            self.assertFalse(cfg.uploads_dir.exists() and any(cfg.uploads_dir.iterdir()))

        # 开启调试开关后仍禁止局域网远端使用
        cfg2 = _base_cfg(self.tmp, allow_local_paths=True)
        app2 = self._app(cfg2)
        with TestClient(app2, client=("192.168.1.50", 50000)) as remote_client:
            denied = remote_client.post(
                "/api/jobs",
                json={"image_path": str(local_png), "route": "hybrid", "tool": "figma"},
            )
            self.assertEqual(denied.status_code, 403)
            self.assertIn("127.0.0.1", denied.json()["detail"])
        with TestClient(app2, client=("127.0.0.1", 50000)) as local_client:
            allowed = local_client.post(
                "/api/jobs",
                json={"image_path": str(local_png), "route": "omni-cv", "tool": "svg"},
            )
            self.assertEqual(allowed.status_code, 201)
            self.assertEqual(allowed.json()["kind"], "image")
            self.assertEqual(_wait_terminal(local_client, allowed.json()["id"])["status"], "succeeded")

    def test_url_protocol_validation(self) -> None:
        cfg = _base_cfg(self.tmp)
        app = self._app(cfg)
        with TestClient(app, client=("127.0.0.1", 50000)) as client:
            for bad_url in (
                "file:///C:/Windows/win.ini",
                "javascript:alert(1)",
                "data:text/html,<h1>x</h1>",
                "ftp://192.168.1.10/site",
                "not a url",
            ):
                resp = client.post(
                    "/api/jobs",
                    json={"url": bad_url, "route": "dom", "tool": "axure"},
                )
                self.assertEqual(resp.status_code, 422, bad_url)

            bad_route = client.post(
                "/api/jobs",
                json={"url": "http://example.test", "route": "hybrid", "tool": "axure"},
            )
            self.assertEqual(bad_route.status_code, 422)

            ok = client.post(
                "/api/jobs",
                json={
                    "url": "http://192.168.1.20:3000/demo?token=secret123",
                    "route": "dom",
                    "tool": "axure",
                    "submitted_by": "李四",
                },
            )
            self.assertEqual(ok.status_code, 201)
            body = ok.json()
            self.assertEqual(body["kind"], "url")
            self.assertEqual(body["route"], "dom")
            self.assertEqual(body["request"]["url"], "http://192.168.1.20:3000/demo")
            self.assertEqual(_wait_terminal(client, body["id"])["status"], "succeeded")


class WorkbenchArtifactsAndSseTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="wb_test_artifacts_"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.script = _write_script(self.tmp, "hybrid_fake.py", HYBRID_SCRIPT_BODY)

    def _builder(self, job, config):
        return [
            sys.executable,
            "-u",
            str(self.script),
            str(Path(job["job_dir"]) / "out"),
        ]

    def _start_hybrid_job(self, client: TestClient) -> dict:
        resp = client.post(
            "/api/jobs",
            files={"image": ("demo.png", PNG_BYTES, "image/png")},
            data={"route": "hybrid", "tool": "figma", "preset": "fast"},
        )
        self.assertEqual(resp.status_code, 201)
        job = _wait_terminal(client, resp.json()["id"])
        self.assertEqual(job["status"], "succeeded", job.get("error"))
        return job

    def test_artifacts_report_bundle_summary_and_preview_headers(self) -> None:
        cfg = _base_cfg(self.tmp)
        app = create_app(cfg, command_builder=self._builder, preflight_fn=_ok_preflight)
        with TestClient(app, client=("127.0.0.1", 50000)) as client:
            job = self._start_hybrid_job(client)
            job_id = job["id"]
            summary = job["result_summary"]
            self.assertIsNotNone(summary)
            self.assertEqual(summary["report_type"], "hybrid")
            self.assertAlmostEqual(summary["total_seconds"], 0.42)
            self.assertAlmostEqual(summary["cost_usd"], 0.0123)
            self.assertAlmostEqual(summary["editability"], 0.95)
            self.assertEqual(summary["figma_vs_ref"]["within30"], 91.5)
            self.assertEqual(summary["gate_passed"], True)
            self.assertEqual(summary["axure_widgets"], 12)
            self.assertEqual(summary["elements"], 1)

            artifacts = client.get(f"/api/jobs/{job_id}/artifacts")
            self.assertEqual(artifacts.status_code, 200)
            entries = artifacts.json()["artifacts"]
            paths = {entry["path"] for entry in entries}
            roles = {entry["role"] for entry in entries if entry.get("role")}
            self.assertIn("final.html", paths)
            self.assertIn("run_figma/12_design.json", paths)
            self.assertIn("run_figma/figma/export.png", paths)
            self.assertIn("hybrid_report.json", paths)
            self.assertIn("prototype.rp", paths)
            self.assertIn("00_screenshot.png", paths)
            self.assertTrue({"final_html", "design_json", "figma_export", "hybrid_report", "prototype_rp", "screenshot"}.issubset(roles))

            html = client.get(f"/api/jobs/{job_id}/artifacts/final.html")
            self.assertEqual(html.status_code, 200)
            self.assertIn("text/html", html.headers["content-type"])
            self.assertIn("sandbox", html.headers.get("content-security-policy", ""))
            self.assertIn("script-src 'none'", html.headers.get("content-security-policy", ""))
            self.assertEqual(html.headers.get("x-content-type-options"), "nosniff")
            self.assertIn("demo", html.text)

            rp = client.get(f"/api/jobs/{job_id}/artifacts/prototype.rp?download=1")
            self.assertEqual(rp.status_code, 200)
            self.assertEqual(rp.content, b"RP8-TEST-DATA")
            self.assertIn("attachment", rp.headers.get("content-disposition", "").lower())

            report = client.get(f"/api/jobs/{job_id}/report")
            self.assertEqual(report.status_code, 200)
            rbody = report.json()
            self.assertEqual(rbody["source"], "hybrid_report.json")
            self.assertEqual(rbody["report"]["schema_version"], "hybrid-prototype/2.0")
            self.assertEqual(rbody["result_summary"]["axure_widgets"], 12)

            bundle = client.get(f"/api/jobs/{job_id}/bundle.zip")
            self.assertEqual(bundle.status_code, 200)
            self.assertIn("application/zip", bundle.headers["content-type"])
            archive = zipfile.ZipFile(io.BytesIO(bundle.content))
            names = set(archive.namelist())
            self.assertEqual(
                names,
                {
                    "final.html",
                    "12_design.json",
                    "prototype.rp",
                    "00_screenshot.png",
                    "figma_export.png",
                    "hybrid_report.json",
                },
            )
            self.assertIn(b"demo", archive.read("final.html"))
            self.assertEqual(archive.read("prototype.rp"), b"RP8-TEST-DATA")
            self.assertEqual(archive.read("figma_export.png"), bytes.fromhex("89504e470d0a1a0a"))

            # 路径穿越：API 与底层解析双层拦截
            for bad_path in (
                "../request.json",
                "..%2Frequest.json",
                "%2e%2e%2frequest.json",
                "run_figma/../../request.json",
                "C:%5CWindows%5Cwin.ini",
            ):
                resp = client.get(f"/api/jobs/{job_id}/artifacts/{bad_path}")
                self.assertIn(resp.status_code, (400, 404), bad_path)
                self.assertNotIn("route", resp.text)
            job_dir = cfg.jobs_dir / job_id
            with self.assertRaises(ArtifactError) as ctx:
                resolve_artifact_path(job_dir, "../request.json")
            self.assertEqual(ctx.exception.status_code, 400)
            with self.assertRaises(ArtifactError) as ctx2:
                resolve_artifact_path(job_dir, "run_figma/../../request.json")
            self.assertEqual(ctx2.exception.status_code, 400)
            with self.assertRaises(ArtifactError) as ctx3:
                resolve_artifact_path(job_dir, "/etc/passwd")
            self.assertEqual(ctx3.exception.status_code, 400)
            with self.assertRaises(ArtifactError):
                resolve_artifact_path(job_dir, "does-not-exist.png")

    def test_sse_incremental_ids_last_event_id_replay_and_headers(self) -> None:
        cfg = _base_cfg(self.tmp)
        app = create_app(cfg, command_builder=self._builder, preflight_fn=_ok_preflight)
        with TestClient(app, client=("127.0.0.1", 50000)) as client:
            job = self._start_hybrid_job(client)
            job_id = job["id"]
            resp = client.get(f"/api/jobs/{job_id}/events")
            self.assertEqual(resp.status_code, 200)
            self.assertTrue(resp.headers["content-type"].startswith("text/event-stream"))
            self.assertEqual(resp.headers.get("x-accel-buffering"), "no")
            self.assertEqual(resp.headers.get("cache-control"), "no-cache")
            text = resp.text
            self.assertIn("event: done", text)
            self.assertIn("event: status", text)
            self.assertIn("event: stage", text)
            self.assertIn("event: artifact", text)

            events = []
            for block in text.split("\n\n"):
                if not block.strip() or block.startswith(":"):
                    continue
                lines = block.splitlines()
                ev = {}
                for line in lines:
                    if line.startswith("id: "):
                        ev["id"] = int(line[4:])
                    elif line.startswith("event: "):
                        ev["type"] = line[7:]
                    elif line.startswith("data: "):
                        ev["data"] = json.loads(line[6:])
                if "id" in ev:
                    events.append(ev)
            ids = [event["id"] for event in events]
            self.assertEqual(ids, sorted(ids))
            self.assertEqual(len(ids), len(set(ids)))
            self.assertTrue(any(e["type"] == "done" and e["data"]["status"] == "succeeded" for e in events))
            stages = [
                e["data"].get("stage")
                for e in events
                if e["type"] == "stage" and e["data"].get("stage")
            ]
            for expected in ("queued", "preparing", "perception", "r1", "loop", "emit", "done"):
                self.assertIn(expected, stages, stages)
            done_event = next(e for e in events if e["type"] == "done")
            self.assertIn("summary", done_event["data"])
            self.assertEqual(done_event["data"]["summary"]["report_type"], "hybrid")

            # Last-Event-ID 断点重放：只返回更晚的事件
            midpoint = ids[len(ids) // 2]
            replay = client.get(
                f"/api/jobs/{job_id}/events",
                headers={"Last-Event-ID": str(midpoint)},
            )
            self.assertEqual(replay.status_code, 200)
            replay_ids = [
                int(line[4:])
                for line in replay.text.splitlines()
                if line.startswith("id: ")
            ]
            self.assertTrue(replay_ids)
            self.assertTrue(all(i > midpoint for i in replay_ids))
            self.assertEqual(replay_ids[0], events[events.index(next(e for e in events if e["id"] == replay_ids[0]))]["id"])
            self.assertIn("event: done", replay.text)

            # Query 参数 last_event_id 同样支持
            replay_q = client.get(
                f"/api/jobs/{job_id}/events?last_event_id={ids[-1]}"
            )
            self.assertEqual(replay_q.status_code, 200)
            self.assertEqual(replay_q.text.strip(), "")
            self.assertNotIn("id:", replay_q.text)

            # 重启后事件仍可从 SQLite / events.jsonl 重放
            job_dir = cfg.jobs_dir / job_id
            lines = (job_dir / "events.jsonl").read_text(encoding="utf-8").splitlines()
            self.assertEqual(len(lines), len(events))
            self.assertEqual(json.loads(lines[-1])["type"], "done")
            self.assertTrue((job_dir / "job.json").is_file())
            self.assertTrue((job_dir / "request.json").is_file())
            self.assertTrue((job_dir / "stdout.log").is_file())

    def test_manifest_summary_axure_widgets_and_editability(self) -> None:
        script = _write_script(self.tmp, "manifest_fake.py", MANIFEST_SCRIPT_BODY)

        def builder(job, config):
            return [sys.executable, "-u", str(script), str(Path(job["job_dir"]) / "out")]

        cfg = _base_cfg(self.tmp)
        app = create_app(cfg, command_builder=builder, preflight_fn=_ok_preflight)
        with TestClient(app, client=("127.0.0.1", 50000)) as client:
            resp = client.post(
                "/api/jobs",
                json={"url": "http://example.test/page", "route": "dom", "tool": "axure"},
            )
            self.assertEqual(resp.status_code, 201)
            job = _wait_terminal(client, resp.json()["id"])
            self.assertEqual(job["status"], "succeeded", job.get("error"))
            summary = job["result_summary"]
            self.assertEqual(summary["report_type"], "manifest")
            self.assertEqual(summary["total_seconds"], 1.25)
            self.assertEqual(summary["cost_usd"], 0.0)
            self.assertEqual(summary["axure_widgets"], 42)
            self.assertEqual(summary["elements"], 2)
            self.assertAlmostEqual(summary["editability"], 0.5)
            self.assertEqual(summary["axure"]["content_mismatches"], 0)


class WorkbenchQueueAndWorkerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="wb_test_queue_"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)

    def test_single_lane_fifo_queue_position_persistence(self) -> None:
        script = _write_script(self.tmp, "fifo_fake.py", FIFO_SCRIPT_BODY)
        log_path = self.tmp / "fifo_runs.jsonl"
        release_path = self.tmp / "fifo_release.flag"

        def builder(job, config):
            return [
                sys.executable,
                "-u",
                str(script),
                str(Path(job["job_dir"]) / "out"),
                str(log_path),
                str(release_path),
            ]

        cfg = _base_cfg(self.tmp)
        app = create_app(cfg, command_builder=builder, preflight_fn=_ok_preflight)
        with TestClient(app, client=("127.0.0.1", 50000)) as client:
            first = client.post(
                "/api/jobs",
                json={"url": "http://example.test/1", "route": "dom", "tool": "axure", "submitted_by": "甲"},
            ).json()
            _wait_until(
                lambda: client.get(f"/api/jobs/{first['id']}").json()["status"] == "running",
                timeout=5,
            )
            second = client.post(
                "/api/jobs",
                json={"url": "http://example.test/2", "route": "dom", "tool": "axure", "submitted_by": "甲"},
            ).json()
            third = client.post(
                "/api/jobs",
                json={"url": "http://example.test/3", "route": "dom", "tool": "axure", "submitted_by": "乙"},
            ).json()
            self.assertEqual(second["status"], "queued")
            self.assertEqual(second["queue_position"], 1)
            self.assertEqual(third["queue_position"], 2)

            listed = client.get("/api/jobs?submitted_by=甲").json()
            self.assertEqual(listed["total"], 2)
            self.assertEqual({item["id"] for item in listed["jobs"]}, {first["id"], second["id"]})

            self.assertEqual(
                client.get(f"/api/jobs/{first['id']}").json()["status"], "running"
            )
            release_path.write_text("go", encoding="utf-8")
            done1 = _wait_terminal(client, first["id"])
            done2 = _wait_terminal(client, second["id"])
            done3 = _wait_terminal(client, third["id"])
            for job in (done1, done2, done3):
                self.assertEqual(job["status"], "succeeded")
                self.assertIsNone(job["queue_position"])
            self.assertGreaterEqual(done2["started_at"], done1["finished_at"] - 0.02)
            self.assertGreaterEqual(done3["started_at"], done2["finished_at"] - 0.02)

            runs = [json.loads(line) for line in log_path.read_text(encoding="utf-8").splitlines()]
            self.assertEqual(len(runs), 3)
            for earlier, later in zip(runs, runs[1:]):
                self.assertGreaterEqual(later["t0"], earlier["t1"] - 0.02)

            # 运行期间单实例锁被持有
            lock = FileLock(str(cfg.lock_path), timeout=0)
            with self.assertRaises(FileLockTimeout):
                lock.acquire(timeout=0)

        # SQLite 持久化：重新打开同一数据目录仍能查到历史任务
        cfg2 = _base_cfg(self.tmp)
        app2 = create_app(cfg2, command_builder=_quick_builder, preflight_fn=_ok_preflight)
        with TestClient(app2, client=("127.0.0.1", 50000)) as client2:
            fetched = client2.get(f"/api/jobs/{first['id']}")
            self.assertEqual(fetched.status_code, 200)
            self.assertEqual(fetched.json()["status"], "succeeded")
            self.assertEqual(client2.get("/api/jobs").json()["total"], 3)

    def test_restart_marks_running_job_interrupted_without_rerun(self) -> None:
        cfg = _base_cfg(self.tmp)
        cfg.ensure_dirs()
        db = WorkbenchDB(cfg.db_path)
        job_id = "crashjob001"
        job_dir = cfg.jobs_dir / job_id
        job_dir.mkdir(parents=True)
        req = {"route": "dom", "tool": "axure", "url": "http://example.test/crash"}
        (job_dir / "request.json").write_text(json.dumps(req), encoding="utf-8")
        now = time.time() - 5
        db.insert_job(
            {
                "id": job_id,
                "kind": "url",
                "route": "dom",
                "tool": "axure",
                "submitted_by": "crash",
                "status": "running",
                "stage": "perception",
                "request_json": json.dumps(req),
                "job_dir": str(job_dir),
                "created_at": now,
                "started_at": now,
            }
        )
        db.close()
        called = []

        def builder(job, config):
            called.append(job["id"])
            return [sys.executable, "-c", "pass"]

        app = create_app(cfg, command_builder=builder, preflight_fn=_ok_preflight)
        with TestClient(app, client=("127.0.0.1", 50000)) as client:
            body = client.get(f"/api/jobs/{job_id}").json()
            self.assertEqual(body["status"], "interrupted")
            self.assertEqual(body["stage"], "done")
            self.assertIn("服务重启", body["error"])
            events = client.get(f"/api/jobs/{job_id}/events").text
            self.assertIn("event: done", events)
            self.assertIn('"status":"interrupted"', events.replace(" ", ""))
            self.assertEqual(called, [])

    def test_cancel_running_kills_process_tree_and_queued_cancel(self) -> None:
        script = _write_script(self.tmp, "cancel_fake.py", CANCEL_SCRIPT_BODY)
        pidfile = self.tmp / "tree_pids.json"

        def builder(job, config):
            return [
                sys.executable,
                "-u",
                str(script),
                str(pidfile),
                str(Path(job["job_dir"]) / "out"),
            ]

        cfg = _base_cfg(self.tmp)
        app = create_app(cfg, command_builder=builder, preflight_fn=_ok_preflight)
        with TestClient(app, client=("127.0.0.1", 50000)) as client:
            first = client.post(
                "/api/jobs",
                files={"image": ("slow.png", PNG_BYTES, "image/png")},
                data={"route": "hybrid", "tool": "figma"},
            ).json()
            pids = _wait_until(
                lambda: json.loads(pidfile.read_text(encoding="utf-8"))
                if pidfile.is_file()
                else None,
                timeout=8,
            )
            parent_pid = int(pids["parent"])
            child_pid = int(pids["child"])
            self.assertTrue(_pid_alive(parent_pid))
            self.assertTrue(_pid_alive(child_pid))

            second = client.post(
                "/api/jobs",
                json={"url": "http://example.test/queued", "route": "dom", "tool": "axure"},
            ).json()
            self.assertEqual(second["status"], "queued")
            cancel_queued = client.post(f"/api/jobs/{second['id']}/cancel")
            self.assertEqual(cancel_queued.status_code, 200)
            self.assertEqual(cancel_queued.json()["status"], "cancelled")
            self.assertIn("排队", cancel_queued.json()["error"])
            self.assertEqual(
                client.post(f"/api/jobs/{second['id']}/cancel").status_code, 409
            )

            cancel_resp = client.post(f"/api/jobs/{first['id']}/cancel")
            self.assertEqual(cancel_resp.status_code, 200)
            done = _wait_terminal(client, first["id"], timeout=10)
            self.assertEqual(done["status"], "cancelled")
            self.assertIn("取消", done["error"])
            self.assertFalse(_pid_alive(parent_pid))
            self.assertFalse(_pid_alive(child_pid))
            self.assertEqual(client.post(f"/api/jobs/{first['id']}/cancel").status_code, 409)
            events = client.get(f"/api/jobs/{first['id']}/events").text
            self.assertIn("event: done", events)
            self.assertIn("cancelled", events)

    def test_preflight_fail_fast_never_spawns_engine(self) -> None:
        marker = self.tmp / "engine_spawned.txt"
        called = []

        def sentinel_builder(job, config):
            called.append(job["id"])
            marker.write_text("called", encoding="utf-8")
            return [sys.executable, "-u", "-c", "print('should not run')"]

        # v3.1.0：默认无头（plan）不再检查 :8765；旧直连桥模式通过显式 figma_emitter 验证 fail-fast
        cfg = _base_cfg(self.tmp, figma_emitter="legacy")
        app = create_app(cfg, command_builder=sentinel_builder)
        with TestClient(app, client=("127.0.0.1", 50000)) as client:
            figma_job = client.post(
                "/api/jobs",
                files={"image": ("a.png", PNG_BYTES, "image/png")},
                data={"route": "hybrid", "tool": "figma"},
            ).json()
            done = _wait_terminal(client, figma_job["id"], timeout=8)
            self.assertEqual(done["status"], "failed")
            self.assertIn("Figma Bridge", done["error"])
            self.assertIn("未运行或不可达", done["error"])
            self.assertIn("未产生模型费用", done["error"])
            self.assertIsNone(done["exit_code"])

            omni_job = client.post(
                "/api/jobs",
                files={"image": ("b.png", PNG_BYTES, "image/png")},
                data={"route": "omni-cv", "tool": "axure"},
            ).json()
            done2 = _wait_terminal(client, omni_job["id"], timeout=8)
            self.assertEqual(done2["status"], "failed")
            self.assertIn("OmniParser", done2["error"])
            self.assertIn("未运行或不可达", done2["error"])

        self.assertFalse(marker.exists())
        self.assertEqual(called, [])

    def test_preflight_headless_plan_skips_bridge_and_legacy_keeps_fail_fast(self) -> None:
        from src.workbench import preflight as preflight_mod

        cfg = _base_cfg(self.tmp)  # 默认 figma_emitter="plan"（无头）
        self.assertEqual(cfg.figma_emitter, "plan")
        with mock.patch.object(
            preflight_mod,
            "probe_llm_key",
            return_value={"name": "llm_key", "ok": True, "present": True, "env": "VISION_API_KEY"},
        ) as llm_probe, mock.patch.object(
            preflight_mod, "probe_figma_bridge"
        ) as bridge_probe:
            plan = preflight_mod.run_preflight(
                {"route": "hybrid", "tool": "figma", "kind": "image"}, cfg
            )
            self.assertTrue(plan["ok"], plan)
            self.assertFalse(bridge_probe.called)
            self.assertTrue(llm_probe.called)

            legacy_cfg = _base_cfg(self.tmp, figma_emitter="legacy")
            bridge_probe.return_value = {"reachable": False, "ok": False, "ws_ok": False}
            legacy = preflight_mod.run_preflight(
                {"route": "hybrid", "tool": "figma", "kind": "image"}, legacy_cfg
            )
            self.assertFalse(legacy["ok"])
            self.assertTrue(any("Figma Bridge" in err for err in legacy["errors"]))

    def test_preflight_llm_key_and_reuse_skip(self) -> None:
        from src.workbench import preflight as preflight_mod

        cfg = _base_cfg(self.tmp)
        with mock.patch.object(
            preflight_mod,
            "probe_llm_key",
            return_value={"name": "llm_key", "ok": False, "present": False, "env": "VISION_API_KEY"},
        ):
            normal = preflight_mod.run_preflight(
                {"route": "hybrid", "tool": "axure", "kind": "image"}, cfg
            )
            self.assertFalse(normal["ok"])
            self.assertTrue(any("VISION_API_KEY" in err for err in normal["errors"]))
            reuse = preflight_mod.run_preflight(
                {"route": "hybrid", "tool": "axure", "kind": "reuse", "reuse_of": "src"}, cfg
            )
            self.assertTrue(reuse["ok"], reuse)
            self.assertEqual(reuse["checks"], [])


class WorkbenchRedactionAndReuseTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="wb_test_reuse_"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)

    def test_logs_errors_redacted(self) -> None:
        script = _write_script(self.tmp, "redact_fake.py", REDACT_SCRIPT_BODY)
        cfg = _base_cfg(self.tmp)

        def builder(job, config):
            return [sys.executable, "-u", str(script)]

        app = create_app(cfg, command_builder=builder, preflight_fn=_ok_preflight)
        with TestClient(app, client=("127.0.0.1", 50000)) as client:
            job = client.post(
                "/api/jobs",
                json={"url": "http://example.test/redact", "route": "dom", "tool": "axure"},
            ).json()
            done = _wait_terminal(client, job["id"], timeout=8)
            self.assertEqual(done["status"], "failed")
            for secret in ("TOPSECRET123", "KEYVALUE123456", "OTHERKEY999"):
                self.assertNotIn(secret, json.dumps(done, ensure_ascii=False))
            stdout = client.get(f"/api/jobs/{job['id']}/logs?stream=stdout&tail=50").json()
            stderr = client.get(f"/api/jobs/{job['id']}/logs?stream=stderr&tail=50").json()
            stdout_text = "\n".join(stdout["lines"])
            stderr_text = "\n".join(stderr["lines"])
            self.assertNotIn("TOPSECRET123", stdout_text)
            self.assertNotIn("KEYVALUE123456", stdout_text)
            self.assertNotIn("OTHERKEY999", stderr_text)
            self.assertIn("[REDACTED]", stdout_text)
            self.assertIn("[REDACTED]", stderr_text)
            self.assertEqual(
                client.get(f"/api/jobs/{job['id']}/logs?stream=bogus").status_code, 422
            )

    def test_hybrid_reuse_command_construction_and_job_flow(self) -> None:
        source_script = _write_script(self.tmp, "hybrid_source.py", HYBRID_SCRIPT_BODY)
        reuse_script = _write_script(
            self.tmp,
            "hybrid_reuse.py",
            r'''
import json, pathlib, sys
out = pathlib.Path(sys.argv[1])
required = ["grounding_pack.json", "hybrid_report.json", "final.html"]
for name in required:
    if not (out / name).is_file():
        print("missing " + name, file=sys.stderr, flush=True)
        sys.exit(7)
ax = out / "ax1"
ax.mkdir(parents=True, exist_ok=True)
(ax / "prototype.rp").write_bytes(b"RP8-REUSED")
(ax / "12_design.json").write_text(json.dumps({"elements": []}), encoding="utf-8")
print("[hybrid] winner=round1 gate=ok total=0.0s", flush=True)
''',
        )
        calls = []

        def builder(job, config):
            calls.append(dict(job))
            out = str(Path(job["job_dir"]) / "out")
            if job["kind"] == "reuse":
                return [sys.executable, "-u", str(reuse_script), out]
            return [sys.executable, "-u", str(source_script), out]

        cfg = _base_cfg(self.tmp)
        app = create_app(cfg, command_builder=builder, preflight_fn=_ok_preflight)
        with TestClient(app, client=("127.0.0.1", 50000)) as client:
            resp = client.post(
                "/api/jobs",
                files={"image": ("source.png", PNG_BYTES, "image/png")},
                data={"route": "hybrid", "tool": "figma", "preset": "fast", "tier": "medium"},
            )
            self.assertEqual(resp.status_code, 201)
            source_id = resp.json()["id"]
            source_done = _wait_terminal(client, source_id)
            self.assertEqual(source_done["status"], "succeeded")
            # 源目录不含 grounding_pack.json 时复用应 409（真实 hybrid 会产出它）
            source_out = cfg.jobs_dir / source_id / "out"
            (source_out / "grounding_pack.json").write_text(
                json.dumps({"schema_version": "hybrid-grounding-pack/2.5"}), encoding="utf-8"
            )
            reuse_resp = client.post(
                f"/api/jobs/{source_id}/reuse",
                json={"tool": "axure", "submitted_by": "复用测试"},
            )
            self.assertEqual(reuse_resp.status_code, 201)
            reuse_job = reuse_resp.json()
            self.assertEqual(reuse_job["kind"], "reuse")
            self.assertEqual(reuse_job["tool"], "axure")
            self.assertEqual(reuse_job["reuse_of"], source_id)
            self.assertEqual(reuse_job["parent_job_id"], source_id)
            self.assertEqual(reuse_job["route"], "hybrid")

            reuse_done = _wait_terminal(client, reuse_job["id"], timeout=10)
            self.assertEqual(reuse_done["status"], "succeeded", reuse_done)
            reuse_out = cfg.jobs_dir / reuse_job["id"] / "out"
            self.assertTrue((reuse_out / "ax1" / "prototype.rp").is_file())
            self.assertTrue((reuse_out / "final.html").is_file())
            self.assertTrue((reuse_out / "grounding_pack.json").is_file())

            reuse_record = next(job for job in calls if job["kind"] == "reuse")
            cmd = build_engine_command(reuse_record, cfg)
            self.assertEqual(cmd[:4], [sys.executable, "-u", "-m", "src.main"])
            self.assertIn("--hybrid-reuse", cmd)
            self.assertIn("--route", cmd)
            self.assertEqual(cmd[cmd.index("--route") + 1], "hybrid")
            self.assertEqual(cmd[cmd.index("--tool") + 1], "axure")
            self.assertEqual(cmd[cmd.index("--hybrid-preset") + 1], "fast")
            self.assertEqual(cmd[cmd.index("--tier") + 1], "medium")
            self.assertNotIn("--generate-twice", cmd)
            self.assertEqual(cmd[cmd.index("--image") + 1], str(cfg.uploads_dir / next(iter(cfg.uploads_dir.iterdir())).name))

            # tool 校验 & 终态/非 hybrid 校验
            self.assertEqual(
                client.post(f"/api/jobs/{source_id}/reuse", json={"tool": "svg"}).status_code,
                422,
            )
            failed_job = client.post(
                "/api/jobs", json={"url": "http://example.test/x", "route": "dom", "tool": "axure"}
            ).json()
            _wait_terminal(client, failed_job["id"])
            # source job 的图片被删除后复用 409
            for upload in cfg.uploads_dir.iterdir():
                upload.unlink()
            gone = client.post(f"/api/jobs/{source_id}/reuse", json={"tool": "figma"})
            self.assertEqual(gone.status_code, 409)

    def test_retry_creates_new_job_from_original_request(self) -> None:
        cfg = _base_cfg(self.tmp)
        app = create_app(cfg, command_builder=_quick_builder, preflight_fn=_ok_preflight)
        with TestClient(app, client=("127.0.0.1", 50000)) as client:
            created = client.post(
                "/api/jobs",
                files={"image": ("retry.png", PNG_BYTES, "image/png")},
                data={"route": "hybrid", "tool": "figma", "preset": "fast", "submitted_by": "重试人"},
            )
            self.assertEqual(created.status_code, 201)
            first = created.json()
            self.assertEqual(first["status"], "queued")
            _wait_terminal(client, first["id"])
            retry_resp = client.post(
                f"/api/jobs/{first['id']}/retry", json={"submitted_by": "重试人2"}
            )
            self.assertEqual(retry_resp.status_code, 201)
            retried = retry_resp.json()
            self.assertNotEqual(retried["id"], first["id"])
            self.assertEqual(retried["parent_job_id"], first["id"])
            self.assertEqual(retried["submitted_by"], "重试人2")
            self.assertEqual(retried["route"], "hybrid")
            self.assertEqual(retried["tool"], "figma")
            self.assertEqual(retried["preset"], "fast")
            self.assertEqual(_wait_terminal(client, retried["id"])["status"], "succeeded")

            url_job = client.post(
                "/api/jobs",
                json={"url": "http://example.test/retry", "route": "dom", "tool": "axure"},
            ).json()
            _wait_terminal(client, url_job["id"])
            url_retry = client.post(f"/api/jobs/{url_job['id']}/retry")
            self.assertEqual(url_retry.status_code, 201)
            self.assertEqual(url_retry.json()["parent_job_id"], url_job["id"])
            self.assertEqual(_wait_terminal(client, url_retry.json()["id"])["status"], "succeeded")
            self.assertEqual(client.post("/api/jobs/no_such_job/retry").status_code, 404)

    def test_build_engine_command_variants(self) -> None:
        tmp_job_dir = str(self.tmp / "jobs" / "j1")
        cfg = _base_cfg(self.tmp)
        hybrid_job = {
            "kind": "image",
            "route": "hybrid",
            "tool": "figma",
            "preset": "refine",
            "tier": "flagship",
            "request_json": json.dumps(
                {"route": "hybrid", "tool": "figma", "image_path": "/tmp/a.png", "generate_twice": True}
            ),
            "job_dir": tmp_job_dir,
        }
        cmd = build_engine_command(hybrid_job, cfg)
        self.assertEqual(cmd[:4], [sys.executable, "-u", "-m", "src.main"])
        self.assertEqual(cmd[cmd.index("--image") + 1], "/tmp/a.png")
        self.assertEqual(cmd[cmd.index("--route") + 1], "hybrid")
        self.assertEqual(cmd[cmd.index("--tool") + 1], "figma")
        self.assertEqual(cmd[cmd.index("--hybrid-preset") + 1], "refine")
        self.assertEqual(cmd[cmd.index("--tier") + 1], "flagship")
        self.assertNotIn("--generate-twice", cmd)
        self.assertEqual(cmd[cmd.index("--output-dir") + 1], str(Path(tmp_job_dir) / "out"))

        hybrid_axure = dict(hybrid_job, tool="axure")
        cmd2 = build_engine_command(hybrid_axure, cfg)
        self.assertIn("--generate-twice", cmd2)

        omni_job = {
            "kind": "image",
            "route": "omni-cv",
            "tool": "axure",
            "preset": None,
            "tier": None,
            "request_json": json.dumps({"image_path": "/tmp/b.png", "route": "omni-cv", "tool": "axure"}),
            "job_dir": tmp_job_dir,
        }
        cmd3 = build_engine_command(omni_job, cfg)
        self.assertEqual(cmd3[cmd3.index("--route") + 1], "omni-cv")
        self.assertNotIn("--hybrid-preset", cmd3)

        url_job = {
            "kind": "url",
            "route": "dom",
            "tool": "svg",
            "request_json": json.dumps({"url": "http://example.test/x", "route": "dom", "tool": "svg"}),
            "job_dir": tmp_job_dir,
        }
        cmd4 = build_engine_command(url_job, cfg)
        self.assertEqual(cmd4[cmd4.index("--url") + 1], "http://example.test/x")
        self.assertEqual(cmd4[cmd4.index("--route") + 1], "dom")
        self.assertEqual(cmd4[cmd4.index("--tool") + 1], "svg")

        reuse_job = {
            "kind": "reuse",
            "route": "hybrid",
            "tool": "axure",
            "preset": "fast",
            "tier": None,
            "reuse_of": "abc",
            "request_json": json.dumps(
                {"route": "hybrid", "tool": "axure", "preset": "fast", "image_path": "/tmp/c.png"}
            ),
            "job_dir": tmp_job_dir,
        }
        cmd5 = build_engine_command(reuse_job, cfg)
        self.assertIn("--hybrid-reuse", cmd5)
        self.assertEqual(cmd5[cmd5.index("--tool") + 1], "axure")
        self.assertEqual(cmd5[cmd5.index("--image") + 1], "/tmp/c.png")
        self.assertNotIn("--generate-twice", cmd5)


class WorkbenchServiceControlTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="wb_test_services_"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)

    def test_service_start_local_only_and_unknown(self) -> None:
        cfg = _base_cfg(self.tmp)
        app = create_app(cfg, command_builder=_quick_builder, preflight_fn=_ok_preflight)
        with TestClient(app, client=("192.168.1.50", 50000)) as remote_client:
            denied = remote_client.post("/api/services/figma_bridge/start")
            self.assertEqual(denied.status_code, 403)
            self.assertIn("仅允许宿主机本机", denied.json()["detail"])
            self.assertEqual(
                remote_client.post("/api/services/does_not_exist/start").status_code,
                404,
            )

        with TestClient(app, client=("127.0.0.1", 50000)) as local_client:
            self.assertEqual(
                local_client.post("/api/services/unknown_service/start").status_code, 404
            )
            called = {}

            def fake_start(name: str):
                called["name"] = name
                return {
                    "name": name,
                    "started": True,
                    "already_running": False,
                    "pid": 12345,
                    "log_file": f"services/{name}.log",
                    "ready": False,
                    "probe": {"ok": False},
                }

            app.state.services.start = fake_start
            allowed = local_client.post("/api/services/figma_bridge/start")
            self.assertEqual(allowed.status_code, 200)
            self.assertEqual(called["name"], "figma_bridge")
            self.assertTrue(allowed.json()["started"])

    def test_service_start_remote_allowed_when_explicitly_enabled(self) -> None:
        cfg = _base_cfg(self.tmp, allow_remote_service_control=True)
        app = create_app(cfg, command_builder=_quick_builder, preflight_fn=_ok_preflight)
        with TestClient(app, client=("192.168.1.50", 50000)) as remote_client:
            app.state.services.start = lambda name: {"name": name, "started": True}
            resp = remote_client.post("/api/services/omniparser/start")
            self.assertEqual(resp.status_code, 200)
            self.assertEqual(resp.json()["name"], "omniparser")


if __name__ == "__main__":
    unittest.main()
