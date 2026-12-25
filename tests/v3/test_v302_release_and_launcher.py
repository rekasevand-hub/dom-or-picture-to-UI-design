"""v3.0.2 发布与启动器测试（反馈闭环 / 双轨打包 / CLI 守卫 / 脚本 / UI 微调静态检查）。"""

from __future__ import annotations

import base64
import contextlib
import hashlib
import io
import json
import os
import socket
import sqlite3
import sys
import tempfile
import time
import tomllib
import types
import unittest
from datetime import datetime
from pathlib import Path
from unittest import mock

from fastapi.testclient import TestClient

from src.tuning import feedback as tuning_feedback
from src.workbench import __version__ as wb_version
from src.workbench.__main__ import (
    build_parser,
    check_interpreter_guard,
    config_from_args,
    format_banner,
)
from src.workbench.app import create_app
from src.workbench.config import PROJECT_ROOT, WorkbenchConfig
from src.workbench.db import WorkbenchDB
from src.workbench.feedback import (
    FEEDBACK_TAGS,
    MAX_FEEDBACK_NOTE,
    normalize_feedback_payload,
    normalize_url_for_feedback,
)
from src.workbench.schemas import WorkbenchInputError

PNG_BYTES = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
)
STATIC_DIR = PROJECT_ROOT / "src" / "workbench" / "static"
TERMINAL = {"succeeded", "failed", "cancelled", "interrupted"}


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


def _app(cfg: WorkbenchConfig):
    return create_app(cfg, command_builder=_quick_builder, preflight_fn=_ok_preflight)


def _wait_terminal(client: TestClient, job_id: str, timeout: float = 15.0) -> dict:
    deadline = time.time() + timeout
    last = None
    while time.time() < deadline:
        resp = client.get(f"/api/jobs/{job_id}")
        if resp.status_code == 200:
            body = resp.json()
            last = body
            if body["status"] in TERMINAL:
                return body
        time.sleep(0.05)
    raise AssertionError(f"任务未进入终态，最后状态: {last!r}")


class FeedbackApiTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="wb_test_v302_feedback_"))
        self.cfg = _cfg(self.tmp)
        self.app = _app(self.cfg)
        self.feedback_path = self.cfg.data_dir / "feedback.jsonl"

    def _submit_url_job(self, client: TestClient, url: str = "http://example.test/page?x=1", submitted_by: str = "验收-八哥") -> dict:
        resp = client.post(
            "/api/jobs",
            json={"url": url, "route": "dom", "tool": "axure", "submitted_by": submitted_by},
        )
        self.assertEqual(resp.status_code, 201, resp.text)
        return _wait_terminal(client, resp.json()["id"])

    def _submit_image_job(self, client: TestClient, submitted_by: str = "图图") -> dict:
        resp = client.post(
            "/api/jobs",
            files={"image": ("shot.png", PNG_BYTES, "image/png")},
            data={"route": "omni-cv", "tool": "svg", "submitted_by": submitted_by},
        )
        self.assertEqual(resp.status_code, 201, resp.text)
        return _wait_terminal(client, resp.json()["id"])

    def test_feedback_requires_terminal_and_rejects_invalid_payload(self) -> None:
        with TestClient(self.app, client=("127.0.0.1", 50000)) as client:
            job = self._submit_url_job(client)
            job_id = job["id"]

            for bad in (
                {"verdict": "meh"},
                {"verdict": ""},
                {"verdict": "down", "tags": ["不存在的标签"]},
                {"verdict": "down", "tags": "布局错位"},
                {"verdict": "down", "tags": [1, 2]},
                {"verdict": "down", "note": "x" * (MAX_FEEDBACK_NOTE + 1)},
                {"verdict": "down", "note": 123},
            ):
                resp = client.post(f"/api/jobs/{job_id}/feedback", json=bad)
                self.assertEqual(resp.status_code, 422, (bad, resp.text))

            # 未终态任务拒绝
            db: WorkbenchDB = self.app.state.db
            running_job_id = "runningfb01"
            db.insert_job(
                {
                    "id": running_job_id,
                    "kind": "url",
                    "route": "dom",
                    "tool": "axure",
                    "status": "running",
                    "stage": "perception",
                    "request_json": json.dumps({"route": "dom", "tool": "axure", "url": "http://example.test/running"}),
                    "job_dir": str(self.cfg.jobs_dir / running_job_id),
                }
            )
            denied = client.post(f"/api/jobs/{running_job_id}/feedback", json={"verdict": "up"})
            self.assertEqual(denied.status_code, 409)
            self.assertIn("尚未结束", denied.json()["detail"])
            missing = client.post("/api/jobs/not_exist/feedback", json={"verdict": "up"})
            self.assertEqual(missing.status_code, 404)
            self.assertEqual(client.get("/api/jobs/not_exist/feedback").status_code, 404)
            queued_view = client.get(f"/api/jobs/{running_job_id}/feedback")
            self.assertEqual(queued_view.status_code, 200)
            self.assertIsNone(queued_view.json()["feedback"])
            # 任务详情与列表在无反馈时返回 null
            self.assertIsNone(job.get("feedback"))
            listed = client.get("/api/jobs?limit=10").json()
            for item in listed["jobs"]:
                self.assertIn("feedback", item)
                self.assertIsNone(item["feedback"])

    def test_feedback_upsert_dual_write_and_tuning_loader(self) -> None:
        url = "HTTP://Example.TEST:80/page?x=1#frag"
        normalized_url = normalize_url_for_feedback(url)
        expected_url_sha = hashlib.sha256(normalized_url.encode("utf-8")).hexdigest()
        with TestClient(self.app, client=("127.0.0.1", 50000)) as client:
            url_job = self._submit_url_job(client, url=url, submitted_by="验收-八哥")
            url_job_id = url_job["id"]

            secret = "KEYVALUE123456"
            down = client.post(
                f"/api/jobs/{url_job_id}/feedback",
                json={
                    "verdict": "down",
                    "tags": ["布局错位", "图层难编辑", "布局错位"],
                    "note": f"  卡片间距偏了 api_key={secret}  ",
                },
            )
            self.assertEqual(down.status_code, 200, down.text)
            body = down.json()
            self.assertEqual(body["job_id"], url_job_id)
            fb = body["feedback"]
            self.assertEqual(fb["verdict"], "down")
            self.assertEqual(fb["tags"], ["布局错位", "图层难编辑"])
            self.assertNotIn(secret, fb["note"])
            self.assertIn("REDACTED", fb["note"])
            self.assertIsInstance(fb["updated_at"], float)

            # GET /feedback + 详情 + 列表摘要均带当前反馈
            got = client.get(f"/api/jobs/{url_job_id}/feedback").json()
            self.assertEqual(got["feedback"]["verdict"], "down")
            detail = client.get(f"/api/jobs/{url_job_id}").json()
            self.assertEqual(detail["feedback"]["tags"], ["布局错位", "图层难编辑"])
            listed = client.get("/api/jobs").json()
            listed_item = next(item for item in listed["jobs"] if item["id"] == url_job_id)
            self.assertEqual(listed_item["feedback"]["verdict"], "down")

            # 同一任务更新为 up（覆盖 DB；JSONL 追加新行，read_feedback 取最后一条）
            updated = client.post(f"/api/jobs/{url_job_id}/feedback", json={"verdict": "up"})
            self.assertEqual(updated.status_code, 200)
            self.assertEqual(updated.json()["feedback"]["verdict"], "up")
            self.assertEqual(updated.json()["feedback"]["tags"], [])
            self.assertEqual(updated.json()["feedback"]["note"], "")

            # 图片任务：sha256 取上传文件真实字节
            img_job = self._submit_image_job(client)
            img_job_id = img_job["id"]
            img_fb = client.post(
                f"/api/jobs/{img_job_id}/feedback",
                json={"verdict": "down", "tags": ["样式偏差"], "note": "颜色有偏差"},
            )
            self.assertEqual(img_fb.status_code, 200, img_fb.text)

            # /api/feedback 列表（最近 100 条，倒序）
            listed_fb = client.get("/api/feedback?limit=100")
            self.assertEqual(listed_fb.status_code, 200)
            payload = listed_fb.json()
            self.assertGreaterEqual(payload["total"], 2)
            by_job = {item["job_id"]: item for item in payload["items"]}
            self.assertIn(url_job_id, by_job)
            self.assertIn(img_job_id, by_job)
            self.assertEqual(by_job[url_job_id]["verdict"], "up")
            self.assertEqual(by_job[url_job_id]["submitted_by"], "验收-八哥")
            self.assertEqual(by_job[img_job_id]["tags"], ["样式偏差"])
            self.assertEqual(by_job[img_job_id]["submitted_by"], "图图")
            self.assertEqual(client.get("/api/feedback?limit=0").status_code, 422)

        # ── JSONL 双写文件校验 ───────────────────────────────
        self.assertTrue(self.feedback_path.is_file(), self.feedback_path)
        lines = [json.loads(line) for line in self.feedback_path.read_text(encoding="utf-8").splitlines() if line.strip()]
        self.assertEqual(len(lines), 3, lines)  # url down + url up + image down
        url_records = [rec for rec in lines if rec.get("job_id") == url_job_id]
        self.assertEqual([rec["verdict"] for rec in url_records], ["down", "up"])
        rec_down = url_records[0]
        for key in ("sha256", "verdict", "tags", "note", "profile_id", "ts", "job_id", "route", "tool", "tier", "preset", "submitted_by"):
            self.assertIn(key, rec_down, key)
        self.assertEqual(rec_down["sha256"], expected_url_sha)
        self.assertEqual(rec_down["profile_id"], "default")
        self.assertEqual(rec_down["route"], "dom")
        self.assertEqual(rec_down["tool"], "axure")
        self.assertEqual(rec_down["submitted_by"], "验收-八哥")
        self.assertEqual(rec_down["tags"], ["布局错位", "图层难编辑"])
        self.assertNotIn(secret, rec_down["note"])
        datetime.fromisoformat(rec_down["ts"])  # 合法 ISO8601
        img_record = next(rec for rec in lines if rec.get("job_id") == img_job_id)
        self.assertEqual(img_record["sha256"], hashlib.sha256(PNG_BYTES).hexdigest())
        self.assertEqual(img_record["verdict"], "down")
        self.assertEqual(img_record["route"], "omni-cv")
        self.assertEqual(img_record["tool"], "svg")

        # ── 直接被 src/tuning/feedback.py 解析（无异常，最后一条生效） ──
        table = tuning_feedback.read_feedback(self.feedback_path)
        self.assertIn(expected_url_sha, table)
        self.assertIn(hashlib.sha256(PNG_BYTES).hexdigest(), table)
        self.assertEqual(table[expected_url_sha]["verdict"], "up")
        self.assertEqual(table[expected_url_sha]["tags"], [])
        self.assertEqual(table[hashlib.sha256(PNG_BYTES).hexdigest()]["verdict"], "down")
        self.assertEqual(table[hashlib.sha256(PNG_BYTES).hexdigest()]["tags"], ["样式偏差"])
        weights = tuning_feedback.sample_weights(
            [expected_url_sha, hashlib.sha256(PNG_BYTES).hexdigest()],
            path=self.feedback_path,
        )
        self.assertEqual(weights[expected_url_sha], tuning_feedback.UP_WEIGHT)
        self.assertEqual(weights[hashlib.sha256(PNG_BYTES).hexdigest()], tuning_feedback.DOWN_WEIGHT)

    def test_feedback_requires_auth_when_token_enabled(self) -> None:
        cfg = _cfg(self.tmp / "token_case", access_token="wb-secret-token")
        app = _app(cfg)
        with TestClient(app, client=("127.0.0.1", 50000)) as client:
            self.assertEqual(client.get("/api/feedback").status_code, 401)
            self.assertEqual(client.post("/api/jobs/any/feedback", json={"verdict": "up"}).status_code, 401)
            self.assertEqual(client.post("/api/auth/login", json={"token": "wb-secret-token"}).status_code, 200)
            self.assertEqual(client.get("/api/feedback").status_code, 200)

    def test_legacy_database_auto_migrates_job_feedback_table(self) -> None:
        legacy_path = self.tmp / "legacy" / "workbench.db"
        legacy_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(legacy_path))
        conn.execute("CREATE TABLE legacy_marker (id INTEGER PRIMARY KEY)")
        conn.commit()
        conn.close()
        db = WorkbenchDB(legacy_path)
        try:
            conn = sqlite3.connect(str(legacy_path))
            names = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            conn.close()
            self.assertIn("job_feedback", names)
            self.assertIsNone(db.get_feedback("nope"))
            saved = db.upsert_feedback("nope", verdict="down", tags=["布局错位"], note="旧库迁移")
            self.assertEqual(saved["verdict"], "down")
            self.assertEqual(db.get_feedback("nope")["note"], "旧库迁移")
        finally:
            db.close()


class NormalizeFeedbackUnitTests(unittest.TestCase):
    def test_payload_normalization_edges(self) -> None:
        normalized = normalize_feedback_payload(
            {"verdict": " DOWN ", "tags": [" 布局错位 ", "", "布局错位"], "note": "  hi\r\n there  "}
        )
        self.assertEqual(normalized, {"verdict": "down", "tags": ["布局错位"], "note": "hi\n there"})
        note = "a" * MAX_FEEDBACK_NOTE
        self.assertEqual(normalize_feedback_payload({"verdict": "down", "note": note})["note"], note)
        with self.assertRaises(WorkbenchInputError):
            normalize_feedback_payload({"verdict": "down", "note": "a" * (MAX_FEEDBACK_NOTE + 1)})
        with self.assertRaises(WorkbenchInputError):
            normalize_feedback_payload({"verdict": "down", "tags": ["未知"]})
        self.assertEqual(len(FEEDBACK_TAGS), 5)
        self.assertEqual(normalize_feedback_payload({"verdict": "up"})["tags"], [])

    def test_normalize_url_for_feedback(self) -> None:
        self.assertEqual(
            normalize_url_for_feedback("HTTP://Example.COM:80/a/b?x=1#frag"),
            "http://example.com/a/b?x=1",
        )
        self.assertEqual(
            normalize_url_for_feedback("https://Example.com:443"),
            "https://example.com/",
        )
        self.assertEqual(
            normalize_url_for_feedback("http://192.168.1.20:3000/page"),
            "http://192.168.1.20:3000/page",
        )


class ReleaseMetadataTests(unittest.TestCase):
    def test_version_single_source_is_3_1_1(self) -> None:
        from src.app.version import app_version

        self.assertEqual((PROJECT_ROOT / "VERSION").read_text(encoding="utf-8").strip(), "3.1.1")
        self.assertEqual(wb_version, "3.1.1")
        self.assertEqual(app_version(), "3.1.1")

    def test_pyproject_declares_packaging_metadata_and_static_data(self) -> None:
        data = tomllib.loads((PROJECT_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
        self.assertIn("build-system", data)
        self.assertIn("setuptools", " ".join(data["build-system"]["requires"]).lower())
        self.assertEqual(data["build-system"]["build-backend"], "setuptools.build_meta")
        project = data["project"]
        self.assertEqual(project["name"], "figma-auto-agent")
        self.assertEqual(project["dynamic"], ["version"])
        self.assertEqual(project["scripts"]["figma-auto-agent"], "src.main:main")
        self.assertEqual(project["scripts"]["figma-workbench"], "src.workbench.__main__:main")
        extras = project["optional-dependencies"]
        for name in ("ocr", "llm", "server", "workbench", "dev"):
            self.assertIn(name, extras, name)
            self.assertTrue(extras[name], name)
        self.assertTrue(any(dep.startswith("fastapi") for dep in extras["workbench"]))
        tool = data["tool"]["setuptools"]
        self.assertEqual(tool["dynamic"]["version"]["file"], ["VERSION"])
        self.assertIn("src*", tool["packages"]["find"]["include"])
        patterns = tool["package-data"]["src.workbench"]
        self.assertIn("static/*.html", patterns)
        self.assertIn("static/*.css", patterns)
        self.assertIn("static/js/*.js", patterns)
        setup_text = (PROJECT_ROOT / "setup.py").read_text(encoding="utf-8")
        self.assertIn("pyproject.toml", setup_text)
        self.assertIn("VERSION", setup_text)

    def test_static_frontend_files_present_with_ui_tweaks(self) -> None:
        index = (STATIC_DIR / "index.html").read_text(encoding="utf-8")
        for anchor in (
            'id="feedback-group"',
            'id="feedback-btn-up"',
            'id="feedback-btn-down"',
            'id="feedback-popover"',
            'id="feedback-note"',
            'id="feedback-submit"',
            'id="brand-ver"',
        ):
            self.assertIn(anchor, index, anchor)
        for tag in FEEDBACK_TAGS:
            self.assertIn(f'data-fb-tag="{tag}"', index)
        self.assertNotIn("compare-label-a", index)
        self.assertNotIn("compare-label-b", index)
        self.assertNotIn("compare-tag", index)
        self.assertIn('id="brand-ver"></span>', index)
        health_js = (STATIC_DIR / "js" / "health.js").read_text(encoding="utf-8")
        self.assertIn("brand-ver", health_js)
        self.assertIn("health.version", health_js)
        jobs_js = (STATIC_DIR / "js" / "jobs.js").read_text(encoding="utf-8")
        self.assertIn("submitFeedback", jobs_js)
        self.assertIn("hideSseStatus", jobs_js)
        self.assertNotIn("● 已结束", jobs_js)
        self.assertIn("feedback-btn-up", (STATIC_DIR / "index.html").read_text(encoding="utf-8"))
        compare_js = (STATIC_DIR / "js" / "compare.js").read_text(encoding="utf-8")
        self.assertNotIn("compare-label", compare_js)
        css = (STATIC_DIR / "styles.css").read_text(encoding="utf-8")
        self.assertIn(".feedback-popover", css)
        self.assertIn(".fb-btn.is-active", css)
        self.assertNotIn(".compare-tag", css)

    def test_launcher_scripts_exist_and_pin_omni_interpreter(self) -> None:
        bat = (PROJECT_ROOT / "scripts" / "start_workbench.bat").read_text(encoding="utf-8")
        self.assertIn("CONDA_PREFIX", bat)
        self.assertIn(r".conda\envs\omni\python.exe", bat)
        self.assertIn(r"miniconda3\envs\omni\python.exe", bat)
        self.assertIn("src.workbench", bat)
        self.assertIn("--open-browser", bat)
        self.assertIn("exit /b 1", bat)
        ps1_path = PROJECT_ROOT / "scripts" / "start_workbench.ps1"
        self.assertTrue(ps1_path.is_file())
        ps1 = ps1_path.read_text(encoding="utf-8")
        self.assertIn("src.workbench", ps1)
        self.assertIn("--open-browser", ps1)
        self.assertIn(".conda\\envs\\omni\\python.exe", ps1)


class LauncherCliTests(unittest.TestCase):
    def test_parser_and_env_precedence(self) -> None:
        parser = build_parser()
        with mock.patch.dict(os.environ, {}, clear=True):
            cfg = config_from_args(parser.parse_args([]))
            self.assertEqual(cfg.host, "0.0.0.0")
            self.assertEqual(cfg.port, 8787)
        with mock.patch.dict(
            os.environ,
            {"WORKBENCH_HOST": "127.0.0.9", "WORKBENCH_PORT": "9999"},
            clear=True,
        ):
            cfg = config_from_args(parser.parse_args([]))
            self.assertEqual(cfg.host, "127.0.0.9")
            self.assertEqual(cfg.port, 9999)
        tmp = Path(tempfile.mkdtemp(prefix="wb_test_v302_cli_"))
        args = parser.parse_args(
            ["--host", "0.0.0.0", "--port", "8888", "--data-dir", str(tmp / "d"), "--with-bridge", "--open-browser"]
        )
        self.assertTrue(args.with_bridge)
        self.assertTrue(args.open_browser)
        cfg = config_from_args(args)
        self.assertEqual(cfg.host, "0.0.0.0")
        self.assertEqual(cfg.port, 8888)
        self.assertEqual(cfg.data_dir, (tmp / "d").resolve())

    def test_cv2_guard_warns_for_v5_and_silent_for_v4(self) -> None:
        old = sys.modules.get("cv2")
        try:
            sys.modules["cv2"] = types.SimpleNamespace(__version__="5.0.0")
            buf = io.StringIO()
            self.assertTrue(check_interpreter_guard(buf))
            text = buf.getvalue()
            self.assertIn("5.0.0", text)
            self.assertIn("omni", text.lower())
            self.assertIn("cv2", text)

            sys.modules["cv2"] = types.SimpleNamespace(__version__="4.10.0")
            buf2 = io.StringIO()
            self.assertFalse(check_interpreter_guard(buf2))
            self.assertEqual(buf2.getvalue(), "")
        finally:
            if old is None:
                sys.modules.pop("cv2", None)
            else:
                sys.modules["cv2"] = old

    def test_help_exits_zero_before_guard(self) -> None:
        from src.workbench.__main__ import main

        fake_cv2 = types.SimpleNamespace(__version__="5.0.0")
        buf = io.StringIO()
        with mock.patch.dict(sys.modules, {"cv2": fake_cv2}):
            with self.assertRaises(SystemExit) as ctx:
                with contextlib.redirect_stdout(buf):
                    main(["--help"])
        self.assertEqual(ctx.exception.code, 0)
        output = buf.getvalue()
        for expected in ("--host", "--port", "--data-dir", "--with-bridge", "--open-browser"):
            self.assertIn(expected, output)

    def test_banner_contains_version_lan_firewall_and_figma_hint(self) -> None:
        cfg = _cfg(Path(tempfile.mkdtemp(prefix="wb_test_v302_banner_")), host="0.0.0.0", port=8787)
        with mock.patch("src.workbench.config.lan_ipv4_addresses", return_value=["192.168.1.50"]):
            banner = format_banner(cfg, bridge_state="已自启 :8765（退出时自动回收）")
        self.assertIn("v3.1.1", banner)
        self.assertIn("http://127.0.0.1:8787", banner)
        self.assertIn("http://192.168.1.50:8787", banner)
        self.assertIn("Windows 防火墙", banner)
        self.assertIn("TCP 8787", banner)
        self.assertIn("Figma Desktop", banner)
        self.assertIn("插件", banner)
        self.assertIn("已自启 :8765", banner)


if __name__ == "__main__":
    unittest.main()
